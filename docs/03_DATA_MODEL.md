# 03 – Datenmodell

> PostgreSQL 16. Jede Änderung als Alembic-Migration, `up` und `down` getestet.

---

## Grundregeln

- **Geld** immer `INTEGER` in Cent. Kein `FLOAT`, kein `NUMERIC` mit Nachkommastellen im Code.
- **Telefonnummern** als E.164-Text (`+4972215551234`), beim Eingang normalisiert.
- **Zeiten** als `TIMESTAMPTZ` in UTC. Anzeige in `Europe/Berlin`.
- **IDs** als `UUID` (`gen_random_uuid()`), außer bei Menüpositionen: dort zusätzlich die **Kartennummer** als eindeutiger fachlicher Schlüssel.
- **Mandantenfähig**: jede betriebsbezogene Tabelle trägt `tenant_id`. Aktuell genau ein Mandant, aber das Schema bleibt offen.
- **Weich löschen** bei allem, was ein Vorgang ist (`deleted_at`). Hart löschen nur bei personenbezogenen Daten nach Frist.
- Jede Tabelle hat `created_at` und `updated_at`.

---

## Stufe 1 – Reservierung

### `tenants`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| name | TEXT | „<Firmenname>" |
| timezone | TEXT | `Europe/Berlin` |
| customer_key | TEXT NULL, unique | the key provisioning created the tenant with and the name of the customer's stack (#573, D32, migration 035): lower case words joined by single hyphens, at most 32 characters (CHECK); empty on tenants made before, which provisioning never touches (`domain/provision.py`) |

### `service_config`
Eine Zeile je Mandant. Der Live-Schalter des Betriebs.

