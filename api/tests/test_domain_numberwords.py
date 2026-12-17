"""domain/menu/numberwords.py: deutsche Zahlwörter und Mengen (docs/11 §menu).

Der Rundlauf über 0 bis 199 und hundert weitere Werte benutzt einen eigenen,
unabhängig geschriebenen Sprecher (`sprich`). Er ist bewusst eine zweite
Implementierung: zwei getrennte Wege müssen zum selben Ergebnis kommen, sonst
prüfte der Test nur sich selbst. Dazu kommen die Fälle, die am Telefon wirklich
schiefgehen -- auseinandergeschriebene Zahlen, Ziffernfolgen, Artikel, Mengen
ohne Marker.
"""

import pytest

from api.domain.menu.numberwords import (
    MAX_VALUE,
    find_item_number,
    find_numbers,
    find_quantity,
    find_together,
    parse_cardinal,
)

EINER = [
    "null",
    "eins",
    "zwei",
    "drei",
    "vier",
    "fuenf",
    "sechs",
    "sieben",
    "acht",
    "neun",
]
ZEHNER = {
    2: "zwanzig",
    3: "dreissig",
    4: "vierzig",
    5: "fuenfzig",
    6: "sechzig",
    7: "siebzig",
    8: "achtzig",
    9: "neunzig",
}
TEENS = {
    10: "zehn",
    11: "elf",
    12: "zwoelf",
    13: "dreizehn",
    14: "vierzehn",
    15: "fuenfzehn",
    16: "sechzehn",
    17: "siebzehn",
    18: "achtzehn",
    19: "neunzehn",
}


def sprich(n: int) -> str:
    """Deutsche Schreibweise einer Zahl bis 999, unabhängig vom Modul unter Test."""
    if n < 10:
        return EINER[n]
    if n < 20:
        return TEENS[n]
    if n < 100:
        zehner, einer = divmod(n, 10)
        if einer == 0:
            return ZEHNER[zehner]
        return f"{'ein' if einer == 1 else EINER[einer]}und{ZEHNER[zehner]}"
    hunderter, rest = divmod(n, 100)
    kopf = f"{'ein' if hunderter == 1 else EINER[hunderter]}hundert"
    return kopf if rest == 0 else kopf + sprich(rest)


@pytest.mark.parametrize("zahl", range(200))
def test_rundlauf_null_bis_neunundneunzig_und_darueber(zahl):
    assert parse_cardinal(sprich(zahl)) == zahl


@pytest.mark.parametrize("zahl", range(200, MAX_VALUE + 1, 7))
def test_rundlauf_hunderter(zahl):
    assert parse_cardinal(sprich(zahl)) == zahl


@pytest.mark.parametrize("zahl", [0, 1, 7, 23, 47, 99, 100, 250, MAX_VALUE])
def test_ziffern_gelten_genauso(zahl):
    assert parse_cardinal(str(zahl)) == zahl


@pytest.mark.parametrize(
    ("text", "erwartet"),
    [
        ("fünf", 5),
        ("zwölf", 12),
        ("dreißig", 30),
        ("fünfundfünfzig", 55),
        ("Fünf", 5),
        ("DREIUNDZWANZIG", 23),
    ],
)
def test_umlaute_in_beiden_schreibweisen(text, erwartet):
    """Ob die Erkennung "fünf" oder "fuenf" liefert, ist Zufall."""
    assert parse_cardinal(text) == erwartet


@pytest.mark.parametrize(
    ("text", "erwartet"),
    [
        ("drei und zwanzig", 23),
        ("ein und zwanzig", 21),
        ("vierzig sieben", 47),
        ("zwei hundert", 200),
        ("zweihundert dreiundzwanzig", 223),
        ("sechszehn", 16),
        ("siebenzehn", 17),
        ("zwo", 2),
    ],
)
def test_formen_die_die_erkennung_liefert(text, erwartet):
    assert parse_cardinal(text) == erwartet


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "bitte",
        "dreiundzwanzig bitte",
        "die dreiundzwanzig",
        "tausend",
        "zwei drei",
    ],
)
def test_kein_treffer_ergibt_none(text):
    """Nie raten (CLAUDE.md §2 Regel 2): "zwei drei" ist zwei und drei, nicht 23."""
    assert parse_cardinal(text) is None


def test_ueber_der_obergrenze_gilt_nicht_mehr_als_zahlwort():
    assert parse_cardinal(str(MAX_VALUE + 1)) is None


@pytest.mark.parametrize(
    ("text", "erwartet"),
    [
        ("Nummer vierzig sieben", 47),
        ("Nr. 23", 23),
        ("die Nummer dreiundzwanzig bitte", 23),
        ("ich haette gern die dreiundzwanzig", 23),
        ("einmal die 23 bitte", 23),
        ("zweimal Nummer 5", 5),
    ],
)
def test_gerichtnummer_im_satz(text, erwartet):
    assert find_item_number(text) == erwartet


@pytest.mark.parametrize(
    "text",
    ["ich haette gern etwas", "zwei und die fuenf", "die 12 oder die 14"],
)
def test_mehrdeutige_oder_fehlende_nummer_ergibt_none(text):
    """Zwei Zahlen ohne Marker: welche das Gericht ist, steht nicht fest."""
    assert find_item_number(text) is None


def test_marker_schlaegt_die_erste_zahl():
    assert find_item_number("zwei Portionen von Nummer dreiundzwanzig") == 23


@pytest.mark.parametrize(
    ("text", "erwartet"),
    [
        ("zweimal die Fruehlingsrollen", 2),
        ("einmal bitte", 1),
        ("2x die 23", 2),
        ("2 x Nummer 5", 2),
        ("drei Portionen", 3),
        ("zwei Stueck", 2),
        ("zwei Stück", 2),
        ("dreimal", 3),
        ("zwanzigmal", 20),
    ],
)
def test_menge_mit_marker(text, erwartet):
    assert find_quantity(text) == erwartet


@pytest.mark.parametrize(
    "text",
    ["die dreiundzwanzig", "Nummer 23", "ich haette gern die 5", ""],
)
def test_menge_ohne_marker_ergibt_none(text):
    """Eine nackte Zahl ist ein Gericht, keine Menge. Die Voreinstellung setzt
    der Aufrufer, nicht dieses Modul."""
    assert find_quantity(text) is None


@pytest.mark.parametrize(
    ("text", "erwartet"),
    [
        ("ein Tisch fuer vier Personen", [4]),
        ("eine Frage bitte", []),
        ("zwei drei", [2, 3]),
        ("die 12 oder die 14", [12, 14]),
        # "einmal"/"zweimal" sind Mengen, keine genannten Zahlen - dafuer find_quantity
        ("einmal 23 und zweimal 47", [23, 47]),
        ("nichts davon", []),
    ],
)
def test_alle_zahlen_im_satz(text, erwartet):
    """Der bloße Artikel zaehlt nicht mit, sonst faende sich in fast jedem Satz
    eine Eins."""
    assert find_numbers(text) == erwartet


# --- Codex-Review PR #105 ------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["Nummer 20, eine Portion", "Nummer 20 eine Portion", "die 40, zwei Portionen"],
)
def test_zahl_waechst_nicht_ueber_die_menge_hinweg(text):
    """P1: "Nummer 20, eine Portion" ergab 21 - die Regel fuer ziffernweise
    gesprochene Zahlen ("vierzig sieben") griff ueber das Komma und ueber den
    Artikel der Mengenangabe hinweg. Falsches Gericht und absurde Menge."""
    nummer = find_item_number(text)
    menge = find_quantity(text)

    assert nummer in (20, 40)
    assert menge in (1, 2)
    assert nummer != menge


