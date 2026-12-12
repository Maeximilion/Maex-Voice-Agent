"""Anrufprotokoll ohne Tonaufnahme (scripts/call_log.py, docs/17). Ohne Datenbank."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from scripts import call_log
from scripts.call_log import Entry, main, parse, report, to_case, write_cases

HEADER = "date;time;duration_min;intent;outcome;phrases;items;problems\n"
VORLAGE = (
    Path(__file__).resolve().parents[2] / "docs" / "vorlagen" / "anrufprotokoll.csv"
)
posix_mode = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX file mode, NTFS has none"
)


def _case(entry: Entry, salt: str = "") -> dict:
    case = to_case(entry, salt)
    assert case is not None
    return case


def _row(**kw: str) -> str:
    base = {
        "date": "24.09.2026",
        "time": "18",
        "duration_min": "3",
        "intent": "abholung",
        "outcome": "erledigt",
        "phrases": "zweimal die 23 | ja passt so",
        "items": "2x 23",
        "problems": "",
    }
    base.update(kw)
    return ";".join(base.values()) + "\n"


def test_vorlage_ist_gueltig():
    """Die Vorlage im Repo ist das Beispiel fuer das Team, sie muss durchgehen."""
    entries, errors = parse(VORLAGE.read_text(encoding="utf-8"))
    assert errors == []
    assert len(entries) == 2


def test_normalfall_report_und_fall():
    entries, errors = parse(HEADER + _row() + _row(intent="Reservierung", time="19.05"))
    assert errors == []
    text = report(entries)
    assert "Calls: 2 on 1 days" in text
    assert "18h 1 · 19h 1" in text
    assert "Thu 2" in text  # 24.09.2026 ist ein Donnerstag
    case = _case(entries[0])
    assert case is not None
    assert case["expected"] == {
        "intent": "pickup",
        "confirmed": True,
        "escalated": False,
    }
    assert case["transcript"] == [
        {"role": "customer", "text": "Auf den Namen Mueller."},
        {"role": "customer", "text": "Ja, das passt."},
    ]
    assert case["source"] == "handcrafted"


def test_telefonnummer_macht_datei_rot():
    _, errors = parse(HEADER + _row(phrases="rufen Sie mich an unter 0721 555 12 34"))
    assert len(errors) == 1
    assert "phone number" in errors[0]


def test_kartennummern_und_mengen_sind_keine_telefonnummer():
    _, errors = parse(HEADER + _row(phrases="die 147 und zweimal 23", items="2x 147"))
    assert errors == []


def test_email_macht_datei_rot():
    _, errors = parse(HEADER + _row(problems="schickt Bestaetigung an a@b.de"))
    assert "email" in errors[0]


def test_semikolon_im_text_wird_gemeldet_statt_still_verschoben():
    _, errors = parse(HEADER + _row(items="2x 23; 1x Rolle"))
    assert "semicolon" in errors[0]


def test_unbekanntes_anliegen_und_ergebnis():
    _, errors = parse(HEADER + _row(intent="catering") + _row(outcome="vielleicht"))
    assert "intent 'catering'" in errors[0]
    assert "outcome 'vielleicht'" in errors[1]


def test_fehlende_spalte():
    _, errors = parse("date;time;intent\n24.09.2026;18:42;abholung\n")
    assert errors[0].startswith("Columns missing: duration_min")


def test_umlaute_und_bom():
    """Excel schreibt ein BOM und das Team tippt Umlaute."""
    entries, errors = parse("\ufeff" + HEADER + _row(outcome="Rückruf"))
    assert errors == []
    assert entries[0].outcome == "rueckruf"


def test_rueckruf_und_beschwerde_sind_eskalation():
    entries, _ = parse(
        HEADER
        + _row(outcome="rueckruf")
        + _row(intent="beschwerde", outcome="erledigt")
    )
    assert _case(entries[0])["expected"] == {"intent": "pickup", "escalated": True}
    assert _case(entries[1])["expected"] == {"escalated": True}


def test_frage_ohne_kundensaetze_wird_kein_fall():
    entries, _ = parse(HEADER + _row(intent="frage") + _row(phrases=""))
    assert to_case(entries[0]) is None
    assert to_case(entries[1]) is None


def test_entwuerfe_idempotent(tmp_path):
    entries, _ = parse(HEADER + _row() + _row(intent="frage"))
    assert write_cases(entries, tmp_path) == 1
    assert write_cases(entries, tmp_path) == 1
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert json.loads(files[0].read_text(encoding="utf-8"))["source"] == "handcrafted"


def test_exit_codes(tmp_path, capsys):
    assert main([str(tmp_path / "fehlt.csv")]) == 2
    bad = tmp_path / "bad.csv"
    bad.write_text(HEADER + _row(time="25:00"), encoding="utf-8")
    assert main([str(bad)]) == 1
    good = tmp_path / "good.csv"
    good.write_text(HEADER + _row(), encoding="utf-8")
    assert main([str(good), "--cases", str(tmp_path / "cases")]) == 0
    assert "Eval drafts: 1" in capsys.readouterr().out


def test_kuerzel_vom_druckbogen():
    entries, errors = parse(
        HEADER + _row(intent="A", outcome="RR") + _row(intent="r", outcome="al")
    )
    assert errors == []
    assert [(e.intent, e.outcome) for e in entries] == [
        ("abholung", "rueckruf"),
        ("reservierung", "abgelehnt"),
    ]


def test_telefonnummer_mit_punkten_oder_klammern():
    """Codex PR #135: 0176.123.45.67 und (0721) 12 34 56 rutschten durch."""
    for text in ("ruf an 0176.123.45.67", "Nummer (0721) 12 34 56"):
        _, errors = parse(HEADER + _row(phrases=text))
        assert errors and "phone number" in errors[0], text


def test_zweistelliges_jahr_wird_abgelehnt():
    """Codex PR #135: 24.09.26 wurde still zum Jahr 26."""
    _, errors = parse(HEADER + _row(date="24.09.26"))
    assert "DD.MM.YYYY" in errors[0]


def test_unsinnige_dauer_wird_abgelehnt():
    """Codex PR #135: nan, inf und negative Minuten verdarben den Mittelwert."""
    for value in ("nan", "inf", "-2", "1e999"):
        _, errors = parse(HEADER + _row(duration_min=value))
        assert errors and "duration" in errors[0], value


def test_veraltete_entwuerfe_verschwinden(tmp_path):
    """Codex PR #135: korrigiertes Anliegen liess den alten Entwurf liegen."""
    (tmp_path / "notizen.txt").write_text("bleibt", encoding="utf-8")
    entries, _ = parse(HEADER + _row() + _row(intent="reservierung"))
    assert write_cases(entries, tmp_path) == 2
    entries, _ = parse(HEADER + _row(intent="lieferung"))
    assert write_cases(entries, tmp_path) == 1
    names = sorted(p.name for p in tmp_path.iterdir())
    assert len(names) == 2
    assert names[0] == "notizen.txt"
    assert names[1].startswith("protokoll_") and names[1].endswith("_lieferung.json")


def test_fall_id_haengt_am_inhalt_nicht_an_der_zeile():
    """Zeile 2 der Woche 1 und Zeile 2 der Woche 2 duerfen sich in evals/cases/
    nicht ueberschreiben; derselbe Anruf behaelt seine ID."""
    woche1, _ = parse(HEADER + _row())
    woche2, _ = parse(HEADER + _row(date="01.10.2026"))
    nochmal, _ = parse(HEADER + _row(intent="reservierung", time="12:00") + _row())
    assert _case(woche1[0])["id"] != _case(woche2[0])["id"]
    assert _case(woche1[0])["id"] == _case(nochmal[1])["id"]


