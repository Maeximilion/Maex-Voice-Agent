# 11 – Modularer Aufbau

> Kein Monolith. Jedes Modul hat **eine** Verantwortung, eigene Tests und eine klare Richtung, in die es Abhängigkeiten haben darf.
> Regel für Claude Code: Bevor du eine Datei anlegst, prüfst du hier, in welches Modul sie gehört. Passt sie nirgends, fehlt ein Modul, nicht eine Ausnahme.

---

## 1. Die Schichten

```text
┌──────────────────────────────────────────────────────────────────────┐
│  EINGÄNGE          tools/ (HTTP-Vertrag)             gui/   sim/     │
│                    telephony/ (own voice layer, docs/20)             │
├──────────────────────────────────────────────────────────────────────┤
│  GESPRÄCH          agent/   Loop, Prompt-Aufbau, Zustand, Dispatch   │
├──────────────────────────────────────────────────────────────────────┤
│  FACHLOGIK         domain/  menu · ordering · reservations · calls · │
│                             delivery · customers · status · callbacks│
├──────────────────────────────────────────────────────────────────────┤
│  AUSGÄNGE          events/  Outbox → n8n · jobs/ Löschen, Berichte   │
├──────────────────────────────────────────────────────────────────────┤
│  BASIS             models/  schemas/  db.py  core/ (Hülle, Log, Auth)│
└──────────────────────────────────────────────────────────────────────┘
```

**Abhängigkeitsrichtung: nur nach unten.**
- `tools/`, `gui/`, `sim/`, `telephony/` dürfen `agent/` und `domain/` benutzen.
- `agent/` darf `domain/` benutzen, nie `tools/` (es ruft die Fachlogik direkt, ohne HTTP-Umweg).
- `domain/` kennt nur `models/`, `schemas/`, `core/`. Es weiß nichts von HTTP, Telefon, HTMX oder n8n.
- `events/` wird von `domain/` nur durch **Schreiben in die Outbox-Tabelle** angestoßen. Kein direkter Aufruf nach außen.
- `telephony/` knows the telephone access and the speech engines (the voice layer, docs/20). **Nobody else.**

Warum diese Härte: Wenn in `domain/ordering/` nie ein Anbietername vorkommt, kannst du die Technik davor tauschen, ohne eine Preisregel anzufassen. Since 07.10.2026 that means a speech engine or the telephone access. Und die Evals testen dieselbe Fachlogik, die im Betrieb läuft — nicht eine Kopie.

---

## 2. Modul für Modul

