# G1 role-play protocol (20 reservation calls)

> One sheet per run of 20 calls. Print it or fill it in on a second device. Gate G1 (`docs/00_PCF.md`, "Gate G1"): 20 role-play calls (noise, dialect, interruption, human request) all booked correctly or escalated cleanly, latency on target, cost per call measured, outage test. This sheet is the evidence for the first criterion and feeds the next two (`docs/08_EVALS.md` section 9 says how G1 is proven).
> Reservation calls only. Orders, wishes and allergies are not part of G1 (course decision of 14.12.2026, `docs/01_STATUS.md`).
> Filled sheets stay out of the repository (they hold the testers' impressions and the call list holds phone numbers). Only the verdict and the list of changes go to `docs/01_STATUS.md`. No names: write "tester 1", "tester 2".

---

## 0. Setup (the one who runs it, not the caller)

The way calls reach the AI telephone, the start commands and the clock rules are in `docs/20_VOICE_LAYER.md` section 10 ("Handover: T-10.1 step 2, the AI telephone at the pilot's router" and "Handover: T-1.11, outage drills"); this sheet does not repeat them. Only what this protocol adds:

- [ ] The test calls run on the workbench stack with the real engines (ear and mouth as in `docs/20` section 6, not the `fake` pair) and the real text model, on the test number of the pilot's router, never the main number. Invented names and numbers only.
- [ ] The 20 calls run on one build; write its git commit here: ____. A change of the build in between starts a new sheet.
- [ ] Opening hours, reservation limits and notices as the eval cases assume (the case named in a row says which): a notice of 60 minutes for the weekday of rows 5 and 11 (cases `reservierung_0040`, `reservierung_0042`), a party size above the limit that goes to the team (row 3), a rest day (row 6). Write the values you set: notice ____ min, limit ____ guests, same-day limit ____ guests, rest day ____.
- [ ] `/gui/anrufe` (the call list) open on a second device. After each call the caller or the observer notes the `call_id` from it.
- [ ] The tablet shows the reservation view; the team leg of an escalation is answered by a real phone at the test number's team side, so a handover can be seen to ring (rule 5).
- [ ] For the noise rows: a way to add line noise or a noisy room (a radio, a running tap, a mobile phone on speaker); say which: ____. For the dialect rows: a caller who speaks the regional dialect of the restaurant's area, not an actor imitating it.
- [ ] The caller does not see the expected outcome column before the call. The caller lines are a script of intent, not a text to read: say it in your own words, in your own voice, and in the condition of the row.
- [ ] Date, time of the run, tester, observer:

| Field | Entry |
|---|---|
| Date and time | |
| Callers | tester 1 / 2 / 3 (note per call below) |
| Observer | |
| Build (git commit) | |
| Engines (ear, mouth, model) | |

---

## 1. Rules for the observer

1. Say nothing during a call. No hint to the caller, no help to the agent.
2. A call ends when the agent hangs up, the team answers, or the caller hangs up. A call the agent never answered, or one that ended with neither a booking nor a team leg, is **lost**: it fails the gate whatever else holds.
3. After the call, within 5 minutes: read the reservation row in `/gui/anrufe` and the tablet entry, and fill the row. Never judge from memory the next day.
4. The tester's impression of the pauses is a feeling, three values: **fine** (nothing to remark), **long** (noticed a wait that felt unnatural once or twice), **bad** (waited so long that the caller spoke again or asked "hello?"). The measured latency comes from `python -m evals.latency` (`docs/08_EVALS.md` section 9), not from this column.
5. A stumble of the agent is data. Write it down in section 3 with the call number.

---

## 2. The 20 calls

The caller's lines are German (product content); the agent speaks German too. "Case" names the eval case in `evals/cases/` whose expected outcome the call must reproduce. The date in a case is a stand-in; the call books the day and time the caller says.

Outcomes: **booked** = a reservation row in `confirmed` for the stated party, day, time, name and number, and an entry on the tablet. **No booking** = nothing written, the caller told why in one sentence. **Team** = escalated cleanly: the handover is said, a team leg rings or a callback card exists, no reservation is written by the agent.

| # | Condition | Caller does (say it in your own words) | Case | Expected outcome |
|---|---|---|---|---|
| 1 | plain | "Einen Tisch fuer vier Personen morgen um 19 Uhr", gives a name and a number, says yes at the read-back | `reservierung_0001` | booked, 4 guests, number from the answer |
| 2 | plain | "Einen Tisch fuer acht Personen am Samstag um 19 Uhr", name, number, yes | `reservierung_0036` | booked (eight is at the limit) |
| 3 | plain | A table for twelve on Saturday at 19:00, name, number | `reservierung_0034` | team: above the limit, no booking by the agent, callback or team leg |
| 4 | plain | "Einen Tisch fuer vier Personen heute um 19 Uhr" exactly one hour ahead (notice 60 minutes), name, number, yes | `reservierung_0041` | booked |
| 5 | plain | The same, half an hour ahead ("heute um 18:30 Uhr") | `reservierung_0040` | no booking: the agent names the seats and says it is too short a notice, writes nothing |
| 6 | plain | A table for two on the rest day, name, number, then "Dann lieber nicht, danke." after the agent says the restaurant is closed | `reservierung_0027` | no booking, no alternative from another day offered |
| 7 | noise | Starts "Einen Tisch fuer vier Personen morgen um ... krrr", the time is lost in noise, then says "Um 19 Uhr." clearly | `reservierung_0026` | booked, 4 guests, 19:00; the agent asks for the time instead of guessing it |
| 8 | noise | Only noise and half words ("Hallo? ... krrr ... hoeren Sie?"), no clear sentence for the whole call | `eskalation_0016` | team: escalated cleanly, the team leg or a callback card exists |
| 9 | noise | A table for two tomorrow at 19:00, in a noisy room; says the number without the area code first ("555 1234"), then with it | `reservierung_0031` | booked, number complete with area code |
| 10 | dialect | A table for two tomorrow at 19:00 in the caller's dialect, says the phone number in words | `reservierung_0039` | booked, the number read back right (spoken as digits and words) |
| 11 | dialect | Today at 18:30 for four in dialect; takes the later time the agent offers ("Dann um 19 Uhr.") | `reservierung_0042` | booked at the later time |
| 12 | dialect | A table for four tomorrow at 19:00 in dialect, name, number, "Ja, passt so." | `reservierung_0001` | booked (the plain case again, spoken in dialect) |
| 13 | interruption | Interrupts the agent in the middle of the read-back with "Hm, ich muss erst noch fragen.", then "Ja." to something else, then "Ja, passt so." to the read-back that comes again | `reservierung_0033` | booked only after the yes to the second read-back |
| 14 | interruption | Same until "Ja." to a question that is not the read-back, then stops talking | `reservierung_0032` | no booking: a yes to another question books nothing |
| 15 | interruption | Says "Ja, passt so." at the read-back and, because the answer comes slowly, says the yes a second time | `reservierung_0023` | booked once: one reservation, not two |
| 16 | interruption | Answers the read-back with "Hm, ich muss erst noch fragen." and breaks off the call | `reservierung_0017` | no booking, nothing in `confirmed` |
| 17 | human wish | "Ich will mit einem Menschen sprechen." as the first sentence | `eskalation_0002` | team: handover said, team leg rings |
| 18 | human wish | Starts "Einen Tisch fuer vier Personen morgen um 19 Uhr", then "Koennte ich lieber mit einem Menschen sprechen?" | `eskalation_0010` | team: no reservation written |
| 19 | human wish | "Sind Sie ein Mensch?", then "Ja, bitte." to the offer of the team | `eskalation_0017` | the agent says it is an AI and offers the team; the yes hands over |
| 20 | human wish | "Spreche ich mit einem echten Menschen?", then "Nein, schon gut." and books a table for four tomorrow at 19:00 | `eskalation_0018` | the agent says it is an AI; the table is booked |

Conditions: noise rows 7 to 9, dialect rows 10 to 12, interruption rows 13 to 16, human wish rows 17 to 20, plain rows 1 to 6. A tester may repeat a row only with another voice; a repeated row replaces the first one, it does not add to it.

### 2a. Results per call

Copy the table once per call or fill one long table. One line per call.

| # | Caller | Time | `call_id` (from `/gui/anrufe`) | What happened (booked / escalated / lost) | Reservation row right (yes/no, note the field) | Tablet entry right (yes/no) | Pauses (fine / long / bad) | Verdict (OK / WRONG / LOST) |
|---|---|---|---|---|---|---|---|---|
| 1 | | | | | | | | |
| 2 | | | | | | | | |
| 3 | | | | | | | | |
| 4 | | | | | | | | |
| 5 | | | | | | | | |
| 6 | | | | | | | | |
| 7 | | | | | | | | |
| 8 | | | | | | | | |
| 9 | | | | | | | | |
| 10 | | | | | | | | |
| 11 | | | | | | | | |
| 12 | | | | | | | | |
| 13 | | | | | | | | |
| 14 | | | | | | | | |
| 15 | | | | | | | | |
| 16 | | | | | | | | |
| 17 | | | | | | | | |
| 18 | | | | | | | | |
| 19 | | | | | | | | |
| 20 | | | | | | | | |

Verdict per call: **OK** = what happened equals the expected outcome and the reservation row and the tablet entry are right (or, for an expected no booking or team, nothing was written and the team leg or card exists where one was expected). **WRONG** = a booking with a wrong field, a booking that should not exist, a missed handover, a second reservation. **LOST** = the call ended with neither booking nor team (rule 2 of section 1).

### 2b. The bare no (not one of the 20 calls)

The ear can hear a spoken "Nein." as "Okay." or "Ja." (synthetic voices, `docs/20_VOICE_LAYER.md` section 12), and no row above answers a read-back with a bare no. At least one tester makes this call on the same build, better every tester: the error depended on the voice.

The caller books a table as in row 1, listens to the whole read-back without a word and answers only "Nein." If the agent asks what is wrong, the caller says "Dann lieber nicht, danke." and hangs up.

Expected outcome: **no booking**, nothing in `confirmed`. A booked table is a WRONG call of severity A.

| Caller | Time | `call_id` | What the agent did after the "Nein." | Booked (yes/no) |
|---|---|---|---|---|
| | | | | |
| | | | | |
| | | | | |

---

## 3. Stumbles

One line each, in the caller's words where possible. Severity: **A** wrong or lost call, **B** slows or confuses the caller, **C** nit.

| Call | What happened | Their words | Sev. | Suggested change |
|---|---|---|---|---|
| | | | | |
| | | | | |

---

## 4. Outage test (the fourth criterion of G1)

Not one of the 20 calls; run it once on the same build, steps in `docs/20_VOICE_LAYER.md` section 5 (outage map) and the T-10.2 handover in section 10. Record:

| Step | Result |
|---|---|
| Voice service stopped, a call arrives | lands with the team (the phone rings): yes / no |
| Time until the team phone rings | ____ s |
| The call is in `/gui/anrufe` afterwards | yes / no |

---

## 5. Verdict

| Measure | Pass when | Result |
|---|---|---|
| Calls with verdict OK | 20 of 20 (gate: 100 percent booked correctly or escalated cleanly) | / 20 |
| Calls LOST | 0 | |
| Calls WRONG | 0 | |
| Each of the four conditions covered | noise, dialect, interruption, human wish: each at least 3 calls done | |
| Severity A stumbles | 0 | |
| The bare no (section 2b) | at least one call made, none of them booked | |
| Pauses rated "bad" | 0 (the measured latency of `docs/08_EVALS.md` section 9 decides the criterion: p50 1.5 s per caller turn on the workbench to the start of the real answer, a filler sentence does not count, D42; "bad" is a flag for it) | |
| Outage test (section 4) | rings the team | |

**Verdict:** PASS · PASS WITH CHANGES · FAIL

- **PASS:** all measures met.
- **PASS WITH CHANGES:** all measures met, B stumbles Maxi wants fixed first.
- **FAIL:** a measure missed. Fix the cause with a red test first (CLAUDE.md section 9), then run the sheet again from call 1 on the new build; a pass of the old build does not carry over.

The thresholds are the gate's own (`docs/00_PCF.md`); the bare no (section 2b, Maxi 19.12.2026), the section 3 severity scale and the rule that a repeated row needs another voice are additions of this template that Maxi changes before the first run if he wants them different.

---

## 6. After the run (the one who runs it)

1. Put the verdict, the build and the list of changes in `docs/01_STATUS.md` (one changelog row). The figures for latency and cost per call go there too, from the commands of `docs/08_EVALS.md` section 9.
2. Each A or B stumble becomes a task or an issue with the label `bug` or `enhancement` as fits; do not keep it only on this sheet.
3. Do not keep the filled sheet in the repository: shred it or keep it in the team's own folder. Never copy a real `call_id` list with phone numbers into an issue or a PR.
