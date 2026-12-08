"""The workbench extraction of menu pages (#572 PR 4, scripts/menu_extract.py)
and its measurement (evals/menu_intake/score.py). The model is a mock
transport: what it may answer, and what the script keeps of it. Allergen
fields of an answer never reach a file; a price the docs/14 form does not take
stays empty and marks the row unreadable."""

import json
from pathlib import Path

import httpx
import pytest

from api.dashboard import review
from evals.menu_intake import score
from scripts import menu_extract

PNG = b"\x89PNG\r\n\x1a\n" + b"page"

PAGE = {
    "rows": [
        {
            "number": "12",
            "name": "Pho  Bo",
            "category": "Suppen",
            "price": "9.50",
            "description": "Rind\x07fleisch",
            "unreadable": False,
            "aliases": ["Pho mit Rind", 7],
            "allergens": ["A", "C"],
            "allergen_codes": "A,C",
            "options": [
                {"group": "Extra", "option": "Ei", "price_delta": "etwa 1"},
                {"group": "Extra", "option": "Tofu"},
                {
                    "group": "Größe",
                    "option": "groß",
                    "price_delta": "2,00",
                    "default": False,
                },
                "nonsense",
            ],
        },
        {"number": "13", "name": "Pho Ga", "category": "Suppen", "price": "ca. 9"},
        "not a row",
    ],
    "rules": [
        {
            "scope": "alle Currys",
            "group": "Fleisch",
            "option": "mit Ente",
            "price_delta": "2,00",
        }
    ],
}


def _model(answers: list[str], seen: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        content = answers[len(seen) - 1]
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 900, "completion_tokens": 120},
            },
        )

    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


def _pages(tmp_path: Path, count: int) -> list[Path]:
    paths = []
    for n in range(1, count + 1):
        path = tmp_path / f"page-{n:02d}.png"
        path.write_bytes(PNG)
        paths.append(path)
    return paths


def test_pages_become_the_csv_set_the_review_loads(tmp_path):
    seen: list[dict] = []
    answers = [json.dumps(PAGE), "```json\n" + json.dumps({"rows": []}) + "\n```"]
    out = tmp_path / "out"

    meta = menu_extract.extract(
        _pages(tmp_path, 2),
        out,
        base_url="http://model/v1/",
        model="qwen",
        client=_model(answers, seen),
        clock=iter(range(100)).__next__,
    )

    assert [p["rows"] for p in meta["pages"]] == [3, 0]
    assert meta["pages"][0]["prompt_tokens"] == 900
    sent = seen[0]
    assert sent["model"] == "qwen" and sent["temperature"] == 0
    assert sent["messages"][1]["content"][0]["image_url"]["url"].startswith(
        "data:image/png;base64,"
    )
    items = (out / "menu_items.csv").read_text(encoding="utf-8")
    assert items.splitlines() == [
        "number;name;category;price_eur;description;page;unreadable",
        "12;Pho Bo;Suppen;9,50;Rindfleisch;1;nein",
        "13;Pho Ga;Suppen;;;1;ja",
    ]
    written = "".join(p.read_text(encoding="utf-8") for p in out.iterdir())
    assert "A,C" not in written and "allergen" not in written
    assert (out / "item_aliases.csv").read_text(encoding="utf-8").splitlines() == [
        "number;alias",
        "12;Pho mit Rind",
    ]
    assert "alle Currys | Fleisch | mit Ente | 2,00" in (out / "rules.txt").read_text(
        encoding="utf-8"
    )
    draft = review.loaded(
        {
            name: (out / name).read_text(encoding="utf-8")
            for name in review.files(review.Draft())
        }
        | {
            review.OPTIONS_FILE: (out / review.OPTIONS_FILE).read_text(encoding="utf-8")
        },
        pages=2,
    )
    assert [(i.number, i.page, i.unreadable, i.price_ok) for i in draft.items] == [
        ("12", 1, False, False),
        ("13", 1, True, False),
    ]
    assert [(o.group, o.delta) for o in draft.options] == [
        ("Extra", "etwa 1"),
        ("Extra", ""),
        ("Größe", "2,00"),
    ]
    found = review.check(draft).options
    assert any("etwa 1" in line for line in found[0])
    assert any("0,00 when there is none" in line for line in found[1])


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ("9,50", "9,50"),
        ("9.50", "9,50"),
        ("12 €", "12"),
        ("1.250,00", None),
        ("+2.0", "2,0"),
        ("ca. 9", None),
        ("9.5", "9,5"),
        (9.5, "9,5"),
        (None, None),
    ],
)
def test_only_a_price_in_the_docs14_form_is_kept(raw, kept):
    assert menu_extract.price(raw) == kept