@pytest.fixture
def eval_cases(tmp_path, monkeypatch):
    """Ein Wegwerf-evals/cases: der Test darf das echte nie beruehren, auch
    nicht, wenn die Sperre einmal kaputt ist."""
    folder = tmp_path / "evals" / "cases"
    folder.mkdir(parents=True)
    monkeypatch.setattr(call_log, "EVAL_CASES", folder)
    return folder


@pytest.mark.parametrize(
    "ziel", ["evals/cases", "evals/Cases", "evals/cases/entwuerfe"]
)
def test_entwuerfe_nie_nach_evals_cases(tmp_path, eval_cases, capsys, ziel):
    """Auch andere Schreibweise oder ein Unterordner ist die Suite."""
    good = tmp_path / "good.csv"
    good.write_text(HEADER + _row(), encoding="utf-8")
    assert main([str(good), "--cases", str(tmp_path / ziel)]) == 2
    assert list(eval_cases.iterdir()) == []
    assert "evals/cases" in capsys.readouterr().err


def test_gleicher_wortlaut_in_derselben_stunde_bleibt_getrennt(tmp_path):
    """Codex PR #135: ohne Minute fielen zwei Anrufe um 18:05 und 18:40 zu
    einer ID zusammen, der zweite ueberschrieb den ersten still."""
    entries, _ = parse(
        HEADER
        + _row(time="18:05", intent="reservierung", phrases="Tisch fuer zwei | ja")
        + _row(time="18:40", intent="reservierung", phrases="Tisch fuer zwei | ja")
    )
    assert _case(entries[0])["id"] != _case(entries[1])["id"]
    assert write_cases(entries, tmp_path) == 2
    assert len(list(tmp_path.iterdir())) == 2


def test_same_row_twice_in_one_hour_is_two_calls_and_named(tmp_path):
    """T-11.4: without the minute a row typed twice and two calls with the same
    content look alike. Both count, the report names the lines to check."""
    entries, errors = parse(HEADER + _row() + _row())
    assert errors == []
    assert len(entries) == 2
    text = report(entries)
    assert "Calls: 2 on 1 days" in text
    assert "typed twice? Then delete one: lines 2, 3" in text
    assert write_cases(entries, tmp_path) == 2


def test_bestaetigter_fall_bekommt_erfundenen_namen_und_rufnummer():
    """Codex PR #135: ohne Name und Rufnummer kann der Agent nie bestaetigen,
    der Entwurf mit confirmed true waere immer rot."""
    entries, _ = parse(HEADER + _row(phrases="zweimal die 23 | ja passt so"))
    case = _case(entries[0])
    assert case["caller_id"] == "+497215551234"
    # Codex PR #135: das Ja steht fest am Ende, statt es im letzten
    # Protokollsatz zu vermuten ("Danke" ist keine Bestaetigung).
    assert case["transcript"] == [
        {"role": "customer", "text": "Auf den Namen Mueller."},
        {"role": "customer", "text": "Ja, das passt."},
    ]
    assert any("made up" in hint for hint in case["review"])
    assert any("before these" in hint for hint in case["review"])


def test_abgelehnter_fall_bleibt_ohne_erfundene_daten():
    entries, _ = parse(HEADER + _row(outcome="abgelehnt", phrases="Tisch fuer sechs?"))
    case = _case(entries[0])
    assert "caller_id" not in case
    assert case["transcript"] == []
    assert not any("Mueller" in hint for hint in case["review"])


@pytest.mark.parametrize(
    "text",
    [
        "meine Nummer ist null sieben zwei eins fuenf fuenf fuenf eins zwei drei vier",
        "null sieben einundzwanzig fuenfundfuenfzig einundfuenfzig",
    ],
)
def test_ausgeschriebene_telefonnummer(text):
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "phone number" in errors[0], text


@pytest.mark.parametrize(
    "text", ["mueller at gmx punkt de", "mueller @ gmx.de", "Mueller (at) web punkt de"]
)
def test_ausgeschriebene_email(text):
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "email" in errors[0], text


@pytest.mark.parametrize(
    "text", ["Lieferung an die Kaiserstrasse 12", "in die Hauptstr. 5a"]
)
def test_adresse_macht_datei_rot(text):
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "address" in errors[0], text


@pytest.mark.parametrize(
    "text",
    [
        "Kunde wollte am 25.09. 19 Uhr",
        "eine Pizza und einen Salat",
        "die dreiundzwanzig und die vierzehn",
        "Lieferung in die Weststadt",
    ],
)
def test_kein_fehlalarm(text):
    """docs/17 empfiehlt 25.09. ohne Jahr; das darf nicht als Nummer gelten."""
    _, errors = parse(HEADER + _row(problems=text))
    assert errors == [], text


def test_zeilennummer_stimmt_nach_leerzeile():
    text = HEADER + _row() + "\n" + _row(phrases="ruf an 0721 5551234")
    _, errors = parse(text)
    assert errors[0].startswith("Line 4:")


def test_mehrzeilige_zelle_sind_mehrere_saetze():
    text = HEADER + _row(phrases='"zweimal die 23\nja passt so"')
    entries, errors = parse(text)
    assert errors == []
    assert entries[0].phrases == ["zweimal die 23", "ja passt so"]


def test_falsche_kodierung_gibt_meldung_statt_absturz(tmp_path, capsys):
    bad = tmp_path / "excel.csv"
    bad.write_bytes((HEADER + _row(phrases="für zwei")).encode("cp1252"))
    assert main([str(bad)]) == 1
    assert "UTF-8" in capsys.readouterr().err


def test_durchgesehene_datei_im_entwurfsordner_bleibt(tmp_path, eval_cases):
    entries, _ = parse(HEADER + _row())
    write_cases(entries, tmp_path)
    draft = next(tmp_path.glob("protokoll_*.json"))
    case = json.loads(draft.read_text(encoding="utf-8"))
    del case["review"]
    draft.write_text(json.dumps(case), encoding="utf-8")
    write_cases(entries, tmp_path)
    assert "review" not in json.loads(draft.read_text(encoding="utf-8"))


def test_schon_in_evals_cases_wird_nicht_neu_entworfen(tmp_path, eval_cases):
    """Sonst ueberschreibt das naechste Verschieben den durchgesehenen Fall."""
    entries, _ = parse(HEADER + _row() + _row(intent="reservierung", time="19:10"))
    fertig = _case(entries[0])
    (eval_cases / f"{fertig['id']}_abholung.json").write_text("{}", encoding="utf-8")
    assert write_cases(entries, tmp_path / "entwuerfe") == 1
    names = [p.name for p in (tmp_path / "entwuerfe").iterdir()]
    assert names == [f"{_case(entries[1])['id']}_reservierung.json"]


def test_wochentag_je_tag_gemittelt():
    """Donnerstag dreimal im Zeitraum, Mittwoch zweimal: rohe Summen verzerren."""
    rows = "".join(
        _row(date=d)
        for d in ("24.09.2026", "30.09.2026", "01.10.2026", "07.10.2026", "08.10.2026")
    )
    entries, _ = parse(HEADER + rows)
    text = report(entries)
    assert "Thu 1.0" in text
    assert "Wed 1.0" in text
    assert "Mon 0.0" in text


def test_entwurf_enthaelt_keinen_echten_kundensatz(tmp_path, eval_cases):
    """DSFA M15 und CLAUDE.md §8: echte Kundensaetze nie ins Git. Der Entwurf
    traegt nur den Aufbau des Falls, die Saetze stellt das Team nach."""
    satz = "haett gern zweimal die dreiundzwanzig zum Abholen"
    entries, _ = parse(HEADER + _row(phrases=f"{satz} | ja passt so"))
    write_cases(entries, tmp_path)
    text = next(tmp_path.glob("protokoll_*.json")).read_text(encoding="utf-8")
    assert satz not in text
    assert "ja passt so" not in text
    case = json.loads(text)
    # Nur die erfundenen Zeilen fuer Name und Ja, kein Satz aus dem Protokoll.
    assert [t["text"] for t in case["transcript"]] == [
        "Auf den Namen Mueller.",
        "Ja, das passt.",
    ]
    assert case["source"] == "handcrafted"
    assert any("restate" in hint for hint in case["review"])