@pytest.mark.parametrize(
    ("text", "erwartet"),
    [
        ("die ein und zwanzig", 21),
        ("ich haette gern die ein und dreissig", 31),
    ],
)
def test_artikel_der_eine_zahl_beginnt_zaehlt_mit(text, erwartet):
    """P1: "ein" wurde als Artikel verworfen, bevor jemand geprueft hat, ob es
    eine Zahl beginnt - "die ein und zwanzig" wurde so zur 20."""
    assert find_item_number(text) == erwartet
    assert find_numbers(text) == [erwartet]


@pytest.mark.parametrize(
    ("text", "nummer", "menge"),
    [
        ("2 x die 23", 23, 2),
        ("drei Portionen von der 23", 23, 3),
        ("zweimal die dreiundzwanzig", 23, 2),
    ],
)
def test_eine_menge_macht_die_bestellung_nicht_mehrdeutig(text, nummer, menge):
    """P2: die Menge zaehlte als zweite Zahl, also galt die Bestellung als
    mehrdeutig und der Gast wurde ohne Not zurueckgefragt."""
    assert find_item_number(text) == nummer
    assert find_quantity(text) == menge


# --- find_item_number_ref: Wert, Kartenschreibweise und Marker aus einer Stelle ---

from api.domain.menu.numberwords import find_item_number_ref  # noqa: E402


@pytest.mark.parametrize(
    ("text", "value", "card", "marked"),
    [
        ("Nummer 23a", 23, "23a", True),
        ("Nummer 23 a", 23, "23a", True),
        ("die 23A bitte", 23, "23a", False),
        ("Nummer 07", 7, "07", True),
        ("Nummer acht", 8, "8", True),
        ("Nr. 31b", 31, "31b", True),
        ("23a, nein, Nummer 23", 23, "23", True),
        ("die 23 aber scharf", 23, "23", False),
        ("2 x die 23", 23, "23", False),
    ],
)
def test_item_number_ref(text, value, card, marked):
    ref = find_item_number_ref(text)
    assert ref is not None
    assert (ref.value, ref.text, ref.marked) == (value, card, marked)


@pytest.mark.parametrize(
    "text", ["zwei Frühlingsrollen, Nummer weiß ich nicht", "Nummer", "23 und 47"]
)
def test_item_number_ref_ohne_eindeutige_nummer(text):
    ref = find_item_number_ref(text)
    assert ref is None or not ref.marked


# --- Zwei ausdrueckliche Nummern: keine waehlen (Codex PR #117, P1) ---------------

from api.domain.menu.numberwords import find_marked_item_numbers  # noqa: E402


@pytest.mark.parametrize(
    "text",
    ["Nummer 23, nein, Nummer 24", "Nummer 23 oder Nummer 24", "Nr. 5 und Nr. 6"],
)
def test_zwei_markierte_nummern_ergeben_keine(text):
    assert find_item_number_ref(text) is None


def test_zwei_markierte_nummern_werden_beide_gemeldet():
    refs = find_marked_item_numbers("Nummer 23, nein, Nummer 24a")
    assert [r.text for r in refs] == ["23", "24a"]


def test_dieselbe_nummer_zweimal_ist_eindeutig():
    ref = find_item_number_ref("Nummer 23, ja genau, Nummer 23")
    assert ref is not None and ref.text == "23" and ref.marked


@pytest.mark.parametrize(
    ("text", "card"),
    [
        ("Nummer 23h", "23h"),
        ("Nummer 23ab", "23ab"),
        ("Nummer 23 h", "23h"),
    ],
)
def test_ungueltige_endung_macht_die_nummer_ungueltig(text, card):
    """Codex PR #117: eine unbekannte Endung wird nie abgeschnitten."""
    ref = find_item_number_ref(text)
    assert ref is not None and ref.text == card and ref.valid is False


@pytest.mark.parametrize(
    "text", ["die 23h", "einmal 7up bitte", "das ist 5mg Zucker", "das ist 5g Zucker"]
)
def test_ohne_marker_ist_eine_unsaubere_form_keine_nummer(text):
    """Without "Nummer", "23h" or "7up" is text, not a named card number.

    It must never become the 23 - but the ladder should not ask for a number
    the guest never said either: search_menu finds the alias "7up" via the
    name (review PR #117).
    """
    assert find_item_number_ref(text) is None
    assert find_item_number(text) is None


@pytest.mark.parametrize(
    "text", ["Nummer 23a", "Nummer 23", "Nummer 23 bitte", "2x die 23"]
)
def test_gueltige_nummern_bleiben_gueltig(text):
    ref = find_item_number_ref(text)
    assert ref is not None and ref.valid is True


def test_gleiche_nummer_in_zwei_schreibweisen_ist_eine():
    """Codex PR #117: "Nummer 07 oder Nummer 7" ist dieselbe Nummer."""
    refs = find_marked_item_numbers("Nummer 07 oder Nummer 7")
    assert len(refs) == 1
    assert find_item_number_ref("Nummer 07 oder Nummer 7") is not None


@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("Nummer 23 oder 24", ["23", "24"]),
        ("Nummer 23, nein 24", ["23", "24"]),
        ("Nummer 23, nein, vierundzwanzig", ["23", "24"]),
    ],
)
def test_ein_marker_mit_alternative_ergibt_beide(text, cards):
    """Codex PR #117: die zweite Zahl hinter einem einzigen "Nummer" nicht verlieren."""
    assert [r.text for r in find_marked_item_numbers(text)] == cards
    assert find_item_number_ref(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "zwei Nummer 23",
        "Nummer 23 zweimal",
        "Nummer 23, zwei Portionen",
        "Nummer 23 bitte",
    ],
)
def test_menge_neben_markierter_nummer_bleibt_eindeutig(text):
    ref = find_item_number_ref(text)
    assert ref is not None and ref.text == "23"


def test_x_an_der_markierten_nummer_ist_keine_endung():
    """Codex PR #117: "Nummer 23x" ist keine Kartennummer - ungueltig statt still 23."""
    ref = find_item_number_ref("Nummer 23x")
    assert ref is not None and ref.text == "23x" and ref.valid is False


def test_x_ohne_marker_ist_menge_und_keine_nummer():
    """ "die 23x" ohne Marker: 23 mal - aber welches Gericht? Keine Nummer."""
    assert find_item_number_ref("die 23x") is None


def test_x_als_menge_bleibt_menge():
    ref = find_item_number_ref("2x die 23")
    assert ref is not None and ref.text == "23" and ref.valid is True


def test_abgesetztes_x_nach_markierter_nummer_ist_ungueltig():
    """Codex PR #117: "Nummer 23 x" ist nicht die 23."""
    ref = find_item_number_ref("Nummer 23 x")
    assert ref is not None and ref.text == "23x" and ref.valid is False


@pytest.mark.parametrize(
    "text",
    ["Nummer 23 mit 2 Soßen", "Nummer 23 um 12 Uhr", "Nummer 23 für 4 Personen"],
)
def test_zahl_ohne_korrekturwort_ist_keine_alternative(text):
    """Codex PR #117: nur "oder", "nein" & Co. machen eine zweite Zahl zur Wahl."""
    ref = find_item_number_ref(text)
    assert ref is not None and ref.text == "23" and ref.valid is True


@pytest.mark.parametrize(
    "text",
    [
        "Nummer 23 oder 24",
        "Nummer 23, nein 24",
        "Nummer 23 bzw. 24",
        "Nummer 23, lieber 24",
    ],
)
def test_korrekturwort_macht_die_zweite_zahl_zur_alternative(text):
    assert [r.text for r in find_marked_item_numbers(text)] == ["23", "24"]


@pytest.mark.parametrize(
    ("text", "cards"),
    [("Nummer zwei drei", ["2", "3"]), ("Nummer 23 24", ["23", "24"])],
)
def test_direkt_folgende_zahl_ist_alternative(text, cards):
    """Codex PR #117: zwei Zahlen direkt hintereinander - nicht die erste nehmen."""
    assert [r.text for r in find_marked_item_numbers(text)] == cards
    assert find_item_number_ref(text) is None


