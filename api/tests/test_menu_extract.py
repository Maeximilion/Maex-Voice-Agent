"""The workbench extraction of menu pages (#572 PR 4, scripts/menu_extract.py)
and its measurement (evals/menu_intake/score.py). The model is a mock
transport: what it may answer, and what the script keeps of it. Allergen
fields of an answer never reach a file; a price the docs/14 form does not take
stays empty and marks the row unreadable."""

import json
import re
from pathlib import Path

import httpx
import pytest

from api.dashboard import review
from api.domain.menu import importer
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
        # Its option "nonsense" is lost, so the row is marked.
        "12;Pho Bo;Suppen;9,50;Rindfleisch;1;ja",
        "13;Pho Ga;Suppen;;;1;ja",
    ]
    written = "".join(p.read_text(encoding="utf-8") for p in out.iterdir())
    assert "A,C" not in written and "allergen" not in written
    # Phone names are not printed: the model's aliases never reach a file (#1174).
    assert not (out / "item_aliases.csv").exists()
    assert "Pho mit Rind" not in written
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
        ("12", 1, True, False),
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
        ("9999999,99", "9999999,99"),
        ("10000000", None),
        ("12345678.90", None),
        ("9" * 4301, None),
    ],
)
def test_only_a_price_in_the_docs14_form_is_kept(raw, kept):
    assert menu_extract.price(raw) == kept


def test_a_price_of_thousands_of_digits_as_a_json_number_is_an_unreadable_row(
    tmp_path,
):
    """json.loads refuses a number of more than 4300 digits; read as text it
    is no price, the row is marked, and the run goes on."""
    answer = '{"rows": [{"number": "47", "name": "Curry", "price": %s}]}' % ("9" * 4301)
    out = tmp_path / "out"

    menu_extract.extract(
        _pages(tmp_path, 1),
        out,
        base_url="http://model/v1",
        model="qwen",
        client=_model([answer], []),
    )

    row = _lines(out, "menu_items.csv")[1].split(";")
    assert row[:4] == ["47", "Curry", "", ""]
    assert row[-1] == "ja"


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


def _example(prompt: str) -> dict:
    """The JSON shape the prompt shows the model: its one line that is JSON."""
    lines = [line for line in prompt.splitlines() if line.startswith('{"rows"')]
    assert len(lines) == 1
    return json.loads(lines[0])


def _leaves(value) -> list:
    if isinstance(value, dict):
        return [leaf for v in value.values() for leaf in _leaves(v)]
    if isinstance(value, list):
        return [leaf for v in value for leaf in _leaves(v)]
    return [value]


def _run(tmp_path: Path, answers: list[dict], pages=None, seen=None) -> Path:
    out = tmp_path / "out"
    menu_extract.extract(
        pages or _pages(tmp_path, len(answers)),
        out,
        base_url="http://model/v1",
        model="qwen",
        client=_model([json.dumps(a) for a in answers], [] if seen is None else seen),
    )
    return out


def _lines(out: Path, name: str) -> list[str]:
    return (out / name).read_text(encoding="utf-8").splitlines()


def test_the_extraction_sends_prompt_v2(tmp_path):
    seen: list[dict] = []
    _run(tmp_path, [{"rows": []}], seen=seen)

    assert menu_extract.PROMPT.name == "menu_intake_v2.md"
    assert seen[0]["messages"][0]["content"] == menu_extract.PROMPT.read_text(
        encoding="utf-8"
    )


