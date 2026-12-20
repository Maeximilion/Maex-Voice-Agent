# 01 – Project Status

> **This document is updated every session.** It's the only place that shows where the project really stands.
> Status: 20.12.2026 · Stage 1 (Reservation through-cut) · Next gate: **G1** · Status version: 3.8.23

---

## Summary

Older summary paragraphs: `docs/HISTORY.md` section "Summary (archive)". Current state is in "What's Next" and the header.

---

## Roadmap: where we are, where we're going

| Stage | Goal | Gate | Status |
|---|---|---|---|
| P Plan | Plan released | – | passed 11.09.2026 |
| **0 Foundation** | Clarify facts, rights, budget, vendors | G0 Go/No-Go | passed 30.11.2026 (D40) |
| 1 Reservation through-cut | full chain once real (test number → AI → tool → DB → GUI) | G1 | running since 30.11.2026 |
| 2 Pickup | menu understood reliably, order to kitchen correctly | G2 | open |
| 3 Delivery | address and zone without error | G3 | open |
| 4 Learning & shadow measurement | measure real error rate without customer risk | G4 | open |
| 5 Overflow operation | AI answers, only when team doesn't pick up | G5 | open |
| 6 Primary operation & ongoing | AI picks up first, team fallback, monthly review running | Monthly review | open, target state |

**We are here:** Stage 1 (G0 passed 30.11.2026), block "Stufe 2: Abholung" (`docs/07_WORKPACKAGES.md` Block 3): a pickup order runs end to end in the text phone and on the tablet, the first real print on site is next, see "What's next". **Where we're going:** Stage 6, ongoing operation with AI as primary intake and team as fallback.

---

## Gates in Detail