@pytest.mark.parametrize(
    "text", ["Nummer 23 mit 2 oder 3 Soßen", "Nummer 23 mit 2 Soßen oder 3 Dips"]
)
def test_korrekturwort_zwischen_anderen_zahlen_verbindet_nicht(text):
    """Codex PR #117: das "oder" gehoert zu den Sossen, nicht zur 23."""
    ref = find_item_number_ref(text)
    assert ref is not None and ref.text == "23"


@pytest.mark.parametrize(
    ("text", "cards"),
    [("Nummer 23 und 24", ["23", "24"]), ("Nummer 23, 24", ["23", "24"])],
)
def test_aufzaehlung_hinter_einem_marker(text, cards):
    """Codex PR #117: eine zweite Nummer per "und" oder Komma nie verschlucken."""
    assert [r.text for r in find_marked_item_numbers(text)] == cards
    assert find_item_number_ref(text) is None


def test_zusammengesetzte_zahl_bleibt_eine():
    ref = find_item_number_ref("Nummer drei und zwanzig")
    assert ref is not None and ref.text == "23"


@pytest.mark.parametrize("text", ["Nummer 1000 und 23", "Nummer 1000", "Nr. 5000, 23"])
def test_markierte_nummer_ausserhalb_des_bereichs_bleibt_ungueltig(text):
    """Codex PR #117: keine spaetere Zahl rueckt nach, wenn die markierte ungueltig ist."""
    ref = find_item_number_ref(text)
    assert (
        ref is not None and ref.valid is False and ref.text.startswith(("1000", "5000"))
    )


@pytest.mark.parametrize(
    "text", ["die Nummer ist 23", "ich meine Nummer die 23", "Nummer war 23"]
)
def test_fuellwort_zwischen_marker_und_zahl(text):
    """Codex PR #117: natuerliche Saetze mit "ist"/"die" hinter "Nummer"."""
    ref = find_item_number_ref(text)
    assert ref is not None and ref.text == "23" and ref.marked


@pytest.mark.parametrize(
    "text", ["Nummer 23, äh, 24", "Nummer 23 ähm 24", "Nummer 23 hm 24"]
)
def test_zoegerlaut_zwischen_zwei_nummern(text):
    """Codex PR #117: eine Pause waehlt nicht still die erste Nummer."""
    assert [r.text for r in find_marked_item_numbers(text)] == ["23", "24"]
    assert find_item_number_ref(text) is None


@pytest.mark.parametrize(
    "text",
    ["Nummer 23 mit Reis oder Nudeln um 18 Uhr", "Nummer 23, und zwar mit 2 Dips"],
)
def test_verbindungswort_muss_direkt_zwischen_den_zahlen_stehen(text):
    """Codex PR #117: ein "oder" irgendwo im Satz verbindet keine spaete Uhrzeit."""
    ref = find_item_number_ref(text)
    assert ref is not None and ref.text == "23"


def test_artikel_zwischen_verbindungswort_und_zahl():
    assert [r.text for r in find_marked_item_numbers("Nummer 23 oder die 24")] == [
        "23",
        "24",
    ]


# --- Regel A: sole_item_number ----------------------------------------------------

from api.domain.menu.numberwords import sole_item_number  # noqa: E402


@pytest.mark.parametrize(
    ("text", "card"),
    [
        ("Nummer 23", "23"),
        ("die 23", "23"),
        ("Nummer 23a", "23a"),
        ("die 23 a", "23a"),
        ("Nummer 07", "07"),
        ("drei Portionen von der 23", "23"),
        ("zwei Nummer 23", "23"),
        ("Nummer 23g", "23g"),
    ],
)
def test_sole_item_number_eindeutig(text, card):
    ref, unclear = sole_item_number(text)
    assert not unclear and ref is not None and ref.text == card


@pytest.mark.parametrize(
    "text",
    [
        "Nummer 23 oder 24",
        "Nummer 47, die Ente",
        "23 und 24",
        "Nummer 1000 und 23",
        # Ohne Marker: "oder" ist ein Verbindungswort, kein Gerichtname. Sonst
        # liefe die Namenssuche auf "oder" und fände ein Gericht wie "Reis oder
        # Nudeln" (Codex PR #117, P1).
        "23 oder 24",
        "23 oder 24 bitte",
        "nein 23 oder 24",
        "23, äh, 24",
    ],
)
def test_sole_item_number_unklar(text):
    ref, unclear = sole_item_number(text)
    assert unclear and ref is None


@pytest.mark.parametrize(
    "text",
    [
        # Marker plus zweite Position: Rueckfrage nach der einen Nummer.
        "ich hätte gern die Nummer 23 und einmal Pho Bo",
        # Marker plus Zusatzwunsch: die Sauce ist eine Option, kein Gericht -
        # Regel A sieht nur, dass neben der Nummer Inhalt steht.
        "Nummer 23 mit Erdnusssauce",
    ],
)
def test_marker_plus_inhalt_ist_eine_rueckfrage(text):
    """Mit „Nummer" daneben und Inhalt im Satz wird gefragt, nicht gewählt."""
    assert sole_item_number(text) == (None, True)


@pytest.mark.parametrize(
    "text",
    [
        "die 23 und einmal Pho Bo",
        "einmal die 23 und zweimal Frühlingsrollen",
    ],
)
def test_ohne_marker_ist_ein_zweiter_teil_kein_nummernsatz(text):
    """Ohne „Nummer" entscheidet die Namenssuche - und verliert dabei die Zahl.

    `(None, False)` heisst: kein Nummernsatz, der Satz geht als Ganzes in die
    Namenssuche. Die genannte 23 taucht danach nirgends mehr auf; ein Satz mit
    zwei Positionen liefert am Ende **eine**. Das ist heute so und steht als
    offener Punkt in `docs/01_STATUS.md`: die Zerlegung je Position gehört vor
    die Suche, in den Bestellfluss (T-4.5).
    """
    assert sole_item_number(text) == (None, False)


def test_zwei_zahlen_ohne_marker_fragen_nach_statt_namen_zu_suchen():
    """ "23 oder 24" darf nicht als Name "oder" in der Suche landen."""
    assert sole_item_number("23 oder 24") == (None, True)


@pytest.mark.parametrize(
    "text",
    [
        # Ein Gerichtname darf "oder" enthalten - ohne Zahl bleibt es ein Name.
        "Reis oder Nudeln",
        # Zahl neben einem Namen: Menge, die Namenssuche entscheidet. Auch mit
        # Verbindungswort - "zwei Cola oder Fanta" ist keine Frage nach einer
        # Nummer, und der Alias "cola oder fanta" muss erreichbar bleiben
        # (Codex PR #117, P2).
        "zwei Cola 0,5",
        "Pizza 4 Jahreszeiten",
        "zwei Cola oder Fanta",
        "die 23 oder Reis",
    ],
)
def test_verbindungswort_im_namen_bleibt_namenssuche(text):
    assert sole_item_number(text) == (None, False)


def test_marker_ueberlebt_fuellwort_und_zoegerlaut():
    """ "Nummer bitte 23, Pho" darf den Marker nicht verlieren.

    Sonst bliebe nach der Normalisierung nur "pho" stehen und der exakte Alias
    könnte stillschweigend ein anderes Gericht liefern, obwohl der Gast eine
    Nummer genannt hat (Codex PR #117, P1).
    """
    for text in ("Nummer bitte 23, Pho", "Nummer äh 23, Pho"):
        assert sole_item_number(text) == (None, True)