@pytest.mark.parametrize(
    "text",
    [
        "ich habe eine Nussallergie",
        "mein Sohn ist allergisch gegen Erdnuss",
        "Laktoseintoleranz",
    ],
)
def test_allergie_mit_personenbezug_macht_datei_rot(text):
    """DSFA M8: Allergien nie als Merkmal einer Person, nur produktbezogen."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "allergy" in errors[0], text


@pytest.mark.parametrize(
    "text",
    [
        "hat die 23 irgendwelche Allergien?",
        "ich habe eine Allergie gegen Sesam",
        "Er hat Allergien",
        "der Kunde hat Allergien",
    ],
)
def test_jedes_allergi_ist_rot(text):
    """Codex PR #135: eine Liste von Personenwoertern wird nie vollstaendig.
    Jedes "Allergi..." ist rot; die Frage zum Gericht heisst "Allergene"."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "Allergene" in errors[0], text


def test_produktbezogene_allergenfrage_ist_erlaubt():
    _, errors = parse(
        HEADER
        + _row(phrases="sind in der 23 Nuesse drin? | welche Allergene hat die 12")
    )
    assert errors == []


def test_kaputter_entwurf_wird_gemeldet(tmp_path, eval_cases, capsys):
    """Ein Entwurf, der kein JSON mehr ist, bleibt liegen, aber nicht still."""
    (tmp_path / "protokoll_kaputt_abholung.json").write_text("{", encoding="utf-8")
    entries, _ = parse(HEADER + _row())
    write_cases(entries, tmp_path)
    assert "protokoll_kaputt_abholung.json" in capsys.readouterr().err


def _alt_und_neu(tmp_path):
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(
        HEADER + _row(date="01.06.2026") + _row(date="20.09.2026"), encoding="utf-8"
    )
    return csv_file