| Gate | Content | Status |
|---|---|---|
| P | Plan released | passed 11.09.2026 |
| G0 | Budget · Rights · Telephony path · Vendor chosen · Stage order | passed 30.11.2026 (D40). Evidence: budget D17; legal questions answered 20.10.2026 (D9, D20), their duties wait for G4 and G5; telephony path with one AI call at a time: T-10.1 step 1 (28 of 28 points) and step 2 (28.10.2026), the T-10.2 wire run of 14.11.2026 (six of eight rows go, Maxi's reading 22.11.2026), measurement log `docs/20_VOICE_LAYER.md` §11; voice path D18; stage order E2. Gate review 30.11.2026: no P0 |
| G1 | Reservation through-cut, 20 test calls error-free | open. First: the go rows of the T-10.2 wire run again on the router with current main (D40) |
| G2 | Pickup, evals on target, 0 guessed items | open |
| G3 | Delivery, zone check error-free | open |
| G4 | Shadow measurement, AI ≥ team baseline | open |
| G5 | Overflow operation, 2 weeks on target | open |
| G6 (optional) | Several AI calls at once and the access for sales: a device in the restaurant, the SIP trunk as fallback (D40) | open, last; G1 to G5 do not wait for it |

---

## What's Next

Finished items: `docs/HISTORY.md` sections "What's Next and Open Decisions (archive, finished rows, 14.12.2026)", "What's Next and Open Decisions (archive, finished rows, 11.12.2026)", "What's Next and Open Decisions (archive, finished rows, 30.11.2026)", "What's Next and Open Decisions (archive, finished rows, 10.11.2026)" and "What's Next and Open Decisions (archive, process rows, 19.11.2026)".

**Reminder for 2027-02-10, the end of Maxi's Ultra plan (#1193):** check that `get_usage` reports the new plan name and that the Orchestrator's `max` profile took over: the pane footnote says "profile max (by plan)" and the first ORCH-STATUS line has `used=` and `reset=` instead of `today=` and `profile=ultra`; no hook blocks by the week any more (Maxi, 19.12.2026). Nothing needs a code change; a pinned profile (`/orch profile`) would hold it back.

**#892, the public site (built 20.11.2026, PR open): the landing page and `/anfrage` exist as `api/site/`, nothing is deployed.** Open, each Maxi's: the final public copy, the legal notice and privacy text (placeholders marked not publishable), the mail service, target address and privacy text of the inquiry form (it stays disabled until `SITE_INQUIRY_ACTION` names a route), the sign-in target before the first stack is online (`SITE_LOGIN_URL`), hosting of the site (#840). The tablet demo `/tablet-demo` is built as way B in four tasks (docs/06 §11): B1 (the build from the real view with invented data, the route manifest and its drift test) is merged (#894); B2 (the fake backend in the visitor's browser: header, orders, callbacks, the example call) is merged (#895); B3 (the sheets "Gericht aus", Korrigieren, Reservierung, team number and a date's hours, the filters of Anrufe and Menü, the owner's pages shown and locked, the label "Beispielwerte, keine Messwerte") is merged (#899); B4 (the floor plan) is merged (#900). The landing page links the demo since 21.11.2026 (`DEMO_PATH` is `/tablet-demo`, #903), and the static export carries it. The invented menu carries invented prices (card totals, Menü page): the page says "Beispielkarte: erfundene Gerichte und Preise, kein Angebot", the final wording belongs to the copy review. Assumption (B1): the invented dishes carry invented prices, as the real board shows totals. Scrolling was measured in headless Chrome only, not on a phone. Private preview (20.11.2026, PR open): `SITE_PREVIEW` on by default (sign-in greyed with its reason, form not sendable, `noindex, nofollow`, robots.txt allows crawling), `python -m scripts.site_export --zip` writes the site as plain files with an Apache `.htaccess` (headers, 404 page) into `site-export/` and a zip beside it, legal texts from `SITE_LEGAL_DIR` outside the repo. Host decided by Maxi on 20.11.2026: a netcup webhosting package (Apache with Plesk, plain files); the export of `6b8ae339` was uploaded to its test address by the coordinating session and checked there. The domain, the certificate and the HTTPS redirect in Plesk stay Maxi's.

**#651, a caller we cannot hear (Maxi's decision of 11.11.2026): the mark, the alarm and the call list are built, two points are open (the tablet look is Maxi's, the third is a choice).** Built: `calls.line_note = no_caller_audio` and the monitor's alarm after `ALARM_NO_AUDIO_CALLS` such calls in a row; the call still ends as a silent one, without the team. The marked number with its note is in the call list `/gui/anrufe` (T-8.7, #661, first form). Open: (1) Maxi looks at the page on the tablet: the mark uses the view's warning colour, not yellow; (2) done 14.11.2026: a caller leg whose RTP is blocked in transit (iptables DROP on the media ports, 283 packets dropped) leaves the note and rings nobody, a drill point (128); (3) a caller who is hard to understand: the ladder already ends such a call with the team or a callback card (tested), the proposal to end it with a call-later sentence instead needs Maxi's choice and its own issue, Opus 5.5 `high`. The decision in full: the comment on #651. Maxi's own view across all restaurants is the operator dashboard #571, not the admin mockup, which is one restaurant's view.

### In Claude Code (can start immediately, without vendor)
3. **T-10.2 ran on the wire on 14.11.2026: six rows go, two no-go; G0 takes it with conditions (Maxi's reading, 22.11.2026).** The two no-go rows are limits of the router access: the second caller is the failed router test that starts T-10.12, and the rows Asterisk down, second and third caller run again on the trunk. Go: `voice` down, a crash mid-call, the model down, a live handover, a team that does not pick up, the loop test (docs/20 §11). No-go: with Asterisk down the test number is "not reachable" because no team telephone is assigned to it at the router, and a second caller during an AI call is not put through. #768 (the Asterisk crash after a team leg) is found and fixed (Done, 14.11.2026). Open: #769 (router setting, second caller, the caller's number on the team telephone, the transfer reason of a model outage, conversation quality); the two rows run again on the trunk (T-10.12). The 30 s of the go rest on Asterisk's times and Maxi's word that every row that rang stayed clearly under 30 s by his clock; the sheet was not scanned
4. **T-3.5** the five-minute operating test on a real tablet with a team member (needs a person, not code; T-3.2 and T-3.4 done 18.09.2026). Protocol ready 16.10.2026: `docs/vorlagen/bedientest_protokoll.md`, method in docs/06 section 8; Maxi runs it with two different team members, one after the other, and records both verdicts here (full text: docs/HISTORY.md)
6. **Team notifications, setup on the server (D13 built 05.10.2026):** the workflow `n8n/team_events.json` publishes to the push server, the service `push` in the Compose stack; run end to end in a throwaway stack. (full text: docs/HISTORY.md)
7. **Next sessions, one worktree and chat each** (handover 04.10.2026, text phone allergy guard, `docs/00_PCF.md` §13): the translation sweep (`docs/english-code-comments`, running, no PR yet). Built since: backup and restore scripts, daily cron and a rehearsed restore (04.10.2026), enough for the backup before the real import in item 3 (full text: docs/HISTORY.md)
8. **Demo of the operations view without a phone** (handover 05.10.2026, `docs/00_PCF.md` §13, carried over from the closed PR #191): steps for a local run with `make up`, the test menu and `sim.cli`; proposal `make demo` (test menu plus replayed calls in one command) waits for Maxi's yes
12. **T-11.1 done 25.10.2026 (two PRs, #368 and the L17 PR):** left with it, each a decision or a run, not code: the real-model targets `allergie_0001`, `allergie_0019`, `abholung_0066`, `lieferung_0013` and `reservierung_0038` on the local llama-server (GPU, Maxi names the start), and Maxi's word on the assumptions under "Consent to the allergy note". The allergen list on the website (L17) stays Maxi's
14. **Follow-ups of the security audit (#252), decided by Maxi on 12.10.2026. Built 13.10.2026: the reservation limits with their migration (first bullet). Not built: the rest.** One pull request each, routed by the table in CLAUDE.md §6; the values go into `service_config`, never into code (rule 1). (full text: docs/HISTORY.md)
    - **Silence while the model answers (built 13.10.2026 for the 10 seconds, summary above, branch `feat/252-turn-deadline`):** 15 seconds until the handover if the agent can say "Bitte warten Sie einen Moment" in between, 10 seconds if it cannot. Saying a sentence while a turn runs needs the voice layer (T-1.11); until then 10.
    - Left in #252 for later: `USER` in the Dockerfile (PR #359 left it: the dev container writes into the mounted checkout); the installer and the Ollama archive are checked by SHA-256 since PR #360; with T-1.11 the lock per call and the call limit for a silent caller; with #64 the deletion of outbox payloads and caller numbers (full text: docs/HISTORY.md)
18. **Maxi's order of 02.11.2026: work through every open issue that needs no money and no hardware.** State and order: `docs/HISTORY.md`, handover of 02.11.2026 (older handovers: `docs/00_PCF.md` §13).

Sequence of first seven sessions: `docs/07_WORKPACKAGES.md` § recommended order.

Details and full list: `docs/07_WORKPACKAGES.md`. Mirrored on GitHub as issues: nine group issues per block (#5 through #13), 68 work packages as sub-issues, labels per stage. Status maintained here in docs, mirror follows.

16. **Handover 30.10.2026 (`docs/00_PCF.md` §13):** #441 is merged (migration 017, `uq_special_days_set`). The workbench is at migration 018 since 01.11.2026 (backup `before_migration_018`, `api` and `dispatcher` rebuilt, 173 dishes and 11 allergen rows unchanged); `holiday_region = 'BW'` waits for Maxi's word. Open for Maxi: the T-9.5 assumptions under Made Assumptions

### In Chat (Maxi)
- **C1** Current state: register, phone system, call volume, menu format, baseline measurement, legal check
  - **Legal check answered 20.10.2026 (docs/09 §1). Maxi's paper duties, all before the first real call unless noted:** privacy notice on example.com, which also names the call log (L4, L15); record of processing (L9); DSFA v0.1 finished with this result and the officer's advice (L10, D9), with the balancing for caller recognition (L12) (full text: docs/HISTORY.md)
  - **Compliance check of 11.11.2026 (legal plugin; docs/09 §1, last block, with the status of every duty):** the answers were checked against the sources and every code duty is built; open are Maxi's paper duties and #637 (#638 built 11.11.2026). New for Maxi: report the officer and publish the contact (D9, decided again 11.11.2026: Maxi himself); hold the team briefing and keep the signed sheet (N3, AI literacy); the printed delivery terms and the printed allergen list with the additives go with every delivery and every pickup ordered by phone (N2, L17); the tax adviser gets the retention question of `docs/vorlagen/verfahrensdokumentation_telefon.md` section 6
  - Start the call log now (`docs/17_ANRUFPROTOKOLL.md`), two weeks give a first baseline. The log records only the hour since T-11.4 (legal check L15): write `18` or `18 Uhr`; a row with minutes is cut to the hour on the next run of the script. Still missing for any recording: handsets
  - **Phone line (26.09.2026):** Fritz!Box 6591 Cable on a cable line, three numbers; callers use one number only. Business cable tariff with **4 voice channels** and up to 10 numbers (provider's service description, table "Telefonleitungen/Sprachkanäle", checked 26.09.2026). (full text: docs/HISTORY.md)
  - **Register data (26.09.2026):** converter built (T-4.11), mapping in `docs/14_MENU_IMPORT_FORMAT.md` §Quelle Kasse. In the register: shorten the four names cut at 40 characters (32B, 35C, 38E, 15C) and the two extras cut at 16 ("Panierte Hühnerb", "Nudeln statt Rei"); remove the allergen test entries (13, 14, 35A, 15C) or confirm them (full text: docs/HISTORY.md)

---

## Open Decisions

Decided D1 to D30: `docs/HISTORY.md` section "What's Next and Open Decisions (archive, finished rows, 30.11.2026)"; D35 to D39: section "What's Next and Open Decisions (archive, finished rows, 11.12.2026)"; D40: section "What's Next and Open Decisions (archive, finished rows, 16.12.2026)".

| # | Question | Who | When needed |
|---|---|---|---|
| D4 | Voice: natural or audibly synthetic. **12.10.2026:** Maxi heard the test-phase voice (Piper `thorsten`) and finds it not clean, also before the telephone line; it stays for building and testing only. His idea, kept for later: his own voice, synthesized. (full text: docs/HISTORY.md) | Maxi | Stage 1, dialog test |
| D15 | Operation model: which of the shortlist (Mistral Small, Claude Haiku 4.5, Gemini Flash via Vertex EU) goes into operation, and the vendor's DPA. Shortlist decided 06.10.2026 (Maxi); the pick is the smallest model with all hard eval metrics at 0 and latency in budget (`docs/18_MODEL_SELECTION.md` §3) | T-5.3 measures, Maxi decides | before G1 |
| D22 | Status and history layout (Claude setup audit, 19.10.2026). `/start` now reads only the current sections of this file. Done in #562: the Summary, older Done rows, older Changelog lines and settled assumptions moved into `docs/HISTORY.md`, merged with git's built-in `union` driver (tested: two parallel entries merge (full text: docs/HISTORY.md) | Maxi | before the status is restructured |
| D23 | A `deny` rule for `.env` in `.claude/settings.json` (Claude setup audit, 19.10.2026). Since 19.10.2026 an `ask` rule makes Claude ask before its Read tool opens a `.env`; tested headless, the Grep tool and `cat .env` still read it. (full text: docs/HISTORY.md) | Maxi | after the next gates (Maxi, 19.10.2026) |
| D31 | Which further mechanics of MaexSocial's labels and gates are taken over (Maxi asked 05.11.2026 to look; names stay this repo's)? Already the same here: assignee, type label and milestone per PR and issue, project status sync, daily maintenance. (full text: docs/HISTORY.md) | Maxi | open |
| D41 | ~~Course: which gate comes first?~~ **decided 14.12.2026 (Maxi):** the project works gate by gate, G1 first. G1 covers table reservations only (`docs/00_PCF.md`, "Gate G1"): 20 role-play calls (noise, dialect, interruption, human request) all booked correctly or escalated cleanly, latency on target, cost per call measured, outage test. Until G1 is passed no new guards, word lists or invented eval cases are built for order, wish or allergy edge cases; an allergy stays a kitchen note on the dish. A review of 14.12.2026 found three G1 criteria without a written definition; they are defined in `docs/vorlagen/g1_rollenspiel_protokoll.md` and `docs/08_EVALS.md` section 9 (the cost formula there is a proposal Maxi confirms). | Maxi | decided |
| D42 | G1 latency rule. **Decided 14.12.2026 (Maxi): "Workbench p50 1.5 s"**: p50 1.5 s per caller turn, measured on the workbench (`docs/08_EVALS.md` section 9); the time runs to the start of the real answer; a filler sentence of the core ("Einen Moment, ich schaue nach.") is no answer start (Maxi, 14.12.2026: "No, real answer"). p95 2.5 s of 27.11.2026 stays as it was (assumption: Maxi named no p95). Measured state: the default model `qwen3.6-35b-a3b` takes about 2.96 s p50 per turn (G1 reservation run of 14.12.2026, #1104, `docs/18_MODEL_SELECTION.md`), so the rule is not met yet. With the code levers alone the real answer lands near 1.9 s p50 on the default model and 1.7 s on Qwen4 with MTP (#1104, comment 7703101947): not met today either. Levers in the core: keep the checked slot in the state (#1104 fix, this PR) and one model request per tool turn (own task). On the whole phone path 3.57 s p50 on 19.12.2026, with ear and pauses (docs/22); a shorter turn end saves nothing. | Maxi | decided 14.12.2026 |

---

## Made Assumptions (subject to change)
- **The kept question, redo of #1244 step 1 (13.12.2026), Claude's choices on Maxi's word "Finish it by yourself", open for Maxi:** (a) only the search's own question word for word, as the one question of the model's sentence, counts as asked (`search._ambiguous`'s sentence, which the prompt asks the model to speak); a model that paraphrases it, or asks another question beside it, keeps no question, and the call goes on as on `main`; (b) the answer is information for the model only and takes no dish back: which dishes an order may carry stays `known_item_ids`, the read-back with its yes stays the guard (the review's first design rule); (c) the question has no entry in `_HEARD`: a yes or a correction counts through the dish it brings, and a call circling around one dish reaches the team after `UNHEARD_TURNS` as on `main`, although #1244 item 1 named `_HEARD`; (d) "Gern" and "Gerne" alone are a yes to this question, "Passt", "Stimmt", "Danke" never; (e) a sentence with an allergy keeps no question (design 1+ asks one question for both in step 3); (f) the guest's own words go to the model as `guest_said` beside the question (their first 300 characters), not yet to `search_menu` beside the model's `query`: no reader takes them before step 2; (g) the state names the question by its words, never by id; (h) no new prompt text: the field's names say what it is, and the core's prompt budget has no room. The remedy offer's yes words are #1248.
- **The ring while the model loads (plan #1181 item 40, 12.12.2026), Claude's choices on Maxi's decision in #1182, open for Maxi:** (a) a call rings at most 6 s after `voice` got it (`RING_SECONDS`), 4 s inside the dialplan's 10 s before the team takes over, which stays as it was; (b) at that limit it is answered and greeted as before while the load goes on, never sent to the team for the warm-up; (c) the 480 s idle setting stays the trigger, so a call within it rings no longer than before, and `.env.example` sets it to 480 while the code's default stays 0 (off, for a hosted model); (d) a caller who hangs up while the AI leg rings gets a callback card from 5 s of its ringing on, Claude's reading of Maxi's 5 s for team legs (#1062); (e) the AI leg's `Dial` gets `r`, so the caller hears ringing while `voice` holds its answer, which the media channel does not signal.
- **No allergen column in the menu review (#572 PR 3, 08.12.2026), Claude's reading of the 01.12.2026 decision:** an allergy is a dish note, the agent states no allergen facts, so the review sends no `item_allergens.csv` and the import leaves stored lists as they are; decision 3 of #572 (owner confirms allergens on the tablet) is moot.
- **Menu import reason (#572 PR 2, 08.12.2026), Claude's choice, open for Maxi:** a reason category `menu_change` ("The restaurant's menu is set up or changed") that only the menu import takes (`core/ops_reason.py` `MENU_REASONS`); the other ops routes keep their four categories.
- **Consent to a recording (T-11.3, 02.11.2026), Claude's choices, awaiting Maxi before `RECORDING_ENABLED` goes on:** (a) U1 stays word for word, and it leaves out two things L2 lists: how to stop, and that it is voluntary. (b) The team-leg stop is a product choice: no ear hears "Aufnahme stoppen" there, so a team member presses `*7`, and either side can. (c) An unclear answer is not asked again: no consent, and the sentence is the guest's first turn; in `shadow` the team rings. (d) A "ja" said into the question counts as nothing, as an answer into a read-back does; silence behind it is no consent. (e) A hangup on the question writes no row: nothing was answered. (f) A withdrawal is a row with the caller's words as `question` and `no`, behind the yes; no new answer value. (g) An erasure marks the recording and the job takes the file within the hour: `api`, where the request runs, does not hold the folder. (h) **Accepted by Maxi, 03.11.2026** (the silent end and the limit below): "Aufnahme stoppen" said into the farewell or the sentence before a ... (i) An AI call is one stereo WAV written by `voice`, the media channel has no way to start the telephone system's recording in mid-call; a `shadow` ... (j) The model is told nothing, so a guest's "Wird das aufgezeichnet?" gets the model's own answer; a sentence of the code for it is not built. (k) A leg nobody answered leaves a header-only file and its row until the 30 days are over. (l) The dispatcher runs as user 10001 in development too, to reach the folder. (m) The files lie unencrypted in the Docker volume, reachable only by the three services and root on the host; the DSFA should say so.
- **Requests of data subjects, #888 S3 and S4 (23.11.2026), Claude's choices, awaiting Maxi:** (a) the access copy goes only through a call back to the verified number (read out, or a mail address agreed on that call), never to a number or address the guest only names and not by post (a delivery draft from any line can plant an address under the guest's name and number), and an erasure or objection is confirmed on such a call before it runs (docs/09 section 2 steps 4 to 7, one line on the tablet's "Daten" page); (b) a cancelled reservation no longer verifies anyone, since the tablet can cancel a draft (#862) and the row keeps no trace of a yes: a guest whose only booking was a cancelled table names another day or the delivery address, or gets `not_verified`. A cancelled order still counts: the board cancels only confirmed ones.
- **Requests of data subjects (T-11.8, 28.10. and 02.11.2026), docs/09 section 2, open for Maxi:** (a) whether asking the guest for verification details stops the one-month deadline (the procedure assumes it does not); (b) whether `consent_log` rows stay after an erasure (the procedure keeps them as the proof of L13, without a number); (c) what an objection covers beyond caller recognition. (e) the name is compared as the row carries it, so "Thomas Müller" does not open a row "Müller": a row is never reached by a guess, the team types ... (f) a second number counts only with a detail of its own and with the guest's word for it (`--phone`, see (o)), a number the guest merely names opens ... (g) a call or callback that also carries a second guest's name waits for the guest's word by id, like one with only the number; (h) an erasure runs whole or not at all: an open row refuses it unless the guest keeps it with `--keep`, because a second run could no longer find a ... (i) the ledger goes to stdout and is appended on the host, since the container's root is read-only and no new mount was added, so a write that fails ... (j) no button: the mockup's search by number contradicts U2 and the admin view has neither a page nor a PIN, so the row's "job" is a server command; (k) `outcome` and `reference` are checked by the table instead of being free text, as they outlive the details by years; (l) a customer whose orders already lost their name is reached by a name with the day of `last_order_at` (`last_contact_at` dropped by #888 S4: a callback moves it on the presented number alone), the only dates such a ... (n) when one day or the address opens the name on two numbers, the job refuses (`ambiguous`, exit 1) instead of joining them, and the number the ...

- Python 3.12, FastAPI, PostgreSQL 16, Alembic, pytest, ruff
- GUI as FastAPI + Jinja2 + HTMX + SSE, one container, no Node build
- One location (<Pilotbetrieb>), but multi-tenant schema: each location-related table carries `tenant_id`
- German as the only language in stages 1–6
- Payment at pickup or delivery, no phone payment
- Domain logic errors respond with HTTP 200 in envelope so voice platform presents them to agent; only missing auth is 401
- Seed never overwrites `service_config`: live switch (mode, delivery, wait time) belongs to team
- A draft holds its seats only while its call can still confirm it (#250, 12.10.2026): the call has not ended and the draft is younger than `service_config.max_call_seconds`. After that it no longer counts in `check_slot`, with no cleanup job; the row stays `draft`. `confirm` checks the seats again under the day lock and answers `conflict` ("in der Zwischenzeit leider vergeben") when they went to someone else. The conversation core cuts every call by the same `service_config.max_call_seconds` the hold uses (the phone line since 12.10.2026, the text phone, the dev phone and the evals since 14.10.2026, #207). A draft that a correction replaced holds no seats against other callers any more: only a call's newest row does, by `replayed_at` where the guest went back, else `created_at` (#908, 22.11.2026); against its own call no draft counts (#207, 14.10.2026), so a party that fills the window can move to another time in it during the call
- Each write writes `audit_log` (`actor: agent`, `action: reservation.draft_created` or `reservation.confirmed`), inline in domain code. Two places don't justify a shared helper yet; check again at three

---

Settled assumptions: `docs/HISTORY.md` sections "Made Assumptions (archive)" and "Made Assumptions (archive, accepted 19.11.2026)".

---

## Open Points from Reviews

81 recorded review findings, each with its trigger, live in `docs/24_OPEN_REVIEW_POINTS.md` (moved there 19.11.2026). `/task` reads the rows that name its task or files.

## Blockers

| Blocker | Blocks | Resolution |
|---|---|---|
| Duties of the legal check open (questions answered 20.10.2026, checked against the sources 11.11.2026) | every real customer call; processing of real call recordings (C7 / T-7.x) | the status table at the end of `docs/09_OPERATIONS_LEGAL.md` §1: Maxi's paper duties (drafts in `docs/vorlagen/`, the officer's report first) and #637 before the first real call |
| Own voice layer not built (decided 07.10.2026 instead of a vendor) | real test calls, G1 (G0 takes one AI call at a time, D40; two calls at once in G6) | Block 1c in `docs/07_WORKPACKAGES.md`; step 2 of T-10.1 needs access to the pilot's router |
| Menu data not structured | Stage 2 complete | converter built (T-4.11, 26.09.2026); the card number format takes `25G` and sushi `S12` since T-4.12 (50 dishes); the first real import with `--allergens-confirmed-by` is still open |
| Docker Hub rate limit on first `make up` possible (occurred 16.09.2026 once, cleared after wait) | image build | `docker login` with free account, see README, section Known Issues |

---

## Done

| Date | What |
|---|---|
| 20.12.2026 | **A phone number said in pieces is joined and the table is booked (#1104 L4, rows 9 and 10 of the G1 protocol).** The ear ends a turn at a pause, so "0721." and "5551234." never became a number. The core now asks for the rest itself before the model is asked ("Wie geht die Telefonnummer weiter?"), joins digits only behind that question, asks for the whole number anew where they are in doubt, and hands the model the turns as the one sentence they were (`state._number_heard`, `loop._guest_turn`, docs/05 §5). A group the ear took for a click is reported to the core (`on_unintelligible`) and ends the number. Two rounds of the local deep review (9 reviewers, 67 findings, the confirmed ones fixed with tests). Evals 121/121 with four new cases. Open in docs/24: only reading the number back shows a hole the ear does not report; Maxi decides, before the 20 role-play calls. |
| 20.12.2026 | **A short answer behind a long read-back is heard again (#1104 L4 finding).** The speech detector grew dull on a quiet line: behind 12 to 30 s it took 12 % of one-word answers and 82 % of "Ja, passt so." for speech. The session now tells the ear when the agent's sentence is over (`Ear.listen`), and a fresh detector judges the answer: 73 % and 100 %, as after a short quiet (79 % and 100 %). The trial version, a restart after every 2 s of quiet, fell in the local max review: it heard a faint echo of the agent during the read-back, and a "Ja." said inside it became the answer in 108 of 162 simulated calls instead of 18. Open, rows in docs/24: a bare "Nein." heard as "Okay." (9 of 120, one synthetic voice; Maxi 19.12.2026: checked with real voices, G1 sheet section 2b) and an echo on the pilot's line. Synthetic voices only |
| 19.12.2026 | **The L4 latency run of #1104: a shorter turn end saves nothing, the default stays 0.7 s.** `evals.latency` on `3feccf73` with 16 G1 cases, twice per setting: 3.57 / 5.56 s at 0.7 s, 3.79 / 6.02 s at 0.5 s, because the ear's own 0.53 s is what the turn waits for (docs/22 "Result of 19.12.2026"). D42 stays missed. Found on the way, each a row in docs/24: the model starts about 1 s late after every pause, about half of the closing yeses go unheard after a long read-back, and a phone number said in pieces is never booked. Owed checks of #1119: a seller hears "Danke, kein Interesse." (6 of 6), a person asked for by name is not put through (3 of 3), "Ist die Chefin da?" still goes to the team (3 of 3) |
| 18.12.2026 | **A complaint next to a table wish reaches the model again (#1322 C2, P2 of the security audit of 18.12.2026).** `_said_by_the_core` (#1104) stays quiet when the guest's turn holds more than one sentence, as `escalation.SENTENCE` splits it, so the model gets the table result with the guest's words and can hand a complaint the keywords miss to the team; a turn of one sentence keeps its single request. Evals on the head equal `main` (cases 117/117, targets 1/31 with the scripted model, numbers 249/249). Left open in docs/24: a complaint joined by a comma, the latency of dates and greetings counted as two sentences (both for the real ear's run), and the same loss on `_table_to_team` and `_callback_answered`. |
| 18.12.2026 | **Scoped security audit for T-9.2 on `7d81159c` (docs/09 §5): no P1, 1 P2, 7 P3 in #1322, baseline moved.** The 244 exposed files changed since `ad34f2c6`, six area reviewers on Opus 5.5 at `xhigh`, a skeptic for the P2, every finding checked in the code. The P2 (C2): when the model calls `check_slot` first on a sentence that also holds a complaint the keywords miss, the core speaks the table result and no request sees the complaint again (#1104). No finding blocks T-9.2 or G1; T-9.2's component read of the real server (#840) stays for its go-live step. |
| 18.12.2026 | **The ear's turn end is a setting, `VOICE_TURN_END_SECONDS` (L4 of #1104, Maxi 18.12.2026).** The silence after the caller's last word before the ear ends the turn was the constant 0.7 s in `api/telephony/adapters/stt_whisper.py`; it is now read from the setting (0.4 to 1.5 s, default 0.7 s, so no call behaves differently). `SegmentingEar` refuses a turn end that does not cover the 0.3 s pad the engine hears. Purpose: a latency run can try 0.5 s, which the orders run of 13.10.2026 says cuts one spoken order in ten (docs/20 §11). Open: the run itself (Maxi starts it) and the decision whether the default moves. |
| 18.12.2026 | **STATUS upkeep, weekly sweep (file above 60000 bytes).** Finished or decided and older than 14 days: only the changelog lines of 02.12. and 03.12.2026, moved to `docs/HISTORY.md` "STATUS upkeep (archive, changelog entries 02.12. and 03.12.2026, 18.12.2026)"; the footer also names the section of 16.12.2026. The rest is open, so the file stays above 60000 bytes; What's Next items 16 and 18 are doubtful and stay. |
| 18.12.2026 | **Lean cleanups: one order-stands constant, the tenant's zone for the tablet check token, db_role.sh restart advice (part of #1266; Orchestrator round 3 item 7).** `api/models/orders.py` `ORDER_STANDS` (what the guest's yes made of an order and nobody took back) replaces the copies in `callbacks/create.py`, `callbacks/complaint_rules.py`, `calls/figures.py` (`ORDERS_TAKEN`, also read by `jobs/monitor.py`) and `ordering/confirm.py` (`ALREADY_CONFIRMED`, also read by `ordering/board.py`), and the eval judge's copy (`evals/judge.py`, which now compares reservations with `confirmed` alone), with no behaviour change. `staff_changes.cards_change_token` takes the tenant's zone from `gui/sse.py`: it bounded the tables below the cards by the business day of the process zone (`TENANT_TIMEZONE`, Berlin by default), so a tenant whose own zone lies east of it missed changes to today's tables before that zone's 05:00 (latent where both zones match, as in every stack `scripts/new_stack.py` writes; red test with an `Asia/Tokyo` tenant first). The token also counts the tables still to come apart, so a table whose time passes leaves the guest lists of the tablet at once instead of at the next unrelated change (deep review, pre-existing since #862). `scripts/db_role.sh` and `docs/13_DEPLOYMENT.md` name `voice` among the services to recreate after a `DATABASE_URL` change, since it reads the database too, and say recreate (`docker compose up -d`): a `restart` keeps the old password (deep review); `docs/09_OPERATIONS_LEGAL.md` §2 has the runbook entry for a leaked database password that `docs/23` asks for. |
| 17.12.2026 | **get_service_status names each service's later windows of the day (#1278, Orchestrator round 3 reserve).** With lunch 11:30 to 14:00 and evening 17:00 to 22:00, a guest asking at 12:00 "Bis wann haben Sie heute offen?" heard only "bis 14 Uhr". The status now carries `reopens` next to `closes`: per service every window that opens later on the same local day, as opens and closes, empty when there is none or the team switched the service off (`api/domain/status/hours.py` `later_windows`); a window the spring change skips whole is left out. `prompts/tools_v3.md` names them with every close answer, falls back from the tables to pickup and delivery only when the tables have no time left today, and says the tool is not for table times. `CORE_TOKEN_BUDGET` is unchanged at 2650 (now about 2646, main about 2647): the section was tightened instead, its reservation note shortened to "nicht für Tische" (`system_v3.md` already says "Reservierung, ohne `get_service_status`"). The scripted model mirrors the rule; evals `auskunft_0004` (at lunch) and `auskunft_0005` (before the first window). The local `/code-review max` found that only the next window hid the evening before lunch, and that a service on its break was answered as over; both fixed. Claude's choice, awaiting Maxi (#1311): every later window of the day, named with every close answer. |
| 17.12.2026 | **One set of helpers for the two fixture seeders (Orchestrator round 3 item 8, part of #1266 left-open line "Two fixture seeders with near-identical helpers").** `scripts/fixture_rows.py` holds what `scripts/bedientest_data.py` and `scripts/demo/tablet_demo_data.py` each kept a copy of: the call row, the draft-and-confirm pickup with its menu lookup, the callback, one span of hours and capacity on every day, the menu import, the slot rounding and the confirmed tablet reservation. Each seeder keeps what only it needs (the demo's clock stamps, the operating test's random keys). Behaviour unchanged: a normalised dump of every row both seeders write on a scratch database (93 and 285 rows in 14 tables) is identical before and after, and their tests pass. |
| 17.12.2026 | **A test compares every CHECK constraint and server default of the migrated schema with the models (Orchestrator round 3 item 6, part of #1266 left-open item 16).** `api/tests/test_schema_matches_models.py` renders both sides in Postgres: the run's template database migrated to head, and a scratch database built with `Base.metadata.create_all`; both are reflected the same way and compared by name and normalised text. All 98 CHECK constraints and 158 server defaults match today, so no migration 051 and an empty allowlist; a planted default and a planted CHECK were both reported. `test_migration_002` keeps comparing tables, columns and types. |

Older rows: `docs/HISTORY.md` section "Done (archive)".

---

## Versioning of This File

Own, semantic version `MAJOR.MINOR.PATCH`, independent of the `CLAUDE.md` bundle version and of README gate version (`docs/15_README_STRATEGY.md`) — README versions the product outward, this file versions itself inward:

| Bump | Trigger | Example |
|---|---|---|
| **MAJOR** | Gate passed / stage transition / architecture decision (E-Nr) flipped | G0 passed → stage 1 begins |
| **MINOR** | Decision made (D-Nr answered), new work package result changes "What's next" | D1 vendor chosen |
| **PATCH** | pure status housekeeping: task check, new assumption, new/resolved blocker | T-0.1 to done |

**Auto-update:** `python scripts/status_bump.py <patch|minor|major> "<one-line change>"` sets date, version, and changelog line automatically. Called by `/done`, `/task`, `/handover` (see `.claude/commands/`) — by hand only if needed. Extra safety net: CI (`.github/workflows/ci.yml`) fails if `docs/07_WORKPACKAGES.md` changes but `docs/01_STATUS.md` stays unchanged in the same diff.

---

## Changelog

- **v3.8.23 · 20.12.2026:** #1104 L4: a phone number said in pieces is joined, the core asks for the rest; a group the ear took for a click ends it
- **v3.8.22 · 20.12.2026:** #1104: a short answer behind a long read-back is heard again, a fresh speech detector for every answer of the caller (Ear.listen)
- **v3.8.21 · 19.12.2026:** Usage gate hook taken out for good (Maxi): sessions work on past the weekly cap, only Orchestrator rounds stop by it
- **v3.8.20 · 19.12.2026:** #1104 L4 measured: a shorter turn end saves nothing, default stays 0.7 s; three findings from the run in docs/24
- **v3.8.19 · 18.12.2026:** #1322 C2: a complaint next to a table wish reaches the model again
- **v3.8.18 · 18.12.2026:** scoped security audit for T-9.2 on 7d81159c: no P1, 1 P2, 7 P3 in #1322, baseline moved
- **v3.8.17 · 18.12.2026:** #1104 L4: the ear's turn end is the setting VOICE_TURN_END_SECONDS, default 0.7 s unchanged
- **v3.8.16 · 18.12.2026:** STATUS upkeep: changelog lines of 02.12. and 03.12.2026 moved to HISTORY; nothing else finished and older than 14 days
- **v3.8.15 · 18.12.2026:** One ORDER_STANDS constant in api/models/orders.py; the tablet check token bounds tables by the tenant's zone; db_role.sh names voice in its restart advice (part of #1266, round 3 item 7)
- **v3.8.14 · 18.12.2026:** get_service_status names each service's later windows of the day (reopens next to closes); tools_v3 names them with every close; evals auskunft_0004 and 0005 (#1278)
- **v3.8.13 · 18.12.2026:** A menu price or surcharge of more than seven ASCII euro digits, a CSV field over 131072 characters or a digit run of thousands in an alias is an error line in the import, the review and the extraction, no HTTP 500 (#1310 item 3)
- **v3.8.12 · 17.12.2026:** Round 3 item 2: a hang-up after an order drop cards the heard table left open; a model callback names it too (docs/24 "A heard table left open outside _handoff")
- **v3.8.11 · 17.12.2026:** One set of helpers for the two fixture seeders in scripts/fixture_rows.py; seeded rows unchanged (part of #1266)
- **v3.8.10 · 17.12.2026:** A test compares every CHECK constraint and server default of the migrated schema with the models (#1266 item 16); all match, no migration
- **v3.8.9 · 17.12.2026:** backup.sh refuses BACKUP_KEEP_DAYS outside 1 to 30 before the dump (plan #1310 item 4, docs/24 row 49 (d)); row 49 restored
- **v3.8.8 · 17.12.2026:** One client_address helper in api/core/origin.py for the tablet and the dashboard; TOUCH_EVERY and DEVICE_DAYS exist once (part of #1266 item 17)
- **v3.8.7 · 17.12.2026:** Bump fastapi 0.168.0, piper-tts 1.9.1, pytest-xdist 3.9.0 and ruff 0.17.7 (Dependabot #1307); STATUS upkeep: D40 and three changelog lines of 30.11. and 01.12.2026 moved to HISTORY
- **v3.8.6 · 17.12.2026:** scripts/dependency_check.sh reads the PR with GraphQL, so Dependabot PRs pass the gate from WSL (gh 2.45)
- **v3.8.5 · 17.12.2026:** STATUS upkeep: one decided row (D40) moved to HISTORY; no Done row older than 14 days
- **v3.8.4 · 15.12.2026:** the Asterisk image builds on a machine with many cores (pjproject first, without parallel jobs); found preparing the G1 rehearsal calls
- **v3.8.3 · 15.12.2026:** #1104: the core speaks a table tool's result (one model request per tool turn); setup A 3.02 to 2.28 s p50, 1.5 s not met
- **v3.8.2 · 14.12.2026:** #1298: a complaint remedy also books on a clear yes in other words
- **v3.8.1 · 14.12.2026:** CodeQL: language switch redirect and cookie value pass the sanitiser forms CodeQL knows (tablet and dashboard)
- **v3.8.0 · 14.12.2026:** Display language of the tablet GUI switchable between German (default) and English, on the mechanism of the dashboard
- **v3.7.0 · 14.12.2026:** D42 decided (workbench p50 1.5 s to the real answer); the core keeps the checked table (#1104): setup A 16 to 23 of 26
- **v3.6.0 · 14.12.2026:** Display language of the operator dashboard switchable between German (default) and English; the tablet follows in its own PR
- **v3.5.3 · 14.12.2026:** G1 cost per call: model seconds and speech usage per call in the logs
- **v3.5.2 · 14.12.2026:** Wish for a person warns that nobody may pick up; named persons and sellers are not transferred (Maxi, 14.12.2026)
- **v3.5.1 · 14.12.2026:** STATUS upkeep: one finished row (runner removal after PR #217) moved to HISTORY; nothing else older than 14 days
- **v3.5.0 · 14.12.2026:** G1 reservation run on the local models (#1104): no setup passes all 26 cases, turn about 2.7 to 3.0 s p50; D42 ready for Maxi's rule
- **v3.4.1 · 14.12.2026:** D42 narrowed: the G1 latency rule is set after the reservation run on the local models (Maxi, 14.12.2026)
- **v3.4.0 · 14.12.2026:** D41 course decision of 14.12.2026 (gate by gate, G1 first), D42 open (where G1 latency is measured); G1 role-play protocol and proof definitions (docs only)
- **v3.3.73 · 14.12.2026:** #1271 the tools prompt says what a null close means; the pickup close case tells services apart
- **v3.3.72 · 14.12.2026:** #1273 the monitor's pass apart from its heartbeat, /health schema_behind, a missed leg waits for the call's card
- **v3.3.71 · 14.12.2026:** #1272 spoken numbers in the alias check, review ticks bound to the shown price and dish, an alias that asks stays its own position
- **v3.3.70 · 13.12.2026:** Migration 050: indexes on audit_log.entity_id, orders.call_id and calls (tenant_id, external_session_id) for per-call lookups (#1266 item 13)
- **v3.3.69 · 13.12.2026:** get_service_status names one close per service (closes: dinein, pickup, delivery); tools_v3 says which answers which question; eval hours case key, auskunft_0001 to 0003 (#1271)
- **v3.3.68 · 13.12.2026:** #1284 an objection recorded at the yes keeps the order uncounted; one retention alarm per failure
- **v3.3.67 · 13.12.2026:** #1283 merge gate and CI scripts fail closed on a jq error, a queued run, a truncated listing, a renamed file and a concurrent ledger write
- **v3.3.66 · 13.12.2026:** A delivery confirmed on a number with an objection counts no order and starts no 24 months: its customer row goes 90 days after it was written, as a draft's row (L12, #1275 item 6)
- **v3.3.65 · 13.12.2026:** A complaint remedy books only on a plain yes (consent.kept_answer), not on the read-back's yes (#1248)
- **v3.3.64 · 13.12.2026:** Merge gate hook reads the PR over REST and accepts the REST merge for cloud sessions (#1274); T-3.16 marked done, its tablet checks moved to T-3.5
- **v3.3.63 · 13.12.2026:** Row locks on referenced rows take FOR NO KEY UPDATE, four kept plain on purpose, guard test; window_burn and wake_cost deleted (#1266 decisions 1 and 2); STATUS upkeep found no row older than 14 days
- **v3.3.62 · 13.12.2026:** scripts/pr_checks.py waits for CI over REST where GraphQL is refused; /ship step 2 names it
- **v3.3.61 · 13.12.2026:** scripts/codex_review.py falls back to REST review threads where GraphQL is refused (cloud sessions)
- **v3.3.60 · 13.12.2026:** The review ledger script uses REST only (`gh api`), so `/start` step 5d runs in cloud sessions; STATUS upkeep found no row older than 14 days
- **v3.3.59 · 13.12.2026:** /health answers 503 dispatcher_silent after 15 minutes without a monitor pass (migration 049, job_heartbeats), so the uptime check sees a dead or hung dispatcher
- **v3.3.58 · 13.12.2026:** #1244 step 1 again: the kept question, built on the deep review's design rules
- **v3.3.57 · 13.12.2026:** CI and ops fixes from the repo audit: outside-PR closer fails on a failed listing, docker-smoke runs for the sanitiser check, make fmt covers deploy/sanitiser, restore advice names voice.
- **v3.3.56 · 13.12.2026:** `team_missed` and the price check lock with FOR NO KEY UPDATE: a missed team leg no longer deadlocks with the call's card, and a price check no longer holds up order lines (repo audit of 13.12.2026).
- **v3.3.55 · 13.12.2026:** An unknown tool name from the model is logged as unknown_tool in calls.tool_calls, so a guest's sentence never lands there (repo audit 13.12.2026).
- **v3.3.54 · 13.12.2026:** Repo audit cleanup: dead settings and code deleted, one CSV writer (csv_form), one euro formatter (keeps the sign below one euro), voice no longer loads the T-10.3 kit (key_terms)
- **v3.3.53 · 13.12.2026:** Dashboard intake upload keeps its file when the commit raises, since the row may have committed (repo audit failure-2).
- **v3.3.52 · 13.12.2026:** Menu review: a confirmed price or surcharge edited afterwards is unconfirmed again, and a resent or stale review form confirms no open price (server side).
- **v3.3.51 · 13.12.2026:** Eval cases refuse unknown top-level keys and a dead zone_off_after, two tool latency tests assert their budget, three no-confirm cases gained a check a do-nothing agent fails (repo audit 13.12.2026).
- **v3.3.50 · 13.12.2026:** get_service_status closes_at names the end of ordering (pickup and delivery), dine-in only when no order service is open
- **v3.3.49 · 13.12.2026:** An exact alias of one dish beside another dish named the same now asks which is meant (repo audit menu-1).
- **v3.3.48 · 13.12.2026:** The model answer parser takes a blank args or slots field as absent instead of ending the call
- **v3.3.47 · 13.12.2026:** A re-run of scripts/seed.py keeps the opening hours and capacity a tenant already has instead of replacing them with placeholders.
- **v3.3.46 · 13.12.2026:** The tablet entry refuses a wall time the autumn clock change repeats, as the agent path does.
- **v3.3.45 · 13.12.2026:** A failing step of the deletion job now writes an audit row and the monitor pushes "Retention step failed" to the operator once a day (repo audit of 13.12.2026, failure-1).
- **v3.3.44 · 13.12.2026:** Revert #1245 after its deep review; redo of #1244 step 1
- **v3.3.43 · 12.12.2026:** docs/24 sweep of 12.12.2026: every open review point checked against main by 8 checkers and 8 skeptics; repo-audit leftover (c) archived as fixed by #788 and #860, the early-echo row records its #1119 item D measurement and waits for a call log, the broken trigger cell of the allergy-before-dish row restored
- **v3.3.42 · 12.12.2026:** #1244 step 1: the kept question
- **v3.3.41 · 12.12.2026:** Item 38: any word of a dish name behind a removal asks (#1182 E)
- **v3.3.40 · 12.12.2026:** Model warm-up while the call rings (plan #1181 item 40, Maxi's decision in #1182): with `LLM_WARM_UP_AFTER_SECONDS` on, the greeting that answers the line waits for the warm-up, at most until 6 s after the call arrived (`RING_SECONDS`, inside the dialplan's 10 s), so a sleeping model loads while the caller hears ringing (the AI leg's `Dial` now has `r`); at the limit the call is answered as before, and any answer of the model ends the wait. The 480 s trigger stays. A caller who hangs up while the AI leg rings gets a callback card from 5 s of ringing, as on a team leg (`h` reports `ai=1`, #1062's threshold). The latency eval hands the handler `ring`.
- **v3.3.39 · 12.12.2026:** #1115 option A: a split search's own sentence names every part it did not take, what tells first, then each question; Done rows beyond ten archived
- **v3.3.38 · 12.12.2026:** A second allergy behind "gegen" without a health word ("Und gegen Kiwi auch.") is kept and must be on the kitchen note (#1120 (a), plan #1181 item 39)
- **v3.3.37 · 12.12.2026:** #1174: menu intake prompt v2 (no guessed aliases, sizes and choices as one required group with one default, surcharges worked out in code, placeholder example); its 12-page measurement is owed
- **v3.3.36 · 12.12.2026:** Spring-gap bounds at the jump also for the silent-bridge alarm, the running night of a weekly save and the tables a date's change held before (plan #1181 item 35); the docs/24 row keeps the wording-only readers
- **v3.3.35 · 12.12.2026:** Clock changes beyond the opening hours: call-mode and call-limit windows hold once in the repeated autumn hour; a close or opening the spring change skips is reported at the jump; a reservation wish and its stored row fall in the same capacity turn; slots and the last start in real minutes (plan #1181 item 33, the four docs/24 rows of #1237)
- **v3.3.34 · 12.12.2026:** Opening hours on the autumn night: the repeated hour compares in UTC, so a window closing between 02:00 and 03:00 stays closed in it, and an opening there or `next_opening` reads its first pass; spring-gap bounds stay at the jump (plan #1181 item 32); docs/24 holds four same-class points elsewhere
- **v3.3.33 · 12.12.2026:** Tests: 28 new tests for uncovered call-path branches, no behaviour change
- **v3.3.32 · 12.12.2026:** #1158 follow-ups: a pending callback.created stops no erasure; the tablet names the callback period of cards never done
- **v3.3.31 · 12.12.2026:** Call log files owner-only on Windows: `_replace` sets an owner-only ACL with icacls (docs/24 row closed)
- **v3.3.30 · 12.12.2026:** README call flow read-back ends with its question (docs/24 row removed)
- **v3.3.29 · 12.12.2026:** A kein X behind an allergy stays on the kitchen note
- **v3.3.28 · 12.12.2026:** #1158 V2 and C2: voice sends callers' words only to a model host in VOICE_MODEL_HOSTS, in every ENV
- **v3.3.27 · 12.12.2026:** docs(orchestrator): apply earlier decisions instead of asking Maxi again; real-model choices go to #1119
- **v3.3.26 · 11.12.2026:** Orchestrator: PC shutdown only on Maxi's order for that absence, never before the time he named
- **v3.3.25 · 11.12.2026:** Eval report carries git_sha and picked (docs/24 row 105 closed)
- **v3.3.24 · 11.12.2026:** docs/24 wish rows: a filler clause next to an allergy is no removal or allergen; additions next to an allergy go to #1119 item M; new row for a lost "kein X" behind an allergy
- **v3.3.23 · 11.12.2026:** Five findings of the security audit #1158 (D2, V3, D3, A1; C3 done by #1196)
- **v3.3.22 · 11.12.2026:** docs: docs/24 row on _marked closed by measurement (find_item_number_ref at most 5.5 ms at the 300-character cap, no call-path caller)
- **v3.3.21 · 11.12.2026:** docs: 1119 batch rows F to L, T-6.4 deferred
- **v3.3.20 · 11.12.2026:** Register reader: an all-NUL memo pointer is empty, English messages (#1079 items 3 and 4)
- **v3.3.19 · 11.12.2026:** Workbench on n8n 3.5.6 and migration 048 (#1060); n8n/README.md names /healthz as the readiness signal without a published workflow
- **v3.3.18 · 11.12.2026:** #1170: the deep reviews of #1178 and of its fix ran; the menu search keeps every ingredient of a removal list in the note, books the dish after a dish whose name holds mit when they make another name of the card, reads closing phrases, weights and card letters said apart, and asks for a dish behind more lead words, pauses and an unclear dish
- **v3.3.17 · 11.12.2026:** n8n 3.5.6 (security release of 2026-12-10) instead of Dependabot's 3.5.4 (#1201), qualified with upgrade, fresh install and way back; Dependabot holds Python minor and major steps in compose files
- **v3.3.16 · 11.12.2026:** #1186: the scripted stand-in drops its read-back on an `out_of_zone` refusal at the yes too, so a later yes books the pickup it offers; eval case `lieferung_0034`, new case key `zone_off_after`
- **v3.3.15 · 11.12.2026:** #1158 E2, E4, V4, G1, D1: volume copy container pinned and offline, audit watches the stack scripts, Asterisk without IAX2/DUNDi/ARI/AMI/HTTP, old CSRF cookie dropped, replay fails a pending thinned event
- **v3.3.14 · 11.12.2026:** #1207: STATUS upkeep at 14 days, finished rows moved to HISTORY
- **v3.3.13 · 11.12.2026:** #1206: the chain command and its common brief are removed; the Orchestrator is the only multi-lane procedure.
- **v3.3.12 · 11.12.2026:** Dependencies: uvicorn 0.56.0 and psycopg 3.3.10 (#1203)
- **v3.3.11 · 11.12.2026:** Dependency: pyinstaller-hooks-contrib 2026.11 for the print bridge build (#1202)
- **v3.3.10 · 11.12.2026:** Dependency: types-pyyaml 6.0.12.20261206 (#1204)
- **v3.3.9 · 11.12.2026:** #1186: confirm reads the hours of the order's service (closed special days included), the delivery zone and the chosen options again; a closed service, a zone gone or an option gone since the read-back refuses the yes with the draft's sentence
- **v3.3.8 · 11.12.2026:** #1185: the scripted stand-in drops its read-back when the domain refuses a confirm for good, so a later yes no longer confirms the dropped order and ends with the team (simulator only; target set identical to main)
- **v3.3.7 · 11.12.2026:** #1131: the core echoes each card number with its dish the moment the search finds it, names a bad line before it rings the team, and speaks its fixed sentences in a relaxed tone
- **v3.3.6 · 11.12.2026:** #1184: a dish the domain refuses as sold out or off the menu (at the yes or the draft) leaves the order the core keeps and counts as gone, so the same order sent again (as cart or as a draft) is refused by the core and the guest hears the refusal once; a dish taken off the menu before the draft is named too, and the answer to the gone-dish question may ask for a replacement before the late read-back guard; deep review fixed 5 findings
- **v3.3.5 · 11.12.2026:** Slimmer session instructions: CLAUDE.md 29.8 to 25.8 KB, docs/12 keeps S7 and S10, cut text archived in docs/HISTORY.md (#1205 PR 1)
- **v3.3.4 · 11.12.2026:** Maintenance pass of #1205, part 2: finished handovers, logs and superseded design text moved to docs/HISTORY.md; five design screenshot folders, the tablet mockup, the label backfill plan and the superpowers plan removed (git history keeps them).
- **v3.3.2 · 11.12.2026:** #1142: Dependabot PRs get a risk-tiered dependency qualification report; the merge gate checks it is current and GO, majors of runtime images come as their own PRs
- **v3.3.1 · 11.12.2026:** #1183: a table takes only a party size the guest said (a number standing alone as one word, zu zweit to zu zwoelf, eine Person or allein for one; a yes says no number); deep review fixed 10 findings, Codex 2 P1
- **v3.3.0 · 11.12.2026:** Orchestrator: plan profiles; on Ultra the round paces by a daily budget of the weekly limit, with Ultra mode, lanes 4 and 5, burn log and usage gate feed (#1193)
- **v3.2.12 · 11.12.2026:** Orchestrator item 9: the core refuses a late read-back (a closing question where draft_order is due), keyed on the state
- **v3.2.11 · 11.12.2026:** #1120: a note may not order a priced option; every read-back asks for the confirmation and jup is a yes; the notes prompt puts every excluded ingredient on the kitchen note; privacy notice line 19 (Maxi); deep review fixed
- **v3.2.10 · 11.12.2026:** Orchestrator: work order (stale PRs, Security and Quality, decisions, issues) and fewer new issues per round (Maxi, 2026-12-11)
- **v3.2.9 · 11.12.2026:** Orchestrator mod: a fresh 5-hour window that get_usage leaves out counts as unused from now
- **v3.2.8 · 11.12.2026:** Orchestrator: night blackout, shift report on return, a queue on the plan issue and drain with notice (Maxi, 2026-12-11)
- **v3.2.7 · 11.12.2026:** #1133: allergen texts by the switch, eval reports record it, tests run the production default, blank bool switches start off
- **v3.2.6 · 11.12.2026:** #1158 V1, A2, E1, E3: no Claude key for voice in production, superuser check on the /health pool, https-only uptime push without redirects, volume copies follow the dump retention
- **v3.2.5 · 11.12.2026:** #1128: the lock-wait test reads the statement_timeout Postgres held at the cancel instead of timing the turn
- **v3.2.4 · 11.12.2026:** #1121 and #1114 (PR #1169): keys never take a read-back back; hops after a read-back carry no answered_say while it stands; real-model runs on #1119 show no measured change (head 2/8 and 2/8, main 1/8 and 1/8, 0 of 23 read-back hops repeat the question); deep review fixed, one point in docs/24
- **v3.2.3 · 11.12.2026:** #1126: confirm reads the order's dishes again, a dish sold out or off the menu since the read-back refuses the yes
- **v3.2.2 · 11.12.2026:** Chain round 4 item 44 (#1105): the start of a call the AI takes wakes a model server of our own that sleeps (`LLM_WARM_UP_AFTER_SECONDS`, 0 is off), in the background, only to an address in the house; measured against a fake server and in single runs on the workbench's model (docs/22, the request built now on a patched copy of 35069027): the request carries what a call's first turn begins with (system prompt, tool reference, answer format; no caller data), so the turn after a sleep is shorter with the file cached. A slow load still reaches the team, an awake server pays for it (docs/22), and the measurement of this head on the workbench's model is open, the PR waits for it.
- **v3.2.1 · 10.12.2026:** Bump fastapi 0.165.2, sqlalchemy 2.1.10 and piper-tts 1.9.0 (Dependabot #1168)
- **v3.2.0 · 10.12.2026:** Orchestrator: /orchestrator with a local head, lane rules, the orchestrator mod and its pacing core; Projects (beta) head tested and set aside (#1179)
- **v3.1.31 · 10.12.2026:** #1110 deep review findings fixed on the branch
- **v3.1.30 · 08.12.2026:** #1175 deep review follow-up: Enter saves the menu review, aliases without a number stay apart, an empty review never imports, the score compares amounts (#1174 truth: 78.9 percent without an edit)
- **v3.1.29 · 08.12.2026:** Claude runs production migrations itself, backup first, old backups deleted (Maxi, 08.12.2026); no operator server exists yet, so op009 has nowhere to run
- **v3.1.28 · 08.12.2026:** #572 PR 3+4+5: menu review, workbench extraction and its measurement
- **v3.1.27 · 08.12.2026:** #572 PR 2: menu import over the ops API and the dashboard, checked by a dry run, deep review fixed
- **v3.1.26 · 08.12.2026:** Split routing break-even trial in /task step 3a until 22.12.2026, review in #1171
- **v3.1.25 · 07.12.2026:** #572 PR 1: menu uploads on the operator dashboard, sanitised in a Landlock-confined service
- **v3.1.24 · 07.12.2026:** README: a folded block on voice latency run by run (`latency-trend.svg` from `docs/metrics/latency_history.csv`)
- **v3.1.23 · 07.12.2026:** #1104: workbench run of `evals.latency` after #1161, the path without the model 1.48 to 1.00 s p50
- **v3.1.22 · 07.12.2026:** n8n behind Caddy takes the visitor address from the proxy (`N8N_PROXY_HOPS=1` in production); the 3.4.5 editor checked in a browser behind Caddy (#1141)
- **v3.1.21 · 07.12.2026:** a model card with the core's remedy words gets its reason's sentence (#1158 C1)
- **v3.1.20 · 07.12.2026:** #1104: the ear asks its engine during the turn end (1.25 s to 0.83 s with a 0.53 s stand-in engine)
- **v3.1.19 · 07.12.2026:** chown helpers drop DAC_READ_SEARCH for DAC_OVERRIDE (#1158 E5)
- **v3.1.18 · 07.12.2026:** scoped security audit for T-9.2 on ad34f2c6: no P1, 2 P2, 14 P3 in #1158, baseline moved; #1107 closed as not planned (a note on the dish is enough)
- **v3.1.17 · 07.12.2026:** STATUS upkeep 07.12.2026: changelog lines of 26.11. to 30.11. moved to HISTORY
- **v3.1.16 · 07.12.2026:** scripts/volume_backup.sh finds a service's volume from the Compose configuration, also with no container, and stops when the lookup fails; workbench n8n upgraded to 3.4.5 after an encrypted copy of its volume (#1141)
- **v3.1.15 · 07.12.2026:** n8n 3.4.5 (major upgrade from 2.49.7), qualified in throwaway stacks with upgrade, fresh install and the way back (#1141); upgrade steps in n8n/README.md
- **v3.1.14 · 07.12.2026:** push server 2.38.3 in both compose files, checked in a throwaway stack (#1141 part 1; the n8n 3.4.1 major stays open there)
- **v3.1.13 · 07.12.2026:** caveman load at session start restored (reverts #1151); the measurement week 01.-07.12. stays, evaluated 08.12.2026
- **v3.1.12 · 07.12.2026:** `caveman` no longer loaded at session start (CLAUDE.md §6, `/start`, `/task`, `/fix-bug`), Maxi's decision while its token cost is checked
- **v3.1.11 · 07.12.2026:** pyproject.toml comment touched so GitHub's pip graph job refreshes and closes the 30 stale filelock alerts (main pins 4.3.0)
- **v3.1.10 · 06.12.2026:** setup-node 7.2.0 and action-semantic-pull-request 6.1.4 pins (#1147)
- **v3.1.9 · 06.12.2026:** httpx 0.29, pydantic-settings 2.16.4, uvicorn 0.55 and nvidia-cudnn 9.29 pins (#1149)
- **v3.1.8 · 06.12.2026:** packaging 26.4 in the print bridge build requirements (#1138)
- **v3.1.7 · 06.12.2026:** filelock 4.3.0 in the voice requirements (#1146), closes the 29 filelock Dependabot alerts
- **v3.1.6 · 06.12.2026:** G0 code review #1130 block 6: every stack backs up with a passphrase of its own, a restore refuses another stack's dump, stack commands ignore the caller's COMPOSE variables
- **v3.1.5 · 05.12.2026:** G0 code review #1130 block 5: the call's connection is released between turns, /health sees the database, a mistyped VOICE_URL alarms, a broken line's close is no hangup
- **v3.1.4 · 05.12.2026:** G0 code review #1130 block 4: a call from another line waits for the guest's claim, an address only a draft brought verifies nobody, recording stops in ordinary words
- **v3.1.3 · 04.12.2026:** G0 code review #1130 block 3: a register deduction named with "Ohne" is chosen and priced, "extra" before a required choice is declined, a prefixed number before "Nummer" asks back

Older lines: `docs/HISTORY.md` sections "Changelog (archive)" and "STATUS upkeep (archive, changelog entries 18.11. to 23.11.2026, 26.11.2026)" and "STATUS upkeep (archive, changelog entries 24.11. and 25.11.2026, 30.11.2026)" and "STATUS upkeep (archive, changelog entries 26.11. to 30.11.2026, 07.12.2026)" and "STATUS upkeep (archive, changelog entries 30.11. and 01.12.2026, 16.12.2026)" and "STATUS upkeep (archive, changelog entries 02.12. and 03.12.2026, 18.12.2026)".