def test_fuellwort_verschluckt_die_zahl_nicht():
    """ "ein" eröffnet hier die Zahl und ist kein Füllwort: 21, nicht None."""
    ref, unclear = sole_item_number("Nummer ein und zwanzig")
    assert not unclear and ref is not None and ref.value == 21


@pytest.mark.parametrize(
    "text",
    [
        "Nummer A12",
        "Nummer a12",
        "Nr. C3 bitte",
        "Nummer A 12",
        "Nummer a 12",
        # Mehrere Buchstaben, getrennt wie zusammen (Codex PR #117, P2).
        "Nummer AB12",
        "Nummer AB 12",
    ],
)
def test_buchstabe_vor_der_ziffer_nach_marker_ist_ungueltig(text):
    """ "Nummer A12" ist keine Kartenform (docs/14: Ziffern, dahinter a-f).

    Ohne das liefe die Suche auf den Namen "a12" und ein importierter Alias
    "a12" könnte die genannte Nummer stillschweigend ersetzen, obwohl der
    Importer "A12" als Kartennummer ablehnt (Codex PR #117, P1).
    """
    ref, unclear = sole_item_number(text)
    assert not unclear and ref is not None and not ref.valid


@pytest.mark.parametrize("text", ["die A12", "A12", "7up"])
def test_buchstabe_vor_der_ziffer_ohne_marker_bleibt_name(text):
    """Ohne "Nummer" ist "7up" ein Alias, kein Nummernversuch."""
    assert sole_item_number(text) == (None, False)


@pytest.mark.parametrize(
    "text",
    [
        "Nummer tausend",
        "Nummer tausendzwei",
        # Im Deutschen steht der Faktor davor, "tausend" auch mittendrin
        # (Codex PR #117, P2).
        "Nummer eintausend",
        "Nummer zweitausend",
        "Nummer dreitausendzwei",
    ],
)
def test_zu_grosses_zahlwort_nach_marker_ist_ungueltig(text):
    """ "Nummer tausend" ist eine Nummer, die es nicht gibt - kein Gerichtname.

    Ohne das liefe die Suche auf den Namen "tausend" und könnte ein fremdes
    Gericht liefern (Codex PR #117, P2).
    """
    ref, unclear = sole_item_number(text)
    assert not unclear and ref is not None and not ref.valid


@pytest.mark.parametrize(
    "text",
    [
        # Zurueckgenommen oder nicht zu Ende gesprochen.
        "Nummer 23, nein",
        "Nummer 23 oder",
        "Nummer 23 und",
        "Nein, Nummer 23",
    ],
)
def test_freihaengendes_verbindungswort_fragt_nach(text):
    """Ein Verbindungswort ohne zweite Zahl ist kein Gerichtname.

    "Nummer 23, nein" hat der Gast zurueckgenommen, "Nummer 23 oder" nicht zu
    Ende gesprochen. Durchsichtig ist ein Verbindungswort nur zwischen zwei
    Zahlen (Codex PR #117, P1).
    """
    assert sole_item_number(text) == (None, True)


@pytest.mark.parametrize(
    "text", ["zwei Frühlingsrollen", "die knusprige Ente", "Nummer weiß ich nicht"]
)
def test_sole_item_number_kein_nummernsatz(text):
    assert sole_item_number(text) == (None, False)


# --- Card format from the menu: prefix S/SM, suffix a to g (T-4.12) ------------

from api.domain.menu.numberwords import (  # noqa: E402
    NO_PREFIXES,
    CardFormat,
    canonical_card,
    reserved_prefix,
)

# Like the register (as of 26.09.2026): S1 to S53 and SM1 to SM6 in the group
# Sushi, plus numbers without a prefix and 25G.
CARD = CardFormat.from_items(
    [
        ("s1", "Sushi"),
        ("s12", "Sushi"),
        ("sm1", "Sushi"),
        ("12", "Suppen"),
        ("25", "Hauptspeisen"),
        ("25g", "Hauptspeisen"),
    ]
)


def test_card_format_from_the_numbers():
    """Which prefixes apply is decided by the menu, not the code (rule 1)."""
    assert CARD.prefixes == frozenset({"s", "sm"})
    assert dict(CARD.words) == {"sushi": ("s", "sm")}
    assert CardFormat().prefixes == frozenset()


def test_category_word_only_without_shared_prefixes():
    """If a prefix spans two categories, no category word is unambiguous."""
    card_format = CardFormat.from_items([("m1", "Menü"), ("m2", "Menü Sushi")])
    assert card_format.prefixes == frozenset({"m"})
    assert dict(card_format.words) == {}


def test_category_word_only_without_plain_numbers():
    """Codex PR #155: if the category also holds a number without a prefix,
    there is no category word. Otherwise "Sushi zwölf" would find the 12 of
    another category (soups) as soon as S12 is missing."""
    card_format = CardFormat.from_items(
        [("s1", "Sushi"), ("99", "Sushi"), ("12", "Suppen")]
    )
    assert dict(card_format.words) == {}
    ref, _ = sole_item_number("Sushi zwölf", card_format)
    assert ref is None or "12" not in ref.cards


@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("S12", ("s12",)),
        ("s12", ("s12",)),
        ("Nummer S12", ("s12",)),
        ("S 12", ("s12",)),
        ("S zwölf", ("s12",)),
        ("Es zwölf", ("s12",)),
        ("ess zwölf", ("s12",)),
        ("Sushi zwölf", ("s12", "sm12")),
        ("Nummer Sushi zwölf", ("s12", "sm12")),
        ("SM eins", ("sm1",)),
        ("Es Em eins", ("sm1",)),
        ("S M 1", ("sm1",)),
        ("zweimal SM1", ("sm1",)),
        ("zwei S zwölf", ("s12",)),
        ("fünfundzwanzig G", ("25g",)),
        ("25 g", ("25g",)),
        ("25G", ("25g",)),
        ("Nummer 25g", ("25g",)),
        ("die 12", ("12",)),
    ],
)
def test_prefix_and_suffix_g(text, cards):
    ref, unclear = sole_item_number(text, CARD)
    assert not unclear and ref is not None and ref.valid
    assert ref.cards == cards


def test_prefixed_number_keeps_value_and_marker():
    ref, _ = sole_item_number("Nummer S zwölf", CARD)
    assert ref is not None and ref.value == 12 and ref.marked and ref.text == "s12"
    ref, _ = sole_item_number("Sushi zwölf", CARD)
    assert ref is not None and ref.text == "s12 oder sm12" and not ref.marked


@pytest.mark.parametrize(
    "text",
    ["S12 oder S13", "Nummer S12 oder 13", "Sushi Nummer zwölf", "S12, nein, S13"],
)
def test_prefixed_number_unclear(text):
    assert sole_item_number(text, CARD) == (None, True)


@pytest.mark.parametrize("text", ["Sushi", "zwei Sushi", "S 12 Stück"])
def test_prefix_without_number_sentence(text):
    """Without a pure number the name search decides, as with "23 Lachs"."""
    assert sole_item_number(text, CARD) == (None, False)


@pytest.mark.parametrize("text", ["S12", "S zwölf", "Es zwölf", "Sushi zwölf"])
def test_no_prefixed_number_without_prefix_on_the_menu(text):
    """A menu without S knows no S12: no hit on the 12 (rule 2)."""
    ref, _ = sole_item_number(text)
    assert ref is None or ref.text != "12"


def test_number_23g_is_never_23():
    """Codex PR #117: g is a card suffix now, but stays 23g, never 23."""
    for text in ["Nummer 23g", "die 23 g", "Nummer dreiundzwanzig g"]:
        ref, unclear = sole_item_number(text, CARD)
        assert not unclear and ref is not None and ref.cards == ("23g",)


def test_unknown_prefix_after_marker_stays_invalid():
    ref, _ = sole_item_number("Nummer A12", CARD)
    assert ref is not None and not ref.valid and ref.text == "a12"