| Feld | Typ | Bemerkung |
|---|---|---|
| tenant_id | UUID PK FK | |
| call_mode | TEXT | `shadow` / `overflow` / `primary` / `paused`: the mode the team chose last. What holds at a given moment also depends on `call_mode_windows` and `call_mode_chosen_at` (`domain/status/mode.py`, T-8.1); `paused` beats every window |
| call_mode_chosen_at | TIMESTAMPTZ NULL | when the team last chose a mode on the tablet's switch (T-8.1, migration 013). A window that began after it holds, the tap holds against one that began before. Pause and resume leave it; NULL until the first tap, so every window holds |
| delivery_enabled | BOOL | Schalter „Lieferung pausieren" |
| pickup_enabled | BOOL, default true | switch for pickup, as for delivery (T-3.10) |
| reservations_enabled | BOOL, default true | switch for reservations (T-3.10) |
| pickup_wait_standard_minutes | INT, default 30 | standard wait for pickup; a restart keeps it (T-3.14) |
| delivery_wait_standard_minutes | INT, default 60 | standard wait for delivery; a restart keeps it (T-3.14) |
| pickup_wait_today_minutes, delivery_wait_today_minutes | INT, NULL | today's wait, set by the stepper or the typed field; read only through `domain/status/waits.py` |
| pickup_wait_today_until, delivery_wait_today_until | TIMESTAMPTZ, NULL | when today's wait ends, the end of the business day; past it the standard holds and nothing has to run; a check keeps value and end together |
| team_phone | TEXT | Durchwahl für `transfer_to_team`, the standard |
| team_phone_today / team_phone_today_until | TEXT / TIMESTAMPTZ, NULL | a number the staff set for today and the end of the business day it holds to (#570 b, migration 033); a check keeps both together; read only through `domain/status/staff_changes.py` `team_phone_at` |
| max_call_seconds | INT | Kostenbremse, Default 420. The phone line reads it with the routing at the start of every call, the text phone, the dev phone and the evals when their session starts, and each ends the call by it (`domain/calls/routing.py`, `telephony/handler.py`, `sim/session.py`); a change applies from the next call. The setting `MAX_CALL_SECONDS` is only what the seed writes here. Also how long a reservation draft holds its seats without a confirmation (`domain/reservations/capacity.py`) |
| reservation_lead_minutes | INT ≥ 0 | frühester Reservierungsbeginn nach Öffnung eines Service, Default 15 (D12, Migration 005) |
| reservation_last_start_minutes | INT ≥ 0 | spätester Reservierungsbeginn vor Schluss eines Service, Default 30 (D12, Migration 005) |
| reservation_max_days_ahead | INT ≥ 0 | how many days ahead a table can be booked by phone, counted in calendar days of the restaurant, default 90 (#252, migration 007). 0: today only |
| reservation_max_party_size | INT ≥ 0 | largest party the agent books itself, default 8 (#252, migration 007). Above it `check_slot` answers `team_callback` and the team calls back. 0: the team confirms every table |
| reservation_max_party_size_same_day | INT ≥ 0 | the same limit for a table on the same day, default 5 (#252, migration 007). The smaller of the two counts on that day |
| order_approval_above_cents | INT ≥ 0 | an order whose total is above this amount waits for the team's approval on the tablet before a slip prints, whatever the mode; default 15000, 0 holds every order (#252, migration 007). Read by `confirm` since 13.10.2026 (`domain/ordering/confirm.py`, docs/04 §confirm) |
| turn_deadline_seconds | INT ≥ 1 | how long a guest waits in silence for the answer to one sentence before the call goes to the team; default 10 (#252, migration 007). Read by the phone line with the routing at the start of every call (`domain/calls/routing.py`, `telephony/handler.py`) and kept by `agent/loop.py`; a changed value applies from the next call. The text phone and the evals have no deadline |
| order_approval_overdue_minutes | INT ≥ 1 | how long an order may wait for "Passt" on the tablet before its card turns red; default 5 (#252, migration 008). Counted from the guest's yes, the audit entry `order.confirmed`. Read by the order board (`domain/ordering/board.py`); a changed value shows within the next poll of the tablet |
| overflow_needs_approval | BOOL, default true | whether an order of the agent in `overflow` waits for "Passt" on the tablet before a slip prints (T-8.2, migration 014). The approval step of stage 5; the restaurant sets it false once G5 is passed (docs/00), by SQL until an admin page exists. False sends an overflow order to the kitchen as in `primary`; `order_approval_above_cents` still holds an order in every mode, and `shadow` and `paused` hold every order. Read by `confirm` |
| privacy_notice_address | TEXT NULL, not white space only | where the restaurant's privacy notice is, written the way a caller should hear it (`example.com/datenschutz` is only the repository placeholder); T-11.5, migration 009, docs/09 §1 L4. The phone greeting names it (`telephony/handler.py` `greeting`), read with the routing at the start of every call (`domain/calls/routing.py`); a change applies from the next call. Empty on every existing row: without it the greeting leaves the sentence out, and the duty of L4 stays open. The seed writes `PRIVACY_NOTICE_ADDRESS` into a new tenant; an existing one gets it by `UPDATE service_config SET privacy_notice_address = '…'` |
| max_concurrent_calls | INT ≥ 1 | how many calls the agent takes at once outside a window of `call_limit_windows`; default 1, the test phase runs with one (D16, T-10.9, migration 011). A call above the limit rings the team; the phone line counts its own open calls in memory, so a call row a crash left open never keeps the agent off |
| holiday_region | TEXT NULL, one of the 16 state codes (`BW`, `BY`, …, ISO 3166-2 without `DE-`) | the state whose statewide statutory holidays the job suggests on the tablet (T-9.5, migration 015, `domain/status/holidays.py`); none until the restaurant names it, by SQL until the admin page exists, and then nothing is suggested |

### `call_limit_windows`

A weekly window with a limit of its own for concurrent AI calls (D16: weekdays 1, Friday to Sunday evenings up to 3, which needs the SIP trunk, T-10.12). Migration 011; no row is written there.

| Field | Type | Note |
|---|---|---|
| tenant_id | UUID FK | |
| weekday | SMALLINT 0 to 6 | Monday is 0, in the restaurant's clock |
| starts_at, ends_at | TIME, starts_at < ends_at | the window; the end is not in it, and one across midnight is two rows. A window to midnight ends at `24:00`, so the end is read as text and becomes the next midnight (`domain/status/mode.py` `window_holds`, as for `call_mode_windows`) |
| max_calls | INT ≥ 1 | the limit while the window holds; where windows overlap, the lowest counts |

### `call_mode_windows`

A weekly window with a call mode of its own, say the agent answers on Friday evenings and only listens in by day (T-8.1, docs/02 §4). Migration 013; no row is written there, and no editor on the tablet exists yet: a window is a row written by SQL, as for `call_limit_windows`.

| Field | Type | Note |
|---|---|---|
| tenant_id | UUID FK | |
| weekday | SMALLINT 0 to 6 | Monday is 0, in the restaurant's clock |
| starts_at, ends_at | TIME, starts_at < ends_at | the window; the end is not in it, and one across midnight is two rows. A window to midnight ends at `24:00` (Postgres stores it, Python's `time` cannot hold it: `mode_at` reads the end as text and makes it the next midnight, #682). The second row begins a window of its own at 00:00, so a tap made during the first holds only until midnight |
| call_mode | TEXT | `shadow`, `overflow` or `primary`; never `paused`, the emergency stop is a button. Where windows overlap, the most cautious mode counts (`shadow` before `overflow` before `primary`) |

### `bridge_heartbeats`
When the print bridge last polled, one row per tenant (T-8.3, migration 016, `domain/status/bridge.py`). A table of its own: the poll comes every 2 s, written at most every 30 s, and a write to `service_config` would move the `updated_at` the header's token reads. No personal data, nothing to delete.

| Field | Type | Note |
|---|---|---|
| tenant_id | UUID PK FK | |
| seen_at | TIMESTAMPTZ | the last poll, written with the claim |

### `job_heartbeats`
When a job of the dispatcher process last finished a pass, one row per job; today the monitor's (`job` = `monitor`), written after every pass in a transaction of its own, so a heartbeat that fails never takes the pass's alarms with it (repo audit of 13.12.2026, migration 049, `api/jobs/monitor.py`, #1273). `/health` reads it: the operator's alarms run in that process and die with it. Belongs to no tenant, no personal data, nothing to delete.

| Field | Type | Note |
|---|---|---|
| job | TEXT PK | the job's name |
| seen_at | TIMESTAMPTZ | the end of its last pass |

### `opening_hours`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| weekday | SMALLINT | 0 = Montag … 6 = Sonntag |
| opens_at | TIME | |
| closes_at | TIME | |
| service | TEXT | `dinein` / `pickup` / `delivery` |

Mehrere Zeilen je Wochentag erlaubt (Mittag und Abend getrennt).

The times are the restaurant's clock (`tenants.timezone`), not UTC: a span is turned into instants per date (`domain/status/hours.py`), so it keeps its clock times over a change of the clock. A row whose `closes_at` is not after its `opens_at` runs past midnight into the next date. The owner edits the rows on the tab "Zeiten" (#571, docs/06 §4, `domain/status/weekly.py`): the spans of one weekday and service are replaced as a whole, with an audit row `opening_hours.changed`; no migration came with it.

### `special_days`
Feiertage, Urlaub, Sonderzeiten. Schlägt `opening_hours` für dieses Datum.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| date | DATE | |
| closed | BOOL | |
| opens_at / closes_at | TIME NULL | nur wenn `closed = false` |
| note | TEXT | erscheint in der GUI |
| status | TEXT, default `set` | `set` counts; `suggested` is a statutory holiday the job wrote and counts for nothing until the team answers on the tablet; `dismissed` keeps the weekday's hours and stops the job from suggesting the date again (T-9.5, migration 015). `domain/status/hours.py` and the seats read `set` rows only |
| like_weekday | SMALLINT 0 to 6 NULL | the hours, the seats, the call-mode windows and the call-limit windows of that weekday hold on the date (`status.hours.weekday_of`, #686) ("wie Sonntag", Monday is 0); never together with `closed` or hours of its own. A suggestion proposes Sunday (6) |

One suggestion or dismissal per date (`uq_special_days_suggestion`, partial unique index on `status <> 'set'`): two passes of the job at once write one row.

One counting row per date (`uq_special_days_set`, partial unique index on `status = 'set'`, migration 017, #441): with two, the hours would follow the row read last and the seats the row read first. A suggestion answered "like" or "closed" on a date that got a `set` row in the meantime (by SQL, the drill) is dismissed and that row holds.

### `capacity`
Tischkapazität je Zeitfenster, Grundlage für `check_slot`.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| weekday | SMALLINT | |
| slot_start / slot_end | TIME | z. B. 18:00–20:00 |
| max_guests | INT | Gäste gesamt im Fenster, `>= 0` (0 closes the window for reservations; migration 006) |
| slot_minutes | INT | Raster, Default 30, `> 0` (migration 006: a grid of zero minutes never ends) |
| notice_minutes | INT, default 0, `>= 0` | how long before its time a table of this window can be reserved; 0 is no notice (T-3.13, migration 025) |

### `floor_areas`
The rooms and terraces of the floor plan the team draws on the tablet (T-3.11, migration 028, docs/06 §3 "Raumplan"). A reservation the team enters by hand can sit on one of its tables or a combination (T-3.12, `reservation_tables`); the agent still counts seats in `capacity` (D28).

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| name | TEXT | 1 to 30 characters, unique per tenant whatever the case (`uq_floor_areas_name` on `lower(name)`) |
| kind | TEXT | `inside` / `terrace`; a terrace is drawn with a dashed boundary instead of a wall |
| shape | TEXT | `rectangle` / `square`; a square has equal sides (CHECK) |
| width_cm / depth_cm | INT | 200 to 5000 (2 to 50 m, an assumption, not a limit agreed with a restaurant) |
| wall_cm | INT, default 20 | thickness of the outer wall, 5 to 60 |
| fixtures | JSONB, default `[]` | walls, entrances, counters and free labels, only drawn and never referred to; each element is checked by `schemas/floor_plan.py` and `domain/reservations/floor_plan.py` before it is stored |
| revision | INT, default 0 | moves with every stored change; a save names the revision it started from and is refused when another tablet saved in between |

### `dining_tables`
One table of the plan. Soft deleted (`deleted_at`), so a later reservation on it (T-3.12) keeps its name.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | named by the browser, so an undo brings back the same row |
| tenant_id | UUID FK | |
| area_id | UUID FK `floor_areas` | a table never moves to another room |
| name | TEXT | 1 to 25 characters; one live table of a name per tenant whatever the case (`uq_dining_tables_name` on `lower(name)` where `deleted_at IS NULL`): the team will seat a reservation on "T5" |
| shape | TEXT | `rect` / `round`; a round table has one size (CHECK) |
| seats | SMALLINT | 1 to 40; drawn by the rule of docs/design/floor-plan/README.md, booking nothing |
| width_cm / depth_cm | INT | 30 to 600 |
| x_cm / y_cm | INT | centre of the table from the room's top left corner, `>= 0`; the domain keeps the table inside its room |
| rotation | SMALLINT, default 0 | 0, 90, 180 or 270 |
| end_seat | TEXT, default `left` | `left` / `right`: the end of a rectangle with an odd number of seats below six that takes the one end seat |
| deleted_at | TIMESTAMPTZ | |

### `table_combinations`
Two tables of one room the team may push together. One row per pair, the smaller id first (CHECK `table_a_id < table_b_id`, unique pair). A copied table does not copy its pairs; a removed table loses them.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| table_a_id / table_b_id | UUID FK `dining_tables` | |

### `reservations`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| call_id | UUID FK | the call of an agent's reservation; empty for one the team entered on the tablet (migration 029, D30) |
| source | TEXT, default `agent` | `agent` / `tablet`: who took the reservation (T-3.12, migration 029). CHECK `ck_reservations_call_source`: an `agent` row has its `call_id`, a `tablet` row has none. A tablet row is a draft until the team's confirming tap (`confirm_tablet`, docs/04 §confirm), the same step as the agent's |
| status | TEXT | `draft` / `confirmed` / `cancelled` |
| guest_name | TEXT | |
| phone | TEXT | E.164; empty when the team entered a table without a number, and after the deletion period |
| booked_on_own_line | BOOL | `phone` is the line the call came from, read once by `create_reservation` (#523, migration 027): a data subject request opens the table by it after the call's caller ID is gone (90 days, objection, erasure); a withheld caller ID or a number the guest only named is false |
| party_size | INT | `> 0` (migration 006) |
| reserved_for | TIMESTAMPTZ | |
| note | TEXT | Kinderstuhl, Allergie, Anlass |
| idempotency_key | TEXT UNIQUE | |
| is_test | BOOL, default false | the table of a self-test call (#574, migration 039), copied from `calls.is_test` by `create_reservation`: the tablet shows it as a card marked TEST, its `confirm` writes no outbox event and no customer contact, the hours change cards never list it; `sim.selftest` deletes it again |
| off_hours | BOOL, default false | the team booked the table outside the opening hours on purpose (#819, migration 042): `confirm_tablet` sets it when no dine-in window of the hours, as they stand at the confirming tap, holds `reserved_for`, after the sheet asked „Trotzdem eintragen“; never set afterwards and never by the agent, which books inside the hours only (CHECK `ck_reservations_off_hours_tablet`: only a `tablet` row carries it). The board's card says „Bewusst außerhalb der Öffnungszeiten eingetragen.“, and the tab „Zeiten“ leaves the table off its list of guests to call; rows from before 042 stay false |
| replayed_at | TIMESTAMPTZ, null | when the guest went back to this draft and its key replayed it (#908, migration 044): the seat count takes a call's newest row by this, else by `created_at`, and only that row's draft holds seats against other calls; `created_at` stays the read-back's anchor |

Indexes: `ix_reservations_tenant_reserved_for` (tenant, time of the table) and, since migration 044, `ix_reservations_call_id` (call) for the seat count's check that a draft is its call's newest row (#908).

### `reservation_tables`
The table, or the two tables of a combination, a reservation the team entered sits on (T-3.12, migration 029). An agent's reservation has none: it books seats of a window, not a table (D28). A table is taken for the capacity window of its reservation, the turn; outside every window only the same start time collides (assumption, docs/01).

| Feld | Typ | Bemerkung |
|---|---|---|
| reservation_id | UUID FK `reservations`, PK | goes with its reservation (`ON DELETE CASCADE`) |
| table_id | UUID FK `dining_tables`, PK | soft deleted tables keep their name on the reservation |
| tenant_id | UUID FK | |

### `calls`
Ein Eintrag je Anruf. Grundlage für KPIs und Kostenkontrolle.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| external_session_id | TEXT | ID der Voice-Plattform |
| caller_id | TEXT NULL | NULL bei unterdrückter Nummer |
| started_at / ended_at | TIMESTAMPTZ | |
| duration_seconds | INT | |
| intent | TEXT | `reservation` / `pickup` / `delivery` / `info` / `complaint` / `unknown` / `sales` (a sales caller turned away, migration 051) |
| outcome | TEXT | `completed` / `transferred` / `callback` / `abandoned` / `error`. A transferred call whose team leg nobody answered becomes `callback` once its card is written, also when that comes before the log of our leg; `error` stays, logged before or after the card (T-10.8). With no number to write a card for, that call becomes `abandoned`: it reached nobody and must not count as handed over (#655). A card of the call inserted after that (its writer held the card key past the report) lifts it to `callback` (#1287). A call still open `max_call_seconds` plus 10 minutes after `started_at` is closed as `error` by the dispatcher (`close_left_open_calls`, #545): its `voice` process ended before the line reported the end of the leg. `ended_at` is then the time of that pass, `duration_seconds` and `cost_cents` stay empty |
| transfer_reason | TEXT NULL | the reason of `transfer_to_team` (docs/04); `outage` is a fault of ours, not a guest who was not understood (#769) |
| line_note | TEXT NULL | what was wrong with the line of the call, a closed list (CHECK, migration 036). `no_caller_audio`: the AI answered at least a silence's length (VOICE_SILENCE_SECONDS) before the end of the call, and nothing of the caller had arrived by then, no frame or only digital zero (#651, Maxi 11.11.2026). The call ends as a silent one, without the team; the note marks it in the call list and feeds the monitor's alarm for calls in a row without audio (docs/20 §5). NULL on every other call |
| cost_cents | INT NULL | von der Plattform, sobald verfügbar. From the own core (text phone, T-2.4): the model cost of the call in whole cents, rounded up, from the counted tokens and the prices in `.env`; empty when no real model ran, a price is missing or the tokens of one request are unknown, never 0 for unknown. The exact tokens are in the log line "model usage", not in this table |
| model | TEXT NULL | welches Modell lief |
| is_test | BOOL, default false | a self-test call (`python -m sim.selftest`, #574, migration 039): outside the figures, the call log and the monitor's day report; the self-test deletes it again |
| tool_calls | JSONB | Liste mit Name, Dauer, Ergebnis |
| delete_after | DATE | the day the caller number goes, `RETENTION_CALLER_ID_DAYS` (90) after `started_at` (T-11.2; 24 months before). Informational: the deletion job goes by `started_at`, so a shortened period also reaches older rows |

Indexes: `ix_calls_tenant_started` (tenant, start) and, since migration 050, `ix_calls_tenant_external_session` (tenant, platform session) for the call start, the missed transfer and the recording consent (#1266 item 13).

### `callbacks`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id / call_id | UUID FK | |
| phone | TEXT | |
| reason | TEXT | `complaint` / `not_understood` / `human_requested` / `out_of_scope` / `order_open` (an order read back and never answered with a yes, the core's own, migration 045, #977) |
| summary | TEXT | was der Kunde wollte, in einem Satz |
| status | TEXT | `open` / `done` |
| done_by / done_at | TEXT / TIMESTAMPTZ | |

At most one open card per call: the partial unique index `uq_callbacks_open_per_call` on (tenant, call) where `status = 'open'` and `deleted_at` is empty (migration 047, #981), behind the call's advisory lock of `create_callback` (docs/04).

A callback the core writes on a handover quotes the guest's sentence in `summary`, except a sentence that names an allergy: that is health data the caller agreed to at most as a kitchen note (L13, T-11.1). A question about allergens beyond the maintained values gets the card "Frage zu Allergenen über die hinterlegten Angaben hinaus, vor einer Bestellung zu klären." with the dish and an unplaced order, reason `out_of_scope` (L17). A remedy of `complaint_rules` the guest said yes to is booked as a card of reason `complaint` with the rule's name and amount (T-10.11).

### `complaint_rules`
The catalogue of fixed answers to a complaint, per tenant (D19, T-10.11, migration 021, docs/05 §3). Empty, and nothing seeds it: the catalogue is Maxi's, and with an empty one every complaint goes to the team. Read by the core, never by the model. No personal data.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| name | TEXT | what the team reads on the card; not blank, at most 100 characters so a card always fits |
| phrases | TEXT[] | the words that select the rule, at least one and none NULL (migration 037, #692); any of them matches, as whole words and as written (`kalt` does not cover `kalte`) |
| remedy_cents | INTEGER | the remedy, above 0: every remedy is money (D19). The amount on the card and in `audit_log`; a sentence that names an amount has to name this one |
| offer_say | TEXT | the offer in German, closing with the question the guest's yes answers; not blank. A plain yes books (`consent.accepts_offer`, #1248), so the question is one a plain "Ja" answers ("Möchten Sie das?"): "Passt so" or "Stimmt so" never book |
| granted_say | TEXT | what the guest hears after the yes, the last sentence of the call; not blank |
| active | BOOLEAN | false on a new row: a remedy is money, so a rule is switched on by someone |

The yes writes `complaint.remedy_booked` to `audit_log` (rule id, `call_id`, `remedy_cents`, `order_id` of the caller's order the remedy is for, #888 S8), in the transaction of the card. The offer itself writes `complaint.remedy_offered` (rule id, `call_id`, `order_id`), committed when the guest hears it: an order with either row gets no second offer, whatever the first answer was (`complaint_rules.remedy_order`).

### `consent_log`
One row per answer to a consent question of the agent (legal check L13, T-11.1, migration 010; the recording, L2, T-11.3). Since 15.11.2026 the agent asks no allergy question (Maxi, #736): naming the allergy is the consent, and older rows of that question stay as they are; the allergy itself is never in it.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id / call_id | UUID FK | |
| question | TEXT | the question word for word as it was asked, its version (`agent/recording.py` `question()`; until 15.11.2026 also the allergy question); a withdrawal of a recording holds the caller's words `Aufnahme stoppen` |
| answer | TEXT | `yes` / `no` / `unclear`; only `yes` lets a call be recorded, `unclear` is no consent, silence on the recording question too |
| answered_at | TIMESTAMPTZ | |

Since T-11.3 it also holds the answers about a recording (L2): one row per call that was asked, and a `no` behind the `yes` for a withdrawal.

### `recordings`
One row per recorded call (legal check L2, T-11.3, migration 022): what finds the file. The audio is a WAV file in the volume `recordings`, mounted at `/recordings`, outside the database and in no backup (`domain/calls/recordings.py`). The row is committed before a byte is written. Empty while `RECORDING_ENABLED` is off.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| call_id | UUID FK, unique | one recording per call; `RESTRICT`: the row finds the file |
| file_name | TEXT | `<calls.external_session_id>.wav`, the name the dialplan builds from `${UNIQUEID}`; deleted inside the folder whatever it says |
| started_at | TIMESTAMPTZ | the caller's yes; the 30 days count from here |
| withdrawn_at | TIMESTAMPTZ NULL | "Aufnahme stoppen", the team's key, or an erasure: the next pass of the daily job takes file and row |

### `outbox`
Der kalte Pfad beginnt hier. Wird in **derselben Transaktion** wie der Fachvorgang geschrieben.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | dient n8n als Idempotenz-Schlüssel; `order.confirmed` holt die Druckbrücke ab, nicht der Dispatcher (T-4.6) |
| tenant_id | UUID FK | |
| event_type | TEXT | `order.confirmed` / `reservation.confirmed` / `callback.created` / `order.handover_failed` / `daily.report` / `team_phone.changed` / `day_hours.changed` / `call_mode.changed` (the last three since migration 034, #588) / `admin_pin.wrong` (since migration 040, #827 F4) / `operator_access.changed` (since migration 041, #811) |
| payload | JSONB | vollständiger Vorgang, damit n8n nicht zurückfragen muss |
| status | TEXT | `pending` / `sent` / `failed` |
| attempts | INT | |
| next_attempt_at | TIMESTAMPTZ | Backoff: 5 s, 30 s, 2 min, 10 min, dann `failed` + Alarm. On a `failed` row it holds the moment of the final failure (`mark_attempt_failed`, T-8.3); the operator's alarm reads it, nothing claims a failed row |
| last_error | TEXT NULL | |
| sent_at | TIMESTAMPTZ NULL | |

Indexes: `ix_outbox_status_next_attempt` (status, next attempt) for the dispatcher, and the partial `ix_outbox_tenant_order` (tenant, `payload->>'order_id'`) for the tickets of one order (migration 046, #980).

### `audit_log`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | BIGSERIAL PK | |
| tenant_id | UUID | |
| at | TIMESTAMPTZ | |
| actor | TEXT | `agent` / `gui:<user>` / `system` / `monitor` (the operator's alarms, action `monitor.alarm` with `kind` and `key`, T-8.3) / `backup` (`scripts/backup.sh` after a good run, action `backup.done`, one row per tenant; the backup alarm reads it) |
| action | TEXT | `order.confirm`, `config.update`, … |
| entity / entity_id | TEXT / UUID | |
| payload | JSONB | vorher/nachher bei Änderungen |

Indexes: `ix_audit_log_tenant_at` (tenant, time), since migration 043 `ix_audit_log_tenant_action` (tenant, action, id) for the version of the operator's page (review of #837), and since migration 050 `ix_audit_log_entity_id` (entity id) for the rows of one order or card, the order labels' lookup naming no tenant (#1266 item 13).

### `staff_changes`
A change the staff made without the owner's PIN, shown as a check card until the owner decides (#570 b, D34 point 4, migration 033).
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| kind | TEXT CHECK | `team_phone` / `day_hours` |
| day | DATE | the date whose hours changed, or the business day a team number holds for; a card of a past day is not shown |
| before / after | JSONB | what held before the staff came (for `day_hours`: or the team's holiday answer given while the card waits, #802), and what they asked for last |
| held | BOOL | whether `after` holds; longer or extra hours for a later date wait for the owner |
| status | TEXT CHECK, default `open` | `open` / `kept` / `undone`; one open card per tenant, kind and day (partial unique index) |
| decided_at | TIMESTAMPTZ NULL | |
| created_at / updated_at | TIMESTAMPTZ | |

### `gui_accounts`
The restaurant's login to the operations view (#570, D34): one row per tenant, migration 030.
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK, UNIQUE | one login per restaurant |
| password_hash | TEXT | scrypt (`domain/access/hashing.py`), empty until the first setup link is used |
| team_pin | TEXT, CHECK 4 to 6 digits | readable for the operator, who sees and sets it (Maxi 09.11.2026, migration 031); unlocks a signed-in device, never a login |
| admin_pin | TEXT, CHECK 4 to 6 digits, CHECK `admin_pin <> team_pin` | the owner's admin PIN, readable for the operator (#570 b, D34 points 3 and 8, migration 032); opens the owner's part of the admin area on one device for 60 minutes |
| admin_failures / admin_last_failed_at / admin_blocked_until | INT / TIMESTAMPTZ / TIMESTAMPTZ | wrong admin PINs in a row, with the waits of a wrong password |
| failures / last_failed_at / blocked_until | INT / TIMESTAMPTZ / TIMESTAMPTZ | failures in a row; every third brings a wait one minute longer, 1 to 5 minutes; a day without one starts again |
| created_at / updated_at | TIMESTAMPTZ | |

### `gui_sessions`
One row per signed-in device; the browser keeps a random token, the row only its SHA-256.
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | the device id the operator signs out (`python -m api.jobs.gui_access`) |
| account_id | UUID FK → gui_accounts, ON DELETE CASCADE | |
| tenant_id | UUID FK | checked against the stack's tenant on every request |
| token_hash | TEXT UNIQUE | |
| device | TEXT | the browser's user agent, at most 120 characters |
| created_at / last_seen_at | TIMESTAMPTZ | the 30 days slide from `last_seen_at` |
| last_active_at | TIMESTAMPTZ | sign-in, PIN or change; 15 minutes after it the next change asks the PIN |
| pin_failures | INT | five wrong PINs in a row delete the row |
| admin_until | TIMESTAMPTZ | owner rights on this device end here, 60 minutes after the admin PIN; the idle lock and the team PIN end them earlier (migration 032) |
| admin_active_at | TIMESTAMPTZ | the owner's own idle clock: admin PIN, owner page or owner write; owner rights end 15 minutes after it, staff activity does not extend it, NULL = no owner rights (migration 038, #600) |

### `gui_setup_links`
The operator's one-time link that sets password, team PIN and admin PIN (24 hours, a newer one replaces it).
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| account_id | UUID FK → gui_accounts, ON DELETE CASCADE | |
| token_hash | TEXT UNIQUE | SHA-256 of the code; the row goes when the link is used |
| created_at / expires_at | TIMESTAMPTZ | |

### `gui_devices`
A browser that signed in once; its device cookie lets it try the password on a count of its own (review of #585, docs/23 §6).
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| account_id | UUID FK → gui_accounts, ON DELETE CASCADE | |
| token_hash | TEXT UNIQUE | SHA-256 of the device cookie |
| created_at / last_used_at | TIMESTAMPTZ | `last_used_at` is the last sign-in with the cookie |
| failures / last_failed_at / blocked_until | INT / TIMESTAMPTZ / TIMESTAMPTZ | as on `gui_accounts`, for this device only |

### `gui_login_failures`
| Feld | Typ | Bemerkung |
|---|---|---|
| address | TEXT PK | the client address as Caddy saw it |
| failures / last_failed_at / blocked_until | INT / TIMESTAMPTZ / TIMESTAMPTZ | as on `gui_accounts`, per address |

---

## Stufe 2 – Abholung

### `menu_items`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| number | TEXT | Kartennummer, z. B. „23", eindeutig je Mandant |
| name | TEXT | |
| category | TEXT | Vorspeise, Suppe, Wok, Sushi … |
| price_cents | INT | |
| active | BOOL | |
| sold_out_until | TIMESTAMPTZ NULL | Schalter „Gericht aus" |
| description | TEXT | |
| pos_code | TEXT NULL | Artikelnummer genau wie in der Kasse („35B"), `number` ist klein für die Suche. Eingabezettel und Kassenübergabe sollen sie drucken (Umstellung mit T-4.6, heute steht dort noch `number`); leer bei Gerichten, die nicht aus der Kasse kommen (T-4.11, Migration 004) |
| register_price_cents | INT NULL | what the last price check read where the register differs (T-4.9, migration 020). Never a price the agent says: `price_cents` changes only on a person's tap on the tablet or with `--apply-price-changes` |
| register_price_rejected | BOOL, default false | the team rejected exactly that price, so it stays out of sight until the register says another one (T-4.9, migration 020) |

**Eindeutigkeit:** `(tenant_id, number)` ist unique. Die Nummer ist der robusteste Weg durch eine schlechte Leitung.

### `item_options`
Varianten und Extras mit Preisdifferenz.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| menu_item_id | UUID FK | |
| group_name | TEXT | „Fleisch", „Schärfe", „Größe" |
| option_name | TEXT | „Huhn", „mittel", „groß" |
| price_delta_cents | INT | kann negativ sein |
| is_default | BOOL | |
| required | BOOL | Gruppe muss gewählt werden |
| price_reason | TEXT NULL | warum die Option mehr kostet („zweite Station in der Küche"). Der Agent nennt nur diesen Satz, nie eine eigene Begründung. Leer: der Preis steht so in der Karte (Migration 003, T-4.10) |

### `item_allergens`
| Feld | Typ | Bemerkung |
|---|---|---|
| menu_item_id | UUID FK | |
| allergen_code | TEXT | LMIV-Kennbuchstabe, nur `A`–`H`, `L`–`P`, `R` (14 Hauptallergene; kein I, J, K, Q). Die DB lehnt alles andere ab. |
| confirmed_by | TEXT | wer den Wert gepflegt hat |
| confirmed_at | TIMESTAMPTZ | |

**Regel:** Kein Eintrag bedeutet *keine Auskunft*, nicht *kein Allergen*. Der Agent sagt dann: Rückruf durch das Team. That holds with `ALLERGEN_ANSWERS` on; off, the production default since 01.12.2026, the agent names no allergen for any dish and an allergy goes into the dish's kitchen note, and the tab "Menü" says so (#1133). The owner's tab "Menü" marks such a dish "Allergene fehlen" and the operator's customer list counts it, both by `domain/menu/details.without_allergens` (#571, 17.11.2026).

### `item_aliases`
Der Übersetzer zwischen Kundensprache und Karte. Wächst aus echten Anrufen.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| menu_item_id | UUID FK | |
| alias | TEXT | „Frühlingsrollen", „die knusprigen", „Nummer 23" |
| source | TEXT | `manual` / `call` / `import` |
| hits | INT | wie oft er getroffen hat |

### `orders`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id / call_id | UUID FK | |
| type | TEXT | `pickup` / `delivery` |
| status | TEXT | `draft` / `confirmed` / `approved` / `handed_over` / `cancelled` |
| customer_id | UUID NULL FK | keeps the tenant of the order; a deleted customer clears only the link (migration 018) |
| phone | TEXT | |
| booked_on_own_line | BOOL | `phone` is the line the call came from, read once by `draft_order` (#523, migration 027), as `reservations.booked_on_own_line` |
| customer_name | TEXT | |
| address_id | UUID NULL FK | delivery only (`ck_orders_address_on_delivery`); keeps the tenant of the order, a deleted address clears only the link (migration 018) |
| items_total_cents | INT | |
| delivery_fee_cents | INT | |
| total_cents | INT | |
| ready_at | TIMESTAMPTZ | zugesagte Zeit |
| note | TEXT | the note of the whole order (`draft_order` `note`), as the model writes it: a remark for the whole order, the guest's allergy said without a dish (D24, Maxi 15.11.2026) |
| idempotency_key | TEXT UNIQUE | |
| pickup_code | TEXT NULL | Abholcode („A17"), ab `confirm` gesetzt (docs/04 confirm, docs/06 §3) |
| handover_state | TEXT NULL | `pending` / `sent` / `failed` — Übergabe an Küche/Kasse; leer, solange Entwurf, und leer nach `confirm` außerhalb von `primary`, bis das Team freigibt. `sent` setzt die Rückmeldung der Druckbrücke, `failed` heißt „Küche hat den Bon nicht" (Druckfehler oder 60 s unabgeholt) und wird wieder `sent`, sobald der Bon doch gedruckt ist (T-4.6, docs/04 §Küchenbon) |
| register_entered_at | TIMESTAMPTZ NULL | when the team tapped „In Kasse eingegeben“ on the tablet (T-11.6, docs/09 §1 L18): the order is typed into the register, the only booking system with a TSE. Only after „Passt“ (`approved`); a correction clears it, because the register holds the state that was typed in. The first mark of a delivery makes its address the customer's default (`addresses.is_default`). Empty on every order before migration 012. An order the guest said yes to without it stays on the tablet, red from the next business day on, and is counted in the daily push (`daily.report`) |

**Datenbank prüft mit:** `total_cents = items_total_cents + delivery_fee_cents`, Beträge ≥ 0, Menge > 0. Ein Rechenfehler im Code scheitert an der Tabelle, nicht auf dem Bon.

`approved` heißt: das Team hat die Bestellung im Tablet mit „Passt" abgehakt (T-4.7). Außerhalb von `primary` ist das zugleich die Freigabe an die Küche - vorher gibt es keinen Bon (docs/04 §confirm). Im Überlauf-Betrieb (Stufe 5) ist genau das der Freigabe-Schritt; since T-8.2 the restaurant can switch it off after G5 with `service_config.overflow_needs_approval`.

Das Tablet schreibt ins `audit_log`: `order.approved` (Passt, `released` sagt, ob damit der Bon losging), `order.resent` (Nochmal senden), `order.cancelled` („Bestellung stornieren“, with `version` and `note_sent`: whether a note went to the register) und `order.corrected` (Korrektur, mit `reason`, `before`/`after` je Position, `labels` und `note_dropped`, aber ohne Name, Telefon und Hinweistext; since #525 also `address_changed` and `before_fee_cents`/`after_fee_cents`, whether the address changed but never the address itself). A corrected address is a row in `addresses` for the order's customer, the same row when the customer already has that address; `orders.address_id`, `delivery_fee_cents` and `total_cents` follow it, and the misheard row stays. Die jüngste `labels`-Liste aus `order.draft_created` oder `order.corrected` nennt Nummer und Name je Position in der Reihenfolge von `created_at` (`domain/ordering/labels.py`). Die Zahl der `order.corrected`- und `order.cancelled`-Zeilen ist die Revision des Bons.

Indexes: `ix_orders_tenant_created` (tenant, creation) and, since migration 050, `ix_orders_call_id` (call) for a call's orders: the callback card, the transfer's notes, the customer of this call (#1266 item 13).

### `order_items`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | Mandant der Position; Bestellung und Gericht werden je über `(id, tenant_id)` referenziert, damit beide im selben Mandanten liegen |
| order_id | UUID FK | |
| menu_item_id | UUID FK | **Pflicht.** Ohne ID keine Position. |
| quantity | INT | |
| unit_price_cents | INT | Preis zum Bestellzeitpunkt, eingefroren |
| options | JSONB | gewählte Optionen mit Preisdifferenz |
| note | TEXT | the model's remark on the dish: „ohne Zwiebeln", „WICHTIG !!! Kunde ist allergisch auf Nüsse" (E14, L13; Maxi 15.11.2026, no consent question) |

---

## Stufe 3 – Lieferung

### `customers`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| phone | TEXT | E.164, checked by the table; not unique: a shared number can belong to several customers, and a name that does not match means a new record (legal check L12) |
| name | TEXT | |
| last_order_at | TIMESTAMPTZ | |
| order_count | INT | counts confirmed deliveries from the customer's own line, never on a number with an objection (L12); `find_customer` recognizes only a row with one (or a blocked row): a draft nobody said yes to, a booking under a number the guest only named, and a delivery on a number with an objection write a row with none (security audit 02.11.2026; the objection since #1275 item 6, 13.12.2026: before, the yes counted an order and started the row's 24 months), so such a row goes 90 days after it was written, as a row only a draft made (retention table below) |
| last_contact_at | TIMESTAMPTZ | set on an order, a reservation, a callback and a complaint, only when it was booked under the line the call came from and never on a number with an objection: a number the guest only names, or a withheld line, must not extend anyone's period (security audit 02.11.2026); and only on a row with an order counted or a block, the rows `find_customer` recognizes: a row only a draft wrote, also one a booking from another line wrote under the number, keeps its 90 days through the owner's contacts (security re-audit 02.11.2026, evening); the 24-month period of the Löschkonzept runs from it, so no stored deletion date next to it (Maxi, 28.10.2026, #344) |
| blocked | BOOL | Spam- oder Scherzanrufer |

### `recognition_objections`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| phone | TEXT | E.164, checked by the table: another spelling would switch nothing off. Unique per tenant |

An objection under Art. 21 switches recognition off for the number (legal check L12, T-6.2). It hangs on the number, not on a customer, and outlives every customer behind it.

### `data_subject_requests`
The request log (legal check U2, T-11.8, migration 019): the proof of the one-month deadline of Art. 12(3). Only `verification_note` holds personal data; `reference` and `outcome` are checked by the table, because free text there would stay for years.

| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | every lookup and the cleanup are scoped by it |
| reference | TEXT | `dsr_2026_001`, by the table's check: lower-case letters, digits and underscores, so it also works as a backup label. Counted per tenant and local year, unique per tenant |
| kind | TEXT | `access` / `erasure` / `objection` |
| channel | TEXT | `phone` / `mail` / `in_person` |
| received_at | TIMESTAMPTZ | |
| deadline | DATE | one month after the local day of receipt (the last day of a shorter month, Regulation 1182/71), three after `extend` |
| verification_note | TEXT NULL | the details as the guest gave them and every number they say they used; stripped by the deletion job |
| answered_at | TIMESTAMPTZ NULL | set with `outcome` and `delete_after`, by the table's check all three or none |
| outcome | TEXT NULL | `done` / `not_verified` / `refused` / `withdrawn` |
| delete_after | DATE NULL | the last day of the row: 31.12. of the third year after the local year of the answer, set from `RETENTION_REQUEST_LOG_YEARS` when it is answered |

### `addresses`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | the tenant of the customer |
| customer_id | UUID FK | goes with the customer |
| street / house_number | TEXT | getrennt, die Hausnummer kommt oft über die Tastatur |
| postal_code / city | TEXT | |
| floor_note | TEXT | „2. OG, Klingel Müller" |
| zone_id | UUID NULL FK | beim Anlegen aufgelöst und gespeichert, on a stored address again with every draft (T-6.5); a deleted zone clears it |
| lat / lon | DOUBLE NULL | nur bei Polygon-Zonen |
| is_default | BOOL | at most one per customer (`uq_addresses_one_default`); set at the team's mark "In Kasse eingegeben", never at the yes: the address of the customer's newest delivery, by creation, that the guest confirmed, nobody cancelled and the team marked once, also when a correction cleared that mark since (the audit entry of the mark stays); none when no such delivery is left, and „Storniert“ settles it again only for a delivery the team marked (`ordering/board.py` `settle_default`; security audit 02.11.2026, P2 no. 4). A draft nobody said yes to, and a yes alone, is no "letztes Mal" (T-6.5) |

### `delivery_zones`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| tenant_id | UUID FK | |
| name | TEXT | „Zone 1 <Ort>" |
| match_type | TEXT | `postal_code` oder `polygon`; the table refuses a zone without what it matches on |
| postal_codes | TEXT[] | bei `postal_code` |
| polygon | JSONB | GeoJSON bei `polygon` |
| fee_cents | INT | Lieferpauschale |
| min_order_cents | INT | Mindestbestellwert |
| eta_minutes | INT | |
| active | BOOL | |

Written by the import `scripts/seed_zones.py` (T-6.9) and, since 17.11.2026, by the owner's tab "Lieferung" (`domain/delivery/owner_zones.py`, #571), which keeps what the table itself does not: a postal code in one active zone only, and a name once per restaurant. Each save of the tab writes `delivery_zone.created` or `delivery_zone.changed` to `audit_log` with the zone before and after (no personal data). No row is deleted: `addresses.zone_id` points here.

**Start:** `postal_code` genügt und ist ohne Geo-Erweiterung testbar. Polygone erst, wenn die Liefergebiets-Kalkulation sie liefert. Dann ist PostGIS eine Option, `shapely` im Python-Code reicht aber für diese Datenmenge.

---

## Stufe 4 – Qualität

### `eval_cases`
| Feld | Typ | Bemerkung |
|---|---|---|
| id | UUID PK | |
| name | TEXT | |
| transcript | TEXT | Kundenseite, ggf. mit Störungen |
| expected | JSONB | erwartetes Ergebnis-JSON |
| tags | TEXT[] | `menu`, `address`, `noise`, `dialect`, `escalation` |
| source | TEXT | `roleplay` / `real_call` / `handcrafted` |

### `eval_runs`
Built with migration 048 (25.11.2026, docs/08 §3): `python -m evals.runner` writes one row per run into the stack's database after its report. No `tenant_id`: the cases are synthetic (docs/09 L14), so a row holds no guest data and belongs to no restaurant.

| Field | Type | Note |
|---|---|---|
| id | UUID PK | `gen_random_uuid()` |
| at | TIMESTAMPTZ NOT NULL | start of the run, the stamp of its report files |
| model | TEXT NOT NULL | `scripted` or the model's name |
| prompt_version | TEXT NOT NULL | `agent/prompt.py` `PROMPT_VERSION` |
| suite | TEXT NOT NULL | the case folder's name: `cases`, `targets` |
| tags | TEXT[] NOT NULL | the tag filter of the run, `{}` for all |
| passed / failed | INT NOT NULL | CHECK `ck_eval_runs_counts` (both >= 0); a case with `pending` counts as it ended |
| accuracy | NUMERIC(5,4) NOT NULL | passed over total, CHECK `ck_eval_runs_accuracy` (0 to 1) |
| verdict | TEXT NOT NULL | `bestanden` or `durchgefallen` (CHECK `ck_eval_runs_verdict`) |
| details | JSONB NOT NULL | the whole JSON report: every case with its result and differences (no expected or received state beyond the differences), the hard metrics, the comparison run |
| git_sha | TEXT | the commit `make eval` passes from the host, with `-dirty` when the checkout had changes not committed (the container runs the checkout as it is); NULL outside `make` |
| created_at / updated_at | TIMESTAMPTZ NOT NULL | the rule of all tables; `created_at` is when the row was written, at the end of the run |

---

## Löschkonzept

Decided by Maxi on 20.10.2026 with the legal check (`docs/09_OPERATIONS_LEGAL.md` §1, L8, L13, L15). Every period is a setting (`.env` or `service_config`), never a number in the code. **Built:** the call log deletion (`scripts/call_log.py`) and, since T-11.2 (26.10.2026), the daily deletion job `api/jobs/retention.py` for every row below that names it. It runs in the dispatcher process once an hour (`RETENTION_INTERVAL_SECONDS`, first pass at the start of the process) or by hand with `python -m api.jobs.retention`; a pass only does what is due, writes one log line "Retention pass" with a count per period, and repeating it changes nothing. Rows stay and lose their personal fields: required text columns become empty strings, so no migration was needed. The periods are the settings `RETENTION_*_DAYS` (`.env.example`), each at least one day and at most 3,660 (a larger value overflows the date arithmetic). Each period runs in a savepoint of its own: one that fails is rolled back and logged as "Retention step failed" with its name, the others still delete, and the pass line lists it under `failed`. The pass also writes one audit row `retention.step_failed` per tenant with the failed names, and the monitor pushes "Retention step failed" to the operator once a day while one is less than 24 hours old (repo audit of 13.12.2026). T-11.7 (26.10.2026) set the periods of the logs outside the database, rows below. An erasure on request goes through `domain/customers/requests.py`, which clears the same fields (`domain/customers/personal.py`), so a field added to one reaches the other. Open: T-9.3.

| Data | Period | How |
|---|---|---|
| Call recordings | 30 days from the start, `RETENTION_RECORDING_DAYS`, the number the question says aloud; at once on withdrawal (`recordings.withdrawn_at`) | daily job, hard delete of file and row (T-11.3); a file no row names (rows lost to a restore) goes by its file time (#693). On a withdrawal the line deletes the file at once and the job, within the hour, what is left of it and the row, so an erasure, which no process with the folder runs, waits for the job too. A file that cannot be deleted keeps its row, is logged as "Recording not deleted" and tried again by the next pass; it holds up no other, and a day past its period, or two passes after a withdrawal, the operator gets the push "Recordings not deleted" (`api/jobs/monitor.py`). So does a pass in a process without the volume, such as `python -m api.jobs.retention` in `api`. The folder is in no backup, so nothing comes back after a restore. The answer stays in `consent_log` |
| Transcripts | 90 days; no real wording ever goes into the repository, eval cases are synthetic (L14) | daily job (T-7.1) |
| Call log without audio (`imports/anrufprotokoll.csv`, docs/17) | 90 days (D10); the hour of the call only, not the minute (L15) | weekly `scripts/call_log.py --retention-days 90 --delete`; paper sheets destroyed after typing |
| `calls.caller_id` | 90 days after the call (was 24 months), `RETENTION_CALLER_ID_DAYS` | daily job nulls it; the statistics in `calls` stay |
| Name, phone, address, notes and the links `customer_id` and `address_id` on orders and reservations | 90 days after the order or reservation date (`ready_at` of an order, its creation while it has none; `reserved_for`), `RETENTION_GUEST_DETAILS_DAYS` | daily job strips the fields and nulls the links, so the row cannot be traced through the customer record; items, prices, times and `call_id` stay. The notes of the positions (`order_items.note`) go with them. `address_id` joins with T-6.1 |
| A caller's allergy in `order_items.note`, `orders.note` or `reservations.note` | end of the business day of the order (the night after `ready_at`, 05:00 local time, `core/time.py`), collected or not; for a reservation the night after its date; `RETENTION_ALLERGY_NOTE_DAYS` business days later (0) | daily job empties the note text (L13), also its copies in the outbox payloads of the same orders and reservations (`note`, `items[].note`; Codex PR #371), so it does not wait for the payload period. A note counts as an allergy when it contains "Allergi…" (the kitchen wording "Grund: Allergie" included), "Unverträglich…" or "Intoleran…", the words the call log refuses too; the whole note goes. Any other note stays until the guest details go |
| `consent_log` | end of the third calendar year after the year of the answer (Maxi, 26.10.2026), `RETENTION_CONSENT_LOG_YEARS` (3): the row holds no allergy and no number, but it shows that the caller named one of their own; it is the proof of the "ja" behind a stored allergy note or a recording (Art. 7(1)) for as long as a claim can arise (§§ 195, 199 BGB), the reasoning of the request log (U2). Not with the `calls` row: that one is never deleted | daily job deletes the row (T-11.1) |
| `callbacks.phone` and `callbacks.summary` | 90 days after the callback is done (the window of orders and reservations; not named in the check, set with it), `RETENTION_CALLBACK_DAYS` | daily job strips both fields (T-11.2). A callback never marked done loses them 90 days after its creation (Maxi, 26.10.2026, after the ultrareview of PR #371): nobody calls back after three months. So does a duplicate card migration 047 closed (`done_by = 'migration:047'`): nobody marked it done (#1158 D3). Its card stays open with its reason and says "Nummer nach der Löschfrist entfernt" instead of offering a call. "Wieder öffnen" in the history (T-3.15, only a mark of the last 7 days) clears `done_at`, so the period runs from the creation again: a card created more than 90 days ago loses both fields on the next run, as any open card of that age does |
| Customers and their addresses | 24 months after the last contact (`customers.last_contact_at`), `RETENTION_CUSTOMER_DAYS` (730). **A customer only a draft made** (no order, and `last_contact_at` still equal to `created_at`: no contact since the row was written) goes with the guest details of that draft, `RETENTION_GUEST_DETAILS_DAYS` (90), assumption of T-6.5; a confirmed pickup, table, callback or complaint moves `last_contact_at` and gives the full period only to a row with an order counted or a block; a row only a draft wrote is never recognized or reused (#489) and keeps its 90 days (security re-audit 02.11.2026, evening); so does the row of a delivery confirmed on a number with an objection, which counts no order (#1275 item 6) | daily job, hard delete (T-6.7); the addresses go with the customer, orders keep only the cleared links |
| `recognition_objections` | **Assumption, awaiting Maxi (01.11.2026):** no period: the row is what keeps recognition off, so it stays until the guest withdraws the objection | removed by hand on a withdrawal, in the procedure of `docs/09_OPERATIONS_LEGAL.md` §2 |
| Outbox payloads | 7 days after a successful dispatch (`RETENTION_OUTBOX_SENT_DAYS`); any event not sent at most 30 days after it was written (`RETENTION_OUTBOX_UNSENT_DAYS`) | daily job cuts the payload to its ids (`order_id`, `reservation_id`, `callback_id`, `call_id`, `revision`; a `callback.created` keeps its `reason` too, a code n8n reads, #1158): the column is not nullable, and the kitchen finds every slip of an order by id and revision. An event still pending at 30 days becomes `failed` with it, so a slip without the guest is never printed or sent. The event row goes after 90 days (`RETENTION_OUTBOX_ROW_DAYS`). A payload copies the guest details and the callback's phone and summary and lives up to the unsent period plus the sent one (a slip claimed on its last day), so `RETENTION_GUEST_DETAILS_DAYS` and `RETENTION_CALLBACK_DAYS` are at least that sum and the row period at least either; the settings refuse anything else at start (`api/config.py`, #207) |
| Container and Caddy logs | 14 days | in production every container logs to the host's journald (`deploy/docker-compose.prod.yml`), which `deploy/journald.conf` limits by age: a journal file goes once its first entry is older than 13 days, and the file in use rotates daily, so no entry is older than 14 days (T-11.7). Docker's own drivers limit size and file count only. Caddy writes no access log; its own messages are container output |
| Asterisk call records | none | `deploy/asterisk/conf/cdr.conf` switches the call detail records off and `logger.conf` the queue log, both would hold caller numbers; Asterisk logs to the console only, so to the container log above (T-11.7) |
| n8n executions | 7 days | `EXECUTIONS_DATA_PRUNE=true`, `EXECUTIONS_DATA_MAX_AGE=168` on the service `n8n` (`docker-compose.yml`, T-11.7); n8n's own default is 336 hours |
| Backups | rolling 30 days | retention of `scripts/backup.sh` (labelled dumps and the volume copies of `scripts/volume_backup.sh` included, #1158 E3) and a lifecycle rule on the storage; the `_before_restore_` copy of a restore is dropped by hand within `BACKUP_KEEP_DAYS` (docs/13 §4); an erasure ledger outside the database and its backups is replayed after a restore (`data_requests replay`, #1085, docs/09 §2 step 5) |
| A customer that leaves (#576) | at the removal of its stack, after the export | `scripts/remove_stack.py` removes database, volumes, folder (local backups included) and site file; the export goes to the restaurant and is then deleted by hand; one line without personal data in `<root>/offboarding/removed.jsonl` is the proof (docs/13 §8). Off-site copies run out with the rolling 30 days of the backups (Maxi's decision 9 of 15.11.2026) |
| `eval_runs` | none: a row holds synthetic cases only (L14) and no tenant; a case from a real call (docs/08 §5) needs a period here before its first run is recorded | rows stay until removed by hand (migration 048) |
| `audit_log` | 12 months, `RETENTION_AUDIT_LOG_DAYS` (365) | daily job deletes the entries; they carry no names, phone numbers or notes |
| Request log of data subjects (`docs/09_OPERATIONS_LEGAL.md` §1 U2) | Accepted 02.11.2026 under Maxi's delegation (docs/09 §1): `verification_note` is stripped 3 months after the request is answered, `RETENTION_REQUEST_DETAILS_MONTHS` (1 to 12); the row without it stays until the end of the third calendar year after the year of the answer, `RETENTION_REQUEST_LOG_YEARS` (1 to 10), then the row is deleted. Reasoning: the details are needed only to answer and to defend the answer if the requester complains; the thin row is the proof of the one-month deadline (Art. 12(3), accountability Art. 5(2)) for as long as a claim can arise (regular limitation of 3 years, § 195 BGB, which under § 199(1) BGB starts at the end of the year in which the claim arose). A request nobody answered keeps everything: its deadline is still running | table `data_subject_requests`; daily job (steps `request_details` and `request_rows`, T-11.8). `delete_after` is fixed at the answer, so a changed year setting holds for requests answered after it, and it is read on the tenant's calendar. The erasure ledger (U7) is a separate list of row ids without personal data and is not touched by this period |
| Device sessions of the operations view (`gui_sessions`, a browser's user agent), device cookies (`gui_devices`, no personal data) and failed sign-ins per client address (`gui_login_failures`) | a session 30 days after its last use (`SESSION_DAYS`), a device cookie 400 days after its last sign-in (`DEVICE_DAYS`), an address one day after its last failure once no wait runs (#570) | daily job deletes the rows; a signed-out device's session row goes at once |
| Order rows without personal fields | as long as the tax adviser asks (L18); the register is the master | kept |

---

## Migrationsreihenfolge

| Migration | Inhalt |
|---|---|
| 001 | `tenants`, `service_config`, `opening_hours`, `special_days`, `capacity`, `reservations`, `calls`, `callbacks`, `outbox`, `audit_log` |
| 002 | Extension `pg_trgm` · `menu_items`, `item_options`, `item_allergens`, `item_aliases` (Trigram-Index auf `name` und `alias`), `orders`, `order_items` |
| 003 | `item_options.price_reason`: warum eine Option mehr kostet (T-4.10) |
| 004 | `menu_items.pos_code`: Artikelnummer genau wie in der Kasse (T-4.11) |
| 005 | `service_config.reservation_lead_minutes`, `reservation_last_start_minutes`: Reservierungsbeginn je Service (T-1.14, D12) |
| 006 | CHECK on `capacity.slot_minutes`, `capacity.max_guests`, `reservations.party_size` (#252) |
| 007 | `service_config.reservation_max_days_ahead`, `reservation_max_party_size`, `reservation_max_party_size_same_day`: limits for a reservation by phone; `order_approval_above_cents` (read by `confirm` since 13.10.2026) and `turn_deadline_seconds` (read by the phone line since 13.10.2026): the two other limits of #252, in the same migration |
| 008 | `service_config.order_approval_overdue_minutes`: after how many minutes without "Passt" the card of a waiting order turns red (5); the downgrade drops the column |
| 009 | `service_config.privacy_notice_address`: where the privacy notice is, named in the phone greeting (T-11.5, docs/09 L4); empty on existing rows, a text of white space only refused; the downgrade drops the column |
| 010 | `consent_log`: one row per answer to a consent question of the agent (T-11.1, L13); the downgrade drops the table with every logged answer |
| 011 | `service_config.max_concurrent_calls` (1) and `call_limit_windows`: the limit of concurrent AI calls (D16, T-10.9); the downgrade drops both with every limit set since |
| 012 | `orders.register_entered_at`: the mark that the team typed an order into the register (T-11.6, L18); no backfill, so every older order counts as not typed in; the downgrade drops the column with every mark |
| 013 | `service_config.call_mode_chosen_at` and `call_mode_windows`: the mode by weekly windows and the time of the team's last tap (T-8.1); no window and no tap backfilled; the downgrade drops both with every window set since, `call_mode` stays |
| 014 | `service_config.overflow_needs_approval`: the approval step of `overflow` can be switched off (T-8.2); true for every existing row, so nothing changes until the restaurant sets it; the downgrade drops the column and brings the step back |
| 015 | `special_days.status` and `like_weekday`, `uq_special_days_suggestion`, `service_config.holiday_region`: statutory holidays as suggestions the team answers (T-9.5); every existing special day becomes `set`, nothing changes; downgrade deletes suggestions and dismissals, a day "like a weekday" keeps its own weekday, the region goes |
| 016 | `bridge_heartbeats`: the time of the print bridge's last poll (T-8.3); nothing backfilled, the downgrade drops the table and the next poll writes it again |
| 017 | `uq_special_days_set`: one `set` row per tenant and date (#441); the upgrade first lists every date with two `set` rows and stops without a change, the team decides which row holds; the downgrade drops the key |
| 018 | `delivery_zones`, `customers`, `addresses`, `recognition_objections`, `orders.address_id` and the foreign keys of `orders.customer_id` and `orders.address_id` (T-6.1, L12); nothing writes them yet, T-6.2 and T-6.5 do, T-6.7 deletes; the downgrade drops the four tables with every row and empties `orders.customer_id`, and refuses while an objection to recognition exists (restore the backup instead, #685) |
| 019 | `data_subject_requests`: the request log of data subjects (T-11.8, U2); nothing backfilled, the lines of the interim file are moved in by hand (docs/09 §2); the downgrade drops the table with every logged request |
| 020 (after 021) | `menu_items.register_price_cents` and `register_price_rejected`: what the price check found (T-4.9); every dish starts without a difference; the downgrade drops both, the next check finds the differences again and a rejection has to be repeated, `audit_log` keeps it |
| 021 | `complaint_rules`: the catalogue of fixed answers to a complaint, empty (T-10.11, D19); nothing backfilled and nothing seeded; the downgrade drops the table with every rule, booked remedies stay on their cards and in `audit_log` |
| 022 | `recordings`: one row per recorded call, unique on `call_id` (T-11.3, L2); the downgrade drops the table, and the files it named stay in the folder without a way to find them. On top of 019 until the PRs of T-4.9 (020) and T-10.11 (021) merge: the later PR moves its `down_revision` |
| 023 | `service_config`: default waits 30 and 60 minutes, a tenant on the old 20 and 45 moves, a changed wait stays (Maxi, 02.11.2026); the downgrade moves rows on 30 and 60 back |
| 024 | `service_config`: the two wait columns become the standard and keep their values, and each service gets a wait for today with its end (T-3.14, #505); the downgrade drops the waits for today, so the standard holds |
| 025 | `capacity.notice_minutes`, default 0: how long before its time a table can be reserved (T-3.13, #499); the downgrade drops the notices |
| 026 | `service_config.pickup_enabled`, `reservations_enabled`, default true: the switches next to `delivery_enabled` (T-3.10, #495); the downgrade drops them |
| 027 | `orders.booked_on_own_line`, `reservations.booked_on_own_line`, default false: the draft notes whether the booking's number is the line its call came from (#523); the upgrade fills it from the caller IDs still there, a row whose caller ID is gone stays false; the downgrade drops both, and what a cleared caller ID said cannot be read back |
| 028 | `floor_areas`, `dining_tables`, `table_combinations`: the floor plan of T-3.11 (#496); nothing existing changes and nothing reads them for a booking (D28); the downgrade drops the three with every room, table and pair the team drew |
| 029 | `reservations.call_id` nullable, `reservations.source` (`agent` / `tablet`, default `agent`) with the CHECK that an agent's row has its call and a tablet's none, and `reservation_tables`: reservations the team enters by hand, seated on the floor plan (T-3.12, #497, D30); existing rows stay the agent's; the downgrade deletes every tablet reservation with its seating (backup first) |
| 030 | `gui_accounts`, `gui_sessions`, `gui_setup_links`, `gui_devices`, `gui_login_failures`: the restaurant's login to the operations view (#570, D34); new tables only; the downgrade drops them, which signs out every device and needs a new setup link |
| 031 | `gui_accounts.team_pin` readable (CHECK 4 to 6 digits) instead of `team_pin_hash`: the operator sees and sets the team PIN (Maxi 09.11.2026); a hash cannot become the PIN, so the upgrade empties every team PIN and the operator sets it again (`gui_access pin --set`), and the downgrade drops them the same way |
| 032 | `gui_accounts.admin_pin` readable (CHECK 4 to 6 digits, never the team PIN) with `admin_failures`, `admin_last_failed_at`, `admin_blocked_until`, and `gui_sessions.admin_until`: the owner's admin PIN (#570 part b, D34 points 3 and 8); new columns only; the downgrade drops them, so every admin PIN is gone (backup first) |
| 033 | `service_config.team_phone_today` and `team_phone_today_until` (CHECK both or neither), `staff_changes` with a partial unique index on open cards: staff changes and their check cards (#570 b, D34 point 4); new columns and a new table; the downgrade drops them, a staff number for today and every card are gone, hours written stay (backup first) |
| 035 | `tenants.customer_key` (CHECK on the form, unique): the customer's key, by which provisioning finds the tenant it created (#573); a new column only; the downgrade drops it, after which a rerun of provisioning refuses because the stack already holds a tenant |
| 036 | `calls.line_note` (CHECK on the closed list, today `no_caller_audio`): the note on a call nothing of the caller reached (#651). Down drops the column and the notes; no call is lost |
| 037 | `complaint_rules.phrases` holds no NULL element (CHECK with `array_position(phrases, NULL) IS NULL`, #692). Up drops the NULLs of an existing row and fails on a row of NULLs only, which is fixed by hand; down restores the old check and changes no row |
| 038 | `gui_sessions.admin_active_at`: the owner's idle clock, 15 minutes without an owner page or write ends owner rights (#600); new column only, rights open at the upgrade end at once; down drops it |
| 039 | `calls.is_test` and `reservations.is_test` (BOOL NOT NULL, default false): the rows of a self-test call (#574); new columns only, false for every row; down drops them and refuses while a test call is left |
| 040 | The outbox type `admin_pin.wrong` (CHECK `ck_outbox_event_type` extended, #827 F4); the downgrade deletes the rows of that type |
| 041 | The outbox type `operator_access.changed`: a setup link, a PIN set or devices signed out by the operator, pushed to the owner and to `ops` (#811); the downgrade deletes the rows of that type |
| 042 | `reservations.off_hours` (BOOL NOT NULL, default false) with CHECK `ck_reservations_off_hours_tablet` (only a `tablet` row is marked): a table the team booked outside the opening hours on purpose (#819); a new column only, false for every existing row, since whether an older table was meant cannot be read back; down drops it, and the marked tables come back on the list of guests to call (backup label `before_migration_042`) |
| 043 | Index `ix_audit_log_tenant_action` (tenant, action, id) for the version of the operator's page (review of #837); up and down change no row |
| 044 | `reservations.replayed_at` (TIMESTAMPTZ, empty for every existing row) and index `ix_reservations_call_id` for the seat count's newest-row check (#908): the index took 80 drafts of one call at 144,000 rows from 701 ms to about 3.5 ms; up and down change no row, down drops the column with what it holds |
| 045 | The callback reason `order_open` (CHECK `ck_callbacks_reason` widened, #977): the cards written so far with the fixed read-back sentence move to it; the downgrade gives them back as `not_understood` |
| 046 | Partial index `ix_outbox_tenant_order` on (tenant, `payload->>'order_id'`) where that key is set (#980), for the tickets of one order (`send_ticket`, `last_reason`, the newest revision on the print bridge's claim and ack): at 60,000 outbox rows the newest-revision lookup went from a 7.9 ms sequential scan to 0.07 ms; up and down change no row |
| 047 | Partial unique index `uq_callbacks_open_per_call` on (tenant, call) where `status = 'open'` and not deleted (#981). Before it, a second or later open card of a call (the oldest by `created_at` stays open) is closed as done by `migration:047` with the time of the migration (its retention counts from its creation, #1158 D3), under a SHARE ROW EXCLUSIVE lock of `callbacks`; the downgrade drops the index and opens exactly those again. The workbench copy (24.11.2026, 3 open cards) had none |
| 048 | Table `eval_runs`, one row per eval run (docs/08 §3, T-5.1); a new table only, up changes no row; down drops it with every stored run, the JSON reports in `evals/reports/` stay |
| 049 | Table `job_heartbeats`, the end of the dispatcher monitor's last pass, read by `/health` (repo audit of 13.12.2026, infra-1); a new table only, nothing backfilled (`/health` counts from the API's start until the first pass); down drops it |
| 050 | Indexes `ix_audit_log_entity_id`, `ix_orders_call_id` and `ix_calls_tenant_external_session` (tenant, platform session) for per-call lookups (repo audit of 13.12.2026, #1266 item 13); plain, not concurrent, each built and dropped in a transaction of its own with a 1 s lock timeout, so the migration never holds two tables and cannot deadlock with a live call's write (deep review); a writer that holds a table longer makes it stop at 049 with the indexes built so far, and the next run builds the rest; up and down change no row |
| 051 | `ck_calls_intent` takes `sales`: a sales caller the agent turned away with a fixed sentence (Maxi, 14.12.2026, `loop.DECLINE_CALL`); up changes no row, down moves sales calls to `unknown` before it narrows the check again |
| planned, next free number | `eval_cases` |

### Operator database (#571, docs/23 §5)

Not a customer's database: the operator stack's own, migrated as its owner with `bash scripts/migrate.sh --operator` (`alembic -c db/dashboard/alembic.ini`, the dashboard itself connects as a role of its own, #827 F5), revisions `op001` on (`db/dashboard/migrations/`). It holds no guest data.

| Migration | Content |
|---|---|
| op001 | `operator_accounts` (name unique, CHECK `^[a-z0-9._-]{2,40}$`; scrypt `password_hash`; `totp_secret` readable, `totp_last_step`; `failures`, `last_failed_at`, `blocked_until`), `operator_recovery_codes` (SHA-256 of a single-use code), `operator_sessions` (SHA-256 of the cookie token, `created_at`, `last_seen_at`), `operator_devices` (SHA-256 of the device cookie with its own failure count), `operator_login_failures` (per client address), `operator_audit` (`at`, `actor`, `action`, `target`, `detail`); the downgrade drops every table and with them every operator account |
| op002 | `operator_customers` (`key` with the CHECK of a customer key, `api_url` and `ops_token` each unique, `added_at`): the stacks the dashboard reads (docs/23 §8); the downgrade drops the table |
| op003 | `operator_passkeys` (`credential_id` unique, `public_key`, `sign_count`, `name`, `created_at`, `last_used_at`), `operator_challenges` (`bound_to`, `purpose`, unique together; `challenge`, `expires_at`), `operator_sessions.stepped_up_at` and `.pending_totp`, `operator_accounts.totp_secret` nullable (an operator with two passkeys may remove TOTP). The downgrade drops every passkey and gives an account without TOTP a random secret nobody has seen: its recovery codes still open it, `python -m api.dashboard.cli reset` gives it new factors |
| op004 | `operator_challenges.client_address` (text, indexed): the client address of a sign-in challenge, so one address holds at most ten live ones (#827 F1, docs/23 §5); empty for a session's challenge. The downgrade drops the column |
| op005 | `operator_pushes` (`message`, `created_at`, `next_attempt_at` indexed, `attempts`, `sent_at`, `last_error`): the operator's pushes to `ops`, written by the request and sent by the dashboard's sender, never dropped (#827 F3, docs/23 §5). The downgrade drops the table with what still waits |
| op006 | `operator_sessions.passkey_stepped_up_at` (nullable timestamp): when the session last showed a passkey on the step-up, never set by the sign-in; once the account has a passkey a change of its factors needs one of the last five minutes (D37, #884, docs/23 §5). The downgrade drops the column |
| op007 | index `ix_operator_login_failures_last_failed_at` on `operator_login_failures.last_failed_at`: each sign-in attempt forgets the counters whose last failure is a day old without reading the whole table (#888 S11). The downgrade drops the index |
| op008 | `menu_intakes` (`id` uuid, `customer_key` to `operator_customers.key` with cascade, `created_by`, `created_at`, `touched_at`, `deleted_at`) and `menu_intake_files` (`id` uuid, the file's name on the volume, `intake_id` with cascade, `kind` CHECK jpeg, png or pdf, `size_bytes` CHECK 1 to 20 MiB, `added_at`): a customer's menu uploads on the operator stack's private volume (#572, docs/23 §9); pages and refusals are the sanitiser's result files, not rows. The downgrade drops both tables |