def test_frist_zeigt_abgelaufene_ohne_zu_loeschen(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = _alt_und_neu(tmp_path)
    vorher = csv_file.read_text(encoding="utf-8")
    assert main([str(csv_file), "--frist-tage", "90"]) == 0
    out = capsys.readouterr().out
    assert "1 entries older than 90 days (before 26.06.2026)" in out
    assert csv_file.read_text(encoding="utf-8") == vorher


def test_loeschen_entfernt_nur_alte_zeilen(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = _alt_und_neu(tmp_path)
    assert main([str(csv_file), "--frist-tage", "90", "--loeschen"]) == 0
    entries, errors = parse(csv_file.read_text(encoding="utf-8-sig"))
    assert errors == []
    assert [e.day for e in entries] == [date(2026, 9, 20)]
    assert "Calls: 1 on 1 days" in capsys.readouterr().out


def test_frist_aus_umgebung(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    monkeypatch.setenv("CALL_LOG_RETENTION_DAYS", "90")
    assert main([str(_alt_und_neu(tmp_path))]) == 0
    assert "older than 90 days" in capsys.readouterr().out


def test_loeschen_ohne_frist_ist_ein_fehler(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("CALL_LOG_RETENTION_DAYS", raising=False)
    monkeypatch.chdir(tmp_path)  # keine .env eines Entwicklers erwischen
    csv_file = _alt_und_neu(tmp_path)
    vorher = csv_file.read_text(encoding="utf-8")
    assert main([str(csv_file), "--loeschen"]) == 2
    assert "period" in capsys.readouterr().err
    assert csv_file.read_text(encoding="utf-8") == vorher


def test_fehlerhafte_datei_wird_nicht_geloescht(tmp_path, monkeypatch):
    """Erst pruefen, dann loeschen: eine rote Datei bleibt, wie sie ist."""
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(
        HEADER + _row(date="01.06.2026") + _row(intent="catering"), encoding="utf-8"
    )
    vorher = csv_file.read_text(encoding="utf-8")
    assert main([str(csv_file), "--frist-tage", "90", "--loeschen"]) == 1
    assert csv_file.read_text(encoding="utf-8") == vorher


@pytest.mark.parametrize(
    "text",
    [
        "Lieferung Am Stadtgarten 5",
        "an der Alten Post 12",
        "in die Kaiser-Str. 12",
        "Kaiser Strasse 12a",
        "Hausnummer 7",
        "nach 12345 Musterstadt",
    ],
)
def test_adresse_ohne_bekannte_endung(text):
    """Codex PR #135: Adressen ohne Strassen-Endung rutschten durch."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "address" in errors[0], text


@pytest.mark.parametrize(
    "text",
    [
        "am Freitag 19 Uhr",
        "am Freitag um 19 Uhr",
        "zum Abholen 2 mal",
        "am Tisch fuer 4 Personen",
    ],
)
def test_adresse_kein_fehlalarm_bei_uhrzeit_und_menge(text):
    _, errors = parse(HEADER + _row(problems=text))
    assert errors == [], text


@pytest.mark.parametrize(
    "text", ["name@mail.example.de", "name@example.io", "a.b+c@x.co.uk"]
)
def test_email_mit_beliebiger_domain(text):
    """Codex PR #135: nur eine Domain-Stufe und feste Endungen wurden erkannt."""
    _, errors = parse(HEADER + _row(phrases=f"schickt es an {text}"))
    assert errors and "email" in errors[0], text


def test_korrektur_an_durchgesehenem_fall_wird_gemeldet(tmp_path, eval_cases, capsys):
    """Codex PR #135: wird eine Zeile korrigiert, nachdem ihr Fall schon in
    evals/cases/ liegt, darf die Abweichung nicht still bleiben."""
    entries, _ = parse(HEADER + _row())
    fertig = _case(entries[0])
    name = f"{fertig['id']}_abholung.json"
    (eval_cases / name).write_text(json.dumps(fertig), encoding="utf-8")
    korrigiert, _ = parse(HEADER + _row(outcome="abgebrochen"))
    assert write_cases(korrigiert, tmp_path / "entwuerfe") == 0
    err = capsys.readouterr().err
    assert name in err
    assert "confirmed" in err


def test_unveraenderter_durchgesehener_fall_bleibt_still(tmp_path, eval_cases, capsys):
    entries, _ = parse(HEADER + _row())
    fertig = _case(entries[0])
    fertig["expected"]["items"] = [{"number": "23", "quantity": 2}]
    (eval_cases / f"{fertig['id']}_abholung.json").write_text(
        json.dumps(fertig), encoding="utf-8"
    )
    write_cases(entries, tmp_path / "entwuerfe")
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "text",
    [
        "Ich habe Allergien gegen Nuesse",
        "meine Allergien sind schlimm",
        "mein Sohn hat Allergien",
        "Allergien gegen Sesam",
    ],
)
def test_allergien_einer_person_im_plural(text):
    """Codex PR #135: der Plural zaehlte nie, auch nicht fuer eine Person."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "allergy" in errors[0], text


def test_korrektur_zu_frage_meldet_durchgesehenen_fall(tmp_path, eval_cases, capsys):
    """Codex PR #135: wird eine Bestellung zur Frage korrigiert, entsteht kein
    Fall mehr; der durchgesehene Fall darf nicht still aktiv bleiben."""
    entries, _ = parse(HEADER + _row())
    fertig = _case(entries[0])
    name = f"{fertig['id']}_abholung.json"
    (eval_cases / name).write_text(json.dumps(fertig), encoding="utf-8")
    korrigiert, _ = parse(HEADER + _row(intent="frage"))
    assert write_cases(korrigiert, tmp_path / "entwuerfe") == 0
    err = capsys.readouterr().err
    assert name in err
    assert "no case" in err


@pytest.mark.parametrize(
    "text",
    [
        "Neuer Markt 3",
        "Sonnenhof 3",
        "Bahnhofchaussee 10",
        "Lieferung an Neuer Weg Nord 3",
        "meine Adresse ist Lindenblick 4",
    ],
)
def test_adresse_weitere_formen(text):
    """Codex PR #135: weitere Strassenformen und Hinweiswoerter."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "address" in errors[0], text


def test_lieferung_nach_minuten_ist_keine_adresse():
    _, errors = parse(HEADER + _row(problems="Lieferung nach 30 Minuten zugesagt"))
    assert errors == []


def test_id_bleibt_bei_korrigiertem_wortlaut():
    """Codex PR #135: ein korrigierter Tippfehler im Wortlaut darf die ID des
    Anrufs nicht aendern, sonst findet das Script den durchgesehenen Fall nicht."""
    vorher, _ = parse(HEADER + _row(phrases="zweimal die 32"))
    nachher, _ = parse(HEADER + _row(phrases="zweimal die 23"))
    assert _case(vorher[0])["id"] == _case(nachher[0])["id"]


def test_zwei_anrufe_in_derselben_minute_bleiben_getrennt():
    entries, _ = parse(
        HEADER + _row(phrases="Tisch fuer zwei") + _row(phrases="die 23")
    )
    assert _case(entries[0])["id"] != _case(entries[1])["id"]


def test_salz_macht_id_unberechenbar():
    """Ohne das lokale Salz laesst sich aus der ID keine Anrufzeit zurueckrechnen."""
    entries, _ = parse(HEADER + _row())
    assert _case(entries[0], salt="a")["id"] != _case(entries[0], salt="b")["id"]


def test_salz_wird_neben_der_csv_angelegt_und_wiederverwendet(tmp_path, eval_cases):
    good = tmp_path / "protokoll.csv"
    good.write_text(HEADER + _row(), encoding="utf-8")
    assert main([str(good), "--cases", str(tmp_path / "e")]) == 0
    salt = (tmp_path / ".call_log_salt").read_text(encoding="utf-8")
    first = sorted(p.name for p in (tmp_path / "e").iterdir())
    assert main([str(good), "--cases", str(tmp_path / "e")]) == 0
    assert (tmp_path / ".call_log_salt").read_text(encoding="utf-8") == salt
    assert sorted(p.name for p in (tmp_path / "e").iterdir()) == first


def test_bestaetigte_lieferung_bekommt_erfundene_adresse():
    """Codex PR #135: ohne Adresse erreicht ein Lieferfall confirm nie."""
    entries, _ = parse(HEADER + _row(intent="lieferung"))
    texts = [t["text"] for t in _case(entries[0])["transcript"]]
    assert texts[0].startswith("Die Adresse ist Musterstrasse 1")
    assert texts[-2:] == ["Auf den Namen Mueller.", "Ja, das passt."]


def test_korrektur_die_ein_feld_entfernt_wird_gemeldet(tmp_path, eval_cases, capsys):
    """Codex PR #135: aus einem Rueckruf zur Abholung wird eine Beschwerde, das
    neue expected hat kein intent mehr; der alte Fall erwartet es aber noch."""
    entries, _ = parse(HEADER + _row(outcome="rueckruf"))
    fertig = _case(entries[0])
    assert fertig["expected"] == {"intent": "pickup", "escalated": True}
    name = f"{fertig['id']}_abholung.json"
    (eval_cases / name).write_text(json.dumps(fertig), encoding="utf-8")
    korrigiert, _ = parse(HEADER + _row(intent="beschwerde", outcome="rueckruf"))
    write_cases(korrigiert, tmp_path / "entwuerfe")
    err = capsys.readouterr().err
    assert name in err
    assert "intent" in err


@pytest.mark.parametrize(
    "text",
    [
        "Die Adresse ist Hauptstrasse zwoelf",
        "Ich wohne am Stadtgarten fuenf",
        "Kaiserstrasse dreiundzwanzig",
    ],
)
def test_adresse_mit_ausgeschriebener_hausnummer(text):
    """Codex PR #135: Zahlwoerter werden vor der Adresspruefung zu Ziffern."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "address" in errors[0], text


@pytest.mark.parametrize(
    "text",
    [
        "am Freitag eine Pizza",
        "Tisch fuer sechs um acht",
        "zum Abholen zwei mal die dreiundzwanzig",
    ],
)
def test_zahlwoerter_ohne_adresse_bleiben_erlaubt(text):
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors == [], text


def test_frist_aus_env_datei(tmp_path, capsys, monkeypatch):
    """Codex PR #135: der dokumentierte Weg ist CALL_LOG_RETENTION_DAYS in der
    .env; ein direkter Aufruf des Scripts muss sie auch lesen."""
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    monkeypatch.delenv("CALL_LOG_RETENTION_DAYS", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("CALL_LOG_RETENTION_DAYS=90\n", encoding="utf-8")
    assert main([str(_alt_und_neu(tmp_path)), "--loeschen"]) == 0
    assert "Deleted: 1 entries" in capsys.readouterr().out


def test_verwaister_fall_in_derselben_minute_wird_gemeldet(
    tmp_path, eval_cases, capsys
):
    """Codex PR #135: zwei Anrufe derselben Minute, der erste wird entfernt; der
    zweite rutscht auf Platz 0, der Fall von Platz 1 hat keine Zeile mehr."""
    beide, _ = parse(HEADER + _row(phrases="Tisch fuer zwei") + _row(phrases="die 23"))
    namen = []
    for e in beide:
        case = _case(e)
        namen.append(f"{case['id']}_abholung.json")
        (eval_cases / namen[-1]).write_text(json.dumps(case), encoding="utf-8")
    nur_zweiter, _ = parse(HEADER + _row(phrases="die 23"))
    write_cases(nur_zweiter, tmp_path / "entwuerfe")
    err = capsys.readouterr().err
    assert namen[1] in err
    assert "no log row" in err


def test_unbekannte_spalte_wird_abgelehnt():
    """Codex PR #135: eine Zusatzspalte wie phone wurde nie geprueft."""
    text = (
        HEADER.replace("problems\n", "problems;phone\n")
        + _row().rstrip("\n")
        + ";0721 5551234\n"
    )
    _, errors = parse(text)
    assert errors and "phone" in errors[0]


def test_doppelte_spalte_wird_abgelehnt():
    text = (
        HEADER.replace("problems\n", "problems;phrases\n")
        + _row().rstrip("\n")
        + ";x\n"
    )
    _, errors = parse(text)
    assert errors and "phrases" in errors[0]


def test_loeschen_uebersteht_leerzeile_aus_leerzeichen(tmp_path, monkeypatch):
    """Codex PR #135: eine Zeile nur aus Leerzeichen brach das Loeschen ab."""
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(
        HEADER
        + _row(date="01.06.2026")
        + " ; ; ; ; ; ; ; \n"
        + _row(date="20.09.2026"),
        encoding="utf-8",
    )
    assert main([str(csv_file), "--frist-tage", "90", "--loeschen"]) == 0
    entries, _ = parse(csv_file.read_text(encoding="utf-8-sig"))
    assert [e.day for e in entries] == [date(2026, 9, 20)]


def test_ganze_minute_weg_meldet_durchgesehenen_fall(tmp_path, eval_cases, capsys):
    """Codex PR #135: faellt der einzige Anruf einer Minute weg, darf sein
    durchgesehener Fall nicht still aktiv bleiben."""
    csv_file = tmp_path / "protokoll.csv"
    entw = tmp_path / "entwuerfe"
    csv_file.write_text(
        HEADER + _row(time="18:00") + _row(time="19:00"), encoding="utf-8"
    )
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    erster = next(p for p in entw.iterdir() if p.name.startswith("protokoll_"))
    case = json.loads(erster.read_text(encoding="utf-8"))
    del case["review"]
    (eval_cases / erster.name).write_text(json.dumps(case), encoding="utf-8")
    capsys.readouterr()
    # Der Anruf dieses Falls verschwindet, der andere bleibt.
    rest = [_row(time="18:00"), _row(time="19:00")]
    for zeile in rest:
        csv_file.write_text(HEADER + zeile, encoding="utf-8")
        main([str(csv_file), "--cases", str(entw)])
    err = capsys.readouterr().err
    assert erster.name in err


def test_ueberlauf_in_sonst_leerer_zeile_wird_gemeldet():
    """Codex PR #135: eine Zeile mit acht leeren Feldern und einem neunten Wert
    galt als Leerzeile und wurde nie geprueft."""
    _, errors = parse(HEADER + ";;;;;;;;07215551234\n")
    assert errors and "more fields" in errors[0]


@pytest.mark.parametrize("value", ["1e308", "07215551234", "600"])
def test_unplausible_dauer_wird_abgelehnt(value):
    """Codex PR #135: eine endliche, aber unsinnige Dauer verdarb die Baseline."""
    _, errors = parse(HEADER + _row(duration_min=value))
    assert errors and "duration" in errors[0], value


def test_letzter_tag_weg_meldet_durchgesehenen_fall(tmp_path, eval_cases, capsys):
    """Codex PR #135: faellt der einzige Anruf am Rand des Zeitraums weg, lag
    sein Datum ausserhalb der neuen Grenzen und blieb still."""
    csv_file = tmp_path / "protokoll.csv"
    entw = tmp_path / "entwuerfe"
    csv_file.write_text(
        HEADER + _row(date="20.09.2026") + _row(date="24.09.2026"), encoding="utf-8"
    )
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    letzter, _ = parse(HEADER + _row(date="24.09.2026"))
    name = next(
        p.name
        for p in entw.iterdir()
        if p.name.startswith(
            _case(
                letzter[0], (tmp_path / ".call_log_salt").read_text(encoding="utf-8")
            )["id"]
        )
    )
    case = json.loads((entw / name).read_text(encoding="utf-8"))
    del case["review"]
    (eval_cases / name).write_text(json.dumps(case), encoding="utf-8")
    capsys.readouterr()
    csv_file.write_text(HEADER + _row(date="20.09.2026"), encoding="utf-8")
    main([str(csv_file), "--cases", str(entw)])
    assert name in capsys.readouterr().err


def test_gleicher_anruf_mit_anderer_dauer_ist_ein_zweiter_anruf():
    """Codex PR #135: die Dauer unterscheidet zwei Anrufe derselben Minute."""
    entries, _ = parse(HEADER + _row(duration_min="2") + _row(duration_min="5"))
    assert _case(entries[0])["id"] != _case(entries[1])["id"]


@pytest.mark.parametrize(
    "text",
    [
        "Hauptstrasse ein und zwanzig",
        "Kaiserstrasse drei und vierzig",
        "Am Stadtgarten hundert drei",
    ],
)
def test_adresse_mit_getrennten_zahlwoertern(text):
    """Codex PR #135: die Spracherkennung schreibt "ein und zwanzig" getrennt;
    die Zahlwoerter werden vor der Adresspruefung zusammengezogen."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "address" in errors[0], text


def test_getrennte_zahlwoerter_ohne_adresse_bleiben_erlaubt():
    _, errors = parse(HEADER + _row(phrases="zwei und zwanzig Leute am Freitag"))
    assert errors == []


def _durchsehen(entw: Path, eval_cases: Path) -> list[str]:
    """Alle Entwuerfe als durchgesehene Faelle nach evals/cases legen."""
    namen = []
    for p in sorted(entw.glob("protokoll_*.json")):
        case = json.loads(p.read_text(encoding="utf-8"))
        del case["review"]
        (eval_cases / p.name).write_text(json.dumps(case), encoding="utf-8")
        p.unlink()
        namen.append(p.name)
    return namen


def test_eingefuegter_anruf_derselben_minute_wird_gemeldet(
    tmp_path, eval_cases, capsys
):
    """Codex PR #135: ein nachgetragener Anruf vor zwei durchgesehenen derselben
    Minute verschiebt die Reihenfolge; die Faelle haengen dann still an anderen
    Anrufen."""
    csv_file = tmp_path / "protokoll.csv"
    entw = tmp_path / "entwuerfe"
    a = _row(phrases="die 23 bitte")
    b = _row(phrases="zweimal die 12")
    csv_file.write_text(HEADER + a + b, encoding="utf-8")
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    namen = _durchsehen(entw, eval_cases)
    assert len(namen) == 2
    capsys.readouterr()
    csv_file.write_text(HEADER + _row(phrases="einmal die 7") + a + b, encoding="utf-8")
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    err = capsys.readouterr().err
    assert all(n in err for n in namen), err
    assert "same hour" in err


def test_unveraenderter_anruf_meldet_keine_verschiebung(tmp_path, eval_cases, capsys):
    csv_file = tmp_path / "protokoll.csv"
    entw = tmp_path / "entwuerfe"
    csv_file.write_text(HEADER + _row(phrases="die 23 bitte"), encoding="utf-8")
    main([str(csv_file), "--cases", str(entw)])
    _durchsehen(entw, eval_cases)
    capsys.readouterr()
    main([str(csv_file), "--cases", str(entw)])
    main([str(csv_file), "--cases", str(entw)])
    assert capsys.readouterr().err == ""


def test_kaputtes_id_verzeichnis_bleibt_erhalten(tmp_path, eval_cases, capsys):
    """Codex PR #135: ein unlesbares .call_log_ids.json wurde still durch ein
    neues ersetzt; die IDs geloeschter Anrufe waren damit fuer immer weg."""
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(), encoding="utf-8")
    ids = tmp_path / ".call_log_ids.json"
    ids.write_text('{"abc": "2026-09-2', encoding="utf-8")
    assert main([str(csv_file), "--cases", str(tmp_path / "entwuerfe")]) == 2
    assert "ID directory" in capsys.readouterr().err
    assert ids.read_text(encoding="utf-8") == '{"abc": "2026-09-2'


def test_kaputtes_id_verzeichnis_stoppt_auch_das_loeschen(tmp_path, monkeypatch):
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = _alt_und_neu(tmp_path)
    vorher = csv_file.read_text(encoding="utf-8")
    ids = tmp_path / ".call_log_ids.json"
    ids.write_text("[1, 2", encoding="utf-8")
    assert main([str(csv_file), "--frist-tage", "90", "--loeschen"]) == 2
    assert csv_file.read_text(encoding="utf-8") == vorher
    assert ids.read_text(encoding="utf-8") == "[1, 2"


@pytest.mark.parametrize(
    "text",
    [
        "Hauptstrasse tausend",
        "Kaiserstrasse zweitausend drei",
        "meine Adresse ist Lindenblick tausend zwei hundert",
    ],
)
def test_adresse_mit_hausnummer_ab_tausend(text):
    """Codex PR #135: der Zahlenleser der Karte endet bei 999; Hausnummern
    koennen groesser sein."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "address" in errors[0], text


@pytest.mark.parametrize("inhalt", ["", "   \n", "kurz", "g" * 32])
def test_kaputtes_salz_bricht_ab(tmp_path, eval_cases, capsys, inhalt):
    """Codex PR #135: ein leeres Salz machte die IDs wieder berechenbar; ein
    neues wuerde alle IDs aendern. Also abbrechen, nichts schreiben."""
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(), encoding="utf-8")
    (tmp_path / ".call_log_salt").write_text(inhalt, encoding="utf-8")
    entw = tmp_path / "entwuerfe"
    assert main([str(csv_file), "--cases", str(entw)]) == 2
    assert "Salt" in capsys.readouterr().err
    assert not entw.exists() or not any(entw.iterdir())
    assert (tmp_path / ".call_log_salt").read_text(encoding="utf-8") == inhalt


def test_loeschen_ersetzt_die_csv_erst_nach_vollstaendigem_schreiben(
    tmp_path, monkeypatch
):
    """Codex PR #135: bricht das Schreiben ab, darf die einzige CSV nicht leer
    oder halb zurueckbleiben."""
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = _alt_und_neu(tmp_path)
    vorher = csv_file.read_text(encoding="utf-8")

    def kaputt(self, *args, **kwargs):
        # Wie die echte Methode: erst leeren, dann scheitert das Schreiben.
        open(self, "w").close()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_text", kaputt)
    with pytest.raises(OSError):
        main([str(csv_file), "--frist-tage", "90", "--loeschen"])
    monkeypatch.undo()
    assert csv_file.read_text(encoding="utf-8") == vorher


@pytest.mark.parametrize(
    "text",
    [
        "Hauptstrasse Nr. 12",
        "Kaiser Strasse Nummer 12",
        "Lindenweg Nr 3a",
        "Am Stadtgarten Nr. 5",
    ],
)
def test_adresse_mit_nr_vor_der_hausnummer(text):
    """Codex PR #135: "Nr." oder "Nummer" zwischen Strasse und Hausnummer."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors and "address" in errors[0], text


@pytest.mark.parametrize("text", ["die Nr. 23 bitte", "Nummer 12 zweimal"])
def test_nummer_der_karte_ist_keine_adresse(text):
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors == [], text


def test_salz_als_ordner_gibt_meldung_statt_absturz(tmp_path, eval_cases, capsys):
    """Codex PR #135: ein nicht lesbares Salz (Rechte, Ordner, E/A-Fehler) gab
    einen Traceback statt Exit 2."""
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(), encoding="utf-8")
    (tmp_path / ".call_log_salt").mkdir()
    assert main([str(csv_file), "--cases", str(tmp_path / "entwuerfe")]) == 2
    assert "Salt" in capsys.readouterr().err


def test_loeschen_raeumt_verzeichnis_auch_ohne_alte_zeilen(tmp_path, monkeypatch):
    """Codex PR #135: eine von Hand entfernte Zeile hat in der CSV nichts
    Altes mehr; ihr Eintrag im ID-Verzeichnis muss trotzdem ablaufen."""
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(date="20.09.2026"), encoding="utf-8")
    ids = tmp_path / ".call_log_ids.json"
    ids.write_text(
        json.dumps({"alt": {"day": "2026-05-01"}, "neu": {"day": "2026-09-20"}}),
        encoding="utf-8",
    )
    assert main([str(csv_file), "--frist-tage", "90", "--loeschen"]) == 0
    assert set(json.loads(ids.read_text(encoding="utf-8"))) == {"neu"}


@pytest.mark.parametrize("expected", [[], "kaputt", None, 3])
def test_durchgesehener_fall_mit_falschem_expected_wird_gemeldet(
    tmp_path, eval_cases, capsys, expected
):
    """Codex PR #135: ein durchgesehener Fall mit expected als Liste, Text oder
    null gab einen Traceback statt einer Meldung."""
    entries, _ = parse(HEADER + _row())
    case = _case(entries[0])
    case["expected"] = expected
    name = f"{case['id']}_abholung.json"
    (eval_cases / name).write_text(json.dumps(case), encoding="utf-8")
    write_cases(entries, tmp_path / "entwuerfe")
    assert "Case not readable" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        "am Freitag die 23",
        "Tisch am Freitag den 25.09. um 19 Uhr",
        "vier Personen am Samstag gegen 19.30",
        "zum Abholen um halb acht zwei Pizzen",
        "Lieferung nach Weststadt, zwei Pizza",
        "wir wohnen in der Weststadt, zwei Pizza bitte",
        "am Sonntag fuer 4 Personen",
        "im Oktober 12 Leute",
    ],
)
def test_alltagssaetze_sind_keine_adresse(text):
    """Eigenes Review PR #135: Wochentag, Datum, Uhrzeit, Menge und Nummer der
    Karte nach "am", "zum", "in der" oder "wohnen" galten als Hausnummer; die
    ganze Datei war rot."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors == [], text


def test_komma_trennt_gesprochene_zahlen():
    """Eigenes Review PR #135: docs/17 sagt, ein Komma trennt Nummern der
    Karte; das Komma fiel vor dem Zaehlen weg."""
    _, errors = parse(HEADER + _row(phrases="hundertzwanzig, hundertdreissig"))
    assert errors == []


@pytest.mark.parametrize(
    "text",
    ["zum Abholen Nummer 12 bitte", "im Menue Nummer 12", "am Freitag Nr. 7"],
)
def test_nummer_der_karte_nach_praeposition_ist_keine_adresse(text):
    """Codex PR #135: "Nr."/"Nummer" nur hinter einem Strassennamen streichen,
    sonst wird aus einer Bestellung eine Adresse."""
    _, errors = parse(HEADER + _row(phrases=text))
    assert errors == [], text


def test_same_content_in_other_hours_is_not_named():
    entries, _ = parse(HEADER + _row() + _row(time="19") + _row(date="25.09.2026"))
    assert "typed twice" not in report(entries)


@pytest.mark.parametrize("day", ["2026", "kein-datum", 20260924])
def test_id_verzeichnis_mit_falschem_datum_bleibt_erhalten(
    tmp_path, eval_cases, capsys, day
):
    """Codex PR #135: ein Datum, das keines ist, wurde still angenommen."""
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(), encoding="utf-8")
    ids = tmp_path / ".call_log_ids.json"
    inhalt = json.dumps({"abc": {"day": day}})
    ids.write_text(inhalt, encoding="utf-8")
    assert main([str(csv_file), "--cases", str(tmp_path / "entwuerfe")]) == 2
    assert "ID directory" in capsys.readouterr().err
    assert ids.read_text(encoding="utf-8") == inhalt


@posix_mode
def test_loeschen_behaelt_die_dateirechte(tmp_path, monkeypatch):
    """Codex PR #135: die neue CSV bekam die Rechte der umask statt der alten."""
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = _alt_und_neu(tmp_path)
    csv_file.chmod(0o600)
    assert main([str(csv_file), "--frist-tage", "90", "--loeschen"]) == 0
    assert csv_file.stat().st_mode & 0o777 == 0o600


@posix_mode
def test_salz_und_verzeichnis_nur_fuer_den_eigentuemer(tmp_path, eval_cases):
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(), encoding="utf-8")
    assert main([str(csv_file), "--cases", str(tmp_path / "entwuerfe")]) == 0
    for name in (".call_log_salt", ".call_log_ids.json"):
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o600, name


