# 13 – Deployment und Entwicklungsumgebung

---

## 0. Wo was läuft – verbindlich

| Baustein | Läuft auf | Nie auf |
|---|---|---|
| Own voice layer (docs/20; built, real speech engines open, T-1.11 part 2): Asterisk, service `voice`, speech engines behind ports | In operation: EU server (§3), speech engines are EU speech services (D18). Test phase: the workbench, open speech models, invented data and own test calls only | Maxis PC in operation; a real customer call |
| Agent-API, Datenbank, GUI, n8n, Push-Server für das Team (D13) | EU-Server (Stufe 1 bis 6) | Maxis PC im Betrieb |
| Sprachmodell des Agenten | In operation: at the model provider, processing in the EU. For development and tests: a local model on Maxi's PC is allowed, with invented test data only (text phone, evals). The model is swappable behind `agent/llm.py`, so a better one replaces it without touching the conversation core (T-2.4, T-5.3). Candidates, local setup and `scripts/setup_local_llm.sh`: `docs/18_MODEL_SELECTION.md` | Maxi's PC in operation; real call content in a local model |
| Entwicklung und Simulator | Maxis PC, nur zum Bauen und Testen | – |
| Druckbrücke für den Eingabezettel am Haupt-Bondrucker (T-4.6, D2) | Rechner im Lokal, der den Bondrucker erreicht (Kassenrechner oder eigener Kleinrechner, offen: Maxi) | Maxis PC |
| Transkription der Einlern-Aufnahmen (Stufe 4) | EU-Server: Transkriptionsdienst mit EU-Hosting und AVV, oder Whisper-Container auf dem Server (CPU reicht, läuft nachts) | Maxis PC |

**Regel:** Kein Anruf hängt jemals davon ab, ob ein Rechner bei Maxi eingeschaltet ist. Der PC ist Werkbank, nicht Betrieb. Test calls with invented data may run on the workbench; a real customer call never does.

## 0a. What the restaurant needs

