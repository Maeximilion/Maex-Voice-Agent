# 20 – Own Voice Layer

> Version 1.1 · 14.10.2026 · Decisions by Maxi in §1. Built: the call session (T-10.4, §4) and the
> AI telephone up to the speech engines (T-1.11, §2 and §5); what was measured is in §11. Every
> other product property and price below comes from web research of 07.10.2026 and is an
> assumption until a row in §11 says it was measured.

The voice layer is everything between the telephone network and the conversation core: taking the
call, turning the caller's speech into text, speaking the answer, handing a call to the team. Until
07.10.2026 the plan bought this from a hosted voice platform (E1 in `docs/00_PCF.md`). Now we build it.

---

## 1. Decisions (Maxi, 07.10.2026)

| # | Decision |
|---|---|
| E1 (flipped) | No hosted voice platform. The voice layer is ours and runs on our own server. |
| E15 | It starts as a chain: speech-to-text, our conversation core, text-to-speech. Ear and mouth sit behind small ports and can be swapped. A model that hears and speaks itself is measured against the chain with the same cases and replaces it only if the numbers say so (hard rule 4). A hosted platform is the last resort, see §13. |
| E16 | The product does not depend on a restaurant's router or carrier: the software speaks SIP. Nothing heavy runs in the restaurant (D40: a small device at the restaurant's router is the preferred access for sales, G6; ear, model and mouth stay on the server). One model call per turn; no multi-agent setup on a live call. |
| D18 | Test phase: free, open speech models on the workbench, invented data only. Operation: EU speech services, chosen by measurement before the first real call. |
| D3 | Test phase: the workbench hosts. Operation: an EU server, ordered when the first of these is due: the team uses tablet or print bridge against the real system, the measurement calls for G1, or the first real customer call. |
| Access | Test phase: the software registers as one more telephone at the pilot's router and uses one of its three numbers. Operation and further restaurants: a SIP trunk. The trunk is decided at customer acceptance, or earlier if the router path fails its test. **D40 (Maxi, 30.11.2026):** G0 takes one AI call at a time over the router; several calls at once and the access for sales go to the optional gate G6, where Maxi prefers a device in the restaurant (Raspberry Pi 5 or mini PC at its router) to a trunk contract, the trunk as fallback. Nothing that costs money during the pilot. |

**Why the chain first.** The conversation core takes one finished sentence as text and returns one
sentence as text (`api/telephony/port.py`, `api/agent/loop.py`). With a chain it stays as it is, and
so do the eval suite and the guards that need the caller's words as text before the model answers
(`agent/escalation.py`, `agent/consent.py`). Research on speech-to-speech models found, on a public
task benchmark for voice agents, 30 to 46 % of tasks resolved against about 85 % for text models, a
time to first audio of 0.85 to 1.35 s (no clear gain) and one to five times the cost of a chain.
These numbers are not ours; T-10.10 measures the candidates on our own cases.

**What stays true.** E9 and the rule of `docs/13_DEPLOYMENT.md` §0: the workbench is for building
and testing. Real customer calls and customer data run on the EU server only.

---

## 2. Components

```text
caller → telephone network → access (test: the pilot's router as PBX · operation: SIP trunk)
       → Asterisk → call audio over WebSocket → service "voice" (Python)
            ear:   speech-to-text  → one finished utterance as text
            core:  CallHandler and run_turn, unchanged
            mouth: text-to-speech  → audio back to Asterisk
```