@pytest.mark.parametrize(
    ("card", "canonical"),
    [("07", "7"), ("S07", "s7"), ("sm01", "sm1"), ("0", "0"), ("25G", "25g")],
)
def test_canonical_card_with_prefix(card, canonical):
    assert canonical_card(card) == canonical


def test_find_item_number_ref_with_prefix():
    ref = find_item_number_ref("S zwölf", CARD)
    assert ref is not None and ref.text == "s12" and ref.valid
    # The bare number would be dish 12, not S12 (review PR #155).
    assert find_item_number("S zwölf", CARD) is None
    assert find_item_number("Sushi zwölf", CARD) is None
    assert find_item_number("Nummer 23", CARD) == 23


# --- Review PR #155 -----------------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["Dann nehme ich es zwei", "ja genau, es zwei", "ich hole es 18 ab"]
)
def test_pronoun_es_is_not_a_prefix(text):
    """ "es" as a pronoun before a number is not S (rule 2)."""
    ref, _ = sole_item_number(text, CARD)
    assert ref is None or not ref.text.startswith("s")


@pytest.mark.parametrize(
    "text",
    ["Es zwölf", "und Es zwölf", "zweimal Es zwölf", "Nummer es zwölf", "die Es zwölf"],
)
def test_spelled_es_at_sentence_start_stays_s(text):
    ref, unclear = sole_item_number(text, CARD)
    assert not unclear and ref is not None and ref.cards == ("s12",)


@pytest.mark.parametrize(
    "text",
    ["die 23 S12", "23 S12", "die 23 S zwölf", "2 S12", "S12 Lachs", "Pho Bo S12"],
)
def test_prefixed_number_next_to_number_or_name_asks_back(text):
    """A number before the prefix is not silently the quantity, and next to a
    name a prefixed number is not a quantity - so ask back."""
    assert sole_item_number(text, CARD) == (None, True)


@pytest.mark.parametrize(
    "text",
    [
        "S12 Nummer 13",
        "die S12 Nummer 13",
        "S zwölf Nummer dreizehn",
        "Sushi zwölf Nummer dreizehn",
        "SM1 Nummer 12",
        "zwei S zwölf Nummer 13",
    ],
)
def test_prefixed_number_before_a_marker_is_no_quantity(text):
    """A prefixed number before "Nummer" is a dish of its own, never the
    quantity of the marked one: S12 is not dropped silently, the sentence
    asks back (G0 code review #1130 finding 14)."""
    assert sole_item_number(text, CARD) == (None, True)


@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("zwei Nummer 23", ("23",)),
        ("2 Nummer 23", ("23",)),
        # "ist" or "es" may be the letter S, or not: no definite prefix.
        ("ist zwei Nummer 13", ("13",)),
    ],
)
def test_plain_quantity_before_a_marker_stays(text, cards):
    ref, unclear = sole_item_number(text, CARD)
    assert not unclear and ref is not None and ref.cards == cards


@pytest.mark.parametrize("text", ["Nummer n 23", "Nummer, n 23"])
def test_colloquial_n_is_not_a_prefix(text):
    """'n (einen) after the marker is not a number "n23"."""
    assert sole_item_number(text, CARD) == (None, True)


def test_suffix_g_without_marker_is_a_number_for_the_ladder():
    ref = find_item_number_ref("die 25g bitte")
    assert ref is not None
    assert ref.cards == ("25g",)


def test_card_format_is_hashable():
    assert hash(CARD) == hash(
        CardFormat.from_items(
            [
                ("s1", "Sushi"),
                ("sm1", "Sushi"),
                ("s12", "Sushi"),
                ("12", "Suppen"),
                ("25", "Hauptspeisen"),
                ("25g", "Hauptspeisen"),
            ]
        )
    )


def test_canonical_card_empty_is_zero():
    assert canonical_card("") == "0"
    assert canonical_card("000") == "0"


def test_find_item_number_with_candidates_is_no_bare_number():
    """Codex PR #155: "Sushi 99" with the candidates S99 and SM99 is not a bare
    99 - which one it is, the search decides against the menu."""
    card_format = CardFormat.from_items([("s1", "Sushi"), ("sm1", "Sushi")])
    assert find_item_number("Sushi 99", card_format) is None


@pytest.mark.parametrize(
    ("text", "card"), [("Nummer N12", "n12"), ("Nummer S12", "s12")]
)
def test_glued_clitic_letter_is_a_prefix(text, card):
    """Codex PR #155: 'n and 's are a word only when set apart. Glued to the
    digits ("Nummer N12") it is a prefix the menu does not have."""
    ref, unclear = sole_item_number(text)
    assert not unclear and ref is not None and not ref.valid and ref.text == card


@pytest.mark.parametrize("text", ["Nummer ZZ12", "Nummer so23"])
def test_glued_two_letter_prefix_is_a_number(text):
    """Codex PR #155: glued to the digits, every prefix the import allows is a
    named number - never the bare number, never a follow-up question."""
    ref, unclear = sole_item_number(text)
    assert not unclear and ref is not None and not ref.valid
    assert find_item_number(text) is None


@pytest.mark.parametrize("text", ["ES12", "Nummer ES12", "Nummer EM1"])
def test_glued_letter_name_is_not_a_spelled_prefix(text):
    """Codex PR #155: glued "ES12" is the prefix ES, not "Es zwölf" - never
    silently S12 (or SM1 from "EM1")."""
    ref, _ = sole_item_number(text, CARD)
    assert ref is None or (not ref.valid and ref.cards[0] in ("es12", "em1"))


# --- Code review PR #155 ---------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["Ich haette gern Es zwoelf", "hallo, Es zwoelf", "ich moechte Es zwoelf"]
)
def test_spelled_es_after_wish_or_greeting(text):
    ref, unclear = sole_item_number(text, CARD)
    assert not unclear and ref is not None and ref.cards == ("s12",)


def test_invalid_number_as_word_is_read_with_spaces():
    """ "Nummer S tausend" is read back as "s tausend", not "stausend"."""
    ref, _ = sole_item_number("Nummer S tausend", CARD)
    assert ref is not None and ref.text == "s tausend"


@pytest.mark.parametrize("prefix", ["ja", "es", "so", "um", "zu", "hm"])
def test_spoken_words_are_reserved_prefixes(prefix):
    assert reserved_prefix(prefix)


def test_prefix_s_stays_allowed():
    assert not reserved_prefix("s") and not reserved_prefix("sm")


# --- A letter the ear writes as a word: "S zwölf" heard as "ist zwölf" ----------


@pytest.mark.parametrize(
    "text",
    [
        "Ist zwölf.",
        "ist zwölf",
        "Zweimal ist zwölf.",
        "Die ist zwölf, bitte.",
        "Nummer ist 12",
        "zwei ist zwölf",
        "Ich hätte gern ist zwölf",
        # Codex PR #257: after a verb as well. The heard word only adds a
        # candidate, so it does not need the clean start a letter name needs.
        "Ich nehme ist zwölf",
        "Dann nehme ich ist zwölf bitte",
    ],
)
def test_ist_before_a_number_keeps_the_s_number_as_a_candidate(text):
    """Eval abholung_0077, T-10.3: every ear measured writes "S zwölf" as "ist
    zwölf", and the rule took dish 12 without a question. Both are looked up,
    plain first, and the search asks where the menu has both (rule 2)."""
    ref, unclear = sole_item_number(text, CARD)
    assert not unclear and ref is not None and ref.valid
    assert ref.cards == ("12", "s12")
    assert ref.text == "12 oder s12"
    # The S number rests on the heard word alone: never taken without a question.
    assert ref.heard == ("s12",)
    # No plain number for the understanding ladder either.
    assert find_item_number(text, CARD) is None


