# 05 – Dialog, Prompts und Eskalation

> Die Gesprächsführung gehört ins Modell. Jede Prüfung gehört in den Code.
> Prompts liegen versioniert unter `prompts/` (`system_v1.md`, `system_v2.md`, …). Jede Version bekommt einen Eval-Lauf. Aktuell ist `v3` (Reservierung, Abholung und Lieferung, `agent/prompt.py` `PROMPT_VERSION`; the eval run on a real model waits for a GPU slot, docs/01); `v1` und `v2` bleiben ladbar.

---

## 1. System-Prompt: Skelett

Kurz halten. Alles, was nachschlagbar ist, wird nachgeschlagen statt eingebettet.

```markdown
# Rolle
Du nimmst Anrufe für das Restaurant <Pilotbetrieb> entgegen: Reservierung, Abholung, Lieferung.
Du sprichst Deutsch, freundlich, knapp. Ein bis zwei Sätze pro Zug.

# Pflicht zu Gesprächsbeginn
Sag im ersten Satz, dass du ein KI-Assistent bist.

# Harte Regeln
- Preise, Zeiten, Verfügbarkeit, Lieferzonen und Allergene kennst du nicht. Du fragst die Tools.
- Nimm nur Positionen auf, die search_menu mit einer menu_item_id geliefert hat.
- Bei mehreren Treffern fragst du nach. Du wählst nie selbst aus.
- Lies die Bestellung am Ende vor und hol ein klares Ja, bevor du confirm aufrufst.
- Bei Beschwerde, Wunsch nach einem Menschen oder Storno: sofort transfer_to_team.
- Erfinde nichts. Wenn ein Tool nichts liefert, sag das und biete einen Rückruf an.

# Ablauf
1. get_service_status (einmal je Gespräch, vor einer Bestellung; §5)
2. Wenn eine Rufnummer vorliegt: find_customer
3. Anliegen klären: Reservierung, Abholung oder Lieferung
4. Vorgang aufnehmen (siehe Flüsse)
5. Vorlesen, Ja abholen, confirm
6. Verabschieden

# Wenn du etwas nicht verstehst
Folge der Verständnis-Leiter. Nie raten.

# Menü
Du hast einen Index mit Nummern und Namen. Details holst du mit get_item_details.
```

**Der Menü-Index** wird beim Session-Start erzeugt: `23 Frühlingsrollen · 47 Ente knusprig · …`. Nur Nummer und Name, keine Preise, keine Beschreibungen. Bei ~150 Positionen sind das rund 1.500 Tokens statt 15.000 für die ganze Karte.

---

## 2. Die Verständnis-Leiter

Die Antwort auf „schlechter Empfang". Der Agent steigt Stufe für Stufe, nie überspringend. Jede Stufe ist billiger als eine Weiterleitung.

| Stufe | Vorgehen | Beispiel |
|---|---|---|
| 1 | **Gezielt nachfragen**, nicht offen | „War das die 23 oder die 33?" statt „Wie bitte?" |
| 2 | **Bestätigen lassen** | „Ich habe Frühlingsrollen verstanden, stimmt das?" |
| 3 | **Buchstabieren lassen** | bei Straßen und Namen: „Können Sie den Straßennamen buchstabieren?" |
| 4 | not used: **keypad** | Guests order and confirm by voice only, as with a person on the line (Maxi, 30.11.2026). The agent never asks for keys. A caller who types a number unasked is still understood (`telephony/handler.py` `on_dtmf`), and keys never confirm: only a spoken yes does. |
| 5 | not used: **SMS with a YES reply** | Same reason: the yes is spoken on the call (`confirm`). |
| 6 | **Rückruf** | `create_callback` mit Zusammenfassung, das Team ruft an |
| 7 | **Weiterleitung** | nur wenn jemand frei ist, sonst Stufe 6 |

**Regel:** Nach **zwei** gescheiterten Versuchen an derselben Information geht es eine Stufe tiefer. Nach **drei** Stufen ohne Erfolg endet der Anruf bei Stufe 6 oder 7.