def test_a_page_that_is_no_image_or_an_answer_that_is_no_json_stops_the_run(tmp_path):
    pdf = tmp_path / "menu.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    page = _pages(tmp_path, 1)

    with pytest.raises(menu_extract.Refused, match="not a PNG or JPEG"):
        menu_extract.extract(
            [pdf],
            tmp_path / "a",
            base_url="http://model/v1",
            model="m",
            client=_model([], []),
        )
    with pytest.raises(menu_extract.Refused, match="JSON"):
        menu_extract.extract(
            page,
            tmp_path / "b",
            base_url="http://model/v1",
            model="m",
            client=_model(["Hier ist die Karte"], []),
        )
    assert not (tmp_path / "a").exists() and not (tmp_path / "b").exists()


def test_the_command_reports_a_refusal_with_exit_code_1(tmp_path, monkeypatch, capsys):
    pdf = tmp_path / "menu.pdf"
    pdf.write_bytes(b"%PDF-1.7")

    assert menu_extract.main([str(pdf), "--out", str(tmp_path / "out")]) == 1
    assert "not a PNG or JPEG" in capsys.readouterr().err


def test_the_score_counts_found_missed_invented_and_clean_rows():
    truth = "number;name;category;price_eur\n7;Pho Bo;Suppen;9,50\n13;Pho Ga;Suppen;8,90\n20;Ente;Haupt;15,50\n"
    got = (
        "number;name;category;price_eur;description;page;unreadable\n"
        "07;pho  bo;S;9,50;;1;nein\n13;Pho Ga;S;8,50;;1;ja\n99;Erfunden;S;1,00;;1;nein\n"
    )

    found = score.score(got, truth)

    assert found["found"] == 2
    assert found["missed"] == ["20"] and found["invented"] == ["99"]
    assert found["wrong_price"] == ["13"]
    assert (found["no_edit"], found["no_edit_share"]) == (1, 0.333)
    assert found["marked_unreadable"] == 1


def test_a_line_break_or_no_break_space_in_a_field_becomes_one_space():
    assert menu_extract._text("Pho\nBo\u00a0mit\tRind\x07") == "Pho Bo mit Rind"


def test_every_page_is_judged_before_the_first_request(tmp_path):
    pdf = tmp_path / "menu.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    seen: list[dict] = []

    with pytest.raises(menu_extract.Refused, match="not a PNG or JPEG"):
        menu_extract.extract(
            [*_pages(tmp_path, 2), pdf],
            tmp_path / "out",
            base_url="http://model/v1",
            model="m",
            client=_model(["{}", "{}"], seen),
        )
    assert seen == []


def test_a_server_answer_that_is_no_json_is_a_refusal(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>Bad gateway</html>")

    with pytest.raises(menu_extract.Refused, match="server did not answer with JSON"):
        menu_extract.extract(
            _pages(tmp_path, 1),
            tmp_path / "out",
            base_url="http://model/v1",
            model="m",
            client=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        )


def test_the_score_matches_as_the_search_does_and_counts_rows_to_delete():
    truth = (
        "number;name;category;price_eur\nS3;Maguro;Nigiri;5,5\n7;Pho Bo;Suppen;9,50\n"
    )
    got = (
        "number;name;category;price_eur\n"
        "S03;Maguro;Nigiri;5,50\n;SUPPEN;;\n7;Pho Bo;Suppen;9,50\n7;Pho Bo;Suppen;9,50\n"
    )

    found = score.score(got, truth)

    assert (found["found"], found["invented"], found["wrong_price"]) == (2, [], [])
    assert (found["without_number"], found["repeated_number"]) == (1, 1)
    assert found["no_edit_share"] == 1.0