def test_ist_after_the_marker_marks_both_candidates():
    ref, _ = sole_item_number("Nummer ist 12", CARD)
    assert ref is not None and ref.marked and ref.cards == ("12", "s12")
    assert [r.cards for r in find_marked_item_numbers("Nummer ist 12", CARD)] == [
        ("12", "s12")
    ]


@pytest.mark.parametrize("text", ["Ist zwölf.", "Zweimal ist zwölf.", "Nummer ist 12"])
def test_ist_is_a_plain_word_where_the_menu_has_no_s(text):
    """Which letters a number can carry is the menu's (rule 1): without the
    prefix S on it, "ist" is the filler word it always was."""
    for card in (
        NO_PREFIXES,
        CardFormat.from_items([("m1", "Menü"), ("12", "Suppen")]),
    ):
        ref, unclear = sole_item_number(text, card)
        assert not unclear and ref is not None and ref.cards == ("12",)


@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("Das ist die 12.", ("12",)),  # an article in between: the plain 12
        ("IST12", None),  # glued to the digits it is no heard letter
        ("Meine Bestellung ist 12", None),  # no order by number at all
    ],
)
def test_ist_counts_only_directly_before_the_number_and_set_apart(text, cards):
    ref, _ = sole_item_number(text, CARD)
    if cards is None:
        assert ref is None or not ref.valid or "s12" not in ref.cards
    else:
        assert ref is not None and ref.cards == cards


@pytest.mark.parametrize(
    "text", ["die dreiundzwanzig ist zwölf", "Nummer ist zwölf oder dreizehn"]
)
def test_ist_number_next_to_another_number_asks_back(text):
    assert sole_item_number(text, CARD) == (None, True)


def test_ist_before_a_number_above_the_card_range_names_no_dish():
    """ "Nummer S 1000" heard as "Nummer ist eintausend": named, not existing."""
    ref, unclear = sole_item_number("Nummer ist eintausend", CARD)
    assert not unclear and ref is not None and not ref.valid


@pytest.mark.parametrize("text", ["das ist 5g Zucker", "ist zwölf Lachs"])
def test_ist_number_next_to_a_name_is_left_to_the_name_search(text):
    """The heard letter adds a candidate to a pure number sentence and changes
    no other: next to a name the number is a quantity or a unit, as before."""
    assert sole_item_number(text, CARD) == sole_item_number(text) == (None, False)


def test_a_prefix_that_was_said_is_not_a_heard_one():
    """Codex PR #257: only a number that rests on "ist" needs the question."""
    for text in ["S zwölf", "Es zwölf", "Sushi zwölf", "die 12"]:
        ref, _ = sole_item_number(text, CARD)
        assert ref is not None and ref.heard == ()


# --- A trailing letter the ear writes as a word: "26d" heard as "26 der" --------

# Like the register: one number with its letters, one without any, and one
# that only exists with a letter.
LETTERED = CardFormat.from_items(
    [(n, "Hauptspeisen") for n in ("26", "26a", "26b", "26D", "26e", "26f", "26g")]
    + [("30", "Hauptspeisen"), ("31a", "Hauptspeisen")]
)


def test_card_format_knows_the_lettered_numbers_of_the_menu():
    card = CardFormat.from_items([("26D", "X"), ("S07a", "Y"), ("12", "Z")])
    assert card.lettered == {"26d", "s7a"}
    assert NO_PREFIXES.lettered == frozenset()


@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("Nummer sechsundzwanzig der", ("26", "26d")),
        ("Nummer 26 der", ("26", "26d")),
        ("Sechs und zwanzig der.", ("26", "26d")),
        ("Zweimal die 26 der", ("26", "26d")),
        ("Die 26 der bitte", ("26", "26d")),
        ("Ich hätte gern die 26 der, bitte.", ("26", "26d")),
        ("Nummer sechsundzwanzig dann.", ("26", "26d")),
        ("Nummer sechsundzwanzig, die?", ("26", "26e", "26g")),
        ("Nummer sechsundzwanzig ja.", ("26", "26a")),
        ("Nummer 26 war", ("26", "26b")),
        ("Nummer sechsundzwanzig äh", ("26", "26e")),
        ("Nr. 26, einen.", ("26", "26e")),
        ("Nummer 26 ist.", ("26", "26f")),
        # The quantity behind it, as in "die 26d zweimal".
        ("Nummer 26 der zweimal", ("26", "26d")),
        ("Die 26 der, zwei Portionen bitte", ("26", "26d")),
        ("Nummer 26 der 2 x", ("26", "26d")),
        # Codex PR #282: whatever filler follows, the word stays a candidate.
        ("Und die 26 der noch", ("26", "26d")),
        ("Die 26 der dann noch bitte", ("26", "26d")),
        ("Nummer 26 ja genau", ("26", "26a")),
        ("Die 26 der nehme ich", ("26", "26d")),
        ("Nummer 26 der die", ("26", "26d")),
        ("Die 26 der. Ja, gerne.", ("26", "26d")),
        # A hesitation before the letter is skipped like a pause; "äh" itself
        # may have been the e.
        ("Die 26, ähm, der", ("26", "26d")),
        ("Die 26 hm der bitte", ("26", "26d")),
        ("Die 26 äh der", ("26", "26e", "26d")),
        # The menu has 31a and no 31: still both, the search offers what exists.
        ("Nummer einunddreißig ja", ("31", "31a")),
        ("Nummer 026 der", ("026", "026d")),
    ],
)
def test_a_word_behind_the_number_keeps_the_lettered_number_as_a_candidate(text, cards):
    """Eval abholung_0080, run on the pilot's menu (12.10.2026): the ear writes
    the trailing letter as a word ("26d" as "sechsundzwanzig der"), the rule
    read it as filler and took the plain number. Both are looked up, plain
    first, and the search asks (rule 2)."""
    ref, unclear = sole_item_number(text, LETTERED)
    assert not unclear and ref is not None and ref.valid
    assert ref.cards == cards
    assert ref.text == " oder ".join(cards)
    # The lettered numbers rest on the heard word alone: never taken unasked.
    assert ref.heard == cards[1:]
    # No plain number for the understanding ladder either.
    assert find_item_number(text, LETTERED) is None


def test_a_word_behind_a_marked_number_marks_all_candidates():
    ref, _ = sole_item_number("Nummer 26 der", LETTERED)
    assert ref is not None and ref.marked
    assert [r.cards for r in find_marked_item_numbers("Nummer 26 der", LETTERED)] == [
        ("26", "26d")
    ]


@pytest.mark.parametrize(
    "text", ["Nummer 30 der", "Nummer dreißig ja.", "Die 30 die bitte", "Nummer 26 der"]
)
def test_the_word_is_filler_where_the_menu_has_no_such_lettered_number(text):
    """Which letters a number carries is the menu's (rule 1): the 30 has none,
    and a menu without lettered numbers asks nothing."""
    card = NO_PREFIXES if "26" in text else LETTERED
    ref, unclear = sole_item_number(text, card)
    assert not unclear and ref is not None
    assert ref.cards == (ref.text,) and ref.heard == ()
    assert find_item_number(text, card) == ref.value


@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("Die 26 bitte", ("26",)),  # bitte is no word the ear writes for a letter
        # Codex PR #282: a full stop ends the order, what follows is an answer.
        ("Die 26. Ja, gerne.", ("26",)),
        ("Nummer 26! Der.", ("26",)),
        ("Die 26? Ja.", ("26",)),
        ("Die 26 noch der", ("26",)),  # only directly behind the number
        ("Ja, die 26", ("26",)),  # only behind the number
        ("Der 26", ("26",)),
        ("Dann die 26", ("26",)),
        ("Nummer 26 d", ("26d",)),  # the letter itself was heard
        ("26d", ("26d",)),
        ("Nummer 26 d ja", ("26d",)),  # one letter is enough
        ("Die 26 eine Portion", ("26",)),  # the quantity, not an e
        ("Nummer 26 einmal", ("26",)),
    ],
)
def test_the_word_counts_only_behind_a_plain_number_at_the_end(text, cards):
    ref, unclear = sole_item_number(text, LETTERED)
    assert not unclear and ref is not None
    assert ref.cards == cards and ref.heard == ()