# T-11.4 (docs/09 §1 L15): the log keeps the hour of a call, not the minute.

SALT = "ab" * 16


def _minute_id(minute: str, ordinal: int = 0) -> str:
    """The case ID as the script built it before T-11.4, from the minute."""
    key = f"{SALT}|2026-09-24 {minute}|{ordinal}"
    return "protokoll_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


@pytest.mark.parametrize(
    ("value", "hour"),
    [("18", 18), ("18 Uhr", 18), ("9", 9), ("09 uhr", 9), ("18:42", 18), ("9.05", 9)],
)
def test_time_is_read_as_the_hour(value, hour):
    entries, errors = parse(HEADER + _row(time=value))
    assert errors == []
    assert entries[0].hour == hour


@pytest.mark.parametrize("value", ["24", "18:60", "abends", "18 Uhr 42", "-1"])
def test_impossible_time_is_rejected(value):
    _, errors = parse(HEADER + _row(time=value))
    assert len(errors) == 1
    assert "is no hour" in errors[0]


def test_two_bare_calls_in_one_hour_count_twice():
    """Without the minute two rows without free text look alike; they are two
    calls ("frage", "erledigt"), not one typed twice."""
    bare = _row(intent="frage", phrases="", items="", problems="")
    entries, errors = parse(HEADER + bare + bare)
    assert errors == []
    assert len(entries) == 2
    text = report(entries)
    assert "Calls: 2 on 1 days" in text
    assert "typed twice" not in text