| Piece | Runs as | Place |
|---|---|---|
| Registration, dialplan, media | Compose service `asterisk` (22.12.0, built from the official source tarball in `deploy/asterisk/image/`, base image pinned by digest and every source by checksum, #775; with libsrtp, so `res_srtp` runs for a trunk that encrypts its media, #1158 V3; not older, §11: 22.11.0 can crash after a failed media connection, #768; the dialplan still asks `voice` at `/media/ready` before it dials it, which rings the team sooner when `voice` is down), profile `voice`; built (T-1.11) | `deploy/asterisk/conf/`, rendered by `deploy/asterisk/render.sh` |
| Voice process | Compose service `voice`, the API's image with the speech engines (target `voice` of `api/Dockerfile`), one worker, profile `voice`; built (T-1.11) | `api/telephony/app.py` |
| WebSocket endpoint, dialplan callback | inside `voice`: `/media`, `/media/ready` (asked before `/media` is dialled, #768), `/team` (the team number for the dialplan's own legs, #835), `/calls/{id}/ending`, `/calls/{id}/missed` and `/calls/{id}/recording/stop`; built (T-1.11, T-10.8, T-11.3) | `api/telephony/router.py` |
| Media protocol of Asterisk and the line on it | built (T-1.11) | `api/telephony/adapters/asterisk.py` |
| Call session, provider neutral | built (T-10.4) | `api/telephony/session.py` |
| Ports for ear, mouth and the line | built (T-10.4) | `api/telephony/speech.py` |
| The recording of a call | built (T-11.3), off unless `RECORDING_ENABLED`, §4: a call the AI takes in `voice`, a team leg in the dialplan | `api/agent/recording.py`, `api/telephony/recording.py`, `deploy/asterisk/conf/extensions.conf` |
| Speech engines and their fakes | built (T-10.5), inside `voice` since T-1.11 part 2 | `api/telephony/adapters/stt_<engine>.py`, `tts_<engine>.py`, `fake_speech.py` |

**Reused unchanged:** `api/agent/`, `api/domain/`, `api/events/`, `api/gui/`, `sim/`, `evals/`,
`api/telephony/adapters/fake.py`. `CallHandler` stays the only `CallEvents` implementation and
`TelephonyPort` the only way the core makes the line do something. `api/tools/` leaves the call path
but stays as the tested contract.

**Own small pipeline, no pipeline framework.** Everything rule-critical is our code either way:
protecting the read-back, draining speech before a transfer, the keypad buffer, the outage path.
Whether a local end-of-turn detector is needed on top of the speech engine's own was a number from
T-10.3: with the local engines it is, they report no end of an utterance (§6).

---

## 3. Access

One build, two entries. Asterisk registers either at a router that acts as a telephone system or at
a SIP trunk; everything behind it is the same. Failure behaviour and transfer are tested per entry.

| | Test phase: the pilot's router as PBX | Operation: SIP trunk |
|---|---|---|
| Contract | none, one of the three existing numbers | a trunk with one number per restaurant |
| Which number | one that customers do not call. The AI telephone is never assigned to the main number in the test phase, so no real customer call can reach the workbench (E9) | the restaurant's main number |
| How calls arrive | the software is an internal IP telephone of the router | the restaurant forwards its number in its carrier's network, or ports it |
| Caller number | delivered to an IP telephone | delivered |
| Concurrent AI calls | 2 at most: each IP-telephone call takes 2 of the router's 4 connections. The test phase runs with 1. | by tariff; D16 (up to 3) needs this entry |
| Reaching it | the workbench is not in the restaurant's network, so over a VPN to the router | registration from the server, TLS and SRTP |
| Transfer to the team | from an IP telephone only partly supported by the router; the open point of T-10.2 | a bridged leg to a team number that is never forwarded to us |
| When the software is off | the team telephones assigned to the same test number ring | the trunk's forwarding rules; the registration outlives a crash by up to its expiry |

A provider-supplied router without a registrar (as at Maxi's home) cannot serve as the test entry.
T-10.1 therefore has two steps: first on the workbench alone with a softphone, then against the
pilot's router.

**How the workbench reaches the router (T-10.1 step 2, 28.10.2026).** The router sends a call to
the Contact the telephone registered, not to the address its registration came from. Behind the
address translation of Docker Desktop, WSL and Windows that call never arrived, only the answers to
our own requests did (408 in the router's event log, for the container's address and for the one
the router saw). So the AI telephone has a WireGuard device of its own at the router, a second one
next to the PC's, and Asterisk shares the network of a container that holds this tunnel
(`deploy/asterisk/wireguard/up.sh`): the router sees the tunnel address in Contact, Via and SDP and
reaches it. Only the networks behind the router go through the tunnel, never its DNS or a default
route. The router names its public address in Via and Contact of a call, also towards a device in
its tunnel, and the call comes from there: that address is on the ACL through `ACCESS_ALSO` (the
router's MyFRITZ name), and answers to it go through the tunnel, the tunnel's own packets around
it. Both are looked up once at the start, so a new public address of the router needs a restart.
The PC's own WireGuard connection plays no part. The tunnel container is defined in
`deploy/asterisk/docker-compose.line.yml` (with the probe), and
`deploy/asterisk/docker-compose.tunnel.yml` puts it next to the product's `voice` (T-10.2, §10). In
its network forwarding is off, so the router's side reaches Asterisk and none of the containers
behind it.

---

## 4. Call session rules

One session per call. Events of one call are handled strictly one after another; the synchronous
core runs in a worker thread, and the port methods only enqueue.

| Topic | Rule |
|---|---|
| End of utterance | The speech engine's endpoint event closes a turn. Turns are sequential: no second turn starts while one is running. |
| Barge-in | Only on a sentence marked interruptible. A partial of two words or a key stops playback. Never once a transfer or hangup is queued. |
| Read-back (hard rule 3) | A read-back is not interruptible, nor is the offer of a complaint rule, whose yes books money (T-10.11). An utterance counts as the answer only if it ends after the read-back was played to the end. A final transcript without speech energy is dropped, so line noise cannot become a yes. |
| Silence | A timer from the end of playback. Two re-prompts from code, then the farewell and hangup. |
| Keypad | Digits are collected until `#` or a gap of 3 s, then handed over as one answer. |
| Draining | Queued speech is played in order. A transfer or hangup waits for the end of the last sentence. |
| Ear or mouth fails | An engine error, or speech energy without a transcript, is a failure of the call: outage sentence and handover to the team (§5). Speech without a transcript twice in a row hears the bad-line sentence instead of the outage sentence (`on_voice_failure(bad_line=True)`, `SAY_BAD_LINE`, #1131). |
| The model is slow | Built in the core (#252, 13.10.2026): one guest turn has `service_config.turn_deadline_seconds` (10), then the outage sentence and the team. The clock starts when the core gets the sentence, so what the ear takes before that is not in it. Still to build here: a hold sentence ("Bitte warten Sie einen Moment") spoken while a turn runs; with it the restaurant's value goes to 15 (Maxi, 12.10.2026). |
| The model server sleeps | A server of our own that unloads an idle model loads it for the next request (4 to 23 s on the workbench, docs/22); a load of about 7 s or more (4 s and more when the first turn takes two requests) sends the caller after a quiet spell to the team, as the first turn's deadline is 10 s (#1105). With `LLM_WARM_UP_AFTER_SECONDS` (§7; 0 in the code, off for a hosted model; 480 in `.env.example` for the local model and llama-server's 600 s, #1182) the start of a call the AI takes sends one request in a thread of its own (`agent/warm_up.py`) the moment the call is open, while it still rings: what a call's first turn begins with (system prompt, tool reference, answer format; no menu, nothing of a caller), one token back, so the turn finds it in the server's prompt cache (a first sentence that asks for delivery gets the longer answer format and shares the rest). The greeting, which answers the line, waits until that warm-up, or another call's that runs, has ended or the model has answered any call, at most until `RING_SECONDS` after `voice` got the call (Maxi's decision of 2026-12-12 in #1182: answer once the model is up, the caller hears ringing meanwhile; the limit of 6 s is Claude's choice, docs/01 "Made Assumptions"). The routing read counts inside those 6 s. At the limit the call is answered and greeted as before while the load goes on: the 4 s left of the dialplan's 10 s before the team rings are for the media connection and the ear's opening before the count and the greeting's audio after it (§5; a test holds that margin to the dial timeout). A model that answered within the setting sends none and is not waited for, and a warm-up that fails at once ends the wait at once; one the server hangs on holds each call that starts meanwhile to the limit, until its own timeout (a minute). A caller who hangs up while it rings is only seen after the wait and the greeting's audio, as on any first sentence (#652), and keeps the call's place under the call limit until then. The turn never waits for it: its own request waits for the load on the server, and its deadline stays 10 s. A warm-up that fails is one warning in the log and changes nothing (when the server answered with a status, httpx adds its own line for the request, without the id of a call). One the server hangs on can hold a one-slot server's only slot: the first turn then waits behind it and goes to the team at its deadline (docs/22). Measured on the workbench's model in single runs (docs/22; the request built now on a patched copy of 35069027): after a sleep with the file in the page cache the first turn came sooner; with a load of 18.9 s and more (the one-word request) and of 14.3 s and more (off) it went to the team; the request built now was not run on a slow load. Its repeat on this head is open (#1105). |
| Model client | One per call from the `llm_factory` the session is built with. The call handler closes it when the call ends, whichever way it ends. |
| Call start | The first sentence answers the line. A transfer before any sentence (mode `paused` or `shadow`, limit reached, database down) leaves the call unanswered and rings the team. |

`CallEvents` gains what a platform used to hide: silence and a failure of the voice layer itself.
`TelephonyPort.say` gains whether a sentence may be interrupted.

**Built with T-10.4 (13.10.2026): `telephony/session.py`, `telephony/speech.py`, fakes in
`adapters/fake_speech.py`.** One worker and one queue per call: audio, keys, what the ear heard
and what the line finished playing are queued with the time they happened and handled strictly one
after another. The core runs in that worker. What it asks of the line (`Lines`, the
`TelephonyPort` over all sessions) is kept while its turn runs and carried out the moment the turn
returns, before anything that queued up behind it (one exception: the outage path has its
sentence carried out at once with `speak_now`, still in order, §5); timers fire on the time of
the events, never ahead of an event that waited in the queue, and an event's time and its place
in the queue are taken under one lock. Three ports: `Ear`, `Mouth` and
`Line`, the caller's leg (`answer`, `play` with a mark the line reports back when it was played,
`flush`, `transfer`, `hangup`); the media adapter of T-1.11 implements `Line`. How a session ended
is its `outcome`: only `hangup` lets the dialplan end the call, after `transfer`, `closed` or
`failed` it rings the team (§5). What the table left open, as built:

| Topic | As built |
|---|---|
| Which sentences may be interrupted | The handler decides per turn: a plain question of the agent may, and so may the two questions into a silent line. Never the AI disclosure at the start, anything said while a draft waits for its yes, the confirmation, the farewell, the outage sentence or a sentence before a transfer; and never a sentence the core counts as heard: one that asks for the guest's number, or one after which a dish may enter the order (it named the dish, or said back what was found). A guest who talked over it would be measured against words they never heard (Codex PR #286). The exception is the core's question about the rest of a phone number (#1104 L4, docs/05 §5), at any stage: the guest is still dictating, and digits said into a protected sentence would be lost and the next ones joined over the hole. A flush drops everything queued, so nothing is interrupted while one sentence that may not be is still to be played. |
| Barge-in by a finished utterance | Two words of a partial stop the sentence, as the table says. A finished utterance of one word ("Nein") stops it too: the agent takes the answer instead of talking over it. |
| What the caller did not hear | Before the caller's words reach the core as a turn, the session reports the sentences they had not heard to their end (`on_unheard`): those a barge-in cut off, or all of an answer that had not begun to play when they spoke (it plays on). A sentence the line reported as played counts as heard, one cut in its middle as unheard, as how far it got is not known. The core keeps in `last_say` only what was heard, or nothing, and the rest in `unheard_say`, which the model gets as such; a read-back cut off is no read-back (rule 3, Codex PR #291), but only by spoken words: keys report it as typed (`by_key`), which leaves a read-back heard as it was (Maxi on #1067 item 7, #1121). An answer to an allergy question the caller talked over is kept all the same, and a bare denial takes nothing back, as for words said into a protected sentence. `last_said` keeps the whole sentence, said again in full when the caller only stops the recording. By the time of the words, not of the report: keys count from the last one pressed, so an entry typed before an answer began and handed over after the keypad gap still reports it, and a final the ear reports only after the answer was played reports the sentences the line finished after the words ended. |
| Said while the core was working | An utterance that ended before the answer began to play is the next turn and does not stop that answer. If the answer is a read-back, the utterance is dropped like one spoken into it. |
| A sound without words | Speech the ear makes nothing of, and one too short to be speech (`stt_whisper.py` `MIN_SPEECH_SECONDS`), make no turn, but the session reports them (`on_unintelligible`), with whether the caller had heard the last sentence to its end: a group of a phone number may be as short as a click ("acht"), and the core does not join the next digits over it (#1104 L4). |
| Keys and the read-back | Keys pressed into a sentence that may not be interrupted are dropped, like an utterance. |
| An allergy said into such a sentence | Words said into a sentence that may not be interrupted make no turn, but an allergy among them (`escalation.arms_the_net`), what goes on with one named before ("Und gegen Kiwi auch.", #1120 (a)), or an answer to the core's question about one, reaches the core (`ConversationLoop.heard_over`, #1003). While a draft waits for its yes the words are taken as a turn after all: the draft is set aside, as for an allergy said after the read-back, the model drafts it again with the note and reads it out again, so the yes covers the note (rule 3, L13); a yes said into that new read-back is dropped like any other. While a remedy offer waits for its answer they are taken as that answer, which hands the complaint to the team: a rule is offered only in a call that never spoke of health. Into any other such sentence (the AI disclosure, a dish offered, a question for the number) and into the last sentence of a call the guest hears nothing new, and the sentence is kept for the safety net of every later draft and the kitchen marker of the call's cards, the ones written when the call closes too. A bare denial said into the question takes nothing back. |
| Keys without end | An entry is handed over at 20 digits whatever the gaps, so a key every two seconds cannot keep a call from ever reaching a turn. |
| The caller may answer now | When the line reports the last sentence queued as played, and the call is not ending, the session tells the ear (`Ear.listen`). An ear whose speech detector grows dull on a quiet line takes a fresh one there and only there: made fresh while the agent speaks, it heard the agent's echo on the caller's line, and the echo carried a "Ja" said inside the read-back past its end (§12). |
| Silence | The session reports it once per silence (`on_silence`); the handler asks "Sind Sie noch da?", then "Ich höre Sie leider nicht. Sind Sie noch dran?", then says the farewell and hangs up. While a phone number is half said, the core's question about it is put again instead, alone: a "Ja" to "Sind Sie noch da?" in front of it would answer it. Asked whether a short number said in one go is whole, a silent guest has said all of it, and the turn it came in gets its answer (#1104 L4). **A yes to one of these questions confirms nothing** (hard rule 3): the question is now the last thing the guest heard, so the core reads the draft out again first. A guest who stays silent books nothing. **A line that brings no audio of the caller at all** (no frame, or only digital zero, by the time a silence passed) ends the same way and is not handed to the team (Maxi, 11.11.2026, #651): the caller may simply be muted, and a fault on the caller's side must not cost the team a ring. The session reports it with the end of the call (`SpeechUsage.no_caller_audio`), the handler writes `calls.line_note = no_caller_audio`, and the monitor raises an alarm once the last `ALARM_NO_AUDIO_CALLS` calls all carry it (§5). Room noise without a word is an ordinary silent guest and gets no note. **Line noise and a lone `#` do not move the silence** (#675): what the ear reports without speech energy, and a hash that hands nothing over, leave the deadline where it stood, so bursts closer than `VOICE_SILENCE_SECONDS` cannot keep a call on the AI leg past `max_call_seconds` without a turn. Every other way a call stays open is a turn or a silence, and the core checks the limit on each turn and ends the call at the third silence. |
| Speech without a transcript | Once is a cough; twice in a row is a failure of the ear and goes to the team. |
| The line does not report the end of playback | After the length of the audio plus 5 s it is a failure of the call and goes to the team. Whether the caller heard the sentence is not known then, so a read-back never counts as heard (Codex PR #286). A transfer that waited for the report happens all the same. A hangup that waited does not: the session ends as failed, so the dialplan rings the team instead of taking a farewell nobody may have heard for a finished call. |
| The mouth does not finish a sentence, or makes no audio | Each sentence has a deadline of 10 s; an engine that hangs is a failure like one that raises, and does not hold the one worker of the call (Codex PR #286). So is an engine that returns no audio without an error: queued as it is, the line would report a read-back as played that nobody heard. A sentence without words is not spoken at all and is no failure. A mouth that failed is not asked again on that call: the outage sentence is skipped, so the transfer does not wait a second deadline. The ear's `feed` must not wait for its engine at all: an adapter whose engine blocks runs it on a thread of its own. |
| The caller speaks, and no word is known yet | The ear reports it as a partial, with an empty text where the engine has no partial transcripts, at least once a second. Silence is counted from that, so a long order is not answered with "Sind Sie noch da?" in the middle of it. Speech without words stops no sentence. |
| When playback begins | When the audio is on the line, not when the sentence was asked for: what the caller said while the mouth was working is the next turn and no barge-in. The same holds for a partial and for a key: what is older than the answer on the line stops nothing. A partial counts by the time of its audio, not of its report, because the ear may lag and audio may have waited in the queue. |
| The line does not answer | The line must not block: every method of `Line` hands its command to the telephone system and returns. The session cannot bound a call to the line itself the way it bounds the mouth: a command it gave up waiting for could still be carried out later, a hangup while the dialplan is already ringing the team (Codex PR #286). An adapter whose transport can stall bounds and cancels its own commands and reports a lost leg as closed; that is a requirement on the media adapter of T-1.11. |
| A silent line and the tenant's call limit | A caller who never speaks is asked twice and let go by the silence rule, after three silence timeouts. The call limit (`max_call_seconds`) is checked where a turn begins, and its handover to the team is for a call on which somebody speaks; a line on which nobody does is ended, not handed over. With a limit shorter than three silence timeouts the silence rule ends the call a little after the limit. |
| A failure the core does not answer | If the core neither transfers nor hangs up after a failure, the session ends as failed instead of staying on a line it no longer listens to. |
| An answer that was already waiting | The guest says the order and "Ja" in one breath, and the worker is still on the first sentence. By then the core has "said" the read-back and counts it as heard, while the guest has not heard a word. So what the core asks for in a turn is carried out before the next queued event: the read-back protects itself first, and the waiting "Ja" is dropped like one spoken into it (Codex PR #286). |
| The worker is late | A key, an answer or a report from the line that arrived in time counts as in time, however late it is looked at: timers run up to the time of the next queued event, not to the clock. Two keys a second apart stay one answer after a slow turn, and a report that waited is no lost report. |
| The ear begins an utterance and never ends it | A partial says that the caller is speaking; the finished utterance has to follow within 10 s of the last partial, and within 60 s of the first, or it is a failure of the ear and the call goes to the team. The second limit is for a detector stuck in "speech": the tenant's call limit is checked when a turn begins, and without an end of the utterance no turn would. From the first partial to the final no silence is counted, also when playback ends in between. A final that is dropped (noise, nothing understood, said into a read-back) starts the silence anew. So a call that is open always waits for something with a deadline: playback and its report, an utterance and its end, a key and the gap, or the silence (Codex PR #286). |
| A hangup on a call whose voice failed | Never carried out, whoever asked for it and when: if the farewell cannot be spoken, the hangup behind it would drop the caller. The core's transfer takes the call, or the dialplan. |
| A transfer and a hangup both asked for | The first one stands, except that a transfer replaces a hangup that still waits for its sentence: a failure during the farewell goes to the team. |
| The session itself breaks | Nothing is hung up; the core logs the call as a failure, and the dialplan rings the team. The session reports the end as failed (`line_failed`): the dialplan rings only after that log is written, so it waits no longer than the bound of a turn (#674). |

Not in the session, by design: the end of an utterance. That is the ear's (`Heard(final=True)`),
from an engine's own endpoint or from the silence detector of its adapter; the orders run of
13.10.2026 says that silence must not be shorter than 700 ms (§11), and the adapter of T-10.5 waits
for 704 ms (§6), unless `VOICE_TURN_END_SECONDS` (§7, #1104 L4) shortens it in dev or test (19.12.2026: no gain, docs/22); elsewhere `voice` does not start with less. The silence timeout and the sample rate are arguments of the session; the timeout
is `VOICE_SILENCE_SECONDS` (§7).

**Built with T-1.11 (14.10.2026): the line on Asterisk's media channel** (`MediaLine` in
`adapters/asterisk.py`, one per connection). What it does was seen on the wire first, with a
capture endpoint against Asterisk 22.10.1 and again 22.11.0 (frames, recorded on 22.11.0, in
`api/tests/fixtures/asterisk_media_*.jsonl`, §11):

| Topic | As built |
|---|---|
| Which call a connection is | The dialplan sets `__VOICE_CALL` (the caller's channel id) and `__VOICE_CALLER`; the media channel inherits them and `MEDIA_START` reports them. `voice` makes the session only then, and refuses a connection that names no call or a call that is live already. Not URI parameters of `v()`: Asterisk 22 can hand them to another call's connection (issue #2194, no fix; on 22.11.0 a later call without `v()` carried an earlier call's parameters, 10 of 10), and Asterisk logs the dial string with them when `voice` cannot be reached, the caller's number included (Codex on PR #297). In 100 calls placed ten at a time each connection got its own call. |
| Answering | Dialled with `n`: the channel is not answered until `ANSWER`, which the first sentence sends, and with `r`: the caller hears ringing meanwhile, which the media channel does not signal itself (#1182). With a model warm-up (§4, "The model server sleeps") that sentence waits for the model, at most until 6 s after the call arrived, so the caller hears ringing while a sleeping model loads (#1182). A call the core hands to the team before a word is never picked up by us; the caller hears ringing until the team answers (recorded: `NOANSWER`, the caller's channel still ringing). |
| When a sentence was heard | Each sentence is followed by `MARK_MEDIA`; `MEDIA_MARK_PROCESSED` for it is the session's `played`. `QUEUE_DRAINED` is not used: a "drained" for one sentence can arrive after the next was queued, and a read-back would count as heard before it played. |
| A full queue | Asterisk keeps about 1000 frames (20 s). Recorded: 25 s sent at once, the queue full at 1020 frames, the rest dropped without a word and the mark behind it reported at 20.5 s. So the line keeps at most three messages of audio (about 6 s) unplayed at Asterisk, each acknowledged by a mark of its own, and holds the rest back; the mark of a sentence goes out after its last audio. |
| Barge-in | `FLUSH_MEDIA`; recorded: marks queued before it are never reported. What the line held back is dropped with it. |
| Transfer and hangup | The media channel has no transfer. The line records the ending for the dialplan ("hangup" or "transfer <number>", the number checked for digits) before it sends `HANGUP`; `Dial` goes on (`g`) and the dialplan asks `/calls/{id}/ending`. Only "hangup" ends the call. |
| A connection that stalls | A frame Asterisk does not take within 2 s closes the connection and tells the session at once (the requirement of the row "The line does not answer" above): a failure of the voice layer (`broken`); a send into a connection Asterisk already closed is a caller who hung up. Without an ending the dialplan rings the team. |
| What Asterisk logs | The call's id and the kind of ending ("hangup", "transfer"), never a number: neither the caller's nor the team's, which can be somebody's own mobile (Codex on PR #297). |
| A frame the line does not understand | A failure of the voice layer (`CallSession.broken`), not a caller who hung up: the call log says so, and without an ending the dialplan rings the team. |
| Access | `/media` and `/calls/{id}/ending` want the media token as the password of Basic credentials, which is how Asterisk sends `username` and `password` of `websocket_client.conf` (recorded). A refused connection fails `Dial`, and the team rings. |

**Built with T-11.3 (02.11.2026): the recording, off behind `RECORDING_ENABLED`** (docs/09 L2, L11, U1). Nothing has run on a real call: the setting stays off until the team's written consents are signed. Drilled on the stand-in for the router (§5).

| Topic | As built |
|---|---|
| Off | While `RECORDING_ENABLED` is false no question is asked, the greeting ends on "Was kann ich für Sie tun?", mode `shadow` hands the call on before a word, and nothing is written. `Lines.start_recording` holds the same gate a second time. |
| The question | U1 word for word (`agent/recording.py`), its number from `RETENTION_RECORDING_DAYS`, in the place of "Was kann ich für Sie tun?" in the first sentence, behind the AI notice and the privacy pointer. Like every first sentence it may not be talked over, so a yes counts only to a question heard to the end. Only in `overflow`, `primary` and `shadow`: `paused` and a call above the limit go to the team without a word, as ever. |
| The answer | `consent.recording_answer`: the strict yes of `is_yes` with the words of a consent ("Ja, ich bin damit einverstanden"). "Nein", "Lieber nicht", "Nein, das möchte ich nicht", "Nein, auf keinen Fall", "Aufnahme stoppen" are a no, and so are "Aufnahmestopp", "Hören Sie auf, mich aufzunehmen", "Nehmen Sie das nicht auf", "Keine Aufnahmen" and, while a recording runs, "Ich widerrufe meine Einwilligung" or "nicht mehr einverstanden" (`stops_recording`, also mid-call). The question asked back ("Bin ich damit einverstanden", its mark often lost in recognition) is unclear; "Ja, bin ich" is a yes. Anything else is unclear, silence too, and unclear is no consent; keys are no "ja". Each goes into `consent_log`, the question word for word. A hangup on the question writes no row: nothing was answered (in mode `shadow` it leaves a callback card, see that row). |
| A call the AI takes | The core answers, without the model (`loop.run_turn`). On a yes: the row (`domain/calls/recordings.py`), then `start_recording`, the way to stop said, "Was kann ich für Sie tun?"; that turn is played to the end, so the way to stop is never talked over (L2). On a no the last sentence alone; a no with a request in it ("Nein, nicht aufnehmen. Ich hätte gern einen Tisch") is logged as the no, and the sentence goes on to the core (`consent.bare_recording_answer`). An unclear answer is not asked again: the sentence goes to the core as the guest's first turn. In both cases without the answer in front of it (`consent.after_recording_answer`, #526): "Nein, ich bin unzufrieden, das Essen war kalt" reaches the core as "ich bin unzufrieden, das Essen war kalt", so a no to the question is no doubt for the rules of a complaint (D19) and a yes to it no yes to anything else. The session writes one WAV file (`telephony/recording.py`), 16 kHz, 16 bit, the caller left and the AI right, from the yes on. The media channel has no command to start a recording on the telephone system in the middle of a call. |
| The handover | The file ends when the transfer is queued (`_queue_ending`), before the team rings, and the line says `transfer`, so nothing of the team leg is recorded (L11, U5). Also on the outage path. |
| Mode `shadow` | No core runs: the handler takes the answer and the call goes to the team whatever it is; "Sind Sie ein Mensch?" gets its truthful sentence first (L1). On a yes the ending is `record <number>` instead of `transfer <number>`. The session tells the line so only with the transfer: "Aufnahme stoppen" said into the way to stop or the sentence before the handover is heard (row below, #522), withdraws the row, and the leg goes out as a plain `transfer`. Only that word sets it, the dialplan dials it like a transfer, also through the list check, and starts `MixMonitor` with `b`: nothing of the ringing, and only an empty file of a leg nobody answers. It is written as `/recordings/${UNIQUEID}.wav`, the name of the `recordings` row. Asterisk writes it: `voice` is off the call. **A caller who hangs up before the team rang** (Maxi, 03.11.2026, #252 no. 9): the question and the sentences behind the answer take about 20 to 30 s in which nothing rings, and a caller who leaves inside them would be a count and nothing more. The session reports such a caller (`on_call_ended(caller_hung_up=True)`: the leg was gone before the line had the transfer), and the handler writes a callback card under the caller id (`callbacks.team_missed` with `rang=False`: "Aufgelegt, bevor das Team klingelte.", reason `out_of_scope`, outcome `callback`), at any hour, since `shadow` rings the team at any hour (D25). A withheld number leaves no card, and the call stays `abandoned`. A leg closed before our first sentence is no such caller and leaves no card (#652): the dialplan closes a leg that says nothing for 10 s and rings the team (§5), and a caller who gives up while it still rings looks the same to `voice`; the call log shows `abandoned` for both. Once the line has the transfer the team leg is the dialplan's: a leg nobody answers is its report (§5), and a caller who hangs up while it rings leaves none (§12). The team is rung no earlier than before, and `primary`, `overflow` and `shadow` without the setting are unchanged. |
| "Aufnahme stoppen" on a call the AI takes | Read by the core before anything else (`consent.stops_recording`, generous on purpose: a stop wrongly heard costs a recording; ordinary words count too, "Einwilligung zurückziehen", "Ich widerspreche der Aufnahme", "Bitte keinen Mitschnitt", "Schalten Sie die Aufnahme ab", #1130 finding 17). The file is closed and deleted at once, a `no` goes into the log with the question `Aufnahme stoppen`, the row gets `withdrawn_at`. The call goes on: "Die Aufnahme ist gestoppt und gelöscht." and the sentence the guest had not answered, a read-back word for word, which still waits for its yes. A sentence with more in it goes on as a turn. Said into a sentence that may not be interrupted it is no turn and the sentence stands, but the session hands it over (`on_talked_over`), so it does not get lost like an answer would; since #970 on every call, where the handler also notes an allergy among the words for the kitchen marker of a missed team leg, and takes nothing else. The notice then is the last sentence heard: an "Okay" to it confirms no read-back and consents to no allergy note, the draft is read out again. Said into the farewell or the sentence before a transfer it holds as well (#522): while the hangup or the transfer waits for that sentence, the session still feeds the ear on a recorded call and hands over only a finished utterance (`on_talked_over`); the core takes a stop and nothing else (the handler notes an allergy among the words for the missed-leg card, #970), nothing is said behind it, and the file goes also when the tape ended at the handover. An ear that fails then costs the ending nothing, only a stop is not heard any more. A stop the ear finishes only after the last sentence was played, or said after the line is gone, is not heard: it goes the way of docs/09 §2. |
| "Aufnahme stoppen" on a team leg | No ear listens there. A team member, or the caller, presses `*7` (`features.conf`, set only on a recorded leg). The dialplan stops `MixMonitor` and deletes the file itself, so it holds with `voice` down (`TrySystem`: under `System` a shell that cannot run hangs up the channel, the live team leg; the file then goes with its row by the job), and asks `POST /calls/{id}/recording/stop` to log the withdrawal. `*7` from the caller's side runs on the team's channel, where there is nothing to stop: the file is deleted all the same, and what is still written goes into a file that is gone. Drilled with the stand-in's `SendDTMF`; the keys of the pilot's telephones through the router are not tried yet. |
| The folder | The volume `recordings`, mounted by `voice`, `asterisk` and the dispatcher, in no backup. `render.sh` gives it to `RECORDINGS_UID` (10001, the user of `voice` and the dispatcher) with the group of Asterisk, mode 2770, at every start; when that fails the telephone starts all the same. The Compose files set that uid, not `.env`: any other one breaks every deletion of the job (#252, audit of 02.11.2026), and the drills set their own user. The row comes first, so no file exists that the job cannot find. Expiry and a late delete are the daily job's (docs/03 Löschkonzept); a row still there a day past its period, or two of the job's passes (at least two hours) after a withdrawal, raises the operator's alarm "Recordings not deleted" once a day (`api/jobs/monitor.py`, docs/09 §2). The volume lies on the host's disk, next to the database's, and has no size cap: below `RECORDING_MIN_FREE_MB` free on it (2048, the room Postgres's write-ahead log takes by default and then some) a yes records nothing, measured before the row, for a call the AI takes and before the dialplan is told to record a team leg. A recording already running is not cut, and a team leg gets no time limit: it would cut a live call. |
| A recording fails | Never the call (rule 5). The log or the row cannot be written, or the disk is nearly full: nothing is recorded, the session is rolled back, and the call goes on; the guest hears the sentence of a no, nothing about a recording, and in `shadow` the team rings as on a no. The yes stays in `consent_log`. The folder is missing or the file fails: the file goes, the row expires, the call goes on and its core is not told. A withdrawal whose log fails stops and deletes all the same. |

---

## 5. Outage map (hard rule 5)

| What fails | Who notices | What rings the team |
|---|---|---|
| `voice` is down or refuses the media connection | the dialplan, which asks `/media/ready` with the media token before it dials `voice` (#768) | the dialplan dials `TEAM_PHONE` of `.env`: it never asked `voice` for the restaurant's number (#835, below) |
| A crash in the middle of a call, or a transfer asked for by the core | the dialplan asks `voice` after the leg ends; only an explicit "done" hangs up. A crash leaves the call log open: the dispatcher closes it as `error` once the call is `max_call_seconds` plus 10 minutes old (#545) | the dialplan dials the team number |
| Model, database, a tool | the existing paths in `agent/loop.py` and `telephony/handler.py` | `TelephonyPort.transfer`, to the team number of the day once the routing was read (#674). The key terms for the ear are best effort: their failure changes nothing the caller hears. A caller id longer than 40 characters counts as withheld, not as a reason to refuse the call |
| A Docker network between `voice` and Asterisk or the database is cut | the dialplan, Asterisk's pings, or the timeouts of the phone line's database sessions (§6) | the dialplan dials the team number |
| The team does not pick up | the dial status | the team number next, then `TEAM_PHONE`, each number once (T-10.13, #835, below); at both: callback card for the team, and a caller the AI answered hears that the restaurant calls back, or to call again when no card could be written (T-10.8); a caller who hangs up before a leg answers: the card too once the team rang 5 s (`h`, #888 round 3, #1062) |
| The recording: the question, its log, the row or the file | `agent/recording.py`, the session | nothing has to: the call goes on without a recording, and in mode `shadow` the team rings as on a no (§4, T-11.3) |
| The caller hangs up in mode `shadow` with the recording question, or on the sentence before a transfer of the AI, or on the outage sentence of a failed turn, before the line has the transfer | the session (`closed`), the handler | nothing can: a callback card under the caller id instead, with the card the core wrote for the handover, none for a withheld number; the call is logged `callback` or `abandoned`, never `transferred` (§4, #252 no. 9, #674); the outage sentence's call stays `error` and gets its card too (#741), which names the bookings of the call that stand, from the database, as every card does (#743 follow-up, #764). Only on a call we answered: a leg closed before our first sentence is the row below or a caller who gave up while it rang (#652), which `h` reports from the ringing of `VOICE_LEFT_MIN_RING_SECONDS` on (#1182, §5 above) |
| `voice` takes the call and says nothing for 10 s (a slow start of the call, a mouth that hangs; a model warm-up holds the first sentence at most until 6 s after the arrival, `RING_SECONDS`, #1182) | the dialplan: its `Dial` to `voice` gives up, our leg is closed | the dialplan dials the team number. The call log shows `abandoned`: `voice` cannot tell this from a caller who gave up while it rang (#652) |
| No audio of the caller reaches `voice` (one-way audio after a tunnel, NAT or firewall change; from here the same as a muted telephone) | the session, per call: the note `no_caller_audio` in the call log. The monitor: the last `ALARM_NO_AUDIO_CALLS` (3) calls all carry it, a push to the operator at most once a clock hour (#651) | nothing, by decision (Maxi, 11.11.2026): each call is asked twice and ended as a silent one. The operator's push is what ends the fault. Measured in the drill (13.11.2026, Asterisk 22): a caller leg that sends nothing (the router's `Wait`) leaves the note on the call, so the session sees no frame or zero frames, and the same on a line whose RTP is blocked in transit: the drill sets an iptables DROP rule on the AI telephone's media ports (10000 to 10039) while the caller plays a tone, 283 packets dropped, the call ends as a silent one with the note and the team does not ring (14.11.2026, #651) |
| The media connection breaks while a transfer waits for its sentence | the session: the sentence is dropped, the core is told and logs the call as `error` | the session performs the transfer that waited at once (#652); if the line refuses it, the dialplan dials the team number |
| Asterisk or the whole machine is down | test phase: the router, the AI telephone is simply not registered. Operation: the trunk | test phase: the team telephones ring as before; on the pilot's router they do not, since only the AI telephone is assigned to the test number (wire run 14.11.2026). Operation: the trunk's forwarding rules, shown again on the trunk (T-10.12) |

**Test number.** In the test phase every row of this table is tried on a number customers do not call, with a team telephone assigned to that number next to the AI telephone. The main number stays untouched until operation.

**A team number changed during a call** (#683). The agent's handover (`transfer_to_team`) reads the number from the database at that moment, so a change on the tablet reaches it. The legs `voice` dials on its own, an outage (`_fail`) and the shadow leg, read the number again when they dial (#710), once, in a savepoint bound by the line's 2 s statement limit; on the outage path the sentence goes out first: inside a turn the session would keep it until the turn returns, behind the read, so `_fail` asks the line to speak what was said so far at once (`TelephonyPort.speak_now`), and the read runs while the caller hears the sentence; the transfer waits for the end of the sentence anyway, so a slow read delays the transfer only by what it outlasts the sentence, never the words (#754 follow-up). An outage of a database that does not answer (connection lost or refused, a statement, lock or pool timeout) skips the read (#764), and so does every later outage hand-over of that call, after a turn or a read that met it; a constraint or data error comes from a database that answers and is read again: a voice that fails on the outage sentence brings the call to `_fail` a second time (#926). When the read fails or is skipped (the database is the outage) they use the number read at the start of the call, so they work when the database does not. A change in the middle of a call whose database cannot be read rings the old number; if that does not answer, the fallback number and then the missed-call card follow, and no call is lost (rule 5).

**Which number the dialplan's own legs ring** (#835, #861). Where the table says "the dialplan
dials the team number": after its probe (`/media/ready`) the dialplan asks `voice`, `GET /team`
with the media token, for the number the team is at now, `team_phone_at` (today's while it
holds, else the standard), and keeps it as `TEAM` only when it is on its list (`TEAM_PHONE` and
`TRANSFER_TARGETS`, exactly as written: the list the staff choose today's number from, #252
finding 3). Every leg the dialplan dials on its own rings `TEAM`: `voice` crashed, frozen or
silent in the call, an ending that is no transfer, or a transfer to a number off the list. A leg
nobody took is followed by one at `TEAM`, then one at `TEAM_PHONE`, each number once, then the
callback card. `TEAM_PHONE` of `.env` rings first only where `voice` could not name the number:
`voice` down, refusing the media token or frozen when the call comes (it is never asked, a cut
network included), the database down at that moment (`voice` answers nothing), or a team number
that is not on the list. So `TEAM_PHONE` stays a number the team answers; when the standard
number moves for good, the operator changes it in `.env` as well. A change during the call is
followed (#861): the dialplan asks `/team` again before each leg it dials on its own, after an
ending that is no transfer to a listed number and after each leg nobody took (one subroutine,
`teamnow`). An answer that is empty or not on the list keeps the number `TEAM` had, so a `voice`
or database that fails in the call leaves the number of the call's start, never none (rule 5).
A number named after the change is one not tried yet, so it rings even after the old number was
tried; each number still rings once. Never asked on the way to `unreached` or after it: the
probe failed (nothing to ask) or the media connection failed a moment after `voice` named
`TEAM`. Not asked either when the question for the ending ran into its 2 s (`voice` frozen or
the network to it cut), so the rows above keep their times. An empty answer is the last
question of the call: a `voice` down or its database down (whose connect timeout is 2 s itself)
costs the caller one wait of up to 2 s, not one before every leg; a killed `voice` fails at once
(the team rang 0.4 s after the kill, below). Checked on the pinned Asterisk 22.11.0 with a
stand-in `voice` and team legs that fail (18. and 19.11.2026): a number changed during the call
rang next, also after the real steps behind the Dial; an empty answer, a JSON error, a number
off the list and a `voice` that is down kept the start number; an ending question that ran into
its 2 s and a failed probe asked nothing more; every chain ended with the card. Drilled in "the team at today's number" (§5 drills below), without a change
during the call.

**`TEAM_PHONE` in E.164, today's number to the end of the business day** (#861). The list compares
as written, and the staff choose and store numbers in E.164 only, so a `TEAM_PHONE` written
nationally (`0721...`) was a standard the staff could never go back to once a number of their own
held; no process starts on another form now (`config.py`), and a new tenant takes no team number
outside it (`provision`). A number the staff set for today holds to the end of the business day,
05:00 (`core/time.py` `DAY_STARTS_AT`), not to closing, by choice (Claude's choice, awaiting Maxi):
transfers, these legs and the callbacks ring the team after closing too, and the number the staff
chose because the standard phone is away should ring there until the night is over; a closed date
has no closing, and closing moves when the date's hours change; the check card and its push are the
business day's. The limit: a service past 05:00 (a window 22:00 to 06:00) returns to the standard
at 05:00 in the middle of it, and a number set in that tail belongs to the next business day and
holds through it. No pilot case; the staff set it again in one tap.

**Loop guard.** The team number must never be forwarded to us. `voice` refuses to start when the
team number is one of its own inbound numbers, the dialplan rejects a call from its own number, and
one line test proves it: software off, call the main number.

Everything in this table is the intended behaviour. T-10.2 turns each row into a measured one.

**Built and drilled on the workbench (T-1.11, 14.10.2026).** The dialplan of
`deploy/asterisk/conf/extensions.conf` dials `voice` with 10 s to answer and a backstop of 3600 s
on the call; a `voice` it did not reach is not asked for an ending; the team is dialled at the
number of the ending when that is `TEAM_PHONE` or on `TRANSFER_TARGETS` (T-10.13, below), else at
the team number `voice` named last, `TEAM_PHONE` of `.env` without one (#835, #861, above). The loop guard is built in two of its three
parts: `voice` refuses to start when the team number (in the database or in `.env`) is
`VOICE_NUMBER`, `asterisk` refuses to start when `TEAM_PHONE` is that number (else every call
the dialplan sends to the team would come back and be dropped), and the dialplan refuses a call
from that number and never dials it as the team, in the forms +49..., 0049... and 0....
`asterisk` also refuses a `TEAM_PHONE` it could not dial and a `VOICE_NUMBER` that is not a German
number in E.164, so an outage never ends at a number that does not exist.
The line test with the software off is T-10.2's, at the router. `python3 -m scripts.voice_drill`
drills it against a stand-in for the router (§10); times are from placing the call (the kill for a
crash) to the team telephone ringing, on the kit's monotonic clock, which polls the logs every
0.25 s:

| Drill | Result on 14.10.2026 |
|---|---|
| `voice` killed in the middle of a call | the team rang after 0.4 s |
| Mode `paused` (the core sends the call on before a word) | the team rang after 0.2 s; the AI never answered |
| `voice` stopped | the team rang after 5.2 to 5.5 s, almost all of it the name lookup of a stopped container in WSL (§12) |
| `voice` frozen (its process paused: it takes the connection and answers nothing) | the team rang after 4.4 s, twice the connection timeout for the handshake. On Asterisk 22.10.1 it never rang: the handshake read had no timeout (issue #1979, fixed in 22.11.0), so the pin is 22.11.0 |
| `voice` freezes in the middle of a call | the team rang 8.2 and 9.6 s after the freeze in two runs: two pings of 2 s without a pong close our leg (`enable_pingpongs`, 22.11.0 and later), then the dialplan's question to the frozen `voice` fails after 2 s. Without the pings the team had not rung after 40 s; only the backstop of an hour would have ended the call |
| Database stopped | the outage sentence, the team rang after 8.3 s (the same lookup, for `db`) |
| A turn of the core with the model down | the core hands over: the team rings, or, outside the opening hours, a callback card and goodbye; nobody is rung then (Maxi, 20.10.2026). A caller whose number is withheld is asked for one first, by the core without the model, also when the call is past its limit or the model too slow (#652); only a caller who gives none hears to call again later |
| A silent caller | answered, asked twice, goodbye and our hangup after 6.5 s (2 s silence in the drill); the team does not ring; the call carries `no_caller_audio` (#651) |
| The caller's RTP blocked in transit (a tone is sent, none of it arrives; iptables DROP on the media ports, set by a sidecar with `NET_ADMIN`) | as a silent caller: asked twice, goodbye and our hangup after 6.6 s, the team does not ring, the call carries `no_caller_audio`; the drill counts the packets dropped (#651) |
| A call from our own number | refused, nobody answers, the team does not ring |

**Hardened after the audit of 15.10.2026 (T-10.13, 19./20.10.2026, #252 findings 1 to 3).** Before,
the dialplan dialled any number `voice` named, and a team leg nobody answered ended the call
although `TEAM_PHONE` might have worked; and Asterisk took an INVITE from any address on the
network whose From user was the endpoint's name, `access`, without a password (shown in the drill
on the old configuration: `100 Trying`, `200 OK`). Now:

- The dialplan dials only numbers on a list from the environment: `TEAM_PHONE` and the optional
  `TRANSFER_TARGETS` (comma-separated, compared exactly as written, so `service_config.team_phone`
  has to appear there in the same form; the api reads the same list, and the staff choose today's
  team number only from it, #570 b). Any other number, from a database row somebody changed or
  a `voice` that is no longer ours, is never dialled; the team rings at the team number instead (#835), and
  the log says "transfer to a number not on the list", without the number.
- A leg at another number of the list that nobody takes is followed by one at the team number, then
  one at `TEAM_PHONE`, each number once (#835): busy,
  refused, not reachable as far as the network says so, or 30 s without an answer. The caller hears
  ringing meanwhile and never the network's early media (Dial option `r`), so an announcement that
  the number cannot be reached does not make the caller hang up before `TEAM_PHONE` is tried. **A mailbox that answers is an answer:** a listed mobile whose mailbox picks up within the
  30 s keeps the call, and `TEAM_PHONE` never rings; SIP cannot tell a mailbox from a person. So a
  number on the list has no mailbox, or its forwarding on no answer is off (open point, §12).
  Unanswered at `TEAM_PHONE` too, the call becomes a callback card (T-10.8, below).
- SIP only from the access: an ACL refuses every request from another address, IPv4 and IPv6,
  before anything reads it, and the endpoint is identified by address alone (`identify_by=ip`; a
  global `endpoint_identifier_order` cannot do it, as Asterisk appends the identifiers it leaves
  out, so every endpoint needs `identify_by=ip`, kept by a test). The ACL takes addresses,
  not names, so `render.sh` looks `ACCESS_HOST` up once at the start: a name with `_sip._udp` SRV
  records counts with the servers they name, which the registration over our only transport, UDP,
  follows; its own A record is then used for nothing and stays out, as do servers for TCP and TLS
  (Codex on PR #340). A name without such records counts with its A records. A lookup that fails
  (timeout, SERVFAIL; busybox's `nslookup` answers NXDOMAIN or an empty answer when there are no
  records) stops the start, and the restart policy tries again: read as "no records", it would
  leave the A record alone in the ACL while the registration, once DNS is back, follows the SRV
  records (Codex on PR #340, checked in the image on 20.10.2026). So does an SRV server without
  an IPv4 address: left out, its calls would be refused once DNS answers for it again, and the
  image's `getent` (musl) exits 2 for a failed lookup and a missing A record alike. A trunk with
  an IPv6-only server would therefore never start; to check with the trunk (T-10.12). `permit` and `match`
  get the same list,
  which the container's output names. An access that moves to another address needs a restart of
  `asterisk`. Taking the A record alone would have refused a trunk's calls from the servers behind
  its SRV records while the registration stayed green (ultrareview of PR #340); a SIP trunk
  provider's registrar name with no A record at all, whose three SRV targets give six addresses,
  was checked on 20.10.2026 with the image's `nslookup`.
- A team leg goes where the access's SRV records say when it has them: the dialplan dials
  `ACCESS_DIAL`, which `render.sh` sets to the name alone then, and to the name with port 5060
  otherwise (a port makes Asterisk skip the SRV records and dial the A record, which such an access
  may not have; Codex on PR #340). **Not run end to end:** Asterisk resolves through its own
  `unbound` module, which recurses from the root servers and ignored a stub DNS on the workbench, so
  the SRV path rests on Asterisk's documented transport selection; the path without SRV records,
  the router's, is the one the drill runs. To check with the trunk (T-10.12).
- `render.sh` drops blanks, empty fields and `TEAM_PHONE` in any of its forms from
  `TRANSFER_TARGETS` (in another form the dialplan would ring the same telephone twice) and hands
  the cleaned list on to Asterisk; it refuses an entry that is not a number or is our own number in
  any of its forms (+49..., 0049..., 0..., and 49... without a prefix, which an access may dial
  too; the last for `TEAM_PHONE` as well, Codex on PR #340), a value with a line break, and an
  `ACCESS_HOST` without an IPv4 address.

| Drill | Result |
|---|---|
| `voice` hands the call to a number off the list | the dialplan logs the refusal, the team rings at `TEAM_PHONE` after 0.2 s, the number is never dialled |
| `voice` hands the call to a listed number that is busy | that number rings first, then `TEAM_PHONE`, 0.2 s after the call was placed; the list is given loosely, with `TEAM_PHONE` in its national form, so the drill also shows the cleaned list reaching the dialplan |
| An INVITE from another address on the network, From user `access` | refused with `403`, the ACL's answer; on the old configuration `100`, then `200`. Without the ACL, identification by address alone answers `401`, which the drill counts as failed |
| The same INVITE from a caller's number (#252 finding 12) | refused with `403`; the number is in no container's output afterwards. Asterisk logs the refusal with the sender's address and port only (`SIP ACL: Rejecting`, `did not pass ACL test`) |

**Built with T-10.8 (20.10.2026): a team that does not pick up.** A handover by the agent
outside the opening hours changes nothing: the core writes the callback card itself and nobody
is rung (Maxi, 20.10.2026). The outage paths (paused, shadow, `voice` down, a failure) ring
`TEAM_PHONE` at any hour, as before (rule 5). When nobody answers at `TEAM_PHONE`, the last leg:

- The dialplan reports the call to `voice` (`POST /calls/{id}/missed`, the media token, 4 s), by
  the call's id, no number; also after a leg that found `voice` unreachable, since a leg it took
  and lost before a word ends the same way and its row is there. `voice` writes the card through `callbacks.team_missed`: the call row is
  found by its line id after its log is closed (the newest of the last two hours), the number is
  the one the guest named in the call, kept in the process's memory at the handover, else the
  caller id, else that of an open card of the call; the reason is the transfer's, the text the
  core's card for the handover, else the reason's sentence, led by the kitchen marker when the
  guest spoke of an allergy in the call and the core's card does not lead with it (#956: a voice
  that fails mid-call leaves no card of the core). The process knows of the allergy from the
  core's turns, from the answer in mode `shadow` and from words said into a sentence that may not
  be interrupted (#970, `escalation.arms_the_net`; the core keeps the sentence too, #1003); into the sentence
  before a transfer or the outage sentence only on a recorded call, since the ear runs at an
  ending only for a stop (#522). Beside that memory, and so also when it has nothing (`voice`
  restarted in the call, or the report reached a process that never saw it, #969), a row of the
  call whose note speaks of the guest's health (`wishes.speaks_of_health`, a draft too) leads
  the card with the marker, and the note never reaches the card (L13); a read of the notes that
  fails costs the marker, never the card. An allergy said before any draft leaves no row and
  no marker after a restart. An open card of the call stays as it is (one per call), with or
  without the marker. `create_callback` adds the call's
  standing bookings from the database to either ("Bereits gebucht: ...", #743 follow-up, #764:
  every booking, also one confirmed before a new draft began); the outcome
  becomes `callback` whatever the log derived (an `error` stays). A busy team telephone answers
  within a fraction of a second, while our leg's log may still be written: both take the call's
  row, and `end_call` keeps an outcome set before it unless it logs an error. `voice` answers
  `noted` only once the card is committed, `none` otherwise (no number, no row, an error). An
  answer later than 4 s counts as none for the caller, and the card may still be written: the
  caller hears to call again and is called back too, never the other way round. The report
  first waits for a card of the call in writing (its key, at most the 2 s statement bound of
  `voice`, #1273), which can make it later; a wait that runs out writes no card and marks the
  call `abandoned`, and the writer's card lifts it to `callback` once it lands (#1287).
- A caller the AI answered then hears a sentence (docs/05 §6): that the restaurant calls back after
  `noted`, to call again after anything else. Asterisk plays it from a file `voice` renders with
  its own mouth at every start into the volume `announcements` (tmpfs, read-only for Asterisk),
  so the sentence is heard with `voice` or the database down too, and it follows the code.
  `STAT` guards the playback: a missing file would answer the call into silence (22.11.0).
- Nothing is played to a caller the AI never answered (paused, shadow, `voice` not reached): the
  call ends as an unanswered one does. A paused line still gets the card. A caller it answered
  heard it say who it is first (L1 of docs/09): the greeting, or, when the outage sentence is
  the first of the call (the database down at the start, a call the process does not know), the
  outage sentence with the AI notice before it (`SAY_OUTAGE_FIRST`, docs/05 §6).
- A caller who hangs up after the call was handed to the team and before a leg answered (#888
  round 3, rule 5): while a leg rings, between two legs, or before the first one rang. Asterisk
  runs the extension `h` of `[ai]` once the dialplan ends; it sends the same report with `left=1`
  and `waited`, the seconds since the first team leg's `Dial` started (`RINGFROM`, set once right
  before it, wall clock to the millisecond; 0 when no leg started, empty when one started and left
  no stamp). `voice` writes the card only when `waited` is at least `VOICE_LEFT_MIN_RING_SECONDS`
  (Maxi, 26.11.2026 on #1046 and #1032: 5 s, #1062): the team's only notice then, since its
  telephone shows only a missed call from our registration (T-10.2). A caller gone sooner (a wrong
  number, a one-ring call) leaves no card and ends as before #1046. The same for a caller who
  hangs up while the AI's own leg still rings, `voice` holding its answer for the model (#1182):
  that `Dial`'s status is `CANCEL` before anything was handed on, `h` adds `ai=1`, `waited` counts
  from `AIFROM` (stamped right before that `Dial`), and the card says the caller hung up before
  the team rang (`SUMMARY_HUNG_UP`). Checked on the product's Asterisk 22.12.0 image with a stand-in
  `voice` that takes the media connection and never answers (§11, 12.12.2026). The time
  is measured in the dialplan, the only place that knows when a leg started, also for a call
  `voice` never answered, and from the start of the `Dial`, a little before the leg rings, so it
  errs toward a card; only a wall clock stepped back during the ringing shortens it. A `waited` that is missing, not a number,
  negative or not finite counts as rung (rule 5). The card reads "Ans Team weitergeleitet, der Gast
  hat aufgelegt, bevor jemand abnahm." instead of that nobody answered. `HANDED` is set where every
  path leads to the team (right behind the AI's own hangup, and in `unreached`), and there the AI
  leg's `DIALSTATUS` is cleared, so its `ANSWER` never reads as an answered team leg; `missed`
  marks it reported. So `h` reports once, never after an answered leg (`ANSWER` stays), and never
  for a call not handed to the team: the AI's own hangup, a caller gone in the AI's leg (where
  `voice` decides on a card itself, #252 no. 9), the loop guard. Nothing is played. A caller gone
  while the dialplan asks `voice` for the ending (milliseconds, at most 2 s) leaves no card either.
  Calls with a card end as `callback` (or `abandoned` without a number) instead of `transferred`,
  so the operations figures count them as missed; one gone sooner than the threshold stays
  `transferred`, as before #1046. Run with the dialplan harness on 22.11.0 and on the
  own 22.12.0 image (25.11.2026), through the real path from the AI leg on with a stand-in
  `voice`: a caller gone while the team rang, and one gone during a slow `/team` question before
  any leg, one report each with `left=1`; an answered leg and the AI's hangup, none; a busy leg,
  then one that rang out, `missed` reports once without `left`. The threshold ran on 22.11.0
  (27.11.2026, #1062) with the branch's own router behind it and a leg that rings and never
  answers: gone after 1.5 s and 4.5 s of ringing, and during a slow `/team` question before any
  leg (`waited=0`), no card; after 6.5 s, and 2.5 s into the second leg after the first rang out
  (`waited` 32.5, counted from the first leg), the card; with the stamp removed from the
  dialplan, an empty `waited` and the card. In the workbench drill since 27.11.2026 (#1045):
  the caller's side of the router's channel hung up while the team telephone rings, after the
  threshold and a second after the ring.

| Drill | Result |
|---|---|
| The team telephone is busy after the core handed the call over | `noted`, one card under the caller's number, outcome `callback`, the caller hears that the restaurant calls back |
| The same on a paused line | the card, nothing played, the call never answered |
| `voice` is stopped while the team telephone rings unanswered | no card, the caller hears to call again, from the file |
| The caller hangs up while the team telephone rings, 8 s after the ring (134) | `h` reports once, `waited` 8.6 s, `noted`, one card under the caller's number, outcome `callback` |
| The same 1 s after the ring (135) | `h` reports once, `waited` 1.3 s, `none`, no card, outcome `transferred` |
| The files Asterisk plays | hold the code's two sentences |

**Built with T-9.8 (02.11.2026): separate networks, and a cut one.** Asterisk stands on
`telephony` with `voice` alone and the database on `backend`, which is internal in production
(docs/13 §3). Networks bring a way to fail no row above had: a stopped container refuses or leaves
the name lookup, a cut network takes the packets and answers nothing, so no FIN and no RST reach
anybody. The drill file keeps the production layout, and the drills cut `voice` off with `docker
network disconnect`, without touching either container:

| Drill | Result |
|---|---|
| `voice` cut off from Asterisk before a call | "voice not reached", the team rang after 5.3 s |
| `voice` cut off from Asterisk in the middle of a call | Asterisk's pings notice, as for a freeze; the team rang 8.4 s after the cut |
| `voice` cut off from the database in the middle of a call, inside the opening hours | the caller's keys start a turn that finds a silent database, "call failed, handing it to the team", ending `transfer`; the team rang 12.4 s after the cut, within the limit of 30 s, though it is the slowest of these. Measured before the outage path read the team number again (#710); since the #754 follow-up that read runs while the outage sentence plays, so it may add to the time to the ring only what outlasts the sentence. Still to be measured again on the workbench |
| `voice` cut off from the database before a call | "call could not be opened, handing it to the team"; the team rang after 8.3 s |
| The networks are back | the next call is the AI's: answered, asked, goodbye, no team ring, no restart of `voice` |
| Tried from inside Asterisk | `voice:8001` connects; `db:5432` does not, by name or by address |
| The database's routes | no default route, on the internal network |

Outside the opening hours the same cut mid-call ended the same way (12.5 s on 02.11.2026, a run
before the drill was fixed to an open day): a card cannot be written then either, and the outage
path rings the team at any hour. Not covered: the access's side of `telephony`, where the stand-in
router stands next to Asterisk and no real router or trunk (T-10.2, T-10.12), and a call on this
layout on the server, which does not exist yet.

Numbers per run: §11. **The access's addresses:** the ACL and `match` hold the addresses of
`ACCESS_HOST`, its SRV targets and the names or addresses in `ACCESS_ALSO`. The pilot's router
needs the last: it calls from its public address, also through its VPN (T-10.1 step 2, §3). A trunk
whose calls come from other addresses than its SRV targets (T-10.12) needs them there too; the
drill "stranger" shows whether a call from an address not on the list is refused.

**The recording on the wire (T-11.3, 02.11.2026).** `python3 -m scripts.voice_drill` restarts `voice` with `RECORDING_ENABLED` for these points and sets it back. The drill's ear hears nothing but "Ja" in a caller's tone, one a second; its mouth takes no time. The whole run: 43 of 43 points.

| Drill | Result on 02.11.2026 |
|---|---|
| Off, mode `shadow` | the team rang after 0.2 s, the AI never answered, no file |
| On, `shadow`, a silent caller | the AI answers and asks, the team rang after 2.7 s (the 2 s of silence of the drill), not recorded, consent `unclear` |
| On, `shadow`, a yes | the leg ends `record`, the team's leg is on a file of about 32 KB, consent `yes` |
| On, `shadow`, a yes and the team's key | `*7` from the team's side: stopped, the file gone, `voice` answered `stopped`, consent `yes,no`, the row withdrawn, and the call went on |
| On, a call the AI takes | from the yes to the handover on a file of `voice`, stereo at 16 kHz with the caller's tone on the left; the same size at the end of the team leg, and the dialplan recorded nothing |
| On, `voice` killed while the question waits | the team rang after 0.6 to 1.3 s, no ending and nothing recorded |

---

## 6. Ear and mouth

Two ports in `api/telephony/speech.py`, one fake each for tests, one adapter per engine. The key
terms an engine may be given (dish names, card numbers) come from the active menu in the database,
never from a list in code.

| Phase | Ear | Mouth | Cost |
|---|---|---|---|
| Test phase (D18) | an open speech-to-text model on the workbench | an open text-to-speech voice on the workbench | none |
| Operation | an EU speech-to-text service | an EU text-to-speech service | by use, §9 |

- **The local engines, measured in T-10.3 on 12.10.2026 (§11, handover in §10).** Ear: Parakeet
  TDT 0.6b v3 through ONNX, on the CPU, 0.15 s for a sentence; it leaves the graphics card to the
  text model, where Whisper large-v3-turbo would take 2.3 GB of the 16 that the Windows desktop
  (about 5) and the text model (about 9) already fill. Mouth: the Piper voice `thorsten`, 0.08 s
  (medium) or 0.27 s (high) to the first audio; which of the two, and whether the voice is
  acceptable at all, is for Maxi's ear (D4, samples in the run folder). This is a recommendation,
  not a clean go: the ear is at the limit for silent wrong numbers, see the thresholds below.
- **End of an utterance.** Neither ear reports one, each transcribes a finished piece of audio. So
  the call session needs a local silence detector (the one that ships with the Whisper package was
  used): at 500 ms of silence it kept 98 to 99 % of the sentences in one piece, cut 0.5 % in two and
  found no speech in 0.6 to 1.5 % (very short sentences of the weakest voices). Synthetic voices do
  not hesitate, so whether silence alone is enough for real callers is measured with recorded
  voices (T-10.7). §4 "the speech engine's endpoint event closes a turn" holds for an engine that
  has one; with the local engines the detector is that event.
- **Key terms.** Handing the dish names of the menu to Whisper raised the dish names heard letter by
  letter from 37 to 81 %. The picked ear takes no key terms in the kit, and heard 18 to 27 %; the
  name search forgives more than letters, so what this costs is a number for T-10.5 and T-10.7.
- Candidates for operation, first to be measured: the speech services of the vendor that is also the
  favourite for the text model (`docs/18_MODEL_SELECTION.md` §3), so one vendor and one data
  processing agreement would cover ear, model and mouth. Further candidates are named in the report
  of T-10.3.
- Numbers from local engines say little about operation. Latency and recognition for G1 are
  measured with the operation engines on the server.

**Built with T-10.5 (14.10.2026): `adapters/stt_whisper.py`, `adapters/tts_piper.py`, key
terms through `Ear.expect`.** Started on the local pair of T-10.3 before that task is closed (Maxi,
14.10.2026).

- **Ear: Whisper large-v3-turbo on the graphics card**, the ear for orders by the run of
  13.10.2026 (§11), behind `SegmentingEar`. Whisper only transcribes, so the adapter adds what the
  session needs (`speech.Heard`): the silence detector that ships with faster-whisper judges the
  caller's audio in windows of 32 ms on a thread of the ear; while there is speech it reports a
  partial with an empty text every 0.5 s, and after 704 ms of silence (22 windows) it hands the
  utterance, with 288 ms of audio before and after it, to Whisper and reports the final. Less than
  256 ms of speech is reported as no speech and never transcribed, so a click is no word and no
  yes; the windows of speech are counted, not the span from the first to the last, so two clicks
  with a pause between are no speech either (Codex PR #292, P1). Durations are counted in audio, not in arrival times; `ended_at` is when the audio of the
  last window of speech began, by the arrival of the frames it came in, less the audio behind it
  in each: the speech ended then or later, so a "Ja" stamped after the end of a read-back surely
  ended after it, also when part of its window waited for a frame that came late (Codex PR #292,
  P1 twice). When the ear is closed, what is still queued is dropped, not worked through. An error of detector or engine is raised by the next `feed`, which the
  session takes as a failure of the ear; an engine that hangs is caught by the session's deadline
  for the final (§4). The detector keeps its state from window to window: judged window by window
  without it, its probabilities differ from those of the whole recording by up to 0.9, with it by
  0.0 (checked 14.10.2026), so the adapter carries it, which reaches into the package that
  `deploy/speech/` pins. One detector hears from one answer of the caller to the next: when the agent's
  sentence is over (`Ear.listen`), a fresh one takes over, which hears the last second of the line
  first (§12, 20.12.2026).
- **Mouth: Piper `thorsten-medium`**, converted from the voice's 22,050 Hz to the line's 16 kHz
  piece by piece. Which voice stays Maxi's to hear (D4).
- **Key terms per turn, never the menu.** After each turn the handler hands the engine the names
  of the dishes the agent named in what it just said (the guest answers "die 47 oder die 48?"
  next), then those of the order, which a correction names (`handler.key_terms`). The names come
  from the searches of the call, so from the active menu in the database, as the guest says them
  (without "(4 Stück)"). Whisper keeps what fits half its prompt. Terms that would hold every dish of the active menu
  (a menu of one dish, or of two both in question) are not handed over at all (Codex PR #292). The
  agent's sentence is compared with the names as a guest says them. The two questions into a
  silent line set the terms as well, so a "Ja" to "Sind Sie noch da?" is not heard with the names
  of the dishes asked about before. A first version took only the
  dishes that became known in the turn and gave a repeated question no terms; the dishes named in
  the sentence are what the guest answers. Nothing is handed at the first mention of a dish: no
  window of a few names can be chosen before the guest says one.
- **Measured on the workbench, warm, graphics card (14.10.2026, synthetic voice through the
  modelled line):** Whisper 0.28 s median per utterance (max 2.2 s of 12), detector 0.08 ms per
  window, Piper 0.14 s to the first piece; a read-back of 12.5 s of audio takes 0.17 s to its
  first piece and 0.76 s whole, and the session plays a sentence only when it is whole (open point
  in `docs/01_STATUS.md`). After the caller stops speaking: 0.7 s of silence plus about 0.3 s of
  the ear before the core has the turn; since 07.12.2026 (#1104) the ear starts once the
  silence covers its 0.29 s pad, so its time overlaps the rest of the 0.7 s. The engines are tested in the image of `deploy/speech/`
  (`api/tests/test_telephony_speech_engines.py`, skipped elsewhere), the segmenting and the
  mouth's conversion against stand-ins in CI.
- **Not built here:** the settings (engine, model folder, device, voice file) and the image of the
  service `voice` come with T-1.11, which builds the adapters from them; partial transcripts with
  words, which a barge-in of two words needs (with this ear a sentence that may be interrupted
  stops at the end of the caller's utterance); Whisper on the CPU, which took 3.9 s for a sentence
  in T-10.3 and would miss the session's 10 s for a long order.

**Thresholds (proposal; T-10.3 reported on 12.10.2026, the confirmation is Maxi's):** median voice
to voice at most 1.5 s on turns with one tool hop (confirmed by Maxi on 27.11.2026 as p50 1.5 s and
p95 2.5 s over all turns, from the end of the caller's speech to the first audible answer; measured
on the workbench 28.11.2026: missed, docs/22 "Result of 28.11.2026"); silent wrong card numbers at most 2 % on
`evals/cases/nummern.jsonl` spoken as audio.

- **Silent wrong numbers: at the limit, not safely under it.** The picked ear took a number the
  guest had not said in 1.5 % (run 1) and 2.1 % (run 2) of 724 number utterances; the Whisper ears
  in 4.6 to 9.0 %. Counted only where the number is a dish of the eval menu (so the guest gets
  another dish read back, instead of "that number does not exist"): 1.1 and 0.8 %. Plain numbers
  ("die 23") were safe: 0 and 1 of 148. Almost all of it is one kind of sentence, a number with a
  letter: "S12" is heard as "ist zwölf" and taken as dish 12, "23g" as "23 D" (9 to 11 % of 88).
  That is a gap in the number rule as much as in the ear (§12). **Closed for the prefix
  on 12.10.2026:** "ist" directly before a number now keeps the S number as a second
  candidate, and a number that went through it is never taken without a question: the
  search asks which of the two where the menu has both (eval `abholung_0077`) and offers
  the one it has otherwise. The same transcripts judged again: the picked ear takes 8
  instead of 12 of 724 (1.1 %), all ears 142 instead of 174 of 2,929; 32 utterances move
  from a wrong dish to a question back and none becomes wrong. The price: the plain sentence
  "die Nummer ist 23" now gets a confirming question (15 utterances of the run that
  were taken directly before). What is left is in §12. **Closed for the trailing letter
  heard as a word on 13.10.2026** (eval `abholung_0080`): a word the ear writes for a
  letter behind the number ("26 der", "30 ja", "27 die") keeps the lettered number as a
  second candidate where the menu has it, and the search asks. The run on the real menu
  judged again is the row of 13.10.2026 in §11.
- **Voice to voice: ear and mouth are not what decides it.** Together they take 0.24 to 0.41 s. The
  silence that ends a turn (0.5 s) and the text model come on top; the local text model alone needs
  about 1.1 s per request (docs/18 §5) and a turn with a tool hop is two requests. So 1.5 s is out of
  reach on the workbench whatever ear and mouth do. D42 (Maxi, 14.12.2026) sets it as the G1 rule on the
  workbench all the same, to the start of the real answer (`docs/01_STATUS.md`).

**The measured comparison (T-10.10, attached to T-5.3).** Three variants on the same cases: the
chain; a model that hears the audio itself and answers as text; a speech-to-speech model in an EU
region. Reported per variant: the hard metrics of `docs/08_EVALS.md`, recognition of numbers and
dish names, latency, cost per call, and whether a read-back was spoken word for word. The two model
variants are harness code for the measurement, not product code.

---

## 7. Settings

In `Settings` (`api/config.py`), all from `.env`: the tenant the voice process serves (one tenant
per process is the known ceiling), a token for the media connection, engine choice and credentials
for ear and mouth, the silence timeout, and integer prices for speech-to-text, text-to-speech and
outbound minutes so a call's cost can be written to `calls.cost_cents`.

Built with T-1.11: the tenant is `TENANT_NAME` (exactly one of that name in the database);
`VOICE_MEDIA_TOKEN` (at least 32 characters outside dev and test); `VOICE_NUMBER`, the AI
telephone's own number; `VOICE_EAR` and `VOICE_MOUTH` (`whisper` and `piper`, the engines of T-10.5, or `fake`, the drill
pair, refused outside dev and test); `VOICE_EAR_DEVICE` (`cuda` or `cpu`); `VOICE_MOUTH_VOICE`
(the voice's file, D4; empty for the adapter's own, `thorsten` medium); `VOICE_SILENCE_SECONDS` (8, an assumption); `VOICE_TURN_END_SECONDS` (0.7, 0.4 to 1.5: the ear's silence before a turn ends; L4 of #1104, Maxi 18.12.2026: a setting so a latency run could try 0.5 s; that run showed no gain, docs/22, so the default stays; below 0.7 `voice` does not start outside dev and test and logs a warning at start in them, since a shorter pause after a "Ja" would then confirm before the caller's correction, #1322 V2; 0.7 s narrows that and does not rule it out, docs/24); `VOICE_LEFT_MIN_RING_SECONDS` (5, 0 to 30, Maxi's decision, #1062: the ringing a caller who left before a team leg answered needs for a card; the same for the AI's own leg while `voice` holds its answer for the model, #1182). `voice` does not
start without any of them, without a model (`LLM_*`), with a model whose host is not in `VOICE_MODEL_HOSTS` (bare host names; default `localhost,127.0.0.1,::1,host.docker.internal`, the workbench's own model server; checked in every `ENV`, and the model clients take no proxy from the environment, #1158), or with the team on its own number. `LLM_WARM_UP_AFTER_SECONDS` (0, off; #1105)
wakes a model server of our own at the start of a call the AI takes, once the model has not
answered for that long (§4): two minutes less than the server's idle time. A model that answered
within the setting then stays awake for at least two minutes of the call, which covers the greeting
with the recording question, both silence questions and one sentence of a minute; a caller whose
first request to the model comes later can still meet a sleeping one. It is sent only to an address
in the house (localhost, `host.docker.internal`, a name without a dot, a private IP address), never
with a key or a user in the address, and for no `claude-*` model. The log says at the start that it
is on, and at each call that it answered, failed or was skipped. The
prices came with T-10.6 (28.10.2026): `VOICE_EAR_CENTS_PER_HOUR` (audio fed to the ear),
`VOICE_MOUTH_CENTS_PER_MCHAR` (characters given to the mouth) and `VOICE_OUTBOUND_CENTS_PER_HOUR`
(a transfer leg), whole cents; the session measures the first two and reports them with the end
of the call, the handler adds them to the model's cost (`telephony.handler.call_cost_cents`,
rounded up). A price missing (the outbound one only for a call with a team leg: a transfer by the
tool or the outage path), no measurement, or a priced team leg, whose length the line does not
report yet (T-10.12), leaves `calls.cost_cents` empty: unknown is never 0. Not part of any call's
cost: the sentences the mouth renders at the start of `voice` (the warm-up and the recorded
sentences for the dialplan), and a call whose transfer the line refused (its log is closed before
the session reports what it used).

Built with T-1.11 part 2: the engines' packages are in the target `voice` of `api/Dockerfile`
(`api/requirements-voice.txt`, hashed, about 3 GB more than the API's image, most of it CUDA);
their model files are the speech kit's, mounted read-only from `deploy/speech/run/models` (a
worktree hard-links them from the main checkout, `docker-compose.yml`). Whisper asks for the
graphics card; a host without one needs `deploy: !reset {}` for `voice` and
`VOICE_EAR_DEVICE=cpu`, as `deploy/docker-compose.prod.yml` has for the EU server, where ear and
mouth are services (§6); `!reset` needs Docker Compose 2.24.4 or later. `voice` does not start with
an engine it cannot load or run: each loader runs its engine once at start (the ear 0.4 s, then
0.1 s a run, 15.10.2026; on the processor only the detector, the ear's run would add 4.5 s to
every start). A watchdog ends the process when one engine call works longer than 30 s (exit 70),
and Compose starts it again: a thread cannot be cancelled, and a hung inference would hold the
model every later call needs. It runs before the engines load, and a load gets 120 s, the
`start_period` of Compose, so one that hangs at start ends the process too; so does the ear's first
run on the graphics card, which loads its libraries. The ear takes one call at a time and the wait
for it does not count; the mouth makes the sentences of several calls side by side, in line they
waited past the session's 10 s. On the processor the ear's limit is the 120 s of a load: a run
there took 4 to 5 s for 25 s of audio, but an utterance may last a minute and the engine runs it up
to six times when it is unsure, and ending the process drops every call and keeps the line down
for a restart, which only pays for a run that would last longer. The phone line's database
sessions end a statement after 2 s (`db.bounded_sessions`), and a tool the model calls after
at most what is left of the turn (`db.bounded_by`), so a tool that waits on a lock sends
the call to the team instead of keeping the guest waiting past the turn's deadline; their connections also give up on a
database that stops answering at the network level (connect timeout, unacknowledged data,
keepalives), which no statement timeout reaches. The call
log is closed when the line reports the end of the leg, with the session's outcome: after the
goodbye was played, and as `error` when the line fails on it; once the line has recorded our
ending, a `HANGUP` it can no longer send (the server stopping) leaves that ending standing. After
our hangup or transfer that last write waits up to 30 s on a lock instead of the 2 s of a turn:
nobody waits on it, and a lock held for a moment must not leave the call without an end; a lock
past that leaves it open, as a crash does (docs/01, open points). An outage transfer that went out
is such a transfer. Only when the transfer to the team failed does the write keep the 2 s: no
hangup went out, and the dialplan rings the team only once the write is done. A call
whose leg ends while it is still being opened is closed once it is open, with no greeting. The
call log gets the model and its cost, and the log the line "model usage", as on the text phone.

The recording came with T-11.3 (02.11.2026): `RECORDING_ENABLED` (off; on only after the team's written consents, docs/09 L11) and `RETENTION_RECORDING_DAYS` (30, which the question says aloud), and since the audit of 02.11.2026 `RECORDING_MIN_FREE_MB` (2048, §4). Its folder is a path and no setting, `/recordings`: the dialplan names it too, and its owner is no setting either (§4).

For Asterisk only, never in Python: the registrar's host, user and password (`ACCESS_HOST`,
`ACCESS_USER`, `ACCESS_PASSWORD`), the numbers besides `TEAM_PHONE` a transfer may go to
(`TRANSFER_TARGETS`, §5), and the public media address (not yet, it comes with the trunk).
Asterisk takes SIP only from the IPv4 addresses of the servers `ACCESS_HOST`'s `_sip._udp` SRV
records name, or of `ACCESS_HOST` itself without such records, looked up when it starts (§5).
The pilot's router and a later trunk provider are named in `.env`, never in the repository.
`deploy/asterisk/render.sh` puts them, and the token, into the configuration on a tmpfs inside the
container (a ";" escaped, which would start a comment there) and stops the start when one is
missing or holds a line break. Asterisk runs without verbose output: it would
print every dialplan step with its values, the token included (seen in the drill, §11).
Nothing else opens a door into Asterisk: IAX2, DUNDi and ARI are not loaded, AMI and the HTTP
server are off (`deploy/asterisk/conf/modules.conf`, `manager.conf`, `http.conf`, #1158 V4).

---

## 8. Concurrency (D16)

`domain/calls/routing.py` decides whether the AI answers from the mode and from the number of open
calls against a limit (`takes_call`); a call above the limit rings the team through the silent
transfer that exists for `paused`. Built with T-10.9 (28.10.2026, migration 011): the limit is
`service_config.max_concurrent_calls`, or the lowest of the `call_limit_windows` that hold the
restaurant's local time; both are read at the start of every call. The phone line counts the calls
it took in memory and takes the place in the same step as the decision, so two calls that start at
once cannot both get the last one; a place is free when the leg has ended, not when the agent asked
for the hangup. Test phase: limit 1, because the router path allows 2 and the team needs its lines.

---

## 9. Cost model (assumptions, about 2,000 call minutes a month)

Budget approved by Maxi on 07.10.2026 (D17): 100 EUR a month and 300 EUR once for technology
(model, speech services, server and backup, telephone access). Each piece costs only from the day
it is switched on. Legal advice is a line of its own.

| Item | Test phase | Operation, a month |
|---|---|---|
| Server and backup storage | 0 (workbench) | about 18 EUR |
| Telephone access | 0 (the pilot's router) | about 2 to 6 EUR |
| Ear, model, mouth | 0 (local models) | about 20 to 60 USD |
| Transfer legs to the team | 0 | about 3 EUR to a landline |
| **Total** | **about 0** | **about 45 to 85 EUR** |

Not in the numbers: forwarded minutes on the restaurant's own tariff, the measurement runs of
T-10.3 and T-10.10 on paid services (a few euros), legal advice. If a speech-to-speech model wins
T-10.10, its line replaces the chain line at roughly 40 to 140 USD a month, which is a new budget
decision.

---

## 10. Work on the workbench

A work package that needs Maxi's machine carries the fixed note `Environment: Ubuntu (WSL) on the
workbench` in its row in `docs/07_WORKPACKAGES.md`, and `/task` checks it before it reads anything
else. How such a session is started, what a kit is and what Claude cannot do there:
`docs/12_CLAUDE_CODE_PLAYBOOKS.md`, playbook S10.

Known for T-10.1 (checked on the workbench on 07.10.2026): the distribution ships Asterisk 20.6,
too old for the media channel, so Asterisk runs as a container; `sudo` asks for a password, Docker
does not; WSL sits behind address translation, and whether call audio passes it is the first thing
the test shows.

### Handover: T-10.1 step 1, the media channel on the workbench (run 07.10. and 11.10.2026)

| | |
|---|---|
| Start folder | the repository folder in the Ubuntu home directory (or a worktree of it), Ubuntu terminal |
| The one command | `python3 -m scripts.voice_spike` (about 40 s; `--dry-run` prints the steps, `--keep` leaves the containers running, `--down` stops them again) |
| Maxi has to have ready | Docker Desktop running with the WSL integration. No account, no `.env` entry, no sudo |
| What the result looks like | one line `pass` or `FAIL` per point, "28 of 28 points passed", exit code 0; `deploy/asterisk/run/report.json` holds the same list, `pbx.log` next to it the output of both telephone containers |

What it starts (`deploy/asterisk/docker-compose.spike.yml`, one Compose project per run folder, so
two worktrees do not share containers; own network, no host port published): a test PBX (Asterisk 22.10.1, image pinned by digest), a scripted softphone (a
second Asterisk that dials in over SIP with G.711 A-law, plays a tone, presses keys and records what
it hears) and the probe (`api/telephony/probe.py`), which stands where the service `voice` will
stand. The softphone's password is made new on every run and exists only in `deploy/asterisk/run/`,
which git ignores. Only invented numbers and test tones. The kit refuses to run as root, because the
containers take the caller's uid, and a run first stops what an earlier run with `--keep` left
behind. It clears folders only in a run folder it made itself (marked `.voice-spike-run`) or in an
empty one, and refuses any other. The kit itself is `api/telephony/spike.py`; `scripts/voice_spike.py` is its entry.

What step 1 does not answer: a call from a softphone on Windows through WSL's address translation
was not tried. Step 2 answers the direction that matters, because there Asterisk registers outwards
at the pilot's router over a VPN; nothing in the plan needs a telephone that reaches into WSL.

What the media adapter (T-1.11) and the outage spike (T-10.2) can build on, all seen in the run:

- The dial string `WebSocket/<connection>/c(slin16)f(json)v(...)` gives 16 kHz signed linear in
  both directions and JSON control frames; Asterisk resamples from the 8 kHz of the telephone line.
  The dialed extension and the caller number arrive as URI parameters of the WebSocket request
  (the spike's way; T-1.11 names a call by inherited variables instead, §4).
- Audio from the caller comes as one binary frame of 640 bytes every 20 ms; the last frame of a
  playback on the far side can be shorter (552 bytes seen), so the ear must not assume a size.
- Audio to the caller can be sent as fast as it is produced, in messages of whole frames up to
  65,500 bytes. Asterisk paces it. `REPORT_QUEUE_DRAINED` answers when the last frame was played
  (the moment a read-back is over), `FLUSH_MEDIA` drops what is queued (the caller speaks over a
  sentence), `HANGUP` after `QUEUE_DRAINED` ends the call only when everything was spoken.
- `connection_id` in `MEDIA_START` is the name of the connection in `websocket_client.conf`, the
  same for every call. The call is named by `channel_id`.
- With the voice service not reachable, `Dial` gives up after the connection timeout (2 s set, one
  try) and the dialplan goes on to its next line. That line is where the outage fallback of T-10.2
  belongs.
- Asterisk times its waits by the wall clock, and a clock that is set during a call cuts them
  short. Seen on 11.10. (the softphone pressed its key 0.8 s into the call instead of 2 s) and on
  12.10.2026 (a softphone that should wait 2 s hung up after 0.35 s by the probe's monotonic clock,
  while its own log stamps show 3 s). Measured on 12.10.: after the machine had slept, the wall
  clock in WSL and in the containers was set forward by about 3.3 s every 30 s. The kit compares
  both clocks around every call and places a call again when the wall clock was set during it (four
  attempts, then the run breaks instead of judging such a call); the
  judgement itself uses the probe's monotonic clock and the samples in the recording. For operation
  it means the server's clock has to be adjusted gradually, not in steps.

### Handover: T-10.1 step 2, the AI telephone at the pilot's router (run 28.10.2026)

| | |
|---|---|
| Start folder | the repository folder in the Ubuntu home directory (or a worktree of it), Ubuntu terminal |
| The one command | `docker compose -f deploy/asterisk/docker-compose.line.yml --env-file ~/Maex-Voice-Agent/.env up -d --build`; the same with `down -v` stops it and removes the probe's logs |
| Maxi has to have ready | Docker Desktop running. At the router: an IP telephone on the test number (never the main number) with `ACCESS_USER` and `ACCESS_PASSWORD`, `ACCESS_HOST` the router's address in its own network; a second WireGuard device for the AI telephone, its file outside the repository and named by `ACCESS_WIREGUARD_CONF`; the router's MyFRITZ name in `ACCESS_ALSO`. A telephone to call the test number from; a mobile shows the caller number |
| What the result looks like | `pjsip show registrations` in the Asterisk container says `Registered` within about 8 s. A call hears a short tone, then its own voice about a second late, and is hung up after a minute. The probe's log per call (`/out` in `voice`, a tmpfs) holds the caller number masked, the frames, the keys and the seconds above its loudness floor |

It is the product's Asterisk with its own configuration (`extends` of the main Compose file) and the
probe of step 1 where `voice` stands. The probe answers a call without an extension, plays a tone,
echoes what it hears and hangs up after `LINE_SECONDS`, and it answers the dialplan's question at
the end with `hangup`, so a test call never rings the team.

What the run of 28.10.2026 showed, for T-10.2 and the trunk:

- A WireGuard peer of the router may register as an IP telephone, and calls reach it (§3). The
  registration holds for 300 s and is renewed through the tunnel.
- The caller number of a mobile arrives in national form (`017...`, not E.164); the core has to
  normalise it as it does every number.
- Keys arrive as `DTMF_END` over the router as on the workbench.
- The probe counts 20 ms windows whose peak passes about -34 dBFS. Maxi's quiet but normal speech
  over the mobile network and the router came to 3.6 s of a 28 s call, while every frame arrived
  and he heard his own echo. The figure is a rough level, not speaking time; the thresholds of the
  ear and the turn detector are set on real line levels in T-10.7.

What step 2 does not answer yet: two calls at once over the router (no second telephone at hand on
28.10.2026; three at once passed in step 1 on our side, and the router allows two per IP telephone
by its own limit, §3), transfer from the IP telephone and what a second and third caller hear
(T-10.2).

### Handover: T-10.2, the outage map on the wire (prepared 29.10.2026, run 14.11.2026: six rows go, two no-go)

| | |
|---|---|
| Start folder | the repository folder in the Ubuntu home directory, Ubuntu terminal: its stack holds the dev database, and the tablet view shows the callback cards |
| The one command | `docker compose -f docker-compose.yml -f docker-compose.override.yml -f deploy/asterisk/docker-compose.tunnel.yml --profile voice up -d --build` (the first start of `voice` loads its engines, up to 2 minutes); `... --profile voice rm -sf voice asterisk wireguard` takes the AI telephone off again and leaves the rest of the stack running |
| Maxi has to have ready | Everything of the handover of T-10.1 step 2, with that stack down: both register as the same IP telephone with the same WireGuard key. In `.env`: `VOICE_EAR=whisper`, `VOICE_MOUTH=piper`, `VOICE_EAR_DEVICE` (`cuda` or `cpu`), the model of `LLM_BASE_URL` running (the run takes the graphics card; name a start time), and `TEAM_PHONE` the number the router rings the team telephone at. The dev database at the newest migration (035 on 11.11.2026). A second and a third telephone for the rows with more than one caller. A mobile that serves as the team telephone has its mailbox off for the run (§5: a mailbox that answers is an answer), and the run lies inside the opening hours of the database: outside them a handover by the core rings nobody (§5) |
| What the result looks like | per row below: the team telephone rings, by Maxi's clock within 30 s of placing the call or of the crash (the go of T-10.2). Our share is in Asterisk's own log, by call id and without a number: `docker compose ... logs asterisk \| grep -E 'call [0-9.]+: '` shows `arrived`, then `to the team` and `team leg ...` with their times |

Tried on 01.11.2026 without a call: the stack came up healthy and registered in 20 s with
`VOICE_EAR=whisper`, `VOICE_MOUTH=piper`, `VOICE_EAR_DEVICE=cpu`,
`LLM_BASE_URL=http://host.docker.internal:8080/v1`, `LLM_MODEL=qwen3.6-35b-a3b` and
`LLM_REASONING_EFFORT=none` set in the shell of the one command, so `.env` stays as it is; the ear
runs on the CPU because the model fills the graphics card (`UD-IQ3_XXS`, 15.1 GB used with the
desktop). The model server unloads the model after 600 s without a request, so Claude sends it one
request before every row; Maxi starts it (`llm start` asks for the password of `sudo`) before he
leaves the workbench.

Before the first row Claude reads `service_config.call_mode` and sets it to `primary` when it is
anything else: in the seed's `shadow` the AI answers no call and every call goes to the team. The
tablet has no switch from `shadow` (only pause and resume), so it is set in the database, with a row
in `audit_log`, and set back to the value found after the run. On 11.11.2026 the workbench's row
was `primary` already.

The rows, each on the test number, each with the line back up before the next (`... --profile voice
up -d`):

| Row of §5 | What Claude does in the session | What Maxi does and notes |
|---|---|---|
| `voice` is down | `stop voice` | calls; the time until the team telephone rings |
| A crash in the middle of a call | `kill voice` after the greeting, with `date +%T` before it | calls, speaks; the time from the kill until the team telephone rings |
| The model is down | stops nothing in the stack; the model server is stopped (`llm stop`). With Maxi away from the workbench Claude cannot (the command asks for the password of `sudo`) and starts `voice` for this row with `LLM_BASE_URL` at a port nobody listens on instead: the same refused connection for the core | calls, says something; hears the outage sentence, the team telephone rings |
| A live call handed to the team | nothing, the model up | asks for a person ("Kann ich bitte mit jemandem sprechen?"), answers the team telephone and talks to the caller: what the team sees as the caller's number (§12) |
| The team does not pick up | nothing | as the row before, the team telephone not answered for 30 s: the caller hears that the restaurant calls back, the card is on the tablet view |
| Asterisk is down | `stop asterisk`, and once `kill asterisk`; whether the router drops the registration at once or holds it up to its 300 s is what the row shows | calls; which telephones ring, and after how long |
| A second and a third caller | nothing; the AI takes one call at a time (`max_concurrent_calls` 1) | while one call talks to the AI, a second caller calls (the core hands it to the team), then a third (the router's limit of 2 calls per IP telephone): what each hears |
| Loop test | `stop asterisk` | calls the number `TEAM_PHONE` names: a team telephone rings, nothing ends at the test number |

**The team telephone is the restaurant's main number (Maxi, 14.11.2026, replaces the two mobiles of
02.11.2026).** For this run `TEAM_PHONE` is the main number, set in the shell of the one command
like the engines, so `.env` stays as it is; the team number in the database is set to it for the run
and set back after it, with a row in `audit_log`. Maxi's mobile calls the test number and a second
mobile is the second caller. It is an exception to "the main number stays untouched" of §5, and
Maxi's: the main number is only rung as the team's, the AI never answers it, the team knows, and a
guest who calls in between is taken first. What it adds to the rows:

- Every handover is a call from the AI telephone out through the router to a number of that same
  router. Whether the router connects it inside, sends it out and back in on two lines, or answers
  busy is not known; the trial call and the first row show it. If it does not ring, the run goes
  back to a mobile as `TEAM_PHONE`.
- An answering machine or mailbox on the main number, the router's or the provider's, is off for the
  run or answers later than 40 s: answering is an answer (§5).
- At the router the AI telephone takes calls for the test number only. Were it assigned to the main
  number too, every team leg would come back to it; the dialplan's loop guard refuses such a call,
  and the team telephones still ring.
- The row with a second caller: the handover of the second call is a third call at the AI telephone
  (the first caller, the second caller, the team leg), and the router allows two per IP telephone
  (§3). So the team leg may be refused; what the second caller hears then is what the row shows.
- The loop test is the line test of §5 itself: software off, call the main number, the team
  telephones ring as always.

**Run from a distance, with a printed sheet (Maxi, 11.11.2026).** Maxi and the caller are not at the
workbench; the session stays open on it and Maxi writes to it from another device (not only from the
team telephone, which rings during the run). The sheet is
`docs/vorlagen/leitungstest_protokoll_druck.html`, German because the people at the telephones work
from it, like the call log sheet: who does what, the checks before the run, a trial call, one box
per row with the sentence to say, what is expected and the fields to fill in, the end and what to do
when something sticks. Its blanks for names and numbers are filled into a copy outside the
repository (`exports/`), printed from there, and the filled sheet comes back as a scan or photos in
the chat, never into the repository; the times go to §11.

- The words in the chat: `Start Leitungstest`, then per row `Zeile N start`, Claude's
  `Zeile N: jetzt anrufen`, `Zeile N fertig`, Claude's `Leitung bereit` once the line is back up, and
  `Ende Leitungstest`. Nobody calls before Claude's line.
- Times: the sheet takes the clock time with seconds of placing the call and of the team telephone
  ringing; Claude adds the times of Asterisk's log per row. In the crash row Claude kills `voice`
  about 15 s after the log's `arrived` and writes the time of the kill into the chat.
- The row "Asterisk is down" is two calls, one after `stop` and one after `kill`.
- The workbench must not sleep: Claude turns standby and hibernation on mains power off at the start
  (`powercfg /change standby-timeout-ac 0`, the same for `hibernate-timeout-ac`) and sets both back
  to the values found at the end.

**Rows of §5 that are not on the sheet, on purpose (#652).** The database stopped, a network cut
between `voice` and Asterisk or the database, and a frozen `voice` fail between the containers of
the stack: nothing of them passes the router or the tunnel, so the wire changes neither who notices
nor how long that takes. The workbench drills stand for them, on the product's own configuration:
the database stopped 8.3 s, `voice` frozen 4.4 s and 8.2 to 9.6 s in the middle of a call
(14.10.2026), the cuts 5.3 to 12.4 s (02.11.2026, both tables in §5). What the wire adds to each is
the team leg through the router, and the rows "`voice` is down" and "A crash in the middle of a
call" measure exactly that. `python3 -m scripts.voice_drill` is run once more on the day before the
run, so those numbers are of the code that goes on the wire.

**Run on 14.11.2026.** Results in §11, findings in #768 and #769. What a next run needs to know:
today's team number was set with the product's own staff change (`change_team_phone` in the `api`
container with `TEAM_PHONE` set to the main number for that one process, actor `wire_run:T-10.2`)
and set back the same way, no SQL; the stack came up and registered in under a minute; `voice` for
the row "the model is down" was started with `LLM_BASE_URL` at a dead port; an answered team leg
that the caller ends logs no "team leg" line, only an unanswered one does. Open for a second run:
the row "Asterisk is down" after a team telephone is assigned to the test number at the router, and
the row with a second caller after Maxi's decision in #769.

Not covered here: anything that needs the trunk (T-10.12). The tunnel and `ACCESS_ALSO` are looked
up once, so a new public address of the router during the run shows as `asterisk` unhealthy (not
registered) until `... up -d --force-recreate wireguard asterisk` (§12).

### Handover: T-1.11, outage drills of the AI telephone (run 14.10.2026)

Finished: run 14.10.2026 with `python3 -m scripts.voice_drill`, 35 of 35 points passed. The run book is archived in `docs/HISTORY.md` under "Handover T-1.11, outage drills of the AI telephone (archive, moved from docs/20_VOICE_LAYER.md, 11.12.2026)".

### Handover: T-10.3, ear and mouth on the workbench (run 12.10.2026)

Finished: run 12.10.2026 with `python3 -m scripts.speech_spike` (result in §11, measurement log). The run book is archived in `docs/HISTORY.md` under "Handover T-10.3, ear and mouth on the workbench (archive, moved from docs/20_VOICE_LAYER.md, 11.12.2026)".

### Handover: #637, a watermark on the real line (modelled line measured 15.11.2026 and 23.11.2026, real leg not run)

Art. 50(2) AI Act asks whether a machine-readable mark on the agent's voice is technically
feasible on the phone path (docs/09 N1). This section records only the measurement, no legal
reading. `scripts/watermark_line.py` marks synthetic speech at 16 kHz (the rate `PiperMouth` hands
the line), sends marked and unmarked speech through the stages of `speech_bench`'s modelled line
(band 300 to 3,400 Hz, 8 kHz, A-law, line noise at the seeds 0, 1 and 2 of `ear_floor.py`, 1 % and
3 % lost 20 ms packets, 0.37 s offset, 20 and 100 ppm clock drift, GSM full rate 13 kbit/s and Opus
12 kbit/s as stand-ins for the caller's mobile codec, since AMR and EVS are not in a stock ffmpeg)
and detects at the far end. Results: §11, rows of 15.11.2026 and 23.11.2026.

The script needs numpy, which the api image does not carry; the voice image has numpy and Piper but
no ffmpeg, so its run leaves the codec stages out. Without numpy, without `piper-tts` for `--piper`
or without a neural watermark's packages it says what to install instead of failing. A WAV file
that is not mono 16-bit is refused with the ffmpeg line that converts it, other sample rates are
resampled to 16 kHz, and a file shorter than one period of the spread mark (0.27 s) is left out of
`--speech` and reported as too short by `--detect`. The spread mark needs more than that to be found
reliably: on 23.11.2026 every miss was the shortest sentence, "Ja, gerne." (0.7 to 1.2 s), while
every sentence of 3.2 s or more was found at every stage. A mark judged per short sentence is
therefore weak; detecting over the agent's whole leg of a recording, several sentences long, is the
case to measure on the real line.

**Not measured yet: the real SIP leg** (Asterisk, the FRITZ!Box, the carrier, the caller's mobile
network). How Maxi or a later session runs it on the workbench:

1. `pip install audioseal resemble-perth "setuptools<81"` and torch for the CPU in a throwaway
   virtual environment (nothing goes into a requirements file); the workbench reaches Hugging Face,
   which AudioSeal and WavMark load their weights from.
2. `python3 -m scripts.watermark_line --piper deploy/speech/run --write /tmp/marked`: the modelled
   line again with the real Piper voices and AudioSeal, and the marked sentences as WAV files.
3. Play a marked file on a test call and record the far end: the spike kit of T-10.1 step 1 records
   what its softphone hears (`<exten>-heard.wav`, workbench SIP leg without the carrier); for the
   carrier and the mobile network a recording at a second line is needed (for example the FRITZ!Box
   answering machine of another number, which keeps the call as a file). Playing a file instead of
   the probe's tone is not built.
4. `python3 -m scripts.watermark_line --detect FAR_END.wav --methods spread,audioseal,perth`.

Still open after 23.11.2026, for Maxi or a session he starts on the workbench: AudioSeal (and
WavMark) on the modelled line, which needs torch and the Hugging Face weights in a throwaway
environment (step 1), the codec stages with the Piper voices (ffmpeg with libgsm and libopus), and
the real SIP leg (steps 3 and 4), which needs a test call and so a call Maxi places or allows.

---

## 11. Measurement log

Each spike adds its rows here: date, what was run, the result, go or no-go.

| Date | Package | What was measured | Result |
|---|---|---|---|
| 07.10. and 11.10.2026 | T-10.1 step 1 | `python3 -m scripts.voice_spike` on the workbench (Ubuntu in WSL, Docker Desktop): Asterisk 22.10.1 as test PBX, a scripted softphone over SIP with A-law, the probe at the other end of the media channel (`slin16`, JSON control frames). Tones instead of speech, detected by frequency in the softphone's recording and in the probe. The whole kit run several times, same result | **Go for step 1, 28 of 28 points.** Audio to the caller: 4.00 s heard of 4 s sent. Audio from the caller: its tone detected, one 640-byte frame every 20 ms on average (19.96 to 20.00 over the runs), the longest gap between two frames 20 to 29 ms. Caller number: arrives, one invented number per call. Key events: every digit arrives as `DTMF_END`. Pacing: 4 s sent at once, queue empty after 4.01 s. Stopping playback: 15 s queued, the caller plays a 3 s tone and then presses a key, the caller heard our tone for 3.2 s and it ended about 20 ms after `FLUSH_MEDIA` (three runs: +21 ms each). Both are put on one clock through the start of the caller's own tone, which is in the softphone's recording and in the probe's log; the recording is counted in 20 ms windows, so the figure is exact to one or two frames. Queue length 0. Hangup after speech: the full 1 s heard, call over after 1.3 s. Three calls at once: on the line together for 5.2 s, each with its own tones, number and digit, and none of another call's tone in either direction. Voice service unreachable: `Dial` fails after one try and the dialplan continues. Not measured: speech, delay from mouth to ear, a softphone outside the Docker network, step 2 at the pilot's router |
| 12.10.2026 | T-10.3, local engines | `python3 -m scripts.speech_spike` on the workbench, twice. The 181 sentences of the number eval and the 31 dish names of the eval menu, spoken by four Piper voices, sent through a modelled telephone line (300 to 3,400 Hz, 8 kHz A-law), heard by five ears: 848 utterances per ear, 724 of them number sentences, judged by the rule that resolves numbers on the phone. No network while it measures. Right / asked back / silent wrong, run 1 and run 2: Parakeet v3 on the CPU 63.1 / 35.4 / **1.5 %** and 62.6 / 35.4 / **2.1 %**; Whisper large-v3-turbo on the graphics card 68.8 / 24.7 / 6.5 % and 68.2 / 25.1 / 6.6 %; the same with key terms 71.0 / 24.0 / 5.0 % and 69.8 / 25.7 / 4.6 %; Whisper small on the CPU 59.9 / 31.1 / 9.0 % and 61.3 / 31.8 / 6.9 %. Median per sentence: Parakeet 0.15 s, Whisper turbo on the card 0.11 s (2.3 GB of graphics memory) and on the CPU 3.9 s (a sample of 41, timing only), Whisper small 0.76 s. Dish names letter by letter: 37 % Whisper turbo, 81 % with key terms, 18 to 27 % Parakeet. Mouth, first audio: `thorsten-medium` 0.08 s, `thorsten-high` 0.27 s, the two `low` voices 0.07 s; the picked ear understood 65 to 68 % of the number sentences from `thorsten`, 58 to 61 % from the `low` voices. Silence detector at 300 / 500 / 700 ms: 96 to 98 / 98 to 99 / 98 to 99 % of the sentences in one piece | **Recommendation, no clean go.** Ear Parakeet v3 on the CPU, mouth Piper `thorsten`, a local silence detector at 500 ms. The limit of 2 % silent wrong numbers is met in one run and missed in the other; plain numbers are safe, numbers with a letter are not (§6, §12). Ear and mouth take 0.24 to 0.41 s of the 1.5 s. Not measured: real voices, a real line, the text model, the EU services for operation (they wait for accounts) |
| 12.10.2026 | T-10.3, the pilot's real menu | `python3 -m scripts.speech_spike --menu imports/menu_items.csv` on the workbench, one run. The 173 dishes of the register export (43 plain numbers, 37 with S, 6 with SM, 87 with a trailing letter a to g): every card number spoken once ("Nummer S12"), every dish name, and the 193 sentences of the number eval; 2,156 utterances per ear, 1,464 of them number sentences, judged against the 173 numbers with the number rule of PR #257 (`--judge-only` after its last change). Right / asked back / silent wrong over all number sentences: Parakeet v3 on the CPU 60.7 / 36.5 / **2.9 %** (2.3 % another dish of the menu); Whisper large-v3-turbo on the graphics card 71.9 / 22.3 / 5.8 %, with key terms 72.1 / 22.1 / 5.7 %; Whisper small on the CPU 62.9 / 29.4 / 7.7 %. The 692 utterances of real card numbers on the picked ear: 57.2 / 38.9 / **3.9 %** (27, of them 24 another dish). By form: plain 70.9 / 29.1 / 0 % of 172; S 33.8 / 66.2 / 0 % of 148 (59 of the questions come from the "ist" rule); SM 33.3 / 66.7 / 0 % of 24; trailing letter 62.1 / 30.2 / **7.8 %** of 348. All 27 silent wrong numbers are numbers with a trailing letter: in 17 the letter is lost and the plain number taken (d written as "der" 7 times, e as "die" or "äh", a as "ja"), in 6 it becomes another letter (g heard as D 4 times), 4 have other digits. By letter, wrong: d 17 %, e 15 %, g 14 %, b 7 %, f 4 %, c 2 %, a 1 %. By voice: `karlsson-low` 11.6 % (20 of the 27), `thorsten-medium` 2.3 %, `kerstin-low` 1.2 %, `thorsten-high` 0.6 %. Per dish: the number of 87 of the 173 got through from at least three of the four voices (32 of 43 plain, 49 of 87 with a letter, 6 of 37 S, none of 6 SM), of 21 from none; 26 dishes had at least one silent wrong number. Dish names letter by letter: Parakeet 18 %, Whisper turbo 26 %. Key terms: only 25 of the 173 names fit the ear's prompt (223 tokens; the whole list is 1,369), so the 44 % of the ear with key terms is a mix: the 25 dishes heard with their term arrive in 90 % (24 % for the same dishes without key terms), the other 148 in 36 %. In this run 11 of the 173 names were spoken without the remark in their bracket ("(vegan)", "(Bandnudeln)"): the kit cut every bracket then, since 12.10.2026 only the number of pieces ("(6 Stück)"). The dish-name shares hold for those shortened names; the number sentences are not touched by it. With the full names 23 fit the prompt instead of 25. Since 12.10.2026 the kit no longer hands over the list at all: every utterance gets a window of 10 names with its own dish among them, so a later run measures the key term for every dish. Median per sentence: Parakeet 0.21 s, Whisper turbo 0.12 s, Whisper small 0.84 s (the machine ran tests at the same time). Silence detector at 300 / 500 / 700 ms: 96.9 / 98.8 / 99.1 % in one piece | **No-go against the 2 % limit, and the picture changes:** on the real menu the open problem is not the prefix (S and SM: no silent wrong number, at the price of a question in two of three utterances) but the trailing letter, which half of the dishes carry. A plain number was never taken wrongly. One synthetic voice causes three quarters of the errors, so the size of it is a question for real voices (T-10.7); the rule for it is §12 |
| 13.10.2026 | T-10.3, the real-menu run judged again | `python3 -m scripts.speech_spike --judge-only` on the transcripts of 12.10.2026 with the rule for a trailing letter heard as a word (eval `abholung_0080`); nothing spoken or heard again. Right / asked back / silent wrong over all 1,464 number sentences: Parakeet v3 60.7 / 37.4 / **2.0 %** (29 instead of 42; 1.5 % another dish); Whisper turbo 71.9 / 23.0 / 5.1 %, with key terms 72.1 / 22.5 / 5.3 %; Whisper small 62.9 / 30.1 / 7.0 %. The 692 utterances of real card numbers on the picked ear: 57.2 / 40.8 / **2.0 %** (14 instead of 27, of them 12 another dish); trailing letter 62.1 / 33.9 / **4.0 %** of 348; plain, S and SM unchanged at 0 %. 13 utterances of the picked ear moved from a wrong dish to a question (d as "der" 7, "dann" 1; e as "die" 1, "äh" 1; a as "ja" 1; b as "war" 1; f as "ist" 1), 39 over all ears; none that was right before asks now, and the share of right answers is the same. The 14 that are left: the letter is gone with nothing behind the number (4), it became another letter (6, g heard as D 4 times), other digits (4, "30e" as "dreißig eins"); 9 of them from `karlsson-low` | **The kit's limit of 2 % is met by 0.02 points (29 of 1,464), on one run of synthetic voices: at the limit, not under it.** What a rule can see in the transcript is closed; the 14 left are nothing a rule can tell from a plain order, they need a better ear for letters (key terms per utterance, second run), the read-back with its correction (PR #271), and real voices (T-10.7) |
| 13.10.2026 | T-10.3, second run on the pilot's real menu | `python3 -m scripts.speech_spike --menu imports/menu_items.csv`, one run, with the rule of 13.10.2026, the full dish names and key terms per utterance (10 of the 173 names, the said one among them): 553 sentences (207 of the number eval, 173 card numbers, 173 names), 4 voices, 2,212 utterances per ear, 1,520 of them number sentences. Right / asked back / silent wrong over all number sentences: Parakeet v3 58.9 / 38.6 / **2.4 %** (37, 1.6 % another dish); Whisper turbo 71.8 / 23.2 / 4.9 %, with key terms 72.1 / 22.9 / 5.0 %; Whisper small 62.8 / 30.1 / 7.2 %. The 692 utterances of real card numbers: Parakeet 56.9 / 40.2 / **2.9 %** (20); Whisper turbo 74.0 / 21.1 / 4.9 %, with key terms 76.2 / 19.2 / 4.6 %; Whisper small 66.0 / 26.3 / 7.7 %. By form, Parakeet: plain 66.9 / 33.1 / 0 %, S and SM 34.3 / 65.1 / 0.6 %, trailing letter 63.2 / 31.3 / 5.5 %. Whisper turbo: plain 91.9 / 7.6 / 0.6 %, S and SM 47.7 / 48.3 / 4.1 % (55.8 / 39.0 / 5.2 % with key terms), trailing letter 78.2 / 14.4 / 7.5 %. **Parakeet's 20 silent wrong card numbers:** the letter gone with nothing behind the number 11, another letter 5 (g heard as D 4 times), other digits 4; 15 of the 20 from `karlsson-low`. None is a letter heard as a word: the rule of 13.10.2026 asked in 11 such utterances, the "ist" rule in 54. **Parakeet's questions are mostly no questions of a rule:** in 159 of the 692 card number utterances (23 %) the transcript holds no number at all, because the ear wrote the two words in another language or as noise ("Number four.", "Número cuanci.", "Mainz."); all 57 questions on plain numbers are of that kind. Whisper, which is told the language, has 24. Whisper's silent wrong S numbers are the dropped prefix ("Nummer s17" written "Nummer 17"). Dish names letter by letter: Whisper turbo 25.1 %, with key terms 80.9 %; Parakeet 17.6 %; Whisper small 12.6 % | **No-go: 2.4 % against the 2 % limit, and no ear is near 90 % right.** Between this run and the recording of 12.10.2026 the same ear moves by about one point (2.0 and 2.9 % on card numbers with the same rule), so one run of synthetic voices decides nothing at the limit. The two ears fail differently: Parakeet takes the fewest wrong numbers but loses a quarter of the short sentences to another language; Whisper turbo understands nine of ten plain numbers and four of five dish names with key terms, but drops a prefix or a letter without a trace more often. What is left on both is the letter the ear does not write at all, which no rule can see (§12) |
| 13.10.2026 | T-10.3, spoken orders from the pilot's real menu | `python3 -m scripts.speech_spike --menu imports/menu_items.csv --orders 30 --order-sizes 2,3,4,6,9,12`, one run: 180 orders (30 each of 2, 3, 4, 6, 9 and 12 dishes, 3.5 to 17 seconds of speech), 4 voices, 720 utterances and 4,320 dishes said per ear; judged per order with the number rule of PR #282 and the positions of PR #284. Read as text all 180 orders are right, so every loss below is the ear's. A sixth ear is new: Canary 1b v2, Parakeet's sibling that takes the language. Orders right / asked / silent wrong, and dishes that arrived: Whisper turbo on the graphics card 62.4 / 19.9 / **17.8 %**, 82.5 %; with key terms (dish names, which are no help for a number) 60.0 / 24.2 / 15.8 %, 79.0 %; Parakeet v3 47.9 / 34.0 / 18.1 %, 73.4 %; Canary v2 47.9 / 36.2 / 15.8 %, 73.7 %; Whisper small 49.2 / 25.7 / 25.1 %, 72.4 %. **By size**, Whisper turbo: 2 dishes 82 / 15 / 2 %, 3 dishes 72 / 21 / 8 %, 4 dishes 72 / 21 / 8 %, 6 dishes 59 / 18 / 22 %, 9 dishes 51 / 18 / 31 %, 12 dishes 38 / 26 / 36 %. Parakeet: 85 / 13 / 2, 63 / 28 / 8, 68 / 23 / 9, 36 / 44 / 20, 23 / 43 / 33, 12 / 52 / 36 %. Canary: 78 / 22 / 1, 68 / 26 / 6, 59 / 35 / 6, 43 / 42 / 14, 19 / 47 / 34, 20 / 46 / 34 %. **Per dish said, a dish taken that was not said:** Parakeet 4.9 %, Whisper turbo with key terms 5.5 %, Canary 6.2 %, Whisper turbo 7.0 %, Whisper small 10.9 %. **Why an order is wrong** (Whisper turbo, 128 orders): another letter or the letter gone 77, another number 35, the right dish with another quantity 15 (the ear moves the comma: "die 4, dreimal die 56" heard as "die 4 dreimal, die 56"), a dish missing without a question 1. **Why an order asks:** almost always one piece that is no card number any more ("die FENF" for the 5, "die L" for the 11, "dreißig Zi" for 30c); the sentence not cut into dishes at all in 10 to 15 of 720. By voice, Whisper turbo: `kerstin-low` 74 / 14 / 12 %, `thorsten-medium` 71 / 14 / 15 %, `thorsten-high` 59 / 18 / 23 %, `karlsson-low` 46 / 33 / 21 %. Median per order: Whisper turbo 0.18 s, Parakeet 0.31 s, Whisper small 1.07 s, Canary 1.22 s (p95 3.2 s). **Silence detector:** a silence of 300 ms cuts 44.9 % of the orders in two, 500 ms 10.8 %, 700 ms 2.9 % | **No-go, and far from it: no ear takes an order of several dishes by number without a wrong dish in more than one of six orders.** The share of a wrong dish per dish said (5 to 7 %) is what the single numbers showed; it adds up with every dish, so an order of two is wrong in 2 % and an order of twelve in a third. Three things follow. The ear for orders is Whisper turbo: it brings 82 % of the dishes through, Parakeet and Canary 73 %; holding the ear to German (Canary) helps the two-word sentences of the earlier runs and nothing here, at four times the time. The silence that ends a turn has to be 700 ms or the detector cuts every tenth order in two (§12). And the read-back is no net under the ear but the step that decides: at this rate most orders of four dishes and more need one correction (§12) |
| 14.10.2026 | T-1.11, the media channel as the adapter uses it | A capture endpoint in place of `voice` against Asterisk 22.10.1 and a scripted softphone on the workbench, dialled with `nc(slin16)f(json)`; one call per question, frames kept as fixtures (`asterisk_media_marks`, `_flush`, `_overflow`, `_unanswered`, `_closed`) | `MEDIA_START` arrives before the call is answered; `ANSWER` answers it. Marks: reported exactly when the audio before them was played (1.0 s and 0.5 s after it was sent). `FLUSH_MEDIA`: the two marks queued before it never reported, a mark after it reported. 25 s sent at once: queue full at 1020 frames, the mark behind it reported at 20.5 s, so 4.5 s were dropped without a word. `HANGUP` before `ANSWER`: `Dial` status `NOANSWER`, the caller's channel still ringing, the team leg answers it. Connection closed without `HANGUP`: status `ANSWER`, no ending, the team rang. `voice` unreachable: `CHANUNAVAIL` within the same second. `username` and `password` of `websocket_client.conf` arrive as Basic credentials |
| 14.10.2026 | T-1.11, outage drills | `python3 -m scripts.voice_drill` on the workbench, several full runs while building, the numbers from the run after the last change: the product's `asterisk` and `voice` against a stand-in for the router (§10) | **15 of 15 points on Asterisk 22.11.0.** Times to the team telephone in §5: kill 0.4 s, `paused` 0.2 s, `voice` stopped 5.2 to 5.5 s, `voice` frozen 4.4 s, `voice` frozen mid-call 8.2 and 9.6 s, database stopped 8.2 to 8.3 s. Both freezes failed before their fix: on 22.10.1 the team had not rung after 40 s, and mid-call without the pings neither. Findings fixed on the way: Asterisk's verbose output printed the media token with every call (it runs without it now, and the kit checks every container's output for token and password); dialling the team without a port in the URI cost 2 to 7 s of NAPTR and SRV lookups before the team rang (0.1 s with it); the caller's number travelled in the media URL, which uvicorn and, with `voice` down, Asterisk logged (it travels as a channel variable now, and the kit checks the output of `voice` and `asterisk` for every caller's and the team's number). Not measured: the pilot's router, speech |
| 14.10.2026 | T-1.11, registration at the access | The drill stack, the stand-in router stopped for 180 s and 300 s, and made to refuse the AI telephone's password for 150 s; each once with Asterisk's default retries and once with the product's (`max_retries` at its maximum, `fatal_retry_interval=60`, `auth_rejection_permanent=no`) | Router away: registered again within 10 to 30 s after it came back, with either setting. Password refused for a while: with the defaults rejected for good, until somebody restarts Asterisk; with the product's settings registered again within 30 s. The health check of `asterisk` is the registration now: `unhealthy` about 2 minutes into an outage, `healthy` again once registered (Codex on PR #297, P2) |
| 14.10.2026 | T-1.11, which call a connection is | The capture endpoint on Asterisk 22.11.0: 10 rounds of ten calls set up by one `Dial` to ten legs, the call named by inherited variables; 10 rounds the same with `v()` parameters; then ten calls without `v()` | Inherited variables: 100 of 100 connections reported their own call (checked against Asterisk's own log of each call id). `v()`: 100 of 100 too in these rounds, but the ten later calls without `v()` all carried a query of an earlier `v()` call: the leak of Asterisk issue #2194 (open, no fix), on 22.11.0 as reported for 22.9.0. So the product names a call by variables, which the issue does not touch |
| 14.10.2026 | T-10.5, the adapters on the workbench | `api/tests/test_telephony_speech_engines.py` and two timing scripts in the image of `deploy/speech/`, graphics card, the model files of the kit's run folder; Piper `thorsten-medium` speaks, the sentence goes through the modelled line (§10), the ear is Whisper large-v3-turbo behind `SegmentingEar`. A sentence fed in frames of 20 ms arrives as one utterance with partials before it, and its end is the window the detector finds over the whole recording, to the frame. "Ich hätte gern zweimal die Nummer 23." arrived word for word in 6 of 7 runs and once as "Nummer 3 und 20", which the number rule reads as 23 as well; the test speaks the voice without its noise ("Nummer 45"), so every run hears the same audio. with three duck names as key terms "Einmal die Ente süß-sauer, bitte." arrives word for word; a silent line reports nothing. Warm, 12 utterances: Whisper 0.28 s median, 2.2 s at most; the detector 0.08 ms per window of 32 ms; Piper 0.14 s to the first piece, a read-back of 12.5 s of audio 0.17 s to the first piece and 0.76 s whole. Of six sentences with a phone number the core reads four as said; Whisper writes the digits in its own groups ("0721 5.551.234", "01712345678", from words "0171 2345678"), "plus" as a word ("Plus 491712345678") and "01712.345.678 um 19 Uhr" are not read, and nothing wrong is taken. A spelled name arrives as "M-E-I-E-R". | **The pair runs as adapters.** Ear and mouth together are about 0.4 s of a turn on the card, plus the 0.7 s of silence that ends it. Synthetic voices only; what real callers, line noise and the echo of our own voice on the caller's leg do to the detector and to the numbers is T-10.7 |
| 14.10.2026 | T-1.11 part 2, the engines inside `voice` | The image of the target `voice` on the workbench (graphics card, the kit's model files read-only); `api/tests/test_telephony_speech_engines.py` in it; `voice` started as Compose starts it (uid 10001) with `whisper` and `piper` against a throwaway database; `python3 -m scripts.voice_drill` twice on the branch | The engine tests 4 of 4, among them a whole call through `/media` on the engines as the service loads them: Piper greets, "Ich hätte gern zweimal die Nummer 45." goes in as frames of the media channel and reaches the core word for word, the goodbye is played and the line hung up; mouth to first audio 0.08 s, ear 0.48 s after the audio. `voice` healthy 4 s after its start, the models loaded (two warnings: Hugging Face cannot write its tree cache into the read-only folder, onnxruntime cannot keep a telemetry id). Drills: first run 10 of 11, in "voice frozen" the team rang after 4 s and hung up after 2 s, but the caller's leg on the stand-in router stayed open until the kit gave up after 60 s (§12); second run 15 of 15 (kill 0.4 s, `paused` 0.2 s, `voice` stopped 5.2 s, frozen 4.5 s, frozen mid-call 8.1 s, database stopped 8.4 s). Not measured: an engine that really hangs in the service (the watchdog is tested against a clock), real voices, the router |
| 19.10.2026 | T-10.13, the dialplan and the access after the audit | `python3 -m scripts.voice_drill` on the workbench, first on the configuration of `main` with the three new drills (6 of 8 points, then stopped: the stranger's INVITE was taken with `100` and `200`, and a transfer to a number off the list was dialled while `TEAM_PHONE` never rang), then on the branch: 20 of 20. A number off the list: the team rang at `TEAM_PHONE` after 0.2 s, the number never dialled; a busy listed number: tried first, then `TEAM_PHONE`; the stranger's INVITE: `403`. The other drills as on 14.10.2026 (`voice` down 3.9 s, frozen 4.3 s, frozen mid-call 7.9 s, database down 3.9 s, crash 0.4 s) | go |
| 20.10.2026 | T-10.13 after the ultrareview of PR #340 | `python3 -m scripts.voice_drill` on the workbench with the SRV lookup, the cleaned list (given loosely, with `TEAM_PHONE` in its national form), `r` on the team legs and the stricter points: 20 of 20. The stranger's INVITE `403`; a number off the list refused by the dialplan, the team at `TEAM_PHONE` after 0.2 s; a busy listed number tried first, then `TEAM_PHONE`. `voice` down 4.0 s, frozen 4.2 s, frozen mid-call 5.9 s, database down 3.9 s, crash 0.4 s. `render.sh` in the image against real DNS: a SIP trunk provider's registrar name without an A record gives the six addresses of its three SRV targets | go |
| 20.10.2026 | T-10.8 | `python3 -m scripts.voice_drill` on the workbench, with the router stand-in's team telephone busy (`TEAM_AWAY=busy`) or ringing past the 30 s (`ring`), the opening hours open around the clock for the drill (a special day) | **26 of 26 points.** Busy team after the core handed the call over (keys, model down): the team rang after 4.3 s, `voice` answered the report `noted`, one card under the caller's number, the call's outcome `callback`, the caller heard `missed_noted` (`PLAYBACKSTATUS` SUCCESS); the busy answer came while our leg's log could still be written. Paused line: a card, nothing played, the caller's leg never answered (BUSY). `voice` stopped while the team rang: no answer to the report, no card, the caller heard `missed_later` from the file, the call over 33.2 s after it was placed (36.7 s on the run after the review fixes, also 26 of 26). The files Asterisk plays hold the code's two sentences. The 20 points from before all green again; six new (team missed 3, paused 1, `voice` down 1, the sentences 1) |
| 21.10.2026 | #252 finding 12 | `python3 -m scripts.voice_drill` on the workbench, the stranger sending a second INVITE from an invented caller's number | **27 of 27 points.** Both INVITEs refused with `403` by the ACL; Asterisk logged `SIP ACL: Rejecting` and `did not pass ACL test` with the sender's address and port, no From URI; the caller's number in no container's output. The 26 points from before green again, the team rang within 0.3 to 8.0 s |
| 28.10.2026 | T-10.1 step 2 | `deploy/asterisk/docker-compose.line.yml` on the workbench: the product's Asterisk 22 registered at the pilot's router (FRITZ!Box 6591 Cable) as an IP telephone on the test number, through a WireGuard tunnel of its own; the probe in place of `voice`. Maxi called from his mobile, twice | **Go for step 2 except two calls at once, which is open.** Before the tunnel: registered, but every call ended at the router with 408 (the INVITE went to the address translation of Docker and WSL and stopped there), the caller heard "not reachable". With the tunnel: registered in 6 to 8 s, Contact the tunnel address, 300 s. The router sent calls from its public address: refused by the ACL (403) until `ACCESS_ALSO`, the answer sent past the tunnel until it was routed through it. Then both calls were answered with the tone, Maxi heard his echo. Call 1: 27.9 s of audio in, frames every 20.0 ms on average, longest gap 42 ms, caller number arrived (national form). Call 2: 21.2 s, longest gap 129 ms, keys 1 and 2 arrived as `DTMF_END`. Above the probe's floor 3.7 s and 3.6 s (quiet speech, §10). Not measured: two calls at once, delay from mouth to ear, transfer |
| 29.10.2026 | T-10.7 | `python -m evals.voice` in the speech image on the workbench's graphics card: the 56 cases of `evals/cases/` spoken by `kerstin-low` (steady) through the modelled line, heard by the service's ear (Whisper large-v3-turbo behind the segmenting ear), no key terms | **Hard 0 with both models, every read-back checked.** Scripted: cases as text 56/56, as heard 10/56; qwen3.6-35b-a3b: 29/56 and 14/56. Numbers of single-number lines right 8, silently wrong 1 ("Zweimal die S 12" heard as "S2" and taken), asked 7 of 16; dish names 1 of 4 by letters. No speech in 7 lines ("Ja.", "Sesam.", "Keine.", "Nein, danke.", "... hallo ..."). Line noise heard as no speech; noise variants that got to their read-back 3/39 (scripted) and 5/39. Medians: agent's mouth to the first audio of a read-back 0.06 s, ear after the last frame 0.15 s (max 2.8 s), core per turn with setup 2.5 s on qwen. The ear's miss after silence, §12 |
| 29.10.2026 | T-10.7, line with noise | the same run on a line that carries band-limited noise of about -55 dBFS around and under every sentence (`speech_bench.on_the_line`) instead of digital silence; scripted model; engine tests in the speech image | **Hard 0, every read-back checked (3/3).** Lines without speech 2 instead of 7 ("Keine.", "... hallo ..."); single-number lines 8 right, 3 silently wrong, 5 asked of 16, the wrong ones all numbers with a letter ("S 12", "Sushi zwölf", "45g" heard as "5 und 40 D", §12 "numbers with a letter"); cases as heard 9/56. Engine tests 9/9: the answer after 4 and 10 s heard in `thorsten-medium` and `thorsten-high`, the quiet line alone no speech. The detector unchanged |
| 02.11.2026 | T-9.8 | `python3 -m scripts.voice_drill` on the workbench on the separate networks, `backend` internal as in production, with eight new points and `voice` cut off by `docker network disconnect` | **35 of 35 points.** The 27 points of before all passed. Cut from Asterisk: the team rang after 5.3 s, 8.4 s after a cut mid-call. Cut from the database: after 8.3 s, 12.4 s after a cut mid-call. The next call was the AI's. Asterisk reached `voice` and not the database, by name or by address; the database has no default route. The production files themselves: docs/13 §3 |
| 14.11.2026 | T-10.2 | The outage map on the wire, row by row: the product's `asterisk` and `voice` (Whisper on the CPU, Piper, `qwen3.6-35b-a3b`) registered at the pilot's router through the tunnel, `main` at `10ec06a`, calls from Maxi's mobile to the test number, the restaurant's main number as the team telephone, opening hours open. Times are Asterisk's own log (arrival to "to the team"); the clock at the telephones was not written down per row: Maxi confirmed afterwards that every row that rang stayed clearly under 30 s from placing the call (14.11.2026), and the sheet was not scanned | **Six rows go, two no-go.** Trial call: answered and greeted, no team ring. `voice` down: to the team 4 s after arrival, answered, audio both ways; Asterisk died with a segmentation fault 44 s later and restarted (#768). `voice` killed 16 s into a call: to the team in the same second. Model unreachable: outage sentence, to the team 17 s after arrival, 4 s after the failure. Handover asked for: to the team after 15 s, audio both ways; the team telephone shows the test number, not the caller. Team does not pick up: 30 s of ringing, card `noted` in the same second, the sentence played. Loop test: software off, the main number rings as always, nothing reached us. **No-go:** Asterisk stopped or killed: the caller hears the network's "not reachable", no telephone rings, because only the AI telephone is assigned to the test number; the router dropped the killed registration within a minute. A second caller during an AI call: handed over in the same second, the router rang nothing for 30 s and refused nothing, a callback card. The router dials its own main number from the AI telephone without trouble. Before the run the router was unreachable from 11:23 to 11:35. Findings: #768, #769 |
| 22.11.2026 | T-10.2, Maxi's reading | no new measurement: the run of 14.11.2026 read for G0 | **Go with conditions.** G0 takes the six go rows. The no-go rows Asterisk down and second caller are limits of the router access; the second caller counts as the failed router test that starts T-10.12, and both rows and the third caller are run again on the trunk |
| 14.11.2026 | #768, Asterisk crash after a team leg | The crash of the wire run reproduced on the stand-in router: `voice` stopped, calls that the team takes, Asterisk 22.11.0 died with a segmentation fault after the 2nd, 4th or 5th such call in three runs; a core dump (started with `-g`, WSL's crash folder) shows it in musl's `pthread_exit`, walking the list of locks the call's thread still holds. Cause upstream: `ast_websocket_client_connect()` keeps the lock of the media channel when the connection fails (Asterisk issue #2121, fixed in 22.12.0, no image of it yet, #775). The dialplan now asks `voice` at `/media/ready`, with the media token, before it dials it; the deep review showed that the tokenless `/health` let a `voice` with another token through to the crashing path | **55 of 55 drill points** after the merge of #774 (its point "Asterisk lived through every drill" included), five new: no media connection tried with `voice` down, frozen or holding another token, the team rings for the last one, Asterisk up after five voice-down calls; the new points failed before the change (Asterisk gone after the 4th call; with `/health` as the question the refused connection was still tried). The team rings 2.4 s after the call with `voice` down or frozen, 4.1 s before, 0.2 s with another token. One run of the voice-down drill rang after 28.3 s while a review agent ran its own Asterisk containers on the same machine; three runs before and after, 2.4 s; the cause was not found |
| 15.11.2026 | #637, a watermark on the modelled line | `python3 -m scripts.watermark_line --speech DIR` in a cloud session (4 CPU cores shared with other builds, load average 30 to 50; no Docker, no SIP, no Hugging Face). Speech: 18 English sentences (1.4 to 6 s, 83 s in all) of the free flite voices `slt`, `rms` and `awb` through ffmpeg 6.1.1, 16 kHz; Piper's voices could not be downloaded here. Three watermarks: a classic spread spectrum mark written for the script (zero-bit, keyed pattern in the band at -20 dB under the speech envelope, detected blind to delay by circular correlation with a drift search); Resemble AI PerTh 1.0.1 (`resemble-perth`, weights in the wheel; torch 2.15.0 CPU); Meta AudioSeal 0.2.1 and WavMark 0.0.3 installed but their weights live on Hugging Face, which this session cannot reach | **Spread spectrum survives every modelled stage:** found in 18 of 18 sentences at every stage, z score min 16.2 after A-law, 14.1 with line noise, 13.9 with 3 % lost packets, 12.6 with offset and 100 ppm drift, 7.6 after GSM-FR, 8.3 after Opus (threshold 6); false positives 0 of 18 per stage, and 0 of 900 tries with foreign keys on unmarked noisy speech (max 5.65). Marking costs 1.4 to 5.4 ms per second of audio, detection about 36 ms per sentence: inside the mouth's share of the 1.5 s voice to voice (§6). Its price is the strength: at -20 dB the mark is 26.6 dB under the speech (not judged by ear); at -25 dB only 61 % of the sentences are found after GSM, at -30 dB 6 %. **PerTh does not survive** (two sentences, the full run did not finish under the load): score 0.92 and 1.00 after the band, 0.60 and 0.87 after A-law, 0.41 and 0.62 with line noise, 0.10 and 0.47 after GSM, unmarked 0.06 and 0.00 (threshold 0.5); it marks below 2 kHz at 32 kHz and takes about 1 s to mark and 1.6 s to detect per second of audio on this loaded CPU, which alone would break the 1.5 s. **AudioSeal and WavMark not measured** (no weights here). Open: the real SIP leg (§10, "Handover: #637") and AudioSeal on the workbench |
| 23.11.2026 | #637, the spread mark with the Piper voices | `python3 -m scripts.watermark_line --piper deploy/speech/run --methods spread --write DIR` on the workbench in the voice image (numpy, `piper-tts` 1.8.0, no ffmpeg, so no codec stages), `main` at `00881c4` merged into the branch. Speech: the script's five German sentences with the four Piper voices of the speech kit (`karlsson-low`, `kerstin-low`, `thorsten-high`, `thorsten-medium`), 20 sentences, 74 s | **Found in 16 to 20 of 20 per stage, never a false positive.** Clean, band, 8 kHz and A-law: 20 of 20 (z min 7.2 to 8.9, unmarked max 5.0); line noise seed 1, packet loss and offset: 19 of 20; offset plus 20 ppm drift: 16 of 20. Unmarked speech stayed at or under 5.12 at every stage (threshold 6). Every miss is the fifth sentence, "Ja, gerne." (0.72 to 1.16 s): with `karlsson-low` it is lost at seven noisy stages, with the other three voices at one or two; every sentence of 3.2 s or more is found at every stage. Marking costs 1.3 ms per second of audio. Not run: AudioSeal, WavMark, PerTh, the codec stages and the real SIP leg (§10, "Handover: #637") |
| 24.11.2026 | #775, the own Asterisk 22.12.0 image | Built from the official tarball (sha256 as published, signature of the Asterisk Development Team checked) with Alpine's musl patches (`deploy/asterisk/image/`), on Docker Desktop (WSL). `sh scripts/asterisk_image_check.sh <image>`: the product's media `Dial` against a `voice` that refuses the connection, one whose name does not resolve and one that takes it and answers nothing, three calls each. Then `python3 -m scripts.voice_drill` from the branch | **22.11.0 (vendor image): Asterisk died with a segmentation fault (exit 139) at the first refused connection, and at the second unresolved one** (Asterisk issue #2121). **22.12.0: every failure ended the `Dial` as `CHANUNAVAIL`, Asterisk stayed up, the next call ran**, the frozen `voice` too (issue #1979 still held; not so: that stand-in closed every connection at once, re-measured on 25.11.2026). Drill: **58 of 58 points**, "voice down for 5 calls: Asterisk stays up" and "Asterisk lived through every drill" among them; the team rang after 2.5 s with `voice` down, 0.3 s when it refuses, 2.6 s frozen, 8.1 s after a freeze mid-call, 6.2 s with the database down. The probe of `/media/ready` stays: without it a `voice` that is down rang the team after 4.1 s (#768). Go: pinned in `docker-compose.yml`, the drills take it by `extends` |
| 25.11.2026 | Deep review of #972, the image check made to prove what it says | `sh scripts/asterisk_image_check.sh maex-voice-agent/asterisk:22.12.0` from WSL with the review's fixes: Asterisk started through the image's entrypoint with the service's command (`-f -T -n -U asterisk -p`) and rights (`cap_drop: ALL`, five `cap_add`, `no-new-privileges`), 33 modules the dialplan, features.conf and pjsip.conf need, a frozen stand-in that holds every connection (`nc -lk -p 8001 -e sleep 600`) and each Dial's duration logged | **A frozen `voice` ends the media Dial as `CHANUNAVAIL` after 4.0 s** (4,003, 4,002, 4,004 ms: twice `connection_timeout`), Asterisk up, the next call runs; every module runs; exit 0 in 40 s. With the stand-in of #972 put back the same image ends each "frozen" Dial after 1 ms and the check now fails: the CI log of #972 shows its three "frozen" Dials in 0.29 s, so that case was never measured before |
| 27.11.2026 | #1045, the caller who hangs up while the team rings | `python3 -m scripts.voice_drill` from WSL on the branch (`main` at `eb540b3f` plus the drill), the own Asterisk 22.12.0 image, `voice` on the default `VOICE_LEFT_MIN_RING_SECONDS` (5); callers 134 and 135 press keys, the team telephone rings (`TEAM_AWAY=ring`) and the drill hangs up the caller's side of the router's Local channel | **60 of 60 points.** 134, hung up 8 s after the router saw the ring: `waited` 8.620 s, `noted`, one report, `callback`, one card under its number. 135, 1 s after the ring: `waited` 1.295 s, `none`, one report, `transferred`, no card |
| 28.11.2026 | #550, T-10.14, voice to voice by stage | `python -m evals.latency` in the image of `voice` on the workbench, commit `ee21403d`: the service's ear (Whisper large-v3-turbo on the RTX 4080) and mouth (Piper), `CallHandler` with `qwen3.6-35b-a3b` on llama.cpp (`--parallel 1`, the same card), six eval cases spoken by `kerstin-low` through the modelled line on real time, 1, 2 and 3 simultaneous calls, six rounds each | From the end of the caller's speech to the first audible frame, p50 / p95: **5.22 / 7.80 s** at one call, 7.08 / 10.85 s at two, 7.60 / 11.44 s at three; target p50 1.5 / p95 2.5 s (Maxi, 27.11.2026) missed at every level. The model takes 72 to 81 % of a turn; without it the path takes 1.41 to 1.50 s p50 (turn end 0.77 s, ear 0.34 to 0.53 s, mouth 0.08 to 0.10 s, line 0.06 to 0.08 s). At two and three calls the one slot of the model server queues the calls: 10 of 30 calls went to the team, 9 at the turn deadline. Python and the database outside the tools 4 ms, tools 9 to 11 ms p50. Stages, cold runs and limits: docs/22 "Result of 28.11.2026" |
| 07.12.2026 | #1104, the ear during the turn end (#1161) | The same `evals.latency` call as on 28.11.2026 on commit `855516ed` | Without the model **1.00 / 1.21 s** at one call (1.48 / 1.65 s on 28.11.2026), 1.00 to 1.05 s p50 at two and three; end of speech to the core's turn 0.78 to 0.80 s p50. Total 4.35 / 6.43 s at one call, 5.61 / 9.07 s at two, 6.81 / 11.29 s at three, the model 77 to 83 % of a turn. No engine request in vain (147 of 147 early requests used; the synthetic caller does not pause 0.3 to 0.7 s). docs/22 "Result of 07.12.2026" |
| 12.12.2026 | #1182, a caller who hangs up while the AI's leg rings | The branch's `extensions.conf` and `render.sh` on `maex-voice-agent/asterisk:22.12.0` (the product's entry, `-vvv`), a stand-in `voice` on the same network that answers `/media/ready` and `/team`, takes the media WebSocket (answers its pings) and never sends `ANSWER`; calls by `channel originate Local/s@ai`, the caller's side hung up after 6 s, 2 s and 13 s | 6 s and 2 s: `Dial(...,10,grS(3600))` rang, its status `CANCEL`, `h` took the new branch and reported `missed?left=1&waited=6.203&ai=1` and `waited=2.304&ai=1`. 13 s: the AI leg rang out (`NOANSWER`), the team leg rang, `h` took the old path and reported `left=1&waited=2.958` without `ai`. Whether the caller hears the ringing of `r` through the pilot's router was not checked (no SIP leg) |
| 19.12.2026 | #1104 L4, turn end 0.7 s against 0.5 s | `evals.latency` at one call on commit `3feccf73` with 16 G1 cases, twice per setting, and an ear-only run of every caller line at 0.7, 0.6 and 0.5 s (four Piper voices for the G1 lines) | Whole turn 3.57 / 5.56 s at 0.7 s, 3.79 / 6.02 s at 0.5 s; end of speech to the core 0.89 and 0.86 s p50: the ear's 0.53 s, not the turn end, is what the turn waits for, so **no gain, the default stays 0.7 s**. No spoken line cut at any setting; a phone number in groups is cut from shorter pauses at 0.5 s. 25 of 50 closing yeses unheard at both settings (§12). docs/22 "Result of 19.12.2026" |
| 20.12.2026 | #1104, a fresh detector for the caller's answer | In the image of `voice` on the processor, Whisper on the graphics card: one-word answers, short sentences, the noises of `ear_floor.py` and cut words behind 1 to 30 s of line noise (four Piper voices, three seeds); the read-back as an echo in a simulated call with the real session, ear and detector; 120 spoken "Nein.", "Nee.", "Nein, das stimmt nicht." and "Ja." per quiet length | **Go**: one-word answers behind 12 to 30 s of quiet 12 to 73 %, "Ja, passt so." 82 to 100 %, noises as after a short quiet. A restart by the length of the quiet: no go, it hears the agent's echo (§12). Open: real voices, the echo of the pilot's line |

---

## 12. Open questions

- **A short answer after the silence of a read-back: an artifact of the line model, to confirm
  with a recording (T-10.7, 29.10.2026; corrected the same day).** The first audio evals sent
  digital silence around every sentence, and after seconds of it the service's ear (segmenting
  ear, Silero with its state carried from window to window) took a short answer for no speech
  or found none at all, in every voice. Measured the probabilities of one answer by what came
  before (two voices): no silence 6 and 11 of about 40 windows at 0.5 or more, 10 s of digital
  silence 0, 4 s of full-band hiss 0, **4 s of noise in the band of the line 27 and 21**.
  Resetting the detector's state after silence (Maxi's option A) made it worse twice (a fresh
  state was heard less often than one with a second of history) and was reverted. No line
  carries digital zeros, so the line model now carries band-limited noise
  (`speech_bench.on_the_line`, about -55 dBFS); with it the answer is heard after 4 and 10 s
  in both voices and the quiet line alone is never speech (`test_telephony_speech_engines.py`),
  and the detector stays as it was. Open: a recording of real line audio through the router
  (T-10.1 step 2 setup) to confirm the level and kind of noise; until then the threshold
  and the 256 ms stay as measured in T-10.3.
  **Found again on 19.12.2026 (#1104 L4 run) and fixed on 20.12.2026: the longer the line was
  quiet, the less the detector heard, with the line's noise too.** In the latency run 25 of 50
  closing "Ja, passt so." found no speech: a guest is quiet for 12 to 30 s while the agent reads
  back. Now the session tells the ear when the agent's sentence is over (`Ear.listen`), and a
  fresh detector judges the answer; it hears the last second of the line first, not an empty
  state, which was the option reverted above. Measured in the image of `voice` with the line noise
  of the model, four Piper voices, three noise seeds, the answer 0.5, 1.5 and 3 s behind the end
  of the sentence, 17 lengths of quiet, at least 8 windows of speech counted as heard:

  | | Before, 1 to 3 s of quiet | Before, 12 to 30 s | Now, 12 to 30 s |
  |---|---|---|---|
  | One-word answers (Ja, Nein, Zwei, Genau, Okay, Stimmt) | 79 % | 12 % | 73 % |
  | Short sentences ("Ja, passt so.") | 100 % | 82 %, at 30 s 28 % | 100 % |
  | Noises of `ear_floor.py` and cut words counted as speech | 2.3 % | 0 % | 2.1 % |

  - **Why not a restart after every 2 s of quiet, the trial of 19.12.2026:** it hears the same
    answers, but also the agent's faint echo on the caller's line while the agent speaks. In a
    simulated call (real session, ear and detector, the read-back 200 to 400 ms late on the
    caller's line) a "Ja." said inside the read-back and nothing behind it reached the core as the
    answer in 108, 66 and 35 of 162 calls at an echo of -32, -34 and -36 dB. Whisper wrote "Ja." for
    some of them, which books. With `Ear.listen` it is 18, 5 and 1 of 162, the same as before
    the fix, and 0 of 162 without an echo.
  - **On a line with an echo of -34 to -42 dB** the yes behind the read-back arrives a little less often:
    86 to 96 of 108 calls instead of 95 to 103, because the last words of the echo can be a turn of their
    own. Without an echo 108 of 108 instead of 95. How loud the echo is on the pilot's line is not known.
  - **Its faults are those it always had after a short quiet.** Of the noises only the voiced buzz
    reaches the floor, the one of 300 ms nearly always, those of 200 and 500 ms seldom; a cut word
    did once in 3,672, clicks and breaths never, and a minute of line noise alone is no speech.
    Whisper makes "Vielen Dank." of the buzz, with the key terms of an order the names of those
    dishes; neither confirms anything (#953). A one-word no can be heard as a yes: 9
    of 120 spoken "Nein." arrived as "Okay." or "Ja." and 5 of 120 "Nee."; after 2 s of
    quiet it was 9 and 3 before the fix too. "Nein, das stimmt nicht." never became a yes.
    Neither the windows of speech nor Whisper's confidence separate such a no from a real "Okay.".

  A guest who thinks for 7 s before a one-word answer is heard less often again (28 of 48, before 3).
  Synthetic voices and line noise only; `ear_floor.py --quiet 30` repeats the noise cases.
- **The floor of 256 ms and one-word answers (#678, Maxi 13.11.2026: measure, then set).** The
  floor stays at 8 windows until the numbers of test calls with own voices are in (no customer
  audio). `VOICE_EAR_MEASURE=true` makes the service log one line per utterance, `ear measure:
  windows=N floor=8 below=True heard='...'`, and asks Whisper also below the floor, only to log
  what it would have heard; the caller still gets no speech. Outside `ENV=dev` and `ENV=test`
  `voice` refuses to start with the flag on (#888 S13): the transcripts would stay 14 days in
  journald; the workbench runs `ENV=dev`. `scripts/ear_floor.py` runs the same
  count on Piper voices and synthetic noises in the image of `voice` (`--run-dir`, `--whisper`),
  and turns the log lines of two test calls (`--from-log`, `--noise-log`) into a table and the verdict. Decision rule: the floor
  becomes the smallest window count that no click or breath of the test calls reaches and every
  short answer ("Ja.", "Nein.", "Zwei.") reaches; if the highest noise is not below the lowest
  answer, the floor stays and the text of the short finals decides (a click Whisper turns into
  "Ja." would be a yes, hard rule 3).
- **A caller's leg left open after the team hung up (seen once, 14.10.2026):** in the drill
  "voice frozen" of the first of two runs on the branch of T-1.11 part 2, the team leg rang and
  hung up, and the caller's leg stayed up on the stand-in router for the 60 s the kit waits; the
  product's Asterisk logged nothing after "to the team". The second run, and every run of part
  1, ended the call. The backstop of the dialplan is an hour. Watch for it in T-10.2: a real
  caller hangs up, but the line stays busy until then.
- **SIP trunk (T-10.12, deferred):** which provider; which forwarding types the restaurant's carrier
  offers in its network, whether the caller number is passed, what a forwarded minute costs, how
  long a no-answer forward waits; whether one number can be ported while the internet contract
  continues.
- **Router path:** whether the router lets an IP telephone hand a call to a team telephone; what a
  second and third caller hear; whether two calls at once reach the AI telephone (moved to G6 by D40; T-10.1 step 2,
  open). A VPN peer may register as an IP telephone and gets calls (28.10.2026, §3).
- **The tunnel to the router (T-10.2):** `deploy/asterisk/docker-compose.tunnel.yml` puts the
  WireGuard container next to the product's `voice`; on the workbench on 29.10.2026 the product's
  Asterisk registered through it, with `voice` healthy behind it. Open: whether the server of the
  test phase reaches the router the same way (the overlay on top of `deploy/docker-compose.prod.yml`
  is untried), and that its endpoint and `ACCESS_ALSO` are looked up once, so a new public address
  of the router breaks the line until both containers are recreated. Test phase only: in operation
  the trunk takes the calls.
- **Legal (D21, answered 20.10.2026, `docs/09_OPERATIONS_LEGAL.md` §1 L6):** live audio streamed
  to a speech service without storage is no recording in the sense of E11, when the service keeps
  audio and transcript only for the request, stores nothing afterwards and does not train on it.
  Before the first real call on a speech service: zero retention written into its DPA, provider-side
  audio logging off. In the test phase no audio leaves the workbench.
- **Texts that still name the voice platform:** the headers of `prompts/tools_v1.md` and `prompts/tools_v2.md`, comments in `api/telephony/`, `docs/03`, `docs/04`, `docs/08` and `docs/10`. They change with the first build package; a change under `prompts/` needs an eval run.
- **From T-10.3, numbers with a letter, what the number rule does not catch** (the prefix
  heard as "ist" is fixed since 12.10.2026, §6): (1) the letter is dropped completely,
  "Ich hätte gern Es zwölf" heard as "Ich hätte gerne zwölf" (8 of 16 utterances of that
  one sentence over all ears, 1 of 4 on the picked ear). Nothing in the transcript tells it
  from the plain 12; on the real menu 30 of the 37 S numbers also exist as plain numbers,
  so asking on every bare number would cost a question on most plain orders. Not built; the
  read-back names the dish. (2) **The trailing letter on the real menu** (run of
  12.10.2026, §11): 87 of the 173 dishes carry a letter a to g, and all 27 silent wrong
  numbers of the picked ear were among their 348 utterances (7.8 %). **The letter heard as
  a word is fixed since 13.10.2026** (eval `abholung_0080`, Maxi's programme of 12.10.2026:
  silent wrong to zero, then 90 % right): "Nummer 26 der", "27 die", "30 ja", "27 äh", with
  nothing but filler behind the word, ask "Meinen Sie Nummer 26, ... oder Nummer 26d, ...?" where the menu
  has the lettered number, the way "ist" in front of the number does since PR #257. The
  recording judged again: 14 instead of 27 (4.0 % of the 348, 2.0 % of all card numbers).
  **Left, and not catchable by a rule:** the letter gone with nothing behind the number (4:
  "Nummer 36e" heard as "Nummer sechsunddreißig", the same as (1)), the letter heard as
  another letter of the menu (6, g as D 4 times), other digits (4). Words the rule leaves
  alone on purpose: "bitte" (heard once for b by a Whisper ear), because "die 20 bitte" is
  how a plain order ends. **The second run (13.10.2026, §11) confirms it:** none of the 20
  silent wrong card numbers of the picked ear is a letter heard as a word any more, 11 are
  the letter gone without a trace. It also shows where the questions come from: the picked
  ear writes 23 % of the two-word sentences in another language or as noise, Whisper with
  the language set 3 %. So the way to 90 % right is the ear, not the rule: an ear that is
  held to German (to check: whether Parakeet v3 can be, else Whisper turbo with key terms,
  whose dropped prefixes and letters then need the read-back), measured on what guests
  really say. **Spoken orders (13.10.2026, §11):** 180 orders of 2 to 12 dishes by number,
  judged per order. The best ear (Whisper turbo) takes 62 % of the orders completely right
  and 18 % with a dish or quantity the guest did not say; per dish said that is 5 to 7 %
  on every ear, and it adds up with the length of the order (2 % wrong at two dishes, a
  third at twelve). Canary, the ear held to German, is no better than Parakeet on orders.
  What this means for the build, each a decision or a task of its own: (a) the read-back
  with its correction (PR #271) is what makes an order right, not the ear, so it has to
  name every dish with its number and survive several corrections in a row; (b) the turn
  must not end before 700 ms of silence while an order is being said, or one order in ten
  is cut in two (T-10.4 and the turn detector); (c) the agent already says back what it
  understood after each sentence, and a long order said in one breath takes that chance
  away, so asking for the dishes a few at a time is worth a try in the prompt; (d) words
  the ears write for a letter or a number of synthetic voices ("dreißig Zi", "die FENF")
  are not worth a rule before real voices are heard. Next: real voices (T-10.7).
- **From the run on the real menu, key terms do not scale to a whole menu** (and the full menu may go into no model context, hard rule 6; the kit hands over a window of 10 names per utterance since 12.10.2026)**:** a dish name heard
  with its key term arrives in 90 % instead of 24 %, but only 25 of the 173 names fit the
  ear's prompt at once. T-10.5 ("key terms from the active menu") therefore has to choose the
  terms per turn, for instance the dishes that are in question at that point of the call,
  instead of handing over the menu. **Built so with T-10.5 (§6):** the dishes the agent just
  named, then the order. Not measured yet on calls: how often a guest's answer is a dish the
  agent had named (T-10.7).
- **From T-10.3, what the synthetic callers cannot say:** the measurement ranks the engines, it
  does not predict real callers. The same sentences spoken by people over a real line are T-10.7;
  the thresholds of §6 are confirmed or changed with those numbers.
- **From T-10.3, the model files are not pinned:** the packages in the image are, the weights the
  kit downloads are whatever the model repositories hold that day. A later run can measure other
  weights than the two runs in §11; pin them when a number has to be reproduced exactly.
- **From T-10.3, the voice (D4):** Maxi finds the test-phase voice not clean enough for customers; his own voice as the mouth is an idea kept for the measurement of the operation services (`docs/01_STATUS.md` D4).
- **From T-10.3, licences:** the Piper package (`piper-tts` 1.8) is GPL-3.0-or-later, the voice
  `thorsten` is from a CC0 data set; Parakeet v3 is CC-BY-4.0, its ONNX runtime wrapper MIT; Whisper
  and its wrapper are MIT. On the T-10.3 bench they ran as separate programs; the service `voice`
  imports Piper in-process (`api/telephony/adapters/tts_piper.py`, loaded by `telephony/adapters/speech_engines.py`).
  **Legal check, 20.10.2026 (`docs/09_OPERATIONS_LEGAL.md` §1 L16):** no duty while the software
  runs only as our own service; once a copy is handed to anyone else (E16), a shipped `voice` would
  be one combined work with Piper, and Maxi then picks Piper behind a process boundary, `voice`
  under the GPL, or Piper not shipped. Parakeet (CC-BY-4.0) needs its attribution when shipped. In
  operation the plan is EU services anyway (§6).
- **From T-10.3, candidates for operation (web research of 12.10.2026, not verified, no account
  yet):** the speech-to-text and text-to-speech services of the text model's favourite vendor
  (docs/18 §3), and one vendor with an EU endpoint for both. Where each processes data and whether a
  data processing agreement exists is checked before the first key is used on anything but invented
  sentences.
- **Team reachability, decided 20.10.2026 (Maxi):** a handover by the agent outside the opening
  hours rings nobody, and the agent writes the callback card at once (the outage paths ring
  `TEAM_PHONE` at any hour, rule 5); inside them the call goes to the team, and the dial
  result decides (T-10.8, §5). The text phone and the evals have no dial result and keep the
  opening hours alone.
- **From T-10.1 step 1, for T-1.11:** the media socket of the spike has no access control, which is
  fine on a network of its own without a published port; the service `voice` needs one (the
  connection in `websocket_client.conf` can carry a user name and password, and TLS). **Built
  with T-1.11:** Basic credentials with the media token on both doors of `voice`; TLS between the
  two containers of one network is not. The Asterisk
  image was a third-party build, pinned by digest; since #775 it is built from the official
  source (Maxi, 23.11.2026), with Alpine's musl patches. The containers of the voice layer are to start as an unprivileged user from the beginning (the probe does,
  Asterisk drops root itself).
- **From T-1.11, what the team sees on a handed-over call:** the team leg carries the user of our
  registration as its caller (`from_user`), not the guest's number; the router authenticates us by
  it. Whether the pilot's router shows the guest's number when we also send it (P-Asserted-Identity)
  is a point for T-10.2. The team needs it to call a guest back.
- **From T-1.11, container logs on the server:** no number is in them by design (the drill checks),
  and on the server they are kept 14 days at most: production logs to the host's journald with
  an age limit (`deploy/journald.conf`, T-11.7, docs/13 §3). Asterisk keeps no call detail records
  and no queue log (`deploy/asterisk/conf/cdr.conf`, `logger.conf`).
  A refused INVITE (#252 finding 12, 21.10.2026) writes no number either: the ACL refuses it
  before identification and logs the sender's address and port. The line with the From URI
  (`log_failed_request`, a notice) comes only for a request that passed the ACL and matched no
  endpoint; the ACL and the endpoint's `match` take the same list (§3), so none does. Notices
  cannot be dropped from the log instead: the dialplan's own lines are notices, and the drills
  read them (`deploy/asterisk/conf/logger.conf`). A list that lets more through than `match`
  takes would bring the line back with the caller's number; the drill "stranger" shows it. The
  address of a refused sender stays in the log until the 14 days above.
- **From T-1.11, a stopped container's name:** in WSL the name lookup of a stopped container (`voice`,
  `db`) takes about 5 s before it fails ("Try again"), and that is most of the time to the team in
  those two drills. On the server it is measured again (T-10.2); a lookup that fails at once would
  bring both under a second.
- **From T-1.11, not built:** the hold sentence while a turn runs (§4). A `voice` whose process
  answers pings but holds a call and does nothing (a worker stuck while the event loop runs) is
  ended only by the backstop of an hour; the session's own deadlines cover the known ways (§4).
  TLS and the public
  media address for a trunk (§3), and with that address the media range of `rtp.conf` published on
  the server, exactly that range, with the port test's allow-list for it: published without the
  address it would carry nothing, so production publishes nothing beside the proxy until then
  (Codex on PR #297). `voice` holds its live calls in one process, so a restart sends every live
  call to the team, as the drill of a crash shows.
- **From T-10.13, a mailbox on a listed number:** a mailbox that answers within the 30 s of the
  leg keeps the call, and `TEAM_PHONE` never rings (§5). For now a number on `TRANSFER_TARGETS`
  has no mailbox, or its forwarding on no answer is off. The way out, if a mobile with a mailbox
  has to be on the list: the team member presses a key to take the call (Dial's `U()` with a spoken
  prompt), else the leg counts as not answered. Maxi's call; it needs a recorded prompt.
- **From T-10.8, a team that does not pick up (built 20.10.2026, §5):** open around it:
  - A caller who hangs up after the handover and before a team leg answers: the extension `h`
    reports it, and the card is written once the team rang 5 s (#888 round 3, above; Maxi's
    decision of 26.11.2026, #1062); the workbench drill for it is #1045.
  - The card carries the reason of the transfer and what happened, not the guest's words: the
    conversation's state is gone when the report comes. Kept in the line's memory with the number
    the guest named, if the team asks for it.
  - A card is lost when `voice` or the database is down at the report (the team telephone rang,
    rule 5, and the caller hears to call again). Writing the report to a spool on the
    announcements volume, which `voice` reads at its start, would keep it; not built, it would
    keep numbers outside the database's deletion periods.
  - In mode paused every team leg nobody answers is a card and a push: wanted, since the team
    phone does not show the guest's number, but it can be many while the team is away.
  - The sentences are drafts (docs/05 §6), like every other say text.
  - A report that comes before the call row is written finds nothing: `voice` took more than
    the dialplan's 10 s to open the call (each statement is bounded at 2 s, so only a database
    slow on every one of them), the dialplan rang the team, and a busy team answered at once.
    No card then, and nothing is played (the leg was not answered). Not retried.

---

## 13. Ways out, in this order (each one Maxi's decision)

1. The router path fails (handing over to the team, VPN, the call limit): the SIP trunk is brought
   forward (T-10.12).
2. A no-go in T-10.1 to T-10.3 that the trunk does not cure either: a hosted voice platform, with
   our conversation core behind it. The comparison of 07.10.2026 and its first candidate are kept
   outside the repository.
3. Eight weeks after T-10.4 starts without a passed outage drill and 20 role-play calls: the same.

**Not part of this layer:** hardware bought for the restaurant during the pilot (D40: nothing that costs money before sales; a device there is G6), recording, a multi-agent setup,
local models in operation, and the two model variants of §6 as product code.