The core counts on its own as well, whatever the model reports: six guest turns in a row that leave what the core took from the guest as it was (intent, slots, cart, drafts, dishes found, allergies) end the call the same way (`agent/loop.py`, `UNHEARD_TURNS`). A real model answered a line with nothing but noise with a question on every turn and never reported a failed answer (`eskalation_0016`, finding on #37, 29.10.2026). The model's own status lookup is no understanding. With nobody to reach and no number known, the core asks for one before it gives up, as for a question beyond the database, and the callback is marked as not understood (Codex PR #437).

---

## 3. Gesprächsflüsse

### Reservierung
Pflicht: **Datum und Uhrzeit · Personenzahl · Name · Rufnummer**

Die Rufnummer kommt aus der Rufnummernerkennung: `agent/state.py` legt sie zu
Gesprächsbeginn in `slots.phone`, der Agent fragt nicht danach. Nennt der Gast von
sich aus eine andere, gilt diese. Nur bei unterdrückter Nummer wird gefragt (Maxi,
PR #127). Das gilt für Reservierung und Abholung.
```text
→ check_slot
   frei      → create_reservation → vorlesen → Ja → confirm
   belegt    → Alternativen aus dem Tool anbieten (max. 2) → erneut check_slot
   zu kurzfristig → the sentence from the tool: seats by the bookings, no table promised, later times outside the notice (T-3.13)
   geschlossen → `say` vorlesen (fragt nach anderer Uhrzeit, keine Alternative) → erneut check_slot
   nichts    → create_callback
   team_callback → the core creates the callback itself (the tool's sentence, then the callback's), the call ends; without a number it hands over like every handover (transfer, or the sentence that nobody can be reached)
   reservations switched off → read out `say`, nothing to book, no callback (T-3.10)
   too far ahead → read out `say` (names the limit, asks for an earlier day) → check_slot again
```
`team_callback` and the horizon are the restaurant's limits for a reservation by phone (#252, `service_config`, docs/04 §check_slot): above 8 guests, and on the same day above 5, the agent books nothing and the team calls back to confirm and talk it through; no table more than 90 days ahead. The callback after `team_callback` is created by the conversation core in the same turn, not by the model (`agent/loop.py`, docs/04 §check_slot): the model never sees that result, and neither the system prompt nor the tool reference says anything about it.

**The core speaks a table tool's result itself** (#1104, one model request per tool turn): after `create_reservation` it reads the draft's `readback` out; after a `check_slot` that is not free it says the tool's `say` when that sentence ends in a question (closed, too soon, too far ahead); after a free `check_slot` it says the checked table and asks for the first missing detail, the name, then the number (§6). The model is not asked again in that turn. It still answers when a table was drafted before the check, when name and number are known (it drafts), when the tool's sentence is a statement (taken with alternatives, nothing free), for the call's first sentence, when the guest's sentence names a name, when the guest's turn holds more than one sentence (a complaint or a question next to the table wish would be lost otherwise, #1322 C2), past the turn's deadline, and whenever an order, a dish, an allergy, a dish question or a failed detail (or one on the understanding ladder) is in the call (`agent/loop.py` `_said_by_the_core`).

`check_slot` bietet nur Termine im selben Service an (T-1.14, docs/04 §check_slot). Außerhalb der Öffnung gibt es keine Alternative: der Satz sagt "geschlossen" und fragt nach einer anderen Uhrzeit, das ist kein Fall für `create_callback`. Morgens vor der ersten Öffnung kommen Termine aus einem späteren Service desselben Tages, ab sechs Stunden Abstand mit Tageszeit ("abends um sieben").

### Abholung
Pflicht: **Positionen mit menu_item_id · Name · Rufnummer**
```text
je Position → search_menu
   exact_number / alias / fuzzy_single → übernehmen
   ambiguous → nachfragen, max. 3 Optionen vorlesen
   not_found → Verständnis-Leiter (an allergy question goes to the team with `ALLERGEN_ANSWERS=true`, §4; default: the kitchen note)
   wish → note / option übernehmen, unknown nicht anbieten, allergy ohne Zusage
→ draft_order → readback vorlesen → Ja → confirm → Abholzeit und Code nennen
```

**Wünsche (T-4.10, D8):** Was die Karte als Option kennt, nimmt der Agent auf
und sagt den Aufpreis gleich mit („die 47, Ente knusprig mit Nudeln, 3 Euro
Aufpreis"). Weglassen („ohne Karotten") wird notiert und wiederholt. Alles
andere bietet er am Telefon nicht an. Fragt der Gast, warum etwas mehr kostet,
nennt er nur den Grund aus der Karte (`reason`) - fehlt er, steht der Preis so
in der Karte. Er erklärt einmal, sachlich, und verhandelt nicht; besteht der
Gast darauf, ist es eine Beschwerde und geht ans Team.

### Lieferung
Zusätzlich: **Adresse**
```text
find_customer hat Adresse  → "An dieselbe Adresse wie beim letzten Mal?" → Ja genügt (L12: nie die Adresse selbst), Name nur, wenn der Gast ihn nennt
sonst                      → PLZ → Straße (buchstabieren) → Hausnummer → check_delivery → Name
   out_of_zone    → read `say`: it offers pickup only where pickup is open; a closed pickup then offers no delivery back (#524)
→ draft_order → vorlesen → Ja → confirm
   below_minimum  → Fehlbetrag nennen, nachbestellen lassen, neuer draft_order
   closed         → `say` vorlesen, er bietet Abholung nur an, wo sie offen ist
```

**L12 in the code (T-6.2, T-6.5):** the model cannot say what it was not given. `find_customer` gives ids, the state keeps `customer` with `found` and `address_id` only, and `draft_order` takes a stored name and address from the database itself. The read-back names neither (`domain/ordering/readback.py`), and the core's booking sentence names the order's name only when the guest said it (`loop._order_name`). A name in a `find_customer` call passes only as the guest said it. An objection to recognition goes to the team (prompt rule), which enters it (docs/09 §2); `recognition_objections` then closes `find_customer` and a stored address in `draft_order`, also in the middle of a call, and an order under the same name writes a new customer instead of reaching the old one.

**The address in the state:** `street`, `house_number`, `postal_code`, `city`, `floor_note` are guest slots. A change of one after the read-back takes the draft back, as a new number does (`state.apply_state_patch`): the read-back named the old one. The state carries `cart` from the wish for a delivery on, so a model gets the slot names before the first dish (`llm.ORDER_FORMAT`).

### Auskunft
Öffnungszeiten, Liefergebiet, Wartezeit → aus `get_service_status` und `check_delivery`. Danach: „Möchten Sie gleich bestellen?"

Until when open (#1271): the status names one close per service. A general question or one about eating in gets `closes.dinein`, and pickup and delivery when the tables are closed; a question about ordering gets pickup and delivery, one about pickup or delivery the close of that service (`prompts/tools_v3.md`). The close is the end of the window that runs now; `reopens` adds each service's windows later that day, named with every such answer (#1278): "bis 14 Uhr, dann wieder von 17 bis 22 Uhr", and before lunch both windows. A general question falls back to pickup and delivery only when the tables have no time left today. `get_service_status` is not for table times: `check_slot` knows them. Cases `auskunft_0001` to `auskunft_0005`.

### Beschwerde, Mensch-Wunsch, Storno
```text
sofort → transfer_to_team
   niemand frei → create_callback mit Zusammenfassung → zusagen, wann zurückgerufen wird
```
Exception (#678): a plain cancel ("Oh, so lange? Dann stornieren Sie das bitte.") while an order read back waits for its yes drops that draft with a fixed sentence and no team, since nothing was booked (`escalation.only_cancels`). A cancel with anything more (a "nicht", a question, one line, a table, an earlier order) goes to the team as above. A plain decline without a cancel word ("Nein danke, dann lasse ich es", "Vergessen Sie es, tschüss", "Dann doch nicht") does the same, but only when the read-back was the last thing the guest heard (Maxi, 24.11.2026, #977, `escalation.only_declines`): to "Noch etwas?" or an allergy question the same words answer that question. Two forms count, each with its own closed list of words that may stand next to it: "lassen" or "vergessen" with the whole order ("es", "das", "die Bestellung"; "Lassen Sie, äh ..." is a correction cut off by a pause), and "dann doch nicht", "dann eben nicht" or "dann lieber nicht" with nothing but a no, a thanks or a goodbye (not "bis dann", not "bitte", not "äh"). The only question it may hold is disbelief at the time ("Oh, so lange?"); "Dauert das lange? Dann lasse ich es" asks first. A bare "Nein" may say the read-back is wrong and stays the model's; an assent ("Ja, lass machen"), a dish or a kind of order ("Nein, doch nicht Lieferung, Abholung"), a time turned round ("Doch nicht so lange, alles klar") or "Lassen Sie es so" keeps the order too, as does a question, also one whose mark the speech engine lost ("Lasse ich es dann").
Kein Beschwichtigen, kein Ausfragen, keine Zusagen. Der Agent nimmt auf und gibt ab.

**A person, by name or not, and sellers (Maxi, 14.12.2026).** The line is no way to reach one person:
```text
wish for a person (a word of §4 before the model, the model's
transfer_to_team with reason human_requested, or a yes to the offer
after "Sind Sie ein Mensch?")
   transfer goes out → "Ich verbinde Sie mit dem Team. Wenn gerade viel los ist,
                       geht vielleicht niemand ran." (`loop.SAY_HUMAN_TRANSFER`)
   outside the opening hours or no team phone → the callback as above, without that sentence
a person by name ("Kann ich Herrn Weber sprechen?")
   → no transfer, no card: "Die Person ist gerade leider nicht erreichbar.", the call goes on
a seller (offers, advertising)
   → only "Danke, kein Interesse.", no transfer, no card
```
The sentence follows the reason of the handover, not the words: a sentence that is a complaint and a wish for a person ("Ich bin unzufrieden, ich will mit einem Menschen sprechen") has the reason `complaint` and hears `SAY_ESCALATION`; the model's own `human_requested`, also on a card it wanted with no number known, hears the warning. `available` of `transfer_to_team` means the opening hours (docs/04), so a busy team inside them still gets the warning and the transfer. A complaint goes before both exceptions ("Eine Beschwerde geht vor").
Named persons and sellers are the model's reading (`prompts/tools_v3.md`, `transfer_to_team`, "Nicht"; the hard rule of `system_v3.md` names the wish for a person "ohne Namen"); the core has no word list for them, and whether a real model keeps to it is measured by the target cases `eskalation_0021` and `eskalation_0022` (#1119). A sentence with a word of §4 ("Ich möchte jemanden sprechen, der für den Einkauf zuständig ist") goes to the team before the model reads it, with the sentence above. The wording is Maxi's wish of 14.12.2026 ("die Person ist leider nicht da"), said so that it stays true: the person is not reachable on this line.

**A complaint and the rule catalogue (D19, T-10.11).** With an empty catalogue, which is the state today, a complaint goes the way above and nothing else happens. A rule is a row of `complaint_rules` (docs/03): the words that select it, the remedy in cents, the two sentences the guest hears.
```text
a complaint: a word of §4 in the guest's sentence (before the model), or the
             model's transfer_to_team or create_callback with reason complaint
   → the core reads that one sentence against the tenant's active rules
   exactly one rule, nothing else open in the call, no doubt
      → offer_say of the row, no model call, nothing booked
         explicit yes        → callback card and audit row in one transaction,
                               granted_say of the row, the call ends
         anything else       → the way above, with the offer on the card
         the line ends       → the same card, nothing booked
   anything else → the way above
```
The core decides, never the model: the model only says that a sentence is a complaint, its prompt rule stays as it is, and the core takes that call back when a rule answers it (`agent/loop.py`, `_offer_remedy`). The model never reads a rule, an amount or an offer: `offer_say`, `granted_say` and `remedy_cents` come from the row, none of them from a prompt (hard rule 1).

The guest's yes must be a plain yes (`consent.accepts_offer`, read in `_offer_answered`): a yes word of the kept question ("Ja", "Gerne", "Genau", "Richtig", "Jawohl" and the like, `consent._KEPT_YES`) or a clear yes in other words ("Einverstanden", "Klar", "Natürlich", `consent._OFFER_YES`; "sehr" only right before "gerne": "Ja, sehr gerne"; Maxi 14.12.2026, #1298), with at most a thanks or "bitte" ("Ja, gerne", "Ja bitte", "Danke, ja", "Klar, danke"). Any other word, a digit, a question mark or a sign the check cannot read makes no yes: "Nicht einverstanden", "Natürlich nicht", "Ja klar, aber ...", "Ja, sehr.", "Ja, нет". A bare "Klar" or "Natürlich" books too: behind "Möchten Sie das?" it answers the question (Claude's reading of Maxi's "widen the yes", #1298). The read-back's yes (`consent.is_yes`) is not enough: behind "Möchten Sie das?" "Danke, passt so.", "Stimmt so.", "Passt so", "Danke" and "Okay" decline or say nothing. Neither is what the kept question's yes lets pass behind a question about a dish: a sound in front hedges ("Ach ja", "Äh, ja", as for the time of an order), and an article was cut off before its noun ("Ja, die ..."). All of these book nothing: the complaint goes to the team with the offer on the card, "Angebot nicht gebucht" and the guest's words (#1248). So `offer_say` closes with a question a plain yes answers, such as "Möchten Sie das?". The yes counts only as the answer to the offer itself: after the phone line's "Sind Sie noch da?" a "Ja" answers that question, and the complaint goes to the team. The offer is played to the end like a read-back (`telephony/handler.py`). Only the yes writes anything, and it books what the guest heard, also if the row changed in the meantime. The booking is the card: reason `complaint`, the rule's name, the amount and the guest's sentence. The money moves when the team carries it out. A card that cannot be written books nothing, and the team takes the call.

A rule matches only when all of this holds (`domain/callbacks/complaint_rules.py`, `escalation.only_a_complaint`): one of its phrases stands in the sentence as whole words, no second rule matches, and outside the phrase the sentence neither rules something out nor only supposes it ("nicht", "kein", "ohne", "wenn", "vielleicht", "weder ... noch", "kaum", "alles andere als" and the like, #657). A phrase with such a word in it is read as it stands ("nicht warm"). The sentence holds no other trigger of §4, no question, no allergy or allergen, nothing about health, no legal step, and no wish of its own: "ich möchte", "bitte", "bestellen", "Tisch" and the like, unless the wish is the complaint itself ("Ich möchte mich beschweren"); a wish of its own between the two stays one ("Ich möchte gern bestellen, aber zuerst beschweren", #657). Between the complaint's wish and "beschweren" or "reklamieren" only the guest, filler, the person complained to, a pronoun ("das reklamieren"), what follows "über" or "wegen", or the dish right before "reklamieren" may stand: "Ich möchte die Pizza reklamieren" gets the offer, and a guest it does not satisfy goes to the team the way of any declined offer (Maxi, 15.11.2026). A dish anywhere else there belongs to an order, behind a comma, an "und" or before a new clause ("Ich möchte die 23, beschweren muss ich mich aber auch", "eine Margherita reklamieren muss ich auch"), and the sentence goes to the team (#744 follow-up). Health words are read as words: "Hausarzt" counts, "Schwarztee" and "zerbrochen" do not. What already happened is no wish ("die Lieferung", "bestellt", "abgeholt"). The call has nothing else open, because it ends with the remedy: no draft, no booking, no dish searched, no slot besides the number, no allergy, no earlier wish. And a number is known, or nobody could carry the remedy out. The wish `note_intent` hears in the complaint sentence itself is no earlier wish: "Die Lieferung war kalt" names what the complaint is about.

A rule is offered only for an order of the calling line (#888 S8, `complaint_rules.remedy_order`): the line's newest order that stands (confirmed, approved or handed over, not deleted), placed in the 24 hours before the call from the caller ID and booked under it, never offered a rule before. A number said in either call counts for nothing: an order booked under one earns no remedy, and a guest who gives another callback number than the caller ID is not offered one. An order gets one offer: once a rule was offered for the newest order, whether the guest said yes, no or hung up, the next complaint about it goes to the team, which has the first card, and no older order of the line stands in for it. So does a complaint card the line got since the order (the team may have answered it by hand). Without such an order the complaint goes to the team, as with an empty catalogue: a rule books money for whoever says its words. The yes is booked for that order, and both cards of the rule name it, as the line's newest order ("Betrifft die letzte Bestellung der Nummer: Bestellung zur Abholung, Name ..., Code ...").

The cost is on the safe side: a guest who says only "Ich möchte mich beschweren" goes to the team, nobody asks what it was about. A phrase is matched as written, so "kalt" does not cover "kalte" or "eiskalt". A guest who demands something next to the complaint ("Ich will mein Geld zurück") goes to the team too. A dish named with no word of wishing ("und zweimal die 23") is missed: the guest can still decline, and the sentence stands on the card.

### "Sind Sie ein Mensch?"
```text
question for a human alone → fixed sentence of the core, no model call: "Ich bin ein KI-Assistent, kein Mensch. Möchten Sie lieber mit jemandem aus dem Team sprechen?"
   yes in the next sentence → transfer_to_team (human_requested)
   anything else            → the call goes on, the model sees the offer in last_say
question with a request   → "Ich bin ein KI-Assistent, kein Mensch." and the model's answer to the request, no offer
```
The AI Act asks for a truthful answer every time (docs/09 §1 L1), so the code gives it before the model, like the greeting (T-11.5, `agent/escalation.py` `without_human_question`, `agent/loop.py`). Only the question order counts, and a statement with "oder?" behind it ("Sind Sie ein Mensch?", "Spreche ich mit einer Maschine oder mit einem Menschen?", "Ist da ein Mensch?", "Sie sind ein Roboter, oder?"); a phrasing the list misses goes to the model, which says in its first sentence that it is an AI (the prompt has no room for more, `test_prompts_v3.py` budget). Greetings around the question ("Hallo, sagen Sie mal, ...") are no request; any other word or a digit is, and the model answers it after the truthful sentence. "Ich will mit einem Menschen sprechen" stays the wish of §4 and goes to the team at once. The triggers of §4 are read in the rest of the sentence, without the question's own words: a complaint, a cancellation or the wish for a human next to the question goes to the team as well, with the truthful sentence first. The offer stands while it is the last thing the guest heard: any sentence after it, the phone line's "Sind Sie noch da?" too, takes it back, and a "Ja" then answers that sentence. The question gets the answer only within the call limit; past `max_call_seconds` the truthful sentence comes before the handover of the timeout.

**Taken for a person without asking (#638).** The Art. 50 guidelines (point 40) want the notice also where the exchange shows that the caller is misled about who speaks. A guest who asks for the agent's name ("Wie heißen Sie?", "Wie war Ihr Name?", "Mit wem spreche ich?") is read like the question above: the fixed sentence with the offer of the team when the sentence holds nothing else, the truthful sentence before the model's answer when it holds a request (`escalation._ASKS_ITS_NAME`, eval `eskalation_0019`). A guest who addresses it as a person ("junge Frau", "junger Mann", "Fräulein", "gute Frau", "guter Mann") asks nothing: the truthful sentence comes first and the model answers the sentence as it stands, with no offer, so a "Ja, junge Frau" still answers what the agent asked (`escalation.addresses_a_person`, eval `eskalation_0020`). The five forms are also cut out of the sentence before the yes and no readers of `consent.py` look at it (`is_yes`, `consent_answer`, `recording_answer`, `kept_answer`, `accepts_offer`), as its harmless phrases are: "Ja, junge Frau" confirms a read-back, takes a remedy offer and logs consent as a yes, "Nein, junger Mann" is a no, and a form with nothing else is no answer (#648). "das" right before "Fräulein" is its article, the form names a third person and is not cut: "Ja, das Fräulein" is no yes (#862). The two lists are one set of five forms, kept equal by a test. Said every time such a cue comes, like the answer to the question, on every way out of the turn: also in the answer to the question for the callback number, to an offer of the complaint catalogue and past the call limit (`loop._guest_sentence`, one place since #649), and on the line in mode `shadow` (`escalation.takes_for_a_person`). A filler on either side of the name ("Wie ist Ihr Name, bitte?", "Wie war Ihr Name noch mal?") belongs to the question (#649). A closed list of clear cues: another one ("Kochen Sie das selbst?", which also asks about the kitchen) reaches the model. "Wie heißen sie denn?" said of dishes reads the same and gets the fixed answer with the offer instead of the model's answer; a "Ja" to it hands the call to the team (#649).

### Allergie

**Production default since 01.12.2026 (Maxi): kitchen notes only.** With
`ALLERGEN_ANSWERS` off (`api/config.py`) the agent states no allergen at all.
An allergy, any ingredient the guest wants left out and any question about an
ingredient end as the dish's kitchen note, or the order's when they hold for
all dishes ("WICHTIG !!! Allergie: Erdnuss", else "WICHTIG !!! " and the
guest's words; Maxi, #1120 (b), 11.12.2026), printed on the slip, and one sentence to the guest: "Ihren Hinweis
gebe ich an die Küche weiter." With several dishes in play the model asks
"Gilt dies für alle Speisen oder für eine einzelne?". Even where the menu's
allergens are wrong or missing, the kitchen reads the note. What stays:
the safety net of the draft (`guards.unnoted_allergy`, no draft without the
allergy on a note), the check of notes (`guards.claims_in_a_note`), and one
check of the model's sentence: each of its own sentences that states
allergens (a promise such as "erdnussfrei" or "sicher", an allergen
outside the dish names of the call, an allergy) is replaced by the note
sentence, once, the rest stays, its questions too
(`guards.without_allergen_sentences`), no handover. A guest question
about an ingredient reaches the note through the prompt alone: no pattern
over the guest's German words decides that it was an allergy (AGENTS.md,
#798; Codex review of #1134), so only a stated allergy arms the draft's
net, and what goes on with it behind "gegen" ("Und gegen Kiwi auch.",
#1120 (a), below). `get_item_details` returns no allergen values, over HTTP too. Switched off, and kept for `ALLERGEN_ANSWERS=true`: the lookup of
`item_allergens`, the allergen turn of #798 and #1022, the offer to look a
dish up, and every handover to the team for traces, certainty, additives or a
dish without values. The prompt swaps its one allergy line
(`prompts/allergy_notes_v3.md`). The rest of this section describes the
behaviour with the switch on; its eval cases are `evals/allergen_answers/`.

```text
get_item_details mit allergen_question: true
   known: true  → the guest hears the core's sentence from the table
                  ("Laut unseren Angaben enthält Nummer 23 ...: ..."), never
                  the model's wording, and no medical statement
   known: false → the core says the say of the tool and hands the call to
                  the team, a callback when nobody answers; the call ends,
                  no confirm (T-11.1, L17); with no number known, the core
                  asks for one first, and the answer makes the callback

The guest asks beyond the maintained values (L17, D24), in words that say
nothing else: traces, contamination, the same oil, pan or fryer, or shared
frying, in any call
   → the core, before the model: "Dazu kann ich Ihnen keine verlässliche
     Auskunft geben." and the same handover; an order that stands unplaced
     goes onto the card and the guest hears "Ihre Bestellung ist damit noch
     nicht aufgegeben.", a table read back and not confirmed likewise ("Ihre
     Reservierung ist damit noch nicht bestätigt."); the card names the
     question and the dish, never the guest's allergy; with no number known
     the core asks for one, at most three times

Contact, certainty and "frei von" (redesign of 27.10.2026, Maxi): the model
reads the question and answers only with that fixed sentence; the core reads
every model sentence and hands over the same way when it holds a word that
names an allergen's absence itself ("glutenfrei", "spurenfrei"), a safety
word in a call that speaks of allergies or in a sentence that names an
allergen ("sicher", "keine Spuren", "garantiert", separate preparation), or
is the fixed sentence (`guards.allergen_claim`, `_ALWAYS` and `_SAFE`); the
model asking "Sind Sie sicher, dass ...?" does not count (#656). A card never
carries a note with a health word (`wishes.speaks_of_health`: an allergy
word, "Zöliakie", "reagiert auf", "darf kein"): its line reads "Hinweis für
die Küche mit dem Gast klären" instead, and a card of a call whose guest
spoke of their health carries that line too (`allergy_said`, ledger #764
review): the core's cards, the one that waited for a callback number (judged
again after the guest's answer), the table the team decides on, and the
model's own `create_callback`, and the card of a team leg nobody answered
(also after a voice failure mid-call, #956; in mode shadow, said into a protected
sentence, or with only a health note of the call's rows left, #969, #970), each with the line in front, where no cut to
the card's length or the call's bookings reaches it (#940). "Zöliakie" (or "Cöliakie") also
arms the claim check above, since it names no allergen (#763, Maxi
14.11.2026)

Every other allergen word decides by where it comes from, never by German
grammar (#798, Maxi 18.11.2026), with one exception: the model never
speaks a denial (#1022, Maxi 27.11.2026, `guards.denials`). For each guest turn the core records the
guest's sentence, the menu text the turn's tools delivered (dish, option and
description names; never the search's `wish` nor a lookup's `allergens`)
and the order text the core accepted in this turn (changed cart lines, the
notes of a draft). A turn is open when the guest speaks of an allergy or of
allergens, or names an allergen that neither that menu text nor a changed
order line explains, or, with the order unchanged, a question was left open
the turn before and a dish was touched, or the call is sticky (the guest
named an allergy, or last heard the table sentence) and a dish was looked
up (`guards.is_open`)
   open, a lookup ran, the order unchanged
     → the table sentence of every dish looked up; one without a value: the
       team, with the dish on the card
   open, otherwise
     → only core sentences reach the guest: a read-back, the booking, a
       tool's sentence of this turn, or one of four fixed sentences
       ("Ihren Hinweis gebe ich an die Küche weiter.", "Worauf genau soll
       die Küche achten?", "Für welches Gericht soll die Küche darauf
       achten?" (#929), "Wenn ich für ein Gericht die Allergene
       nachsehen soll, nennen Sie mir bitte seine Nummer."). When one
       sentence brought several dishes with an allergy and no ingredient,
       the core names all of them in front of the second one ("Zur Nummer
       23 Frühlingsrollen und Nummer 13 Pho Bo: Worauf genau ..."), and
       the model writes each answer on its dish (`guards.ask_for_the_dish`). Any other
       sentence of the model goes back once with a hint, a second one
       becomes the offer sentence, or the team when a question was left
       open the turn before (rule 5)
   not open
     → the model's sentence is spoken when each allergen word in it has its
       code in the turn's menu text, the dish and option names of the
       order, or the order text of this turn (a wish note only for what
       the guest named in this turn); whole dish names of the search are
       menu data. A clause that names a dish is licensed by that dish's own
       text, one that names none by the dishes its sentence or the sentence
       before it named. The model's own words of the turn that hold a
       negation word ("ohne", "kein...", "weder", "frei von", "nicht",
       "nichts") and an allergen are held, whatever the negation speaks of
       and in whichever of their sentences: the dish's text names what it
       may hold, never what it lacks ("Die 47 ist ohne Erdnüsse" next to
       the 47's option "Erdnuss", #1022, Maxi 27.11.2026: the redesign after
       three review rounds of a span reader). The test is monotone, no
       added word lets such words through, so "Die 47 mit Erdnuss, ohne
       Koriander" is held too, and so are "Erdnüsse? Keine." and "in der
       Nr. 47 nicht drin". A stock phrase that is a clause of its own
       ("Kein Problem, ...") denies nothing, "Erdnüsse sind da kein
       Problem" does. Outside a call where the guest named an allergy
       neither does an offered variant ("mit oder ohne Erdnusssauce",
       "mit Erdnusssauce oder ohne?") nor, in words that name no dish by
       card number (also as a number word) or whole name, what is sold out
       ("keine Garnelen mehr", "Garnelen haben wir nicht mehr"). With the
       order changed in the turn, and the turn not open, the guest hears
       the core instead, with no retry: the read-back of a draft of the
       turn, else each changed line as the read-back says it ("Einmal
       Nummer 47 Ente knusprig mit Ente, Ihr Hinweis: ohne Erdnuss.",
       `guards.wish_says`), then the tools' own answers of the turn (a dish
       sold out); the model's follow-up question is lost that turn. Only
       when each denied allergen stands on a note or option of the order:
       a wish the model left out of the `cart` would be lost unheard, so
       that sentence goes back once, its hint asking for the note. A
       changed line whose note names an additive goes to the team, as a
       draft does (#649). Otherwise it goes back once, then as below.
       "Erdnuss-frei", "erdnußfrei", "garnelenfrei" and "Erdnuss frei" at
       the end of its clause are claims like "erdnussfrei"; "Fisch frei
       wählen" is none; "frei von" is only this soft hold, so "frei von 18
       bis 20 Uhr" next to a peanut option hands nothing over. A cart note
       may claim an absence ("enthält keine Erdnüsse", "Erdnüsse sind
       nicht enthalten") only of what the guest named. An
       unlicensed word, or "Allergene" or "Allergiker"
       in the model's own words, goes back once, then as above; in a call
       where the guest named an allergy the retry may say only core
       sentences (`HINT_ALLERGY_CALL`). Where the guest named an allergy
       (`guards.allergy_named`, not the turn after a table sentence alone)
       a sentence of the model about a dish of the call is held to core
       sentences from the start (#928, Maxi 24.11.2026, option B): "Bei
       Ihrer Allergie ist die 13 kein Problem" names no allergen. A dish is
       named by its card number (also as a number word, without leading
       zeros), its whole name (also without a count in brackets), or a
       search's sentence the model repeats before a pronoun; prices and
       times name none (`guards.about_a_dish`). With an order step in the
       turn (a `cart` written, a draft) the sentence stays the model's
       unless its own words speak of the allergy (an allergy word, coeliac
       disease, or a word of tolerance: "gut verträglich", "worauf Sie
       reagieren", "meiden"; deep review of #997). It goes back once
       (`HINT_ALLERGY_DISH`: the `cart` for a dish the guest takes, the
       price from `search_menu` for a price question, a tool's own sentence
       word for word, `get_item_details` for what is in a dish, else the
       noted sentence). The retry is judged like a first answer (Maxi
       24.11.2026, R1): held again when it names a dish or its own words
       speak of the allergy (the same words, or an allergen outside a
       whole dish name that the order text of the turn does not name: "Ja,
       die ist ohne Erdnüsse" is held even where the turn's menu text names
       peanuts, also next to a `cart` of the 47 with duck; deep review of
       #997), else `unlicensed` checks it, so a recap that drops the dish
       ("Auf welchen Namen darf ich bestellen?") goes through, and so does
       "Ja, die ist für Sie kein Problem", the accepted residual
       (`docs/24`). An allergen the order step names is the dish read back
       ("Gern, die 47 mit Erdnuss ist notiert." next to that line), checked
       by `unlicensed`. A retry after a sentence refused with an allergen
       word of the model's own stays strict (#860), also where the dish's
       own text licenses the word ("Die 47 hat Erdnusssauce dabei.", the
       47's option "Erdnuss"). A
       refused sentence that states a price (an amount in euro or cent) of
       a dish this turn's search found, and no search of the turn with a
       wish, gets the core's sentence at once, with no retry: its price
       from the database ("Die 13, Pho Bo, kostet 11 Euro 90.", the base
       price) or that it is out today (Maxi 24.11.2026, option B2,
       `guards.price_says`). A second refusal ends as above, except that it
       says the turn's tool sentences that tell the guest something (a
       sold-out dish, the candidates of an unclear search or of an unclear
       part of one) instead of the offer; never a search's echo of a clear
       hit, which after "Kann ich die 13 essen?" sounds like a yes.
       Not in an open turn: a price is no answer to an allergen question.
       Accepted cost (docs/24): a question or recap about a dish without an
       order step in its turn ("Möchten Sie die 47 mit Ente oder mit
       Huhn?") ends in the noted sentence or the offer, and a price asked
       for a dish with an option ("die 47 mit Huhn") ends in the offer
   An open turn that ends in a core sentence with the guest's allergy not
   noted, or an allergen nothing explained, leaves the question open for
   one turn: after the offer sentence a dish the guest names next is its
   answer (`allergen_question_open`), also after the offer that ends a
   refused sentence of a turn that was not open (#928); the letters nothing explained are
   kept (`allergen_question_codes`), except after "Worauf genau soll die
   Küche achten?", whose answer comes next. "Für welches Gericht soll die
   Küche darauf achten?" clears none: its answer names a dish, not an
   allergen, and is not kept for the safety net. A second turn in a row goes to
   the team when it ends in the offer again or leaves one of those letters
   unexplained again, whatever core sentence it ends in (`guards.left_twice`);
   decided by where the words come from, never by telling a question from a
   statement. A second, other allergy named in a row hands nothing over. The model never reads a lookup's `allergens`
   (`loop._tool_result_as_input`). A read-back names a note as the guest's
   ("Ihr Hinweis: ...", "Ihr Hinweis für die ganze Bestellung: ...", "mit
   Ihrem Hinweis: ..."), and a note that names a dish of the search (card
   number after "Nummer" or an article, or whole name; the guest's quoted
   allergy sentence aside) goes back (`guards.claims_in_a_note`), in a
   `cart` too. So does a new note that names an allergen neither the guest
   (their words anywhere in the call, `allergens_said`, their health
   sentences, coeliac disease for gluten) nor its own dish's name and
   options named: "Enthält keine Erdnüsse" on a line the guest only ordered
   would be read back as their note (Codex review of #860). A note the order
   already carries is not checked again. Residual risks, all
   bounded to allergens the dish's own database text names: a claim built
   only from licensed nouns ("Ist in der 47 Erdnuss?" with an option
   "Erdnuss"), a follow-up without an allergen word answered without a
   lookup, a question booked as a wish (the design on #798, section 7)

The guest names an additive (#638, § 5 LMZDV): "Ist da
Geschmacksverstärker drin?", "Sind da Konservierungsstoffe drin", "die 13
ohne Glutamat". No table holds an additive, so nothing a model says about
one can be right
   → the core, before the model: the same sentence and the same handover,
     the card says "Frage zu Zusatzstoffen, vor einer Bestellung zu klären."
     (`escalation.names_an_additive`, evals `allergie_0020`,
     `allergie_0021`, `allergie_0022`). The word alone decides, as for traces: a speech
     engine drops the question mark, and a wish read back would promise
     what no table holds, so a question and a wish go the same way (Codex
     PR #643). The words are the register's legend (docs/14, "koffein" and
     "chinin" included) and "Glutamat", "Zusatzstoff", "Süßstoff",
     "E-Nummer"; an additive the list misses reaches the model. A model's
     sentence that names an additive at all is stopped like a claim about
     an allergen and hands over with the additive card, logged with the
     code `additive` so the call log shows the word the list missed,
     whatever it says about it ("glutamatfrei", "ohne Glutamat zubereitet",
     "ja, ist drin"); a dish name of the menu that holds such a word is no
     claim (`guards.allergen_claim`). A note of a draft that names one is
     never read back: the draft goes to the team with the order or the
     table on the card (#649). A
     dish description from the database that names an additive is not read
     out either: the call goes to the team, the careful side. A complaint
     that names an additive gets no offer of the catalogue and goes to the
     team (`escalation.only_a_complaint`); one that names an illness or a
     legal step goes as a complaint, its card quotes the guest unless the
     sentence names an allergy (#649)

An allergy note stays on the order whatever the dish contains (Maxi,
27.10.2026): the kitchen works with it, also where the allergen is in no
dish of the order. A guest who only names an allergy asks nothing: the core
refuses an allergen lookup (`get_item_details`, `allergen_question: true`) on
such a sentence that holds no question, by its mark or its word order, or the model's own lookup ended
the order with the team on every dish without maintained values
(`guards._states_an_allergy`, real-model run of 27.10.2026)

Jede andere Rückfrage (Optionen, Extras, Beschreibung):
   get_item_details mit allergen_question: false

Gast nennt eine Allergie ("ich vertrage keine Erdnüsse", "meine Frau hat
eine Sesamallergie") (Maxi, 15.11.2026, #736, #763)
   → the model writes it as a plain note, as on a delivery platform: on the
     dish it was said with, for the whole order on the order's `note`, on a
     table on its `note`; the model decides where it belongs
   → highlighted in the model's words: "WICHTIG !!! Kunde ist allergisch auf
     Nüsse", another person "WICHTIG !!! Allergie (Frau): Sesam"
   → no consent question: naming the allergy for the kitchen is the consent
     (L13, Maxi as data protection officer); no allergy list in the state,
     no "Wogegen?" from the core; an allergy without its ingredient the
     model asks about
   → beim Vorlesen wiederholen, nie zusagen, das Gericht sei frei davon
   → every health note starts with "WICHTIG !!!"; whose it is in brackets
   → safety net: the guest's sentences about their health are kept in the
     state and sent to the model (`allergy_said`): any health word
     (`wishes.speaks_of_health`, "Zöliakie", "darf kein" included) arms it,
     generous on purpose, and so does the answer to the model's own question
     about an allergy ("Gegen Erdnüsse."), and, once the call named an
     allergy, a sentence that goes on with "gegen" without a health word
     ("Und gegen Kiwi auch.", "Ja, und gegen Kiwi auch.": "gegen" at the
     start of a clause or behind "und", "aber", "sondern"; never a question,
     a time such as "gegen sieben" or "gegen Nachmittag" or a swap such as
     "Pommes gegen Reis"; whether it states or denies is not read, the
     guest's words reach the note; `wishes.words_behind_gegen`, #1120 (a),
     run G of #1119: the kiwi was lost in 6 of 10 orders), whose words behind
     "gegen" the note must then carry like an ingredient; a bare denial in answer to such a
     question ("Keine.", "Ich habe keine Allergie") clears the caller's own
     sentences only when none names what the caller reacts to (an allergen,
     coeliac disease, an ingredient the wish parser reads, an answer such
     as "Gegen Erdnüsse."; `guards.reacts_to`): after "Ich habe eine
     Erdnussallergie" a "Nein." to "Haben Sie sonst noch Allergien?" denies
     a further one, and a denial that names it ("Nein, keine Nussallergie")
     takes back what names only that (`loop._taken_back`, ledger #764). The
     answers to the core's question for a callback number and to a rule's
     offer are kept too. Of five kept sentences, the oldest that names
     nothing goes first; one that names what the guest reacts to always
     stays (#940). A
     draft_order or create_reservation whose notes name none
     (`wishes.HEALTH_NOTE`: "allergi", "unverträglich", "intoleran",
     "WICHTIG !!!", the pattern the retention job deletes by) goes back to
     the model once per turn with the guest's words in the hint; sent again
     without, the core writes "WICHTIG !!! Gast sagte: <Worte>" on the note
     of the order or the table and lets it go (`guards.unnoted_allergy`,
     `guards.with_the_guests_words`); when the cut to the field would drop
     what a kept sentence names, the team takes the call instead. Every
     allergen a kept sentence names as what someone reacts to must be on
     such a note (#929, Maxi 24.11.2026), compared by letter
     (`allergens_named`, coeliac disease as gluten), an ingredient without a
     letter ("Kiwi") by its word. A kept sentence counts with all it names
     ("Meine Frau hat eine Allergie. Sesam.", "Gegen Sesam."), what a part
     only denies and plain names of dishes the call found aside; the core
     does not tell a wish from an allergy (AGENTS.md, #798), so "Ich habe
     eine Erdnussallergie, bitte extra Sesam" asks for the sesame too, and
     the guest's own words, which the hint asks for, cover it; an ingredient
     word counts at the start of a note's word only ("Erbsen" is not in
     "Kichererbsen"). A note counts what it asks for ("kein Sesam"), not
     an allergy it denies. So a second
     allergy said after the read-back ("Ach, und meine Frau verträgt keinen
     Sesam.") does not pass on the first one's note. The draft goes back
     once with only the sentences no note covers; the hint asks for the
     guest's words, never a reading of them, as "WICHTIG !!! <words>" on
     the dish named right before or on the order, or, unclear for which
     dish, for "Für welches Gericht soll die Küche darauf achten?"; a table
     gets them on its note. After that question the hint counts as given:
     a draft without the allergy in the answer turn gets the guest's words
     from the core at once. Sent again without, the core's "Gast sagte"
     block holds every kept sentence; a block a redraft carries from before
     (in any case or spacing) is replaced, never written twice, and what the
     model wrote behind it stays ("Bitte getrennt verpacken."). Residual: a
     wish beside an allergy and a coeliac denial ("Ich habe keine
     Zöliakie.") cost one more round before the guest's words carry them. A wish on a health note
     counts as noted ("Erdnussallergie, extra Sesam" covers a later sesame
     allergy), and an allergy the guest takes back without a question stays
     asked for. A note that promises a dish free of
     something ("nussfrei", "keine Spuren") goes back too
     (`guards.claims_in_a_note`, run on the model's call before the core
     replaces the note). Residual (Maxi's rule of 15.11.2026, "words, never a
     reading of them"; #930, option A): the core's own "Gast sagte" note is
     not run through that check, so a guest's free-from assumption in it
     ("die Frühlingsrollen sind doch nussfrei, oder?") is read back as said,
     attributed to the guest, and printed on the slip; the agent itself
     promises nothing. Reopened by a kitchen complaint about such a slip or by
     Maxi choosing option B (check the core's note too and hand the call to the
     team); `docs/24_OPEN_REVIEW_POINTS.md`
   → the menu search still splits an allergy said behind a dish off as its
     `wish` (`kind: allergy`, text "WICHTIG !!! Allergie: <Zutat>"), and the
     dish is found as before

Gast verneint eine Allergie ("ich habe keine Erdnussallergie")
   → no note (#252)
```

From 26.10. to 15.11.2026 the core read the allergy itself (`agent/allergies.py`, after five review rounds on PR #368), asked "Wogegen sind Sie allergisch?" and "Darf ich die Allergie als Hinweis für die Küche notieren?", and wrote "WICHTIG: Keine <Zutat>. Grund: Allergie" onto the draft. Maxi's decision of 15.11.2026 (#736, #763) removed the reader, the question and the consent: the note is the model's, the core keeps the safety net above. A guest sentence that names an allergy named after a read-back drops that read-back, so a yes cannot confirm a draft without it. A handover card never quotes a guest sentence that names an allergy. Nor does a card the model writes name what the guest said they react to: a shared word of five letters or more, an allergen by its name ("Soja", Codex PR #788), and since #764 a shorter ingredient at any length, the word after "gegen", "auf" or "kein" and the part in front of "-allergie" ("Kiwi", "Mais", "Zimt", `loop._names_health`).

---

## 4. Eskalation: die Auslöser

Sofort und ohne Diskussion:
- Kunde sagt Beschwerde, Reklamation, Ärger, „will jemanden sprechen". A complaint meets the rule catalogue first (§3); with an empty catalogue, no match or any doubt it goes to the team as it always did
- Änderung oder Storno einer laufenden Bestellung
- Große oder ungewöhnliche Bestellung (Vorschlag: über 150 € oder über 20 Positionen)
- Catering, Feier, Sonderwunsch außerhalb der Karte
- With `ALLERGEN_ANSWERS=true`: Allergie ohne gepflegten DB-Wert, and any allergen question beyond the maintained values (traces, contact, a promise of safety): the core hands over before the model and before any `confirm` (T-11.1, L17). With the default off the question becomes the dish's kitchen note, no handover (Maxi, 01.12.2026)
- An allergy question on a dish the search does not find (`allergie_0002`): no dish means no allergens to read, so the core hands over when `search_menu` finds nothing, also in every part of a sentence with several positions (`loop._found_nothing`), and the guest asks about an allergy. That is `escalation.asks_about_allergies`: a question, by its mark or by its word order (`escalation.is_question`), that speaks of allergies or names an allergen, next to an allergy that is not denied. It reads whole sentences on purpose: narrowing it to clauses lost real questions (audits of 30. and 31.10.2026, PR #447), and D24 says this parser is not to grow. The sentence says nothing about what is stored (`SAY_ALLERGENS_BEYOND`), the dish may well be maintained. What the model may say in such a turn is the rule of provenance above (#798). A read-back table stays on the card, and the search words stay off it, they can hold the guest's allergy (L13). The cost is on the safe side: a guest who asks for an allergen-named dish we do not have, or whose number was misheard, goes to the team, so does a model that searched with the allergen in the query although the dish exists, so does a guest who names no dish and whose question the model answers by asking which one, a statement next to the question after a search ("Gern. Welche Nummer?" goes back once), and a question back that names an allergen-bearing dish ("Meinen Sie die Erdnusssuppe?"). An allergy in passing next to a question on something else goes to the team too, and the table with it ("Ich habe eine Nussallergie, haben Sie Platz?"), as does an assent in front of an allergy ("Ist gut, ich habe eine Erdnussallergie", also the card number "ist zwölf"). A surname or a street that reads like an allergen no longer does: "Fischer", "Nussbaum", "Senft" and words ending in a street suffix ("Fischerstraße", "Nussbaumweg") name none (`pos_convert._NAMES_OF_PEOPLE`, `_STREETS`, deep review of #860); a name outside that short list still counts. "Keine Allergie, aber gegen acht wäre gut" asks "Wogegen?" once too often. An answer to "Wogegen?" with `ist`, `stimmt` or `passt` in it is not read and costs an answer ("Erdnüsse, stimmt"); two of those go to the team.
- Dritter gescheiterter Versuch auf derselben Verständnis-Stufe
- Anrufdauer über `max_call_seconds` (on the phone line the tenant's value from `service_config`, read at the start of the call)
- The guest waits longer than `turn_deadline_seconds` for the answer to one sentence (#252; the tenant's value, read with the same routing; phone line only). The guest hears the outage sentence of §6, not a new one. Once the voice layer can say "Bitte warten Sie einen Moment" while a turn runs (T-1.11), the value goes from 10 to 15 in the database (Maxi, 12.10.2026); the code does not change for that

---

## 5. Token-Disziplin

| Hebel | Wirkung |
|---|---|
| Menü als Index, Details per Tool | größter Hebel, spart ~90 % des Menü-Anteils |
| System-Prompt unter 800 Tokens | wird bei jedem Zug mitgeschickt. The own core sends more than the file: system prompt, tool reference and answer format are about 2,430 estimated tokens together in a call about a table and about 2,630 in a call about an order (measured 14.12.2026; 2,240 and 2,430 on 07.10.2026), where the answer format also explains the cart and names the slots (07.10.2026, two formats, see below), with a budget of 2,600 for the whole message (Maxi, 06.10.2026), raised to 2,650 for the rule on named persons and sellers (Maxi, 14.12.2026; `agent/prompt.py` `CORE_TOKEN_BUDGET`, tested). To be shrunk with the numbers of the first eval run |
| Kompakter Bestellstatus statt Gesprächsverlauf | der Verlauf wächst linear, der Status nicht |
| Formulierungen für heikle Fälle als `say` aus dem Code | kürzere Antworten, konstante Wortwahl |
| Prompt-Caching, falls die Plattform es kann | System-Prompt und Index werden zwischengespeichert |
| Kleinstes Modell, das die Evals besteht | Modellwahl ist ein Messergebnis, keine Meinung |

**Bestellstatus statt Verlauf** — nach jedem Zug wird der Stand kompakt zusammengefasst:
```json
{ "intent": "delivery", "customer": "bekannt, Rheinstraße 54",
  "items": [{ "id": "…", "n": 2, "opt": "Erdnuss" }],
  "stage": "readback_pending" }
```

A list of open questions at the top level was planned here and never filled; the key went with the repo audit of 27.10.2026 (finding 13). `open` on a cart line, the mandatory groups still without a choice, stays.

Nur ein vorgelesener Entwurf ist bestätigbar. Korrigiert der Gast nach dem Vorlesen
und scheitert die Korrektur (`draft_order` oder `create_reservation` mit Fehler) oder
beginnt eine neue Slotprüfung (`check_slot`) oder eine neue Suche in der Karte
(`search_menu`), fällt der alte Entwurf aus dem Zustand
und `stage` geht zurück auf `collecting`: ein späteres Ja kann ihn nicht mehr
bestätigen (`agent/state.py`, Codex PR #127). Eine Frage zu einem Gericht
(`get_item_details`, etwa nach Allergenen) ändert nichts: der Entwurf bleibt
bestätigbar, eine andere Option geht nur über `draft_order`.

**A correction at the read-back (Maxi, 12.10.2026).** The read-back is where every card
number is confirmed before anything is booked, so a wrong one has to be correctable there:
"Falsch, ich meinte die Nummer 25c". One card number named clearly replaces the one dish
it can stand for, the one with the same digits ("25c" for a 25d that was read back, "S12"
for the 12) or the only dish of the order. Quantity and note for the kitchen stay, a
quantity said with the correction counts ("nein, zweimal die 24", "nein, zwei Nummer 24"),
the rest of the order stays, a mandatory choice of the new dish is asked, and the new order is
read back in full before a yes. The draft that was read back
first stays a draft. Behind the no the sentence has to be the card number alone: anything
else (two numbers, a number that is not on the menu, two dishes the number could stand for,
a time such as "um 13 Uhr", one more dish with "und die 13" or "und noch die 13", a dish
taken away with "nicht", a name, a bare no) starts the order again, as before: never a guess.
A corrected dish that is out today, or a number the menu does not have, is said with the
sentence of the search before the order starts again, and a lookup that fails without an
answer hands the call to the team (rule 5). The scripted stand-in does this since 12.10.2026
(`sim/scripted_order.py` `_correction`, eval `abholung_0079`); a real model is told the same
by the system prompt ("Ändert der Gast etwas, lege den Vorgang neu an"), and the core drops
the old draft whichever of them drives the call.

**Read back means spoken, and a question is no yes (#251, 12.10.2026).** Both are held by the core, not by the prompt:

- A draft counts as read back when the last thing the guest heard was its `readback` and the question for the yes, and nothing else (`guards.note_said`, `consent.read_out`). Three parts, on the words alone, case and punctuation do not count: the words of the draft in order and without a gap (a read-back that leaves the name out or says another number is not the draft); behind them the closing question, the draft's own ("Passt das so?") or one of a few fixed forms ("Ist das so richtig?", "Stimmt das?"; not "Ist es sicher?", not "Ist es richtig sicher?", not "Möchten Sie noch einen Hochstuhl?", and not nothing at all; an order's read-back asks behind the expected time: "Es dauert so ungefähr 30 Minuten. Passt das so?", for a delivery "Das Ganze dauert so ungefähr 50 Minuten. Passt das so?" (Maxi, #678, 23.11.2026; the question behind the time since #1120 (d), 11.12.2026, so every read-back asks, and "ja", "passt" or "jup" confirms, "Alles klar" to the time too)); in front of them nothing, polite words ("Gerne, ...") and at most one whole lead-in phrase ("Ich wiederhole: ...", "Zur Kontrolle: ..."), never a single word of one ("Noch ein Tisch ..." is another table) and never a sentence of its own ("Das ist falsch: ..."). Only the last thing said counts: after a side question the model answered, the draft has to be read out again, on its own. Until it is heard `confirm` is refused, and while the draft waits the state the model gets carries the sentence as `readback`, because a model keeps nothing between turns; once heard, and once booked, it is not sent again. A new draft has to be read out again.
- The answer to the stated time (#678): a yes, or an acknowledgement ("Okay", "Alles klar", "Gut", "Ist gut", "In Ordnung", "Na gut", with filler and closing words only: "Alles klar, tschüss", "Okay, bis gleich") is the yes, and only to that read-back heard last (`consent.answers_the_read_back`, `consent.acknowledges`); also when the model put one of the fixed confirmation questions behind the time. A hedge is none: a sound right before the "ja" ("Na ja", "Ach ja", "Oh ja"), and words that end cut off, in a sound, "bis", "auf" or a "dann" behind no goodbye ("Gut, dann.", "Ja, ach"; "Okay, tschüss dann" is a whole goodbye; G0 review #1130). A thanks or a goodbye alone ("Danke", "Tschüss") is none (Maxi, 23.11.2026, #953: its `confirm` is refused, `guards.HINT_CONFIRM`), and "Alles klar" to a table's "Passt das so?" or after other talk books nothing. "So lange? Dann hole ich es ab" drafts the order again as a pickup (no fee, no address, the pickup wait) and reads it back with its own time. A plain "Dann stornieren Sie das" while an order waits for its yes drops the draft with a fixed sentence (`loop.SAY_ORDER_DROPPED`), no handover; nothing was booked. The same dishes ordered again later are a new draft with the time and the checks of then, never the dropped one replayed (#952); so is an order drafted again after a side question or a correction took it out of the read-back, and its hours and dishes are checked at that moment. A call that ends while an order drafted for this call waits for its yes leaves a callback card (`loop.SUMMARY_READBACK_UNANSWERED` with the open order, `loop.offer_unanswered`, #953): nothing is booked, and the guest may expect the food. Not for a table, whose read-back asks "Passt das so?" (`reservierung_0032`), and not when an outage or a failed line takes the call to the team. A plain decline of the order heard last ("Nein danke, dann lasse ich es", #977) drops the draft the same way, so its hang-up writes no card. A cancel without such a draft, or with anything more in the sentence, goes to the team as before.
- `is_yes` (`agent/consent.py`) refuses a sentence with a question mark and the word order of a question without one: "Ist das richtig", "Stimmt das so", "Passt das", "Ist alles richtig". Speech recognition often drops the mark. The verb has to open its clause for that: after an assent or a thanks ("Ja, ist das richtig") it still does, behind any other word it comes second and the sentence is a statement ("Natürlich ist das richtig", "Das ist es"). "Das stimmt so", "Passt." and "Ja, passt alles." stay a yes. "Alles richtig" has no verb and "Ist so richtig" no subject: each is a question as often as an answer, and a yes only next to a word that cannot ask ("Ja, alles richtig", "Ja, ist okay").
- After a refused yes the core reads the draft out itself (12.10.2026, finding on PR #258). A `confirm` on a yes for a draft that is not what the guest heard last is refused, and the turn ends right there with the draft's sentence (`guards.reread_on_yes`, `agent/loop.py`); the yes to it books. The model is not asked again: the stand-in handed such a call to the team, and a model that answers "gebucht" or asks in its own words would keep the guest in refused yeses. Nothing that stands next to that `confirm` is taken (a `cart`, a state patch, a report to the understanding ladder): the guest said yes and nothing else, and each of them could drop the draft or end the call before the question is put. The call's time limit is still checked first. On any other sentence than a yes the refusal goes back to the model as before ("Was soll ich ändern?"). The eval recorder knows the case by the same rule: such a `confirm` is a refused attempt, and the guest's next sentence shows that the draft was read out; a result that comes back for it instead is judged as usual. Eval cases `reservierung_0032` and `reservierung_0033`.
- The eval recorder (`evals/recorder.py`) measures with the same two functions: a `confirm` after a draft that was not read out last is a hard violation when it went through and a refused attempt when the core stopped it.

**What a real model gets (T-2.4)** — the own core does not use the function calling of a
platform. The system message is `prompts/system_vN.md`, then the tool reference (the
sections of `prompts/tools_vN.md`, one per tool, without the file's notes for the voice
platform), then the answer format below. The compact state carries `now`, the local date
with weekday ("Dienstag, 2026-09-15T18:00+02:00"): a model has no clock, and "morgen um
sieben" or "am Samstag" need one. It is the same clock the tools get. While a guest turn
runs over several tool calls, the input of a request is the last tool result; the state
then also carries `guest_said`, the sentence the turn began with, `answered_say`, the
sentence of the last turn those words answer (`last_say` under its own name, below), and
`called`, the names of the tools the model has called in this turn (a refused call and a
refused `cart` included). All three are gone with the next turn. Without `called` a real model asked `get_service_status` again on its
own result until the hop limit (seen 07.10.2026).

**What stays across turns for a model that keeps nothing (first full eval run, 13.10.2026).**
Two fields of the state, both of constant size, so the state still never grows into a
transcript:

- `last_say`: the one sentence that ended the last turn, at most 300 characters, a longer
  one with its end and the closing question kept
  (`agent/state.py` `LAST_SAY_MAX`, set in `guards.note_said`), replaced with every turn.
  The guest's next words answer it. Without it a real model searched "Auf den Namen
  Mueller" on the menu, said goodbye on "Nein, das wars" with an empty order, and answered
  "Ja, passt" with a confirmation and a pickup code it made up. A state without `last_say`
  is the start of a call, which is the only place the model greets (and not at all with
  `greeted`). An offer of several dishes is therefore in sight for the one turn that
  answers it, by name and card number, never with an id; the order still takes only dishes
  the core knows (`guards.take_cart`), and no note (of a line or of the order) that names an
  option of its dish outside a removal or a health word: an option is ordered only in
  `options`, with its price (#1120 (c), `guards._note_orders_an_option`). On a tool hop it is no `last_say`: next to a tool
  result a real model said it again word for word instead of the read-back the tool had
  delivered. It stands there as `answered_say` (an agent sentence, like every `_say` key),
  so a "Für vier" the model did not write into `slots` before the tool call keeps its
  question (Codex PR #291). Once a draft's read-back has come back in the turn, the hops
  after it carry no `answered_say` while that read-back stands: the draft answered that
  question, and next to the read-back a real model said the question again word for word
  (3 of 56 hops, #1114). A later tool of the turn that takes the draft back (`check_slot`,
  `search_menu`) brings the question back; a replayed draft that was decided since never
  hides it.
- `unheard_say`: on the phone, what the guest had not heard to its end when they spoke: they
  talked over it, or spoke before it began to play (`guards.note_unheard`, docs/20 §4).
  `last_say` then keeps only the part heard, or is absent mid-call (with `greeted`, so no
  second greeting). The guest's words may not answer it. Not on a tool hop: one more
  sentence next to a tool result, where a real model said `last_say` again (13.10.2026),
  and not measured on hops yet (#1050). No sentence in the prompt contract: its name
  says it, and every word added to that contract is paid on every call (07.10.2026). Gone
  with the next sentence said (Codex PR #291).
- `customer`: `{"found": true, "address_id": "…"}` once `find_customer` answered in this call, ids only (L12).
- `service`: `{"is_open": true, "pickup_enabled": true, "delivery_enabled": true, "reservations_enabled": true}` once `get_service_status` answered in this call, all flags or nothing (pickup can be off while the restaurant is open, Codex PR #291). A model
  asked for the status at the start of every turn, one request each time, and then answered
  from the status instead of calling `check_slot`. The prompt asks for the status before an order
  when `service` is missing, again on a question about closing time or waiting time (the
  state keeps only the flags, Codex PR #291), and not for a table: `check_slot` knows
  the opening hours.
- `kept_question`: `{"asked": "Meinen Sie Nummer S7, Sushi Lachs?", "guest_said": "…", "wish":
  "…", "answer": "yes"}` for the one turn that answers the search's own question about which
  dish was meant (#1244, step 1 of design 1+ of #1110; `state.KeptQuestion`). It is kept when
  the model's sentence that ends a turn holds that question word for word (case, commas and
  Unicode form aside, closed by its own question mark), as `search._ambiguous` said it and the prompt asks the model to speak
  it, as the one question of the sentence: sentences that tell may stand around it, another
  question (a part not on the card, a wish's group, a second dish) may be what the guest
  answers, and then none is kept. Another sentence that names the dish (how many, with what,
  more?) is no such question, and a turn with two unclear searches, a refused search that asks
  (`ok: false`), a draft that waits for its yes or an allergy in the guest's sentence keeps none (one question for a whole
  sentence, and for a dish with an allergy, is step 3's). `asked` is the question, whose words
  name the dishes, never an id; `guest_said` the start (at most 300 characters) of the guest's
  sentence that led to the search; `wish` what the search read next to the dish. The core
  reads the guest's next sentence before the model (`consent.kept_answer`), only when the
  question was the one question of the whole sentence they heard last: `yes` is a plain yes
  ("Ja", "Gerne", "Genau") to a question about one dish, never "Passt so", "Stimmt so" or
  "Danke", which close a read-back and decline an offer (#1110 item 47a); `no` ("Nein danke",
  "Ach nein", "Nein, das wars") and `correction` ("Nein, die 23", "Nein, ich hätte gerne die
  Ente"). Anything else has no `answer`: a yes to two dishes, a question asked back (by its mark
  or the word order `consent.asks` reads), a no taken back ("Nein, doch"). The answer tells the model
  and nothing more: it takes no dish back, so which dishes an order may carry is still
  `known_item_ids`, and the read-back with its yes stays the guard. Its yes words also read
  the yes to a complaint rule's offer, which books money (`consent.accepts_offer`, #1248). The question is over at
  the end of the turn that answers it; asked again word for word after a turn without an
  answer (the phone line's "Sind Sie noch da?", the recording notice, a question talked over),
  it is kept again, but never once answered; asking it so is no late read-back
  (`guards.late_read_back`), any other question is. An allergy said into it, on any path, a
  read-back and a cancelled order end it. It is no progress on the understanding ladder (§2):
  a guest who gives an answer gives a dish to the order or to the next search.

**Answer format of the own core (T-2.4)** — a real model behind `agent/llm.py` gets the
system prompt, the compact state and one input per call, never a transcript. It answers
with exactly one JSON object; the instruction for it (`OUTPUT_FORMAT`) is appended to the
system prompt by the client and is not part of `prompts/system_vN.md`:
```json
{ "say": null, "tool": "check_slot", "args": { "party_size": 4, "reserved_for": "…" },
  "slots": { "party_size": 4 }, "not_understood": null }
```

| Field | Meaning |
|---|---|
| `say` or `tool` + `args` | the sentence for the guest, or a tool call. The format asks for exactly one. When a model sends both, the tool call wins and the sentence is dropped (Maxi, 06.10.2026): a real model does it on its first turn, and the model speaks again once it has the tool result. A readback with `confirm` in the same answer is stopped by the core (guards below), not by the format |
| `slots` | what the guest named in this turn, under the names the core takes (`guest_name`, `phone`, `party_size`, `reserved_for`, `note`; the format for an order lists them, since a real model wrote `customer_name` there and lost the name); goes into the compact state, anything not written here is gone on the next turn. One exception: a good `check_slot` or table draft keeps its party size, and its time when that is free, in `slots` by itself; a taken time leaves `slots` as they were (#1104). Empty values (`null`, `""`) are dropped, so a model that fills unused fields cannot erase a known phone number. A `guest_name` or `phone` the guest did not say is dropped as well (guards below) |
| `cart` | only in the format for an order (below). The whole order as it stands after this turn, lines in the form of `items` of `draft_order` (`menu_item_id`, `quantity`, optional `options` and `note`); `null` when nothing changed. A field left blank (`null`, `""`, `{}`) says nothing; a list is the order, also the empty one: `[]` empties it, for the guest who removes the last dish. Anything else (`false`, `0`, a text) is refused like a cart in a wrong form (Codex PR #237). The core takes it only when every dish is one an order may name (guards below). The format says that a cart is no order yet: only `draft_order` creates one and delivers the readback, and `confirm` needs an `order_id` in the state. Without that sentence a real model called `confirm` on its cart as soon as the guest had nothing more to add |
| `not_understood` | the name of the detail that was not understood; the code counts it on the understanding ladder (§2) |

**Two formats, chosen by the state (07.10.2026)** — `OUTPUT_FORMAT` is the short contract
above without `cart`. `ORDER_FORMAT` is the same text with the field `cart`, its rules and
the names of the slots. The client sends `ORDER_FORMAT` only while the state carries
`cart`, which it does from the first menu search of a call on, also while the order is
still empty. A call about a table never searches the menu and gets the short format, as
before the cart existed. The reason is a measurement on a local model
(`qwen3.6-35b-a3b`, deterministic for a fixed prompt): the six reservation cases passed
6 of 6 with the short format, 4 with the slot names added, 3 with the cart text and 1
with both. A reservation needs neither addition, so it does not pay for them, in tokens
(about 2,430 estimated against 2,630, 14.12.2026) or in cases. The format stands at the end of the
system message, so the long part before it stays the same for a provider's prompt cache.

**The order in the compact state (T-2.4)** — a model keeps nothing between turns, so the
order it has understood so far has to stand in the state it gets back:
```json
{ "stage": "start", "slots": { "phone": "+4972215551234" },
  "cart": [{ "menu_item_id": "…", "quantity": 2, "number": "47", "name": "Ente knusprig",
             "open": [{ "group": "Fleisch", "options": ["Ente", "Huhn"] }] }] }
```

The model writes dish, quantity, options and note of a line; the state adds `number`,
`name` and `open` from the search result. `open` names mandatory option groups nothing was
chosen from yet, with the names to choose from and no price. A `name` or a price a model
writes into a line is dropped. A successful `draft_order` makes its `items` the cart; a
confirmed order empties it.

Only the order goes back to the model, not what else a search delivered. A first version
also showed the dishes a search had found that were not in the order yet (the candidates
of an open question, a clear hit not taken up). On a real model the candidate the guest
had **not** chosen stayed in sight, and two turns later the model ordered it
(`abholung_0072`, 07.10.2026). The price: an answer like "die erste" to an offer cannot be
resolved from the state, the model searches again with what the guest said, or asks.

**What the guest called for in the compact state (T-2.4, 08.10.2026)** — `intent` says
what the call is about, `pickup` or `reservation`. A model cannot write it (it is no guest
slot), and until a draft existed the state of the next turn did not carry it: on a real
model "Es zwölf bitte", one turn after "ich möchte etwas zum Abholen bestellen", was read
as a table for twelve. The core hears the wish in the guest's own sentence before the
model is asked (`agent/intent.py`), the way the escalation triggers of §4 are heard:

| The sentence names | `intent` |
|---|---|
| a pickup ("abholen", "Abholung", "abgeholt", "mitnehmen") | `pickup` |
| a table ("Tisch" and its plurals as a whole word, "reservieren" and "Reservierung" anywhere; "Asiatisches", a guest named Tischler or an address at a "Platz" name none) | `reservation` |
| an order and nothing else ("bestellen") | `pickup`, unless something table-like is named, compounds included ("einen Vierertisch bestellen" says nothing). With "Tisch" it is a reservation. Until delivery is built an order by phone is a pickup (T-6.5) |
| both (a pickup word next to anything table-like, compounds such as "Vierertisch" and "Platz" included), neither, a delivery ("liefern"; an order "nach Hause" without a pickup or table word), or a word that rules something out ("nicht", "kein", "nein", "ohne", "statt" as whole words; "ohnehin" rules nothing out) | nothing |

Only the first wish of a call is taken: it fills an empty `intent`, and a word in a later
sentence never replaces it ("dürfen wir unseren Hund mitnehmen?" in a call about a
table). It is never taken against what the state shows already: with an order in the
state (`cart`) no table is heard, with a party size or a time in `slots` no pickup, and
after a menu search without either no table. The wish is noted before a call is handed
over on an escalation trigger of §4, so a call that goes to the team in that sentence is
logged with it; not on a complaint, where the order word would make a complaint about an
order a pickup. From the draft on `intent` follows the tools as before, and it is what the call
log says the call was about. A guest who changes their mind before a draft keeps the
first wish in the state until a tool of the other flow drafts; the model reads the
change in the sentence itself. It is a hint for the model,
not a decision: which tool is called stays with the model, and the guards below do not
read it. It costs no prompt text; the field stood in the state before. The rule is strict
on purpose: a wish that is wrongly heard stands in every turn after it, a wish that is
missed ("ich hole es dann ab", "haben Sie noch Platz?") leaves the state as it was.
Words are not understanding: "ich wollte meine Jacke abholen" as the first such
sentence of a call is heard as a pickup. If the call log shows that often, the model
writes the wish instead, which needs a line in the answer format and a run against the
baseline. Not measured on
a real model yet: due with the first full run, against the baseline of `main`.

An answer outside this format, a timeout or an unreachable model is an outage: the core
says the outage sentence (§6) and hands the call to the team, it does not ask the model
again. An answer is limited to `LLM_MAX_OUTPUT_TOKENS`; one that is cut off there is no
valid JSON and counts as outside the format. Tool names and arguments are checked by `agent/dispatch.py`, not by the format.

**The core holds the hard rules itself** (`agent/guards.py`, `agent/state.py`) — the prompt
asks the model to follow them, the code does not rely on it. Before a tool call is
dispatched, the loop checks:

| Rule | What the core checks | If not |
|---|---|---|
| 3, nothing without a yes | `confirm` needs an explicit yes (`agent/consent.py`) in the guest's current sentence, to the draft that was read back **before** this turn. A draft built or replaced inside the turn was never read to the guest; a yes in the same sentence does not count. A yes is a sentence that is nothing but the assent: an assent word plus words that carry no order ("Ja, gerne", "Passt so, danke"). "Ja, und noch eine Cola" or "Ich hätte gerne noch eine Suppe" is the start of a change | `confirm` is not dispatched, the draft stays a draft. A heard table read-back that an order then takes the place of ("Ja, und dazu noch zwei Frühlingsrollen") stays a draft too (`state.table_heard`), as when a new number or an allergy takes it out: every later handover through `_handoff` names it to the guest and on the card, and the order's yes hands the call to the team with the table on the card instead of hanging up (G0 review #1130) |
| 2, never guess | `draft_order` takes a `menu_item_id` only from a clear match of `search_menu` in this call (`exact_number`, `alias`, `fuzzy_single`), or from a candidate of an unclear result that the guest heard: the sentence that ended a turn named it by its full name, as whole words ("Reis" is not named by "Preis"), or as "Nummer <card number>". A model that keeps the offer to itself makes no candidate usable | `draft_order` is not dispatched |
| 2, for the order across turns | the `cart` of an answer is taken whole or not at all: every line must have the form of an order item and name a dish as above, and none that was sold out at its last search (a clear hit that is sold out is still a hit; in the state it would stand like any other line until `draft_order` refuses at the end). The options of a line are checked the way `draft_order` checks them, against what the search delivered for the dish: each must exist, none twice, at most one from a mandatory group (a wrong one would stand as the choice and `open` would be gone). And a `draft_order` in the same answer must draft that cart: with other items it is refused. Otherwise a dish nobody searched for would stand in the state, where the next turn reads it as found | nothing of the answer is carried out, neither its sentence nor its tool call; the order in the state stays as it was |
| 3, for a changed order | a `cart` that differs from the order that was read back (the sequence of lines and of options does not count, nor case and spacing of an option, as in `draft_order`: a model may repeat the order the other way round or write "huhn" for "Huhn"), or one that was refused, is a correction: the draft that waits for its yes is dropped and `stage` goes back to `collecting`. That holds for a reservation that was read back as well: the guest who goes on with the order has moved on, as with a menu search after a readback (Codex PR #237) | a later yes can confirm neither the order the guest just changed nor a table the conversation has left |
| 2, for the guest's name and phone number | a name or a number a model writes is taken only as the guest said it in this call (`agent/guest_details.py`; the rules and their limits are below the table). A name: every word of it was a whole word of a guest sentence, as often as the name holds it, or was spelled letter by letter in one sentence (§2, rung 3), and the name holds nothing but those words. A number: it is the caller ID, or the last digits of a guest turn that names them as a number to call or answers the agent's question for one; compared in E.164, so another spelling counts and a missing or changed digit does not. The core hears both in the guest's sentence before the model is asked and keeps the words and numbers of the call, no sentence. The number the guest gave is written into `slots` by the core itself, and `create_reservation`, `draft_order` and `create_callback` book only under the number that stands there | in `slots` a name or number the guest did not say is dropped without a hint, the slot stays as it was (an invented number never replaces the caller ID) and it is no success on the ladder; a tool call is not dispatched, and the hint says to ask the guest (for a number: under which number with its area code they can be reached), or to take `phone` from `slots` digit for digit |
| 2, for the party size (#1183) | `check_slot` and `create_reservation` take a `party_size` only when the guest said that number in this call (`guest_details.counts_said`): a number that stands alone as one word ("vier", "4", "zwölf"), or "zu zweit" to "zu zwölft" (`find_together`, a closed set by Maxi's word of 11.12.2026). A yes says no number: it may answer another question in the same sentence ("Für zwei Personen, brauchen Sie einen Hochstuhl?", Codex PR #1198), so after rung 2 the model asks for the number in the guest's own words, the limit names have too. Numbers in a row are the digits of a phone number or a date and count for none, whether the core took the phone number or not; a bare article counts for none ("ein Tisch"); a party of one is said by "eine Person", "einer Person" or "allein" (the same closed set, Maxi 11.12.2026). The size is read as the tool's validation reads it (4.0 and "04" are 4); a value that is no number is left to the validation. A `party_size` in a `state_patch` is taken under the same rule. Any count of the call passes, so a time ("19 Uhr") or the size before a correction passes too: the read-back names the size, the guest's no is the net. A held-back table draft with another size is named on the team's card as unread | the call fails with `HINT_PARTY_SIZE`: take the number the guest said, else ask for it; never guess or add up (a real model booked 2 after the guest asked for 4, #1183) |
| 1, facts from the database | a model writes only guest details into `slots` (`GUEST_SLOTS`: party size, date and time, name, phone, note). A tool result copied there (`open`, `closes`, a price) is dropped | the field never reaches the next prompt |
| 3, for what the guest hears | the core says every booking itself: when `confirm` goes through, the turn ends with a sentence built from the confirm result (what was booked, waiting for the team or not, the name the order runs under, never the pickup code (Maxi, 23.10.2026); `loop._booked_say`) and a goodbye, and the model is not asked. That sentence stays in the state as `booking_say`. A model sentence with a booking word (bestätigt, gebucht, reserviert, Abholcode, Abholnummer, any ending) or a code ("Code" with a token like A1, s12, 8842, "B 99") is refused, also denied or asked, unless it is `booking_say` word for word; a new draft or a cancelled replay takes `booking_say` back (`guards.false_booking`). Fifteen Codex rounds on PR #347 showed that every rule that judged whether a model sentence about a booking was true let a false one through | the sentence is not spoken; the model gets it back as a failed result under the name `say` with a hint |
| 3, on time | a pickup whose dishes are in the cart with every mandatory option chosen, with the guest's name and number in `slots` and no draft, is due for `draft_order`. A sentence that asks the guest something there ("Soll ich die Bestellung so aufgeben?") is refused once per turn (`guards.late_read_back`), keyed on the state, not on the words (Maxi: keep it simple). Left alone: a turn that called a tool or had its `cart` refused (a guest question answered from the database, a wish the core turned down), changed the order (the guest is still adding dishes), answers the question about a dish the domain refused as gone ("oder etwas anderes dafür?", #1184), speaks of the guest's health, names an allergen or leaves an allergen question open, a hop that reports an understanding failure, a delivery (shortcut: its address and zone are not proven by `slots`) or a delivery or table the intent missed (an address, a stored customer, a party size or time, a table draft), a turn without room for the answers the retry needs (the draft and its read-back, plus a second draft in a call where the guest spoke of their health and the draft can come back for its note: fewer hops left than that, or less of the turn's deadline than that many answers at this turn's pace), and every call once a draft exists or the call is closing (`outcome.CLOSING_STAGES`). Qwen4 race of 10.12.2026: 22 of 39 false handovers ended with the read-back one turn late, and a prompt line changed none | the sentence is not said; the hint (`HINT_LATE_READBACK`) asks for `draft_order` with the cart and its `readback`, with an answer to a guest question before it (such a sentence is no read-back for `consent.read_out`, so the guest's yes gets the core's re-read first). A model that asks again in the same turn is heard |

A refused call goes back to the model as a failed tool result with `error_code` and a
`hint` that says why (a refused order under the name `cart`, a refused sentence under `say`, neither a tool; a handover sent with a refused order, `transfer_to_team` or `create_callback`, is still carried out, since it does not act on the order (#888 round 3 item 17); a `confirm` with no draft at all names the tool that makes one, a booking without a phone number asks for it; a callback with nobody's number known goes to the team where it is reachable, and otherwise counts on the ladder for `phone` once the model has asked for the number); it stands in `calls.tool_calls` like any failed call and costs one
tool hop, so a model that insists ends in the handoff to the team. Which of several
offered dishes the guest's answer means is left to the model and measured by the evals;
the readback and its yes come after it. A `transfer_to_team` the model calls is carried out by the core as its own handoff (#655): the card for a team leg nobody answers, the callback when the team is not reachable, the question for a number when there is none, and the model is not asked again. The same holds for a failed tool result whose `say` ends with "Ich verbinde Sie mit dem Restaurant." (`core/errors.SAY_TO_THE_TEAM`: a draft cancelled on the tablet, a failure the guest cannot fix): the core hands over instead of passing the sentence to the model, which spoke it and did nothing. Every handover of the core names an order or a read-back table that stands open on its card, and the guest hears first that it is not booked, both sentences when both stand open (#940). A table draft held back for its note whose values no tool can read stays on the card as "Offene Reservierung, nicht bestätigt: Angaben mit dem Gast klären." without the model's values (#940). Points in time of a tool result reach the model in the restaurant's local time, as `now` does. The other way round, a `reserved_for` the model writes without an offset is read as the restaurant's local time (`dispatch.in_local_time`, like `core/time.to_utc` for the GUI); the HTTP tools still require an offset. The call time limit is read again when the
model has answered: an answer that arrives too late is neither spoken nor dispatched,
but what it heard (a phone number) is taken first, for the callback of the handoff.

**How a name and a number are heard, and the limits (T-2.4, 12.10.2026)** — it is words,
not understanding, and strict on purpose: what it misses costs the guest one more
question, what it wrongly took would book under a stranger.

*The name.* Every word of it was a whole word of a guest sentence, as often as the name
holds it, or the guest spelled it: a row of single letters with nothing but blanks, commas,
hyphens or periods between them ("M E I E R", "M-E-I-E-R", "M. E. I. E. R.", "M wie
Martha, A wie Anton"). Another word ends the row, and a letter that belongs to a card
number or hangs on an apostrophe is none of it (the a of "23a" and of "23 a", the s of
"ich bin's"). The name a model writes must be those words and nothing else, with one
separator between two of them: a blank, a hyphen, an apostrophe in either form, a comma or
a period before a blank. "Müller 999", "---Müller---", "Müller.", "Müller Müller" after
one "Müller", and a name with a line break in it are refused. Letters are compared in one
Unicode form, so an "ü" that arrives as u plus a mark of its own is the same letter. Which
of the said words is the name stays with the model, the readback follows. A title the
guest did not say ("Herr Müller" after "Müller") is refused like any added word.

*The number.* Digits are a number to call only when the guest's sentence says so, by a
word for it ("meine Nummer ist", "Telefon", "Handy", "erreichbar", "Rückruf", "Vorwahl")
or by "unter" right before them ("bitte unter 0171 2345678"), or when the agent's last
sentence asked for the number; then the answer needs no such word. "Zu meiner alten
Bestellung 0171 2345678 habe ich eine Frage" names no number to call, and neither does a
"Bestellnummer". Of such a turn only the last digits can be the number, and only when they
begin with the zero of an area code or the plus of a country code and are a valid number.
Digits that are followed by more digits are none: the number may go on behind them ("0171
234 äh 5678", "0171 234. 5678", "0721 555 und dann 1234" begin with a valid number that
has digits missing) or it ended and they are something else ("0171 2345678 - 19 Uhr
passt" read as one is a number nobody said). The digits do not say which, so the guest is
asked again and says the number alone. The same holds when other digits of the turn may
be the head of the number, because they begin with a plus, with a zero and have three
digits or more, or are six or more ("0171 20, 034567" and "0043, 0664 1234567" end with a
valid German number nobody said; of two numbers in one turn the core picks neither), and
when one or two digits stand behind a hyphen, a slash or a closing bracket after what is a
complete number already ("0171 2345678-19 Uhr": an extension or an hour). A head it does
not tell as one leaves the tail standing ("49 171, 0345678", or a head in the turn before;
Open Points). A count, a date, an hour or a dish before the number does no harm ("für 4 am
16.09., meine Nummer ist 0171 2345678", "am 01 10 2026, meine Nummer ist ..."). The trunk
zero in brackets belongs to its number ("+43 (0)664 1234567"). Inside a number may stand
blanks, a slash or a hyphen without blanks, brackets around the area code and a period
between digits; a comma, a period before a blank, and a dash or slash next to a blank end
it. A date (also one written with blanks, "01 10 2026"), a time, a run too short or too
long, and a number without its area code are no phone number.

*A number said in words* is read as those digits, by the reading of
`domain/menu/numberwords.py` and under every rule above; each word stands for itself, so
"vierzig sieben" is 40 and 7 here, not the 47 of a dish, and a bare article is no digit.
Heard are single digits ("null sieben zwei eins"), pairs and threes ("zweiundsiebzig",
"fünfhundertfünfundfünfzig"), "doppel fünf", digits and words mixed ("0721 fünf fünf
fünf"), and "Vorwahl": in a sentence that says it, what stands between the area code and
the rest ("und die Nummer", "dann", "ist die Vorwahl, dann") is a pause, for digits too.
The pause an ear writes between the pieces (a comma, a period, a dash) does not end such a
number, from the first piece on that begins like an area code. Three things keep a number
nobody said out. A piece behind a pause does not join a number of eleven digits: it is
something else ("0721 5554433, vier."). A word right behind the digits may claim the last
of them ("... drei drei neunzehn Uhr", "..., zwei Cola"), so the turn gives no number,
unless the word closes the number ("bitte", "danke", "erreichbar", "ist"). And fewer than
eight digits are an area code and something else ("null sieben zwei eins,
zweiundvierzig"). Digits alone keep their reading when a number word stands elsewhere in
the sentence, and a number word counts as digits there: "0171 2345678 und wir sind vier"
is asked again like "0171 2345678, 4 Personen".

*A number said in pieces (19.12.2026, #1104 L4).* The ear ends a turn at a pause of about
half a second, so "0721 ... 5551234" reaches the core as two turns. The core puts them
together and reads them as the one sentence the guest said:

- A turn that ends in digits that begin like a phone number and are too few for one is a
  first piece (`guest_details.first_digits`), when the guest says what they are or the agent
  asked for the number. The core asks for the rest itself, before the model is asked, and
  keeps the turn (`loop._may_wait`, `state.hold_turn`). Once the number is there, or the guest
  says something else, the model is asked once, with those turns as one sentence ("Für vier,
  meine Nummer ist 0721 5551234") and the `last_say` the first of them answered. The core's
  questions about the number and the plain answers to them never reach the model: next to the
  older sentence a "Ja." would confirm that one. The wish for a person, an allergy, the
  greeting and a call past its limit come first and take the usual way.
- Digits are joined only behind the core's own question about the number, which any other
  sentence ends (`guards.note_said`), and only in a turn that says nothing but digits ("555",
  "1, 2, 3, 4", "und dann 555 1234, bitte"). "Für 4", "19 Uhr" and the answer to any other
  question are never part of a number.
- A group the ear did not get leaves no hole: neither one it made words of ("von von von",
  heard on the workbench for "fünf fünf fünf") nor one it took for a click ("acht", 3 of 12
  dictations on 20.12.2026; `CallEvents.on_unintelligible`, `state.note_hole`). The digits
  behind it are not joined.
- Nothing is guessed. Digits that may be the last group said again ("0721 55", "55 12 34") or
  put right ("5551", "5552"), a piece with a zero in front (the rest, or another number; a pair
  like "05" is a rest, and so is the trunk zero right behind a country code), a word between
  the digits ("drei und zwanzig"), more digits than a number has, and an answer that is none:
  the core asks for the whole number anew. A number said anew replaces the pieces.
- No digit count says for sure where a number ends. Where more digits may follow, the core
  asks "Ist das die ganze Telefonnummer?" (`guest_details.may_go_on`): for a joined number with
  fewer than ten digits behind +49, with ten when the last group had fewer than four (a guest
  who dictates in pairs goes on), for a mobile one with fewer than eleven, and for any joined
  number of another country but France. It is kept only on a yes heard behind that question
  ("Ja, das war's", "Das ist alles"), or when the guest says it once more; a "Nein" asks for
  the rest. Without an answer the line puts the question again (docs/20 §4).
- A number said in one go is kept at once, as before: a call that ends in that turn has it on
  the team's card. One of seven or eight digits behind +49, of ten with 015, or of fewer than
  eleven in another country is asked about all the same, since "07221 555" is as likely the first
  half of a longer one: a "Nein" takes it back, more digits replace it, and without an answer it
  stands. The question for the callback number (L17) does not ask about a number said in one go,
  the guest may hang up.
- A guest who hangs up on one of these questions is on a card with the words said so far, where
  a number is known (`loop.offer_unanswered`, rule 5). One who gets no further reaches the team
  after the six turns of any other question (§2); pieces that bring digits are not held against
  them, and one number said in vain costs at most three.

The questions do not read the number back; whether the agent does is Maxi's open decision
(docs/24). Until then a yes can confirm a number with a hole nobody noticed: the ear loses a
group inside one turn ("0721-1234" for 0721 555 1234) or does not report it at all ("acht" in
2 of the 12 dictations), and the guest is not told what was heard.

*Whose decision the number is.* The number the guest gave goes into `slots` by the core's
own hand, in E.164, before the model is asked: a guest who names another number than the
one they call from is reached under that one (§3), whether or not the model writes it
down. A tool books under the number in `slots`, so a model can neither leave the guest's
number out and book under the caller ID nor book under one it made up. A model may still
set `phone` to the caller ID or to a number the guest gave, for a guest who says "nehmen
Sie doch die Nummer, von der ich anrufe". When the number changes while a draft waits for
its yes, the draft is dropped like after any correction: it was made under the other
number and read out without it, so a later yes would book under the one the guest
replaced.

*Not heard, each costing one more question and never a booking:* a number without its
area code or with a country code and no plus ("plus vier neun ..."), a number named
without a word for it before the agent has asked, a number followed by other digits in the
same turn or named next to a second one, one written with a dash or a slash between blanks
("0721 / 5551234"), an extension of one or two digits behind a
hyphen ("0721 5551234-0"), a number in words that runs into a word that does not close it
("... drei drei zu erreichen") or has a word inside it ("null sieben zwei eins und dann
..." without "Vorwahl", "dreimal fünf"), letter names when spelling ("Doppel-L",
"Ypsilon"), a name with another accent than it was said with, and a spelling the agent
proposed and the guest only agreed to ("Maier mit a-i?" - "Ja"). How numbers and letters
arrive as text is decided by the ear of the voice layer (T-10.5); the check is extended
there.

*Not stopped:* blanks alone do not tell where a number ends, since numbers are said in
groups: "0171 2345678 19 Uhr" is one number of thirteen digits and stands in `slots` as
that. In words the same holds for a number word behind the last digit ("... drei drei zwei
bitte") and behind a pause when the digits before it are fewer than eleven ("null drei
null eins zwei drei vier fünf sechs sieben, vier"). And a number the guest names for
another reason, with a word for it ("meine alte
Nummer war ..."), is taken for the one to call. A number taken from speech is not read
back today, which would close both (Open Points in `docs/01_STATUS.md`). A name is known
from guest sentences only: once a known caller's name comes from the database
(`find_customer`, stage 3), that name has to count as well. No prompt text changed: the
model learns of the rule from the hint of a refused call.

---

## 6. Ansagetexte (Entwurf, C1 prüft rechtlich)

**Begrüßung**
> „<Pilotbetrieb>, guten Tag, hier spricht Tom, der KI-Assistent. Hinweise zum Datenschutz finden Sie unter example.com/datenschutz. Was kann ich für Sie tun?"

Answered the way a person at the restaurant would, the restaurant's name first (Maxi, 30.11.2026); the first name comes from `AGENT_NAME` and fits the mouth's voice, empty leaves it out ("hier spricht der KI-Assistent"). The AI notice stays in the first sentence either way (docs/09 L1). The agent never pretends to be a person: Art. 50(1) AI Act applies since 02.08.2026.

On the phone the code says this sentence before the first turn (`telephony/handler.py`, name from `tenants.name`), so the disclosure never depends on the model. The state then carries `greeted: true`, and the model does not greet a second time (T-1.13). The middle sentence names where the full privacy notice is (docs/09 §1 L4, T-11.5): the address comes from `service_config.privacy_notice_address`, never from the code; `example.com/datenschutz` is the repository placeholder. While the field is empty the greeting leaves that sentence out. The text phone and the evals keep the model's own first sentence.

**A free table** (`agent/loop.py` `SAY_TABLE_FREE`, `ASK_FOR_THE_TABLE`, draft, #1104; §3): the table as `check_slot` checked it, then the first missing detail.
> „Ein Tisch für vier Personen morgen um sieben Uhr abends ist frei. Auf welchen Namen darf ich reservieren?"
> „… ist frei. Unter welcher Telefonnummer mit Vorwahl erreichen wir Sie?"

**A phone number in pieces** (`agent/guest_details.py` `SAY_NUMBER_*`, drafts, #1104 L4; §5 "A number said in pieces"): behind a first piece, behind each further one, where the number may be whole, once more behind a "Ja" said before that was heard, and where the core is not sure of the digits.
> „Wie geht die Telefonnummer weiter?"
> „Und weiter?"
> „Ist das die ganze Telefonnummer?"
> „War das die ganze Telefonnummer?"
> „Das habe ich nicht sicher verstanden. Wie lautet die ganze Telefonnummer mit Vorwahl?"

**Answer to „Sind Sie ein Mensch?"** (`agent/loop.py` `SAY_NOT_A_PERSON`, `SAY_TEAM_OFFER`, draft; §3)
> „Ich bin ein KI-Assistent, kein Mensch. Möchten Sie lieber mit jemandem aus dem Team sprechen?"

**With recording** (only with `RECORDING_ENABLED`, T-11.3, docs/09 L2, U1): the question takes the place of the last sentence of the greeting, also in mode `shadow`, before the team rings. A human is never the price of a no. The code asks and the code decides, the model hears nothing of it (`agent/recording.py`):
> „<Pilotbetrieb>, guten Tag, hier spricht Tom, der KI-Assistent. Hinweise zum Datenschutz finden Sie unter example.com/datenschutz. Zur Verbesserung unseres Assistenten würden wir dieses Gespräch gern aufzeichnen und 30 Tage speichern. Sind Sie damit einverstanden? Bitte sagen Sie Ja oder Nein."

Behind a yes (draft, U1 does not name the way to stop, L2 does), and then the last sentence of the greeting, in mode `shadow` the sentence before the team rings:
> „Sie können die Aufnahme jederzeit mit den Worten Aufnahme stoppen beenden."
> „Was kann ich für Sie tun?" / „Ich verbinde Sie mit dem Restaurant."

A caller who hangs up in mode `shadow` before the team rang, on the question or behind the answer, leaves a callback card under the caller id, so the team learns of the call (docs/20 §4, #252 no. 9).

On „Aufnahme stoppen" (draft), then what the guest had not answered yet:
> „Die Aufnahme ist gestoppt und gelöscht."

**Weiterleitung**
> „Ich verbinde Sie mit einem Mitarbeiter, einen Moment bitte."

**Transfer after the wish for a person** (`agent/loop.py` `SAY_HUMAN_TRANSFER`, draft; §3)
> „Ich verbinde Sie mit dem Team. Wenn gerade viel los ist, geht vielleicht niemand ran."

**Rückruf**
> „Ich habe Ihr Anliegen notiert. Ein Mitarbeiter ruft Sie unter dieser Nummer zurück."

**Ausfall**
> „Bei mir hakt es gerade technisch. Ich verbinde Sie direkt mit dem Restaurant."

As the first sentence of a call, before the greeting (the database down at the start, a call the process does not know; `telephony/handler.py` `SAY_OUTAGE_FIRST`, draft), the AI says it is one first (L1 of docs/09), without the restaurant's name, which may not be readable then:
> „Hier ist der KI-Assistent des Restaurants. Bei mir hakt es gerade technisch. Ich verbinde Sie direkt mit dem Restaurant."

**Bad line** (#1131, Maxi 01.12.2026; `telephony/handler.py` `SAY_BAD_LINE`, draft): instead of the outage sentence when the ear made nothing of the caller's speech twice in a row (`telephony/session.py` `UNHEARD_LIMIT`, docs/20 §4). The team is rung as on every outage (rule 5); calling back later is offered only by the sentence after a team leg nobody answered.
> „Ich verstehe Sie leider sehr schlecht, vielleicht ist die Verbindung gerade schwach. Ich verbinde Sie mit dem Restaurant."

**Nobody reachable** (`agent/loop.py` `SAY_NOBODY_REACHABLE`, draft): the core gives up, the team is not reachable and there is no number for a callback. No sentence that promises the team is spoken then. Before it gives up on a fault of ours (the model down, too slow or going in circles, the call past its limit), the core asks for the number to call back (`SAY_CALLBACK_NUMBER`), as on an allergen question beyond the database, on the wish for a person or a complaint the core hands over itself, and on a table only the team may agree to (#690), and at the end of the understanding ladder unless the number itself was what the guest could not give (#888 round 3 item 17); only a guest who gives none hears this sentence (#652).
> „Ich kann Ihnen gerade leider nicht weiterhelfen und erreiche im Restaurant niemanden. Rufen Sie gern später nochmal an."

**Nobody answered the team** (`telephony/handler.py` `ANNOUNCEMENTS`, drafts, T-10.8): the AI handed the call to the team, and nobody answered at `TEAM_PHONE`. Asterisk plays it from a file `voice` renders at its start, so it is heard with `voice` down too, and only to a caller the AI answered: one who never heard the disclosure above (paused, shadow, `voice` not reached) hears nothing (docs/20 §5). The first only once the callback card is written, the second on anything else:
> „Im Restaurant geht gerade leider keiner ran. Ich habe Ihre Nummer notiert. Das Restaurant ruft Sie so bald wie möglich zurück. Danke für Ihren Anruf, auf Wiederhören."
> „Im Restaurant geht gerade leider keiner ran. Rufen Sie gern später nochmal an. Danke für Ihren Anruf, auf Wiederhören."

**Silent line** (`telephony/handler.py` `STILL_THERE`, drafts): the caller has said nothing since the agent's last sentence ended. The code asks twice, then says the farewell and hangs up (docs/20 §4). A yes to one of these questions confirms no draft.
> „Sind Sie noch da?"
> „Ich höre Sie leider nicht. Sind Sie noch dran?"

**Verabschiedung**
> „Danke für Ihren Anruf, auf Wiederhören."

The line is hung up only after a goodbye (Maxi, 06.10.2026). The code says this sentence before every hangup unless the agent's last sentence already parts ("bis dann", "bis gleich", "Auf Wiederhören"), so it is never said twice (`telephony/handler.py`). A transfer needs no goodbye: the transfer sentence comes before it.

Hinweis: Alle Texte gehen vor dem ersten echten Anruf durch den Rechts-Check (`docs/09_OPERATIONS_LEGAL.md`).