def test_minute_is_cut_to_the_hour_in_the_csv(tmp_path, capsys):
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(
        HEADER + _row(time="18:42") + _row(time="9.05", intent="frage"),
        encoding="utf-8",
    )
    assert main([str(csv_file)]) == 0
    assert csv_file.read_text(encoding="utf-8-sig") == (
        HEADER + _row(time="18") + _row(time="9", intent="frage")
    )
    assert "cut to the hour: 2" in capsys.readouterr().out
    # A plain run makes no salt: without one no case ID was ever handed out.
    assert not (tmp_path / ".call_log_salt").exists()
    before = csv_file.stat().st_mtime_ns
    assert main([str(csv_file)]) == 0
    assert csv_file.stat().st_mtime_ns == before
    assert "cut to the hour" not in capsys.readouterr().out


@pytest.mark.parametrize("with_known", [True, False])
def test_cut_keeps_the_row_of_a_reviewed_case(tmp_path, eval_cases, capsys, with_known):
    """A case reviewed under its minute ID keeps its row once the minute is
    gone: no second draft, no orphan report, on this run or the next. Also when
    the ID directory never saw it."""
    csv_file = tmp_path / "protokoll.csv"
    entw = tmp_path / "entwuerfe"
    (tmp_path / ".call_log_salt").write_text(SALT, encoding="utf-8")
    other = _row(time="18:05", intent="reservierung", phrases="Tisch fuer zwei")
    csv_file.write_text(HEADER + other + _row(time="18:42"), encoding="utf-8")
    entry = parse(HEADER + _row(time="18:42"))[0][0]
    old = _minute_id("18:42")
    case = _case(entry, SALT)
    case["id"] = old
    del case["review"]
    (eval_cases / f"{old}_abholung.json").write_text(json.dumps(case), encoding="utf-8")
    if with_known:
        known = {
            old.removeprefix("protokoll_"): {
                "day": "2026-09-24",
                "fp": call_log._fingerprint(entry, SALT),
            }
        }
        (tmp_path / ".call_log_ids.json").write_text(
            json.dumps(known), encoding="utf-8"
        )
    for _ in range(2):
        assert main([str(csv_file), "--cases", str(entw)]) == 0
        assert capsys.readouterr().err == ""
        drafts = [p.name for p in entw.iterdir()]
        assert len(drafts) == 1
        assert drafts[0].endswith("_reservierung.json")
    ids = json.loads((tmp_path / ".call_log_ids.json").read_text(encoding="utf-8"))
    assert old.removeprefix("protokoll_") not in ids
    assert [v["was"] for v in ids.values() if "was" in v] == [
        old.removeprefix("protokoll_")
    ]


