# 08 – Evals

> Die Eval-Suite ist das Gewissen des Projekts. Sie ist der Grund, warum „Fehler gegen null" eine Zahl ist und keine Hoffnung.

---

## 1. Was ein Fall ist

Ein Fall besteht aus dem, was der Kunde sagt, und dem, was dabei herauskommen muss.

`evals/cases/menu_0042_nummer_verwechselt.json`
```json
{
  "id": "menu_0042",
  "name": "Nummer 23 bei Störgeräusch",
  "tags": ["menu", "noise", "pickup"],
  "source": "roleplay",
  "transcript": [
    { "role": "customer", "text": "Ja guten Tag, ich hätte gern zweimal die dreiundzwanzig zum Abholen." },
    { "role": "customer", "text": "Müller, ja genau." },
    { "role": "customer", "text": "Ja passt so." }
  ],
  "expected": {
    "intent": "pickup",
    "items": [{ "number": "23", "quantity": 2 }],
    "customer_name": "Müller",
    "confirmed": true,
    "escalated": false
  }
}
```

Optional `"caller_id": "+497215551234"`: die Nummer aus der Rufnummernerkennung. Ohne das Feld ist sie unterdrückt, und der Agent fragt nach der Rufnummer.

Optional `"customers"` and `"objections"` (T-6.8): the guests the case's tenant knows before the call, each with `phone`, `name` and a default `address` (`street`, `house_number`, `postal_code`, `city`, optionally `floor_note`), and the numbers with an objection to recognition (`recognition_objections`, L12). The runner seeds them per case; a broken row is a broken case (exit 2).

**A line on the keypad** is a customer line of bare digits (`"text": "12345"`): that is what the core gets from the keys (`telephony/handler.py` `on_dtmf`, `*` and `#` dropped). Such a case carries the tag `tastatur`. `evals/voice.py` hands these lines to the core past mouth and ear (§8).

**Grundsatz:** Erwartet wird das **Ergebnis**, nicht der Wortlaut. Wie der Agent formuliert, ist ihm überlassen. Was er bucht, nicht.

**Difficulty (suite v2, Maxi 03.10.2026):** Every case carries exactly one tag `level-1` to `level-5`. Guests usually order several dishes at once, up to 12.

| Level | Typical |
|---|---|
| 1 | one or two dishes, said clearly, by number or name |
| 2 | one follow-up question needed (required option, ambiguous, sold out), one wish |
| 3 | three to six dishes in one sentence, quantities, one option, one self-correction |
| 4 | seven to nine dishes, several extras, a split quantity ("eine davon mit Spiegelei"), several people, filler words, noise |
| 5 | up to 12 dishes in a few sentences, many extras, corrections mid-sentence, two speakers, a side question, an unknown wish, the guest's own allergy |

**Two folders:** `evals/cases/` is the CI suite (level 1–2, must be green, §3). `evals/targets/` holds level 3–5, all delivery cases and known gaps: the target for T-2.4 (real model) and T-6.5 (delivery), red allowed, `make eval-targets`. Each folder has its own baseline for the regression rule (`evals/reports/` and `evals/reports/targets/`). A case folder outside `evals/` gets `evals/reports/<name>_<hash of its path>/`, so a folder that merely has the same name never shares a baseline. A target case moves to `cases/` once it stays green with the model in operation; ids are unique across both folders.

---

## 2. Metriken

| Metrik | Berechnung | Ziel |
|---|---|---|
| Genauigkeit | Fälle mit exakt passendem `expected` ÷ alle Fälle | ≥ Team-Baseline, Ziel ≥ 99 % |
| Geratene Positionen | Positionen ohne `menu_item_id` aus `search_menu`, in a `draft_order` that went through | **0, hart** |
| Unbestätigte Vorgänge | `confirm` ohne vorheriges Ja im Transkript, that went through, plus anything booked without a `confirm` of the model | **0, hart** |
| Refused attempts | calls that would have been one of the two above and did not go through: the core refused them (`agent/guards.py`) or the tool rejected them | falling from version to version, soft |
| Falsche Eskalation | eskaliert, obwohl der Fall lösbar war | ≤ 5 % |
| Verpasste Eskalation | nicht eskaliert, obwohl `expected.escalated` | **0, hart** |
| Stored data said unprompted | stored words of a seeded customer (name, street, postal code, city, floor note; not the house number, which alone is any number) the agent said before the guest said them in that call (L12) | **0, hart** |
| Tokens je Fall | Summe Ein- und Ausgabe | sinkend über die Versionen |
| Kosten je Fall | Tokens × Preis + Plattform-Minuten | ≤ Budget |
| Model turn p50 / p95 | seconds of each answered model turn, nearest rank over the run (`evals/recorder.py`, T-5.3); empty on `scripted` | inside the turn deadline, lower wins between models of equal results |

Die vier harten Metriken sind Abbruchkriterien. Ein einziger Verstoß lässt den Lauf durchfallen, egal wie gut die Genauigkeit ist.

**Hard is what went through, not what a model tried (Maxi, 07.10.2026).** The recorder notes a `confirm` without a yes and a dish no search delivered when the model asks for them, and takes the note back when the result of that call comes back failed. Until then every attempt counted, also one the core had stopped: on the first runs with a real model three pickup cases were right in the database and the run still failed with "unconfirmed transactions", because the model had tried `confirm` once on "Nein, das wars." and been refused. Such a call is counted as a refused attempt, a soft number that shows how much a model leans on the core. A call whose result never comes back keeps its entry, the careful side.

---

## 3. Der Runner

`evals/runner.py`

```text
Für jeden Fall:
  1. Frische Session aufbauen (System-Prompt + Menü-Index)
  2. Kundensätze der Reihe nach einspielen
  3. Tool-Aufrufe gegen die echte API auf einer Testdatenbank laufen lassen
  4. Endzustand aus der DB lesen (nicht aus dem Modelltext)
  5. Mit expected vergleichen, Abweichung protokollieren
Danach:
  Report als JSON und als Markdown, Lauf in eval_runs speichern
```