# Codex PR #282: the import takes a prefix and a suffix on one number ("S7a").
PREFIXED_LETTERED = CardFormat.from_items(
    [(n, "Sushi") for n in ("s7", "s7a", "sm7", "s12")]
    + [(n, "Suppen") for n in ("12", "12a")]
)


@pytest.mark.parametrize(
    ("text", "cards", "heard"),
    [
        ("Nummer S sieben ja", ("s7", "s7a"), ("s7a",)),
        ("Nummer S7 ja.", ("s7", "s7a"), ("s7a",)),
        ("S7 ja", ("s7", "s7a"), ("s7a",)),
        ("Es sieben ja", ("s7", "s7a"), ("s7a",)),
        ("Die S sieben ja bitte", ("s7", "s7a"), ("s7a",)),
        ("Nummer S sieben ja genau", ("s7", "s7a"), ("s7a",)),
        # A category word: every prefix it can mean, then the lettered ones.
        ("Sushi sieben ja", ("s7", "sm7", "s7a"), ("s7a",)),
        # Heard in front and behind: all of it rests on heard words.
        ("Ist zwölf ja", ("12", "s12", "12a"), ("s12", "12a")),
    ],
)
def test_a_word_behind_a_prefixed_number_keeps_its_lettered_number(text, cards, heard):
    """Codex PR #282: with S7 and S7a on the menu "Nummer S sieben ja" took the
    S7. The lettered number is a candidate behind a prefix as behind a plain
    number, and the search asks."""
    ref, unclear = sole_item_number(text, PREFIXED_LETTERED)
    assert not unclear and ref is not None and ref.valid
    assert ref.cards == cards and ref.heard == heard
    assert ref.text == " oder ".join(cards)


@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("Nummer S sieben der", ("s7",)),  # no S7d on this menu
        ("Nummer S zwölf ja", ("s12",)),  # 12a exists, S12a does not
        ("Nummer S7a", ("s7a",)),  # the letter itself was heard
        ("Nummer S sieben. Ja genau.", ("s7",)),
    ],
)
def test_a_prefixed_number_without_that_lettered_number_stays_as_it_was(text, cards):
    ref, unclear = sole_item_number(text, PREFIXED_LETTERED)
    assert not unclear and ref is not None and ref.valid
    assert ref.cards == cards and ref.heard == () and ref.choices == ()


@pytest.mark.parametrize(
    "text", ["Nummer 26 der oder 30", "die 30 und die 26 der", "Nummer 26 der Ente"]
)
def test_a_heard_suffix_next_to_more_asks_back_as_before(text):
    assert sole_item_number(text, LETTERED) == (None, True)


# --- A number the ear may have cut, and every spelling of a hesitation ---
# (#325, #327, #328)

from api.domain.menu.numberwords import fold, hesitation  # noqa: E402


@pytest.mark.parametrize(
    ("text", "numbers"),
    [
        ("drei zwanzig", [3, 20]),
        ("die 3 20", [3, 20]),
        ("die eine zwanzig", [20]),
        # Unchanged: the spoken "und", and tens before units.
        ("drei und zwanzig", [23]),
        ("vierzig sieben", [47]),
        ("ein und zwanzig zwanzig", [21, 20]),
    ],
)
def test_a_unit_joins_a_tens_word_only_across_a_spoken_und(text, numbers):
    """#325: "drei zwanzig" was 23 and "die eine zwanzig" 21 without anybody
    saying "und"."""
    assert find_numbers(text) == numbers


def test_parse_cardinal_needs_the_und_between_unit_and_tens():
    assert parse_cardinal("drei zwanzig") is None
    assert parse_cardinal("drei und zwanzig") == 23


@pytest.mark.parametrize(
    "text",
    [
        "drei zwanzig",
        "Nummer drei zwanzig",
        "ein zwanzig",
        "drei zwanzig Frühlingsrollen",
        "zwei zwanzigmal die 13",
    ],
)
def test_a_unit_before_a_tens_word_without_und_asks(text):
    """#325: two numbers or a 23 whose "und" the ear lost; the guest is asked,
    also next to a name."""
    assert sole_item_number(text) == (None, True)


@pytest.mark.parametrize(
    "text",
    [
        "drei und äh zwanzig Portionen Pho Bo",
        "drei und äh zwanzig mal die 13",
        "drei und, äh, zwanzigmal die 13",
        "drei zwanzig Portionen Pho Bo",
    ],
)
def test_the_half_of_a_cut_number_is_no_quantity(text):
    """#328: find_quantity read the tens half as 20 portions; the sentence
    asks, and the half is no quantity of its own."""
    assert find_quantity(text) is None
    assert sole_item_number(text) == (None, True)


@pytest.mark.parametrize(
    ("text", "quantity"),
    [
        ("drei und zwanzig Portionen Pho Bo", 23),
        ("zwanzig Portionen Pho Bo", 20),
        ("die 23, zwanzig Portionen", 20),
        ("die 3, zwanzig Portionen", 20),
    ],
)
def test_a_whole_number_before_the_quantity_word_stays_the_quantity(text, quantity):
    assert find_quantity(text) == quantity


@pytest.mark.parametrize(
    "spelling",
    ["äh", "ähm", "ähh", "äääh", "öh", "öhm", "eh", "ehm", "hm", "hmmm", "ÄH"],
)
def test_every_spelling_of_a_hesitation_is_one(spelling):
    """#327: the ear spells the sound in many ways (T-10.3)."""
    assert hesitation(fold(spelling))


@pytest.mark.parametrize(
    "word", ["ah", "oh", "e", "em", "er", "ehe", "eher", "um", "mhm", "geh"]
)
def test_letters_and_words_are_no_hesitation(word):
    """ "ah" and "oh" are what the ear writes for the letters a and o ("23, ah"
    for 23a, T-10.3), "em" is the letter m."""
    assert not hesitation(fold(word))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("die 23 öh", 23),
        ("Nummer 23, eh", 23),
        ("äääh die 23", 23),
    ],
)
def test_a_hesitation_in_any_spelling_leaves_the_number(text, expected):
    """#327: "öh" and "eh" were left over as a dish name."""
    ref, unclear = sole_item_number(text)
    assert not unclear and ref is not None and ref.value == expected


@pytest.mark.parametrize(
    "text", ["die 23, öh, 24", "und eh zwanzig", "die drei ähhh und zwanzig"]
)
def test_a_pause_in_any_spelling_asks_as_before(text):
    assert sole_item_number(text) == (None, True)


@pytest.mark.parametrize(
    ("text", "cards"),
    [
        ("Die 26 eh", ("26", "26e")),
        ("Die 26 äääh", ("26", "26e")),
        ("Die 26 ähh der", ("26", "26e", "26d")),
    ],
)
def test_an_e_like_hesitation_in_any_spelling_may_be_the_e(text, cards):
    """Like "äh" (abholung_0080): "eh" may have been the letter e."""
    ref, unclear = sole_item_number(text, LETTERED)
    assert not unclear and ref is not None
    assert ref.cards == cards


def test_other_hesitations_are_no_letter():
    ref, _ = sole_item_number("Die 26 öhm", LETTERED)
    assert ref is not None and ref.cards == ("26",)