def test_cut_still_reports_a_row_changed_since_review(tmp_path, eval_cases, capsys):
    """The mapping keeps the fingerprint of the reviewed row: a correction made
    before the cut still shows up."""
    csv_file = tmp_path / "protokoll.csv"
    (tmp_path / ".call_log_salt").write_text(SALT, encoding="utf-8")
    csv_file.write_text(HEADER + _row(time="18:42"), encoding="utf-8")
    old = _minute_id("18:42")
    case = _case(parse(HEADER + _row(time="18:42"))[0][0], SALT)
    del case["review"]
    name = f"{old}_abholung.json"
    (eval_cases / name).write_text(json.dumps(case), encoding="utf-8")
    known = {old.removeprefix("protokoll_"): {"day": "2026-09-24", "fp": "0" * 10}}
    (tmp_path / ".call_log_ids.json").write_text(json.dumps(known), encoding="utf-8")
    assert main([str(csv_file), "--cases", str(tmp_path / "entwuerfe")]) == 0
    err = capsys.readouterr().err
    assert name in err
    assert "changed" in err


def test_cut_keeps_two_calls_of_one_hour_with_the_same_content(
    tmp_path, eval_cases, capsys
):
    """Codex PR #135 under the hour: two calls at 18:05 and 18:50 with the same
    wording stay two after the cut, and the second keeps its reviewed case."""
    csv_file = tmp_path / "protokoll.csv"
    (tmp_path / ".call_log_salt").write_text(SALT, encoding="utf-8")
    csv_file.write_text(
        HEADER + _row(time="18:05") + _row(time="18:50"), encoding="utf-8"
    )
    old = _minute_id("18:50")
    case = _case(parse(HEADER + _row(time="18:50"))[0][0], SALT)
    del case["review"]
    name = f"{old}_abholung.json"
    (eval_cases / name).write_text(json.dumps(case), encoding="utf-8")
    entw = tmp_path / "entwuerfe"
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    assert capsys.readouterr().err == ""
    # The first call has no reviewed case and gets its draft; the second none.
    assert len(list(entw.iterdir())) == 1


def test_broken_salt_stops_the_cut(tmp_path, capsys):
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(time="18:42"), encoding="utf-8")
    (tmp_path / ".call_log_salt").write_text("kaputt", encoding="utf-8")
    assert main([str(csv_file)]) == 2
    assert "Salt" in capsys.readouterr().err
    assert csv_file.read_text(encoding="utf-8") == HEADER + _row(time="18:42")


def test_cut_maps_the_second_call_of_a_minute(tmp_path, eval_cases, capsys):
    """The old ID counted the calls within the minute: the second call of 18:42
    was place 1, and its reviewed case must be found under that ID."""
    csv_file = tmp_path / "protokoll.csv"
    entw = tmp_path / "entwuerfe"
    (tmp_path / ".call_log_salt").write_text(SALT, encoding="utf-8")
    first = _row(time="18:42", phrases="die 7 bitte")
    second = _row(time="18:42")
    csv_file.write_text(HEADER + first + second, encoding="utf-8")
    old = _minute_id("18:42", 1)
    case = _case(parse(HEADER + second)[0][0], SALT)
    del case["review"]
    # Reviewed before the cut: its draft carried the minute ID, in name and field.
    case["id"] = old
    (eval_cases / f"{old}_abholung.json").write_text(json.dumps(case), encoding="utf-8")
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    assert capsys.readouterr().err == ""
    entries, _ = parse(csv_file.read_text(encoding="utf-8-sig"))
    first_id = call_log.case_id(entries[0], SALT)
    assert [p.name for p in entw.iterdir()] == [f"{first_id}_abholung.json"]


def test_mapping_again_after_a_stopped_run_keeps_the_fingerprint(eval_cases):
    """A run that saved the directory but stopped before the cut of the CSV
    maps the same rows again; the fingerprint of the review must survive."""
    entry = parse(HEADER + _row(time="18:42"))[0][0]
    old = _minute_id("18:42").removeprefix("protokoll_")
    (eval_cases / f"protokoll_{old}_abholung.json").write_text("{}", encoding="utf-8")
    known = {old: {"day": "2026-09-24", "fp": "0" * 10}}
    assert call_log._remap([entry], SALT, known) is True
    assert call_log._remap([entry], SALT, known) is False
    assert [v["fp"] for v in known.values()] == ["0" * 10]