def test_a_folder_with_an_alias_file_is_refused_before_the_first_page(tmp_path):
    """A v1 run's guessed aliases, or a file kept by hand: neither is deleted,
    and neither stays beside this run's files to be pasted as its own."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "item_aliases.csv").write_text("number;alias\n12;Ente kross\n")
    seen: list[dict] = []

    with pytest.raises(menu_extract.Refused, match=r"item_aliases\.csv"):
        _run(tmp_path, [{"rows": []}], seen=seen)

    assert seen == []
    assert "Ente kross" in (out / "item_aliases.csv").read_text()


def test_the_prompt_holds_no_value_to_copy():
    """v1's example rule ("alle Currys ... mit Ente 2,00") came back as if
    printed (#1174 run of 08.12.2026). Every value of v2's example is a
    placeholder or a flag, and the prompt prints no amount anywhere."""
    prompt = menu_extract.PROMPT.read_text(encoding="utf-8")
    shape = _example(prompt)
    leaves = _leaves(shape)
    texts = [v for v in leaves if isinstance(v, str)]

    assert all(isinstance(v, (str, bool)) for v in leaves)
    assert texts and all(v.startswith("<") and v.endswith(">") for v in texts)
    assert not re.search(r"\d+[,.]\d", prompt)
    assert shape["rules"] and "aliases" not in shape["rows"][0]


# A page as prompt v2 asks for it: every size with the price printed for it,
# the first of the lowest price the one default; an extra with its surcharge,
# optional without a default.
V2_PAGE = {
    "rows": [
        {
            "number": "47",
            "name": "Rotes Curry",
            "category": "Currys",
            "price": "11,50",
            "description": "",
            "unreadable": False,
            "aliases": ["das rote Curry"],
            "options": [
                {
                    "group": "Größe",
                    "option": "klein",
                    "price": "11,50",
                    "default": True,
                    "required": True,
                },
                {
                    "group": "Größe",
                    "option": "groß",
                    "price": "14,90",
                    "default": False,
                    "required": True,
                },
                {
                    "group": "Extras",
                    "option": "Tofu",
                    "price_delta": "+1,50",
                    "default": False,
                    "required": False,
                },
            ],
        }
    ],
    "rules": [],
}


def _imported(tmp_path: Path, page: dict) -> tuple[review.Draft, importer.Plan]:
    out = _run(tmp_path, [page])
    written = {p.name: p.read_text(encoding="utf-8") for p in out.glob("*.csv")}
    draft = review.loaded(written, pages=1)
    return draft, importer.parse(review.files(draft))


def test_sizes_as_v2_asks_pass_the_importers_one_default_rule(tmp_path):
    draft, plan = _imported(tmp_path, V2_PAGE)

    assert plan.errors == []
    sizes = [o for o in plan.options["47"] if o.group_name == "Größe"]
    # The surcharge is worked out in cents by the script, not by the model.
    assert [(o.option_name, o.price_delta_cents, o.is_default) for o in sizes] == [
        ("klein", 0, True),
        ("groß", 340, False),
    ]
    assert review.check(draft).options == {
        2: ["Warning: this group has no default option."]
    }
    # Nothing the model read arrives confirmed, and no guessed phone name.
    assert not any(i.price_ok for i in draft.items)
    assert not any(o.price_ok for o in draft.options)
    assert [i.aliases for i in draft.items] == [""]
    assert review.unconfirmed(draft) == 4


def test_a_required_size_group_without_default_fails_the_one_default_rule(tmp_path):
    """v1 left the base size out of its group: where the model marked such a
    group required, the dry run refused it."""
    v1 = json.loads(json.dumps(V2_PAGE))
    v1["rows"][0]["options"] = v1["rows"][0]["options"][1:]

    _, plan = _imported(tmp_path, v1)

    assert any("genau einen Default, hat 0" in e for e in plan.errors)


@pytest.mark.parametrize(
    ("option", "dish", "delta"),
    [
        ({"price": "14,90"}, "11,50", "3,40"),
        ({"price": "9"}, "11,5", "-2,50"),
        ({"price": "11,50"}, "11,50", "0,00"),
        ({"price": "1?,50"}, "11,50", "1?,50"),
        ({"price": "14,90"}, "ca. 11", ""),
        ({"price_delta": "+2.00"}, "11,50", "2,00"),
        ({"price_delta": "etwa 1"}, "11,50", "etwa 1"),
        ({}, "11,50", ""),
        # More than seven euro digits is no price (int() refuses 4301 digits,
        # and the cents would not fit the Integer column): kept as printed.
        ({"price": "9" * 4301}, "11,50", "9" * 200),
        ({"price": "14,90"}, "9" * 4301, ""),
        ({"price": "99999999"}, "11,50", "99999999"),
        ({"price_delta": "9" * 4301}, "11,50", "9" * 200),
    ],
)
def test_a_choice_price_becomes_its_surcharge_in_cents(tmp_path, option, dish, delta):
    """Unreadable stays as printed and a missing one empty, so the review
    refuses it; without the dish's price a choice's own price is no surcharge."""
    row = {"number": "47", "name": "Curry", "price": dish, "options": [option]}

    out = _run(tmp_path, [{"rows": [row]}])

    assert _lines(out, "item_options.csv")[1].split(";")[3] == delta


def test_a_copied_placeholder_is_read_as_nothing_printed(tmp_path):
    row = {
        "number": "47",
        "name": "Curry",
        "category": "<heading above the dish>",
        "price": "11,50",
        "description": "<small print under the name>",
        "options": [{"group": "<group name>", "option": "Tofu", "price_delta": "1,50"}],
    }
    rule = {
        "scope": "<heading or dish numbers as printed>",
        "group": "<group name>",
        "option": "<extra as printed>",
        "price_delta": "<surcharge as printed>",
    }

    out = _run(tmp_path, [{"rows": [row], "rules": [rule]}])

    assert _lines(out, "menu_items.csv")[1] == "47;Curry;;11,50;;1;nein"
    assert _lines(out, "item_options.csv")[1] == "47;;Tofu;1,50;nein;nein"
    assert (out / "rules.txt").read_text(encoding="utf-8") == ""


def test_an_answer_in_another_shape_is_marked_not_lost(tmp_path):
    page = {
        "rows": [
            {"number": 47, "name": "Curry", "price": "11,50", "unreadable": "true"},
            {"number": "48", "name": "Pho", "price": "9,50", "options": {"x": 1}},
            {"number": "49", "name": "Bun", "price": "9,50", "options": ["groß"]},
            {"number": "50", "name": "Com", "price": "9,50", "unreadable": False},
        ],
        "rules": [
            {
                "scope": ["47", "48"],
                "group": "Fleisch",
                "option": "Ente",
                "price_delta": 2,
            }
        ],
    }

    out = _run(tmp_path, [page, {"rows": [], "rules": 1}])

    assert [line.split(";")[0::6] for line in _lines(out, "menu_items.csv")[1:]] == [
        ["47", "ja"],
        ["48", "ja"],
        ["49", "ja"],
        ["50", "nein"],
    ]
    assert _lines(out, "rules.txt") == ["page 1: 47, 48 | Fleisch | Ente | 2"]


def test_an_answer_without_rows_stops_the_run(tmp_path):
    with pytest.raises(menu_extract.Refused, match="no list of rows"):
        _run(tmp_path, [{"gerichte": []}])


def test_pages_named_as_the_review_saves_them_keep_their_number(tmp_path):
    """The cover left out: rows stay beside the page they are printed on."""
    named = []
    for n in (2, 3):
        path = tmp_path / f"page-{n:02d}.png"
        path.write_bytes(PNG)
        named.append(path)
    row = {"rows": [{"number": "1", "name": "A", "price": "1,00"}]}

    out = _run(tmp_path, [row, row], pages=named)
    meta = json.loads((out / "meta.json").read_text(encoding="utf-8"))

    assert [line.split(";")[5] for line in _lines(out, "menu_items.csv")[1:]] == [
        "2",
        "3",
    ]
    assert [p["page"] for p in meta["pages"]] == [2, 3]


def test_pages_not_all_named_so_are_counted_in_order(tmp_path):
    first = tmp_path / "page-05.png"
    first.write_bytes(PNG)
    other = tmp_path / "scan.png"
    other.write_bytes(PNG)
    row = {"rows": [{"number": "1", "name": "A", "price": "1,00"}]}

    out = _run(tmp_path, [row, row], pages=[first, other])

    assert [line.split(";")[5] for line in _lines(out, "menu_items.csv")[1:]] == [
        "1",
        "2",
    ]
