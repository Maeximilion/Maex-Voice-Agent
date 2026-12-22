# 02 – Architektur

---

## 1. Überblick

> Decided 07.10.2026: the voice layer is our own, not a hosted platform. Spec: `docs/20_VOICE_LAYER.md`. Built (14.10.2026): Asterisk and the service `voice` as Compose services behind the profile `voice` (`docker-compose.yml`, `deploy/asterisk/`, T-1.11 part 1), the call session (`api/telephony/session.py`, T-10.4) and the speech engine adapters (`api/telephony/adapters/stt_whisper.py`, `tts_piper.py`, T-10.5). Open: wiring the real engines into `voice` (T-1.11 part 2); until then `api/telephony/app.py` registers only the `fake` ear and mouth. Drilled on the workbench (docs/20 §5, §11), not yet measured on a real line.

```text
Anrufer
  │
  ▼
Festnetz <Pilotbetrieb> (bestehender Anbieter)
  │  pilot's router (test phase) or SIP trunk (operation)
  │  Modus: Schatten · Überlauf · Primär
  ▼
Own voice layer (Asterisk + service voice, own EU server; docs/20, built, real speech engines open)
  │  ear (speech-to-text) → our core → mouth (text-to-speech)
  │  Tastentöne · Unterbrechen · Weiterleitung
  │  (ear and mouth: speech engines as services behind ports)
  │
  │  core and domain in the voice process, no HTTP (agent/dispatch.py)   ← heißer Pfad, Kunde wartet
  ▼
Agent-DB (PostgreSQL, EU) ◄──────────── Agent-API (FastAPI), not on a call
  │                                       ▲
  │  Ereignis nach `confirm` (Outbox)     ├── Druckbrücke im Lokal holt den Küchenbon ab (T-4.6)
  │  ← kalter Pfad                        └── GUI (FastAPI + HTMX): Betrieb-Tablet · Admin-PC
  ▼
Dispatcher (own process) ──► n8n ── Kasse, SMS, Logs, Alarme

Team-Durchwahl ◄── transfer_to_team, Rückrufe
Transkription ──  auf dem EU-Server, nachts, Stufe 4 (nichts läuft bei Maxi)
```

---

## 2. Heißer und kalter Pfad

Der wichtigste Schnitt im System.

| | Heißer Pfad | Kalter Pfad |
|---|---|---|
| **Wann** | Kunde wartet am Telefon | nach dem „Ja" des Kunden |
| **Was** | Menüsuche, Kundenerkennung, Zonen-Check, Slot-Check, Bestellprüfung | Bon oder Kasse, SMS, Logs, Statistik, Alarme |
| **Zeitbudget** | < 300 ms je Tool, hart | Sekunden sind in Ordnung |
| **Technik** | core and domain in the `voice` process, synchronous, no HTTP (`api/agent/dispatch.py`) | Outbox-Tabelle → Dispatcher → n8n, asynchron; der Küchenbon wird von der Druckbrücke abgeholt (§2a) |
| **Bei Fehler** | sofort sauber antworten, nie hängen | Wiederholung mit Backoff, dann Alarm |

**Regel:** n8n kommt nur dann in den heißen Pfad, wenn ein Messwert belegt, dass die Latenz hält. Erst messen, dann entscheiden.

### 2a. Bon über die Druckbrücke (T-4.6)

Der Server steht im Rechenzentrum, der Bondrucker im Lokal. Weder der Server noch n8n erreichen den Drucker, ohne einen Port im Router des Restaurants zu öffnen. Deshalb **holt** eine kleine Druckbrücke (`printbridge/`, nur Python-Standardbibliothek) im Lokal die Bons ab, statt dass jemand sie hineinschiebt:

