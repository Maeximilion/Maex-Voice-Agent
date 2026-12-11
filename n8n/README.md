# n8n workflows (cold path)

`team_events.json` receives the events the dispatcher (`api/events/dispatcher.py`) posts to `N8N_WEBHOOK_URL` and turns them into one notification for the team, or, for a change made without the owner's PIN and every change of the call mode, one for the owner and one for the operator (#588, T12 in `docs/23_ACCESS_SECURITY.md`).

```text
Event from dispatcher (webhook, POST /webhook/maex, basic auth)
  -> Seen before?            dedupe on the event id
  -> Route by event type     one branch per type
  -> Message: ...            builds title, text, priority
  -> Send push to team       publishes to the push server in the stack, topic `team`
     (or, for the three change events:
      To owner and ops       one item per topic, `owner` and `ops`
      Send push to owner and ops)
  -> Remember event id
  -> Respond: delivered
```

## Events

| Event type | Message (topic `team` unless named) | Payload fields used |
|---|---|---|
| `reservation.confirmed` | "Neue Reservierung": party size, date and time | `party_size`, `reserved_for` |
| `callback.created` | "Rückruf offen": the reason in words, priority `high` for a complaint | `reason` |
| `order.handover_failed` | "Bestellung nicht angekommen": pickup code and reason (first 120 characters), priority `high` | `pickup_code`, `reason` |
| `daily.report` | "Kasse prüfen": how many orders of earlier business days nobody marked "In Kasse eingegeben" on the tablet, and the day of the oldest (T-11.6, docs/09 §1 L18); one a day from `REGISTER_REPORT_HOUR`, none when all are marked, queued again an hour after a failed one | `count`, `oldest_day` |
| `team_phone.changed` | To `owner` and `ops`: "Teamnummer geändert", today's number and the one before, and who changed it ("Geändert vom Betreiber <account>" or "vom Team"); the check card waits on the tablet; with `undone` (back to the number that held before, #877) the card is closed and the text asks for no check. With `standard`: "Standard-Teamnummer geändert", set by the operator, no card (#811) | `to`, `from`, `by`, `actor` (the operator's), `standard`, `undone` |
| `day_hours.changed` | To `owner` and `ops`: "Öffnungszeit geändert" with the date, the new and the earlier hours as the tablet words them; "Öffnungszeit wartet auf Freigabe" when longer hours for a later date wait for the admin PIN; with `undone` (back to what held before, #877) no request to check the tablet | `day`, `to`, `from`, `held`, `undone` |
| `call_mode.changed` | To `owner` and `ops`: "Anrufmodus geändert", the mode now and before with the words of the tablet's header; priority `high` when the agent is switched off | `to`, `from` |
| `operator_access.changed` | To `owner` and `ops`: "Zugang vom Betreiber geändert", the operator's account and the step: a setup link made, the team or owner PIN set, or how many devices were signed out (#811 question 3); priority `high` | `step`, `actor`, `which` or `signed_out` |
| `admin_pin.wrong` | To `owner` and `ops`: "Inhaber-PIN falsch", how many wrong admin PINs in a row and on which device, at every third and when the fifth try on a locked device signed it out (#827 F4); priority `high` when it did | `failures`, `device`, `ended` |

`order.confirmed` never arrives here: the print bridge collects it (`api/events/types.py`, `KITCHEN`). `api/tests/test_n8n_workflow.py` fails as soon as an event type reaches n8n without a branch.

The message texts are German because the team reads them. The time is shown in `Europe/Berlin`, pinned in the workflow settings so it does not depend on the environment of the n8n instance.

`tenant_id` arrives with every event but is not used: one location, one team, one timezone. A second tenant needs its own channel and its timezone in the payload.

## Import

1. Import the file: in the editor via "Import from File", or

   ```bash
   docker compose exec n8n n8n import:workflow --input=/workflows/team_events.json
   ```

2. Open the node **Event from dispatcher** and create a "Basic Auth" credential with the values of `N8N_BASIC_AUTH_USER` and `N8N_BASIC_AUTH_PASSWORD` from `.env`. Without it the webhook answers 500 to every request. These two values protect the webhook only. The editor is protected by the owner account n8n asks for on its first start, so create it right away, and in production also by `N8N_EDITOR_AUTH_USER` and `N8N_EDITOR_AUTH_HASH` in front of it (`docs/13_DEPLOYMENT.md` §3).
3. Open the node **Send push to team** and create a "Header Auth" credential: name `Authorization`, value `Bearer <token>`, the token of the user `n8n` from `NTFY_AUTH_TOKENS` in `.env` (next section). Without it the push server answers 403 and every event fails.
4. Publish the workflow. `N8N_WEBHOOK_URL` must point at the production URL `/webhook/maex`, not at `/webhook-test/`.

Importing the file again with the command above overwrites the workflow with the same id, including the manual steps: repeat steps 2 to 4. "Import from File" in the editor does not overwrite, it loads the nodes into the workflow that is open.

## The channel node and the push server

**Send push to team** posts `title`, `text` and `priority` to the push server, the service `push` in `docker-compose.yml`, at `http://push/` inside the Compose network. The topic is `team`; `normal` becomes priority 3, `high` priority 4. Decided 04.10.2026 (D13 in `docs/01_STATUS.md`): self-hosted, nothing is forwarded to a relay, the messages stay on our server.

The node

- receives `title`, `text` and `priority` and nothing else: the event payload stops at the message nodes, so the push server never sees customer data,
- must fail when sending fails (no "Continue on Fail"), otherwise a lost notification is recorded as delivered,
- gives up after 5 seconds, before the dispatcher's own timeout (`N8N_TIMEOUT_SECONDS`), so a hanging push server does not make the dispatcher send the event a second time while the first run still waits,
- keeps its token in an n8n credential. An export contains only the reference (id and name), never the value.

The messages carry no names, phone numbers or free text from the call; the details are on the tablet. Adding such fields puts customer data on the team's devices: check `docs/09_OPERATIONS_LEGAL.md` first.

### Setting up the push server

The server is closed by default: without users nobody can publish or read. Two users are fixed in `docker-compose.yml`: `n8n` may only write, to the topics `team`, `owner` and `ops`, and `team` may only read `team`.

1. One password hash per user, typed twice at the prompt:

   ```bash
   docker run --rm -it binwiederhier/ntfy:v2.28.0 user hash
   ```

2. One token for the workflow:

   ```bash
   docker run --rm binwiederhier/ntfy:v2.28.0 token generate
   ```

3. Into `.env`, in single quotes because a hash contains `$`:

   ```text
   NTFY_AUTH_USERS='team:<hash>:user,n8n:<hash>:user'
   NTFY_AUTH_TOKENS='n8n:<token>:n8n workflow'
   ```

   The password of `n8n` is never used, the workflow sends the token. `NTFY_BASE_URL` is the address under which the team's devices reach the server (`deploy/Caddyfile`).

4. Start it:

   ```bash
   docker compose up -d push
   ```

5. On each device of the team: subscribe to the topic `team` on that address with the user `team` and its password, in the app of the push server or in its web page.

The owner hears of every change the staff make without the admin PIN and of every change of the call mode (#588), on the topic `owner`. One more user, `owner`, may only read it; without that user the start command sets no rule for it and the stack starts as before, but the pushes to `owner` still go out and wait unread on the server. `n8n` may write to `team`, `owner` and `ops`:

```text
NTFY_AUTH_USERS='team:<hash>:user,n8n:<hash>:user,owner:<hash>:user'
```

Then `docker compose up -d push`, and on the owner's phone subscribe to `owner` with the user `owner`. The operator reads the same changes on `ops` with the alarms below.

The operator's alarms (T-8.3, `api/jobs/monitor.py`) use a topic of their own, `ops`, and do not pass through n8n. Two more users, both or neither: the start command opens `ops` only when both exist, so a stack without them starts as before. `monitor` may only write to `ops` (the dispatcher, with its token), `ops` may only read it (the operator's device):

```text
NTFY_AUTH_USERS='team:<hash>:user,n8n:<hash>:user,ops:<hash>:user,monitor:<hash>:user'
NTFY_AUTH_TOKENS='n8n:<token>:n8n workflow,monitor:<token>:monitor'
MONITOR_PUSH_TOKEN=<the token of monitor>
```

Then `docker compose up -d push dispatcher`, and subscribe to `ops` with the user `ops`. Checked 29.10.2026 against the push server 2.31.1 in a throwaway container: `monitor` publishes to `ops` (200) and not to `team` (403), `n8n` not to `ops` (403, before #588 opened it), `ops` reads `ops` and `team` does not (403); a push from `monitor.push` arrives with title, text and priority.

Locally the server listens on `http://localhost:8090`, loopback only. Android devices keep their own connection to our server. iPhones and iPads get a message at once only through a relay of the app's maker; that is not configured, and Maxi decided on 19.10.2026 to leave it so: the team's devices are Android devices or the web page on the tablet (D14, option A, in `docs/01_STATUS.md`).

## What the dispatcher gets back

| Case | Answer | Effect in the outbox |
|---|---|---|
| Notification sent | 200 `delivered` | `sent` |
| Same event id again | 200 `duplicate`, no second notification | `sent` |
| Wrong or missing basic auth | 401 | retry, then `failed` with alarm |
| Event type without a branch | 422 `unknown_event_type` | retry, then `failed` with alarm |
| Push server down, wrong token or no credential | 500 | retry, then `failed` with alarm |

## What n8n stores

The workflow settings switch the execution history off, for successful and failed runs: a saved run holds the whole event, including guest name, phone number and note. n8n still writes a run to its database while it runs; right after the run the row is marked as deleted and no longer shows in the editor (observed), and n8n's pruning job removes it afterwards (not checked here).

The price: a failed run leaves nothing to look at in the editor. To debug, switch "Save failed production executions" on in the workflow settings for a while, and off again.

## Dedupe

The event id (`X-Idempotency-Key`, same as `id` in the body) is stored in the workflow's static data, the last 1000 ids. It is stored after the channel node succeeded, not before: a failed notification leaves no mark, so the retry is processed again. The price is that a notification can arrive twice (sent, but the answer to the dispatcher got lost, or two runs at the same moment overwrite each other's mark). Twice is the safe side for an alarm.

n8n keeps static data only for a published workflow called through its production URL. Test runs in the editor do not dedupe.

## Changing the workflow

Edit in n8n, download the workflow, overwrite `team_events.json`, then run the test. It also checks what the channel node must not do (carry on after an error, hold a secret in its parameters), and `api/tests/test_push_service.py` checks that node, Compose file and proxy agree:

```bash
pytest api/tests/test_n8n_workflow.py api/tests/test_push_service.py
```

Checked 11.12.2026 against n8n 3.5.6 (a stable release on GitHub, the security release of 2026-12-10; replaces Dependabot's 3.5.4, which lacks those fixes) and the push server 2.38.3, in throwaway Compose projects from `docker-compose.yml` with the network cut off from the internet, synthetic users, tokens and credentials. A 3.4.5 instance with the published workflow, both credentials, an owner and remembered event ids was stopped, its volume copied (`tar`), and started on 3.5.6 without importing again: six forward migrations ran, the webhook answered 401 without a password 8 seconds after the start, an id remembered on 3.4.5 answered `duplicate`, the owner signed in, and 34 events over all nine types (daylight saving nights, every wording variant, guest name, phone and note in the payloads) gave the same 52 messages to `team`, `owner` and `ops` as on 3.4.5, byte for byte, none carrying guest data. A fresh 3.5.6 took the export unchanged with `import:workflow`, `publish:workflow` refused it until both credentials existed ("Missing required credential: httpBasicAuth"), and with them gave the same 52 messages. On both: no or a wrong password 401, an unknown type 422, a repeated id `duplicate` (also after a restart), a hanging (paused) or stopped push server 500 after about 5 seconds and the retry delivered, five parallel events all delivered, the container read-only as `node` (uid 1000) with the cache tmpfs. The upgrade also held with `N8N_ENCRYPTION_KEY` set from the volume's key; a wrong key stops n8n with "Mismatching encryption keys". The way back: 3.4.5 on the copy (never on a volume 3.5.6 has migrated) was ready 7 seconds after the start, answered `duplicate` for the old id, signed the owner in and gave the same 52 messages. The environment names the compose files set are still read by 3.5.6. Not run: the editor in a browser behind `deploy/Caddyfile` (checked on 3.4.5 below).

Checked 07.12.2026 for #1141 against n8n 3.4.5 (a stable release on GitHub, not a pre-release; 3.4.1 behaved the same) and the push server 2.38.3, in throwaway Compose projects from `docker-compose.yml` with the network cut off from the internet. A 2.49.7 instance with a published workflow, credentials, an owner and remembered event ids was backed up (`tar` of the volume) and started on 3.4.5 without importing again: the database migrated, the published workflow answered at `/webhook/maex`, the credentials still worked, an id remembered before the upgrade answered `duplicate`. A fresh 3.4.5 took the export unchanged with `import:workflow`, and `publish:workflow` refused it until both credentials existed, as before. Both ways, 37 events over all nine types (daylight saving nights, every wording variant) gave the same 58 messages to `team`, `owner` and `ops` as 2.49.7, word for word, and none carried the guest's name, phone or note; a repeated id answered `duplicate` also after a restart; no or a wrong password 401; an unknown type 422; a hanging or stopped push server 500 after 5 seconds, and the retry was delivered. The container ran read-only as `node` with the cache tmpfs, and n8n's 3.0 migration report on 2.49.7 found no affected workflow. Starting 2.49.7 on the backup again (the way back, never on a volume 3.x has migrated) answered `duplicate` for the old id and delivered a new event, about 8 seconds from restore to ready. The same held with `N8N_ENCRYPTION_KEY` set from the volume's key.

Checked 07.12.2026 for #1141, the editor of n8n 3.4.5 behind `deploy/Caddyfile` (Caddy 2.11.9 with its own certificate, a throwaway stack): without the editor access every path answered 401; with it, a headless browser set up the owner, signed in, opened a new workflow and the imported `team_events.json` (20 nodes, a node's panel open), and the editor's push connection held over `wss://` through Caddy, with no content security policy violation and no console error. The session cookie is `HttpOnly; Secure; SameSite=Lax`. Login tries are limited to 5 per minute per account and 1000 per 5 minutes per address; behind Caddy n8n saw every visitor as Caddy until `N8N_PROXY_HOPS=1` (`deploy/docker-compose.prod.yml`): without it, a sixth password reset request from one visitor answered 429 to another visitor as well, with it the other visitor got through.

Checked 27.11.2026 for #1060 against n8n 2.49.7 (a stable release on GitHub, not a pre-release) and the push server 2.38.1 in a throwaway Compose project from `docker-compose.yml`: `import:workflow` took the export unchanged; `publish:workflow` refuses it until both credentials exist ("Missing required credential: httpBasicAuth"), so steps 2 and 3 above stay manual; with throwaway credentials it published, the webhook answered 401 without the password, `callback.created` was delivered once and reached `team`, the same id again answered `duplicate`, `call_mode.changed` was delivered, an unknown type got 422, a missing push server gave 500, and `team` cannot read `owner` (403). A new pin needs such a line: `api/tests/test_image_pins.py` fails until the pinned release is named here.

Checked 07.12.2026 for #1141, the push server alone (n8n stays at 2.49.7 and was not run): a throwaway Compose project from `docker-compose.yml` started on the push server 2.38.1 with synthetic users and tokens, published to `team`, then switched the same volume to 2.38.3. The message from before the switch was still there, and the rules above held: `n8n` writes `team`, `owner` and `ops` but reads nothing, `monitor` writes only `ops`, `team`, `owner` and `ops` each read only their own topic and write none, a wrong password or token gets 401, an anonymous visitor 403; after a restart users, tokens and the cache were kept, and without users the server started closed (403). The operator stack's push server (`deploy/docker-compose.operator.yml`, logging switched to json-file for the local run) held its rules too: the `dashboard` token writes `ops` and reads nothing, `ops` reads `ops` and writes nothing, an anonymous visitor gets 403 also with two `X-Forwarded-For` lines. 2.38.2 and 2.38.3 are stable security releases; e-mail publishing, web push and topic reservations are not switched on here, so of their fixes only the proxy header one (all `X-Forwarded-For` lines are read) applies, on the stacks behind Caddy.

Checked 09.11.2026 for #588 against n8n 2.45.7 and the push server 2.35.0 in a throwaway stack from `docker-compose.yml`, the workflow imported and published: each of the three change events arrives once for `owner` and once for `ops` with the texts above (the call mode switched off at priority 4), a callback only for `team`, a repeated id answers `duplicate`, a stopped push server gives 500 and the retry is delivered; `owner` cannot read `team` and `team` cannot read `owner` (403).

Checked by hand against n8n 2.40.5 and the push server 2.28.0 in a throwaway stack, sent through the dispatcher's own sender: all three event types arrive for the user `team`, a repeated id arrives once, a stopped push server gives 500 after 5 seconds and the retry is delivered, a wrong token gives 500 and no message. The access rules were tried directly: publishing without a token, with the token on another topic and as `team` is refused, reading as `n8n` or without a login too. Earlier, with a stand-in channel: unknown event type, wrong webhook password, and a run without `GENERIC_TIMEZONE`.

## Upgrading n8n across a major version

n8n migrates its database forward only. A volume that 3.x has started on cannot go back to 2.x; the way back is the copy taken before. A minor step migrates forward too (3.4.5 to 3.5.6 ran six migrations), so it takes the same steps. `scripts/backup.sh` saves the application database, not n8n's volume, which holds the stored credentials and the key they are encrypted with. `scripts/volume_backup.sh` copies it, encrypted with the same `BACKUP_PASSPHRASE_FILE`, into `backups/`, and keeps the copy only after reading it back. Run each step in the folder of the stack:

1. Stop the dispatcher, so no event is half sent (events wait in the outbox): `docker compose stop dispatcher`
2. Stop and remove the n8n container, then copy its volume:

   ```bash
   docker compose rm -sf n8n
   bash scripts/volume_backup.sh save n8n
   ```

3. Set the new pin, `docker compose up -d n8n`, and once n8n is ready, `docker compose start dispatcher`. The outbox sends what waited. Ready means the webhook answers 401 without a password; that needs a published workflow. On an instance without one (the workbench on 11.12.2026, #1060), the webhook answers 404 and `/healthz` answering 200 is the signal: `docker compose exec n8n node -e "fetch('http://localhost:5678/healthz').then(r => process.exit(r.ok ? 0 : 1))"`.
4. The way back: `docker compose stop dispatcher`, `docker compose rm -sf n8n`, `bash scripts/volume_backup.sh restore backups/volume_maex-voice-agent_n8ndata_20261207T102401Z.tar.gz.gpg n8n` with the file step 2 printed, set the old pin again, `docker compose up -d n8n`, check as in step 3. Events delivered on the new release are not among the copy's remembered ids; the dispatcher does not send them again, since the outbox marked them `sent`.