The product is a web application on the EU server, not a program installed in the restaurant. In operation the containers run on the server and nowhere in the restaurant (Docker on Maxi's PC is the workbench, §2); a slow computer on site is no limit, because the views are HTML rendered by the server.

| Needed | For what |
|---|---|
| A device with a current browser and internet: a tablet in the kitchen, optionally a PC | operations view (`/gui/`), later the admin view |
| The address, the restaurant's password and the team PIN | access: each device signs in once, the operator makes the setup link (§3 "Access to the operations view", #570) |
| The phone line reaching our software | calls reach the agent: in the test phase the software is one more IP telephone at the pilot's router, in operation a SIP trunk (`docs/20_VOICE_LAYER.md` §3) |
| A phone that rings at the team | the number `transfer_to_team` hands a call to, stored as `team_phone`; a number the staff choose for today holds instead until the end of the business day (`team_phone_today`, read through `team_phone_at`, docs/23 §6). The AI telephone dials it only when it is `TEAM_PHONE` of `.env` or on `TRANSFER_TARGETS`, written the same way; any other number rings `TEAM_PHONE` instead (`docs/20_VOICE_LAYER.md` §5). Nothing else uses it: it is no alert for a failed print bridge or for lost internet in the restaurant (that is the red card and the team push, see below). Where calls go when the voice layer is down: `docs/20_VOICE_LAYER.md` §5 states the intended behaviour (target, not yet measured), `docs/02_ARCHITECTURE.md` §5 repeats it |
| From the first order on: the print bridge on one machine that reaches the main receipt printer at the register | until the register has an interface it prints every confirmed order as an input slip the team types in (D2, `docs/02_ARCHITECTURE.md` §2a); `printbridge/README.md`; one program file with autostart, no Python on the register PC (T-9.6) |
| A device that receives the team notifications: an app on a phone or the web page on the tablet | callbacks and failed handovers (D13, push server in §3); devices decided 19.10.2026: Android devices or the web page on the tablet (D14, option A) |

Not needed in the restaurant: the repository, Docker, git, an installer for the product itself. One small install remains: the print bridge. A second one exists only when Android notifications are chosen, the notification app on an Android device; the web page on the tablet needs no install.

**Why no desktop program (.exe) for the product** (asked 05.10.2026):

- A call must never depend on a computer in the restaurant being switched on, awake and not restarting for an update (rule above, CLAUDE.md §2 rule 5).
- The tablet, the print bridge and, in operation, the telephone access need a fixed public address (§1). A router in a restaurant offers that only with port forwarding or a tunnel.
- On the hot path every tool call would travel over the restaurant's uplink instead of between two data centres (budget in `docs/04_API_TOOLS.md`).
- Tablet, admin PC and print bridge show the same live state. The computer running the program would be a server anyway, only a worse one.
- An update is one deploy on the server instead of one visit per computer.
- Names, phone numbers and addresses are kept on one server whose backup is encrypted (§4; the production server and the second storage are decided, D3 of 07.10.2026, and not yet ordered) instead of on a computer next to the till.
- Postgres and n8n do not fit into one program file; it would be a second product.

The price of this choice: a monthly server bill, the server is ours to operate, and the restaurant depends on its internet connection: without it the tablet shows nothing new and the print bridge fetches no slips. The server only notices through an order: once a slip has waited 60 s without being fetched, the card turns red and `order.handover_failed` is queued for the team push (`docs/02_ARCHITECTURE.md` §5). Outside the mode `primary` a slip exists only after "Passt" on the tablet, so the 60 s start there. Its poll counts as a heartbeat (T-8.3): after `ALARM_BRIDGE_SILENT_MINUTES` without one, while pickup or delivery is open, the tablet shows a red banner and the operator gets a push, also while no order waits. Nobody outside the tablet is notified until the push server is set up on the server and a device has subscribed (D13), and a tablet without internet does not show the red card either. What happens to the calls in that case: `docs/20_VOICE_LAYER.md` §3 and §5 (test phase: the pilot's router; operation: the forwarding rules of the SIP trunk; target, not yet measured).

Where an installer does make sense is the print bridge, the only software of ours that runs on site: one program file and a small install script (T-9.6, steps in `printbridge/README.md`). The wish to start the view from an icon is met by a home-screen icon in the browser (T-3.7).

## 1. Warum das früh wichtig ist

Tablet, print bridge and, in operation, the telephone access need a fixed **public HTTPS address**. The tunnel for test calls is no longer needed (T-9.1 dropped): no platform has to reach our tools from outside, and test calls with invented data run on the workbench (`docs/20_VOICE_LAYER.md` §3).

---

## 2. Entwicklung (lokal)

```text
Maxis PC (nur Werkbank)
  docker compose up      → Postgres, API, n8n lokal zum Entwickeln
  scripts\stack.cmd      → Windows switch for the stack in Ubuntu WSL (~/Maex-Voice-Agent):
                           double-click for a menu, or start|pause|resume|stop|status
  sim/cli.py             → Gespräche ohne Telefon
  local model (optional) → for sim and evals only, never for a real call (§0);
                           setup: bash scripts/setup_local_llm.sh (docs/18 §5)
                           use:   python -m sim.cli --model qwen3:14b
                                  make eval MODEL=qwen3:14b  (LLM_* in .env)
  voice layer (profile voice) → Asterisk + service voice for test calls with invented data, docs/20; no tunnel
```

**Host ports:** `docker compose up` and `make up` read `docker-compose.override.yml` next to the base file. It publishes Postgres (5432), the API (8000), n8n (5678) and the push server (8090) on `127.0.0.1` only, so nothing on the workbench is reachable from the local network. The base file `docker-compose.yml` publishes no port at all. `scripts/backup.sh` and `scripts/restore.sh` with the Postgres client from a container (no `pg_dump` on the host) still reach `localhost:5432`: on Linux with a native Docker engine the client container shares the host's network (`--network host`), where loopback is the host's (#984); Docker Desktop forwards `host.docker.internal` to the host's loopback instead. `BACKUP_DOCKER_NETWORK=<project>_backend` works on both, as on the server.

**No tunnel:** until 07.10.2026 this paragraph proposed a tunnel with a public URL for test calls from a hosted platform. With the own voice layer nothing outside calls into the workbench; the VPN to the pilot's router for the test phase is described in `docs/20_VOICE_LAYER.md` §3.

---

## 3. Betrieb (EU-Server)

```text
Internet
  │ 443 only (80 answers the certificate challenge and redirects to 443)
  ▼
Caddy (TLS automatisch, Reverse Proxy)
  ├── agent.example.com/             → api:8000  (exactly this path: a redirect to the view, #571)
  ├── agent.example.com/gui/*        → api:8000  (device login of the view, #570; its sign-in is the front page)
  ├── agent.example.com/v1/kitchen/* → api:8000  (token of the print bridge)
  ├── agent.example.com/health       → api:8000
  │      every other path on that name: 404 from the proxy
  ├── n8n.example.com                → n8n:5678  (Basic-Auth in deploy/Caddyfile, own user)
  └── push.example.com               → push:80   (the push server checks its own users)
Postgres: only on the internal network `backend`, no open port
```

Annahme: Domainnamen sind Vorschläge. The real names are set as `AGENT_DOMAIN`, `N8N_DOMAIN` and `PUSH_DOMAIN` in the server's `.env`; the Caddyfile in the repo keeps the placeholders.

**Networks (T-9.8, 02.11.2026):** four Docker networks, so that a taken-over container reaches what its job needs and nothing else. A service that takes outside input stands apart from the data.

| Network | In production | Who stands on it | What for |
|---|---|---|---|
| `public` | plain | Caddy | publishes 80 and 443, fetches the certificates |
| `edge` | internal | Caddy, `api`, `n8n`, `push`, `dispatcher` | what Caddy passes on; the dispatcher to n8n and the push server; n8n to the push server |
| `backend` | internal | `db`, `api`, `dispatcher`, `voice` | the database, which nothing else reaches; the dispatcher to `voice` |
| `telephony` | plain | `asterisk`, `voice` | the media connection between the two; the way out for SIP, the model and the speech services |

- **Asterisk reaches `voice` alone** of the containers, and neither the database nor the API, by name or by address. It takes SIP from the access and answers with RTP, so it is the service the network protects the others from. `voice` is the one service on both sides; its media token (docs/20 §2) is what stands between the two.
- **One exception, and it opens nothing new:** Docker lets a container on any plain network reach a published port, so from `telephony` Caddy's address on `public` answers on 443 and 80. Its address on `edge` and its other ports do not (measured 02.11.2026). That is Caddy's public face, which Asterisk could reach over the internet anyway.
- **Caddy stands on the edge.** It reaches `api`, `n8n` and `push`, and has no route to `db`.
- **Three reach the database:** `api`, `dispatcher` and `voice`. `n8n` is third-party code and the push server faces the internet through Caddy; both stand on `edge` alone, which is why the dispatcher stands there too.
- **An `internal` network has no gateway.** `db`, `api`, `dispatcher`, `n8n` and `push` stand on internal networks alone, so they have no way out of the server: no default route, and no name for anything outside. Only Caddy, Asterisk and `voice` can leave it. `n8n`'s one target is `http://push/`; a workflow that posts to an outside address needs a plain network first. The push server cannot reach a relay, which is what §3 promises.
- **Not narrowed:** a plain network takes a container to every outside address, not only the one it needs. The ACL decides what Asterisk takes from whom (docs/20 §5), but nothing here stops a taken-over Asterisk or `voice` from sending to the internet; that would be an outbound rule on the host, and the trunk's addresses are not known yet (T-10.12).
- **`internal` in production only.** `docker-compose.yml` lays the networks out for every stack, plain, and `deploy/docker-compose.prod.yml` adds `internal: true`, `edge`, `public` and Caddy. Docker publishes no port of a container that is only on an internal network, and such a container has neither a route out nor the name `host.docker.internal` (measured 02.11.2026, Docker Desktop 29.9.2): set in the base file, it would close the dev ports of `docker-compose.override.yml` and a model on the host without an error. **The workbench is therefore weaker than the server, in two ways:** nothing keeps its services from leaving, and a published dev port is open across the networks by address, even on loopback, so Asterisk there reaches `db:5432` and `api:8000` (an unpublished port on the same container stays shut, measured 02.11.2026). The server publishes none of them, and the workbench holds invented data only (§0). A check of the walls therefore belongs on the production layout or on the drill's, which publishes nothing and keeps `backend` internal.

`api/tests/test_compose_networks.py` fails when a service stands on another network than the one named there, a new service included, since one without a `networks:` line lands on `default` without any error. The drill file `deploy/asterisk/docker-compose.drill.yml` keeps the production layout, `backend` internal, and its drills "networks" and "cut off" show the walls on the wire and that a cut network loses no call (docs/20 §5).

**Rehearsed 02.11.2026** on the two production files on the workbench, in a project of its own, following "New server" below. Changed for the run only: Caddy on free local ports, `json-file` for journald, which Docker Desktop lacks, `ENV=dev` on `voice`, which rightly refuses the drill engines in production, and `.localhost` names, so Caddy used its own CA and asked nobody for a certificate. `db_role.sh` and the migration reached `db` through `BACKUP_DOCKER_NETWORK=<project>_backend`. Every container tried every other by name and by address: all that shares a network connected, everything else was shut but for Caddy's two ports above, and Asterisk joined to `backend` by hand reached the database at once, so the check can see a breach. Only Caddy, Asterisk and `voice` reached an outside address; `api` and `n8n` could not even resolve one, and `db`, `n8n` and `push` have no default route. Through Caddy the health check, the print bridge with its token (a wrong one 401), the push server and the closed view and editor (401) answered, the tools 404. Inside, the dispatcher reached n8n, the push server and `voice`, and n8n the push server. Not rehearsed: a real certificate, and a real call on this layout, which needs the server. On the workbench's layout the dev ports and a model on the host through `host.docker.internal` work, from `api` and from `voice`, and Asterisk in a stand-in for the tunnel's container finds `voice`.

**What the proxy passes on (12.10.2026):** only what something outside the server needs: the operations view, the print bridge and `/health` for the uptime check. `/v1/tools/*` and `/v1/calls/*` were public while an external voice platform called them; since 07.10.2026 the voice layer runs on this server and calls neither: `voice` runs the core and the domain in its own process (`api/agent/dispatch.py`, no HTTP). So the proxy answers 404 for them, and for `/docs` and `/openapi.json`, which the API serves in `ENV=dev` only. `POST /v1/calls/start` does not exist in production at all, only in `ENV=dev` and `test` (Maxi, 03.11.2026, #252). The token is still required inside the network. Bodies over 256 kB are refused at the proxy. `api/tests/test_deploy_exposure.py` fails when a path is added to the public list or the n8n access is dropped.

**Operations view behind a secret from Caddy (Maxi, 15.10.2026, #252 finding 6):** the device login of the view is the check in front of `/gui/` (#570, below; Caddy's Basic-Auth until then), and since Asterisk, a service that takes outside input, joined the Docker network, the view also answers only requests that carry `GUI_PROXY_SECRET`. Caddy sets the header `X-Maex-Proxy-Secret` on every request it passes to the API (`deploy/Caddyfile`), replacing one a client sent; `require_gui_proxy` (`api/core/auth.py`) checks it in constant time on every route of the view, the event stream included. Outside dev and test a missing, short or placeholder secret, or one equal to `AGENT_API_TOKEN`, closes the view: the tablet is locked out until `.env` holds it, which is why a deploy checks the tablet (the price that made this a no on 12.10.2026). Only the API and Caddy get the secret; dispatcher and `voice` do not. `/gui/static` (style and script, no data) stays outside the check. Since T-9.8 Asterisk has no way to the API at all (Networks, above). The header stays: n8n and the dispatcher stand on `backend` next to the API, and it costs nothing. Before 15.10.2026: accepted for stage 1 without the header (Maxi, 12.10.2026), with the condition to look again when a second tenant or a service that takes outside input joins the network.

**`AGENT_API_TOKEN`:** outside `ENV=dev` and `ENV=test` the API and the dispatcher do not start on the placeholder of `.env.example`, on fewer than 32 characters, or on a value containing whitespace (`openssl rand -hex 32`). Whitespace is rejected rather than trimmed, so the configured credential is never silently changed. Request authentication applies the same production rules even if settings validation was bypassed. An empty token opens nothing in any environment.

**Other tokens behind the proxy (#252 finding 5, 21.10.2026):** the same rule holds outside dev and test for `KITCHEN_BRIDGE_TOKEN`, which the proxy offers to the internet under `/v1/kitchen/*`, when it is set (empty keeps the bridge closed), and it must differ from `AGENT_API_TOKEN`, or the API does not start. `N8N_BASIC_AUTH_PASSWORD` is checked by the dispatcher at its start (`require_n8n_credential` in `api/events/dispatcher.py`), the one process that gets it and sends it to the webhook: while `N8N_BASIC_AUTH_USER` is set, an empty or weak password stops it (Codex on PR #360). API and `voice` get only the user and start. The messages name the variable, never the value.

**Security headers (#252 finding 11, 21.10.2026):** the agent site sends `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer` on every answer, and the operations view the policy `default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'`: it loads only its own files, so a future XSS can run no injected script and send nothing to another host. The view therefore has no inline script, no `on...=` attribute, no inline style and no CDN (`api/gui/static/base.js` holds the CSRF hook and the retry button), and htmx is told not to insert its indicator style (`htmx-config` in `base.html`); `api/tests/test_deploy_exposure.py` fails when a template served in production needs one of them. Checked on 21.10.2026 with the pinned Caddy in front of the API: headless Chromium loaded the view with no policy violation, a header button wrote with its CSRF header, the event stream connected, and an injected inline script was refused. The simulator console (`ENV=dev` only, never behind Caddy) keeps its inline script. The n8n and push sites keep HSTS only: their pages are third-party code, not tested against these headers.

**n8n editor:** n8n 2 ignores `N8N_BASIC_AUTH_ACTIVE`, `_USER` and `_PASSWORD` (checked against the pinned image: `/` answers 200 without credentials and offers the owner setup to the first visitor). The editor therefore sits behind its own Basic-Auth in the Caddyfile, `N8N_EDITOR_AUTH_USER` and `N8N_EDITOR_AUTH_HASH` in `.env`, never the tablet's access. Both values empty close the editor for everyone (401). Create the owner account in n8n right after the first start all the same: from inside n8n the operations view is reachable without an access check, because that check is the proxy's. `N8N_BASIC_AUTH_USER` and `_PASSWORD` remain as the credential of the webhook node, which the dispatcher sends.

**Containers in production:** `api` and `dispatcher` run as uid 10001, Caddy as 10002 and the push server as 10003 (#888 S10; each a uid of its own, so a broken proxy owns nothing the API's user owns), and every bind mount of the checkout is read-only (the production file repeats the mounts of the base file with `:ro`). The host runs `scripts/backup.sh` from this checkout every night; a container that could write there would run its own code on the host. The files only need to be readable by others, which a `git clone` gives them.

**Database roles (#252, Maxi 12.10.2026):** on the server the application connects as a role of its own that reads and writes rows and nothing else: no superuser, no new table, no dropped one, no file or program of the database server. The user the Postgres image creates (`POSTGRES_USER`, a superuser) owns the schema and stays with migrations, backup and restore. Two lines of `.env` carry it:

| Variable | Names | Read by |
|---|---|---|
| `DATABASE_URL` | the application's role with its password, for example `maex_app` | `api`, `dispatcher`, `voice`, seed, menu import |
| `OWNER_DATABASE_URL` | the owner, `POSTGRES_USER` with `POSTGRES_PASSWORD`. Host, port and database must be those of `DATABASE_URL`: every script that reads it refuses another server or database (exit 2), so a typo cannot dump, replace or migrate some other database | `scripts/db_role.sh`, `scripts/migrate.sh`, `scripts/backup.sh`, `scripts/restore.sh` |

`bash scripts/db_role.sh` creates the role from these two lines, or brings an existing one to that state: it logs in with the password of `DATABASE_URL`, may read and write every table and use every sequence of the schema, and gets the same on every table the owner creates later. Then the script logs in as the role and checks what it holds; it exits 1 when the role holds an attribute above a plain login, is a member of another role, may create a schema or objects in one, may use a schema besides `public`, cannot use a table or a sequence, may truncate a table or set a sequence, or owns anything in the database or on the server, of any kind (a table, a function, a schema, a database). What the role itself was granted before, on the database, the schema, tables and sequences, is revoked first and the settings, connection limit and expiry it carried are reset, so an existing role with more ends like a new one; a right that reaches it through `PUBLIC` is not revoked and fails that check instead. A role of that name that is a superuser is left as it is and the script exits 2: a typo in `DATABASE_URL` must not take an administrator's rights away. It runs on the host like the backup, through the client container on `BACKUP_DOCKER_NETWORK`, changes no data and is safe to run again. It is also how the password is changed: new password in `DATABASE_URL`, run the script, then recreate `api`, `dispatcher` and `voice` so they read it: `docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up -d api dispatcher` and where the phone line runs the same with `--profile voice up -d voice` (`restart` keeps the old environment); in the operator stack its dashboard the same way.

- **New server:** the database alone, the role, the rest, the schema, and the seed where the tenant does not exist yet (a re-run on an existing tenant writes no placeholders: the team's opening hours, capacity and live switch stay as they are). `.env` holds both lines before the first command:

  ```bash
  docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up -d --build db
  bash scripts/db_role.sh
  docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up -d --build
  COMPOSE_FILE=docker-compose.yml:deploy/docker-compose.prod.yml bash scripts/migrate.sh
  docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml exec api python -m scripts.seed
  ```

- **Existing volume, single user so far:** no data moves and nothing changes its owner. Backup first, with `.env` as it is. Then, in `.env`, copy the current `DATABASE_URL` into `OWNER_DATABASE_URL` and give `DATABASE_URL` the new user and a new password (`openssl rand -hex 24` prints one). The script sets the role up, and the last command starts `api` and `dispatcher` again with the new line, and `voice` where its profile is set in `.env` (`COMPOSE_PROFILES=voice`); a `voice` started with `--profile voice` on the command line needs that flag here too. The way back is the old `DATABASE_URL`.

  ```bash
  bash scripts/backup.sh --label before_roles
  bash scripts/db_role.sh
  docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up -d
  ```

  Both URLs must name the same host, port and database (table above). `db_role.sh` does not read `BACKUP_DATABASE_URL`: that override may name the database under another address for backup and restore, and the role belongs to the address the application uses. The final login goes through `DATABASE_URL` itself, with its connection parameters (`sslmode` and the like), so a URL the API could not connect with fails here. A URL that switches to another role after the login (`options=-c role=...`) is refused: the proof has to be about the role that logged in.
- **Migrations** run as the owner: `bash scripts/migrate.sh` (also `make migrate`; arguments go to Alembic, the default is `upgrade head`). It hands `OWNER_DATABASE_URL` to Alembic for that one run, in a container of its own made from the `api` service (Compose `run --rm`), so a migration needs the database up and not the API. The script cannot take `-f` flags; on the server it gets the same two files as every other command through Compose's own variable: `COMPOSE_FILE=docker-compose.yml:deploy/docker-compose.prod.yml bash scripts/migrate.sh`. Without that the one-off container is built from the development layout (root, writable mounts). The application's role cannot change the schema, and a table created by it would be its own to drop.
- **Backup and restore** connect as the owner too (§4). A dump is restored with its owners and grants, and `restore.sh` gives the role its rights on the restored database once more before the swap (a dump from before the role has none); if the server does not know the role, the restore stops with nothing changed and names `db_role.sh`.

Two things keep it that way. Outside `ENV=dev` and `ENV=test` the API does not start when `DATABASE_URL` logs in as a superuser (`api/db.py`, checked once at start, and asked of the role that authenticated: a URL that switches to a plain role with `options=-c role=...` is refused all the same; a database that does not answer does not stop the start). And `api`, `dispatcher` and `voice` get no `POSTGRES_PASSWORD`, `OWNER_DATABASE_URL` or `BACKUP_DATABASE_URL`: they get the lines of `.env` they name, not all of it (below), and a process that can read its environment must not find the superuser's password there (`api/tests/test_database_roles.py`). For the same reason Alembic does not run inside the running `api` container: a process started there with `docker compose exec` has the application's user, and the application could read the owner's URL from `/proc/<pid>/environ` while the migration runs (reproduced 13.10.2026 as uid 10001; from the one-off container nothing is visible). Not covered by either guard: the dispatcher does not check its role at start, it reads the same `DATABASE_URL` as the API, whose refusal shows the mistake.

The workbench keeps the single user of `.env.example`. Tests and evals create and drop their own databases and need the owner for that: on a stack with separate roles `make test` and `make eval` fail until they are given the owner's URL as `DATABASE_URL`. Not covered: the role may still create temporary tables and connect to the other databases of the server (the copies `restore.sh` keeps hold the same data it reads anyway). The check of `db_role.sh` is the proof for a role this script made, and it reports the usual ways an older role holds more. It is no audit of a role an administrator changed by hand: rights on single columns, on functions and types, and in the server's other databases are not looked at.

**What a container gets and may do (#252 findings 7 to 9, 21.10.2026):**

- **Environment by name.** `api`, `dispatcher` and `voice` have no `env_file`. The base file names the settings of `api/config.py` once (`x-settings`) and each service adds the secrets it reads: the API `GUI_PROXY_SECRET`, `KITCHEN_BRIDGE_TOKEN` and, for the evals of the workbench, `LLM_API_KEY` and `ANTHROPIC_API_KEY` (blank in production); the dispatcher `N8N_BASIC_AUTH_PASSWORD`; `voice` `LLM_API_KEY`, `ANTHROPIC_API_KEY` (blank in production too: there `voice` refuses every Claude model, #1158 V1) and `VOICE_MEDIA_TOKEN`. All three get `DATABASE_URL` and `AGENT_API_TOKEN`; dispatcher and `voice` serve no route behind the token, but the start check of `api/config.py` asks it of every process outside dev and test. A key without a value takes its line of `.env` and stays unset without one, so the default of `api/config.py` applies. The owner's, Asterisk's, Caddy's, n8n's and the push server's secrets reach none of the three. A new setting goes into `x-settings`, a new secret into the service that reads it; `api/tests/test_deploy_exposure.py` fails on a setting no service gets and on a secret in a service that does not read it.
- **Rights.** Every service runs with `no-new-privileges` and, in production, with every kernel capability dropped. Kept: `db` and `asterisk` the five their entrypoints need to hand files to their own user and drop to it (`CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID`, `SETGID`), Caddy `NET_BIND_SERVICE` for 80 and 443, which it needs as its own user wherever Docker leaves the ports below 1024 privileged (measured with Docker 29.9.3 on 23.11.2026: with the capability and `no-new-privileges` it binds 443 even with `net.ipv4.ip_unprivileged_port_start=1024`, without it "permission denied"). Caddy and the push server start as root in their images and never drop it, so Compose names their user, and a one-shot `caddy-chown` or `push-chown` before each, with `CHOWN` and `DAC_OVERRIDE` (to pass through Caddy's 0700 directories once they are its user's; not `DAC_READ_SEARCH`, for which Docker's seccomp profile allows `open_by_handle_at`, a way out to host files, #1158 E5; measured with Docker 29.10.1 on 07.12.2026), no network and a read-only root, hands the service's volumes to that user. It runs on every `up` and changes nothing once the owner is right. **Upgrading a host that ran them as root:** nothing to do by hand. The first `up` after the update chowns Caddy's certificates and keys (`caddy_data`, `caddy_config`, 0600 files written as root) and the push server's cache and user database (`pushdata`, `operator_pushdata`) before the service starts; no certificate is reissued. Check it once with `docker compose ... ps -a` (the `-chown` service `Exited (0)`) and `docker compose ... logs caddy` (no "permission denied" on `/data`). If a `-chown` exits non-zero, Compose has already replaced the old container and leaves the new one `Created`, not started: the service is down until the `-chown` succeeds, so read its log first (measured 23.11.2026). The API keeps its capabilities in development only: there it runs as root and writes into the mounted checkout, which on a Linux host belongs to another user. For the same reason `api/Dockerfile` has no `USER`; production sets `user: 10001` in Compose.
- **Read-only root.** In production every service but `asterisk` runs with a read-only root file system and a `tmpfs` where it writes outside its volumes (`/tmp`; n8n also `~/.cache`; Postgres `/var/run/postgresql`). Asterisk writes into `/var/lib`, `/var/spool` and `/var/log` of its image next to what the image ships there. In development `api` stays writable: `make test` and `make lint` write their caches into `/app`.
- **n8n** sends no usage data (`N8N_DIAGNOSTICS_ENABLED=false`). It encrypts the credentials it stores with a key it writes into its volume (`/home/node/.n8n/config`) at the first start. `N8N_ENCRYPTION_KEY` in `.env` is optional: unset, n8n uses that key; set, it must be that very key, or n8n refuses to start ("Mismatching encryption keys", checked with 2.43.3). Setting it does not take the key out of the volume (n8n writes it there in either case); it keeps a copy with the other secrets of `.env`, so a volume restored without its config file still opens its credentials. To set it on an existing volume, copy the key first and restart n8n:

  ```bash
  docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml exec n8n cat /home/node/.n8n/config
  # put the value of "encryptionKey" into .env as N8N_ENCRYPTION_KEY='<value>'
  docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up -d n8n
  ```

**Access to the operations view (#570, D34, docs/23 §6):** each device signs in once with the restaurant's password and keeps a session of its own for 30 days of use; after 15 minutes without a change the board stays live and the next change asks the team PIN. There is no Basic-Auth in front of `/gui/*` any more and nothing to set in `.env` for it. The operator makes the restaurant's one-time setup link in the stack's api container: `docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml exec api python -m api.jobs.gui_access link` (24 hours, shown once; the restaurant sets password, team PIN and the owner's admin PIN, every other device is signed out). `... gui_access devices` lists the signed-in devices, `... gui_access sign-out <id>` or `--all` ends them (lost tablet, docs/09 §2), `... gui_access pin` shows the team PIN and `pin --set <digits>` changes it, `pin --admin` the same for the owner's admin PIN. After migration 031 every team PIN is empty until it is set again; after migration 032 every admin PIN is, until the operator sets it (`pin --admin --set`) or the restaurant uses a new setup link. `GUI_PROXY_SECRET` stays (above). The security audit of docs/09 §5 comes before the site is reachable from outside. Before #570 the view sat behind Basic-Auth with `GUI_BASIC_AUTH_USER` and `GUI_BASIC_AUTH_HASH`; a server `.env` that still holds them is harmless, Caddy no longer reads them.

**Server (D3, decided 07.10.2026, in two stages):** test phase on the workbench (invented data and own test calls only); operation on an EU server, netcup VPS 1000 in Nuremberg, 4 vCPU / 8 GB (the voice layer adds Asterisk and a Python process, docs/20 §2). It is ordered when the first of these is due: the team uses tablet or print bridge against the real system, the measurement calls for G1, or the first real customer call. **Latest point (Maxi, 12.11.2026):** the production database stands on that server, with a restore rehearsed on it, before the first real customer call and in any case before the last gate, never later. Ordering the server costs money and binds a contract, so Maxi orders it; Claude then sets it up from "New server" below. Docker, Compose, `ufw` mit 22 und 443. Unattended Upgrades an.

**Druckbrücke:** holt Bons per HTTPS ab, im Router des Lokals bleibt alles zu. Einrichtung in `printbridge/README.md`; auf dem Server `KITCHEN_BRIDGE_TOKEN` und `KITCHEN_BRIDGE_TENANT_ID` setzen, ohne beide ist `/v1/kitchen/*` zu. Genau eine Brücke je Betrieb.

**Push server (D13):** the service `push` carries the team notifications from the n8n workflow to the team's devices. It is closed by default and knows two users, `n8n` (write only) and `team` (read only); hashes and token live in `.env`. Nothing is forwarded to a relay outside. Setup in `n8n/README.md`; it needs the DNS name from the Caddyfile and `NTFY_BASE_URL` set to it.

**Compose:** `docker-compose.yml` (Basis) + `deploy/docker-compose.prod.yml` (Caddy, `restart: always`, `--reload` aus). Docker Compose 2.24.4 or later: the production file removes the graphics card of `voice` with `!reset`, which an older Compose does not read.

**Published ports:** only Caddy publishes host ports (80 and 443). Postgres, API, n8n and the push server have no `ports:` entry in either of the two files and are reachable only inside their Docker networks. Three rules keep it that way:

- Compose merges `ports` lists across files. `ports: []` in an override removes nothing; until 05.10.2026 the production file relied on exactly that and the rendered stack published 5432, 8000 and 5678 on all interfaces. A service that needs a host port for development gets it in `docker-compose.override.yml`, never in the base file.
- Always start with both `-f` flags as below. With `-f`, Compose does not read `docker-compose.override.yml`. A bare `docker compose up` on the server would start the development layout: no Caddy, ports on loopback.
- Docker publishes ports past `ufw`. The firewall rule for 22 and 443 does not close a published container port, so the Compose files are the control. `api/tests/test_compose_ports.py` fails when the merged production configuration publishes a port outside Caddy. Check on the server after every deploy: `docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml ps` must show host ports for `caddy` only.

```bash
docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml up -d --build
```

**Log periods (T-11.7, docs/03 "Löschkonzept"):** in production every container logs to the host's journald (`logging: driver: journald` on each service of the production file), because Docker's `json-file` and `local` drivers limit a log by size and file count, never by age. The journal gets its age limit from `deploy/journald.conf`, installed once as root before the first `up`, or the containers keep logging into a journal without a period: `install -D -m 644 deploy/journald.conf /etc/systemd/journald.conf.d/maex-retention.conf`, then `systemctl restart systemd-journald`. Check: `systemd-analyze cat-config systemd/journald.conf` shows `MaxRetentionSec=13day` and `MaxFileSec=1day`, and `docker compose -f docker-compose.yml -f deploy/docker-compose.prod.yml logs --tail 5 api` still reads the log. The limit holds for the whole journal, the host's own entries (SSH logins among them) included. Docker Desktop has no journald, so the workbench keeps its own driver; the production file is not started there. n8n prunes executions after 168 hours (base file), Asterisk keeps no call records (`deploy/asterisk/conf/cdr.conf`), and Caddy writes no access log.

**What the build installs:** `--build` builds the API image on the server. `api/Dockerfile` installs `api/requirements.txt` with `--require-hashes`: exact versions with hashes, compiled from `api/requirements.in` by `make lock` (issue #252). The server therefore gets the versions CI tested, not whatever is newest on the day of the deploy, and a package whose file does not match its hash stops the build. The images are pinned to a version as well (`caddy` here, `n8n` and `ntfy` in the base file); Dependabot is set up to propose updates for both (`.github/dependabot.yml`; not yet seen working on the compiled file, the first weekly run shows it). Not pinned: the base image tag `python:3.12-slim` moves with its patch releases, and `apt-get` installs the current `curl` and `ca-certificates`. The compiled file is for Linux and Python 3.12; a Windows host cannot install it (README, Quick Start).

---

## 4. Backups

| Was | Wie | Wohin |
|---|---|---|
| Postgres | `pg_dump` täglich 03:00, `scripts/backup.sh` | verschlüsselt auf einen Zweitspeicher bei einem anderen EU-Anbieter: Scaleway Object Storage (decided 07.10.2026, D3), ordered together with the server |
| n8n-Workflows | Export nach `n8n/` bei jeder Änderung | Repo |
| `.env` | manuell, verschlüsselt | Passwortmanager |

**Wiederherstellung wird einmal wirklich geprobt** (T-8.6), bevor die erste echte Bestellung läuft. Ein Backup, das nie zurückgespielt wurde, ist eine Hoffnung.

### Scripts (T-9.3)

Both scripts act on the database of `DATABASE_URL`, the same variable the application and the menu import read, so a backup can never come from a different stack than the one being changed. They read their configuration from the environment or from `.env`:

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | which database is dumped and replaced, and with a single database user also who connects |
| `OWNER_DATABASE_URL` | where the application has a role of its own (§3): the owner of the schema, who dumps and restores. It must name the host, port and database of `DATABASE_URL`, or the scripts stop with exit 2. `BACKUP_DATABASE_URL` overrides both for these two scripts only, for example to reach the same database under another host name; it is the one address that is not compared |
| `BACKUP_PASSPHRASE_FILE` | file with the passphrase, readable only by the backup user; never in the repo. Without it no dump is written, and on Linux a file that group or others may open (`chmod 600`, #252 finding 10) is refused by backup and restore; Git Bash on Windows has no such modes and skips the check. The passphrase is the first line without its line ending, so a file saved with Windows line endings gives the same key. The passphrase also belongs in the password manager: without it no backup can be read |
| `BACKUP_DIR` | where dumps go, default `backups/` (ignored by git) |
| `BACKUP_KEEP_DAYS` | no dump of this database gets older than this, labelled ones included (repo audit of 27.10.2026, finding 7: they hold the same customer data, and docs/03 allows backups 30 days), from 1 to 30, default 14. `0`, a value above 30 or anything but a number stops `backup.sh` with exit 2 before it dumps (docs/24 row 49 (d)); the missing run then shows as the alarm "Backup overdue" (`api/jobs/monitor.py`); the operator database has no such alarm, there the refusal is only in `backups/backup.log`. The same run removes the volume copies of `scripts/volume_backup.sh` in `BACKUP_DIR` by the same rule, whatever their volume (#1158 E3: n8n's holds guest events). A good run removes what would pass the period before the next nightly one, which may be up to 26 hours away (`ALARM_BACKUP_HOURS`): with 14 every file older than 12 days and 22 hours, with `1` every file but the dump just written, a volume copy made minutes before included (#1322 E2). A failed run removes nothing, so after missed nights a file can outlive the period until the next good run; "Backup overdue" reports that. It is also the deadline for the copy a restore leaves behind (Restore below) |
| `BACKUP_DOCKER_NETWORK` | The stack's Compose network that holds `db`, for example `maex-voice-agent_backend`. Needed on the server: Postgres has no published port there and the host `db` only resolves inside that network |
| `BACKUP_PG_CLIENT` | `auto` (default), `local` or `docker`. `auto` takes the client from the `postgres:16.16-alpine` image (`BACKUP_PG_IMAGE`) when no `pg_dump` is on PATH, when `BACKUP_DOCKER_NETWORK` is set, or when the local client has another major version than the server |

```bash
bash scripts/backup.sh                              # scheduled dump, also `make backup`
bash scripts/backup.sh --label before_menu_import   # by hand, removed by the retention like any dump
bash scripts/restore.sh <file> --check              # rehearsal, the live database is not touched
bash scripts/restore.sh <file> --replace <database> # the real restore
```

**Backup:** `pg_dump` in custom format, encrypted with gpg (AES256, symmetric), written as `maex_<database>_<UTC time>[_label].dump.gpg`, readable only by its owner (mode 600; on Windows the folder decides). The dump is read back to its end with the same passphrase before it counts (gpg checks integrity, `pg_restore` unpacks every table); a failed run keeps no file, removes no older backup and exits 1. Every run writes its own temporary file and publishes it without replacing anything: of two backups started in the same second one succeeds and the other exits 1. Both scripts create the gpg home directory (the one `gpgconf --list-dirs homedir` names: `GNUPGHOME` or `~/.gnupg`; mode 700) themselves before gpg runs: gpg creates a missing one without a lock, and of two runs that start together on a fresh server one would die with "can't create directory ... File exists". Connection parameters of the URL (`sslmode`, `sslrootcert`, `sslcert`, `sslkey`, `sslcrl`, `connect_timeout`, `application_name`, `options`, `channel_binding`, `gssencmode`, `target_session_attrs`) are passed on to the client; any other parameter stops the script with exit 2 instead of being dropped, and certificate files need a local client because they do not exist in the client container. `--no-encrypt` writes a plain dump and is only for a database without customer data.

**Restore:** the dump always goes into a new database first. `--check` reports table count and schema revision and drops that database again. `--replace` renames the current database to `<name>_before_restore_<time>` and the restored one into its place, both renames in one transaction. Nothing is dropped: the way back is a rename, and the old database is removed by hand once the restored state is checked. That copy holds customer data and nothing expires it, so every later run of `restore.sh` names the copies that still exist. **Deadline:** drop it once the restored state is checked, and at the latest `BACKUP_KEEP_DAYS` days (default 14) after the restore, the period of a dump made that day; never later than the 30 days docs/03 allows for backups. The time in its name is the UTC time of the restore. With `api`, `dispatcher` and `voice` running it can be dropped, nothing connects to it; on the server, from the stack's folder: `docker compose exec db psql -U <POSTGRES_USER of .env> -d postgres -c 'drop database "<name>_before_restore_<time>"'`. The script does not drop it itself: a restore that turns out wrong a week later has no other way back than this copy. `--replace` wants the database name as a confirmation and refuses while sessions are connected, so stop `api`, `dispatcher` and `voice` first (`docker compose stop api dispatcher voice`), the three services that reach the database. The name is the same in every stack, so `--replace` also compares the tenants (their `customer_key`, or the id of an older row): a database that holds other tenants than the dump, or tables but no `tenants` table (the operator stack's), is refused with exit 1 and nothing changes (#1130 finding 21). An empty database or an empty `tenants` table (a fresh stack after a lost server) takes the dump; to overwrite another stack's data on purpose, rename its database aside by hand first. `--check` names the dump's tenants and refuses nothing. If the database is gone entirely, `--replace` creates it from the dump. If the swap itself reports an error, the script asks the server which names exist before it says anything: "nothing changed" only when the swap did not happen, a warning and exit 0 when it did, and "outcome unknown" with what to look for when the server cannot be asked. The restored schema is at the revision of the dump; if the code is newer, `bash scripts/migrate.sh` follows. Then, still before `api`, `dispatcher` and `voice` start, the erasure ledger is replayed so nothing erased after the dump comes back (docs/09 §1 U7 and §2 step 5, #1085): `docker compose run --rm --no-deps -T api python -m api.jobs.data_requests replay --since <UTC time of the dump> < ~/erasure_ledger.csv`; `--replace` prints this line with the time taken from the dump's file name. Call recordings made after the dump stay in the `recordings` volume without a row; the daily deletion job removes such a file once its own time is past `RETENTION_RECORDING_DAYS` (#693), so nothing is to be done by hand, but they are there until then. The dump is restored with its owners and grants (#984), and the settings of the database it replaces (`alter database ... set`) carry over to the restored one; a dump holds no settings of the database itself. Where the application has a role of its own (the user of `DATABASE_URL`, §3), the script gives that role its rights on the restored database before the swap, in `--check` as well. **A server without the roles of the dump** (a new server, a restore elsewhere): `pg_restore` stops at the first owner or grant it cannot set, nothing changes, and the message names both ways. Either create the roles first (`bash scripts/db_role.sh` for the application's, the owner is the `POSTGRES_USER` of the stack) and restore again, or add `--without-owners`: everything then belongs to the user who restores, the grants of the dump are left out, and the application's role still gets its rights where the server knows it. `--check` shows which case applies before a real run.

**Cron:** `deploy/backup.cron` runs the backup daily at 03:00 in every customer stack under `/srv/maex` (each folder with an `.env` and `scripts/backup.sh`, one after the other, so a stack made by `scripts/new_stack.py` needs no line of its own and a removed one leaves none, #888 D2) and appends to that stack's `backups/backup.log`. A good run writes `backup.done` into `audit_log`; the monitor pushes "Backup overdue" when none is newer than `ALARM_BACKUP_HOURS` (26, 0 switches it off), so a failed night and a cron line that never ran both count (T-8.3). A monitor on a stack that takes no backups (the workbench) reports it once a day in its log.

**Migrating the workbench (Ubuntu, WSL), as done on 06.11.2026 from 026 to 029:** in the main folder, one command at a time, each only after the one before succeeded:

```
cd ~/Maex-Voice-Agent
BACKUP_DOCKER_NETWORK=maex-voice-agent_backend BACKUP_PASSPHRASE_FILE=/home/maeximilion/.config/maex-voice-agent/backup.passphrase bash scripts/backup.sh --label before_migration_<NNN>
make migrate
docker compose restart api dispatcher
docker compose --profile voice restart voice
```

The last line only where the phone line runs (`voice` profile), and only after `make migrate`: `voice` has no reload and keeps the code it started with, and the conversation core in it writes what the new revision allows (#977, migration 045).

The passphrase file exists since 29.10.2026 (mode 600). Without `BACKUP_PASSPHRASE_FILE` the script writes nothing; without `BACKUP_DOCKER_NETWORK` its client container cannot resolve `db` (only the `backend` network holds the database). Both can stand in the workbench's `.env` instead, with full paths (`~` is not expanded there). `make migrate` mounts the main folder's code, so that folder has to be on the `main` that holds the migration; the restart lets `api` and the dispatcher load the new models. Check: `docker exec maex-voice-agent-db-1 psql -U maex -d maex_agent -tAc "select version_num from alembic_version"`.

**Rehearsed 04.10.2026** on a throwaway Postgres 16 with schema revision 005, the seed and the eval menu (17 tables): backup 2.7 s and 48 kB, then the menu deleted and a table dropped, `--check` 6.5 s, `--replace` 8.0 s, row counts of all 17 tables identical to the state before. The same once through a Docker network with the host name `db`, as on the server. **Rehearsed with separate roles 13.10.2026** on a throwaway Compose stack in the production layout (17 tables, the seed): an existing single-user volume moved over, a fresh volume set up role first, a migration down and up through `scripts/migrate.sh`, a backup, a changed row, `--replace`, and the operations view answering from the restored database as the application's role. Known limits: roles are not part of a dump, so a new server needs `scripts/db_role.sh` before a restore; without a local client on Linux, a database published on `127.0.0.1` only is not reachable from the client container (install a client or use the Compose network). The second storage is decided (Scaleway Object Storage, D3 of 07.10.2026) and is ordered together with the server.

**Rehearsed again 27.11.2026 on `main` at 2e70a456 (#73)**, from a Windows worktree with Git Bash (gpg 2.4) and Docker Desktop, on a throwaway Compose project `t93` in the production layout: `docker-compose.yml` plus `deploy/docker-compose.prod.yml` (no host port for `db`) and one local override that only swaps the `journald` log driver for `json-file` (Docker Desktop has none). `ENV=prod`, the application on its own role `maex_app` (`bash scripts/db_role.sh`), the owner `maex` in `OWNER_DATABASE_URL`, the client from the image through `BACKUP_DOCKER_NETWORK=t93_backend`. Test values only, no real data. State: schema 048 (`bash scripts/migrate.sh upgrade head`, 5.8 s), `python -m scripts.seed`, `python -m scripts.import_menu evals/menu`, then 20 calls each with a reservation made and confirmed through `/v1/tools/create_reservation` and `/v1/tools/confirm` (39 tables, 13 with rows, 239 rows). Compared per table: row count and an md5 over all rows (`string_agg(row::text order by row::text)`).

| Step | Command | Result |
|---|---|---|
| Backup | `bash scripts/backup.sh` (api and dispatcher stopped) | 13.3 s, 131 kB, 39 tables read back; the one row it adds afterwards, `backup.done` in `audit_log`, is not in the dump |
| Destroy | delete all `reservations` and `outbox`, drop `item_aliases`, every price set to 1 cent | |
| Rehearsal | `bash scripts/restore.sh <dump> --check` | 17.0 s, 39 of 39 tables, revision 048, `maex_agent` untouched |
| With the services running | `--replace maex_agent` | exit 1, "6 session(s) still connected", nothing changed, the scratch database dropped |
| Restore | `docker compose stop api dispatcher`, then `--replace maex_agent` | 18.4 s; all 39 tables identical to the state before the backup (count and md5); the old one kept as `maex_agent_before_restore_<time>` |
| The application after it | `docker compose start api dispatcher` | as `maex_app`: `search_menu` answers with the restored prices, 20 more reservations made and confirmed; no superuser, no `create` on the database |
| A new server | a second project `t93b` with only `db`: `--replace` first, then `db_role.sh`, then `--replace` | without the role: exit 1, "pg_restore failed; nothing changed" naming both ways; after `db_role.sh`: 34.3 s, all 39 tables identical, `maex_app` reads and writes |

Failure cases on the same stack, each followed by the same comparison (unchanged): a dump that is not there (exit 2, "no such file"), the dump cut to half (exit 1), four bytes overwritten in its middle (exit 1), a wrong passphrase (exit 1), `--replace` with another database's name (exit 2), a backup without a passphrase file (exit 2, nothing written). Not run here: `deploy/backup.cron` under a real cron (`api/tests/test_backup_cron.py` runs its line over a folder of stacks), and the restore of a dump made before the application's role existed or with `--without-owners` (both in `api/tests/test_scripts_backup.py`).

**Still open, each with its own issue:** the encrypted copy on the second storage and the passphrase mode at the server order (#321, Maxi decides); the rehearsal on the production server once it exists (T-8.6, #81). The replay of the erasure ledger after a restore is built (#1085) and tested against a real restore (`api/tests/test_scripts_backup.py`), not yet rehearsed on a stack.

---

## 5. Monitoring (Minimum)

- Uptime check of `/health` from another machine (built, T-9.4, #74): `scripts/uptime_check.py`, one pass a minute from cron (`deploy/uptime.cron`), standard library only, no account and no paid service. A URL is up on 200 with `{"status": "ok"}`; a database that does not answer makes `/health` answer 503 (#1130), which counts as down like a stopped API, so a push is read against `/health` and the cause in the API's log before anything is restarted (docs/09 runbook); after `UPTIME_FAILURES` (3) failed passes in a row one push "Server not answering" (priority 4), on the first good pass after it one "Server answering again" with the time it went down (priority 3). A failed push is tried again on the next pass, nothing else repeats; the state of each URL lives in `UPTIME_STATE_FILE`. Configuration in an env file the cron line names (mode 600): `UPTIME_URLS` (one `/health` per stack, comma-separated; Caddy passes `/health` on, `deploy/Caddyfile`), `UPTIME_PUSH_URL` (`https://` only, plain `http://` to localhost only, and a redirect is a failed push: the token goes with every push, #1158 E1), `UPTIME_PUSH_TOKEN` (a user that may write the topic, as `monitor` in `n8n/README.md`), `UPTIME_PUSH_TOPIC` (`ops`), `UPTIME_TIMEOUT_SECONDS` (10). Checked 24.11.2026 against the push server 2.37.2 in throwaway containers: three failed passes gave one push on `ops`, the fourth none, the first good pass one recovery push, a stopped push server exit 1 and the push on the next pass.
  - **Where it runs:** never on the server it checks, and its push server must not be there either: a server that is down cannot say so. Until the server exists the workbench can check its own API (`http://localhost:8000/health`, its own push server): that catches a stopped or hanging API, not the machine. For the server (#841, netcup): the workbench checks every stack's `https://agent.<domain>/health` and pushes to a push server off the server. Open for Maxi: which machine runs the check for the server (the workbench must then stay on), and which push server the operator's phone reads when the server is down (the workbench's own, reachable from the phone, or a public relay, which D13 rules out for team messages; the uptime push holds only a URL and a time). Cron is installed by hand on that machine, nothing installs it by itself.
  - Topic `ops`, the operator: the team cannot repair a server, and a call during an outage already ends at the team's phone (rule 5, docs/20 §5). A second env file with `UPTIME_PUSH_TOPIC=team` and its own state file would tell the team as well.
- Dispatcher heartbeat (repo audit of 13.12.2026, infra-1): the operator's alarms below run inside the dispatcher (`api/jobs/cold_path.py`), so a dispatcher that does not start (a push token its start refuses, `monitor.require_push_token`) or hangs cannot report its own silence, and the deletion job, the kitchen watchdog and the closing of left-open calls stop with it. Every monitor pass ends by writing its row in `job_heartbeats` (migration 049), in a transaction of its own after the pass is committed (#1273); `/health` answers 503 with the cause `schema_behind` in the API's log when that table or a column of it is missing, not `database_down`. Outside dev and test it answers 503 with the cause `dispatcher_silent` when that pass is older than `monitor.SILENT_SECONDS` (three passes, 15 minutes), counted from the API's start at the earliest: after `up`, also of a stack that was stopped for days, the dispatcher has 15 minutes for its first pass before anything alarms. The uptime check then pushes "Server not answering" like for a dead database; the API's log tells them apart (docs/09 runbook). The API container's healthcheck turns unhealthy then too, which restarts nothing.
- Heartbeat of the voice layer (built, T-8.3): with `VOICE_URL` set (`http://voice:8001` on a stack with the profile `voice`) the monitor asks `/asterisk/seen`. No answer is "Voice layer not answering"; over 120 s without Asterisk's healthcheck, which reports only while it is registered, is "Asterisk not registered". At most one push an hour each. A restart of `voice` that falls on a pass reads as down
- Print bridge heartbeat (built, T-8.3): the poll writes `bridge_heartbeats`; silent for `ALARM_BRIDGE_SILENT_MINUTES` (5) while pickup or delivery is open pushes "Print bridge silent", at most once an hour, and shows a banner on the tablet. A tenant other than `KITCHEN_BRIDGE_TENANT_ID` has no bridge and no alarm
- Outbox: Ereignisse mit Status `failed` → Alarm (built, T-8.3)
- Kosten je Tag über Schwelle → Alarm (built, T-8.3: `ALARM_COST_PER_DAY_CENTS`, 300 unless set)
- Calls ending with an error, from `ALARM_ERROR_CALLS_PER_HOUR` (3) within an hour → alarm (built, T-8.3)
- The last `ALARM_NO_AUDIO_CALLS` (3) calls all without any audio of the caller (`calls.line_note`), the newest in the last hour: "No audio from callers", at most once a clock hour; 0 switches it off (#651). One such call is a muted telephone, a row of them one-way audio on our side (docs/20 §5)
- Call recordings the deletion job could not take, a day past `RETENTION_RECORDING_DAYS` or two of its passes after a withdrawal: "Recordings not deleted", once a day (#252, audit of 02.11.2026). The volume `recordings` shares the host's disk with the database and has no cap; below `RECORDING_MIN_FREE_MB` (2048) free on it a yes records nothing and the call goes on (docs/20 §4)
- A step of the deletion job (`api/jobs/retention.py`) that failed in the last 24 hours, read from its `retention.step_failed` rows in the audit log: "Retention step failed" with the step names, once a day (repo audit of 13.12.2026)
- Day report on the previous business day from `MONITOR_REPORT_HOUR` (8): calls by outcome, cost, orders, reservations; also on a day without a call (built, T-8.3)
- Log-Rotation, 14 Tage lokal

The built alarms come from `api/jobs/monitor.py` in the dispatcher and go straight to the push server, topic `ops`, which only the operator reads; the user `monitor` writes it with `MONITOR_PUSH_TOKEN` (setup: `n8n/README.md`, "Setting up the push server"); outside dev and test the dispatcher does not start without it or with an empty `MONITOR_PUSH_URL` (`monitor.require_push_token`, #861, #880). They do not go through n8n, so n8n down is reported (Maxi, 29.10.2026). The dispatcher runs on the same machine, so the API or the server down is the uptime check's part (first item).

---

## 6. CI

`.github/workflows/ci.yml` runs on every pull request and every push to `main`; a new push to the same pull request cancels the old run. Since #609 (09.11.2026) the work is split over parallel jobs, because one `test` job had grown to a median of 572 s, 500 s of it `pytest -n auto` on the runner's four cores (8,465 tests):

- `checks`: the status sync and env file guards, `ruff check`, `ruff format --check`, `mypy`, the latency tests serially, the speech kit tests with numpy and the upload sanitiser's tests with Pillow and pypdfium2 from `deploy/sanitiser/requirements.txt` (#572).
- `pytest`: the suite without the latency tests in three shards (matrix `shard`; one more entry is one more shard). `PYTEST_SHARD=i/n` keeps the tests whose id hashes to shard `i` (`api/tests/conftest.py`, checked by `api/tests/test_ci_shards.py`), so the shards together run every test once. Its Postgres runs without durability (`fsync`, `synchronous_commit`, `full_page_writes` off), since every database there is a throwaway copy: the suite on four cores fell from 505 s to 220 s locally (Docker Desktop), one shard takes about 90 s there. On the runner it saves much less: the three shards' pytest steps took 474 s together against 500 s for the old single step.
- `test`: the required check; green only when `changes`, `checks` and every shard passed. It runs with `always()`, because a job skipped after a failed or cancelled need would count as passed.
- Measured on the first run (PR #611, head `035d763`): 208 s from the first job's start to the last job's end, against a median of 572 s over the 12 green runs before. The shards took 165 to 203 s each and are the critical path, `voice-image` 135 s, `checks` 91 s, `docker-smoke` 34 s. One more shard is the next lever if the suite grows.
- `changes`: the files of the pull request (its merge commit against the first parent, `scripts/ci_changes.py`). When all of them lie in `docs/`, `.claude/`, `scripts/` or are Markdown at the top level, `docker-smoke` and `voice-image` are skipped: they build `./api` only. `scripts/sanitiser_image_check.sh` counts as inside, since `docker-smoke` runs it. A skipped job counts as passed for a required check, and `merge_gate.sh` accepts it. The tests are never skipped by path: they read the docs, `CLAUDE.md`, the README, the hooks and commands (34 test files) and the scripts, and of the last 80 merged pull requests 70 touched `api/`.

Each test gets a copy of a template database migrated once per worker (`migrated_template_url`) instead of running Alembic per test; locally the suite fell from 8:40 to 3:01 min with that, with 4 workers to 1:22 min (03.10.2026). Since 13.11.2026 each worker keeps one such copy and empties it after every test (`evals/scratch_db.empty_scratch_db`) instead of dropping it and copying the template again: the copy and the drop took about half of a database test's time under CI settings and about 90 % with durability on. The full suite fell locally from 352 to 169 s (8 workers, durability on), one CI-like shard from 69 to 60 s. A digest over the catalog decides the reuse: a test that leaves anything but rows behind (a table, a grant, a setting, a changed `alembic_version`) gets its database dropped and the next test a new copy. The reset turns off foreign key checks for its deletes and needs a superuser for that; with an owner that is none, every reset falls back to the copy, correct but as slow as before. The latency tests (budget < 300 ms, CLAUDE.md §7) carry `@pytest.mark.latency` and do not run in parallel: under `-n auto` the workers compete for CPU and Postgres, and p95 measured the load instead of the code (302 to 306 ms on `main` and two PRs, about 150 ms serially). They run in `checks` against a Postgres that keeps its durability, as production does. `p95_ms` with a real clock aborts in a test without the marker, so no new latency test slips into the parallel run; under an xdist worker a latency test is skipped (`pytest -n 4` shows them as skipped locally). The eval suite `evals/cases/` runs in CI on the stand-in model (`api/tests/test_evals_runner.py`, `docs/08_EVALS.md`); a run against a real model costs tokens and stays local, before the merge.

Next to these jobs (reviewed 12.10.2026, no workflow does the work of another): `docker-smoke` builds the API image and checks health (against a Postgres next to it, since `/health` reads the database, #1130) and token auth in the running container, then builds the sanitiser image (`deploy/sanitiser`) and runs `scripts/sanitiser_image_check.sh` on it: sealed as Compose seals it, it outlives every signal a child sends it (#1322 V1) and turns a JPEG and a PDF into pages, which needs Landlock under Docker (#572); `voice-image` builds the image of `voice` (target `voice`, the speech engines' hashed packages) and runs `api/tests/test_telephony_engine_loading.py` in it, without a network: an engine without its model files is refused (not a required check); `asterisk-image` builds the own Asterisk image (`deploy/asterisk/image/`, #775) and runs `scripts/asterisk_image_check.sh` on it: it boots, its modules run, and it lives through failed media connections to `voice` (Asterisk issue #2121), started through its entrypoint with the service's command and rights, only when the second output of `changes` says a file reaches it (the recipe, `deploy/asterisk/conf/`, the check or `ci.yml`; the check's copy of the service's command and rights is held equal to `docker-compose.yml` by `api/tests/test_asterisk_image_check.py`), as the compile takes minutes (not a required check); `dependency-review` fails a pull request that adds a dependency with a known high or critical vulnerability; `pr-title` holds the title to Conventional Commits and, in the same required check `title`, fails a pull request whose commits or description carry a co-author trailer or a "Generated with" badge at a line start (`scripts/attribution_check.py`, #609; the label `attribution-approved` lets credit through that Maxi asked for); `printbridge` builds the print bridge program on a Windows runner, runs it and its install script there and keeps the package for 90 days (by hand, and on a change to `printbridge/**`, not a required check); CodeQL runs as GitHub's default setup (Python, JavaScript, Actions); `project-maintenance` maintains the board once a day (`docs/16_GITHUB_PROJECT.md`). Lint covers `api scripts evals printbridge sim db`, the same list in `make lint`. `mypy` runs right after the two ruff steps in `checks` and in `make lint`, non-strict, over the same folders; its paths and settings are in `pyproject.toml` under `[tool.mypy]`. Actions are pinned to a commit SHA with the version as a comment; Dependabot moves both. The `checks` and `pytest` jobs stop after 15 minutes. Both install `api/requirements.txt` with `pip install --require-hashes`, the same compiled lock file the image build uses (`make lock` regenerates it from `api/requirements.in`), so the tests and the image run the same package versions; the lock is compiled for Linux and Python 3.12, which is what the runner and the image are.

**Required checks on `main`** live in the repository settings, not in a workflow: `.github/rulesets/main.json` is the ruleset as it should be (pull request required, merge commits only, no force push, no deletion, and the checks `test`, `docker-smoke`, `title`, `dependency-review` green on a head commit that contains the current `main`; the last two since 21.10.2026, PR #353, so a PR that `main` moved past after its checks cannot merge without new ones). Without it a red pull request can be merged, and hard rule 4 holds by habit only. Apply it from the repository folder, on a checkout that has the file. `gh` fills `{owner}` and `{repo}` from the checkout itself; the number is the ruleset's id, which the first command prints:

```bash
gh api "repos/{owner}/{repo}/rulesets" --jq '.[] | "\(.id) \(.name) \(.enforcement)"'
gh api -X PUT "repos/{owner}/{repo}/rulesets/24583491" --input .github/rulesets/main.json
```

**Applied 13.10.2026:** the active ruleset on `main` (id 24583491) carries these rules; `gh api "repos/{owner}/{repo}/rules/branches/main"` lists the pull request rule, no deletion, no force push and the four required checks. Its name on GitHub is still `t-4.6-probebo`: the second command above is refused with "Name must be unique" as long as the disabled ruleset `Main` (id 23989916) exists, because GitHub compares the names without case. The rules were sent with the existing name instead. To send the file as it is, rename or delete the disabled ruleset first.

A job renamed in `ci.yml` has to be renamed there too, otherwise the old name never reports and every pull request waits.

### CodeQL and dependency updates

GitHub's default setup scans pushes to `main`, the weekly schedule and pull requests, but
not pull requests that Dependabot opens
([upstream explanation](https://github.com/github/codeql-action/issues/2858)) and not pull
requests from forks ([setup types](https://docs.github.com/en/code-security/concepts/code-scanning/setup-types));
their `CodeQL` result is neutral with "configurations not found". Decided 19.10.2026
(Maxi): the default setup stays, and both gaps are accepted:

- **Dependabot:** `pip` and `docker-compose` updates change version pins, `docker` updates
  a base image, `github-actions` updates a pinned action in a workflow. `dependency-review`
  only rejects new versions with known high or critical vulnerabilities; it does not
  analyze a changed workflow. What covers the rest: the dependency qualification and the
  review of every Dependabot pull request (`docs/21_REVIEW_AUTOMATION.md` "Dependency
  qualification", enforced by the merge gate), and CodeQL on `main` after the merge, which
  flags the changed workflow there.
- **Postgres is one exact minor (#888 D3, 22.11.2026):** `postgres:16.16-alpine`, never the
  moving `16-alpine`, so a new minor arrives as a Dependabot pull request instead of with any
  `docker compose pull`. Dependabot bumps the compose files only (majors stay ignored); the CI
  services, the backup client's default in `scripts/lib_pg.sh` and this file follow by hand, and
  `api/tests/test_image_pins.py` fails on that pull request until they do.
- **Forks:** the repository is public; every outside pull request is treated as untrusted and
  read by a person before a merge; CodeQL on `main` scans it after the merge.

An explicit `codeql.yml` workflow that closed both gaps was built and removed again (PR
#333 and PR #335): it meant a workflow file to maintain, merge commits instead of squash
for every Dependabot pull request, and new languages added by hand.

---

## 7. Umgebungen

| | dev | prod |
|---|---|---|
| `ENV` | `dev` | `prod` |
| Sim-Konsole in der GUI | an | aus |
| `--reload` | an | aus |
| Test-Mandant | ja | ja, für Rauchtests nach Deploy |
| Telephone access | test number via the pilot's router (docs/20 §3) | real number |
| Löschjob | an (since T-11.2: the test calls of the workbench carry real caller numbers too) | an |

---

## 8. Several customers (D32, #568)

**Decided 09.11.2026 (Maxi): one Docker stack and one database per customer.** One Caddy on the
host terminates TLS for every customer's host name and forwards to that customer's stack; each
stack keeps its own `db`, `api`, `dispatcher`, `voice`, `asterisk`, `n8n` and `push`, its own
`.env` with its own tokens, and its own Compose project name. The schema keeps `tenant_id` on

**Go-live per customer:** the repeatable checklist (technical part, staged switch-on, rollback, sign-off) is `docs/vorlagen/go_live_checklist.md` (#575).
every table, so a later move to one shared stack stays possible.

### Why: the code serves one tenant per stack (checked 09.11.2026)

| Place | How the tenant is chosen today |
|---|---|
| GUI, every route | `_tenant()` in `api/gui/router.py`: the oldest tenant by `created_at` |
| Voice, every call | `api/telephony/app.py`: `tenant_named(TENANT_NAME)` once at startup, one handler per tenant; the Asterisk dialplan sends any dialed number to the same context |
| Print bridge, kitchen API | one `KITCHEN_BRIDGE_TOKEN`, bound to `KITCHEN_BRIDGE_TENANT_ID` |
| n8n | one `N8N_WEBHOOK_URL`; the workflow export has no tenant handling |
| Scripts (`seed`, `import_menu`, `seed_zones`, `price_check`, `data_requests`) | by tenant name, which is not unique (`tenants.name`) |
| Tokens (`AGENT_API_TOKEN`, `GUI_PROXY_SECRET`, `VOICE_MEDIA_TOKEN`, `MONITOR_PUSH_TOKEN`) | one per stack |
| Uniques | `orders.idempotency_key` and `reservations.idempotency_key` are unique across all tenants |

Jobs (`monitor`, `daily_report`, `retention`, `holidays`, the closing of calls left open) and the outbox dispatcher already loop
over all tenants, and the agent tools take `tenant_id` from the call state, not from the model.

### Numbers

| | One stack per customer | All customers in one stack |
|---|---|---|
| App changes before customer 2 | none (deploy tooling only) | every row of the table above that picks one tenant |
| Memory per customer | about 0.9 GB with three calls running, measured by the load test of 22.11.2026 (#841, below): n8n 0.54, db 0.10, voice 0.08, api 0.08, dispatcher 0.08, push and Asterisk 0.02 each; the host adds about 1.4 GB for all of them (Docker, journald, page cache) | shared, a few hundred MB per customer |
| Server cost per customer | about 4 EUR a month (VPS of D3: 8 GB, about 17 EUR, 4 stacks measured by #841, 6 assumed before) | below 1 EUR |
| Speech, model and line | 45 to 85 EUR a month (docs/20 §9), the same either way | same |
| Blast radius of a bug or a bad migration | one customer | every customer; a missing `tenant_id` filter shows one customer's data to another |
| Backup, restore, offboarding (#576) | per stack: one dump, one volume to delete | one customer out of a shared dump, delete by `tenant_id` across all tables |
| Upgrades | N stacks, each migrated in turn (needs a loop script) | one |

The server difference is a few euros a month per customer against a per-customer line of 45 to 85
EUR; isolation and the unchanged code decide it.

### What this means for the other issues of #567

- #573 provisioning creates a stack (folder, `.env` with fresh tokens, Compose project, Caddy
  site, database seed) plus the tenant row inside it, not a second tenant in a shared database.
  The database part is built (09.11.2026): in the new stack's api container after its migrations,
  `python -m api.jobs.provision create <customer.json> --dry-run`, then without `--dry-run`,
  writes the tenant with its key, `service_config` in `shadow`, the weekly hours, the seats and the
  first setup link in one transaction, from a customer file shaped like
  `deploy/customer.example.json` (kept with the stack on the server, never in the repository). The
  same file again changes nothing; a database that holds another tenant refuses, so a command run
  in the wrong stack writes nothing. The team number must be `TEAM_PHONE` or on
  `TRANSFER_TARGETS`, written in E.164 (#861). Menu and delivery zones keep their importers (docs/14,
  `scripts/seed_zones.py`); `python -m api.jobs.provision check` lists what is still missing.
  **The stack around it is built too (#573, second part):** on the host, as the deploy user,
  `python3 scripts/new_stack.py <customer.json> --domain <domain> [--root /srv/maex] [--dry-run]`
  clones the checkout to `<root>/<key>`, writes its `.env` (mode 600) from `.env.example` with a
  fresh `secrets.token_hex(32)` for every secret, none alike, the database role's own password,
  `ENV=prod`, the names `agent.`, `n8n.` and `push.<domain>`, the Compose project `maex-<key>` and
  the customer layout (`deploy/docker-compose.customer.yml`: no Caddy of the stack's own, `api` on an
  internal `ops` network for the dashboard of #571). Then it starts the database, runs
  `db_role.sh`, the migrations and `api.jobs.provision create` with the customer file, writes
  `KITCHEN_BRIDGE_TENANT_ID` from its report, starts the stack, renders `deploy/Caddyfile` for this
  stack into `<root>/caddy/sites/<key>.caddy` (mode 640: its host names, its containers
  `maex-<key>-api-1` and so on, its proxy secret and editor access written in), checks every site
  file against every other (each proxies only to its own stack, no secret or host name twice, the
  check of docs/23 §8; `--check-sites` runs it alone) and lets the shared Caddy (`deploy/caddy`,
  project `maex-caddy`, the only one publishing 80 and 443) join the stack's `edge` network and
  reload. Joining a new network recreates the shared Caddy, so every customer's site is
  away for a second or two: add a customer outside service hours. A `team_phone` in the customer file must be E.164 there, since it becomes `TEAM_PHONE` as written; anything else is refused before the first step. The setup link of the first login is printed once. An existing `.env` is never
  rewritten, so a rerun keeps every token and only renders the site file again, for example after
  `N8N_EDITOR_AUTH_USER` and `_HASH` were set (both empty: the editor answers 401). The push server gets its five users (#595): `team`, `owner` and `ops`, whose passwords are printed once and kept only as bcrypt hashes in `NTFY_AUTH_USERS` (hashed inside the stack's own pinned `push` image, the passwords over stdin), and `n8n` and `monitor` with fresh `tk_` tokens in `NTFY_AUTH_TOKENS`, the monitor's also as `MONITOR_PUSH_TOKEN`. The n8n token still goes into n8n's credential by hand (n8n/README.md). To issue new push passwords, empty `NTFY_AUTH_USERS` and run the script again. The nightly backup (§4) gets a passphrase of its own per stack (#1130 finding 20): `<root>/<key>/backup.passphrase` (mode 600, ignored by git), named as `BACKUP_PASSPHRASE_FILE` in the `.env`; the script names the file and never prints the passphrase. Keep a copy in the password manager with the `.env`, since a lost server takes the file along and the off-site copies open only with it. A rerun adds the line to an older stack's `.env` and never overwrites a passphrase file already there. Every command the script runs goes without the caller's `COMPOSE_*` variables (#1130 finding 22): an exported `COMPOSE_PROJECT_NAME` or `COMPOSE_FILE` would beat the stack's `.env` and act on another customer's stack. Still by hand: the voice profile and the trunk.
  **Self-test (#574):** once the menu (and the zones, for delivery) are in, in the stack's folder
  `docker compose exec api python -m sim.selftest`, or `new_stack.py ... --selftest` on a rerun,
  which waits for the API's health first (without the flag the script prints the command). One
  line per check, and the run stops at the first that fails: `health` (`/health` of the running
  API, `--health-url` for another address; a 503 names no cause, so the database check goes on to name
  it, and with a good database the run stops here and points at the API's log), `database` (reachable and at the head migration of
  the checkout), `configuration` (tenant, `service_config`, opening hours; what `provision check`
  still lists follows as `note` lines), `menu` (active dishes and categories, and how many dishes
  have no allergen information, which is allowed: with `ALLERGEN_ANSWERS` on the agent then says it has none, off, the default, it names no allergen at all and an allergy is a kitchen note),
  `reservation` and, only with `--print-slip`, `print`. The last line is `connected` or
  `not connected: <check>`; exit code 0, else 3 health, 4 database, 5 configuration, 6 menu,
  7 reservation, 8 print (2 a wrong call).
  The reservation is a simulated call through the agent with the scripted stand-in model
  (`sim/`): a table for two at the first free time from today on, a draft before the yes,
  `confirm` as the only step to a booking, and then the tablet's day list and the change token
  its event stream polls must show it. It is a test call (`calls.is_test` and
  `reservations.is_test`, migration 039, Maxi 15.11.2026): `confirm` writes no outbox event and
  no customer contact for it, so n8n and the push server get nothing and nobody is called, and
  the figures, the call log, the day report and the hours change cards leave it out. The call
  carries its own `call_id` like any call and runs in one database transaction; a second
  connection checks during the call that nothing is visible outside it. A call that fails a
  check is rolled back and keeps no row. One that passes is committed: when its table is on
  today's business day, the tablet shows it as a card marked TEST ("Test der Einrichtung, kein
  Gast") for `--card-seconds` (60 by default, 0 for none), then the self-test deletes the call,
  the table and their audit rows and checks that nothing is left. A run that was stopped with
  Ctrl-C removes its card too; one that was killed leaves it until the next run, which deletes
  it first. A table on a later day (no free table today) shows on no tablet now and is removed at
  once. For about a second the test holds the day lock of the chosen day and a share lock on
  `service_config`, and while the card shows its two seats count as booked, so run it outside
  service hours where possible.
  `--print-slip [--slip-wait 30]` sends one slip marked SELBSTTEST ("Testbon - nicht kochen")
  through the print bridge, so it comes out of the kitchen printer: off by default, tell the
  kitchen first. It is a kitchen event without an order or a call, which never goes to n8n; the
  test waits for the bridge's answer and then removes its row. A slip the bridge claimed and did
  not answer stays (it may still print); one it never claimed is removed.
- #570 logins are per stack; the GUI's tenant choice may stay as it is.
- #571 operator dashboard reads several stacks over an ops API per stack on an internal `ops`
  network (docs/23 §8). Its own settings, in the operator stack's `.env`: `DATABASE_URL` (handed to the dashboard as `OPERATOR_DATABASE_URL`), `OPERATOR_PROXY_SECRET`, and
  `OPERATOR_ORIGIN`, the address the operator's browser uses (`https://ops.<domain>`, no path).
  Passkeys are bound to it: the dashboard refuses to start without it outside dev and test, and a
  later change of the host name makes every registered passkey useless (TOTP and the recovery
  codes still open the sign-in, but a change of the factors then needs a passkey step-up, D37, so
  every account needs `python -m api.dashboard.cli reset <name>` before its passkeys are
  registered again). `OPERATOR_PUSH_URL` (by
  default the operator stack's own push server, `http://maex-ops-push-1/`) and
  `OPERATOR_PUSH_TOKEN` (the token of its user `dashboard`) are where the push on a changed
  sign-in factor goes, topic `ops`; the request queues it in the operator database and the
  dashboard sends it, retried until the server takes it. Outside dev and test the dashboard
  refuses to start without both (docs/23 §5, #827 F3).
  `OPERATOR_METRICS_DIR` names the folder with the recorded eval and measurement results
  (`docs/metrics/` of a checkout) that the dev tools show; the image holds none, so the
  operator stack mounts it read-only, and without it the page says that the files are missing.
  `OPERATOR_INTAKE_DIR` is the folder of menu uploads (#572), `/intakes` in the operator stack:
  its volume `intakes`, shared with the service `sanitiser` and nothing else.
  The review of an intake needs migration `op009_intake_draft`: `bash scripts/migrate.sh --operator`, as for every dashboard migration. Extraction runs on the workbench only (#572 PR 4): save the sanitised pages from the review, start a llama-server with a vision model and its projector (`--mmproj`), run `python -m scripts.menu_extract page-01.png ... --out <folder>` (`MENU_VISION_BASE_URL`, `MENU_VISION_MODEL`, `MENU_VISION_API_KEY`), then paste the written CSV files into the review's "Load the extraction's rows" form.
  **The operator stack (#571, plan number 11, 17.11.2026):** `deploy/docker-compose.operator.yml`,
  Compose project `maex-ops`, run from a checkout of its own in `<root>/ops`: the dashboard
  (the API's image, `uvicorn api.dashboard.app:app` on port 8002, `ENV=prod`, not root, read-only,
  no capability, `api/`, `db/` and `docs/metrics/` mounted read-only) and a `postgres:16.16-alpine`
  of its own, and its own push server `push` (`binwiederhier/ntfy`, the image and closed start
  of a customer's, #827 F3), and the sanitiser of menu uploads `sanitiser` (#572, docs/23 §9: its own
  image from `deploy/sanitiser`, `network_mode: none`, read-only, user 10001, no capability, 1280 MB,
  16 pids, only the volume `intakes`, whose top folder `intakes-chown` gives to user 10001 at each
  start; it re-encodes each upload in a child process with its own limits that Landlock keeps off
  every file system). Both networks are internal and nothing publishes a port: `backend`
  holds the database and the dashboard, `edge` the dashboard, the push server and, once its site
  is installed, the shared Caddy. Its `.env` (mode 600, `.env.example` names each line): `POSTGRES_USER`,
  `POSTGRES_PASSWORD`, `POSTGRES_DB` (for example `maex_operator`), `DATABASE_URL` (the
  dashboard's own role, for example `maex_ops`) and `OWNER_DATABASE_URL` (the owner, as in §3),
  `BACKUP_DOCKER_NETWORK=maex-ops_backend` and `BACKUP_PASSPHRASE_FILE` (§4),
  `OPERATOR_PROXY_SECRET` and `OPERATOR_ORIGIN`, the push server's `NTFY_BASE_URL` (a host of
  its own, for example `https://push.ops.<domain>`), `NTFY_AUTH_USERS` (the users `dashboard`
  and `ops`, each with a bcrypt hash from `ntfy user hash`) and `OPERATOR_PUSH_TOKEN`
  (the push server takes the token of `dashboard` from it, `dashboard:<token>:dashboard`, so
  the two cannot differ; an `NTFY_AUTH_TOKENS` line left from before is ignored, #861), and
  `COMPOSE_FILE=deploy/docker-compose.operator.yml:networks.json`. The dashboard connects as its
  own role and, outside dev and test, refuses to start as a superuser; the owner migrates, dumps and
  restores, and never reaches the dashboard's container (#827 F5). Setting it up, in `<root>/ops`:
  `echo '{}' > networks.json` once, then `docker compose up -d --wait db`, `bash scripts/db_role.sh`,
  `bash scripts/migrate.sh --operator`, `docker compose up -d --build` and the first account with
  `docker compose exec dashboard python -m api.dashboard.cli add <name>`. From then on
  `scripts/new_stack.py` rewrites `networks.json` from the site files (the dashboard on every
  customer's `ops` network, on no other of theirs), recreates the dashboard and registers each
  new customer with `customer-add`, the stack's `OPS_TOKEN` on standard input; without
  `<root>/ops/.env` it prints that command instead. The operator's phone subscribes to the topic
  `ops` at `NTFY_BASE_URL` with the user `ops`; `dashboard` may only publish there, `ops` only
  read, and nobody else either (shown on a real ntfy 2.37.2, 17.11.2026).
  The dashboard and its database may each take at most 512 MiB and one CPU, the push server
  128 MiB and half a CPU, the sanitiser 1280 MiB (one child of 1 GiB address space at a time)
  and one CPU, so the operator side never takes
  memory from a stack's call path (#827 F7). Its database is dumped every night at 03:15 by the
  second line of `deploy/backup.cron`, run in `<root>/ops`; a dump there writes no `backup.done`
  (the operator database has no tenants and no backup alarm) and says so in the log (#827 F9).
  **ops.<domain> stays closed until the security audit of docs/23 §11 found no open P1.** Without
  a site file the shared Caddy has no site for that name, gets no certificate and answers
  nothing. After the audit `python3 scripts/new_stack.py --ops-site [--root /srv/maex]` renders
  `deploy/caddy/ops.caddy` with the hosts of `OPERATOR_ORIGIN` and `NTFY_BASE_URL` (the push
  server's site, which gets no proxy secret) and `OPERATOR_PROXY_SECRET` into
  `<root>/caddy/operator/ops.caddy` (mode 640; refused when the secret is short, odd or a
  customer's, or when the push server has no https host of its own), joins the shared Caddy to `maex-ops_edge` and reloads it, and takes the file out
  again when Caddy refuses it. From then on every customer's run and `--check-sites` also refuse a
  customer site with the proxy secret or a host name of `ops.caddy`: that stack's `api` shares an
  `ops` network with the dashboard and would pass its proxy check. The site sends HSTS, `nosniff`, `no-referrer`, the CSP without
  inline code and `frame-ancestors 'none'`, limits a body to 256 kB except the upload of a menu
  file (20 MiB on that one path, #572), proxies to the dashboard
  alone with the proxy secret and serves no file of its own. Caddy drops an `X-Forwarded-For`
  a client sent (no `trusted_proxies`); the dashboard reads that header only next to the secret,
  and Uvicorn reads none (`--no-proxy-headers`). The shared Caddy gives a client ten seconds for
  its request headers and closes idle connections after two minutes; its admin endpoint stays on
  the container's own loopback. Tested on 17.11.2026 with throwaway values and the host name
  `ops.localhost` (Caddy's own local certificate, no request to a real certificate authority):
  the sign-in page answers 200 with every header above, a page behind the session 303 to the
  sign-in, `/docs` and `/openapi.json` 404, plain HTTP 308, a 300 kB post 413, another host name
  and the admin port from another container nothing, the dashboard past Caddy 403 with or without
  a guessed secret, and a forged `X-Forwarded-For: 6.6.6.6` left the client's real address in the
  dashboard's counter. With the operator folder empty, `ops.localhost` answered nothing.
- **IPv6 in front of the shared Caddy (#888 D1, 22.11.2026).** A netcup VPS has IPv6, and once the
  host names get AAAA records, Docker's proxy would take every IPv6 client's connection to a
  network without IPv6 and hand it to Caddy from the network's gateway: every IPv6 client then
  counts as one address, an attacker on IPv6 uses up the passkey challenge cap of the operator
  login (429) and raises the waits of every IPv6 tablet (docs/23 §5 and §6). So the shared Caddy's
  network `public` has IPv6 of its own (`enable_ipv6` in `deploy/caddy/docker-compose.yml`; Docker
  Engine 27 or later gives it a ULA prefix without a subnet set, checked on the workbench's Docker
  29.9), and the host's ip6tables rules map a client to Caddy with its own address. Needed on the
  server: Docker Engine 27 or later, and no `"ip6tables": false` in `/etc/docker/daemon.json`.
  That file is `deploy/docker-daemon.json` (`install -m 644 deploy/docker-daemon.json
  /etc/docker/daemon.json`, then `systemctl restart docker`, before the first stack): every stack
  makes about five networks, and Docker's default address pools are used up after about six
  stacks ("all predefined address pools have been fully subnetted", found by the load test of
  #841 at the seventh); the file gives /24 networks from 10.200.0.0/16 and /64 from a ULA prefix
  of its own instead, room for about 50 stacks.
  Every run of `scripts/new_stack.py` (a customer's and `--ops-site`) asks the running network
  after the shared Caddy is up (`docker network inspect -f '{{.EnableIPv6}}' maex-caddy_public`)
  and refuses to load the site when it has no IPv6, as a network made before this setting keeps
  the old one: stop the shared Caddy (`docker compose -p maex-caddy ... down`, every site is offline until
  the next step), which removes the network, and run the script again. **AAAA records only after that**, and then once checked on
  the real host: sign in to `ops.<domain>` from an IPv6 client, and the audit row
  `operator.signed_in` names the client's own IPv6 address, not an address of the `public`
  network. Until that check passed, the host names get A records only.
- **The ops API answers over `ops` only (#888 C4, 22.11.2026).** The customer layout gives the
  stack's `api` the alias `ops-api` on its `ops` network and sets `OPS_NETWORK_HOST=ops-api`; a
  request to `/v1/ops` whose connection did not arrive at that address (so over `backend` or
  `edge`, from the dispatcher, `voice`, n8n, the push server or Caddy) gets the 404 of a path that
  does not exist, before the token is looked at (`api/ops/network.py`). Docker resolves the alias
  on `ops` alone; tried on the workbench with two internal networks: over `edge` the connection
  arrived at another address than the alias, and a container on `edge` could not resolve it.
- #576 offboarding is export, then removal of the stack and its volumes. **Built (#576):** see
  "Offboarding" below.

### Offboarding a customer (#576)

The counterpart of `new_stack.py`, on the host as the deploy user. A customer is a whole stack, so
its data goes with the stack; nothing is deleted row by row, and no other stack is touched.

1. **Stop new business first:** call mode `paused` or the trunk off, so no call lands between the
   export and the removal (the removal stops the stack anyway and exports once more).
2. **Export:** `python3 scripts/remove_stack.py <key> --export [--root /srv/maex]` runs
   `python -m api.jobs.offboarding export /export --key <key>` in the stack's `api` image, as the
   deploy user, with `<root>/offboarding/<key>/` (mode 700, outside the stack) mounted. In one
   `REPEATABLE READ, READ ONLY` transaction it writes `menu_items.csv`, `item_options.csv`,
   `item_allergens.csv` and `item_aliases.csv` in the import format of docs/14 (they go back in
   through `scripts/import_menu.py` as they came out; two checkers of one dish's allergens become
   `A / B`, the format holds one), `orders.csv`, `order_items.csv` and `reservations.csv` (amounts
   in integer cents, times in the tenant's zone with its abbreviation, `CET` or `CEST`; a guest text
   that a spreadsheet would run as a formula starts with `'`), every file mode 600, and last
   `manifest.json` with the key, the time, the schema revision, rows and SHA-256 per file and the
   number of other tenants in the database. A rerun writes the same files; when nothing changed the
   manifest stays as it was. The files hold what the database still holds: guest names and numbers
   only within their period (docs/03 "Löschkonzept").
3. **Check:** `python3 scripts/remove_stack.py <key>` (the default; `--dry-run` says it out loud)
   changes nothing. It checks the export and lists exactly what would go: the containers, volumes,
   networks and images Docker holds under the label of the Compose project `maex-<key>`, the site
   file, the stack folder and the number of backups in it. Exit 1 when the removal would be
   refused.
4. **Remove:** `python3 scripts/remove_stack.py <key> --confirm <key>`, the key typed twice. Refused,
   with nothing changed, without a whole export (manifest of this key that lists all seven files,
   each with its checksum), when the database held another tenant at the export, when the stack's
   `.env` names another project, or when `BACKUP_DIR` lies outside the stack folder (dump names do
   not say which stack they belong to). Then, under the lock of `new_stack.py`, every Compose call
   with `-p maex-<key>` and without the caller's `COMPOSE_*` variables (an exported
   `COMPOSE_PROJECT_NAME` would beat the stack's `.env`): `docker compose --profile '*' stop` and
   the export once more, both only while the database volume `maex-<key>_pgdata` is there (a rerun
   after `down` would start an empty database), the site file out of `<root>/caddy/sites` and both
   networks files written from the site files as `new_stack.py` writes them (the shared Caddy keeps
   the operator stack's `edge`), the shared Caddy reloaded without the stack's `edge` network (it is
   recreated, so every site is away for a second or two, as when a customer is added; a refusal
   puts the file back and removes nothing). With the operator stack in `<root>/ops`, its dashboard
   is recreated without the stack's `ops` network (Docker removes no network a container still
   stands on) and `customer-remove <key>` takes the customer out of its registry, when it is listed.
   Then `docker compose --profile '*' down --volumes --remove-orphans --rmi local`, whatever the
   label still shows, then `rm -rf --one-file-system` of the folder (code, local backups) with the
   `.env` and every token of the stack last. A file a container wrote as root makes the last step
   fail: delete it with sudo and run again; the `.env` is still there, so a rerun knows the folder
   and takes up what is left.
5. **Proof:** one JSON line appended to `<root>/offboarding/removed.jsonl` (mode 640), outside the
   removed stack: key, project, time, the export's time, its manifest checksum and row counts, the
   list of what was removed and what is left by hand. No name, number, address or token. A rerun
   after a complete removal finds nothing and writes no second line. The `audit_log` of the stack
   goes with its database, so this line is the record that survives.
6. **By hand:** hand the export to the restaurant over a channel of its choice (it is the
   restaurant's own data, docs/09), then delete `<root>/offboarding/<key>`; remove the crontab line
   of the stack's backup; the stack's `.env` copy in the password manager; DNS names, phone number
   and SIP trunk; tell the customer the date by which its last off-site copy is gone (below). The
   TLS certificates of the removed host names stay in the shared Caddy's `caddy_data` until they
   expire; they hold no customer data.

Tested with a fake for every subprocess (`api/tests/test_remove_stack.py`) and the export against a
real database (`api/tests/test_jobs_offboarding.py`); not yet run against Docker on a host.

**Decided, Maxi's decision 9 of 15.11.2026 (#576, #321): off-site backups expire with their
rolling 30 days.** The local dumps go with the stack folder; the off-site copies of the second
storage (§4, Scaleway, not yet ordered) are outside the script's reach and run out with the
rolling 30 days of docs/03 "Löschkonzept". The confirmation to the customer names the date by
which the last copy is gone. No delete credential for the off-site storage on the host.

**Decided, the same decision: a stack with a second tenant is removed by hand.** Provisioning
refuses a second tenant (`domain/provision.py`), so a stack of `new_stack.py` holds one and the
whole-stack removal is enough. A stack set up by hand can hold a test tenant beside the real one
(§7 "Test-Mandant" in production); there the script refuses, because it would take the other
tenant too. Remove such a test tenant by hand before the offboarding, or remove the whole stack
by hand after checking the export. No deletion by `tenant_id` across every table is built; only a
later move to a shared stack would need one.

### Load test (#841)

How many customer stacks with three calls at once one VPS of D3 (4 vCores, 8 GB) carries, before
the server is bought and prices per concurrent call are set. On the workbench, in Ubuntu (WSL):

    python3 -m scripts.voice_load [--max-stacks 6] [--calls 3] [--turns 4] [--keep]

- **The test server** is one container of `deploy/loadtest/Dockerfile` (Ubuntu 24.04 with systemd,
  journald and its own Docker Engine), limited to 4 processors and 8 GB without swap (`--cpus`,
  `--memory`). The production Compose files run inside it unchanged, journald logging and
  read-only roots included, and the host's own share (dockerd, containerd, journald) counts.
  Docker Desktop itself refuses the journald log driver, and resizing WSL in `.wslconfig` would
  need `wsl --shutdown`, end every session and share the 4 processors with them (Maxi chose the
  container, 22.11.2026). It is privileged (a Docker Engine runs inside it), publishes no host
  port, and its image cache lives in the volumes `maex-loadtest-docker` and
  `maex-loadtest-containerd`; `--down` stops it, `--purge` deletes the cache too. The workbench
  stack `maex-voice-agent` is not touched: everything runs under its own names inside the
  test server.
- **Inside**, as the deploy user: the operator stack in `/srv/maex/ops` as §8 sets it up (with
  fresh secrets, no push users), then stacks `load1`, `load2`, ... each by
  `scripts/new_stack.py` with the production names and networks (the shared Caddy and the
  operator registration included), the eval menu, mode `primary`, and for the test only the
  voice profile with the stand-in ear and mouth (`VOICE_EAR`/`VOICE_MOUTH` `load`;
  `deploy/loadtest/docker-compose.load.yml` sets `ENV=test` for `voice` alone, which refuses
  stand-ins under `prod`). The line (`deploy/loadtest/docker-compose.line.yml`): one router all
  stacks' Asterisks register at, with the callers and the team telephones, and the stand-in for
  the hosted model (`api/telephony/load_model.py`), both joined to each stack's `telephony`
  network as `router` and `model`. The stacks run the last commit of the checkout (they are
  clones).
- **Stand-ins** with fixed delays, since speech and model run outside the server in operation:
  the ear ends a turn after 0.5 s of silence and gives its final 0.1 s later, the model answers
  each request after `--model-delay` (0.25 s; every turn makes two requests and one menu search
  on the stack's real database), the mouth answers after 0.15 s. Together 1.25 s of the 1.5 s
  budget (docs/20 §11); the rest is the server's.
- **Steps**: 1 stack with 1 call, 1 with 3, then one stack more per step with 3 calls each,
  until a check fails or memory runs out. Per step: the turn from the end of the caller's speech
  to the first audio back (from the router's recordings of both directions), audio missing inside
  answers, the tool calls of the call log (95th percentile, 300 ms), processor and memory of the
  whole test server from its cgroup and per service, team rings, restarts and memory kills.
  `deploy/loadtest/run/report.json` and `table.md` hold the result.
- **Result of 22.11.2026** (#841): one server of D3 carried 4 stacks with 3 calls each inside every check; memory is the limit, not the processor, at about 0.9 GB per customer (table in §8), so plan the number of customers by memory with the margin of "Reassess". The full result text (turns, tool calls, the fifth and sixth stack, the address-pool finding) is archived in `docs/HISTORY.md` under "Load test result of 22.11.2026 (#841) (archive, moved from docs/13_DEPLOYMENT.md, 11.12.2026)".
- **The CPU caveat stands**: a workbench core (Ryzen 9 7950X3D) is faster than a VPS vCore, so the
  number is an upper bound. Plan with a margin and run the same on the VPS in its first month:
  there, as the deploy user in a checkout on an empty server,
  `python3 -m scripts.voice_load --inside --run-dir <folder>`.
- **What a run removes** (#888 S6): at its end, also when a step broke, a run removes its
  stacks, the operator stack, the shared Caddy and the line with their volumes and folders, and
  its marker `/srv/maex/.voice-load-run`; `--keep` leaves them running, and
  `python3 -m scripts.voice_load --inside --down` removes them later (without the marker it
  touches nothing). Before it starts, and again
  at its end, it removes only what it can tell is its own by what it wrote, never by the marker
  alone: a stack `load<n>` whose `.env` serves `agent.load<n>.test` (a reserved name no customer
  has) or that has no `.env` yet, `ops` whose `.env` names `https://ops.load.test`, and `caddy`
  with no `operator/ops.caddy` and no site but those of such `load<n>` stacks, each serving its
  `load<n>.test`. Anything else under `/srv/maex` (a
  customer's stack, the real operator stack with its `.env` and `ops/backups`, `offboarding`, a
  link) or any other Compose project `maex-*` refuses the run before anything is removed, and is
  left in place at its end. While the marker is there, `scripts/new_stack.py` sets up no
  customer and no `--ops-site` (only the run's own `*.test` stacks), and both take the same lock
  of the root, so a customer's setup and a run never overlap. Removal and refusal are tested with
  a fake file system and fake Docker calls (`api/tests/test_telephony_load.py`), not yet on a
  server.

### Reassess

With numbers again when the stacks no longer fit one server (memory above about 80 % of the VPS)
or an upgrade across all stacks takes longer than one evening. Measure voice and Asterisk memory
during the first real calls and correct the figure above.

## 9. The public site (#892)

The landing page and the inquiry page (`api/site/`, docs/06 §10) are a third small app beside the customer stacks and the operator stack: `uvicorn api.site.app:app --port 8003` from the API's image, no database, no session, nothing to back up. Nothing here is deployed yet; the server is #840 and the host names stay in private configuration.

- **Hosts.** The apex `<domain>` and `www.<domain>` lead to this app, `ops.<domain>` to the dashboard and `<customer>.<domain>` to a customer's stack (docs/23 §3). Requirement for #840: the apex answers `/`, `/anfrage`, `/impressum`, `/datenschutz` and `/static/*` and nothing else of the application; `www` redirects to the apex with 301; HTTPS only, with the same `Strict-Transport-Security` as the other sites; a site block like `deploy/caddy/ops.caddy` with `request_body` limited to 256 KB and no proxy secret (the pages are public). The app sets its own CSP, `nosniff`, `no-referrer` and `no-cache` on every answer, so Caddy adds only HSTS. The app serves `/static` from `api/gui/static/`, which also holds files of the operations view; they are public files and none holds data.
- **Environment** (all optional, `.env.example`): `SITE_LOGIN_URL` where "Kunden-Login" leads (`https://<customer>.<domain>/gui/anmelden`, or a path; `http://` only in dev and test), `SITE_CONTACT_EMAIL` for a mail link, `SITE_INQUIRY_ACTION` the path the form posts to, set only once that route exists. A value that is not what it says stops the start. Unset values switch their part of the page off.
- **Tablet demo** (docs/06 §11): before publishing, `python -m scripts.demo.tablet_demo_build` renders `api/site/tablet-demo/` from invented data; it needs `DATABASE_URL` naming a PostgreSQL server where it may create and drop a scratch database (the local stack's is enough), and the site serves the folder at `/tablet-demo` when it exists at the site's start. The apex then also answers `/tablet-demo/*`. The output is not committed, so the image or the host gets it from that build. The landing page links the demo (`DEMO_PATH` in `api/site/content.py`), so an export without a built demo stops with `index.html: /tablet-demo`. In the export, a form `action` inside `tablet-demo/` may name a route of `scripts/demo/tablet_demo_routes.json` instead of a file (the call filter, the menu search and the owner's close button): the browser answers the first two, and the third sits on a locked page whose controls are all disabled. A link, a source or a form outside the demo still has to reach a file.
- **Private preview** (`SITE_PREVIEW`, on until Maxi sets it to `false`): the customer sign-in greyed with its reason in sight (whatever `SITE_LOGIN_URL` says), the form shown with every field and the button disabled and one sentence that nothing can be sent (whatever `SITE_INQUIRY_ACTION` says), `<meta name="robots" content="noindex, nofollow">` on every page and `X-Robots-Tag` from the app, the badge "Persönliches Projekt in Entwicklung". `robots.txt` allows crawling on purpose: a crawler that robots.txt shuts out never reads a page, so it never sees the noindex and may still list the address from links elsewhere. No sitemap.
- **Static export.** `python -m scripts.site_export [--out <folder>] [--zip]` (from the API's image, or any Python with the API's dependencies) asks the app for every page with this environment's `SITE_*` and writes `index.html`, `anfrage/index.html`, `impressum/index.html`, `datenschutz/index.html`, `404.html`, `robots.txt`, `.htaccess`, the files of `/static/` the pages name (and the files those name: fonts with their licence, compiled imports; the tablet application's own files only when the demo needs them) and, when built, `tablet-demo/` (copied as B1 wrote it, each page given the preview's robots tag) into one folder, `site-export/` by default (gitignored); `--zip` writes `site-export.zip` beside it, the folder's content without the export's marker file. Links are root-absolute with clean paths (`/anfrage/`), so the folder is served from the root of a host name; every link is checked against the folder and a broken one stops the export. It only empties a folder an earlier export wrote. Nothing is uploaded by the script.
- **Host: netcup webhosting** (Maxi, 20.11.2026): Apache with Plesk, plain files only, upload by SSH or FTP, no CDN in front. The content of the zip goes into the domain's document root. The generated `.htaccess` holds only directives of the `FileInfo` class a shared host allows: `ErrorDocument 404 /404.html` and, inside `<IfModule mod_headers.c>`, the headers the app sends (`Content-Security-Policy` with `frame-ancestors 'none'`, `nosniff`, `no-referrer`, `no-cache`, and `X-Robots-Tag: noindex, nofollow` in the preview). The `www` to apex 301 redirect (Maxi, 21.11.2026) lives in the export too, as a generic `mod_rewrite` rule with no host name, because the panel's "preferred domain" setting is locked on this host; HSTS is the host's own setting (6 months, no subdomains), so the file sends no `Strict-Transport-Security`. `Options` and `DirectoryIndex` are left out, since a host that forbids them answers every page with 500; Apache's `DirectorySlash` already sends `/anfrage` to `/anfrage/`. Checked locally on `httpd:2.4` with `AllowOverride FileInfo` and on the package's test address.
- **HTTPS on that host is a Plesk setting, not part of the export.** Per domain: SSL/TLS Certificates, a Let's Encrypt certificate for the domain and `www`; then Hosting Settings, "Permanent SEO-safe 301 redirect from HTTP to HTTPS"; HSTS in the certificate screen only once HTTPS answers for the domain and `www`. The redirect is not in `.htaccess`: Plesk has the setting per domain, and the same export is also served on the package's test address, which may have no certificate, where a forced redirect would lock the preview out.
- **Legal texts.** `SITE_LEGAL_DIR` names a folder outside the repository with `impressum.html` and `datenschutz.html`, HTML fragments Maxi writes (form: `deploy/site/legal.example/`, invented details only). The real texts hold private details and never enter the repository, a PR or an issue; the export refuses a folder inside the repository. Without them it writes the placeholders and prints `WARNING ... NOT publishable` for each.
- **Content-Security-Policy on a static host.** Every page carries the policy as `<meta http-equiv>` (without `frame-ancestors`, which a browser ignores in a meta tag), so it holds on a host that sets no header; the app and the `.htaccess` also send it as a header with `frame-ancestors 'none'`. Any other static host should send the same headers. A host or CDN that injects its own inline script (bot checks, analytics, e-mail obfuscation, script loaders; seen on the first hosted preview, gone with the move to netcup) is blocked by the policy and shows a console error: switch that feature off for this site. The policy never gets `'unsafe-inline'`; a fixed script of the host that must run can be allowed by its `sha256` hash (the console error names it) in `CSP_META` of `api/site/app.py`, by PR.
- **Before the site is public:** the legal notice and the privacy text replace the placeholders (Maxi supplies them, nothing is invented); `curl -I https://<domain>/` shows the CSP; the sign-in link reaches the customer's sign-in over HTTPS; `https://<domain>/gui/` and `/v1/` answer 404; the audit of `docs/09` §5 covers the form once it can send.