```text
confirm / Passt / Korrektur ─► Outbox order.confirmed (revision)
                                   │  Dispatcher lässt ihn aus
Druckbrücke ── POST /v1/kitchen/claim ─► leiht Bon für 60 s aus
    │ druckt (TCP 9100 oder Windows-Warteschlange)
    └── POST /v1/kitchen/ack ─► sent / Fehlversuch, handover_state folgt
Wächter (eigener Faden)       ─► 60 s unabgeholt: Karte rot, Alarm, order.handover_failed an n8n
```

- `handover_state` folgt nur dem Bon mit der neuesten Revision; ein überholter Bon wird nicht mehr ausgeliefert (docs/04 §confirm, Vertrag b und c).
- Rot wird die Karte sofort, wenn die Küche den Bon nicht hat (Druckfehler oder 60 s unabgeholt), nicht erst nach dem letzten Backoff. Der Bon bleibt fällig und wird gedruckt, sobald Drucker oder Brücke zurück sind; die Karte wird dann wieder normal.
- Die Brücke führt ein Druckprotokoll (nur Bestell-ids und Revisionen) und druckt einen Bon nie zweimal, auch wenn die Rückmeldung verloren ging.

**Entscheidung 26.09.2026 (D2): Bons druckt die Kasse.** Eine Bestellung wird in die Kasse eingespielt, die Kasse bucht sie mit TSE und verteilt Quittung und Küchenbon selbst auf ihre Drucker. Die Druckbrücke bleibt als **unabhängiger Weg** bestehen und druckt auf den **Haupt-Bondrucker an der Kasse** (80 mm, 48 Zeichen), nicht in die Küche:

The <Kassenanbieter> gives no interface (Maxi, 02.11.2026), so there is no variant C and this is the permanent path: the team types the order in, the register prints receipt and kitchen ticket, and the bridge prints **every** confirmed order with the head "NICHT IN KASSE – bitte eingeben". A slip of the bridge is an input slip for the team, no kitchen ticket and no receipt. `handover_state` reads "Zettel liegt an der Kasse"; that the order was typed in is the tablet's mark "In Kasse eingegeben" (T-11.6, L18).

**A cancelled order (02.11.2026):** the slip at the register still asks to be typed in, so "Bestellung stornieren" on the tablet decides by the tickets, not by the card (`handover.withdraw_tickets`). A ticket never picked up or with a reported print error is withdrawn and nothing prints. A ticket that may have printed, or that a pickup holds right now, gets a note: the same `order.confirmed` with `correction_reason` `cancelled` and a revision of its own, which `order.cancelled` adds to the count. So the print log lets it through, every older ticket still due is passed over, `handover_state` follows the note, and a note that does not print turns the card red like any other slip.

---

## 3. Anrufablauf (Beispiel Abholung)

```text
1. Anruf trifft ein
   → the voice layer starts the session and hands caller_id to the core
2. Begrüßung mit KI-Hinweis (AI Act Art. 50)
3. get_service_status          → offen? Lieferung an? Wartezeit? ausverkauft?
4. find_customer(caller_id)    → Name bekannt? gespeicherte Adressen?
5. Kunde nennt Wünsche
   → search_menu je Position   → Treffer mit menu_item_id, Preis, Optionen
   → bei Unsicherheit: Verständnis-Leiter, nie raten
6. draft_order                 → Summe, Mindestbestellwert, Vorlesetext
7. Agent liest vor, Kunde bestätigt
8. confirm(idempotency_key)    → Status draft → confirmed
   → Outbox                    → Druckbrücke holt den Bon, Eintrag in der GUI
9. Verabschiedung, Anruf endet
10. Anruf-Log wird geschrieben (Dauer, Tools, Kosten, Ergebnis)
```

**Reservierung** ist derselbe Ablauf mit `check_slot` und `create_reservation` statt Menü und Bestellung.
**Lieferung** ergänzt `check_delivery` vor `draft_order`.

---

## 4. Betriebsmodi

Der Modus steht in `service_config.call_mode` und ist in der GUI umschaltbar.