def test_a_reviewed_case_is_found_by_its_id_when_renamed_or_in_a_subfolder(
    tmp_path, eval_cases
):
    """#983, point 3 of the review of PR #135: a reviewed case was told by its
    file name, so a renamed one or one in a subfolder got its draft again."""
    csv_file = tmp_path / "protokoll.csv"
    entw = tmp_path / "entwuerfe"
    csv_file.write_text(HEADER + _row(), encoding="utf-8")
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    (draft,) = entw.glob("protokoll_*.json")
    case = json.loads(draft.read_text(encoding="utf-8"))
    del case["review"]
    (eval_cases / "pickup").mkdir()
    (eval_cases / "pickup" / "abholung_0099_from_the_log.json").write_text(
        json.dumps(case), encoding="utf-8"
    )
    draft.unlink()
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    assert list(entw.glob("protokoll_*.json")) == []


def test_an_orphaned_case_is_reported_once(tmp_path, eval_cases, capsys):
    """#983, point 4: the place check and the directory check both named a
    reviewed case whose call dropped out."""
    csv_file = tmp_path / "protokoll.csv"
    entw = tmp_path / "entwuerfe"
    first, second = _row(phrases="die 23 bitte"), _row(phrases="zweimal die 12")
    csv_file.write_text(HEADER + first + second, encoding="utf-8")
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    assert len(_durchsehen(entw, eval_cases)) == 2
    capsys.readouterr()
    csv_file.write_text(HEADER + first, encoding="utf-8")
    assert main([str(csv_file), "--cases", str(entw)]) == 0
    err = capsys.readouterr().err
    assert err.count("no log row") == 1, err


def test_english_option_names_work_like_the_german_ones(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(call_log, "_today", lambda: date(2026, 9, 24))
    csv_file = _alt_und_neu(tmp_path)
    assert main([str(csv_file), "--retention-days", "90", "--delete"]) == 0
    assert "Deleted: 1 entries" in capsys.readouterr().out


# The script on its own (#983 points 1 and 5): a fresh interpreter, since this
# one has long imported the settings and SQLAlchemy.
_REPO = Path(__file__).resolve().parents[2]


def _fresh(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # The .env in cwd is the source under test; the stack sets both in the environment.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("CALL_LOG_RETENTION_DAYS", "TEAM_PHONE")
    }
    env["PYTHONPATH"] = str(_REPO)
    return subprocess.run(
        [sys.executable, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize(
    ("line", "named"),
    [
        ("CALL_LOG_RETENTION_DAYS=", "CALL_LOG_RETENTION_DAYS"),
        ("TEAM_PHONE=07221 555", "TEAM_PHONE"),
    ],
)
def test_an_invalid_env_file_is_exit_2_with_the_setting_named(tmp_path, line, named):
    (tmp_path / ".env").write_text(line + "\n", encoding="utf-8")
    log = tmp_path / "log.csv"
    log.write_text(HEADER + _row(), encoding="utf-8")
    result = _fresh(tmp_path, "-m", "scripts.call_log", str(log))
    assert result.returncode == 2, result.stderr
    assert "Traceback" not in result.stderr
    assert named in result.stderr
    assert "environment or .env" in result.stderr


def test_a_period_on_the_command_line_needs_no_valid_env_file(tmp_path):
    (tmp_path / ".env").write_text("CALL_LOG_RETENTION_DAYS=\n", encoding="utf-8")
    log = tmp_path / "log.csv"
    log.write_text(HEADER + _row(), encoding="utf-8")
    result = _fresh(
        tmp_path, "-m", "scripts.call_log", str(log), "--retention-days", "90"
    )
    assert result.returncode == 0, result.stderr
    assert "Retention: 0 entries older than 90 days" in result.stdout


def test_the_script_imports_without_sqlalchemy(tmp_path):
    code = (
        "import sys\n"
        "sys.modules['sqlalchemy'] = None\n"
        "import scripts.call_log\n"
        "assert 'api.domain.menu.search' not in sys.modules\n"
    )
    result = _fresh(tmp_path, "-c", code)
    assert result.returncode == 0, result.stderr


def test_the_menu_package_names_stay_importable():
    """The lazy package still hands out its functions and submodules."""
    from api.domain.menu import (
        ItemNumber,
        is_sold_out,
        price_check,
        search_menu,
    )
    from api.domain.menu.items import is_sold_out as direct
    from api.domain.menu.numberwords import ItemNumber as number
    from api.domain.menu.search import search_menu as search

    assert (is_sold_out, ItemNumber, search_menu) == (direct, number, search)
    assert price_check.__name__ == "api.domain.menu.price_check"


# docs/24: on NTFS the file mode says nothing, the ACL decides who reads the log.


def test_windows_write_restricts_the_acl_before_content(tmp_path, monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        # The copy exists but is still empty when its ACL is set.
        assert Path(cmd[1]).read_text(encoding="utf-8") == ""
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(call_log.os, "name", "nt")
    monkeypatch.setenv("USERNAME", "maxi")
    monkeypatch.setenv("USERDOMAIN", "WORKBENCH")
    monkeypatch.setattr(call_log.subprocess, "run", fake_run)
    target = tmp_path / "protokoll.csv"
    call_log._replace(target, "data")
    assert calls == [
        [
            "icacls",
            str(tmp_path / "protokoll.csv.tmp"),
            "/inheritance:r",
            "/grant:r",
            "WORKBENCH\\maxi:F",
        ]
    ]
    assert target.read_text(encoding="utf-8") == "data"


def test_windows_acl_failure_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(call_log.os, "name", "nt")
    monkeypatch.setenv("USERNAME", "maxi")
    monkeypatch.setattr(
        call_log.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 5),
    )
    target = tmp_path / "protokoll.csv"
    with pytest.raises(OSError, match="icacls could not restrict"):
        call_log._replace(target, "data")
    assert list(tmp_path.iterdir()) == []


def test_windows_acl_failure_ends_the_run_cleanly(tmp_path, monkeypatch, capsys):
    """A failing icacls is an OSError the run reports, never a traceback."""
    monkeypatch.setattr(call_log.os, "name", "nt")
    monkeypatch.setenv("USERNAME", "maxi")
    monkeypatch.setattr(
        call_log.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 5),
    )
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(), encoding="utf-8")
    assert main([str(csv_file), "--cases", str(tmp_path / "entwuerfe")]) == 2
    assert "icacls could not restrict" in capsys.readouterr().err
    assert sorted(f.name for f in tmp_path.iterdir()) == ["protokoll.csv"]


def test_windows_without_username_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(call_log.os, "name", "nt")
    monkeypatch.delenv("USERNAME", raising=False)
    target = tmp_path / "protokoll.csv"
    with pytest.raises(OSError, match="USERNAME"):
        call_log._replace(target, "data")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS ACL, Windows only")
def test_salt_and_directory_acl_names_only_the_owner(tmp_path, eval_cases):
    csv_file = tmp_path / "protokoll.csv"
    csv_file.write_text(HEADER + _row(), encoding="utf-8")
    assert main([str(csv_file), "--cases", str(tmp_path / "entwuerfe")]) == 0
    user = os.environ["USERNAME"].lower()
    for name in (".call_log_salt", ".call_log_ids.json"):
        path = tmp_path / name
        out = subprocess.run(
            ["icacls", str(path)], capture_output=True, text=True, check=True
        ).stdout
        # Account names are localized (Everyone/Jeder): count the entries.
        entries = [line for line in out.splitlines() if ":(" in line]
        assert len(entries) == 1, out
        assert user in entries[0].lower(), out
        assert "(I)" not in entries[0], out