@pytest.mark.parametrize(
    "text",
    [
        "Nummer drei eh zwanzig Portionen",
        "Nummer drei äh zwanzig Portionen",
        "die 3, äh, zwanzig Portionen",
        "drei ähm zwanzigmal die 13",
        "eine zwanzig Portionen Pho",
        "eine zwanzigmal die 13",
    ],
)
def test_a_tens_quantity_after_a_unit_and_a_pause_or_after_eine_asks(text):
    """Codex on PR #362: a hesitation between a unit and a tens word, without
    an "und", left the tens as the quantity ("Nummer drei eh zwanzig Portionen"
    was item 3 with 20 portions); and "eine" before a plural quantity cannot be
    its article, so "eine zwanzig Portionen" is no 20 portions either."""
    assert find_quantity(text) is None
    assert sole_item_number(text) == (None, True)


@pytest.mark.parametrize(
    ("text", "quantity"),
    [
        # A bare comma still separates the dish from the quantity.
        ("die 3, zwanzig Portionen", 20),
        ("die 13 äh zwanzig Portionen", 20),
        ("eine Portion", 1),
    ],
)
def test_a_quantity_after_a_comma_or_a_whole_number_stays(text, quantity):
    assert find_quantity(text) == quantity


@pytest.mark.parametrize(
    "text",
    ["eine zwanzig äh Portionen Pho", "eine zwanzig, ähm, Portionen Pho"],
)
def test_a_pause_before_the_quantity_noun_still_asks_after_eine(text):
    """Codex on PR #362 (cd49a14): the quantity noun after a pause was not
    seen, so "eine zwanzig äh Portionen Pho" went to the name search as Pho."""
    assert sole_item_number(text) == (None, True)


# --- #677: quantity and card number never read into each other -----------------


@pytest.mark.parametrize(
    ("text", "number", "quantity"),
    [
        ("Nummer 40 zwei Portionen", "40", 2),
        ("Nummer 20 2 Portionen", "20", 2),
        ("Nummer hundert zwei Portionen", "100", 2),
        ("Nummer 40 2x", "40", 2),
        ("Nummer vierzig zwei mal", "40", 2),
        # Codex PR #722: hundreds said as separate words.
        ("Nummer zwei hundert zwei Portionen", "200", 2),
        ("Nummer zwei hundert zwei mal", "200", 2),
        ("Nummer zwei hundert 2 x", "200", 2),
    ],
)
def test_a_unit_with_a_quantity_behind_it_is_not_joined_to_the_number(
    text, number, quantity
):
    """#677: "Nummer 40 zwei Portionen" was dish 42."""
    ref, unclear = sole_item_number(text)
    assert not unclear and ref is not None and ref.text == number
    assert find_quantity(text) == quantity


@pytest.mark.parametrize("text", ["vierzig sieben Portionen", "40 7 Portionen Pho Bo"])
def test_a_compound_quantity_without_a_dish_marker_stays_the_quantity(text):
    """Codex PR #722: without "Nummer" or "die" in front, "vierzig sieben
    Portionen" is 47 portions, never dish 40 seven times."""
    assert sole_item_number(text)[0] is None
    assert find_quantity(text) == 47


def test_with_an_article_the_unit_before_the_quantity_is_not_joined():
    ref, unclear = sole_item_number("die 40 zwei Portionen")
    assert not unclear and ref is not None and ref.text == "40"


@pytest.mark.parametrize(
    "text",
    [
        "2 x 7up bitte",
        "zwei mal 7up",
        "2x7up",
        "zwei mal Acht Schätze",
        "2 x 8 Kostbarkeiten",
    ],
)
def test_a_quantity_before_a_name_with_digits_does_not_ask(text):
    """Codex PR #722: "7up" is a name, not the second number of "n mal m"."""
    assert sole_item_number(text) == (None, False)


@pytest.mark.parametrize("text", ["2 x 30 a", "zwei mal dreißig a", "2 x 30a"])
def test_a_quantity_before_a_lettered_card_number_does_not_ask(text):
    """Codex PR #722: the letter makes the second number the dish."""
    ref, unclear = sole_item_number(text, THIRTY)
    assert not unclear and ref is not None and ref.text == "30a"


def test_tens_and_unit_still_join_without_a_quantity():
    ref, _ = sole_item_number("Nummer vierzig sieben")
    assert ref is not None and ref.text == "47"


@pytest.mark.parametrize(
    "text",
    [
        "die dreizehn mal zwei",
        "die 13 x 2",
        "13 x 2",
        "13x2",
        "die zwölf mal drei",
        "die 13 x 2 bitte",
    ],
)
def test_n_times_m_asks(text):
    """#677: the number in front of "mal" became the quantity and the one
    behind it the dish, without a question."""
    assert sole_item_number(text) == (None, True)


@pytest.mark.parametrize(
    "text", ["zweimal die 13", "zwei mal die 13", "die 13 zweimal"]
)
def test_a_quantity_before_an_article_or_behind_the_number_is_still_one(text):
    ref, unclear = sole_item_number(text)
    assert not unclear and ref is not None and ref.text == "13"


THIRTY = CardFormat.from_items([("30", "Hauptspeisen"), ("30a", "Hauptspeisen")])


@pytest.mark.parametrize(
    "text", ["die 30, ah", "Die 30, A.", "die 30 ah", "Nummer 30, a"]
)
def test_a_letter_behind_a_pause_is_a_candidate_that_is_asked(text):
    """#677: "ah" and a lone letter behind the number went to the name search
    as a dish "ah" and ended not found."""
    ref, unclear = sole_item_number(text, THIRTY)
    assert not unclear and ref is not None
    assert ref.cards == ("30", "30a") and ref.heard == ("30a",)


@pytest.mark.parametrize("text", ["die 30, ah", "Die 30, c."])
def test_a_letter_behind_a_pause_without_the_lettered_dish_is_not_dropped(text):
    """No 30a on the menu: the plain 30 is not taken unasked, the sentence
    stays for the name search as before."""
    assert sole_item_number(text, LETTERED) == (None, False)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("hundertundfünfzehn", 115),
        ("zweihundertundzwei", 202),
        ("hundertfünfzehn", 115),
    ],
)
def test_hundred_and_a_rest_in_one_word_is_a_number(text, value):
    """#677: "hundertundfünfzehn" written as one word was no number."""
    assert parse_cardinal(text) == value


def test_hundred_and_alone_is_no_number():
    assert parse_cardinal("hundertund") is None


@pytest.mark.parametrize(
    ("text", "together"),
    [
        ("Wir kommen zu viert.", {4}),
        ("Zu zweit, morgen um sieben.", {2}),
        ("Wir sind zu Fünft", {5}),
        ("zu zwölft", {12}),
        ("zu acht oder zu neunt", {8, 9}),
        # Nothing beyond the closed set, and no "zu" no count.
        ("zu dreizehnt", set()),
        ("die vierte Nummer", set()),
        ("Wir sind viert", set()),
        ("Kommen Sie zu uns", set()),
        # A party of one, by its three fixed forms only.
        ("Einen Tisch für eine Person", {1}),
        ("für einer Person", {1}),
        ("Ich bin allein", {1}),
        ("keine Person", set()),
        ("die Personenzahl", set()),
        ("ein Tisch", set()),
    ],
)
def test_find_together_reads_the_closed_set(text, together):
    assert find_together(text) == together


# int() refuses a run of more than 4300 digits: an alias of the menu import or
# a dish name the search normalises must not take the import or a call down.
HUGE = "9" * 4400


@pytest.mark.parametrize(
    "text", [f"Ente {HUGE}h", f"Ente {'0' * 4400}5h", f"Nummer {HUGE}"]
)
def test_a_run_of_thousands_of_digits_is_no_number_and_no_crash(text):
    from api.domain.menu.normalize import normalize_query

    assert isinstance(normalize_query(text), str)
    assert find_numbers(text) == [] or all(n <= MAX_VALUE for n in find_numbers(text))
    ref = find_item_number_ref(text)
    assert ref is None or ref.valid is False