Since T-8.1 the tablet's header switches between `shadow`, `overflow` and `primary`; a step that lets the agent take more calls asks first, a step back is one tap (docs/09 §4). Weekly windows (`call_mode_windows`, docs/03) hold a mode of their own, say `primary` on Friday evenings and `shadow` by day. Which mode holds is decided in one place, `domain/status/mode.py`, and read by the routing at the start of every call, by `confirm` and by the header:

- `paused` beats every window: the emergency stop and "KI einschalten" stay the only way into and out of it.
- A window that began after the team's last tap holds. The tap holds against a window that began before it, also after that window ends, until the next window begins. A tap on the mode that holds changes nothing.
- Where windows overlap, the most cautious mode counts (`shadow` before `overflow` before `primary`), as the lowest limit of overlapping call limit windows (T-10.9).
- The header names a window that holds: "nach Plan bis 22:00".

Who rings first in `overflow` is not decided here: our voice layer answers every call that reaches it in `overflow` as in `primary`. In the test phase the router decides whether the team's telephones ring first; with the SIP trunk (T-10.12) the dialplan has to ring the team first in `overflow`. Until then the two modes differ only in the approval of orders.

| Modus | Verhalten | Stufe |
|---|---|---|
| `shadow` | KI nimmt keine Anrufe an. Team telefoniert wie bisher, Aufnahmen laufen für das Einlernen. | 1–4 |
| `overflow` | Team klingelt zuerst. Nimmt nach X Sekunden niemand ab, übernimmt die KI. Jede KI-Bestellung braucht Freigabe in der GUI, until the restaurant switches that step off after G5 (`service_config.overflow_needs_approval`, T-8.2); the amount limit below still holds. | 5 |
| `primary` | KI nimmt zuerst an, Team bleibt über die Durchwahl erreichbar. | 6 |
| `paused` | KI ist aus, alle Anrufe gehen direkt ans Team. Der Not-Aus-Knopf der GUI. | jederzeit |