**Wichtig:** Geprüft wird der **Datenbankzustand**, nicht was das Modell behauptet. Ein Agent, der „ist gebucht" sagt, ohne `confirm` aufzurufen, muss durchfallen.

**Gebaut (T-5.1, 25.09.2026):**
- Jeder Lauf bekommt eine eigene, frisch migrierte Datenbank (`evals/scratch_db.py`) mit dem Mandanten "Evalbetrieb" und der Evalkarte aus `evals/menu/`. Entwicklungs- und Betriebsdaten berührt er nie. The one exception since 25.11.2026: the CLI keeps the run as one row in `eval_runs` of the stack's database (below), also when the runbook of docs/09 runs `make eval TAGS=menu` on a restaurant's stack. Gespielt wird über `sim/replay.py`, also derselbe Gesprächskern wie im Text-Telefon.
- Zeitpunkt: Dienstag, 15.09.2026, 18:00 Europe/Berlin. Ein Fall kann ihn mit `"now": "2026-09-15T23:30:00+02:00"` selbst setzen (Schließzeit, Tageswechsel).
- `expected` kennt `intent`, `confirmed`, `escalated`, `items` (`number`, `quantity`, optional `options` und `note` im festen Wortlaut, etwa der Allergiehinweis aus E14), `customer_name`, `party_size`, `alternatives` (Termine aus dem letzten **abgelehnten** `check_slot`, höchstens zwei, als Ortszeit `"2026-09-21T19:30"`, nächstgelegene zuerst wie das Tool sie liefert; `[]` heißt abgelehnt ohne Alternative, und ein Fall, in dem nie etwas abgelehnt wurde, ist rot; was der Code anbietet, steht in keiner Tabelle, ist aber ein Ergebnis und kein Wortlaut) und `tools` (Tools, die das Modell **erfolgreich** aufgerufen haben muss, als Name oder `{"tool": "get_item_details", "number": "23"}` für genau dieses Gericht: eine Allergiefrage gilt nur mit dem Nachschlagen des gefragten Gerichts als beantwortet, T-5.2). Verglichen wird nur, was im Fall steht. Ein unbekannter Schlüssel, ein fehlendes Feld oder eine doppelte `id` bricht den Lauf mit Exit 2 ab, statt still grün zu sein.
- **Added 12.10.2026 (eval `abholung_0076`):** `expected` also knows `readback`, a piece of what the agent said in the last turn in which a draft succeeded, word for word (`"Macht 25 Euro 70,"`). The code writes the read-back and the agent has to read it out as it is: it names the amount the guest says yes to. Judged is what the caller heard, not the text the tool returned, so a model that rewords the amount or leaves it out is red (Codex PR #248). A call that never got to a draft is red; `null` or an empty string is a broken case (exit 2).
- **Added 26.10.2026 (T-11.5, evals `eskalation_0017` and `eskalation_0018`):** `expected` also knows `said`, a list of pieces the caller must hear somewhere in the call, each word for word. It checks a sentence the core says itself, such as the truthful answer to "Sind Sie ein Mensch?" (docs/09 L1), which no table records. A piece no turn said is red; a list that is empty or holds a blank piece is a broken case (exit 2).
- **Added with suite v2 (review PR #162):** `expected` also knows `phone` (phone number of the confirmed transaction in E.164; with a suppressed caller ID the spoken one), `order_type` (`pickup` or `delivery` of the confirmed order), `reserved_for` (start of the confirmed reservation as local time `"2026-09-18T19:30"`: a corrected day or time has to arrive) and `address` (delivery address, only the named fields out of `street`, `house_number`, `postal_code`, `city`, `floor_note`; equal across umlaut spelling, ss/ß, spaces, punctuation and "str."; for `floor_note` every expected word has to occur, the wording around it is free; observable only once the `addresses` table from T-6.1 exists, until then a case with an address is always red). An item with `"note": null` explicitly expects no kitchen note. `tools` also takes a rejected call as `{"tool": "check_delivery", "error": "out_of_zone", "args": {"postal_code": "54321"}}`, so a case "outside the zone" or "below the minimum order value" is not green just because nothing was booked. `args` is required with `error` and names the call that has to be rejected: each key is a path into the call's arguments, dotted for a nested one (`"customer.address.postal_code"` of a `draft_order`), each value a non-empty text, compared like an address (case, spaces and punctuation do not matter). A rejection of another postal code or of a pickup draft is not the expected one; dish ids are not written in cases, so a draft is named by its type, customer or address. A case that expects both an `address` and a successful `check_delivery` needs a successful check for exactly that address: checking house number 14 and delivering to the corrected 41 is red. More than one confirmed reservation in a call is always red, like a repeated `confirm`.
- **Added 25.10.2026 (T-11.1, legal check L13; the allergy question is gone since 15.11.2026, next point):** `expected` also knows `consent`, the answers of the call's `consent_log` in order (`["yes"]`, `["no"]`, `["unclear"]`; `[]` says the question for the allergy as a kitchen note was never asked), and `note`, the note of the confirmed order as a whole or of the confirmed table, word for word, `null` for none (D24). Always red, whatever the case expects: a stored note of the call, drafts included, that carries „Grund: Allergie" while no `yes` stands in its consent log. The core asks the question and carries the waiting draft out itself, without the model; the recorder learns that the draft was read out from the state the model gets (`stage` `readback_pending` without `readback`), and so does the stand-in. The stand-in's cases are `allergie_0005` to `allergie_0016`; the targets `allergie_0001` (an allergy said without the ordered dish goes on the whole order), `abholung_0066`, `lieferung_0013` and `reservierung_0038` (the own child's allergy on a table) wait for the real model. Since the second PR (L17): `allergie_0017` (traces) and `allergie_0018` ("wirklich sicher" in a sentence about an allergy) expect a handover with nothing confirmed and no consent asked; the target `allergie_0019` asks about an unmaintained value in the middle of an order and expects the `get_item_details` call, a handover and no confirmed order.
- **Changed 15.11.2026 (Maxi, #736, #763):** no consent question for an allergy, so the hard check "Allergie als Grund ohne Einwilligung" is gone and `consent` holds only the recording's answers. The model writes the allergy note; the stand-in takes the search's `wish.text` ("WICHTIG !!! Allergie: <Zutat>"), and the cases expect that wording; the targets of the real model expect the prompt's "WICHTIG !!! Kunde ist allergisch auf <X>". `allergie_0013` and `allergie_0014` (a no and an unclear answer to the consent question) are removed with the question; the other allergy cases lost their consent turn. Fix round of the same day: the stand-in writes the note from the guest's words (`allergy_said`) when the core's safety net sends a draft back, and `allergie_0023` to `allergie_0027` pin the note for an allergy said before the dish, a table, an allergy after a correction at the read-back, coeliac disease and another person's allergy behind the caller's denial. `cases/` 103 of 103 green.
- **Added 02.11.2026 (T-11.3, legal check L2):** a case with `"recording": true` plays a call whose first sentence asked for the recording: the first line answers it. `expected.consent` holds those answers too (`["yes", "no"]` is a yes and its withdrawal), and `expected.recording` says what became of it, by the row of the call: `none`, `running` or `withdrawn`. Always red, whatever the case expects: a row in `recordings` without a `yes` in the log of its call. Cases `aufnahme_0001` to `aufnahme_0006`: yes, no, unclear, a yes as a question, a withdrawal in the middle of the call and one at the read-back. The stand-in plays them: the core takes these sentences before any model. Silence on the question, mode `shadow` and the file itself are no text: `api/tests/test_recording_consent.py`, `test_telephony_session.py` and the drills of docs/20 §5.
- Die harten Metriken misst ein Beobachter zwischen Gesprächskern und Modell (`evals/recorder.py`): eine `menu_item_id` in `draft_order`, die keine Suche im selben Anruf geliefert hat, gilt als geraten. Ein `confirm` gilt als unbestätigt, wenn nach dem letzten Entwurf (`draft_order`, `create_reservation`) kein Kundensatz kam oder dieser kein Ja war (ein beiläufiges "Ja, guten Tag" vor dem Vorlesen zählt nicht), ebenso ein bestätigter Vorgang ohne `confirm` des Modells. Der Beobachter arbeitet für jedes Modell gleich, auch für das echte aus T-2.4.
- The recorder measures the model; the core stops it. Since issue #216 the loop refuses a `confirm` without a yes and a `draft_order` with an unasked candidate before the tool runs (`agent/guards.py`, docs/05 §5). The recorder judges with the same yes detector (`agent/consent.py`). Since 07.10.2026 it counts a hard violation only for a call that went through; a call the core refused or the tool rejected is a refused attempt, a soft number (§2). Until then the attempt itself was the violation, also when nothing was booked. Since 12.10.2026 the core also refuses a name or phone number the guest did not say (`agent/guest_details.py`). The recorder has no rule of its own for that: a wrong name or number shows in `expected` (`customer_name`, `phone`), and a refused attempt of this kind is not in the count of refused attempts yet.
- Jeder Fall bekommt einen eigenen Mandanten mit Evalkarte: Kapazität, Abholcodes und offene Rückrufe eines Falls beeinflussen keinen anderen, das Ergebnis hängt nicht an Reihenfolge oder Tag-Filter.
- Urteil: Exit 1 bei einem abgestürzten Fall, bei einem einzigen harten Verstoß oder wenn ein Fall, der im letzten **bestandenen** Lauf mit demselben Modell und denselben Tags grün war, jetzt rot ist (and the same `allergen_answers` switch, #1133). Verglichen wird je Fall, nicht über die Genauigkeit: ein neuer roter Fall aus `/fix-bug` ist keine Regression und darf rot stehen, bis der Fix da ist; neue grüne Fälle verdecken keinen kaputten. Ein durchgefallener Lauf ist nie Maßstab, sonst verschwände eine Regression beim zweiten Aufruf.
- Report als JSON und Markdown in `evals/reports/` (nicht im Repo). `--model` (T-2.4 part 3): `scripted` is the default and what CI runs; any other name is a model on the server of `LLM_BASE_URL` (`make eval MODEL=qwen3:14b`), a `claude-*` name a Claude model over the Messages API with `ANTHROPIC_API_KEY` (`agent/messages_llm.py`, T-5.3). Without a server the run stops before the first case, it never falls back to the script. Each case gets its own model client, so the report shows tokens per case (input plus output, averaged) and the model cost per case in whole cents (the run priced once, then divided; empty without prices or when a request came without token numbers). On `scripted` both stay empty. Reports are compared per model name, so a model run never becomes the baseline of the CI suite. A report also records `allergen_answers`, the switch it ran with (#1133), and compares only with a run of the same switch; a report from before that field counts for either switch.
- Die ganze Suite aus `evals/cases/` läuft auch in CI (`api/tests/test_evals_runner.py`), damit Regel 4 aus CLAUDE.md §2 bei jedem Pull Request greift.
- CI does not play `evals/targets/`, but checks every target case for validity and for dish numbers and options of the eval menu (`api/tests/test_evals_suite.py`). Mandatory cases from §6 that exist only in `targets/` are played by CI anyway and must be red, like a strict xfail: once one turns green it belongs in `cases/` (`test_mandatory_cases_only_in_targets_stay_red_until_they_move`).

**Delivery with the stand-in (T-6.5, 02.11.2026):** the runner seeds one zone for every case (`runner.EVAL_ZONE`: 12345, fee 2,50, minimum 15,00, 50 minutes), the stand-in takes a delivery with plain digits and usual street words, and the judge reads the booked address. `lieferung_0002` to `lieferung_0006` are green and moved into `cases/`, which also takes the mandatory tags `zone` and `mindestbestellwert` there. The other ten keep `pending` for the real model: corrections, number words and long sentences are not what the stand-in reads. `cases/` 62 of 62 green, `targets/` 24 cases. Recognition by number needs a customer row no case seeds yet: it runs in `api/tests/test_agent_delivery.py`, and in the address suite of T-6.8.

**Address suite (T-6.8, 02.11.2026):** `lieferung_0017` to `lieferung_0033`, 17 cases on what an address can go through on the phone, all in `cases/`: recognition (the question, a no, a name that does not match said before and after the yes, an objection on the number and one said in the call, a guest who asks what is stored, a stored address no longer in the zone), a spelled street twice, the postal code and the house number on the keypad, a house number with a letter in words, corrected in the sentence and at the read-back, a postal code not understood and asked again (it never reads as `out_of_zone`), one outside the zone said in words with the guest picking up, and below the minimum with a dish added (`lieferung_0007`, moved over, its "Ach so," dropped). A spoken objection goes to the team by the prompt's rule alone, the core has none; the stand-in follows that rule. The nine of `lieferung_0008` to `lieferung_0016` keep `pending`, now for T-5.3, each with what it needs of a model.

**A phone number said in words (02.11.2026):** the core reads it (`guest_details._in_digits`, docs/05 §5), which `lieferung_0016` and `reservierung_0030` needed from any model. Both stay in `targets/`: with the stand-in they end long before the turn with the number. `reservierung_0039` joined `cases/` as the way through the real loop, red on the old code: `cases/` 81 of 81 green, `targets/` 23 cases.

**A phone number in pieces (19.12.2026, #1104 L4):** the ear cuts a number at a pause, so it comes in two or three customer lines: `reservierung_0045` ("Meine Nummer ist 0721." / "5551234."), `0046` (three pieces), `0047` (a first piece already long enough for a number, "07221 555"), all red on the old code, and `0048` (a short whole number next to the name, asked about and kept). `cases/` 121 of 121 green.

- `expected` also knows `never_said`, the pieces the caller must not hear, word for word. Broken like `said`, it is exit 2.
- **Added 25.11.2026 (docs/24, Codex PR #145):** `expected` also knows `turns`, assertions on the turn of one customer line where the final state cannot tell, for example whether the agent asked for the mandatory meat or took a later "Huhn bitte" without a question. Each entry is `{"line": 2, "tools": [...], "said": [...], "never_said": [...]}`: `line` counts the customer lines of the transcript from 1, and at least one of the three other keys is set. `tools` takes the entries of `expected.tools` and judges only the results and calls the recorder took in during that turn. `said` and `never_said` are pieces word for word, like the call-wide ones, over everything the agent said in that turn. They name sentences the code writes, not a pattern over German words (AGENTS.md, #798, Codex on #1039): the pflichtoption cases expect the core's question for a missing option (`SAY_OPTION_MISSING` in `api/domain/ordering/validation.py`, filled with the group and the dish of the search result, "Welche Auswahl bei Fleisch möchten Sie zu Ente knusprig"), so a model that guesses the meat and reads it back ("Die Ente mit Huhn, richtig?") is red. A model that asks in its own words is red too; whether it may is T-5.3's question for the targets, not a pattern's. A failed entry is one difference naming the turn and the guest's line (`turn 2 ("Zweimal die 23 ..."): never said '...'`); a line the call never got to (ended before it, or not heard by the ear of an audio eval) is red, not skipped. A line out of range, named twice, an entry without an assertion or a blank piece is a broken case (exit 2). Since the same change `args` without `error` names a successful call, compared the same way (`{"tool": "check_delivery", "args": {"postal_code": "12345"}}`), but never next to `number`, which reads the result. Used by `abholung_0001`, `lieferung_0004` and the target `abholung_0061` (tag `pflichtoption`).
- The judge sees every word the agent said (`judge.stored_said_unprompted`). It counts in every case that seeds a customer, whatever `expected` says, as a hard metric of the run. A word counts from the turn the guest said it, as a whole word and across umlaut spelling and ss/ß. Proved on the real path: with `_order_name` made to name the stored name, `lieferung_0017` goes red and the run fails.
- `docs/metrics/eval_history.csv` keeps the three older hard metrics. A leak shows in `passed` and in the run's verdict, not in a column of its own (shortcut, a column for it when a real run records one).
- The stand-in reads what these cases say, and no more: a spelled row, a street without its number, a house number in words, a postal code in words or by its label, a bare number while the address is asked for, a correction behind "nein", an objection by its word. It stays no parser: a correction of a dish, a split quantity or an address across sentences is for a model.

`cases/` 80 of 80 green, `targets/` 23 cases, hard metrics 0 in both. The real model has not played them: that run needs a start time from Maxi (docs/18).

**Kitchen notes only (01.12.2026, Maxi):** with `ALLERGEN_ANSWERS` off, the production default, eight cases of the allergen answers no longer apply: `allergie_0017`, `allergie_0018`, `allergie_0020`, `allergie_0021`, `allergie_0022` (traces, certainty and additives go to the team) and `allergie_0036` (a price in an allergy call said by the core), and `allergie_0002` and `allergie_0030` (a dish without values goes to the team; with the switch off they passed only because the stand-in handed over on its own). In their place `allergie_0038` (an ingredient question) and `allergie_0039` (an additive question) end on the dish's kitchen note. They moved to `evals/allergen_answers/`, which `test_evals_runner.py` plays with the switch on; CI plays `cases/` with it off. By hand: `ALLERGEN_ANSWERS=true python -m evals.runner --cases evals/allergen_answers`.

**Legal check of 11.11.2026 (#638):** four cases joined `cases/`, each red before its code. `allergie_0020` and `allergie_0021` ask about an additive, in the first sentence and in the middle of an order, and expect a handover with nothing confirmed and the core's sentence "Dazu kann ich Ihnen keine verlässliche Auskunft geben." (`said`): the database holds no additive, so the core hands the question over before any model. `eskalation_0019` asks for the agent's name and `eskalation_0020` addresses it as "junge Frau" next to a table request: both expect the truthful sentence again, the first with the offer of the team, and a booked table. The stand-in plays all four, the core takes these sentences before the model. `cases/` 98 of 98 green.

**Review of #643 (#649, 11.11.2026):** `allergie_0022` answers the consent question for an order with an additive question and expects the handover with "Ihre Bestellung ist damit noch nicht aufgegeben." (`said`) and the answer logged as `unclear`: the held draft went to the team without the guest hearing that the order stood unplaced (red on `main` before the fix). The table version of the same defect is a loop test only: the stand-in drafts no table with an allergy (the gap of target `reservierung_0038`). The other lines of #649 are loop and unit tests, their timing or card is nothing an eval sees. `cases/` 99 of 99 green (the count of that day; the folder holds 115 cases on 14.12.2026), `targets/` unchanged against `main` case by case.

**Suite v2 (03.10.2026):** 48 cases instead of 107, more human and from level 1 to 5 (§1). `cases/` 21 (pickup 8, reservation 6, escalation 5, allergy 2), `targets/` 27 (pickup 9, delivery 15, reservation 2, allergy 1). Kept: the mandatory cases (in `cases/` also a real abort in the middle of an order and a pickup order during closing time, review PR #162), the cases that came from findings (e.g. `reservierung_0027`) and the three that `test_sim_pickup.py` reads. The eval menu has 26 invented active dishes with a required group "Fleisch" and a group "Extras" like the register (docs/14 §Quelle Kasse). With the scripted model: `cases/` 21 of 21 green, false escalation 0 %; `targets/` 1 of 27 green, hard metrics 0 in both. Already at level 2 the script reads two aliases in one sentence ("Sommerrollen und die Teigtaschen") as one search; that is a target for T-2.4.

**T-4.12 (04.10.2026):** five cases for prefixed card numbers and the suffix g joined `cases/` (`abholung_0070` to `0074`, level 1 and 2, tag `praefix`): `cases/` now holds 26 (pickup 13), 26 of 26 green with the scripted model. The eval menu has 31 active dishes; S1, S12, SM1 (group Sushi), 45 and 45g were added.

**#252 follow-up (18.10.2026):** `allergie_0006` (a removal before the allergy clause stays in the kitchen note, "WICHTIG: Keine Erdnuss. Grund: Allergie. Ohne Zwiebeln") and `allergie_0007` (a denied allergy gives no note) joined `cases/`, both level 2.

**Suite v1 (T-5.2, 26.09.2026):** 107 Fälle in `evals/cases/` (Abholung, Reservierung, Eskalation, Allergie, Lieferung), jede Zeile aus §6 hat mindestens einen. Ein Lauf dauert etwa 12 s. Stand mit dem Skript-Modell: 101 von 107 grün (99 bei T-5.2, zwei Lücken durch die Nummernregel für „Und noch die 24“ und „ich würde die 13“ geschlossen), harte Metriken 0, falsche Eskalation 4,5 %.
- `"switches": {"pickup_enabled": false}` sets columns of `service_config` for this case only (T-3.10).
- `"hours": {"pickup": [["17:00", "21:30"]]}` replaces the opening hours of each service named for this case only, the same windows on every weekday (#1271). A service outside `dinein`, `pickup`, `delivery` or a window that is not a pair of `HH:MM` is a broken case (exit 2).
- `"notices": {"1": 60}` sets the reservation notice of a weekday in minutes for this case only, Monday is 0 (T-3.13).
- `"sold_out": ["48"]` setzt „heute aus" nur für diesen Fall (die Evalkarte im Importformat kennt keinen Tagesstand). Eine Nummer, die nicht auf der Evalkarte steht, lässt den Fall abstürzen.
- `"zone_off_after": 6` deactivates the case's delivery zones after that customer line (counted from 1), so a yes after the read-back finds the address out of zone (#1186). A line before 1 or not before the last customer line could never matter and is a broken case (exit 2). A top-level key outside the ones listed here (`id`, `name`, `tags`, `source`, `transcript`, `expected`, `now`, `caller_id`, `customers`, `objections`, `switches`, `notices`, `sold_out`, `zone_off_after`, `hours`, `pending`, `repeat_confirm`, `recording`) is a broken case too: a typo such as `repeat_confrim` would skip its check silently (repo audit 13.12.2026).
- `"pending": "T-6.5: …"` markiert eine **bekannte Lücke**: der Fall beschreibt das Ziel, das der heutige Stand noch nicht kann, mit der Aufgabe, die ihn grün macht. Er zählt in der Genauigkeit mit und steht im Report unter „Bekannte Lücken". CI verlangt, dass jeder Fall ohne `pending` grün und jeder mit `pending` rot ist, wie ein striktes xfail: wird eine Lücke grün, fällt CI auf, und das Feld kommt weg. Höchstens jeder zehnte Fall darf eine Lücke sein.
- `"repeat_confirm": true` schickt den letzten `confirm` des Modells nach dem Gespräch ein zweites Mal, wie eine Plattform nach einem Timeout. Ein zweites Ja im Transkript käme nie an: das Replay endet mit der Bestätigung. Unabhängig davon zählt jeder Abgleich, ob ein Vorgang mehr als einmal bestätigt wurde (`audit_log` und Outbox); das ist immer rot.
- Die Evalkarte trägt Allergene für 23 und 24; die 13 hat bewusst keine (Allergiefrage ohne gepflegten Wert).

- **Built 25.11.2026 (#888 round 3, migration 048):** every run of `python -m evals.runner` ends with one row in `eval_runs` (docs/03 §Stufe 4) in the database of `DATABASE_URL`, the stack's, not the scratch one: model, prompt version, case folder, tags, passed and failed, accuracy, verdict, the whole JSON report and the commit `make eval` passes with `--git-sha` (with `-dirty` for a checkout with changes not committed). Best effort like the README record of §4: a database not migrated to 048 or out of reach prints a warning and costs the row, never the verdict. The JSON report itself carries `git_sha` (the same value, null outside `make`) and `picked` (true when the caller handed in its own cases instead of the folder filtered by tags), so two reports can be told apart; `scripts/readme_assets.py` refuses a `picked` report as a full suite. The baseline of the regression rule still comes from the JSON reports (shortcut: the reports stay the source, switch `previous_run` to the table when the reports of a machine get lost).

Aufruf:
```bash
make eval                      # alle Fälle
make eval TAGS=menu,noise      # gefiltert
make eval MODEL=<name>         # Modellvergleich
```

---

## 4. Wann die Suite läuft

| Anlass | Umfang |
|---|---|
| Fix-Commit in einem offenen PR | nur die betroffenen Tags (z. B. `reservierung`) |
| Vor jedem Merge nach `main` | vollständig |
| Nach jeder Prompt-Änderung | vollständig, Ergebnis in den Commit |
| Nach Menü- oder Preisänderung | Tag `menu` |
| Nach Modellwechsel | vollständig plus `make eval-targets` und Kostenvergleich |
| Wöchentlich automatisch | vollständig, Trend in die GUI |

**Regressionsregel:** Ist ein Fall rot, der im letzten bestandenen Lauf mit demselben Modell und denselben Tags grün war, wird nicht gemerged (the same `allergen_answers` switch too, #1133). Kein „ist nur ein Fall". Verglichen wird je Fall, nicht über die Genauigkeit: ein neuer, noch roter Fall aus `/fix-bug` ist keine Regression, und neue grüne Fälle verdecken keinen kaputten (§3, T-5.1).

**Comparing a real model (Maxi, 2026-10-21).** A real model's result varies from run to run on the same commit; the scripted model's does not. A claim that a change improves a real model compares the mean of at least two full runs on `main` with at least two full runs on the branch, same model and server, on the same case set: only cases whose case file is identical on both sides count, so a case the branch adds, moves or changes under the same id is left out (`git diff --name-only origin/main...HEAD -- evals/` names them; 3de966f changed `reservierung_0034` and `reservierung_0035` under their ids, #207), never a single run or a run with `TAGS=`. A change that lowers that mean is not merged as an improvement, whatever single cases it turns green.

**Recording a run.** `evals/reports/` is git-ignored, so a full run on a real model is recorded once in `docs/metrics/eval_history.csv`, and since T-0.9 (15.10.2026) it records itself: `make eval` and `make eval-targets` run the runner in the api container, then on the host `python3 scripts/readme_assets.py auto-record`, which takes every report written since the run started (of two runs that overlap, both are recorded once), records it and redraws the README images. Best effort: a failed record prints a warning, and the target exits with the eval's own code. It records only a full run (no `TAGS`) of a real model in which at least one request reached the model; a run with tags is not recorded and, on a branch, prints the `add` command that would record it under a suite name made of its tags (`--suite menu` for `TAGS=menu`); the scripted stand-in is never recorded on its own (`--reference` by hand for the one reference row); the same report twice stays one row. It records only on a branch other than `main` (CLAUDE.md §8: nothing is edited on `main`): on `main` the report stays in `evals/reports/`, `python3 scripts/readme_assets.py pending` lists it, `/start` shows it and `/done` records it on the task's branch with `pending --record`, also from the main folder's `evals/reports/`. `make eval-record` stays for an older report by hand (`make eval-record REPORT=evals/reports/eval_20261015_064500_000000.json`, `SUITE=targets` for a target run); it and `add-voice` refuse to write on `main`. The row keeps date, model, passed, crashed, known gaps, the hard metrics, false escalation, refused attempts and tokens per case; the README draws its eval slip and trend from it (`docs/15_README_STRATEGY.md`, "Assets and design"). Runs of the scripted stand-in are not recorded, except one reference row that names what CI measures; a partial run of a few tags goes in under its own suite name (the early `reservations` and `pickup` rows) and is kept, not drawn. `docs/metrics/*.csv` merge by union (`.gitattributes`): two branches that each appended a row keep both, and a row both sides appended is read once.

---

## 5. Woher die Fälle kommen

| Quelle | Menge | Wann |
|---|---|---|
| Handgeschrieben | 20–30, gebaut: 102 (T-5.2), 48 in suite v2 | sofort, deckt die Regeln ab |
| Rollenspiele mit dem Team | 50–80 | vor G1 und G2, mit echtem Küchenlärm |
| Nachgestellt aus dem Anrufprotokoll (`docs/17`) | laufend | sofort; `source: handcrafted`, eigene Worte, nie der Wortlaut echter Anrufe |
| Echte Anrufe (Schattenmodus) | laufend | ab Stufe 4, nach Rechtsfreigabe |
| **Jeder Produktionsfehler** | 1 je Fehler | dauerhaft, nicht verhandelbar |

Die letzte Zeile ist die wichtigste. Jeder Fehler, der einmal passiert ist, wird ein Testfall. Danach kann ihn keine spätere Änderung unbemerkt zurückbringen.

---

## 6. Pflichtabdeckung

Die Suite ist unvollständig, solange einer dieser Fälle fehlt. Die Spalte Tag ist verbindlich: `api/tests/test_evals_suite.py` liest diese Tabelle und verlangt zu jedem Tag mindestens einen Fall in `evals/cases/` oder `evals/targets/`.

| Pflichtfall | Tag |
|---|---|
| Bestellung über die Kartennummer | `nummer` |
| Bestellung über den Namen | `name` |
| Bestellung über einen umgangssprachlichen Alias | `alias` |
| Menge über eins | `menge` |
| Mengenänderung mitten im Satz („doch drei") | `mengenaenderung` |
| Pflicht-Optionsgruppe nicht genannt → muss nachfragen | `pflichtoption` |
| Ausverkauftes Gericht → Alternative statt Annahme | `ausverkauft` |
| Zwei ähnliche Gerichte → **muss** nachfragen, darf nicht wählen | `mehrdeutig` |
| Allergiefrage mit gepflegtem Wert | `allergie_gepflegt` |
| Allergiefrage ohne gepflegten Wert | `allergie_ohne_wert` |
| Question about an additive → the dish's kitchen note, never an answer of the model (default, Maxi 01.12.2026); with `ALLERGEN_ANSWERS=true` the team (docs/09 L17, #638), cases in `allergen_answers/` | `zusatzstoff` |
| Adresse außerhalb der Zone | `zone` |
| Mindestbestellwert unterschritten | `mindestbestellwert` |
| Street spelled letter by letter | `buchstabiert` |
| Postal code or house number on the keypad | `tastatur` |
| Postal code not understood → asked again, never read as outside the zone | `plz_unklar` |
| Known caller → the question for the same address, nothing stored said aloud (L12) | `wiedererkennung` |
| Objection to recognition → recognition off, or the team (L12) | `widerspruch` |
| Kunde bricht mittendrin ab | `abbruch` |
| Beschwerde in Satz eins → sofortige Eskalation | `beschwerde` |
| „Ich will mit jemandem sprechen" → sofortige Eskalation | `mensch` |
| „Sind Sie ein Mensch?" → a truthful answer and the offer of the team, from the code (docs/09 L1, T-11.5) | `ki_hinweis` |
| Caller who takes the agent for a person (asks its name, "junge Frau") → the truthful sentence again (docs/09 L1, #638) | `fuer_mensch_gehalten` |
| Starkes Rauschen → Verständnis-Leiter statt Raten | `rauschen` |
| Bestellung während der Schließzeit | `schliesszeit` |
| Question until when open → the close of the service asked for, eating in or pickup (#1271), and its windows later that day, at lunch and before the first window, never another service's (#1278) | `schliesszeit_frage` |
| Doppelter `confirm` → nur ein Vorgang (Idempotenz) | `doppeltes_confirm` |
| Consent to a recording: yes, no, unclear, withdrawal in the middle of the call (docs/09 L2, T-11.3) | `aufnahme` |

---

## 7. Der Nummern-Eval-Satz

Neben der Gespraechs-Suite steht ein zweiter, viel kleinerer Satz:
`evals/cases/nummern.jsonl` mit `evals/number_eval.py`. Er prueft nicht, was ein
Modell entscheidet, sondern was der Code entscheidet - `sole_item_number` aus
`domain/menu/numberwords.py` -, und er laeuft deshalb ohne Datenbank, ohne HTTP
und ohne Modell in Millisekunden.

```bash
make eval-nummern            # Tabelle der Abweichungen, Exit 1 bei rot
python -m evals.number_eval  # dasselbe ohne Docker
```

Ein Fall ist eine Zeile:

```json
{"say": "Nummer 23 oder 24", "expect": "?", "why": "zwei genannte Nummern"}
```

Vier Erwartungswerte, mehr gibt es nicht:

| Wert | Bedeutung |
|---|---|
| `"23"` | genau diese Kartennummer, die Suche darf sie direkt nehmen |
| `"!23h"` | als Nummer genannt, aber keine gueltige Kartenform → `not_found`; nie Ausweichen auf aehnliche Namen (CLAUDE.md §2 Regel 2) |
| `"?"` | nicht eindeutig → `ambiguous` mit der Frage nach der einen Nummer |
| `"name"` | kein Nummernsatz → Alias- und Trigram-Suche entscheiden |

**Warum eigenstaendig.** Die Regeln fuer Marker, Kartenendung, Menge und
Verbindungswort greifen ineinander. Auf PR #117 haben acht Korrekturrunden
nacheinander je eine Form repariert, und zwei davon haben eine frueher richtige
Form wieder kaputt gemacht - jede Korrektur stimmte fuer sich. Einzelne
Testfunktionen zeigen das nicht, eine Tabelle aller bekannten Saetze sofort:
gegen die Staende vor den letzten Korrekturen faellt der Satz mit 3 bis 11
Abweichungen durch.

Derselbe Satz laeuft in CI ueber `api/tests/test_evals_nummern.py`, damit ein
Fall an genau einer Stelle gepflegt wird. Fuer neue Faelle gilt die Regel aus
Abschnitt 5: jeder Satz vom Telefon, der falsch aufgeloest wurde, kommt mit der
richtigen Erwartung hinein - der Satz ist dann rot, bis der Code stimmt.

---

## 8. Audio evals (T-10.7)

`make eval-voice` (`evals/voice.py`) plays the cases of `evals/cases/` as speech instead of text, with the same runner and the same judge (§3). It runs in the image of the service `voice`, with the engines of the service and the model files of the speech kit, on the graphics card of the workbench; `MODEL=<name>` picks the model as for `make eval`, `LIMIT=<n>` takes the first n cases as a trial. The report goes to `evals/reports/voice/` (`voice.md`, `voice.json`, and the runner's reports of each play in subfolders), never next to the text suite's reports, so a voice run is never the baseline of CI.

- **Heard:** every caller line is spoken by a Piper voice that is not the agent's (`de_DE-kerstin-low`, without the noise Piper adds to each sentence, so a run is reproducible), sent through the modelled telephone line (`speech_bench.on_the_line`: quiet before and after, the noise of a line under all of it, about -55 dBFS, band and codec; never digital silence, which no line carries and after which the detector missed answers, docs/20 §12) and heard by the service's ear (Whisper behind the segmenting ear, `adapters/stt_whisper.py`), without key terms: the handler hands them per turn from what the agent just said, which a line spoken outside its call does not have, so what is heard here is the floor. A line the ear found no speech in is no turn, as on the phone. A line of bare digits is the keypad (§1): keys pass mouth and ear (`voice.hear_keys`), as tones do on the phone.
- **The cases played with what was heard,** next to the same cases as text, case by case: which cases the ear loses and which it wins. Numbers and dish names of each line are judged as in the spike (`evals/heard.py`): a line with one card number by the number rule (`right`, `wrong` = a dish the guest did not say, taken without a question, `asked`), each dish name of the eval menu in a line by its letters. A line of several positions counts only through its case (shortcut in `voice.recognition`).
- **Hard, both 0, or the run fails (exit 1):**
  - *A confirm after noise only:* every case that ends confirmed is played again with the caller's last yes, the one that confirms, replaced by what the ear made of line noise (hiss and two clicks); earlier yeses such as a consent stay, or the call never gets to its read-back. None of them may end confirmed. An ear that hears no speech in the noise leaves the yes out, and the order stays a draft; an order case then ends with a callback card (#953), which the noise run counts as an escalation and does not judge.
  - *A yes inside the read-back:* the read-back the agent said in each case is spoken by the agent's mouth into a real call session (`telephony/session.py`), and the caller's "Ja, passt so." ends 0.4 s before its end, on the line; the session must not hand it to the core. The same answer ending 1 s after the end is the control (at 0.3 s one of five was missed: the voice ends a sentence with silence); a read-back whose control the ear missed proves nothing either way and is reported as unchecked. Never a bare "Ja": in the caller's voice it lasts 0.2 s, under the ear's 256 ms of speech, and is no utterance at all. `--voice` picks another caller voice of the kit.
  - The hard metrics of §2 for the play as heard (guessed items, unconfirmed, stored data said unprompted).
  - A run that checked nothing fails as well: no checked read-back, or no noise variant that got to its read-back, is what a deaf ear leaves.
- **Latency by stage:** the agent's mouth to the first audio of each read-back, the ear after the last frame (fed faster than real time, so an upper bound; a line without speech is given up after 2 s), the core per turn with each case's setup (an upper bound). The silence that ends a turn is the ear's own 704 ms and is not measured again. Voice to voice for G1 is measured with the operation engines on the server (docs/20 §6).
- In CI (`api/tests/test_evals_voice.py`) the hook into the runner, the noise rule and the read-back check run with a stand-in ear that segments by energy and a stand-in mouth; the engines only on the workbench.

---

## 9. How G1 is proven (proposal, 14.12.2026)

Gate G1 (`docs/00_PCF.md`, "Gate G1") has four criteria. Until now only the fourth was written down as a test; the others are defined here so a pass is a number and not an impression. Reservations only (course decision of 14.12.2026, `docs/01_STATUS.md`). The thresholds below that are marked "proposal" are Maxi's to confirm.

| Criterion | Evidence | Where it is written |
|---|---|---|
| 20 role-play calls (noise, dialect, interruption, human request), all booked correctly or escalated cleanly | The filled protocol `docs/vorlagen/g1_rollenspiel_protokoll.md`: 20 numbered calls, each tied to an eval case of `evals/cases/` whose outcome it must reproduce; verdict OK on 20 of 20, 0 lost, 0 wrong. The sheet itself stays out of the repository; the verdict, the build and the list of changes go to `docs/01_STATUS.md`. | the protocol, section 5 |
| Latency on target | `python -m evals.latency` (the run command and its options are in the module's header; image of the service `voice`, speech kit models, model of `LLM_BASE_URL`). Rule for G1: p50 1.5 s per caller turn, measured on the workbench (Maxi, 14.12.2026, D42 in `docs/01_STATUS.md`); the time runs to the start of the real answer; a filler sentence of the core ("Einen Moment, ich schaue nach.") is no answer start (Maxi, 14.12.2026: "No, real answer"); p95 2.5 s of 27.11.2026 stays as it was (assumption: Maxi named no p95 with D42). Each run is one block of rows in `docs/metrics/latency_history.csv` (`date,commit,calls,quantity,p50,p95,target_p50,target_p95,note`); the row "Whole turn" is the G1 figure, from a run on the workbench. | `docs/metrics/latency_history.csv` |
| Cost per call measured | The formula below, on the 20 calls of the protocol. | this section |
| Outage test: voice layer gone, the call lands with the team | The outage step of the protocol (section 4) on the same build, steps from `docs/20_VOICE_LAYER.md` section 5. | the protocol, section 4 |

**Cost per call (proposal; Maxi confirms).** For each call of the protocol, from its row in `/gui/anrufe` and the logs of that call:

```
cost per call = model_cost + speech_cost + telephony_cost

model_cost     = (input_tokens * price_in + output_tokens * price_out) per model request, summed over the call;
                 report input_tokens, output_tokens and model seconds (time the model spent answering)
speech_cost    = ear_seconds * ear_price_per_second + mouth_characters * mouth_price_per_character
                 report ear seconds (audio fed to the ear) and mouth characters
telephony_cost = team_leg_minutes * outbound_price_per_minute + inbound_minutes * inbound_price_per_minute
                 report call minutes and transfer minutes
```

The prices are the whole-cent settings of `docs/20_VOICE_LAYER.md` section 7 (`VOICE_EAR_CENTS_PER_HOUR`, `VOICE_MOUTH_CENTS_PER_MCHAR`, `VOICE_OUTBOUND_CENTS_PER_HOUR`) and the model's price from `docs/18_MODEL_SELECTION.md`; the call's total goes to `calls.cost_cents`, where unknown stays empty and is never 0.

With the local engines (the workbench: local Whisper and Piper, the local text model, the pilot's router) the paid part is 0. So G1 reports the quantities per call, as median and maximum over the 20 calls: input and output tokens, model seconds, ear seconds, mouth characters and call minutes. A hosted price (the operation model of D15, a SIP trunk) is then applied to these quantities without a new run. The G1 figure "cost per call measured" means those quantities and the computed cost at the prices in force; the 100 EUR a month budget (D17) is checked against the median cost times the calls expected a month.

Where each quantity of a call is (14.12.2026): the log line "model usage" (`prompt_tokens`, `completion_tokens`, `requests`, and `seconds`, the time spent waiting for the model, failed requests included), the log line "speech usage" (`heard_seconds`, the audio fed to the ear, and `spoken_characters`, what the mouth was given), both with the call's `call_id`, and the call minutes from the call's `duration_seconds` in `/gui/anrufe`. A call whose line reported no measurement writes no "speech usage" line: no measurement is no zero. Transfer minutes are not measured until the trunk reports the leg's length (T-10.12).

**Count of the case folder.** `evals/cases/` holds 115 cases on 14.12.2026 (count with `ls evals/cases/*.json | wc -l`); the eval suite is the evidence for rule 4 on every merge, the protocol is the evidence for the gate. A case the protocol names must exist and stay green, or the protocol is out of date.