### `core/` – Querschnitt
| Datei | Verantwortung |
|---|---|
| `envelope.py` | `ok()` / `fail()`, die Antwort-Hülle aus 04 §1 |
| `errors.py` | Fehlerklassen mit Code (`NotFound`, `Ambiguous`, `OutOfZone` …) → werden zentral in die Hülle übersetzt |
| `logging.py` | JSON-Logs, jede Zeile trägt `call_id` und `request_id` |
| `tool_log.py` | Middleware: jeder `/v1/tools/*`-Aufruf mit Dauer und Ergebnis in `calls.tool_calls`, best-effort |
| `auth.py` | Token-Prüfung als FastAPI-Dependency |
| `ids.py` | Idempotenz-Schlüssel, Abholcode („A17") |
| `time.py` | UTC ↔ `Europe/Berlin`, „heute" im Sinne des Betriebstags |
| `tokens.py` | the rule every token meets outside dev and test (`valid_production_token`, `LOCAL_ENVS`); reads no settings, so the operator dashboard uses it too |
| `database_role.py` | `refuse_a_superuser_role`: outside dev and test a start as a Postgres superuser is refused (#252); takes the engine, reads no settings, so the API, the voice service and the operator dashboard all call it (#827 F5) |
| `origin.py` | `same_origin`: a browser write comes from a page of this site (docs/23 §6, T9); `client_address`: the client a sign-in counts and the audit names, X-Forwarded-For only when the app trusts its proxy; shared by `gui/` and `dashboard/` |
| `i18n.py` | the display language of the two browser apps (Maxi, 14.12.2026): `Catalog(de, en)` looks a text up by key, `t()` for a template, `say()` for a message Python code builds and the request puts into words later; the language is the cookie `lang`, German unless it holds the code `en`; a key missing in English shows German, a key missing in German fails the test; reads no settings, so the operator dashboard uses it too |
| `ops_reason.py` | the reason an operator gives before a stack hands out guest data (docs/23 §8): the fixed list of categories, the form of the ticket number and of the account, `reason` and `parse` for the two headers, the header that names the customer a step is meant for (`X-Ops-Customer`) and `OpsReader` (who asks and why); reads no settings, shared by `core/auth.py` (`require_ops_reason`), `domain/operator.py` and `dashboard/` |

**Regel:** Fachcode wirft `core.errors`, nie `HTTPException`. Die Übersetzung passiert einmal, in `tools/`.

### `domain/status/`
Öffnungszeiten, Sondertage, Wartezeiten, Modus. Beantwortet: *Geht gerade etwas, und was?*
- `hours.py` — ist offen? nächste Öffnung? je Service
- `config.py` — `service_config` lesen und schreiben, mit `audit_log`
- `waits.py` — the wait a guest is told: today's wait while it holds, otherwise the standard (T-3.14); the one reader
- `mode.py` — which call mode holds now: the team's choice, weekly windows, the emergency stop (T-8.1)
- `bridge.py` — the print bridge's sign of life: `note_poll` from the claim, `silence` for the alarm and the header (T-8.3)
- `holidays.py` — the statewide statutory holidays of the 16 states (Easter by the Gregorian formula), suggested in `special_days` and answered by the team: like Sunday, closed, or the weekday's hours (T-9.5). A suggestion counts for nothing until then
- `staff_changes.py` — the staff's changes without the owner's PIN (#570 b): today's team number among the dialable ones (`team_phone_at` is its one reader), a date's hours that hold at once or wait for the owner, and the check cards the owner keeps or undoes
- `weekly.py` — the standard weekly hours, the owner's behind the admin PIN (#571): `week` reads every weekday and service from `opening_hours`, `set_weekday` replaces one weekday's spans under the lock of the staff changes, refuses hours changed since the form was shown (`token`), an end before the start without the owner's word, spans that overlap or touch and more than `MAX_SPANS`, checks and writes only the services whose spans changed to the minute, and writes the audit row `opening_hours.changed`; `tables_outside_hours` lists the confirmed tables from now on that no dine-in window holds. The owner's direct change of one date is `staff_changes.set_day_hours` (no card, no push, audit row `special_day.set`), its list `coming_days`
- `overview.py` — the stack's state at a glance for the operator dashboard (#571): mode, last call, today's figures, print bridge, backup, the alarms of the last day, menu status, and `week`, the four figures of the last seven business days with their course; counts and times only, never guest data
- Tests: Mitternacht, Sondertag schlägt Wochentag, Sommerzeit-Umstellung

### `domain/menu/`
Der fehleranfälligste Bereich, deshalb am stärksten zerlegt.
| Datei | Verantwortung |
|---|---|
| `numberwords.py` | „dreiundzwanzig" → 23, „zweimal" → Menge 2, „Nummer vierzig sieben" → 47, „Es zwölf" → S12 mit dem `CardFormat` der Karte (T-4.12). Reine Funktion, hundert Tests; welche Präfixe gelten, gibt der Aufrufer aus der DB mit (`items.card_format`). |
| `normalize.py` | Kleinschreibung, Umlaute, Füllwörter raus („einmal die … bitte") |
| `search.py` | die Auflösungsreihenfolge aus 04: Nummer → Alias → Trigram, mit Schwellen aus der Konfiguration |
| `aliases.py` | Alias anlegen, Treffer zählen, Vorschläge aus Anrufen |
| `details.py` | Optionen, Allergene mit der Regel „unbekannt ≠ keine"; `without_allergens`: the same rule over the whole menu (the active dishes without an allergen row), read by `listing.py` and `domain/status/overview.py` |
| `sold_out.py` | Schalter „Gericht aus": bis Ende des Betriebstags, `audit_log`, Alternativen derselben Kategorie (T-4.8) |
| `importer.py` | CSV nach 14 lesen, prüfen, einspielen, Bericht; mit `deactivate_missing` werden fehlende Gerichte inaktiv |
| `pos_dbf.py` | dBase-Tabellen der Kasse lesen, nur lesend, Bytes rein, Zeilen raus (T-4.11) |
| `pos_convert.py` | Kassenartikel in die CSV nach 14: Größen, Extras, Allergen-Umsetztabelle, Bericht (T-4.11) |
| `csv_form.py` | `csv_text`: the one writer of the CSV form of docs/14 (semicolon, UTF-8 without BOM) for `pos_convert`, the dashboard review, the offboarding export and the scripts `call_log` and `menu_extract`; standard library only, so the scripts import it without the database packages |
| `listing.py` | the menu as the tab "Menü" reads it (#571): active dishes in card order, the search of the tablet (`sold_out.matches`), pages of 50, and the two notes of a row: no allergen row (`details.without_allergens`, the rule of `get_item_details` over the whole menu, also the operator's count in `domain/status/overview.py`) and the register's open price (`price_check.open_differences`); it only reads |
| `price_check.py` | what the price check found on the dish, the team's answer on the tablet, `audit_log`, the report; the comparison itself is `importer.apply` in a dry run (T-4.9) |

### `domain/ordering/`
| Datei | Verantwortung |
|---|---|
| `pricing.py` | Summe aus Positionen, Optionen, Pauschale. Cent-Integer, sonst nichts. |
| `validation.py` | offen? aktiv? nicht ausverkauft? Pflichtgruppen? Mindestbestellwert? |
| `draft.py` | Entwurf anlegen oder aktualisieren |
| `readback.py` | der Vorlesetext, deterministisch aus dem Entwurf |
| `confirm.py` | `draft → confirmed`, Idempotenz, `audit_log`, Outbox-Eintrag. Für Bestellung **und** Reservierung. |
| `board.py` | the tablet's column "Neue Bestellungen": which order stands there, „Passt“, „Nochmal senden“, and the mark „In Kasse eingegeben“ with the orders nobody marked (T-11.6, L18) |
| `ready_time.py` | zugesagte Zeit aus Wartezeit und Auslastung |
| `selftest_slip.py` | the self-test's slip for the print bridge (#574): a kitchen event marked `self_test` with no order and no call behind it, queued only on `--print-slip`, its row removed once the bridge answered or never claimed it |

### `domain/reservations/`
- `capacity.py` — freie Plätze je Fenster
- `slots.py` — verfügbar? bis zu zwei Alternativen, nahe am Wunsch
- `create.py` — Entwurf mit `readback`
- `manual.py` — a reservation the team enters on the tablet (T-3.12, D30): a draft without a call, seated on a table or a combination of the plan; `confirm_tablet` in `domain/confirm.py` is the team's confirming tap
- `notice.py` — the notice a table needs, per weekday, read and set on the tablet (T-3.13)
- `floor_plan.py` — the floor plan the team draws (T-3.11): rooms and terraces, tables, which tables combine, the drawn fixtures; one room saved as a whole with its revision, refused when another tablet saved first, every change in `audit_log`. It books nothing (D28); T-3.12 seats reservations on its tables

### `domain/delivery/`
- `zones.py` — PLZ-Match, später Polygon (`shapely`), ein Interface für beides
- `owner_zones.py` — the owner's zones behind the admin PIN (#571): `zones` lists the postal code zones, `save_zone` writes one (new or changed) under the lock of the settings row and checks it against what `check_delivery` and `scripts/seed_zones.py` do with the rows: five-digit codes, a code in one active zone only, a name once per restaurant, amounts in cents from euros with a comma, the delivery time up to `config.MAX_WAIT_MINUTES`; a value sent back as it is stored skips its bound; a token of the zone shown refuses a save against a zone changed since; an audit row per save; nothing is deleted
- `address.py` — wer, wohin, welche Zone (T-6.5): `place` liest nur und wirft, `keep` schreibt Kunde und Adresse; Zone auflösen und an der Adresse speichern. Mindestbestellwert und „Lieferung offen" stehen in `domain/ordering/validation.py`, neben den übrigen Prüfungen vor der Summe

### `domain/customers/`
- `phone.py` — E.164-Normalisierung deutscher Nummern, inkl. unterdrückter Nummer
- `lookup.py` — Kunde und Adressen zur Nummer, `blocked` beachten
- `contact.py` — `last_contact_at` and the counters at the yes; the default address follows the team's mark „In Kasse eingegeben“ (`ordering/board.py` `settle_default`)
- `personal.py` — what a row loses when its personal data goes, shared by the deletion job and an erasure, so a store added to one reaches the other
- `requests.py` — requests of data subjects (T-11.8, docs/09 §2): the log with its deadline, `verify` (a name with a date or the address, never a number alone), the access copy, `erase` and the objection; commits nothing, the job writes the ledger first
- `retention.py` — Löschfristen setzen und anwenden

### `domain/callbacks/`
- `create.py` — Rückruf-Aufgabe mit Zusammenfassung
- `transfer.py` — Durchwahl, Erreichbarkeit, Schleifenschutz (einmal je Anruf)
- `board.py` — the tablet's column "Rückrufe": open callbacks, `mark_done`, and the history of the last `HISTORY_DAYS` with `reopen` for a mistaken "Erledigt" (T-3.15)
- `complaint_rules.py` — which rule of the catalogue answers a complaint (D19, T-10.11): `matching_rule` reads the tenant's active rows against the guest's sentence, words only, one match or none; `remedy_order` finds the order a remedy can be for (the calling line's newest standing order of the last day, booked under that line, never offered a rule, no complaint card of the line since, #888 S8); `note_offer` writes and commits the audit row of an offer, `note_remedy` that of a yes, both with that order. What follows a match stays in `agent/loop.py`

### `domain/calls/`
Anruf-Log, nicht Gesprächsführung — das bleibt `agent/`. Eigenes Modul statt Teil
von `callbacks/`, weil es kein Eskalationspfad ist, sondern der Rahmen um jeden
Anruf, ganz gleich wie er ausgeht.
- `start.py` — `calls`-Zeile anlegen, Rufnummer normalisieren, Löschfrist setzen; Zustands-Idempotenz über `external_session_id`
- `end.py` — Dauer und Ergebnis schreiben, Zustands-Idempotenz wie `domain/confirm.py`; `close_left_open_calls` closes as `error` every call open longer than its tenant's `max_call_seconds` plus `LEFT_OPEN_GRACE` (10 minutes), the log of a call whose `voice` process ended before the line reported the end of the leg (#545); duration and cost stay empty, and a late end of the leg keeps the `error`
- `routing.py` — whether the agent answers a call (only in `overflow` and `primary`), the team extension and the tenant name for the greeting; the mode is read fresh, so the emergency stop holds for the next call (T-1.13); `tenant_named`, the one tenant of a name, which the service `voice` serves (T-1.11); `call_limit`, the limit of concurrent AI calls at the restaurant's local time (the lowest window of `call_limit_windows`, else `max_concurrent_calls`), and `takes_call`, whether the agent takes a call with that many of its own open (T-10.9)
- `consent.py` — `record_consent`: one `consent_log` row per answer to a consent question of the agent (call, time, question, answer), committed before anything is stored on the strength of it (T-11.1, L13)
- `recordings.py` — the `recordings` row of a call and where its file lies: written before a byte is recorded, marked on a withdrawal, deleted by `jobs/retention.py` (T-11.3, L2)
- `log.py` — `list_calls`: the calls of one business day as rows for the call list (T-8.7), read only, with the note about the line (`calls.line_note`, #651); `calls_for_support`: the same day for the operator (#571), the read in `audit_log` before a row is read, a count per caller instead of the number, only the days the team's list reaches (`DAYS_LISTED`)

Die Zeile pro einzelnem Tool-Aufruf (`calls.tool_calls`, docs/04 §Gemeinsame
Regeln) kommt nicht von hier: `core/tool_log.py` schreibt sie generisch für jeden
`/v1/tools/*`-Aufruf, damit kein einzelnes Tool-Modul dafür Fachlogik-fremden Code
braucht.

### `domain/access/`
The restaurant's login to the operations view (#570, D34, docs/23 §6). Answers: *may this device see and change the view?*
- `hashing.py` — the scrypt hash of the password (the PINs are stored readable, migration 031), SHA-256 of tokens, the rules for a new password and PIN
- `sessions.py` — sign-in with the growing wait per account and per address, or per device cookie for a browser that signed in before, the device session (30 days sliding, locked 15 minutes after the last change), the team PIN, signing devices out; the stack's tenant is the oldest (D32)
- `setup.py` — the operator's one-time setup link: password, team PIN and admin PIN set, every other device signed out; `setup_url`, the link's address under the stack's `AGENT_DOMAIN` (the command line's and the ops API's)
- `admin.py` — the owner's admin PIN (#570 b): owner rights on one device for 60 minutes, closed by the idle lock and by the team PIN, waits after wrong PINs, never equal to the team PIN, read and set by the operator
- Tests: the wait from the third failure, a session of another tenant, the idle lock, five wrong PINs, a spent or replaced link, the owner's hour and its early end

### `domain/provision.py`
A new customer's tenant inside its own stack (#573, D32, docs/13 §8). Answers: *is this stack's restaurant set up, and what does it still lack?*
- `create_tenant` — from the customer file (`schemas/provision.py`, `deploy/customer.example.json`): tenant with its key, `service_config` in `shadow` with a dialable team number, weekly hours, seats and the first setup link, in one transaction; the same key again changes nothing, any other tenant in the database refuses (one customer per stack); a dry run counts and rolls back
- `missing` — what the tenant lacks before it takes calls: hours, seats, zones, menu, print bridge, login, privacy notice
- Tests: the whole tenant, rerun, a second customer refused, a failed last step leaves nothing, two runs at once, the file's checks (overlaps, past midnight, duplicates, offsets)

### `domain/operator.py`
The operator's steps on a restaurant over the ops API (#571, docs/23 §8). Answers: *who asked for this step, and why?*
- `access` — the state every answer carries: login, whether each PIN is set, the 200 last used devices, the mode that holds and what can be chosen from it, the team number and the numbers the sheet offers; no secret
- `read_access`, `show_pin`, `set_pin`, `sign_out`, `setup_link`, `set_call_mode`, `set_team_phone` — each commits a row `ops.<step>` with the operator, the reason's category and the ticket number (`_asked`) and then calls the function the command line or the tablet uses (`domain/access/`, `domain/status/config.py`, `staff_changes.py`) with the operator as actor; every step but the read then writes `ops.<step>.outcome` with the ask's id and `done`, `refused` or `failed` (`_step`, #811); no rule of its own besides the list of modes it takes (`shadow`, `overflow`, `primary`, `paused`, `resume`)
- Tests (`test_ops_write.py`): every step refused without token, reason, account or the right customer key and nothing changed, the reason's row committed before the step, no PIN or link in a row or a log line, a sign-out that names nobody, the pushes of mode and team number

### `agent/` – der Gesprächs-Kern
Läuft unabhängig vom Telefon. Text rein, Text raus, Tools dazwischen.
| Datei | Verantwortung |
|---|---|
| `prompt.py` | System-Prompt aus `prompts/system_vN.md` plus tool reference (`prompts/tools_vN.md`) bauen |
| `state.py` | kompakter Gesprächszustand (05 §5) statt wachsendem Verlauf |
| `loop.py` | Kundenzug → Modell → Tool-Aufrufe → Antwort; Abbruch bei `max_call_seconds`, and on the phone line when one guest turn takes longer than `turn_deadline_seconds` |
| `dispatch.py` | Tool-Name → `domain`-Funktion, mit Zeitmessung. `search_menu` zerlegt hier einen Satz mit mehreren Positionen (`split_positions`) und sucht je Teil; `draft_order` bekommt den Schlüssel aus den Angaben des Anrufs |
| `ladder.py` | die Verständnis-Leiter als Zustandsmaschine: zählt Fehlversuche, steigt die Stufe |
| `escalation.py` | die Auslöser aus 05 §4, prüft **vor** dem Modell; an allergy question (`asks_about_allergies`), which `loop.py` reads after a search that found nothing and `guards.py` on the model's answer and its lookup; also the question "Sind Sie ein Mensch?" (`without_human_question`), whose truthful answer the loop gives without the model (docs/09 L1, T-11.5); an allergen question beyond the maintained values (`asks_beyond_the_allergens`, T-11.1, L17), which `loop.py` hands to the team like an unmaintained value after `get_item_details`; a sentence that names an additive (`names_an_additive`, #638), handed over the same way; a guest who takes the agent for a person (#638): the question for its name is read by `without_human_question` like the one for a human, an address as one ("junge Frau", `addresses_a_person`) only puts the truthful sentence first |
| `guards.py` | what the core enforces whatever the model returns (05 §5): `confirm` only after an explicit yes to the draft read back before the turn, `draft_order` only with dishes from a clear match or from candidates the guest heard by name, no booking word or code from the model except the core's own `booking_say` word for word (`false_booking`), and no claim about allergens beyond the database in a call that speaks of allergies (`allergen_claim`, L17: the loop hands the call to the team), no draft without a note naming the allergy a guest named, once per turn (`unnoted_allergy`, Maxi 15.11.2026); the core says the booking after `confirm` in `loop.py`). A refused call goes back to the model as a failed result with a `hint` |
| `guest_details.py` | whether the guest said a name or a phone number (`name_said`, `number_known`, `names_a_phone_number`, and for the agent's sentence `asks_for_a_phone_number`): whole words or a spelled name; the caller ID, or the last digits of a turn that names them as a number to call, in E.164. `state.py` keeps the words and numbers of the call, writes the number the guest gave into `slots` itself and drops an unsaid name or number a model writes; `guards.py` refuses `create_reservation`, `draft_order` and `create_callback` with one, or under another number than the one in `slots` |
| `consent.py` | the yes detector (`is_yes`), shared by `guards.py` and `evals/recorder.py`; the answer to a consent question (`consent_answer`: `yes`, `no` or `unclear`); the allergy question is gone since 15.11.2026 (Maxi, L13) |
| `recording.py` | consent to the recording of a call (T-11.3, L2): the question of U1, what the code says around it, and `settle` and `withdraw`, which log the answer, write the row and set `state.recording`; nothing here may cost a call. The words are in `consent.py` (`recording_answer`, `stops_recording`) |
| `intent.py` | what the guest called for, pickup or table, heard in their own sentence **before** the model (`heard`); `state.py` keeps the first wish of a call as `intent` until a draft exists |
| `llm.py` | Modellanbindung, austauschbar, mit Token-Zählung |
| `messages_llm.py` | the same contract over the Messages API of Claude models (T-5.3); `client_from_settings` sends a `claude-*` name here, every other name to `llm.py` |
| `warm_up.py` | `ModelWarmUp`: at the start of a call the AI takes, one request in a thread of its own (what a call's first turn begins with, one token back, nothing of a caller; a delivery wish in the first sentence shares it up to the answer format) wakes a model server of our own that sleeps and leaves that beginning in its prompt cache (#1105); at most one at a time, none while the model answered lately, only to a server in the house; it writes nothing into the call and no turn waits for its thread. `ring` holds the call's first sentence, which answers the line, until the model answered or the ring's limit (`handler.py` `RING_SECONDS`, #1182). `telephony/app.py` hands it to `handler.py` |
| `outcome.py` | outcome and intent of a call from the state, shared by `sim/session.py` and `telephony/handler.py` |

**Why our own core?** Evals need it, the simulator needs it, the shadow measurement needs it, and since D7 (decided 07.10.2026) it also runs in operation, called by the voice layer (docs/20 §2). Test and operation are identical.

### `telephony/` – der einzige Ort, der den Anbieter kennt
| Datei | Verantwortung |
|---|---|
| `port.py` | the interface in two protocols: `CallEvents` (`on_call_started`, `on_user_turn`, `on_dtmf`, `on_call_ended`) and `TelephonyPort` (`caller_id`, `say`, `transfer`, `hangup`, `start_recording`); since T-10.4 with `on_silence` and `on_voice_failure`, and `say` takes whether the sentence may be interrupted (docs/20 §4); since T-10.5 `TelephonyPort.expect`, the key terms for the speech engine (docs/20 §6); `TelephonyPort.speak_now` sends what was said so far at once, so the outage sentence plays before the team number is read behind it (#754 follow-up, docs/20 §5) |
| `handler.py` | provider-neutral call handler (T-1.13): opens the call log, says the AI disclosure, sends the call straight to the team in `paused` and `shadow`, runs each turn through `agent/loop.py`, transfers when the state says so, or says goodbye (unless the agent just did) and hangs up, closes the call log; every failure ends with the outage sentence and a transfer |
| `adapters/fake.py` | Testadapter, spielt Anrufe aus Dateien ab |
| `app.py` | the process of the service `voice` (T-1.11, docs/20 §2): one call handler for the tenant of `TENANT_NAME`, a call session per connection with its own ear and mouth (picked by the name in `.env` from `adapters/speech_engines.py`: `whisper`, `piper`, the drill pair `fake`), and the endings the dialplan asks for. Refuses to start without token, own number, engines or model, with a model host not in `VOICE_MODEL_HOSTS`, with an engine it cannot load, with the team on its own number, or outside dev and test with the drill engines, a Claude model, `VOICE_EAR_MEASURE` or a turn end below 0.7 s (`VOICE_TURN_END_SECONDS`). Since T-1.11 part 2 each engine runs once at start, a `Watchdog` ends the process when an engine call hangs (only the time it works counts, 30 s; a load 120 s; started before the engines load), and the call handler's database sessions end a statement after `DB_TIMEOUT_MS` (`db.bounded_sessions`), less for a tool the model calls when its turn has less left (`db.bounded_by`). Started by uvicorn with `--factory` |
| `session.py` | call session of the own voice layer, one per call (T-10.4, docs/20 §4): one worker and one queue, feeds the ear, decides what is the caller's turn, plays what the core says through the mouth; keeps a read-back uninterrupted and its answer behind it, drains speech before a transfer or hangup, buffers the keypad, counts silence, turns a failure of ear or mouth into `on_voice_failure`. `Lines` is the `TelephonyPort` over all sessions; `broken` turns a line that cannot go on into a failure of the voice layer (T-1.11). Knows no engine and no telephone system |
| `speech.py` | the ports of the voice layer (T-10.4): `Ear` (speech-to-text, reports `Heard`), `Mouth` (text-to-speech) and `Line` (the caller's leg: answer, play, flush, transfer, hangup) |
| `recording.py` | the file of a call the AI takes (T-11.3): one WAV, the caller left and the AI right, written by its session from the caller's yes to the handover. A team leg is the dialplan's (`deploy/asterisk/conf/extensions.conf`) |
| `adapters/asterisk.py` | media channel of Asterisk: the wire format (T-10.1), `call_of` (which call a connection is, from the variables `MEDIA_START` reports) and `MediaLine` (T-1.11), the `speech.Line` on one connection: answers with the first sentence, reports a sentence played by its own mark, keeps at most about 6 s unplayed at Asterisk because a full queue drops audio and still reports the mark behind it, records the ending for the dialplan before `HANGUP`. Checked against frames recorded from Asterisk 22.11.0 (22.10.1 behaved the same) (`api/tests/fixtures/asterisk_media_*.jsonl`). Standard library only |
| `drill.py` | kit of the outage drills (T-1.11): starts the product's `asterisk` and `voice` against a stand-in for the router (`deploy/asterisk/drill/`), places one call per drill, kills, stops or freezes `voice` and stops the database, and judges from the containers' output whether the team rang and how fast. `scripts/voice_drill.py` is only its entry. Standard library only |
| `audio.py` | test tones in raw call audio: make one, find its frequency and how long it sounds (T-10.1). Standard library only |
| `probe.py` | measuring endpoint of the spike T-10.1: stands where `voice` will stand, plays a tone per dialed extension, reacts to keys, logs every control frame. Plain ASGI, no database, no settings. Driven by `spike.py`; the Asterisk configuration of the spike is `deploy/asterisk/` (docs/20 §10) |
| `spike.py` | kit of the spike T-10.1: starts the test PBX, the scripted softphone and the probe as containers, places the calls and judges them from the probe's logs and the softphone's recordings. In `telephony/` because it drives the PBX; `scripts/voice_spike.py` is only its entry. Standard library only |
| `speech_bench.py` | bench of the spike T-10.3, runs inside the image of `deploy/speech/`: downloads the open engines' model files, speaks the sentences of a plan with every voice, sends them through the band of a telephone line (`telephone`), lets every ear transcribe them and writes what was heard with the timings. Judges nothing and knows nothing of the menu. The only file here that needs numpy; the engine packages are imported where they are used and live in that image only |
| `speech_spike.py` | kit of the spike T-10.3: names the candidates (ears, voices), builds the plan from the eval files, runs bench and judge (`evals/heard.py`) as containers, the last two without a network, and prints the tables and the pick. With `--orders` the plan holds spoken orders of several dishes instead, each judged as one order. `scripts/speech_spike.py` is only its entry. Standard library only |
| `key_terms.py` | dish names as key terms for an ear: `spoken_name` (a name without its number of pieces) and `terms_that_fit` (the leading terms under an ear's token limit), for `handler.py`, `adapters/stt_whisper.py` and the T-10.3 kit; its own file so `voice` loads no spike kit. Standard library only |
| `adapters/stt_<engine>.py` | one speech-to-text engine each (docs/20 §2). `stt_whisper.py` since T-10.5: `SegmentingEar`, the silence detector that turns an engine which only transcribes into an `Ear` (partials while the caller speaks, the end of an utterance after 704 ms of silence, on a thread of its own), and `Whisper`, the engine loaded once per process. Its packages are imported where they are used and live in the image of the voice service |
| `adapters/tts_<engine>.py` | one text-to-speech engine each (docs/20 §2). `tts_piper.py` since T-10.5: a Piper voice as a `Mouth`, converted to the rate of the line |
| `adapters/speech_engines.py` | the engines by their name in `.env` (`EARS`, `MOUTHS`, Codex on PR #298): each entry loads its engine once per process under the watchdog, runs it once, and returns what makes the ear or mouth of one call; a model file the loader names is checked before the engine's package is imported |
| `watchdog.py` | `Watchdog`, which ends the process of `voice` when an engine call or load hangs (Compose starts it again), and `WatchedMouth`; started by `app.py` before the engines load |
| `adapters/fake_speech.py` | fake ear, mouth and line for tests (T-10.4): the ear says what a test tells it, the mouth returns the sentence as its audio, the line records what it was asked to do |
| `router.py` | the doors of `voice` (T-1.11): `/media`, Asterisk's media channel, one WebSocket per call, its session made at `MEDIA_START` (a connection that names no call, or a call that is live, is refused), frames to the call's `MediaLine` and out through one writer that closes a connection which stalls for 2 s; `/calls/{id}/ending`, what the dialplan asks when our leg is gone. Both want the media token as Basic credentials |

The port has two directions (T-1.13): `CallEvents` is what the media side of the voice layer reports (`on_call_started`, `on_user_turn`, `on_dtmf`, `on_call_ended`), implemented once by `handler.py`; `TelephonyPort` is what we make the line do (`caller_id`, `say`, `transfer`, `hangup`, `start_recording`), implemented by each adapter. Calls are named by the session id of the media side (`calls.external_session_id`). `start_recording` is called nowhere before the legal check in docs/09. `fake.py` reads the eval case format (docs/08 §1) plus customer entries with `dtmf` or `hangup`, so every case in `evals/cases/` plays as a phone call. The speech engines are the planned files left (T-10.5).

**Rule:** a different speech engine changes one file in `adapters/`, its name in `adapters/speech_engines.py`, and `.env`. A different access (the pilot's router or a SIP trunk) changes the Asterisk configuration under `deploy/asterisk/` and `.env`. Nothing else.

### `tools/` – dünne HTTP-Hülle
Ein Modul je Endpunkt, jeweils fünf bis fünfzehn Zeilen: Request parsen, `domain` aufrufen, Hülle zurück, Dauer loggen. **Keine Fachlogik hier.** Wenn ein Tool wächst, ist die Logik in `domain/` falsch abgelegt.

### `events/` – der kalte Pfad
- `outbox.py` — Ereignis schreiben (in derselben Transaktion wie der Fachvorgang)
- `dispatcher.py` — alle paar Sekunden: `pending` lesen, an n8n senden, `sent` oder Wiederholung mit Backoff, nach N Versuchen `failed` plus Alarm
- `types.py` — `order.confirmed`, `reservation.confirmed`, `callback.created`, `order.handover_failed`, `daily.report`, and the pushes to owner and `ops` `team_phone.changed`, `day_hours.changed`, `call_mode.changed` (#588), `admin_pin.wrong` (#827 F4), `operator_access.changed` (a setup link, a PIN set or devices signed out by the operator, #811); `KITCHEN` nennt die Ereignisse, die die Druckbrücke abholt statt n8n (T-4.6)

### `kitchen/` – Eingang der Druckbrücke (T-4.6)
- `router.py` — `POST /v1/kitchen/claim` und `/ack`, eigenes Token `KITCHEN_BRIDGE_TOKEN`, dünne Hülle um `domain/ordering/handover.py` (Abholen, Rückmeldung, Wächter)

### `ops/` – Eingang des Operator-Dashboards (#571)
- `router.py` — `GET /v1/ops/status` and `GET /v1/ops/figures` (the week's four figures and their course), own token `OPS_TOKEN`, reached only over the stack's internal `ops` network; thin shells around `domain/status/overview.py`. `GET /v1/ops/calls` (one business day's calls) is guest data: it also needs a reason and the operator's account (`core/auth.py` `require_ops_reason`) and goes through `domain/calls/log.py` `calls_for_support`. `GET /v1/ops/access` and the post routes `/access/pin/show`, `/access/pin`, `/access/sign-out`, `/access/setup-link`, `/call-mode` and `/team-phone` show a secret or change the restaurant: reason and account as above, and `_customer`, which refuses a stack whose restaurant is not the customer the dashboard names; shells around `domain/operator.py`, bodies in `schemas/ops.py`

### `site/` – the public site, an app of its own (#892, docs/06 §10, docs/13 §9)
Run from the API's image as `uvicorn api.site.app:app --port 8003`. No database, no session, no secret; it imports neither `api.config` nor `api.db` nor anything of the domain. Its stylesheet, scripts and fonts sit in `gui/static/` beside those of the operations view (`site.css`, compiled `site.js`, `anfrage.js`, `site-logic.js`, `fonts/`).
- `config.py` — `SITE_LOGIN_URL`, `SITE_CONTACT_EMAIL`, `SITE_INQUIRY_ACTION`: each optional and checked at start; a part of the page that lacks its value is switched off, not shown dead. `SITE_PREVIEW` (on by default) greys the sign-in, closes the form and marks every page `noindex, nofollow`; `SITE_LEGAL_DIR` names the folder outside the repository the legal texts are read from
- `app.py` — `create_app`: `/`, `/anfrage`, `/impressum`, `/datenschutz`, `/robots.txt`, `/health`, `/static`, and `/tablet-demo` when its folder is built; a page of the site for every unknown address (404); the CSP and the other headers on every answer, the CSP also as a meta tag in every page. `scripts/site_export.py` writes the same answers as plain files for a static host
- `tablet-demo/` — the tablet demo, generated by `scripts/demo/tablet_demo_build.py` and not committed (docs/06 §11); the seed, the build and the route manifest live in `scripts/demo/` (`tablet_demo_data.py`, `tablet_demo_build.py`, `tablet_demo_routes.py` with `tablet_demo_routes.json`), its stylesheet is `gui/static/tablet-demo.css`
- `gui/ts/demo-board.ts`, `demo-sheets.ts`, `demo-backend.ts` — the fake backend of the tablet demo, browser code compiled to `gui/static/demo-board.js`, `demo-sheets.js` and `demo-backend.js` (docs/06 §11): the visitor's restaurant with the markup of the board, the sheets and the filters of the pages (B3), and the replacement of `XMLHttpRequest`, `fetch` and `EventSource`; tests `tests/demo_board.mjs`, `tests/demo_sheets.mjs`, `tests/demo_backend.mjs` (run by `test_tablet_demo_build.py`)
- `content.py` — the three example calls, the kinds of business, `DEMO_PATH` (the tablet demo, `/tablet-demo`; `None` switches the hero action and the demo section off)
- `waves.py` — path data of the three sound waves, drawn on the server
- `templates/` — `base.html`, `landing.html`, `anfrage.html`, `legal.html`, `notfound.html`; no script or style of its own
- Browser code: `gui/ts/site.ts` (call card, pause of what is off screen), `anfrage.ts` (form checks), `site-logic.ts` (the logic, run by node in `api/tests/site_logic.mjs`)

### `dashboard/` – the operator dashboard, an app of its own (#571, docs/23 §5)
Run from the API's image as `uvicorn api.dashboard.app:app`, with its own database (`OPERATOR_DATABASE_URL`) and migrations (`db/dashboard/`). It never imports `api.config` or `api.db`, which build a customer stack's settings and connection (`api/tests/test_dashboard_login.py` checks it); from the customer side it uses only `core/` helpers that read no settings and `domain/access/hashing.py` and the wait rule of `domain/access/sessions.py`.
- `config.py` — its settings: `ENV`, `OPERATOR_DATABASE_URL`, `OPERATOR_PROXY_SECRET` (refused at start outside dev and test when weak), `OPERATOR_ORIGIN` (the dashboard's own address, which passkeys are bound to; refused at start outside dev and test when missing), `OPERATOR_PUSH_URL` and `OPERATOR_PUSH_TOKEN`, `OPERATOR_METRICS_DIR` (the folder of the recorded eval and measurement results), `OPERATOR_INTAKE_DIR` (the private volume of menu uploads, #572)
- `db.py` — engine and request session of the operator database; `app.py` refuses a superuser role at start outside dev and test (#827 F5)
- `models.py` — accounts, recovery codes, sessions (with the last second factor's time), passkeys, their challenges, devices, failures per address, the operator's own audit
- `totp.py` — RFC 6238 codes, standard library, a code never taken twice
- `passkeys.py` — WebAuthn with `py_webauthn`: challenges (one holder, one purpose, single use, five minutes), registration and assertion against `OPERATOR_ORIGIN`, the signature counter; no FastAPI, the only module that imports `webauthn`
- `text/` — the dashboard's words, one module per page (`DE` and `EN` tables, keys `<page>.<name>`), merged into one `Catalog` by `text/__init__.py`; `app.py` sets the language of a request from the cookie `ops_lang` and `POST /language` changes it (`api/tests/test_i18n_dashboard.py` walks every key in both tables)
- `results.py` — the dev tools' eval and measurement tables: two files of `docs/metrics/` read from `OPERATOR_METRICS_DIR`, bounded, never written; no FastAPI
- `push.py` — the one place the dashboard sends a push from: a changed factor to the `ops` topic, queued in `operator_pushes` by the request (`queue`) and posted by a sender thread of the dashboard's process (`deliver_once`, the outbox pattern of `events/`, retried with the outbox's waits and never dropped); without `OPERATOR_PUSH_URL` and `OPERATOR_PUSH_TOKEN` the rows wait (#827 F3)
- `access.py` — sign-in (password plus passkey, TOTP or recovery code), waits, sessions (30 minutes idle, 12 hours), step-up (a second factor of the last five minutes), the changes of a factor with the rule "TOTP or two passkeys", account creation and the break-glass reset; no FastAPI
- `customers.py` — the registry of customers (key, address of the stack's ops API, its `OPS_TOKEN`) and `overview`: every stack's `GET /v1/ops/status` at once, each answer checked as input from outside and turned into one row; `detail` (one stack's status and week) and `calls` (one business day, with the reason and the account) ask through the same `_fetch` and `_at_once`; `step` reads a form of the manage page into one request (or none) and `manage` sends it with the reason, the account and the customer's key, the answer (`StackAccess`: the state after the step, a shown PIN, a new link) checked like every other; no FastAPI
- `app.py` — the pages: `/login`, `/logout`, `/` (the customer list), `/customers/rows` (its rows for the refresh, which does not keep the session alive), `/customers/<key>` (one customer: state, figures, menu status) and the posts `/customers/<key>/calls` (guest data: step-up, reason, both audits) and `/customers/<key>/manage/<step>` (both PINs, devices, setup link, call mode, team number: step-up, reason, both audits, a secret shown once, a changing form taken once by its page's token), `/factors` (passkeys and TOTP), `/step-up`, the menu review `/customers/<key>/intakes/<id>/review` (POST: save, add, load, spread) and `.../review/import` (check and import, behind step-up), the `.../options` routes that hand a ceremony its challenge, `/health`; CSRF, cookies, the proxy check, and `require_step_up`, the one dependency before a dangerous action, and `require_factor_step_up` before a change of the operator's own factors (a passkey step-up once the account has a passkey, D37)
- `intakes.py` — menu intake (#572 PR 1, docs/23 §9): an upload judged by its first bytes, streamed to the intake's folder under a random id with the 20 MB cap, the 40-file cap under the intake's row lock, the sanitiser's result files read back, only its PNG pages handed out, removal and `prune` (14 days untouched, folders no live intake owns) in a thread of the dashboard's process; no FastAPI, never parses a file. Its partner is `deploy/sanitiser/sanitiser.py`, which writes the folder protocol down
- `review.py` — menu review (#572 PR 3): the draft rows beside each sanitised page (`menu_intakes.draft`, migration `op009`), every price unconfirmed until the operator confirms it (a tick counts only for the price and dish number the page showed, for an option also its group and name: a price or row edited or typed in the same post stays open, and an older tab keeps a tick only for its unchanged row, checked on the server, #1272), loading of the extraction's CSV files, one option for many dishes, the stack's dry-run findings placed on the rows,; the import goes through `_import_set` of `app.py`; no FastAPI
- `cli.py` — `python -m api.dashboard.cli add|reset <name>` and `customer-add <key> <url>|customer-remove <key>|customers` on the operator host
- `templates/` — the pages; scripts only as files, compiled from `api/gui/ts/` (`passkey.js` runs the passkey ceremonies on the sign-in, step-up and factors pages, `intake.js` sends each menu file as its own raw POST with the CSRF token as a header), beside the two of the operations view (`htmx` for the list's refresh, `base.js` for "Show" beside the password), no inline script

### `printbridge/` – die Druckbrücke im Lokal (T-4.6)
Eigenständig, nur Standardbibliothek, kennt keinen Code aus `api/` und spricht mit dem Server nur über HTTPS. Läuft auf einem Rechner im Lokal (`printbridge/README.md`).
- `bridge.py` — Durchlauf: abholen, drucken, ins Protokoll, zurückmelden; `--test` für einen Probebon
- `escpos.py` — Bonlayout als ESC/POS (PC858, 48 Zeichen), Korrektur oben, Hinweis fett, keine Telefonnummer
- `transport.py` — Netzwerkdrucker (TCP 9100 mit Statusabfrage) oder Windows-Warteschlange (pywin32, wartet bis gedruckt)
- `state.py` — Druckprotokoll: welche Bestellung in welcher Revision gedruckt ist, gegen doppelte und veraltete Bons
- `client.py` — `/v1/kitchen/*`, nur https außer localhost
- `install.ps1`, `run.ps1` — Windows only (T-9.6): `install.ps1` installs or removes the program for the signed-in user and registers the task at logon, `run.ps1` keeps one program running
- `requirements-build.txt` — build-time pins of `.github/workflows/printbridge.yml`, no runtime dependency

Outbox statt direktem Aufruf: Fällt n8n aus, ist die Bestellung trotzdem gebucht und die GUI zeigt sie. Das Ereignis wartet, bis n8n zurück ist. Kein Vorgang geht verloren, keiner wird doppelt gesendet.

### `jobs/`
- `cold_path.py` — Prozess des Dienstes `dispatcher`: Dispatcher Richtung n8n plus Wächter für den Küchenbon in eigenem Faden (T-4.6), damit ein hängendes n8n die rote Karte nicht verzögert; steckt beide zusammen, damit `events/` die Fachlogik nicht kennen muss. Also runs `close_left_open_calls` (`domain/calls/end.py`, #545) in a thread of its own every five minutes
- `retention.py` — deletion job after docs/03 "Löschkonzept" (T-11.2): `purge(session, now)` strips the personal fields whose period is over and logs one line per pass; `cold_path.py` runs it in a thread of its own every `RETENTION_INTERVAL_SECONDS`, `python -m api.jobs.retention` runs one pass by hand
- `data_requests.py` — requests of data subjects by hand on the server (T-11.8, docs/09 §2): `python -m api.jobs.data_requests log|open|extend|find|erase|object|answer`; stdout is the copy or the lines of the erasure ledger, written before the commit
- `provision.py` — a new customer's tenant in its stack (#573): `python -m api.jobs.provision create <customer.json> [--dry-run]` prints one JSON report with the setup link, `check` lists what is still missing
- `offboarding.py` — a leaving customer's export (#576): `python -m api.jobs.offboarding export <folder> --key <key>` writes the menu in the import format of docs/14, orders, positions and reservations as CSV (cents, local time) and a manifest with checksums, in one read-only transaction; `scripts/remove_stack.py` runs it in the stack and removes nothing without it
- `gui_access.py` — the operator's side of the restaurant's login on the stack itself (#570; the dashboard takes the same steps over the ops API since #571, and this still works while it is down): `python -m api.jobs.gui_access link|devices|sign-out|pin [--admin]`
- `price_check.py` — Abgleich Kasse gegen Agent-DB (T-4.9)
- `daily_report.py` — daily report as an outbox event `daily.report`. Built with T-11.6: from `REGISTER_REPORT_HOUR` local time, once per business day, how many orders of earlier days nobody marked „In Kasse eingegeben“ (L18), none when all are marked, and again an hour after one the dispatcher gave up on; `cold_path.py` runs it in a thread of its own every five minutes. The day's key figures follow with T-8.3
- `monitor.py` — alarms and the day report for the operator (T-8.3, docs/13 §5): every 5 minutes in `cold_path.py`, per tenant, the model cost of the business day above `ALARM_COST_PER_DAY_CENTS`, at least `ALARM_ERROR_CALLS_PER_HOUR` error calls in the last hour, the last `ALARM_NO_AUDIO_CALLS` calls all without caller audio (#651), events to n8n that failed in the last hour (kitchen slips go to the print bridge and are left out), `voice` not answering and Asterisk not registered (with `VOICE_URL`), the print bridge silent, no `backup.done` for `ALARM_BACKUP_HOURS`, and from `MONITOR_REPORT_HOUR` the previous business day in one line. Posted straight to the push server, topic `ops`, not through n8n (n8n down is one of the outages it reports); the audit log (`monitor.alarm`) remembers what was sent, a failed post goes out on the next pass; every pass ends with its row in `job_heartbeats`, which `/health` reads to answer 503 (cause `dispatcher_silent` in the API's log) after `SILENT_SECONDS` (repo audit of 13.12.2026)
- `holidays.py` — holiday suggestions (T-9.5): every `INTERVAL_SECONDS` in `cold_path.py`, per tenant with `service_config.holiday_region`, the holidays of the next 60 days without a row in `special_days` as `suggested` (`domain/status/holidays.py`); `python -m api.jobs.holidays` runs one pass by hand

### `gui/`
- `router.py` — Seiten und HTMX-Fragmente
- `language.py`, `text/` — the display language (docs/06 §12): `use_language` is the router dependency that reads the cookie `lang`, `text/` holds the German and English tables, one module per page group; `api/tests/test_i18n_gui.py` walks every key
- `sse.py` — Ereignisstrom für Live-Updates (neue Bestellung, Rückruf, Modus)
- `session.py` — `require_gui_session`, a dependency of every route of the view and the console: no session goes to the sign-in, a locked one may read and goes to the PIN page on a change, every change must come from this site; the session cookie; `require_admin` for the owner's part of the admin area (the admin PIN on this device, else its page)
- `access.py` — the sign-in, setup link, PIN and admin PIN pages (`/gui/anmelden`, `/gui/einrichten`, `/gui/entsperren`, `/gui/inhaber`), plain forms with the CSRF token as a field
- `dev.py` — router of the simulator console (`/gui/dev/console`), mounted by `mount_gui` only when `ENV=dev`; keeps the open calls in the process, the logic stays in `sim/session.py` (the one place where `gui` imports `sim`, because the console is the simulator page)
- `calls_view.py` — the words and numbers of the call list `/gui/anrufe` (T-8.7): outcome, intent and line note in German, the number cut, the three filters; rows from `domain/calls/log.py`
- `delivery_view.py` — the words and form fields of the tab `/gui/lieferung` (#571): the zones as rows with amounts in euros, a zone's form with what holds or what was typed and refused, the fields handed to `domain/delivery/owner_zones.py` as text; it reads no amount and checks nothing
- `menu_view.py` — the words of the tab `/gui/menue` (#571): the rows with amounts in euros, the three fields of the address (`q`, `hinweis`, `seite`) read leniently, the links of the pages; the dishes and both notes come from `domain/menu/listing.py`
- `hours_view.py` — the words and form reading of the tab `/gui/zeiten` (#571): the week as rows, a weekday's form with what holds or what was typed and refused, the fields turned into `weekly.Span`s (`typed_spans`, `hhmm`), the coming special days and the guests to call; every hour from `domain/status/weekly.py` and `staff_changes.py`
- `form_view.py` — the faults of a refused form of the owner's tabs by field (#821): the list above the form with each field's name and link; the marks beside the fields are the macros of `templates/fragments/_fehler.html`
- `templates/` — `base.html`, `betrieb/`, `admin/`, `fragments/`
- `static/` — Pico.css, HTMX lokal, eigene Töne; served with `Cache-Control: no-cache` (`__init__.py`), so the browser asks again on every use
- `static/raumplan.js`, `raumplan-geometry.js`, `raumplan.css` — the floor plan editor (T-3.11): drag in the browser, each finished step saved through `/gui/raumplan/bereiche`; the geometry (seat rule, upright labels, copies, the conversion to the server document) has no page and is tested in node (`test_gui_floor_plan_geometry.py`)
- `ts/` — TypeScript sources of the browser code (docs/22 "Browser code in TypeScript"): `npm run build` compiles `ts/<name>.ts` to `static/<name>.js`, which is committed and never edited by hand; so far `raumplan-geometry`
- `dev/console.html` — der Simulator als Webseite, nur in `ENV=dev`

### `sim/` – das Text-Telefon
- `cli.py` — Gespräch im Terminal: du tippst den Kunden, der Agent antwortet, Tool-Aufrufe werden angezeigt
- `replay.py` — spielt ein Transkript aus `evals/cases/` ab
- `session.py` — die gemeinsame Mechanik beider Eingänge: Anruf-Zeile öffnen und schließen, Zustand halten, Tool-Protokoll und Ausgabe
- `scripted_llm.py` — regelbasierter Modell-Ersatz bis T-2.4: erkennt Reservierung, Abholung und Lieferung aus `prompts/system_v3.md`, rät nie, meldet Unverstandenes an die Leiter
- `scripted_order.py` — der Abholfluss des Modell-Ersatzes: Gerichte, Pflichtoptionen, Name, `draft_order`, vorlesen, `confirm`; what a card number is on the open allergy question it takes from the active menu (`MenuNumbers`, handed in by `session.py`), not from the import grammar
- `noise.py` — verrauscht Eingaben absichtlich (Buchstabendreher, abgeschnittene Wörter), um die Leiter zu testen
- `selftest.py` — the self-test of a stack (#574, docs/13 §8): `python -m sim.selftest [--print-slip]` checks health, database at head, configuration, menu, a simulated reservation and, when asked, the print path; "connected" or the first failing check, with its exit code. In `sim/`, not `jobs/`: it drives a call through the agent, and `jobs/` sits below `agent/`
- `selftest_call.py` — the self-test's reservation call: a test call (`calls.is_test`, migration 039) in which the scripted model books a table for two through `confirm`; the tablet's day list and its event stream must see it, the outbox must not. A failed call is rolled back; a passed one is committed, shown as a TEST card on today's tablet for `--card-seconds`, then deleted with its rows

Damit gibt es den **Durchstich ohne Telefon**: Terminal → Agent → Fachlogik → DB → Tablet zeigt die Bestellung. Everything is testable without a telephone.

### `evals/`
- `runner.py` (Lauf, Wegwerf-Datenbank, CLI), `judge.py` (Abgleich mit dem Datenbankzustand), `recorder.py` (Beobachter am Modell für geratene Positionen und `confirm` ohne Ja), `report.py` (JSON, Markdown, Vergleich mit dem letzten Lauf), `scratch_db.py` (Wegwerf-Datenbanken, auch für die Tests) — siehe 08
- `heard.py` - judges what a speech-to-text engine heard against what was said: a number sentence by the rule that resolves it on the phone (`number_eval.resolve`) as right, asked or silently wrong, a dish name letter by letter. Knows no engine; written for the spike T-10.3, the audio evals of T-10.7 judge the same way
- `voice.py` — the audio evals (T-10.7, docs/08 §8): the cases spoken and heard by the service's engines, played by the same runner (its `hear` hook into `sim/replay.py`), the hard checks for a confirm after noise and a yes inside the read-back on a real call session
- `menu_intake/` — the measurement of the menu extraction (#572 PR 4): `python -m evals.menu_intake.score <extracted menu_items.csv> <true menu_items.csv>`; real menus and results stay outside the repo
- `menu/` — Evalkarte im Importformat (docs/14), Testdaten
- `cases/<bereich>_<nr>_<name>.json` — optional `now`, `caller_id`, `sold_out`, `repeat_confirm`, `pending` (bekannte Lücke mit Aufgabe, docs/08 §3)

---

## 3. Bauplan je Modul

| Reihenfolge | Modul | Warum jetzt | Stufe |
|---|---|---|---|
| 1 | `core/` | alles andere braucht die Hülle und das Logging | 0 |
| 2 | `models/` + Migration 001 | ohne Tabellen keine Fachlogik | 1 |
| 3 | `domain/status/` | kleinstes Modul, erster echter Test | 1 |
| 4 | `domain/reservations/` | Vehikel für den Durchstich | 1 |
| 5 | `domain/callbacks/` | Eskalation muss vom ersten Tag funktionieren | 1 |
| 6 | `domain/ordering/confirm` + `events/` | ein `confirm`, das für alles gilt | 1 |
| 7 | `tools/` für die Stufe-1-Tools | the HTTP contract stands (docs/04); not on the call path of the own voice layer (docs/20 §2) | 1 |
| 8 | `agent/` + `sim/` | **erstes Gespräch im Terminal** | 1 |
| 9 | `gui/` Betrieb v0 | die Reservierung wird sichtbar | 1 |
| 10 | `telephony/port` + `fake` | interface stands before the first real adapter | 1 |
| 11 | `telephony/adapters/asterisk` | media adapter of the own voice layer, T-1.11 after T-10.4 (D1 is decided: no platform vendor) | 1 |
| 12 | `domain/menu/numberwords` + `search` | Herz von Stufe 2, isoliert testbar | 2 |
| 13 | `domain/menu/importer` + `domain/ordering/` komplett | Bestellung ende-zu-ende | 2 |
| 14 | `evals/` vollständig | Gate G2 braucht Zahlen | 2 |
| 15 | `domain/delivery/` + `domain/customers/` | Stufe 3 | 3 |
| 16 | `jobs/` | Löschfristen vor echten Daten, Berichte für den Betrieb | 3–5 |

---

## 4. Tests je Modul

| Modul | Testart | Ohne DB? |
|---|---|---|
| `numberwords`, `normalize`, `pricing`, `readback`, `phone`, `ladder`, `escalation` | reine Unit-Tests, hunderte Fälle, Millisekunden | fertig |
| `domain/*` mit DB | Tests gegen Test-Postgres, Fixtures aus `seed.py` | offen |
| `tools/` | HTTP-Tests, prüfen nur Hülle und Auth | offen |
| `agent/` | mit Fake-LLM (vorgegebene Antworten), prüft Loop und Dispatch | fertig |
| `events/` | Outbox schreiben, Dispatcher gegen Fake-n8n, Retry-Verhalten | offen |
| `telephony/adapters` | against the fake adapter; later against recorded media events and fake speech engines (docs/20) | fertig |
| `dashboard/` | `totp.py` against the RFC 6238 test values without a database; the login, CLI and migrations against a scratch operator database, the customer registry, the list, a customer's page, its call list and the dev tools' call log against stacks played by a mock transport, the result tables against files in a scratch folder, the read-only rule of `/dev` against the route table; passkeys, step-up and the factor changes with a software authenticator whose answers the tests bend (`api/tests/passkey_device.py`), the ceremonies themselves once in a real browser with a virtual authenticator (`api/tests/test_dashboard_*.py`) | fertig |
| Ende-zu-Ende | `sim/replay` gegen echte API mit Test-DB | offen |

**Ziel:** Die schnellen Tests laufen bei jedem Speichern, die DB-Tests vor jedem Commit, die Evals vor jedem Merge.

---

## 5. Eine Datei, eine Verantwortung

Faustregeln, die Claude Code beim Anlegen anwendet:
- Über 300 Zeilen → aufteilen
- Zwei Gründe, die Datei zu ändern → zwei Dateien
- Ein Modulname, der „und" enthält → zwei Module
- `domain/` importiert `fastapi`, `httpx` oder `jinja2` → falsche Schicht
- Ein Anbietername außerhalb von `telephony/` → Verstoß