Whatever the mode (#252, Maxi 12.10.2026): an order above `service_config.order_approval_above_cents` (150 euros unless the restaurant sets another amount) waits for the approval in the GUI before a slip prints, in `primary` as well. The guest's yes confirms it all the same (`domain/ordering/confirm.py`, docs/04 §confirm).

A call that reaches the agent in `shadow` or `paused` anyway is transferred to the team extension at once, without a word from the AI (`telephony/handler.py`, T-1.13). The exception is `shadow` with `RECORDING_ENABLED` (off until the team's written consents, docs/09 L11): the voice layer asks for the caller's consent to a recording before the team rings, its first sentence names the AI, and the team rings whatever the answer is, recorded only after an explicit "ja" (T-11.3, docs/20 §4). The mode is read at the start of every call, so the emergency stop holds from the next call on, whatever the routing in front of the voice layer says. A call above the limit of concurrent AI calls goes to the team the same way, silently (D16, T-10.9, `docs/20_VOICE_LAYER.md` §8).

---

## 5. Ausfallverhalten

| Was fällt aus | Was passiert | Wer merkt es |
|---|---|---|
| Agent-API nicht erreichbar | calls are not affected: `voice` runs the core and the domain in its own process and reads the database itself (`api/telephony/app.py`); the tablet and the print bridge lose the API | Alarm an Maxi |
| DB nicht erreichbar | API antwortet mit `service_unavailable`, Agent leitet weiter | Alarm: `/health` answers 503 without a database (#1130; the cause, `database_down`, stands in the API's log only, #1322), so the uptime check from another machine pushes "Server not answering" (`scripts/uptime_check.py`, docs/13 §5) |
| Dispatcher does not start or hangs (a push token its start refuses, a crash loop) | calls are not affected; the operator's alarms, the deletion job, the red kitchen card and the closing of left-open calls stop | Alarm: `/health` answers 503 after 15 minutes without a monitor pass (`job_heartbeats`, repo audit of 13.12.2026; cause `dispatcher_silent` in the API's log, or `schema_behind` when that table or a column of it is missing, #1273), so the uptime check from another machine pushes "Server not answering" (docs/13 §5) |
| Failure during a call on our side (database, model, adapter) | `telephony/handler.py` says the outage sentence (docs/05 §6) and transfers to the team extension, the call log gets `error`; without a database the number from `TEAM_PHONE` in `.env`; if the transfer fails, the dialplan dials the team number (docs/20 §5, target, not yet measured) | error log |
| The model keeps the guest waiting | On the phone line one guest turn, all its model calls and tools together, has `service_config.turn_deadline_seconds` (10 unless the restaurant sets another value, #252). Each model call is cut off after what is left of it; an answer that still arrives too late is neither spoken nor carried out, and a tool the model calls waits on the database no longer than what is left (`db.bounded_by`), or it ends the turn the same way. The guest hears the outage sentence and the call goes to the team, by transfer or, where nobody answers, by a callback (`agent/loop.py`). The text phone and the evals have no deadline | error log |
| `voice` ends after the core asked for the hangup or the transfer, before the line reported the end of the leg (watchdog, deploy, out of memory) | The dialplan rings the team as for any crash (docs/20 §5). The call log has no end then: the dispatcher closes it as `error` once the call is `max_call_seconds` plus 10 minutes old (`domain/calls/end.py` `close_left_open_calls`, #545), so the error alarm counts it | Alarm: error calls in the last hour (`jobs/monitor.py`) |
| Voice layer down | `voice` down: the Asterisk dialplan dials `TEAM_PHONE` (`deploy/asterisk/conf/extensions.conf`, extension `unreached` in context `ai`; drilled on the workbench, docs/20 §5). Asterisk or the whole machine down: no dialplan runs, the router rings the team telephones (test phase) or the trunk's forwarding rules apply (operation); docs/20 §5, target, not yet measured | Alarm über Heartbeat |
| n8n down | `confirm` gelingt trotzdem, Ereignis landet in der Warteschlange und wird nachgeliefert; GUI zeigt die Bestellung sofort | Alarm: events that failed in the last hour, pushed to the operator's topic `ops` without n8n (`jobs/monitor.py`, T-8.3) |
| Internet weg | Telefon klingelt beim Team (test phase: the router; operation: the trunk's forwarding rules; docs/20 §5, target, not yet measured) | offline sichtbar |
| Bondrucker aus, Papier leer | Brücke meldet den Fehler, Karte sofort rot, Bon wird mit Backoff wiederholt, „Nochmal senden" | Alarm, Team am Tablet |
| Druckbrücke oder Internet im Lokal weg | Bon wartet in der Outbox; nach 60 s ohne Abholung Karte rot und `order.handover_failed` an n8n. Also without an order: its poll is the heartbeat, after `ALARM_BRIDGE_SILENT_MINUTES` while pickup or delivery is open a red banner in the header and a push (`domain/status/bridge.py`, T-8.3) | Alarm, Team am Tablet |
| Kassenanbindung defekt | Bestellung bleibt `confirmed`, Übergabe wird wiederholt, GUI markiert sie rot; die Druckbrücke druckt den Eingabezettel auf den Haupt-Bondrucker (§2a) | Team am Tablet und an der Kasse |

**Grundsatz:** Jeder Ausfall endet beim Menschen, nie beim Kunden im Nichts.

**Alarms, as built (T-8.3 part 1, 29.10.2026):** `api/jobs/monitor.py` in the dispatcher pushes to the operator, topic `ops` on the push server, straight and not through n8n: the day's model cost above a limit, error calls in the last hour from a limit on, events to n8n that failed in the last hour (not kitchen slips), and a day report every morning (docs/13 §5). Since part 2 (30.10.2026) also `voice` not answering, Asterisk not registered and a backup overdue. The print bridge's silence also pushes while pickup or delivery is open, and so do recordings the deletion job could not take and, once a day, any step of the deletion job that failed in the last 24 hours (repo audit of 13.12.2026). The API or the whole server down needs the check from outside (T-9.4), because the dispatcher runs on the same machine.

---

## 6. Datenflüsse und Hoheiten

| Datum | Master | Kopie |
|---|---|---|
| Umsätze und Bons | <Kassensystem> (TSE) | – |
| Menü und Preise | Kasse (`.dbf`-Kopie, docs/14 §Quelle Kasse) | Agent-DB mit Abgleich-Check, Schlüssel ist die Artikelnummer der Kasse. The check is built (`scripts/price_check.py`, T-4.9) and runs by hand after each copy; weekly is the aim, nothing brings the copy to the server yet. A price changes only by a person's step |
| Öffnungszeiten, Wartezeit, Zonen | Agent-DB | GUI zeigt an |
| Kundenstamm für die Telefonerkennung | Agent-DB | – |
| Anrufaufnahmen und Transkripte | EU-Server, verschlüsselter Speicher, mit Löschfrist | nie im Repo, nie auf Maxis PC |

---

## 7. Sicherheit

- Agent-API nur über HTTPS, Authentifizierung per Bearer-Token (`AGENT_API_TOKEN`). Since 12.10.2026 the proxy no longer passes `/v1/tools/*` on (`docs/13_DEPLOYMENT.md` §3). No call uses it: `voice` runs the core and the domain in its own process, and `api/agent/dispatch.py` maps a tool name to its domain function without HTTP. `api/tools/` stays as the tested contract (docs/20 §2).
- Rate-Limit je Session, damit ein hängender Agent keine Kosten produziert
- Maximale Anrufdauer, danach automatische Weiterleitung ans Team
- Schleifenschutz: `transfer_to_team` leitet nur auf die Durchwahl, nie auf die Hauptnummer
- Kein Schreibvorgang ohne `call_id`, jeder Schreibvorgang landet im `audit_log`
- Personenbezogene Daten mit Löschfrist, Löschjob läuft täglich

---

## 8. Warum Hybrid

**Decided 07.10.2026: we build the voice layer ourselves** (E1 flipped, E15, E16; `docs/20_VOICE_LAYER.md`). Reasons: no fixed platform fee, our code decides every sentence (read-back, transfer, keypad, outage path), and the product does not depend on a restaurant's router or carrier. Price: an estimated 5 to 8 weeks of work, and uptime is ours. A hosted platform stays the last resort (docs/20 §13). History: until 07.10.2026 the plan bought real-time audio from a hosted platform and kept only the error-critical logic.

**Consequence for the code:** everything that knows telephony or a speech engine sits in exactly one module (`api/telephony/`, adapters per engine and access). No such detail creeps into `api/domain/`.

## 9. Der eigene Gesprächs-Kern (`api/agent/`)

We build our own loop: text in, tool calls, text out. It runs in operation too (D7) and is the basis for three more things that do not work without it:

| Nutzer des Kerns | Wozu |
|---|---|
| `sim/` | Gespräche im Terminal, Durchstich ohne Telefon |
| `evals/` | jeder Testfall läuft durch denselben Kern |
| Schattenmessung (Stufe 4) | Transkript → Vorgang, gleiche Logik wie live |

**Decision D7 (decided 07.10.2026):** this core runs in operation, called by the voice layer (docs/20 §2). Test and operation are identical; there is no platform loop with a remaining deviation.

## 10. Module

Schichten, Abhängigkeitsrichtung und Bauplan je Modul: `docs/11_MODULE.md`.

## Language and performance decisions

See [22 – Language choices and measured performance](22_LANGUAGE_AND_PERFORMANCE.md)
for the current Python/native-engine boundaries, measurement gate (#550/#551),
gradual mypy hardening (#552) and the two open TypeScript UI strategies (#553).
No runtime or interface migration has been approved by this assessment.
