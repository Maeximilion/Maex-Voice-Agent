# 04 – Agent-API und Tool-Verträge

> Diese Endpunkte ruft die Voice-Plattform auf, während der Kunde in der Leitung wartet.
> Basis: `POST /v1/tools/<name>` · Auth: `Authorization: Bearer <AGENT_API_TOKEN>` · `Content-Type: application/json`

---

## Gemeinsame Regeln

**Jeder Request enthält:**
```json
{ "call_id": "uuid", "tenant_id": "uuid", "...": "toolspezifisch" }
```

**Jede Antwort hat dieselbe Hülle:**
```json
{ "ok": true, "data": { }, "say": "kurzer Satz für den Agenten oder null" }
```
```json
{ "ok": false, "error": { "code": "not_found", "message": "…" }, "say": "…" }
```

The envelope also carries what the framework answers itself (#252): an unknown path is `not_found` with status 404, a wrong method `invalid_input` with 405. A `reserved_for` that no calendar holds (the first and last days of the year range, where adding a time zone or a day overflows) is `invalid_input` like any other malformed field, in the tools and in the conversation core.

Below `/gui/` the same envelope keeps an error status (repo audit, 27.10.2026): an unhandled error is 500, a malformed path or field 422, an `AppError` no view catches 500. The tablet's htmx swaps every answer below 400 into the page, so a 200 put the JSON where the header and its pause button stood (`api/main.py` `_status`, `api/gui/static/app.js`). The agent's paths keep 200.

- `say` ist ein **Vorschlag**, kein Zwang. Es hält die Formulierung heikler Fälle (ausverkauft, außerhalb der Zone, Allergene) im Code statt im Modell.
- **Fehlercodes:** `invalid_input` · `not_found` · `ambiguous` · `closed` · `out_of_zone` · `below_minimum` · `conflict` · `service_unavailable` · `out_of_time` (phone line only: a statement of a tool the model called ran into what was left of the guest's turn, `db.bounded_by`; the core hands the call over like after a late answer)
- **Nie** ein Stacktrace, nie ein HTTP 500 ohne JSON-Körper. Der Agent muss jede Antwort vorlesen können.
- **Latenzbudget:** 300 ms p95 bei lokaler DB. Wird in den Tests gemessen (`p95_ms` in `api/tests/conftest.py`, 20 Aufrufe je Messreihe).
  - **Messverfahren:** bis zu 3 Messreihen. p95 gilt über alle bisher gemessenen Aufrufe (20, 40, dann 60), keine Reihe wird verworfen; liegt es unter dem Budget, endet die Messung. Die Grenze ist lokal und in CI dieselbe, 300 ms.
  - **Begründung:** Auf geteilten CI-Runnern laufen Push- und PR-Lauf plus `docker-smoke` gleichzeitig. Einzelne Ausreißer hoben p95 dort auf 560 ms (18.09.2026), lokal liegt es bei 10 bis 21 ms. Bei 20 Aufrufen reichen 2 Ausreißer für Rot, bei 60 sind bis zu 3 erlaubt; das ist weiter echtes p95. Ein Überschreiten in mehr als 5 Prozent der Aufrufe bleibt rot, auch wenn es nur zeitweise auftritt (Codex-Review PR #110).
  - Nicht erlaubt: Latenztests überspringen oder die Grenze anheben. 300 ms ist die Zusage an den Telefonpfad.
- **Schreibende Tools** brauchen `idempotency_key`. Gleicher Schlüssel → gleiche Antwort, kein zweiter Vorgang. Nur im selben Anruf: gehört der Schlüssel zu einem Vorgang eines anderen Anrufs, ist das `conflict`, nie dessen Antwort. Im eigenen Gesprächskern bildet der Code den Schlüssel immer selbst, einen Schlüssel vom Modell gibt es nicht - aus der **geprüften** Anfrage mit allen gespeicherten Feldern: eine geänderte Notiz ist ein neuer Entwurf, `options: []` und ein weggelassenes Feld sind derselbe (T-4.10). Two refinements for drafts (#862): a replayed `create_reservation` draft of the same call is its slot checked again (section `create_reservation`); for `draft_order` the same key answers the same only while its draft is the call's latest, and once the call drafted a table or an order after it, the request goes back on a change of mind and is drafted anew under a successor key, checked like any correction. The same holds for a draft the conversation no longer holds for a yes (#952): one the guest cancelled, and one a side question, a correction or a changed number or address took out of the read-back; the agent passes the order it holds (`dispatch(pending_order=...)`), and a draft of the call that is not that one is drafted anew; the HTTP tool keeps no conversation and replays as before. A decided draft (confirmed, cancelled) is replayed as it stands.
- Jeder Aufruf landet mit Dauer und Ergebnis in `calls.tool_calls`.
  A tool name the model made up is logged as `unknown_tool`, never as written: it can carry a guest's sentence, health words too (L13).

---

## `get_service_status`
Immer der erste Aufruf. Klärt, ob überhaupt etwas geht.

**Request**
```json
{ "call_id": "…", "tenant_id": "…" }
```
**Response**
```json
{
  "ok": true,
  "data": {
    "is_open": true,
    "closes": {
      "dinein": "2026-09-15T21:00:00Z",
      "pickup": "2026-09-15T19:30:00Z",
      "delivery": "2026-09-15T20:00:00Z"
    },
    "reopens": { "dinein": [], "pickup": [], "delivery": [] },
    "pickup_enabled": true,
    "delivery_enabled": true,
    "reservations_enabled": true,
    "pickup_wait_minutes": 25,
    "delivery_wait_minutes": 50,
    "sold_out": [{ "number": "23", "name": "Frühlingsrollen" }],
    "call_mode": "primary"
  },
  "say": null
}
```
Geschlossen → `is_open: false` plus `say` mit den nächsten Öffnungszeiten.
One close per service (#1271, Maxi 13.12.2026): `closes.dinein` answers "bis wann haben Sie offen" and a guest who wants to eat in, `closes.pickup` and `closes.delivery` how long that service takes an order. Each is the end of the service's window that runs now, `null` when it runs none or the team switched the service off. `prompts/tools_v3.md` says which field answers which question. `reopens` (#1278) lists each service's windows that open later on the same local day, each as `[opens, closes]`, empty when there is none or the team switched the service off: at 12:00 with lunch to 14:00 and evening 17:00 to 22:00 `closes.dinein` is 14:00 and `reopens.dinein` holds 17:00 to 22:00, and the model names both; before lunch it holds both windows, so the evening is never hidden behind the next one. Tomorrow's windows are no answer to "heute". A window the spring change skips whole is left out. A table asks `check_slot`.
`call_mode` is the mode that holds at the moment of the request, a window of `call_mode_windows` included (T-8.1, docs/02 §4).

---

## `find_customer`
Nur sinnvoll, wenn die Nummer übermittelt wurde.

**Request** `{ "call_id": "…", "tenant_id": "…", "guest_name": "Müller" }`; `guest_name` is optional, what the guest said. The number is the one the call came from (`calls.caller_id`); a `caller_id` in the body is ignored (security audit 02.11.2026)

**Response**
```json
{
  "ok": true,
  "data": {
    "found": true,
    "customer_id": "…",
    "address_id": "…"
  },
  "say": "An dieselbe Adresse wie beim letzten Mal?"
}
```
Ids only (legal check L12): the agent never says stored data aloud unprompted, so no name, address or order count leaves the tool, and the model cannot say what it was not given. `address_id` is the default address, `say` the question for it; without a default address both are null.

Unbekannt → `found: false`, `say: null`. **Nie** raten, welcher Kunde gemeint sein könnte. The same `found: false` for an objection to recognition on the number (`recognition_objections`), a blocked customer, several customers on the number without a `guest_name` that tells them apart, and a name that does not match: that is a new customer, the record of the other stays closed. Only a customer with a confirmed delivery from their own line (`order_count`) is recognized, a blocked one still counts in "several": a draft nobody said yes to writes a row, and so do a booking under a number the guest only named and a delivery on a number with an objection (`draft_order` below), and neither may give its name to whoever calls from that number later (security audit 02.11.2026).

Built as an HTTP tool (T-6.2 part 1, 01.11.2026), in the core since T-6.5 (`agent/dispatch.py`). In both the number is always the one of the call (`calls.caller_id`, `customers.recognize`), never one a model writes or a tool request carries; `calls.caller_id` is what the voice layer gave at the start of the call, in its own process. `POST /v1/calls/start`, which takes any caller ID, exists in dev and test only (Maxi, 03.11.2026, #252), so outside them no holder of `AGENT_API_TOKEN` can open a call in the name of a guest. In the core `guest_name` passes only as the guest said it (`guards._guest_details`): trying numbers or names would read out who stands behind them. A withheld caller ID, one that is no number, or a call of another tenant gives `found: false`. The state keeps `found` and `address_id` under `customer`, no stored word (L12).

---

## `search_menu`
Das wichtigste Tool. Hier entsteht der meiste Fehler-Spielraum, deshalb strenge Regeln.

**Request**
```json
{ "call_id": "…", "tenant_id": "…", "query": "einmal die Nummer dreiundzwanzig", "max_results": 3 }
```
**Response**
```json
{
  "ok": true,
  "data": {
    "match_type": "exact_number",
    "results": [
      {
        "menu_item_id": "…", "number": "23", "name": "Frühlingsrollen (4 Stück)",
        "price_cents": 690, "sold_out": false,
        "option_groups": [
          { "group": "Sauce", "required": false,
            "options": [{ "name": "süßsauer", "price_delta_cents": 0, "default": true },
                        { "name": "Erdnuss", "price_delta_cents": 50, "default": false }] }
        ]
      }
    ]
  },
  "say": null
}
```

**Auflösungsreihenfolge**
1. Zahl im Text → exakter Treffer auf `menu_items.number` → `match_type: "exact_number"`.
   Kartennummern tragen Buchstaben: eine Endung a bis g („23a", „25g", auch
   „fünfundzwanzig G" oder „25 g") und ein Präfix, wenn die Karte es hat
   („S12", „SM1", T-4.12). Welche Präfixe gelten, liest die Suche aus den
   aktiven Nummern der Karte (`items.card_format`), nie aus dem Code. Gesagt
   wird das Präfix als Buchstabe („S 12"), buchstabiert („Es zwölf", „Es Em
   eins") oder als Kategoriewort („Sushi zwölf"), wenn alle Nummern mit diesem
   Präfix in einer einwortigen Kategorie stehen und diese Kategorie keine Nummer ohne Präfix hat. Ein Kategoriewort kann mehrere
   Präfixe meinen („Sushi" trägt S und SM): die Suche schlägt alle nach, genau
   ein Treffer ist `exact_number`, zwei sind `ambiguous` („Sushi eins" → S1 oder
   SM1), keiner `not_found`. Nie wird aus einer Präfixnummer die Zahl allein:
   „S 13" findet nicht Gericht 13, „Nummer 23g" nicht die 23. Ein Präfix vor
   einer Zahl über 999 („S1000", „Sushi tausend") ist auch ohne „Nummer" eine
   genannte Nummer und `not_found`, nie eine Namenssuche. Eine Nummer mit
   Präfix ist nie eine Menge: direkt neben einem Namen („S12 Lachs") oder
   hinter einer Ziffer bzw. „die 23" fragt die Suche nach der einen Nummer; mit
   „und" oder Komma getrennt („S12 und Pho Bo") sind es zwei Positionen wie bei
   einer Zahl ohne Präfix. Nur ein Zahlwort davor ist die Menge („zwei S
   zwölf"). Buchstabiert („Es zwölf") zählt nur am Satzanfang, auch nach Wunsch
   oder Gruß („Ich hätte gern Es zwölf", „Hallo, Es zwölf"), nie nach einem Verb
   („nehme ich es zwei" ist kein S2). A word the speech recognition writes for a
   letter adds a candidate: every engine measured writes „S zwölf" as „ist zwölf"
   (T-10.3), so „ist" directly before a number, set apart from it, keeps the S
   number next to the plain one („12 oder s12"), after any lead („Ich nehme ist
   zwölf"). Such a number is never taken without a question, whichever of the two
   the menu has (Codex PR #257): with both the search asks by name („Meinen Sie
   Nummer 12, Wan-Tan-Suppe oder Nummer S12, Thunfisch Maki?"), with one it offers
   that one („Meinen Sie Nummer S7, Gurken Maki?", `ambiguous` with one result),
   because the dish that exists may not be the one that was said. With none it is
   `not_found`. Next to another dish („Ist zwölf und Pho Bo") it is a position of
   its own, like the S12 said clearly. Only where the menu has the prefix S, and only in a
   pure number sentence: next to a name the sentence is what it was („das ist 5g
   Zucker"). The same behind the number: the speech recognition writes a trailing
   letter as a word („26d" as „sechsundzwanzig der", „30a" as „dreißig ja"; run
   on the real menu, docs/20 §11), and each of those words is filler in a number
   sentence. Where such a word (`ja` for a, `war` for b, `der` and `dann` for d,
   `die` for e or g, `äh`, `eine` and `einen` for e, `ist` for f) stands
   directly behind a number, plain or with a prefix („S sieben ja" is S7 or S7a,
   Codex PR #282), at most a comma or a hesitation in between („die 26, ähm,
   der"), with nothing but filler or the quantity behind it („die 26 der noch",
   „die 26 der zweimal", „Nummer 35 ja genau"; „die 26 eine Portion" is the
   quantity alone), and the menu has that number with that letter, the lettered
   number is a second candidate („26 oder 26d") and never taken without a
   question: the search asks by name („Meinen Sie Nummer 26, ... oder Nummer 26d,
   ...?"), or offers the one dish the menu has (eval `abholung_0080`). A full stop
   behind the number ends the order: „Die 26. Ja, gerne." is the 26 and an
   answer. Without that card number on the menu nothing changes: „Nummer 26 der"
   stays the 26, and „die 26 bitte" stays it on every menu. Eine genannte, nicht
   vorhandene Nummer
   als Wort wird abgesetzt vorgelesen („s tausend"). Präfixe, die schon Menge,
   Marker oder gesprochenes Wort sind (`x`, `st`, `nr`, `no`, `hm`, `ja`, `es`,
   `so`, `um`, `zu`, `da`, `du`, `er`, `ob`), lehnt der Import mit eigener
   Meldung ab.
   Eine Zahl wird nur dann direkt als Kartennummer genommen, wenn der ganze Satz
   genau diese eine Nummer ist (Regel A): Marker („Nummer", „Nr."), Füllwörter,
   Zögerlaute und **eine** Menge dürfen daneben stehen, sonst nichts.
   „Einmal die Nummer 23 bitte" und „zweimal die 23" sind damit `exact_number`,
   ebenso „Hallo, ich würde gern die 13" und „dazu die 24". Ein „und" ganz vorn
   setzt die Bestellung fort („Und noch die 24"). Steht davor schon eine Menge
   („zweimal und die 24") oder ein Marker („Nummer und 24"), folgt ein Zehner
   („und zwanzig", abgeschnitten aus „drei und zwanzig") oder steht es zwischen
   zwei Zahlen („die 23 und die 24"), ist der Satz mehrdeutig. The tens count
   in digits as well („und 20", „und 20 mal die 13") and across a pause, which
   is punctuation, a hesitation or „bitte" („und äh zwanzig", „und... 20");
   an article, opening word, marker or prefix keeps the continuation („und
   noch die zwanzig" is the 20, Codex PR #147).
   Steht **Inhalt** daneben, trennen sich zwei Fälle: mit Marker („die Nummer 23
   und einmal Pho Bo") ist es `ambiguous` mit der Frage nach der einen Nummer.
   Ein Wunsch daneben („Nummer 23 mit Erdnusssauce", „die 23 ohne Karotten")
   wird vorher abgetrennt, siehe **Wünsche zur Position** unten. **Ohne** Marker ist es gar kein Nummernsatz, und
   die Namenssuche liefe über den ganzen Satz und fände nur Pho Bo. Deshalb
   prüft `search_menu` vorher mit `split_positions`, ob der Satz mehrere
   Positionen nennt: dann `ok: false`, `error.code: "ambiguous"`, `say` („Einen
   Moment, ich nehme das der Reihe nach auf.") lässt den Gast warten, statt ihn
   um eine Wiederholung zu bitten, `message` nennt die Teile („mehrere
   Positionen: die 23 | einmal Pho Bo"), der Aufrufer fragt je Teil. Keine
   Position fällt mehr still weg. Der eigene
   Gesprächskern (`agent/dispatch.py`) fragt nicht nach, sondern zerlegt selbst
   und sucht je Teil: Antwort `match_type: "positions"` mit einem Eintrag je Teil
   (`query`, `ok`, Treffer oder `error_code` und `say`). The only allergy of a
   sentence that clearly names several dishes, or names one while the order
   (`cart` of the state) already holds another (#1084, then as `positions`
   with one entry; not for a dish that is out, and not in the turn that
   answers the question), stays on none of them (Maxi,
   27.11.2026, #1067): the answer carries it as `allergy`, its `say` ends in
   „Gilt dies für alle Speisen oder für eine einzelne?" (a fixed sentence of
   an allergy turn; behind the question of a part still open, #1115), and the guest's answer decides which dishes get the note. Trennt der Satz allein
   nicht („die 23 und Pho Bo": „Pho Bo" ohne Menge), prüfen beide Wege mit der
   Karte (`position_parts` in `domain/menu/search.py`): trifft jedes Stück an
   den Trennern für sich eindeutig ein anderes Gericht, sind es mehrere
   Positionen - über HTTP die Rückfrage, im Gesprächskern die Suche je Teil;
   sonst war das „und" Teil eines Namens. Steht der ganze Satz selbst auf der
   Karte („Fisch und Chips" als Alias oder als Name, auch mit Menge und
   Füllwort: „einmal Fisch und Chips, bitte"), bleibt er ein Gericht, auch wenn
   die Stücke einzeln treffen. Ein Stück mit „mit", „ohne", „extra" vorn ist ein
   Hinweis zur Position davor („die 23, mit Reis"), nie eine eigene. Dasselbe
   Gericht mit denselben Worten zweimal („Pho Bo und Pho Bo") sind zwei
   Positionen; mit anderen Worten („Pho und Pho Bo") bleibt der Satz ganz.
   Hängt der ganze Satz als Alias an mehreren Gerichten, fragt die Suche nach.
   Dasselbe gilt für benachbarte Stücke mitten in einer Aufzählung: „Fisch und
   Chips und Pho Bo" sind zwei Positionen, geprüft von links, das längste Stück
   zuerst. Eine Spanne ist nie länger als der längste Name oder Alias der Karte
   (in Stücken an den Trennern): ohne Namen mit „und" gibt es keine
   Spannenprüfung, eine lange Aufzählung bleibt im Latenzbudget.
   A part the sentence cut off gets the same check with the menu (eval
   `abholung_0081`): of „die 25, zweimal die 12 und die S12" the sentence alone
   cuts off „zweimal die 12 und die S12", because „die S12" (a prefix, no
   quantity) and a name without a quantity („… und Pho Bo") open no position
   without the menu; checked like a sentence of its own, the part gives its two
   positions. A piece that is one card number is a position whether the menu has
   it or not (eval `abholung_0082`): „zweimal die 99 und Pho Bo" is the 99,
   answered with `not_found`, and Pho Bo once. Kept whole, the name search found
   Pho Bo alone and took it twice. Any other piece that hits nothing still makes
   the „und" part of a name. A piece with an unclear number makes the whole
   sentence `ambiguous` with the question for the number (Codex PR #147): before,
   the sentence went whole to the name search, which strips the numbers, so
   „einmal Pho Bo, und 30" was Pho Bo alone. The same holds for the dish part in
   front of a wish („und 30 mit Reis" asks; before, „mit Reis" was searched as a
   name). A pause at the „und" of a spoken number („die drei und äh zwanzig",
   „die drei äh und zwanzig") keeps it one piece, and the sentence asks whether
   it is 23 or the 3 and the 20, also next to a prefix, a letter or a name. A
   comma on either side of the „und" is the same pause („die drei, und zwanzig
   Frühlingsrollen", „die drei und, zwanzig"), and so is a sentence that starts
   with the cut-off half („und äh, zwanzig", #328). A unit right before a tens
   word without any „und" („drei zwanzig", „die 3 20") is two numbers or a 23
   whose „und" the ear lost: the sentence asks as well (#325), also with a
   hesitation between them („Nummer drei äh zwanzig Portionen"), while a bare
   comma separates („die 3, zwanzig Portionen" is 20 of the 3). „die eine
   zwanzig" is the 20, the „eine" its article; before a tens quantity it
   cannot be one, and „eine zwanzig Portionen" asks. The tens half of such a number is
   no quantity („drei und äh zwanzig Portionen" is not 20 portions, #328). A
   hesitation counts however the ear spells it („äh", „ähh", „äääh", „öh",
   „eh", „hmm"); „ah" and „oh" do not, the ear writes them for the letters a
   and o (#327). When a name before the unclear number hits several dishes
   („einmal Suppe, und 30"), the sentence still asks for the number instead of
   searching the name alone (#328). In a sentence of several parts only the part
   with the unclear number asks („die 13 und die 24, und 30": the 13 is taken).
   **Ein Satz, eine Position:** wer mehrere Positionen in einem Satz aufnehmen
   will, zerlegt ihn **vor** der Suche und fragt `search_menu` je Position. Die
   Zerlegung gehört zum Bestellfluss, nicht in `search_menu`: sie steht in
   `domain/menu/split.py` (`split_positions`, T-4.5). Getrennt wird an „und",
   „sowie" und Komma, aber nie bei Korrektur oder Alternative („23, nein 24",
   „23 oder 24") und nie, wenn ein Teil nur Zögerlaut ist („23, äh, 24") -
   dann bleibt der Satz ganz und `search_menu` fragt laut nach. Jeder
   Teil muss mit einer eigenen Position beginnen (Nummer, Menge oder „ein/eine";
   „Schärfe 2" beginnt keine) und
   darf nach Menge und Nummer nicht mit „ohne", „mit" oder „extra" weitergehen
   („2 x ohne Koriander"); „Ente süß und sauer" und
   „Nummer 23, ohne Zwiebeln" bleiben so ein Satz. Ein solcher Teil hängt
   wieder an dem davor, die übrigen Grenzen bleiben: „die 23 und eine Ente süß
   und sauer" ergibt zwei Positionen. Nach „hundert" hängt „und" nur eine Zahl
   an („hundert und eins"), keine neue Position („die hundert und eine Cola").
   Einleitende Wörter („dazu", „außerdem") vor einer Position stören nicht.
   A card number named with its own word („die 13", „Nummer 13", „zweimal die
   13") opens a position even with a wish behind it: „die 23 ohne Karotten und
   die 13 mit Allergie" is two positions, each with its own wish, and a
   correction in front of it („die 23, quatsch, die 24 mit Reis") still keeps
   the sentence whole. Behind a number „ich meine" or „meine ich" takes back
   wherever it stands in the piece („die 23, ich mein die 24", „die 23, die
   24 meine ich", „die 23, die 24, meine ich"), read as words, since the
   search finds „Chow Mein" in „ich mein"; a card number behind words („die
   23, sorry, Pho Bo die 13") counts as a number after the piece. For the number with
   a wish of its own only digits count, behind „die/der/das/den" two or
   more, behind „Nummer" a single digit too; an article, a number word or a
   single digit often points back at portions just named („zweimal die 13,
   die eine mit Erdnussallergie") and stays with the position before, as does
   a quantity („die 2 x ohne Koriander"). And only a sentence that said
   nothing but plain card numbers before opens such a position, for a number
   not said yet: after a dish named by its name, a count or any other number
   word („zwei Pho Bo, die 13 ohne Koriander", „zwanzig Pho Bo, die 12 ohne
   Koriander", „zweimal die 13, die 13 mit Erdnussallergie") the part stays
   with the position before, and the sentence asks.
2. Alias-Tabelle, exakt → `match_type: "alias"`. An alias on several dishes, or
   beside another dish whose name is the same once normalised, gives
   `ambiguous`; after an exact alias that name must keep its numbers („der Sake
   100 ml" is not the „Sake 200 ml") (#676, repo audit 13.12.2026), counted as
   said, word or digits: „Menü zwei" and „Menü 02" ask like „Menü 2" (#1272).
3. Unscharfe Suche über Name und Alias (Trigram) → nur Treffer über Schwelle
   - genau ein Treffer über der hohen Schwelle → `match_type: "fuzzy_single"`
   - mehrere → `match_type: "ambiguous"`, bis zu 3 Vorschläge, der Agent **muss** nachfragen
     (the core keeps the question for the turn that answers it: docs/05 §5 `kept_question`, #1244)
   - keiner → `ok: false`, `error.code: "not_found"`

**Heute aus (T-4.8).** Ein Treffer, den das Team am Tablet auf „Gericht aus" gestellt hat, kommt mit `sold_out: true` und einem `say`: „Frühlingsrollen ist heute leider aus. Stattdessen hätte ich Nummer 24 Sommerrollen." Die Alternativen sind bis zu zwei aktive, nicht ausverkaufte Gerichte derselben Kategorie, die nächsten Nummern nach dem ausverkauften, dann von vorn; gibt es keine, bleibt nur der erste Satz. Nie etwas, das nicht auf der Karte steht (D8). `get_item_details` und `draft_order` nennen weiter nur „heute aus".

**Formen von „nicht eindeutig".** Sie unterscheiden sich darin, ob es etwas
vorzuschlagen gibt:

| Lage | Antwort |
|---|---|
| Mehrere Gerichte passen (Alias oder Trigram) | `ok: true`, `match_type: "ambiguous"`, bis zu 3 Vorschläge in `results` |
| Der Satz nennt keine eine Nummer („23 oder 24", „Nummer 23, nein", „Nummer 47, die Ente") | `ok: false`, `error.code: "ambiguous"`, kein `results`, `say` fragt nach der einen Nummer |
| Der Satz nennt mehrere Positionen ohne Marker („die 23 und einmal Pho Bo") | `ok: false`, `error.code: "ambiguous"`, kein `results`, `say` „Einen Moment, ich nehme das der Reihe nach auf.", `message` nennt die Teile |

**Wiederholen, was verstanden wurde (nur Gesprächskern, Maxi PR #127):** jeder
eindeutige Treffer (`exact_number`, `alias`, `fuzzy_single`, nicht ausverkauft)
kommt im Agenten mit einem `say`, das ihn sofort wiederholt, bei `positions`
alle eindeutigen Teile in einem Satz. Each hit comes back as its number with
the menu's name of the dish, however the guest named it („Gern, die 23, Pho Ga
und die 13, Pho Bo.", „Alles klar, die 48, Ente süß-sauer."): not what was
said, but what the system made of it, so a 14 heard as 40 is caught at once
(#1131, Maxi 01.12.2026). Ohne Menge, die kommt mit dem `readback`. When the
guest's whole sentence is one card number and the search found exactly that
dish, the core plays the sentence itself the moment the search answers, while
the model works on (`agent/loop.py` `_early_echo`), and the model gets it as
`said` instead of `say`. The guest may talk over it, and the next number said
right behind it is a turn of its own. Not for a question („Die 13?", „War das
die 13"), not before the greeting, while the recording question waits, to a
guest who takes the agent for a person, in a table's call, or in a call about
an allergy, where the allergen rules decide what the guest hears about a dish.
Die
Einleitung wechselt, gewählt aus dem Gesagten, nicht zufällig: ein Replay sagt
dasselbe. Unklare Teile behalten ihr eigenes `say` und werden nacheinander
gefragt. The `say` of `positions` also carries the sentence of every part it
did not take (not on the card, unclear, sold out), after the repeat (#1115,
option A, Maxi 12.12.2026): a model speaks that `say` word for word, so a
sentence only in its position is never heard („Gern, die 13, Pho Bo. Die
Nummer 99 habe ich nicht auf der Karte. Können Sie das noch einmal sagen?").
What tells comes first, in order (the repeat, a wish's note, a sold-out dish
with what is left), then what asks, in order (a wish's group question, a part
not on the card or unclear, the scope question of an allergy last), each
sentence once, so the sentence ends in a question. Told or asked by where it
comes from, never by a "?", which the guest's own words can carry. One
question as a rule; several only when several parts are open, since a model
keeps nothing of the result but `last_say` and a question held back would be
lost (deep review of #1115); two parts that ask alike ask twice. One
exception, as before #1115: beside an allergy on a dish without its
ingredient, whose question the model asks, no part asks, or the guest's
next words would be noted as the ingredient (Codex PR #139); an allergy that
waits for its dishes is asked about with the scope, so the parts still ask.
Über HTTP bleibt `say` bei eindeutigen Treffern leer.

Die zweite Form hat bewusst keine Vorschläge: welche Gerichte gemeint sein
könnten, ist nicht entscheidbar, solange die Nummer nicht feststeht. Der Agent
liest `say` vor und fragt nach. Eine Nummer, die es nicht gibt, bleibt
`not_found` — die Suche weicht nie auf ähnliche Namen aus.

**Wünsche zur Position (T-4.10, Entscheidung D8):** steht ein Wunsch im Satz
(„die 23 ohne Karotten", „die knusprige Ente mit Nudeln statt Reis"), trennt
`domain/menu/wishes.py` ihn vom Gericht; gesucht wird das Gericht, der Wunsch
kommt als `wish` mit:

| `wish.kind` | Bedeutung | Was der Agent tut |
|---|---|---|
| `note` | Weglassen („ohne", „kein") | als `note` der Position in `draft_order`, ohne Preis |
| `option` for a register deduction | the removal names an option whose name begins with a removal word („ohne Fleisch" for the register's „Ohne Fleisch" -1,00 EUR); plain removals next to it are its `note`, anything else is read as a `note` as before (docs/24) | as an option with its `price_delta_cents`; read back without „mit" („die 13, Pho Bo, Ohne Fleisch, ein Euro günstiger") |
| `option` | steht als Option des Gerichts auf der Karte; `group`, `option`, `price_delta_cents` und `reason` aus `item_options`. Two options from different groups („mit Huhn und Nudeln"): each in `options` (`group`, `option`, `price_delta_cents`, `reason`), `option` reads them back as one, each with its delta („Huhn, ein Euro günstiger, und Nudeln, 3 Euro Aufpreis"), `group` and `price_delta_cents` stay empty; two of one group, one not on the card or one in two groups: `unknown`. A group counts as named only by its whole name, right after „als" or right after its option („Reis als Beilage", „Erdnuss Sauce"), a name like „Extra" only after „als"; it belongs to the option before it | in `options` von `draft_order`; der Aufpreis wird sofort mit wiederholt |
| `allergy` | eine eigene Allergie oder Unverträglichkeit („ich vertrage keine Erdnüsse", „Erdnussallergie", „Nuss- und Sesamallergie", „Laktoseintoleranz"); jede genannte Zutat kommt in den Hinweis | `text` is a kitchen note the model may take („WICHTIG !!! Allergie: <Zutat>", E14, Maxi 15.11.2026), `ingredient` the ingredient; the model writes the note in `draft_order`, repeated in the `readback`; `say` without a promise that the dish is free of it. Without an ingredient `say` asks nothing: the model asks what it is against. A removal said before the allergy, or after it with „ohne", stays (#252): `text` ends with it („WICHTIG !!! Allergie: Erdnuss. Ohne Zwiebeln"); while the ingredient is still asked for, it waits in `wish.note` and goes after the note made from the answer. A plain „kein X" said behind the allergy is the guest's word about it and joins `ingredient` as said („Erdnussallergie, kein Sesam" gives „WICHTIG !!! Allergie: Erdnuss, kein Sesam", Maxi 12.12.2026), so it goes to every dish the allergy is for and is not read back as the dish's own removal; a „kein" that does not open its clause or names a person, an allergy word, a number or nothing („sonst keine bekannt", „kein Sesam, und mein Mann ...") reads as before. An addition next to an allergy is not taken (#1119 item M). A phrase that only denies an allergy („ich habe keine Erdnussallergie", „ich bin nicht gegen Erdnüsse allergisch", „gegen nichts allergisch") is no allergy: only the wishes around it count („ich habe keine Allergie, aber bitte ohne Koriander"), without one there is no `wish`. A negation mixed with more („keine Allergie gegen Erdnüsse, aber gegen Sesam") gives an allergy without `ingredient`: `say` asks what it is against, the ingredient is never read from such words. Only a closing „sonst keine (weiteren) Allergien" after a named allergy does not count as such a negation. A denial does not reach over a bare „und" to an allergy adjective with an ingredient („ich habe keine Allergie und allergisch auf Erdnüsse"): that is asked about; a second noun stays denied („keine Allergien und Unverträglichkeiten gegen Laktose"). An ingredient behind the same „gegen" or „auf" again belongs to the list („allergisch gegen Erdnüsse und gegen Sesam"), a time or a clause of its own does not („und gegen 18 Uhr", „und auf Diät", „und möchte bestellen"). The ingredient is read from the whole sentence, so a removal said right before the allergy may also be listed as an allergy, the safe side. Nothing is noted with a gap (#207, PR #361): where more follows than the parser reads, the ingredient stays open and `say` asks what it is against; the words it did not read never go on the note. That is a list behind the allergy word that closes a phrase („gegen Erdnüsse allergisch und gegen Sesam", „Erdnussallergie, außerdem gegen Sesam", „Erdnussallergie und Sesam", „Erdnussallergie, leider"), „aber auch" with more („allergisch gegen Erdnüsse, aber auch gegen Sesam"), a „gegen" with one word that no list holds („und meine Frau gegen Sesam"), and an allergy word that names an allergen the parser does not read („laktoseintolerant", „Erdnussallergiker"). A time, an order verb, a new subject or dish, „danke" or a new sentence behind the allergy word asks nothing („und gegen 18 Uhr", „und möchte bestellen", „. Und Cola"); a bare word behind a word that names no allergen („mit Allergie und Frühlingsrollen") asks as before. A „keine" that an „aber" or „bitte" leads to opens a removal like „ohne" („aber bitte keine Zwiebeln", #331), unless it denies an allergy word („aber keine weiteren Allergien"). A removal waiting in `wish.note` that is longer than an order line allows (200 characters) is dropped, as on the kitchen note (#331) |
| `unknown` | steht nicht auf der Karte | nicht anbieten: `say` („Den Wunsch … kann ich leider nicht anbieten"), das Gericht bleibt wie auf der Karte |
| `open` | bei mehreren Treffern, oder die Option steht in zwei Gruppen (`groups`, „Reis" als Beilage und als Extra), unless the guest names one of them („mit Reis als Beilage") | nachfragen: erst das Gericht wählen lassen, bzw. `say` fragt nach der Gruppe |

„extra" or „noch ... dazu" before an option of a required group other than the size
(„die 47 mit extra Huhn") is `unknown`: the group only swaps a choice, it has no extra portion.
Weglassen zusammen mit einer Zugabe („ohne Zwiebeln, dafür mit Nudeln") wird nie
zur freien Notiz: die Zugabe ist `option` oder `unknown`, das Weglassen steht in
`wish.note` und gehört als `note` in `draft_order` - sonst bekäme die Küche eine
Zugabe ohne Preis. Eine Menge im Wunsch („ohne Zwiebeln, zweimal") bleibt bei
der Position, nicht im Hinweis. Eine Frage nach den Allergenen („welche
Allergene sind drin") ist kein Wunsch, sondern der Allergenpfad.
Gehört der „Wunsch" zum Namen („Sommerrollen mit Garnelen"), ist er keiner.
Steht im Wunsch eine Zahl („Nummer 23 mit 2 Soßen"), gilt Regel A und die Suche
fragt nach der einen Nummer. Nennt der Satz mehrere Positionen, wird zuerst
zerlegt, der Wunsch gehört dann zu seinem Teil (`positions[].wish`). Der Satz
zur Allergie ist ein Entwurf und wird vor dem Echtbetrieb mit dem Rechts-Check
abgestimmt (docs/09); der Wortlaut des Küchenhinweises steht fest (E14).

**A dish behind a wish (#1110).** A wish runs to the end of the sentence, so
a dish said behind it would end in the kitchen note. The search asks
(`ambiguous`, say „Gehört „…“ zu Ihrem Wunsch bei …, oder möchten Sie das
zusätzlich bestellen?") when the wish holds a card number („die 13, kein
Koriander und die S12") or a piece behind „und", a comma, a full stop, „oder",
„plus", „dazu" or a dash starts the way a name or alias of the card starts
(„die 13, keine Zwiebeln und Ente", „die 13 ohne Koriander und Soße" with
„Soße Chop Suey" on the card); once the wish removed something („ohne",
„kein", also in the piece itself: „Nigiri ohne Wasabi"), any word of another
dish's name or alias asks, not only its start („die 13 ohne Koriander und
Nigiri" with „Lachs Nigiri", „... und Reis mit Huhn", „... und die großen
Frühlingsrollen", „..., dafür die Nigiri"), also on a plain removal of such a
word („ohne Koriander und Nudeln" with „Gebratene Nudeln" on the card; Maxi,
12.12.2026, #1182 E). Names no dish: a piece that is a wish itself („und ohne
Zwiebeln", „Nudeln statt Reis"), any piece of a wish that speaks of an
allergy (there the start rule holds, wherever the allergy word stands: „ich
vertrage Erdnüsse und Garnelen nicht"), a word of the ordered dish's own name, aliases or options („die
32 ohne Huhn, aber dafür Tofu" books the Tofu option, „Ente süß-sauer ohne
Ananas, aber nicht zu süß"; for an unclear dish its hits' words, left to the
question which dish is meant), and prepositions, possessives and articles of
names („in", „für", „meine"). A piece that starts like a dish or orders is
named in the question before an earlier one that only holds a later word of
a name („die 13 ohne Koriander, Zwiebeln und Ente" asks about the Ente). It
asks as well for a piece the card does not have when it reads as an order: an article or a count in front („…, und eine
Pad Thai", „zwei Schnitzel") or a joiner at the start of a new sentence („die
13 ohne Zwiebeln. Und Schnitzel"); an allergy with its article („und eine
Sesamallergie") is none (Maxi, 08.12.2026). Behind a wish that removes
nothing, an ingredient that only stands inside a name stays in the wish („Rind
mit Zwiebeln und Garnelen" is the 40 with the wish „mit Zwiebeln und
Garnelen"); the sentence is never cut into a position of its own for it. Only
a dish named in full behind a removal stays a position of its own („die 23
ohne Karotten und Pho Bo"; Maxi, 08.12.2026). A card number the name search would strip („die 13, aber mit
Garnelen", „Frühlingsrollen, doch die 24") makes the search ask for the
number instead of taking the dish named like the wish; a number followed by a
dish name is its count („die 2 Frühlingsrollen", also „die 2 Stück" or „die 2
großen Frühlingsrollen", never across a pause, „und" or a wish word). Since
the deep review of 08.12.2026: a dish named in full stays a dish of its own
behind a wish, also with „mit" in its name („Rind mit Zwiebeln", „Chop Suey
mit Huhn"), in another spelling („Wan Tan Suppe", „Miso Suppe", „Gebratenen
Reis") or behind a lead word („und auch Frühlingsrollen"); a dish said with
its own number („Pho Bo die 13") is that dish; a number not on the card says
so; a code counts as a card number unless it is a word of a name
(„Rumpsteak 200g") or a count („x2"); a wish that is the rest of the dish's
own name („Schnitzel mit Pommes und Salat") hides no dish; only the piece
with the hidden dish asks, the positions in front of it stay booked („Pho Bo
und Pad Thai ohne Erdnüsse plus Gyoza"); and a closing word after a full stop
(„Und danke.") orders nothing.

Since the deep review of #1178 (#1170): a piece joins the wish of the
position as joined so far, not the bare piece before it, so every ingredient
of a list joins the same wish („die 13 mit Koriander, Zwiebeln und Garnelen"
is the 13 with that wish; behind a removal such a list asks, #1182 E).
A „mit" of a dish's own name is no wish: behind it a dish whose name starts
with the same word stays a dish („Pizza mit Salami und Pilzen" is the 60 and
the 61, not a plain pizza). A whole name also counts behind „ne", „zusätzlich",
„außerdem" or „zudem" („und ne Pad Thai"). A pause or a spaced dash as the
speech engine writes it („…", „ – ") cuts the wish like a comma, and the
ellipsis ends a sentence like „...". After a full stop a word that opens a
wish or a closing phrase orders nothing („Und ohne Zwiebeln.", „Und das
war's.", „Und das ist alles."), while a filler in front of an order still
asks („Und bitte ein Schnitzel."). A card letter from g on counts only where
the card has that lettered number („Rumpsteak 300g" is a weight), a lettered
card number is never a count („die 35a Bun Cha" asks), and a card letter said
apart is read with its number („Bun Cha die 35 b"). A dish in the wish of an
unclear dish is asked about too, naming the dishes it could be („Pho ohne
Koriander und Gyoza"), and a dish named twice stays one question even when one
of them hides a dish in its wish („die 13, Pho Bo ohne Koriander plus Gyoza").
What stays open: `docs/24_OPEN_REVIEW_POINTS.md`.

**Harte Regel:** Der Agent darf nur eine Position übernehmen, die eine `menu_item_id` aus diesem Tool trägt. Bei `ambiguous` wird nachgefragt, nicht gewählt.

---

## `get_item_details`
Für Rückfragen zu Optionen, Extras und Allergenen.

With `ALLERGEN_ANSWERS` off (the default since 01.12.2026, docs/05 §3 Allergie) an `allergen_question: true` looks up no allergens: the `say` is "Ihren Hinweis gebe ich an die Küche weiter." (plus the sold-out sentence where it applies) and the model puts the question on the dish's note. `allergens` is then `{"known": false}` for every call, the HTTP route too (`domain/menu/details.py`): no value leaves the database.

**Request** `{ "call_id": "…", "tenant_id": "…", "menu_item_id": "…", "allergen_question": false }`

`allergen_question` ist **Pflicht** und hat keine Vorgabe: nur der Agent weiß, ob der Gast nach Allergenen gefragt hat oder nach der Sauce. Fehlt das Feld, antwortet das Tool `invalid_input` - das fällt auf, ein stiller Vorgabewert nicht. The model never reads the `allergens` field of the result (`loop._tool_result_as_input`, #798): only the core's table sentence speaks a dish's allergens. In a turn that speaks of an allergy or of allergens the guest hears that table sentence for every dish looked up, flagged or not, or the team takes the call where a dish has no maintained value (docs/05 §4).

**Response**
```json
{
  "ok": true,
  "data": {
    "menu_item_id": "…", "number": "23", "name": "Frühlingsrollen (4 Stück)",
    "price_cents": 690, "sold_out": false,
    "description": "mit Gemüsefüllung, dazu süßsaure Sauce",
    "allergens": { "known": true, "codes": ["A", "F"], "names": ["glutenhaltiges Getreide", "Soja"], "confirmed_at": "2026-08-01" },
    "option_groups": [ ]
  },
  "say": null
}
```
**Allergene:** Ist `known: false` **und** `allergen_question: true`, lautet `say` wörtlich „Das kann ich Ihnen nicht sicher sagen, dazu ist bei uns nichts hinterlegt." (aus dem Code, `domain/menu/details.py`). The own core hands the call to the team right after it, or sets a callback when nobody answers, and the call ends before any `confirm` (T-11.1, legal check L17: allergen information belongs before the contract). Over HTTP a client has to hand over or set the callback itself; the model's tool texts (`prompts/tools_v3.md`) no longer ask for it, since in the own core the loop does it. Ohne Allergenfrage bleibt der Satz weg: sonst bekäme die Frage nach der Sauce den Rückruf statt einer Antwort. `known: false` steht trotzdem in den Daten - der Agent nennt nie ein Allergen, das dort nicht steht. Der Agent formuliert hier **nichts** selbst. `codes` ist dann leer und `confirmed_at` `null`: keine Auskunft, nicht „frei davon". Mit `known: true` und Allergenfrage nennt `say` sie selbst, aus der festen Tabelle der 14 LMIV-Namen (`details.ALLERGEN_SPOKEN`): „Laut unseren Angaben enthält Nummer 23 Frühlingsrollen (4 Stück): glutenhaltiges Getreide und Soja." `names` trägt dieselben Namen; ein Buchstabe allein hieße in einem anderen Kartenschlüssel ein anderes Allergen (#669). Gepflegte Codes kommen in der Reihenfolge der LMIV-Liste, damit jeder Anruf dieselbe Reihenfolge hört; `confirmed_at` ist der jüngste Nachweis, als **Ortsdatum** des Mandanten (CLAUDE.md §8) und nicht als UTC-Datum: ein Nachweis vom 19.09. um 00:30 Ortszeit liegt als 18.09. 22:30 UTC in der Zeile.

Die `menu_item_id` kommt aus `search_menu`, ein anderer Weg in die Karte existiert nicht. Inaktive Gerichte liefert das Tool nicht (`not_found`), ausverkaufte schon, mit `sold_out: true` und demselben Satz wie die Suche - es sei denn, es ging um Allergene und die Auskunft fehlt, die wiegt dann schwerer.

---

## `check_delivery`

**Request**
```json
{ "call_id": "…", "tenant_id": "…",
  "postal_code": "12345", "street": "Musterstraße", "house_number": "1", "city": "Musterstadt" }
```
**Response**
```json
{
  "ok": true,
  "data": { "deliverable": true, "zone_id": "…", "zone_name": "Zone 1",
            "fee_cents": 250, "min_order_cents": 2000, "eta_minutes": 50 },
  "say": null
}
```
Outside → `ok: false`, `error.code: "out_of_zone"`, `say` offers pickup only where `draft_order` would take it: the team's switch `pickup_enabled` on and a pickup window open now, read from the database like for `closed` (#524).

**Postal code variant (T-6.3, D5):** only `postal_code` is required and only it decides, so a guest who asks whether we deliver there gets an answer without a street (docs/05 Auskunft); `street`, `house_number` and `city` may be sent and are ignored until the polygon variant reads them (T-6.4).

- Spaces between digits are removed. Anything else that is not five digits is `invalid_input` with a sentence that asks again: a code not understood must never read as `out_of_zone`, the guest would lose the delivery to a hearing error.
- Only active zones of the tenant with `match_type` `postal_code` count.
- A postal code in two active zones is `service_unavailable` with the team sentence: the fee would be whichever row came first (hard rule 2), so `scripts/seed_zones.py` (T-6.9) must refuse an overlap.
- The tool says where, not when: whether delivery is open right now stays with `get_service_status` and `draft_order`.
- `draft_order` runs the same check on its own address, so a model that skipped this tool still gets the fee of the zone, and a stored address the zone of today.

---

## `check_slot`

**Request** `{ "call_id": "…", "tenant_id": "…", "reserved_for": "2026-09-20T18:30:00Z", "party_size": 4 }`

**Response**
```json
{
  "ok": true,
  "data": { "available": false,
            "alternatives": ["2026-09-20T18:00:00Z", "2026-09-20T19:30:00Z"],
            "team_callback": false },
  "say": "Um halb sieben sind wir leider voll. Sechs Uhr oder halb acht ginge."
}
```

`alternatives`: höchstens zwei Termine im Raster, der nächstgelegene zuerst, **nur unter sechs Stunden Abstand zum Wunsch**. Der Satz nennt die Uhrzeit ohne Tag, und der Gast hört die Deutung, die dem Wunsch am nächsten liegt; unter sechs Stunden ist das die richtige (die andere Hälfte der Uhr liegt ±12 h weg, ein anderer Tag ±24 h). Am Ruhetag gibt es deshalb nichts vom Vortag (Befund T-5.2, `reservierung_0027`), nachts um halb eins keinen Mittag als „halb zwei" (Review PR #152). Ohne Alternative sagt der Satz „auch nicht kurz davor oder danach", nicht „an dem Tag": weiter weg kann noch etwas frei sein. Ist der Tag geschlossen (Ruhetag, geschlossener Sondertag) und liegt der Wunsch nicht im Fenster des Vorabends, heißt es „Am Montag haben wir leider geschlossen."

**The asking call's own drafts do not count (#207, 14.10.2026):** the seats are counted without the drafts of the `call_id` in the request. A guest who corrects the time or the party size gets a new draft next to the old one; the old one must not make the evening full for the same guest (30 of 40 confirmed, a draft of six, the correction asks for six: free, not 36 + 6). Drafts of every other live call count, and so do the confirmed tables of the asking call: a second table in the same call is not a correction. **Only the newest row of a call can hold seats as a draft (#908, 22.11.2026):** a draft of another live call counts only while it is that call's newest reservation row, so one draft at most, and none once the newest row is confirmed or cancelled. Counted against all, ten corrections held the evening for one caller. Newest means the latest `replayed_at`, else `created_at`: a guest who goes back to an earlier draft replays its key, `create_reservation` stamps `replayed_at`, and that draft holds the seats again while the correction the guest left holds none. The older drafts stay drafts and stay confirmable by going back to them; the yes checks `has_room` again under the lock. Rows of the same instant (only on a pinned clock: the text phone with `--now`, evals, tests): of two drafts the higher id counts, and a confirmed row never hides a draft.

**Service-Fenster (T-1.14, D12, Maxi 26./27.09.2026):** Ein Service ist ein Öffnungsfenster für `dinein` (Mittag, Abend, an Sondertagen die Sonderzeit). Gäste bleiben im selben Service:
- Beginn frühestens `service_config.reservation_lead_minutes` nach Öffnung (15) und spätestens `reservation_last_start_minutes` vor Schluss (30), beide Grenzen buchbar, die Schlusszeit selbst nie (auch bei 0). Mittag 11–14 und Abend 17–22 ergeben 11:15–13:30 und 17:15–21:30, im 30-Minuten-Raster angeboten ab 11:30 und 17:30. Gilt nur für Reservierungen (Annahme D12).
- Abendwunsch → Alternativen nur am selben Abend, Mittagswunsch → nur am selben Mittag, weiter unter sechs Stunden Abstand. Liegt der Wunsch im Service, aber vor dem frühesten oder nach dem spätesten Beginn (17:00, 21:45): „Um fünf Uhr können wir leider keinen Tisch reservieren. Halb sechs oder sechs Uhr ginge."
- Außerhalb der Öffnung (15:00 zwischen zwei Services, 23:00 nach dem letzten, 01:00 nach einem Nachtfenster): keine Alternative, „Um drei Uhr haben wir leider geschlossen. Zu welcher anderen Uhrzeit passt es Ihnen?"
- Morgens vor der ersten Öffnung des Tages (näher an ihr als am letzten Schluss davor; nur ohne Schluss am Vortag gilt Mitternacht): Alternativen aus dem ersten Service desselben Tages mit freiem Platz, auch abends. Ab sechs Stunden Abstand nennt der Satz die Tageszeit: „Um neun Uhr haben wir noch geschlossen. Abends um halb sechs oder um sechs ginge."
- Wunsch für einen anderen, genannten Tag: keine Sonderlogik, es gilt der Tag des Gastes.

**Limits for a reservation by phone (#252, Maxi 12.10.2026),** all three from `service_config` (migration 007):
- **How far ahead:** a wish more than `reservation_max_days_ahead` days ahead (90) is `available: false` without alternatives: „So weit im Voraus kann ich noch keinen Tisch reservieren, höchstens 90 Tage im Voraus. Welcher frühere Tag passt Ihnen?" Counted in service days of the restaurant, not in hours or calendar days: late in the evening the last day can still be booked for its whole evening, the part after midnight included (#681). Checked before opening hours, capacity and party size, so it holds for a large party too; only a moment in the past is refused before it (`invalid_input`). With `reservation_max_days_ahead = 0` (today only) the sentence is „Tische reserviere ich nur für heute. Passt es Ihnen heute?“.
- **Party size:** a table that is free by the rules above is booked by the agent only up to `reservation_max_party_size` guests (8), on the same day up to `reservation_max_party_size_same_day` (5; the smaller of the two counts). The same day is the service day: at 23:00, 00:15 after a Monday evening that runs to 01:00 is still that day (#681). A party above the limit hears no other time: where the wished time is full or not startable and other times would be offered, the answer is the team callback below instead; inside the day's notice it is the notice sentence without alternatives, and no callback (#681). Above that the answer is `{ "available": false, "alternatives": [], "team_callback": true }` with the sentence „Für neun Personen kann ich den Tisch nicht selbst zusagen, das bespricht das Team persönlich mit Ihnen." (same day: „Für sechs Personen noch heute …"). What follows is a callback for the team (`create_callback`, `reason: out_of_scope`, the wish with party size, day, time and name in `summary`); the sentence that promises it comes from `create_callback`, once the callback exists. A client over HTTP creates it itself. **In the conversation core the loop does it, not the model** (`agent/loop.py`): the turn that learns of `team_callback` ends with the tool's sentence, the callback and its sentence, and the call ends. A model answers with a sentence or a tool call, never both, so the sentence would end its turn, and a guest who hangs up then would be lost (Codex PR #280). The model never sees this result, and the system prompt carries nothing about it. Without a number to call back (caller ID withheld), or when the callback fails, the call goes the way of every handover: a transfer where the team is reachable, otherwise the sentence that nobody can be reached. Such a caller is not asked for a number; that is the open point of every handover (docs/01_STATUS.md).
- **Reservations switched off (T-3.10):** with `reservations_enabled` off the answer is `available: false`, no alternatives, no `team_callback`, and "Reservierungen nehmen wir gerade leider nicht an." `create_reservation` refuses the same way, and `confirm` refuses a draft made before the switch (`conflict`).
- **Notice (T-3.13):** inside `capacity.notice_minutes` of the wish's window the answer is `available: false`, no `team_callback`, and a `say` that names the seats by the bookings and promises no table: "Laut unseren Reservierungen ist zu der Zeit noch Platz, aber so kurzfristig kann ich Ihnen keinen Tisch fest zusagen." or "... leider alles belegt ...". `alternatives` holds only slots outside the notice. When no slot of the day is left outside it, in any service (a notice that reaches past the last start, or a full rest of the evening), the sentence ends with "Auch später an dem Tag geht es leider nicht mehr. Welcher andere Tag passt Ihnen?" instead of asking for another time, which would be refused the same way until the ladder escalates (#527); a lunch inside the notice with the evening still free keeps "Zu welcher anderen Uhrzeit passt es Ihnen?". `create_reservation` asks `check_slot`, so it refuses the same way. A draft made before the notice began stays good until its yes: the guest was told so in that call.
- `team_callback` replaces only an `available: true`: a closed day stays closed and a full service full, whatever the size of the party, and the guest can name another time. `create_reservation` runs the same check and answers `conflict` with the same sentence, so no draft exists for such a table; in the conversation core that conflict carries the same signal (`core/errors.py` `TeamDecides`), and a model that skipped `check_slot` ends with the callback too.
- **A time without capacity** (repo audit 27.10.2026): open by the hours, a start allowed, but no `capacity` window holds the time (a special opening on the day off, special hours beyond the windows). The code does not guess a capacity: `{ "available": false, "alternatives": [], "team_callback": true }` with „Um sieben Uhr kann ich den Tisch nicht selbst zusagen, das bespricht das Team persönlich mit Ihnen.“, whatever the party size, and the team decides as for a large party. Capacity for such a day is entered per weekday in `capacity`; there is no admin screen for it yet.

---

## `create_reservation`

**Request**
```json
{ "call_id": "…", "tenant_id": "…", "idempotency_key": "…",
  "guest_name": "Müller", "phone": "+49…", "party_size": 4,
  "reserved_for": "2026-09-20T18:00:00Z", "note": "Kinderstuhl" }
```
**Response**
```json
{
  "ok": true,
  "data": {
    "reservation_id": "…", "status": "draft",
    "reserved_for": "2026-09-20T18:00:00Z", "party_size": 4,
    "guest_name": "Müller", "phone": "+4972215551234", "note": "Kinderstuhl",
    "readback": "Ein Tisch für vier Personen am Sonntag, den 20. September um acht Uhr abends, auf den Namen Müller, mit Ihrem Hinweis: Kinderstuhl. Passt das so?"
  },
  "say": null
}
```
Legt die Reservierung als `draft` an und gibt `readback` zurück — den Satz, den der Agent vorliest. Erst `confirm` macht sie gültig.

The day in `readback` is named from the moment the draft was made (`created_at`, so a replay says the same): „heute", „morgen", else weekday and date. A table from 00:00 to 04:59 is named by its night („in der Nacht von Dienstag auf Mittwoch um halb eins", #742). A draft made from 00:00 to 04:59 never says „heute" or „morgen": to a guest still in the evening before they mean a day earlier than the calendar, so the day comes as weekday and date („am Mittwoch, den 16. September um sieben Uhr abends", #750 follow-up).

**Prüfungen im Code, nicht im Modell:** Anruf bekannt (`call_id` muss in `calls` stehen, sonst `not_found`) · Rufnummer nach E.164 normalisierbar (sonst `invalid_input` mit `say`) · Zeitpunkt in der Zukunft · Slot frei nach denselben Regeln wie `check_slot` (sonst `conflict`, `say` nennt die Alternativen). Der Entwurf zählt sofort gegen die Kapazität und landet im `audit_log`. It counts for every other call while it is that call's newest row (#908, below); against its own call it does not, as in `check_slot` (#207): a corrected draft is checked without the one it replaces. Gleicher `idempotency_key` → derselbe Entwurf, kein zweiter; a draft of the same call is checked again by the rules of `check_slot` (sonst `conflict` as above), so a guest who goes back to an earlier table or asks again later is read back only a time the notice, the hours and the seats allow now (#862), and the replayed draft gets `replayed_at` and so becomes its call's newest row again (#908); a decided one comes back as it stands; Schlüssel eines anderen Mandanten → `conflict`.

---

## `draft_order`
Rechnet und prüft. Die einzige Stelle, an der eine Summe entsteht.

**Request**
```json
{ "call_id": "…", "tenant_id": "…", "idempotency_key": "…", "type": "delivery",
  "customer": { "name": "Müller", "phone": "+49…",
                "address": { "street": "Rheinstraße", "house_number": "54", "postal_code": "76530",
                             "city": "Musterstadt", "floor_note": "2. OG" } },
  "items": [
    { "menu_item_id": "…", "quantity": 2,
      "options": [{ "group": "Sauce", "name": "Erdnuss" }], "note": "ohne Zwiebeln" }
  ],
  "note": null }
```
`note` (optional, at most 200 characters) is the note of the whole order (T-11.1, D24): the guest's allergy said without a dish, or when it is unclear which dish it belongs to. It is stored in `orders.note`, read back after the dishes as the guest's („Ihr Hinweis für die ganze Bestellung: ….", #798"), sent on the kitchen ticket and printed bold above the dishes. The model writes it, an allergy too („WICHTIG !!! …", Maxi 15.11.2026); the state keeps it for the next draft (`order_note`).

**Allergy notes (L13, Maxi 15.11.2026, #736, #763):** the model writes the guest's allergy as a plain note on the dish, the order or the table („WICHTIG !!! Kunde ist allergisch auf Nüsse"); no consent question. A guest who spoke of their health in the call gets no `draft_order` or `create_reservation` whose notes name none: the first goes back once per turn with the guest's words in the hint (`agent/guards.py` `unnoted_allergy`), the next gets „WICHTIG !!! Gast sagte: <Worte>" from the core on the note of the order or the table (docs/05 §Allergie). A `create_callback` whose `summary` names one is not refused: the core stores the card with the sentence of its reason instead, and `create_callback` adds the call's bookings behind it as on every card (`agent/loop.py` `_card_without_allergy`, "Bookings on every card" below, repo audit 27.10.2026), as on its own cards, and the team asks when it calls back. A refused callback the model does not retry would lose the guest. A card is read by `wishes.speaks_of_health`: the allergy words, coeliac disease, „reagiert auf“, „darf kein“, „meiden“; the guest's own sentence on the core's cards and a line note of the open order on a card go through the same check (the note reads „Hinweis für die Küche mit dem Gast klären" there), and every card of a call whose guest spoke of their health, the core's and the model's own `create_callback` alike, leads with that sentence (`agent/loop.py` `_marked`; ledger #764 review, #940). Over HTTP (`/v1/tools/create_callback`) the summary is stored as it comes, with the call's bookings behind it, and the tools store a note as it comes.
**Response**
```json
{
  "ok": true,
  "data": {
    "order_id": "…", "status": "draft",
    "items_total_cents": 1480, "delivery_fee_cents": 250, "total_cents": 1730,
    "ready_at": "2026-09-15T18:50:00Z",
    "warnings": [],
    "readback": "Zweimal Nummer 23 Frühlingsrollen mit Erdnusssauce, ohne Zwiebeln. Macht 17 Euro 30 inklusive 2 Euro 50 Liefergebühr, Lieferung an die Adresse Rheinstraße 54, 76530 Musterstadt, 2. OG, auf den Namen Müller. Das Ganze dauert so ungefähr 50 Minuten. Passt das so?"
  },
  "say": null
}
```

**Prüfungen im Code, nicht im Modell:** Öffnungszeit · Position aktiv und nicht ausverkauft · Optionen gültig · Pflichtgruppen gewählt · Zone auflösbar · Mindestbestellwert erreicht · Summe korrekt · Lieferzeit aus aktueller Wartezeit.
Verstoß → `ok: false` mit passendem Code und `say`.

**Delivery (T-6.5, `domain/delivery/address.py`):** `customer.address` is what the guest said, `customer.address_id` the default address `find_customer` gave, after the guest's yes; `address` wins if both come. `name` may be left out on a recognized number (below).

| Case | Answer |
|---|---|
| Delivery not open: no delivery window now, the team's switch `delivery_enabled` off, or the emergency stop | `closed`, `say` „Lieferung ist gerade leider nicht möglich.", with „Möchten Sie abholen?" only where pickup is open. The config is read fresh: the session of a call does not expire, and a tap on the tablet in the middle of a call must hold |
| Pickup not open: no pickup window now, or the team's switch `pickup_enabled` off (T-3.10) | `closed` | the sentence offers delivery only where it is open and switched on, and never after the last zone answer of the call was `out_of_zone` (`calls.tool_calls`; a zone `check_delivery` found since takes it back, #524); the delivery sentence offers pickup under the same rule |
| Neither `address` nor `address_id` | `invalid_input`, `say` asks for the address |
| Postal code outside every active zone | `out_of_zone`, also for a stored address; `say` offers pickup only where it is switched on and open now, as in `check_delivery` |
| Postal code not understood, or in two zones | as in `check_delivery` |
| Dishes below `min_order_cents` of the zone | `below_minimum`, `say` names the missing amount („Bis zum Mindestbestellwert fehlen noch 6 Euro 20. …"). The fee does not count towards the minimum. Nothing is written |
| `address_id` is not the default address of the customer the number and the name recognize: another name, another number, a number the guest only named, an objection, a blocked customer, several customers on the number, an invented id | `invalid_input`, `say` asks for the address, nothing stored is named (L12) |
| A blocked customer on the booking number or on the line the call came from | `service_unavailable` with the team sentence: nobody drives out on a prank (assumption, docs/01). The message names no state of the number |
| No name, and the number recognizes nobody | `invalid_input`, `say` asks for the name |

- **Fee and total:** `delivery_fee_cents` comes from the zone, `total_cents` is dishes plus fee. Nothing in the request can set either.
- **`ready_at`:** now plus the longer of the current delivery wait (`current_wait` in `domain/status/waits.py`: today's wait where it holds, otherwise the standard) and `eta_minutes` of the zone, rounded up as for a pickup. `ready_after_close` reads the delivery window.
- **Recognition only on the own line (security audit 02.11.2026):** stored name, stored address, reuse of a row, the default at the team's mark, `order_count`, `last_order_at` and `last_contact_at` all need `customer.phone` to be the line the call came from (`calls.caller_id`, normalized). A guest may still book under another number to be reached on (docs/05 §3), but that number, or a withheld line, is treated like a number with an objection: every draft writes a new row, `confirm` counts nothing on it, and `find_customer` never offers it; a row under a number the guest only named gets no default at the team's mark either, a row under an objection may (`settle_default` checks the line only), which nothing reads while it has no order counted. A guest who calls from another phone and names their usual number is asked for name and address again (fails closed, assumption in docs/01).
- **Customer and address (L12):** written once the draft stands, in the same transaction. The customer `find_customer` recognizes on the number and the name (`fold`) is the same customer, otherwise only the row an earlier draft of the same call wrote with the same name; a name that does not match is a new one, and with an objection on the number every draft is a new one: recognition is off, so the name does not lead to the old record either. The same address said again is the same row. `zone_id` is set on the address, also on a stored one. A draft counts for nothing: `order_count`, `last_order_at` and `last_contact_at` wait for `confirm`, the default address for the team's mark (below).
- **Read-back:** the total with the fee before the yes (legal check N2), with „inklusive … Liefergebühr" unless the fee is zero; the address the guest said, with postal code, city and floor note. A stored address is read as „an dieselbe Adresse wie beim letzten Mal", and a name left out is not read at all: the order runs under the stored name, which neither the read-back nor the booking sentence says (L12). `audit_log` keeps two flags for the replay and no word of the address.

Im Code (`domain/ordering/`):

| Lage | Antwort |
|---|---|
| Abholung gerade nicht offen | `closed` |
| Abholung ohne Name | `invalid_input`, `say` fragt nach dem Namen |
| Gericht unbekannt, inaktiv oder von einem anderen Mandanten | `not_found` |
| Gericht ausverkauft | `conflict`, `say` wie bei `search_menu` |
| Option gibt es an diesem Gericht nicht, doppelt, oder Pflichtgruppe mehrfach | `invalid_input` mit `say` |
| Pflichtgruppe ohne Wahl | `invalid_input`, `say` fragt nach der Gruppe. Die Voreinstellung wird **nicht** still eingesetzt - sie wäre geraten |
| Menge über 30 oder mehr als 30 Positionen | `invalid_input` (Schutz gegen Hörfehler, nicht gegen Großbestellungen) |

- Dieselbe Option zweimal ergibt `invalid_input` mit `say` („Erdnuss zu Ente knusprig habe ich schon. Einmal Erdnuss, richtig?"). Zwei Kartenzeilen oder Gruppen, die sich nur in der Schreibweise unterscheiden, ergeben `service_unavailable` mit Übergabe ans Team statt einer geratenen Zeile; der Import lehnt solche Zeilen ab. Ebenso eine Optionswahl, die den Preis unter null drückt: ein Kartenfehler, den der Gast nicht korrigieren kann.
- Optionen kommen als `{group, name}`, verglichen ohne Groß-/Kleinschreibung; Preise kommen nur aus der Karte. `order_items.unit_price_cents` friert den Kartenpreis ein, die Optionen tragen ihre Differenz selbst.
- `ready_at` = jetzt + the current pickup wait (`current_wait` in `domain/status/waits.py`: today's wait where it holds, otherwise the standard), auf die volle Minute **aufgerundet** (in UTC): angesagt wird nie weniger als die Wartezeit. Liegt es nach Schluss der Abholung, steht `ready_after_close` in `warnings`; der Entwurf entsteht trotzdem.
- `readback` je Position ein Satz („Zweimal Nummer 23 Frühlingsrollen, ohne Zwiebeln."), dann Summe, Abholzeit, Name. The total is spoken as two plain numbers, never with a decimal comma: „17 Euro 30", a round amount „7 Euro", below one euro „50 Cent", single cents with their unit („17 Euro 5 Cent"), a lone one as a word („ein Euro 50"; a voice reads „1 Euro" as „eins Euro"). A voice that does not know prices reads „17,30 Euro" as „siebzehn Komma drei null Euro" (Maxi, 12.10.2026); the surcharge in the `say` of `search_menu` uses the same form („50 Cent Aufpreis"). Ein Replay mit demselben `idempotency_key` (while the draft is the call's latest, §1, #862) liefert dieselbe Antwort: Nummer und Name je Position (Stand der Karte) und `warnings` stehen im `audit_log`-Eintrag `order.draft_created` und werden von dort gelesen, nicht aus Karte und Öffnungszeiten neu gerechnet, die sich seitdem geändert haben können. Menge, Optionen, Hinweise, Name und Telefon kommen aus `orders`/`order_items`: `audit_log` hält keine Personendaten, weil es länger bleibt als die Bestellung.

---

## `confirm`
Der einzige Übergang von `draft` nach `confirmed`.

**Request** `{ "call_id": "…", "tenant_id": "…", "entity": "order", "entity_id": "…", "idempotency_key": "…" }`

**Response** `{ "ok": true, "data": { "status": "confirmed", "handover": "queued", "pickup_code": "A17" }, "say": null }` — `handover` ist `"queued"` oder `"awaiting_approval"` (siehe unten)

**Wirkung:** Status setzen, `audit_log` schreiben, Ereignis an n8n legen, GUI aktualisieren. Im Modus `overflow` wird `approved` erst durch das Team gesetzt; die Küche startet dann später.

**Idempotenz trägt der Zustand, nicht der Schlüssel:** ein zweiter Aufruf auf denselben Vorgang liest `confirmed` und antwortet gleich, ohne ein zweites Ereignis anzulegen — auch mit einem anderen `idempotency_key`. Der Schlüssel landet im `audit_log`. Ein stornierter Vorgang ergibt `conflict`, ein unbekannter oder fremder `not_found`. `pickup_code` bleibt bei Reservierungen `null`.

**The self-test's table (#574, migration 039):** a reservation of a test call (`calls.is_test`, set only by `sim.selftest`, never by a request) carries `reservations.is_test`; its `confirm` is the same step with the same audit row, but writes no `reservation.confirmed` event and no customer contact: nothing of it reaches n8n, the guest or the team.

**Reservations, seats checked again (#250):** a draft holds its seats only while its call can confirm it: the call has not ended and the draft is younger than `service_config.max_call_seconds`. An older draft no longer counts in `check_slot`, so its seats may be given to someone else. `confirm` therefore checks the window again, under the same day lock as `create_reservation` and without the drafts of its call (the draft itself and any a correction replaced, #207), and answers `conflict` with `say` "Dieser Tisch ist in der Zwischenzeit leider vergeben worden. Zu welcher anderen Uhrzeit passt es Ihnen?" when the party no longer fits. Seats only: opening hours and lead times were checked when the draft was made. Within a live call the check passes, because the draft read back last is its call's newest row and still holds what it asks for (#908); the one exception is a call that holds two drafts for the same window and confirms both, where every confirmed seat counts and the second may no longer fit. In the conversation core a draft that `confirm` refuses with `conflict` leaves the state (`agent/state.py`): it can never be confirmed as it is, and a "Ja" to the next question must not try again. The intent stays; `invalid_input` and `not_found` keep the draft, and so does the core's own refusal for a missing yes.

**A slip for every table the agent books (#863 option C, Maxi 23.11.2026):** `confirm` stays as above (seats checked again, opening hours not). In the same transaction it also queues a short slip for the print bridge (`domain/reservations/slip.py`): an `order.confirmed` event with `type` `reservation`, `order_id` and `reservation_id` both the reservation's id, and the local day and time, party size, name and note. Its `order_id` names no order, so the slip turns no card red, counts as no kitchen ticket and raises no alarm; it never reaches n8n (§Küchenbon). Not for a self-test's table, not for a tenant without a bridge (`KITCHEN_BRIDGE_TENANT_ID`), and not for a table the team enters on the tablet: they typed it themselves (Claude's choice, awaiting Maxi). The slip is due only while its table stands: see §Küchenbon.

**Reservations the team enters on the tablet (T-3.12, D30):** no tool and no call. `create_tablet_reservation` (`domain/reservations/manual.py`) writes the draft with `source = tablet` and no `call_id`; `confirm_tablet` (`domain/confirm.py`) is the team's confirming tap on the summary, the same step from `draft` to `confirmed` with the same audit row (actor `gui:tablet`, payload `source` and `override`) and the same `reservation.confirmed` event (`call_id` `null`, `source` `tablet`). The guest said yes to the employee; the tap stands for it (CLAUDE.md §2 rule 3, Maxi 05.11.2026). Neither path confirms the other's drafts: `confirm` needs the draft's call, `confirm_tablet` a tablet draft. A tablet draft holds no seats; the tap checks them under the day lock and answers a conflict (`WindowFull`) when the window has no room or the time lies outside every window, unless the team said "Trotzdem eintragen" (`override`). A table held by another confirmed reservation in the same window is a conflict either way; the tap also asks the plan again, under a share lock, so a table removed or a pair no longer combined since the draft is refused (`not_found`, `invalid_input`), and a draft left open past its time books nothing (`conflict`, "Dieser Zeitpunkt ist schon vorbei."; Codex #544). The agent's limits (party sizes, days ahead, notice, opening hours, `reservations_enabled`) do not apply: the team decides by hand.

**Bestellungen** (`domain/ordering/confirm.py`, seit 23.09.2026):

- `pickup_code` ist „A" plus laufende Nummer je Mandant und Betriebstag (A1, A2, …; Betriebstag ab 05:00, `core/time`). Der Tag kommt aus dem Anlagezeitpunkt der Bestellung. Zwei gleichzeitige Bestätigungen zählen nacheinander (Sperre je Mandant und Tag), nie zweimal derselbe Code.
- `handover` hängt am Modus beim Bestätigen: nur `primary` gibt `"queued"`, setzt `handover_state = pending` und legt `order.confirmed` in die Outbox (Bon für die Küche). In `overflow`, `shadow` und `paused` antwortet es `"awaiting_approval"`: die Bestellung ist bestätigt, aber nichts geht an die Küche, bis das Team im Tablet freigibt (T-4.7, docs/02 §Modus). Exception since T-8.2: with `service_config.overflow_needs_approval` false (the restaurant switches it off after G5), `overflow` answers like `primary`. The mode is the one that holds at the moment of `confirm`, a window of `call_mode_windows` included (T-8.1). Ein späterer Moduswechsel ändert die Antwort auf einen erneuten Aufruf nicht.
- **The amount holds a ticket back too, in every mode (#252, 13.10.2026):** an order whose `total_cents` (items plus delivery fee, what the guest was read) is above `service_config.order_approval_above_cents` answers `"awaiting_approval"` in `primary` as well: confirmed, pickup code assigned, no `order.confirmed` in the outbox until "Passt" on the tablet. Above the amount, not from it: with the default of 15000 an order of exactly 150,00 euros goes to the kitchen. A limit of 0 holds every order, one that costs nothing included. The limit is read at the moment of the confirm; a limit changed afterwards does not change the answer to a repeated call. The `audit_log` entry `order.confirmed` says why the ticket waited: `waits_for` is `"mode"`, `"amount"` or `null`.
- **Delivery (T-6.5):** the team's switch is read again here, under the lock: a delivery it turned off between the read-back and the yes is a `conflict` with the sentence of `closed`, and the draft can never be confirmed. A yes counts the order on the customer and leaves the default address where it was; on a number with an objection it counts nothing and moves no date (L12, #1275 item 6), so the row the draft wrote goes after its 90 days.
- **Hours, zone and options read again (#1186, 11.12.2026):** what the draft was taken on is read again at the yes, as the switches above. The hours of the order's own service, special days included (`service_open_at`): a closed special day the team saved, or the window over (a draft at 21:59:30, the yes at 22:00:30), is a `conflict` with the sentence of `closed` (`delivery_closed_say`, `pickup_closed_say`, which offer the other service only where `draft_order` would take it). The emergency stop is no refusal here: the mode holds such an order for "Passt". A delivery's postal code is checked against the active zones again (`check_delivery`): a zone deactivated or a code taken out of it since the read-back is refused as in `draft_order`, `out_of_zone` with its sentence ("Dorthin liefern wir leider nicht.", with pickup on offer only where it is open). The code, not `conflict`, keeps the refusal in the call log, so a later sentence offers no delivery there again (#524); the conversation core drops the draft for it as for a conflict (`state._refused_for_good`). Two zones for the code go to the team as in `draft_order`. A delivery whose address was erased in the middle of the call is not checked. The chosen options (`order_items.options`) are held to the rules `draft_order` holds them to (`option_key`, one choice in each required group), against the menu's options of the dish now. A choice a menu import dropped or renamed since is a `conflict` with "Erdnuss gibt es zu Ente knusprig leider nicht mehr. Bestellt ist damit noch nichts. Was möchten Sie stattdessen zu Ente knusprig?" (the dish as it was read back); a required group added since, or one made required that holds two choices, with "Bestellt ist damit noch nichts." and the draft's question ("Welche Auswahl bei Dip möchten Sie zu Frühlingsrollen?", "Bei Sauce zu Ente knusprig geht nur eine Auswahl. Welche möchten Sie?"). A choice whose group alone was renamed still counts, found by its name where one option of the dish has it. A gone dish is named first. A new fee or minimum of a zone that still delivers there, and a new option price, refuse nothing: the yes takes the total the guest was read, as it does for a dish's price. Nothing leaves the draft on any of these refusals, and an order already confirmed replays unchanged.
- **Dishes read again (#1126):** every dish of the order is read from the menu again at the yes. One the team marked sold out (`sold_out_until` after now) or that left the menu (`active` false) since the read-back is a `conflict`, and nothing leaves the draft. Its `say` names the first such dish as it was read back (the draft's labels, not a name a menu import set since), with the sentence of `draft_order` ("Pho Bo ist heute leider aus.", without the alternatives `search_menu` adds) or "Pho Bo gibt es leider nicht mehr.", then "Bestellt ist damit noch nichts." and a question on: "Möchten Sie ohne Pho Bo bestellen, oder etwas anderes dafür?", or, when no other dish is left (lines of the same dish with other options go with it), "Möchten Sie stattdessen etwas anderes?". The model speaks it, so it holds none of the core's booking words (`guards.false_booking`). In the conversation core the refused draft leaves the state like the other refusals above, and the guest's next order is a new draft; the refusal of an order keeps a table the guest heard read back open for the team (`table_heard`, G0 review #1130). The refusal names the dish (`DishGone`, a `conflict` with its `menu_item_id`; `draft_order` raises the same for a dish sold out at the draft, and `DishOffMenu`, still `not_found`, for a dish of the menu taken off it since): the core drops its lines from the order it keeps and counts it as gone for the rest of the call, so the same order sent again, as `cart` or as a draft, is refused by the core with a hint that the guest heard it already (`HINT_DISH_GONE`), and the guest does not hear the refusal twice; the guest's answer to the question about it may ask for a replacement before any draft (`late_read_back`) (#1184). A dish back on by the yes confirms. An order already confirmed replays unchanged. The tablet's own steps after the yes ("Passt", corrections) do not read it again: the team that switched the dish off decides there.
- **Default address at the team's mark (security audit 02.11.2026, P2 no. 4; Maxi 03.11.2026):** a caller ID can be spoofed, so the yes alone never changes the owner's "letztes Mal". The address becomes the customer's default when the team marks the delivery "In Kasse eingegeben" (T-11.6, `domain/ordering/board.py` `mark_entered`), the step where a person handles every confirmed order (L18). The default is the address of the customer's newest delivery, by creation, that the guest confirmed, nobody cancelled and the team marked once, also when a correction cleared that mark since (the audit entry of the mark stays) (`domain/ordering/board.py` `settle_default`): a card of an older delivery marked late does not bring back an address the guest replaced since, and a newer delivery the team never marked, a draft included, holds nothing. A second mark, and the new mark a correction asks for, leave it as it is: a correction changes dishes, never the address. "Storniert" on a delivery the team marked settles it again by the same rule, to none when no such delivery is left, and the guest is asked for the address. Two marks or cancels of one customer at once go one after the other (lock on the customer row, taken before the default is read). An order cancelled before any mark (a default from before this change stays), a booking under a number the guest only named and an order whose customer row was erased never move it.
- **`last_contact_at` (T-6.2):** set at the yes of an order and a reservation, on the customer with that number and name, and on a callback (`create_callback`) and a complaint (`transfer_to_team`), which name no person, on every customer of the number. With an objection on the number nothing moves: a contact must not extend the period of the old record (L12). Nothing moves either when the booking number is not the line the call came from, or the line was withheld: a stranger who names a number must not keep its customers' records alive (security audit 02.11.2026). And only a row with an order counted or a block moves, the rows `find_customer` recognizes: a row only a draft wrote, also one a booking from another line wrote under the number, keeps its 90-day deletion through the owner's callback or complaint (security re-audit 02.11.2026, evening).
- Das Ereignis trägt die ganze Bestellung (Positionen mit Nummer, Name, Menge, Optionen, Hinweis, Preis), bei einer Lieferung `address` (street, house_number, postal_code, city, floor_note), sonst `null`, und `delivery_fee_cents`: the input slip is the only way a delivery reaches the register and the driver. Nummer und Name kommen aus dem Schnappschuss des Entwurfs: auf dem Bon steht, was dem Gast vorgelesen wurde - nach einer Korrektur im Tablet der korrigierte Stand.
- **Bon aus dem Tablet (T-4.7):** „Passt" auf einer wartenden Bestellung, „Nochmal senden" und eine Korrektur, nachdem die Küche schon einen Bon hat, legen ebenfalls `order.confirmed` mit der ganzen Bestellung ab (`domain/ordering/ticket.py`). Zwei Felder kommen dazu: `revision` (Anzahl der Korrekturen, 0 beim ersten Bon; „Bestellung stornieren“ zählt mit) und `correction_reason` (`wrong_item` / `wrong_quantity` / `wrong_address` / `other`, nur wenn die Küche schon einen Bon hatte - dann druckt sie „KORREKTUR"; `cancelled` for the note of a cancelled order, which prints „STORNIERT“ instead, docs/02 §2a; sonst `null`). Whether the bridge may hold a slip is read from its tickets, not from the card (repo audit 27.10.2026, `handover.may_hold_a_slip`): a ticket it picked up whose pickup got no print error back, acked or never answered. A card the watchdog turned red after a lost ack, or one red from a newer ticket's print error while an older slip is at the register, still gets „KORREKTUR"; after a reported print error on every pickup the corrected slip is a first slip. „Nochmal senden" keeps the reason of the newest ticket.
- **Vertrag für den Bon-Empfänger (T-4.6):** Der Dispatcher stellt nach `next_attempt_at` zu, nicht nach Bestellung. Deshalb (a) überschreibt ein neuer Stand einen Bon, den noch niemand zu senden versucht hat (`pending`, `attempts = 0`), statt einen zweiten anzulegen; (b) verwirft der Empfänger einen Bon, dessen `revision` kleiner ist als eine für dieselbe `order_id` schon gedruckte; (c) folgt `handover_state` nur dem Ereignis mit der aktuellen Revision. Umgesetzt in T-4.6: (b) und (c) prüft der Server selbst beim Abholen und bei der Rückmeldung, die Druckbrücke verwirft zusätzlich jede schon gedruckte Revision (§Küchenbon).
- Eine Bestellung aus einem anderen Anruf ergibt `not_found`, eine stornierte `conflict`.

---

## `create_callback`

**Request**
```json
{ "call_id": "…", "tenant_id": "…", "phone": "+49…",
  "reason": "not_understood", "summary": "Möchte eine große Bestellung für Samstag, Leitung war schlecht." }
```
Legt die Aufgabe an, GUI meldet sie mit Ton. `reason`: `complaint` · `not_understood` · `human_requested` · `out_of_scope` · `order_open`. `order_open` is the conversation core's own, never the model's: the loop refuses a model's card with any reason but the first four and names those four in its hint (pydantic's own hint would list `order_open` too); this HTTP tool stores what it is given, as `transfer_to_team` does with `outage`: the card of an order read back and not answered with a yes when the call ended (#953, #977), "Bestellung offen" on the tablet. A model's `summary` with a fixed part of the core's booked remedy card ("Gast hat zugestimmt", "bitte ausführen", "Betrifft die letzte Bestellung der Nummer"; whole words, after folding case, umlaut spelling, punctuation and invisible characters) gets the sentence of its reason in front and stands behind it as said (" Kunde sagte: "), as the core quotes a caller's words: a caller could dictate a card that reads like a remedy the core booked (#1158 C1).

**Response**
```json
{ "ok": true,
  "data": { "callback_id": "…", "status": "open", "phone": "+497215551234",
            "reason": "not_understood", "summary": "…" },
  "say": "Ich habe Ihre Nummer notiert. Das Restaurant ruft Sie so bald wie möglich zurück." }
```

**Wirkung:** Aufgabe mit `status: open` anlegen, `audit_log` schreiben (`callback.created`), Ereignis `callback.created` in die Outbox legen. The event carries `callback_id`, `call_id` and `reason` only: n8n reads the reason, the number and the card text stay on the tablet (#1158 D2).

**Bookings on every card (#764):** whoever wrote `summary` (the model, the core, the line), the stored card ends with the bookings of the call that stand, read from the database by `call_id`: "Bereits gebucht:" and each confirmed reservation (party size, date and time in the restaurant's zone, name) and each confirmed, approved or handed-over order (pickup or delivery, name, code), in the order they were made, never a note. The text of `summary` is cut to make room within the 1000 characters, the bookings never; bookings longer than that alone leave no room for it. So a table confirmed before an order began, or two bookings in one call, are all named, and the team does not book one twice. The conversation core writes no booking into its cards; it leaves room for these lines when it fits an open order onto a card.

**Idempotenz trägt der Zustand, nicht der Schlüssel:** je Anruf gibt es höchstens **einen offenen** Rückruf. Prüfen und Anlegen sind je Anruf durch eine Advisory-Sperre serialisiert (`pg_advisory_xact_lock`), sonst finden zwei gleichzeitige Erstaufrufe beide nichts und legen beide an. Zum Vertrag gehören drei Punkte: jeder schreibende Pfad auf `callbacks` nimmt dieselbe Sperre; die Datenbank fährt `READ COMMITTED` (in `api/db.py` festgelegt, nicht dem Serverdefault überlassen), damit der Wartende den fremden Commit auch sieht; und ein zweiter Aufruf **aktualisiert den bestehenden Rückruf nicht** — abweichende `summary`, `phone` oder `reason` werden verworfen, die Antwort trägt die Werte des ersten Aufrufs. Ist der erste Rückruf `done`, entsteht ein neuer. Ein zweiter Aufruf im selben Anruf liefert den bestehenden zurück, ohne zweite Aufgabe und ohne zweites Ereignis — sonst bekommt das Team nach einem Zeitüberlauf der Plattform zwei Zettel für denselben Gast. Ist der erste Rückruf erledigt (`done`), entsteht wieder ein neuer. Behind the lock stands the partial unique index `uq_callbacks_open_per_call` (migration 047, #981): a writer that did not take the lock meets it at the insert, and `create_callback` answers that conflict exactly like a second call: the open card comes back, and only an open order joins it (below).

**One exception, the open order (#993, Maxi 24.11.2026, option A):** a call with an open card that ends on an order read back and not answered (`order_open`) does not get that card back unchanged: its text joins the open card, which keeps its reason, its number and its id. The card's own text gives way to the order (cut at its end), and the bookings at its end are read again from the database (a table booked since stands on it); only a tail of the lines `booked` writes counts as bookings, so words of the model that merely read like them stay. The audit log gets `callback.order_added`, and a second `callback.created` event for the same card carries the reason `order_open`, so the team's push says "Bestellung offen" where the card's own push named only its old reason. Once: a second hang-up of the same call finds the order on the card and changes nothing. The open card is read with a row lock (`FOR UPDATE`), the lock "Erledigt" takes too (`mark_done`): an order that arrives while the card is being closed waits and then writes a card of its own. The tablet's event stream (`open_change_token`) follows each open card's text, so an open tablet redraws the joined card, rings and lets it blink as a new one (#998).

**The same for every card of the core that names an open order (#998):** a handoff's card (time limit, hop limit, the wish for a person) and the card of a team leg nobody answered (`team_missed`) name an order that stands unplaced ("Offene Bestellung, nicht aufgegeben: ..."). An open delivery names its way first, in front of the lines where no cut at the card's end reaches it, so the team does not ask for the address again: "Lieferung an" and the address (street and number, postal code and city, floor note; at most 120 characters each). While a draft stands unconfirmed it is the draft's, the one the guest heard read back, said or stored (a stored one is never said in the call, L12). While that draft waits for its yes it is the only one, since a word that changes the address takes the read-back away; in any other stage (after the model's own callback) an address the guest named since that differs stands next to it: "(vorgelesen), im Anruf genannt: ...". Without a draft it is the one the guest said in the call, followed by ", gespeicherte Adresse vorhanden" for a guest `find_customer` knew. Without any: "Lieferung, keine Adresse genannt", with the same note for a known guest. A floor note that names the guest's health stands as "Lieferhinweis mit dem Gast klären" (L13), also when a card that waited for a number is judged again after the answer. A pickup, or an order whose way the state does not know, names none. Where the call has an open card already, that card's whole text joins it as above, under its own reason and number. Any other second call of a call, a model's retry after a timeout among them, still gets the open card back unchanged. A card that names an open order already gets none more, whichever room its lines were fitted to, and the kitchen marker ("Hinweis für die Küche mit dem Gast klären.") stands on a joined card once, in front, where no cut reaches it. A complaint that joins makes the card a complaint (top of the column, the tablet's alarm) and its push says `complaint`; any other join pushes `order_open`. A card the model writes after the read-back (`human_requested`, "Rufen Sie mich lieber zurück") names no order: the hang-up after it (`offer_unanswered`) brings the order that waits for its yes onto it, as for a call that ends on the read-back, also when the call went to the team after it (the team leg's card names no order). Only while the read-back stands: a cart begun after a booking keeps the booked order's id but was never read back, and writes nothing.

**Fehler:** unbekannter Anruf oder fremder Mandant → `not_found` mit Störungssatz · unbrauchbare Rufnummer → `invalid_input` mit Nachfrage-Satz · leeres `summary` → `invalid_input` · unbekannter `reason` → `invalid_input`.

**Second writer, not a tool:** after a team leg nobody answered, the line's process writes the card through the same function, the same lock and the same rule of one open card per call (`callbacks.team_missed`, T-10.8). The number is the one the guest named in the call or the caller id; the reason is the transfer's (a cancellation becomes `human_requested`, the core's `outage` `not_understood`, a transfer without a reason, paused or the outage path, `out_of_scope`); the audit actor is `telephony`; the call's outcome becomes `callback` (an `error` stays). The text is "Ans Team weitergeleitet, dort hat niemand abgenommen." and the reason's sentence, or, where the core wrote a card of its own for the handover (an allergen question beyond the database, T-11.1, L17), that card, which the line's process keeps with the named number. The bookings of the call that stand follow on either, as on every card (above, #743 follow-up, #764); without the core's card (the outage path, paused, shadow) they take the place of "Anliegen nicht bekannt.". When the guest spoke of an allergy in the call (`allergy_said`), the line's process keeps that too, and the text behind the first sentence leads with "Hinweis für die Küche mit dem Gast klären." where the core's card does not carry it already: the voice layer that fails mid-call leaves no card of the core (#956). Without a usable number no card is written. It first waits for a card of the call in writing (the same key, at most the 2 s statement bound of `voice`, which can carry the answer past the dialplan's 4 s, docs/20 §5); a wait that runs out writes no card and marks the call `abandoned`, and `create_callback` lifts an `abandoned` call to `callback` when it inserts the call's card (#1287). A caller who hung up after the handover and before a team leg answered is reported by the dialplan with `left=1` (#888 round 3): the same card, whose first sentence is "Ans Team weitergeleitet, der Gast hat aufgelegt, bevor jemand abnahm." instead.

The phone number is normalised to E.164. A bracketed `(0)` behind the country code is dropped (`+49 (0)7221 5551234` → `+4972215551234`); only behind the codes whose numbers begin with 0 (`ZERO_LEADING`: Italy, San Marino, Vatican, Cote d'Ivoire, Benin) does it stay as a 0 (`+39 (0)2 1234 5678` → `+390212345678`, #804). Before an Italian mobile number (3, ten digits, not 30) it is dropped after all (`+39 (0) 335 123 4567` → `+393351234567`, #849); a landline whose digits after the `(0)` have that same shape (`+39 (0)332 1234567`) loses its 0 too, since only the length separates them (known shortcut). A French number with a length other than nine digits behind `+33` is not taken from speech.

An unbracketed 0 said right after the country code is dropped too, but only for the countries in `TRUNK_ZERO_AFTER` (`api/domain/customers/phone.py`, #683 and review #207): European countries whose trunk prefix is a single 0 that the international form omits (Poland: its former one) and none of whose numbers begins with a single 0. `+33 06 12 34 56 78` and `null null drei drei null sechs ...` become `+33612345678`. Two other trunk prefixes are dropped after their code (`OTHER_TRUNK`, #804): Hungary's 06 (`+36 06 30 123 4567` → `+36301234567`) and Lithuania's former 8 (`+370 8 612 34567` → `+37061234567`; an 8 followed by 0 stays, as does Russia's 8, since `+7 812` is St Petersburg). Every other country keeps the 0 as said: there it may belong to the number (Italy) or there is none (Spain). Two zeros always stay (the placeholder `+49000000000`). The list, its sources and the countries left out on purpose are kept at the code only. A number already in international form has no trunk digit to drop.

---

## `transfer_to_team`

**Request** `{ "call_id": "…", "tenant_id": "…", "reason": "complaint" }`

`reason`: `complaint` · `not_understood` · `human_requested` · `out_of_scope` · `cancellation` · `outage`. `outage` is the conversation core's own, never the model's (a model that names it hands over as `not_understood`): a fault of ours ended the turn: the model down, too slow or going in circles, or the call past its limit (#769). It stands in `calls.transfer_reason`, so the figures and alarms tell an outage from a guest who was not understood; a card written for it keeps the reason `not_understood`, and its text says "Technische Störung".

**Response** `{ "ok": true, "data": { "transfer_to": "+49…", "available": true }, "say": null }`

Ist niemand erreichbar → `available: false`, der Agent legt stattdessen einen Rückruf an. `available` is the opening hours, not a ping (Maxi, 20.10.2026): outside them the agent's handover rings nobody and the agent writes the callback (the outage paths of the phone line ring the team at any hour); inside them the call is handed to the team, and on the phone line the dial result decides: a leg nobody answers at `TEAM_PHONE` becomes a callback card written by the line's process (`callbacks.team_missed`, docs/20 §5, T-10.8). **Schleifenschutz:** Ziel ist immer die Durchwahl, nie die Hauptnummer, und `transfer_to_team` wird je Anruf höchstens einmal ausgeführt.

In the conversation core the model's `transfer_to_team` takes the path of the core's own handover (#655, docs/05 §5): the card for a team leg nobody answers, with `available: false` a callback under the known number or the question for one, and the result does not go back to the model. A failed result of any tool whose `say` ends with "Ich verbinde Sie mit dem Restaurant." (`SAY_TO_THE_TEAM`) ends the same way. The HTTP tool answers as above.

With a rule of the catalogue that answers the guest's sentence, the conversation core does not carry out the model's `transfer_to_team` or `create_callback` with reason `complaint`: it offers the rule instead (D19, T-10.11, docs/05 §3), and the call stands in `calls.tool_calls` as refused (`conflict`). The HTTP tools are not touched: they know no rules.

---

## Weitere Endpunkte (nicht vom Agenten aufgerufen)

| Endpunkt | Zweck |
|---|---|
| `GET /health` | Liveness and readiness for monitoring and Compose: 200 `{"status": "ok"}` or 503 `{"status": "down"}`, nothing else: the route is public, so the cause stands only in the API's log, as `cause` of a `health:` line (#1322). `select 1` on the database, `database_down` when it does not answer (#1130). Outside dev and test also the dispatcher's heartbeat (`job_heartbeats`): `dispatcher_silent` after 15 minutes without a monitor pass, `schema_behind` when the database answers but the heartbeat's table or a column of it is missing (SQLSTATE 42P01 or 42703: a missing migration 049, #1273; any other failure of that read stays `database_down`); runbook: docs/09 section 2 "Störungen" |
| `POST /v1/calls/start` | Opens the call log; exists in `ENV=dev` and `test` only (Maxi, 03.11.2026, #252): it takes any caller ID and recognition trusts it, while the voice layer opens its calls in its own process. Elsewhere the path answers 404 |
| `POST /v1/calls/end` | Closes the call log of a call that exists; like `start`, in `ENV=dev` and `test` only (Maxi, 03.11.2026): the voice layer ends its calls in its own process, and elsewhere a token holder with a call's id could end its log early. Elsewhere the path answers 404 |
| `GET /v1/gui/...` | Daten für die Oberfläche |
| `POST /v1/gui/orders/{id}/approve` | Freigabe im Überlauf-Betrieb |
| `POST /internal/events/replay` | hängengebliebene Übergaben erneut senden |
| `POST /v1/kitchen/claim` · `/ack` | Küchenbon für die Druckbrücke im Lokal (T-4.6, §Küchenbon) |
| `GET /v1/ops/status` | A stack's state for the operator dashboard, own token `OPS_TOKEN`, never through the proxy (#571, §Ops API) |

## Küchenbon (Druckbrücke, T-4.6)

Nur für die Druckbrücke (`printbridge/`), mit eigenem Token `KITCHEN_BRIDGE_TOKEN` statt des Agent-Tokens. Das Token gilt für genau einen Betrieb (`KITCHEN_BRIDGE_TENANT_ID`); jeder andere `tenant_id` ist `unauthorized`. Fehlt Token oder Betrieb, ist der Eingang zu. Je Betrieb läuft genau eine Brücke: ihr Druckprotokoll ist lokal, eine zweite Brücke könnte einen Bon nach verlorener Rückmeldung noch einmal drucken. Antworten in der Hülle aus §1. Architektur: docs/02 §2a.

**`POST /v1/kitchen/claim`** `{tenant_id, limit, layouts}` (`limit` 1–10, Standard 5; `layouts` the slip layouts the bridge prints beyond orders, at most 8 names of up to 32 characters, today only `"reservation"`) → `{"tickets": [{"id", "attempt", "ticket", "ready_time", "print_time"}]}`

- Fällige `order.confirmed` des Betriebs, älteste zuerst. `ticket` ist der Inhalt aus §confirm (Positionen, `revision`, `correction_reason`), limited to the fields the bridge prints (`_slip` in `domain/ordering/handover.py`): no `phone`, no `call_id` and no `unit_price_cents` of a position, and for a cancellation note (`correction_reason` "cancelled") also no `address`, no `note` and no note of a position, so a stolen kitchen token reads nothing the slip does not print (security audits 02.11.2026). The outbox event itself stays whole.
- `ready_time` und `print_time` sind „HH:MM" in der Zeitzone des Betriebs: die Brücke rechnet nicht selbst um, der Bon stimmt auch auf einem Rechner mit UTC.
- Abholen zählt als Versuch und leiht den Bon für 60 s aus. Ohne Rückmeldung ist er danach wieder fällig.
- Ein Bon, zu dem es schon eine höhere Revision gibt, wird nicht ausgeliefert, sondern als erledigt verbucht (`last_error` sagt „überholt von Revision n").
- Gemessen: p95 5,8 ms mit lokaler DB.

- A reservation's slip (`type` `reservation`, §confirm) carries `party_size`, `reserved_day` and `reserved_time` (local, "Dienstag 15.09." and "18:30") instead of positions and sums, and no `reservation_id`. Only a bridge that names `"reservation"` in `layouts` gets one: an older bridge would print it as an order of 0,00 EUR. Order tickets go out first, so a backlog of slips never keeps an order waiting until its card turns red. A pickup checks the slip's table first: cancelled, deleted or past, the slip is not handed out but booked as done (`last_error` "not printed: reservation cancelled, deleted or past", or "no answer: ..." when an earlier pickup of it got no answer and it may lie at the printer). After the order cards, the watchdog does the same for a slip no bridge fetched, and sets one `failed` whose last pickup got no answer. None of this touches a card, writes an `order.handover_failed` or logs an alarm.

**`POST /v1/kitchen/ack`** `{tenant_id, event_id, ok, error?}` → `{"status": "sent" | "pending" | "failed"}`

- Erst wird die Bestellung gesperrt, dann die Revision geprüft: eine gleichzeitige Korrektur überholt die Rückmeldung nicht.
- `ok = true`: Bon `sent`; ist er die neueste Revision, wird `handover_state` `sent` (auch aus `failed`: die Karte wird wieder normal).
- `ok = false`: Fehlversuch mit Backoff (docs/03 §outbox), nach dem letzten `failed` plus Alarm. Ist er die neueste Revision und `handover_state` noch `pending`, wird die Karte sofort rot, Alarm im Log und `order.handover_failed` an n8n.
- Jeder Wechsel der Karte steht im `audit_log` (`order.handover_sent` / `order.handover_failed`, Akteur `system`, ohne Personendaten).
- Wiederholte Rückmeldung für einen erledigten Bon ändert nichts. Unbekannter oder fremder Bon: `not_found`.

**Wächter** (eigener Faden im Dispatcher-Prozess, `python -m api.jobs.cold_path`, unabhängig davon, wie lange ein Versand an n8n hängt): liegt ein fälliger Bon 60 s unabgeholt, wird die Karte rot wie oben. Ein Bon ohne Versuche mehr wird `failed`, ein überholter stattdessen still erledigt. Er sperrt erst die Bestellung, dann den Bon, wie das Tablet: „Nochmal senden" während eines Durchlaufs legt keinen zweiten Bon an und wird nicht gleich wieder rot.

## Ops API (operator dashboard, #571)

Only for the operator dashboard, which reaches each customer's `api` over that stack's internal
`ops` network (docs/23 §8). Own token `OPS_TOKEN` (`Authorization: Bearer ...`, constant-time
compare); empty closes the route, and outside dev and test the API refuses to start on a weak one or
one equal to any other token of the stack. Caddy answers 404 for `/v1/ops/*`
(`api/tests/test_deploy_exposure.py`).

Every route also takes `X-Ops-Customer: <customer key>` (#811): a stack whose restaurant has
another key, or none, answers 409 `conflict` before it reads or writes anything, a read of guest
data and its audit row included. A body that cannot be parsed is answered 401 without the token,
as every other request (the token is checked before the body's error is, also for `/v1/tools/*`).
`not_found` with 200 and the message `this stack has no restaurant yet`
(`api/core/ops_reason.py` `NO_RESTAURANT`) means the stack has no restaurant; any other
`not_found` is a row the restaurant lacks, its settings.

**`GET /v1/ops/status`** → `{"tenant": {"key", "name"}, "call_mode", "last_call_at", "business_day", "today": {...}, "print_bridge": {"configured", "last_poll_at", "silent"}, "backup_at", "alarms": [{"kind", "last_at", "count"}], "menu": {"items", "price_differences", "without_allergen_information"}}`

- Counts, times (UTC) and codes only, no guest data: the route records no reason, so it has none to
  give. Guest data comes later on routes of their own with `X-Ops-Reason` (docs/23 §8).
- `call_mode` is the mode that holds now (`domain/status/mode.py`), `null` before provisioning.
- `today` is the business day's figures of docs/06 §4 (`span_figures`): calls, orders, corrected,
  handed over, missed, cost, and the three derived values.
- `alarms`: what the monitor pushed to `ops` in the last 24 hours, one line per kind with its last
  time and count (`audit_log` `monitor.alarm`); it repeats one that still holds every hour or day.
- `menu.without_allergen_information`: active dishes without one confirmed allergen value, for
  which the agent says "no information" with `ALLERGEN_ANSWERS` on; off, the default, it names no
  allergen for any dish (#1133).
- No restaurant in the stack yet: `not_found` with the words of `NO_RESTAURANT`.
- Measured: p95 13.4 ms with local DB (20 rounds, busy day of the test).

**`GET /v1/ops/figures`** → `{"tenant": {"key", "name"}, "business_day", "week": {...}, "days": [{"day", ...}, ...]}`

- The four figures of docs/06 §4 over the last seven business days, today included
  (`domain/status/overview.py` `week`): `week` is the span in one, `days` each business day by
  itself, the newest first. Each holds what `today` of the status holds: calls, orders, corrected,
  handed over, missed, cost, calls of unknown cost, and the three derived values (`null`: nothing to
  divide by).
- Counts only, no guest data, so no reason is asked.

**`GET /v1/ops/calls?day=YYYY-MM-DD`** → `{"tenant": {"key", "name"}, "business_day", "calls": [{"started_at", "caller", "intent", "outcome", "duration_seconds", "cost_cents", "tool_calls", "line_note"}]}`

- Guest data, so two more headers are required (docs/23 §8, `core/ops_reason.py`):
  `X-Ops-Reason: <category> #<number>`, the category one of `restaurant_report`, `guest_complaint`,
  `alarm`, `data_request` (the menu import alone also takes `menu_change`, #572) and the number a ticket or issue number of one to nine digits, never free
  text; and `X-Ops-Actor: <operator account>`. A missing or malformed header: 400 `invalid_input`,
  nothing read, nothing written.
- Before a row is read the stack writes and commits `audit_log`: actor `operator:<account>`, action
  `ops.calls_read`, entity `call`, payload `{"reason", "reference", "day"}`. Nothing of a guest is
  in it.
- One business day per request, and only a day the team's own list reaches: today and the 13
  business days before (`domain/calls/log.py` `DAYS_LISTED`). Another day: 400 `invalid_input`. No
  span, no export.
- **No phone number leaves the stack.** `caller` counts the day's callers in the order of their
  first call (1, 2, 3, the same value for the same number), `null` for a withheld number: support
  sees that one guest called three times, and not who. Test calls are left out, as on the tablet.
- The calls of the day, newest first, times in UTC; `line_note` as on the tablet (#651).
- Measured with local DB over HTTP (60 calls each, a stack with a few calls a day): `/figures` p95
  22.9 ms, `/calls` p95 8.5 ms; the latency test of `api/tests/test_ops_detail.py` holds both under
  300 ms on a busy week.

**`GET /v1/ops/calls/<call_id>`** → `{"tenant": {"key", "name"}, "call_id", "call": {"started_at", "ended_at", "duration_seconds", "intent", "outcome", "transfer_reason", "line_note", "cost_cents", "model", "is_test", "tool_calls": [{"name", "duration_ms", "ok", "error_code"}], "tool_calls_total"} | null}`

- One call for the dashboard's dev tools (docs/23 §5), by the id the logs write. Guest data: the headers `X-Ops-Reason` and `X-Ops-Actor` as for `/calls`, and the audit row `ops.call_read` (actor `operator:<account>`, payload reason, reference and the call's id) is committed before the row is read.
- No caller number and no session id. `tool_calls` are the entries of `calls.tool_calls` in their order, the first 200, each as its four values (a name of at most 64 characters or `?`, a duration between 0 and an hour or null, `ok` true only when the entry says so, an error code or null); `tool_calls_total` counts all of them.
- `"call": null` for an id this restaurant does not have and for a call older than the 14 business days of `/calls`; a self-test call is answered and marked `is_test`. What is no UUID is `invalid_input` without an audit row.
- Read only: the route writes its audit row and nothing else. Measured under 300 ms (`api/tests/test_ops_call_log.py`).

**The access read and the seven steps (#571, sixth part, 16.11.2026; the standard number and the page's version, #811).** They show a secret or change
the restaurant, so each needs three headers besides the token: `X-Ops-Reason` and `X-Ops-Actor` as
for `/calls`, and `X-Ops-Customer: <customer key>`. A stack whose restaurant has another key, or
none, answers 409 `conflict` before it reads or writes anything: an address registered for the
wrong customer changes nobody's restaurant. A missing reason or account is 400 `invalid_input`.

| Route | Body | Does |
|---|---|---|
| `GET /v1/ops/access` | none | the state below, nothing else |
| `POST /v1/ops/access/pin/show` | `{"which": "team" \| "admin"}` | answers with `"pin"`, `null` when none is set |
| `POST /v1/ops/access/pin` | `{"which", "pin", "seen"}` | sets the PIN (`set_team_pin`, `set_admin_pin`) |
| `POST /v1/ops/access/sign-out` | `{"device": "<id>", "seen"}` or `{"all": true, "seen"}` | ends one device or all; answers with `"signed_out"`, 0 for a device that is gone |
| `POST /v1/ops/access/setup-link` | `{"seen"}` | a new one-time link (`issue_link`); answers with `"link"` and `"link_expires_at"` |
| `POST /v1/ops/call-mode` | `{"mode", "seen"}` | `shadow`, `overflow` or `primary` (`set_mode`), `paused` (`pause_ai`), `resume` (`resume_ai`) |
| `POST /v1/ops/team-phone` | `{"number", "seen"}` | today's team number by the staff's rule (`change_team_phone`); the owner's card and the push name the operator |
| `POST /v1/ops/team-phone/standard` | `{"number", "seen"}` | the standard team number (`set_standard_team_phone`), checked as today's; no card, a push to `owner` and `ops`; a number set for today still holds to its end |

- Every route answers with the state after it: `{"tenant": {"key", "name"}, "login",
  "team_pin_set", "admin_pin_set", "devices": [{"id", "device", "created_at", "last_seen_at"}],
  "call_mode", "call_modes", "team_phone", "team_phone_standard", "team_phone_until",
  "team_phones", "version"}`. `login`: the restaurant has set its password. `devices`: the 200 last used.
  `call_mode` is the mode that holds now and `call_modes` what can be sent from it (`["resume"]`
  during the emergency stop). `team_phone` is where a call for the team goes now,
  `team_phone_standard` the standard number and `team_phone_until` the end of a number set for
  today (`null`: the standard holds). `team_phones` are the numbers the tablet's sheet offers
  (`sheet_numbers`), 20 at most; an empty number is `null`. A restaurant without its settings row
  answers with no mode, no number and
  two empty lists. `version` is 16 hex digits over the stored settings behind the state (not what holds at
  this minute, so a call-mode window or the end of today's number makes no page old) and the
  count and newest id of the audit rows of a change to it (`domain/operator.py` `MARKS`; the
  count moves too when a row with a lower id commits late); a device's last use is not in it. No field of
  the state is a secret; a shown PIN and a new link are the only
  secrets an answer carries, and nothing but a body ever carries one.
- The link is `https://<AGENT_DOMAIN>/gui/einrichten#<token>`. `AGENT_DOMAIN` is a setting of
  the api since this part (`agent_domain`; `docker-compose.yml` hands it over, the provisioning
  script writes it into the stack's `.env`); without it the answer is the path alone, and the
  dashboard tells the operator to put the customer's address in front.
- **A step that changes something acts on the page it came from (#811).** It sends the `version`
  of the state its page showed as `seen` (required by the stack, 1 to 64 characters; a look at
  a PIN sends none; the dashboard sends none only to a stack older than this, whose answer has
  no `version`). After the reason's row the stack locks the settings row and the login, reads the
  version again and refuses with 412 `conflict` ("the restaurant changed since the page was
  read", `core/ops_reason.py` `STALE_STATUS`) when it moved: the owner, the staff or a second
  operator changed the restaurant since, and a step from an old page, such as switching the
  agent on again, must not undo the owner's newer emergency stop. The outcome is `refused`;
  nothing else is written. 409 stays the stack that is not the customer's.
- **The reason is in `audit_log` before the step:** a row `ops.<step>` (`access_read`, `pin_show`,
  `pin_set`, `sign_out`, `setup_link`, `call_mode`, `team_phone`, `team_phone_standard`), actor `operator:<account>`,
  payload the reason's category and number and what is no secret (which PIN, which device, which
  mode), committed first (`domain/operator.py`). The step's own row follows when it happened
  (`gui.team_pin_shown`, `gui.admin_pin_set`, `gui.session_ended`, `gui.setup_link_issued`,
  `service_config.mode_changed`, `staff_change.team_phone`,
  `service_config.team_phone_standard`), with the operator as actor. Then
  every step but the access read writes `ops.<step>.outcome` with payload `{"ask": <id of the
  reason's row>, "outcome": "done" | "refused" | "failed"}` (#811): `refused` when a rule or the
  stack said no, `failed` when the step broke; a reason's row without its outcome is a crash that
  took the process down. No row holds a PIN, a link or, in the reason's row, a telephone number.
- The steps are the functions the command line and the tablet use, so their rules hold: a PIN has
  4 to 6 digits and the two differ, a mode is never chosen during the emergency stop, a team number
  is one the dialplan dials, holds until the end of the business day and shows the owner's check
  card, and the call mode and the team number push to `owner` and `ops` (docs/23 T12). The
  push `team_phone.changed` carries `"by": "operator" | "team"`, for the operator its account
  (`"actor"`, as the access pushes), and,
  for the standard number, `"standard": true` and, while today's open card keeps another number,
  `"today"` with it (the push then asks for the tablet), and, for a number back to the one that
  held before, `"undone": true` (its card is closed, the push asks for no check, #877); the card reads "Vom Betreiber geändert" when the
  operator made its last change (#811). What a rule
  refuses is `invalid_input` with status 422 (`core/ops_reason.py` `RULE_STATUS`, set by `_by_rule`
  in `domain/operator.py`); a request the route itself does not take is `invalid_input` with 200
  (the body's form, as everywhere in the API) or 400 (a header, a mode that does not exist). The
  dashboard tells the two apart by the status and explains only the first as a rule.
- A sign-out names its device or says `"all": true`; a body with neither or both is refused, so a
  missing field never signs out every device. A PIN is taken as any short text and refused by the
  domain, so no validation message is built around one.
- Not measured: none of these is on a call's path.

### Menu import (#572 PR 2)

`POST /v1/ops/menu/import` takes a ready CSV set of docs/14 and replaces `scripts/import_menu.py`
on a customer's server. Headers as for the access steps: `OPS_TOKEN`, `X-Ops-Customer`,
`X-Ops-Reason` (usually `menu_change #<ticket>`; `core/ops_reason.py` `MENU_REASONS`, a category no
other ops route takes) and `X-Ops-Actor`.

| Field | Meaning |
|---|---|
| `files` | `{"menu_items.csv": "<text>", ...}`: `menu_items.csv` required, `item_options.csv`, `item_allergens.csv` and `item_aliases.csv` optional (a missing file leaves that part as it is); at most 500,000 characters each (`schemas/ops.py` `MAX_CSV_CHARS`; through the dashboard the proxy's 256 KB per request is the tighter limit, about 160,000 characters for all four); any other name is `invalid_input` |
| `dry_run` | default `true`: every row goes to the database and is rolled back |
| `apply_price_changes` | default `false`: changed prices of dishes already on the menu are listed, not applied (T-4.9) |
| `deactivate_missing` | default `false`: dishes not in the file become inactive (register as the source); more than half of the active menu is always refused, there is no switch for it here |

The answer is `{"tenant", "errors", "warnings", "problem", "unclear", "report"}`: `errors` are
the files' own faults from `importer.parse` (nothing is sent to the database; a field holding
U+FFFD, a file that was not UTF-8, is one), `problem` one sentence why there is no report (more
than half of the menu, the same number twice, a row the database refused: nothing stored; or a
commit whose outcome is unknown, the one case with `unclear` true), and `report` the importer's
`Report` with `changed`. The stack's audit row is the importer's own `menu.imported`, written
only when a real import changed something, with `actor` `operator:<account>` and `reason` and
`reference` in its payload as every ops audit row has them. The importer locks the tenant's dishes
`FOR NO KEY UPDATE`: a second import waits, an order line that references a dish does not.

The dashboard's menu page (`/customers/<key>/menu`, behind the step-up) sends a check (a dry
run) first; the import button appears only on the page of a clean check, carries that check's
fingerprint of files and switches and the page's one-time token, which is bound to that
fingerprint, and is refused when either changed. The import reads the menu again: with
`deactivate_missing` a dish added between check and import is deactivated though the check did
not list it. A text field's CRLF line breaks are sent as LF, as the script reads them. The import
is asked within 25 seconds in all (`IMPORT_DEADLINE_SECONDS`, below the proxy's 30 s `response_header_timeout`, so the page always comes back); a missed deadline or a failed ask
is `_unclear`. Both requests are in the operator's audit (`customer.menu_import_asked`, then
`_done`, `_not_done` or `_unclear`).
