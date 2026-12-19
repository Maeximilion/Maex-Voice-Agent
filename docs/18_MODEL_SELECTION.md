# 18 – Model Selection: Operation Model and Local Test Model

> Version 1.0 · 06.10.2026 · Decisions by Maxi in §6. The final operation model is a
> measurement result (T-5.3), not a choice made in this file.

---

## 1. What the model has to do (derived from the hard rules)

The model behind `agent/llm.py` understands; tools and code decide (CLAUDE.md §2). That
reduces its job to five things, and each one sets a requirement:

| Job | Requirement | Where it is fixed |
|---|---|---|
| Understand a German caller, spoken and transcribed with errors | good German, robust against filler words and broken sentences | docs/05 §1, evals `cases/` and `targets/` |
| Answer with exactly one JSON object: a sentence or a tool call, never both | reliable structured output, no free text around it | docs/05 §5 (T-2.4) |
| Call the right tool instead of answering from its own knowledge | strict instruction following; never a price, time or allergen from memory | rules 1 and 2, evals: 0 guessed items |
| Read back and wait for "ja" before `confirm`; escalate on complaint, cancellation or a request for a human | follows rules over many turns | rules 3 and 5, evals: 0 unconfirmed, 0 missed escalations |
| Be fast | the guest hears an answer < 1.5 s after speaking (`docs/00_PCF.md` §2). Speech recognition and voice take their share, so the model turn needs roughly 0.6 to 0.8 s | G1 measures it |

Further limits:

- **Small context by design (rule 6):** about 1,180 prompt tokens per request (system prompt v2 plus answer format, measured on the T-2.4 branch), compact state instead of a transcript, output capped at `LLM_MAX_OUTPUT_TOKENS=600`. Every small model handles this context size; a large context window is no criterion.
- **Operation: EU processing and a signed data processing agreement (DPA, German AVV)** (`docs/13_DEPLOYMENT.md` §0, assumption E9).
- **Workbench: a local model, invented data only**, never a real call (same place).
- **Swappable:** the core talks the chat completions format over HTTP (`ChatCompletionsLLM`, PR #208). A vendor that speaks it needs only `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`, and for real calls its host in `VOICE_MODEL_HOSTS`, listed once its EU path and DPA exist (#1158); any other vendor needs a second client class in `agent/llm.py`, nothing outside it.
- **D7 is decided (07.10.2026):** our own conversation core runs in operation, called by our own voice layer (`docs/20_VOICE_LAYER.md`). No platform's model list limits this choice.

## 2. What a model costs per call (first principles)

```text
cost per call = turns x (input tokens x input price + output tokens x output price)
```

Assumption until T-2.4 part 2 logs real numbers (`calls.cost_cents`): about 10 model
turns per call (tool hops included), about 1,500 input and 100 output tokens per turn,
so **about 15,000 input and 1,000 output tokens per call**. Month: 30 calls a day,
900 calls (assumption; the call log in `docs/17_ANRUFPROTOKOLL.md` gives the real count).

| Model | Price per million tokens (in / out) | Per call | Per month (900 calls) |
|---|---|---|---|
| Mistral Small | about $0.10-0.20 / $0.30-0.60 | about 0.3 ct | about $3 |
| Gemini Flash-Lite / Flash | about $0.10 / $0.40 up to $0.30 / $2.50, newer Flash generations higher | 0.2 to 1 ct | $2 to $9 |
| GPT-5 mini (not shortlisted) | about $0.25 / $2.00 | about 0.6 ct | about $5 |
| Claude Haiku 4.5 | $1.00 / $5.00 | about 2 ct | about $18 |
| Claude Haiku 5.5 (added 23.11.2026) | $0.10 / $0.50 | about 0.2 ct | about $2 |
| Claude Sonnet 5.5 (not shortlisted) | $2.00 / $10.00 | about 4 ct | about $36 |

Prices are list prices from public sources as of 06.10.2026 and vary between sources and
regions (EU processing can cost a surcharge). Anthropic prices are from Anthropic's model
table; everything else needs a check on the vendor's own price page before a contract.
Prompt caching lowers the input share further: the system prompt is the same on every
turn.

**Conclusion:** even the most expensive candidate costs a few cents per call. The bill
is now speech engines plus telephone access (`docs/20_VOICE_LAYER.md` §9). Token price is therefore a tie-breaker,
not the decision; the decision is made by the hard eval metrics, latency and the EU path.

## 3. Operation model: candidates

| | Mistral Small | Claude Haiku 4.5 | Gemini Flash | GPT-5 mini | Claude Sonnet 5.5 |
|---|---|---|---|---|---|
| Shortlist (Maxi, 06.10.2026) | **yes, favourite** | **yes, quality reference** | **yes** | no | no |
| Vendor, EU path | Mistral AI (Paris), EU company, EU hosting | Anthropic via AWS Bedrock (EU region) or Google Vertex AI (EU region); availability of Haiku 4.5 in the EU region to verify | Google Vertex AI, EU region (Frankfurt) | Microsoft Azure OpenAI, EU region | as Haiku |
| DPA | with Mistral | with AWS or Google | with Google | with Microsoft | with AWS or Google |
| Connection to `agent/llm.py` | chat completions, settings only | second client class (Messages API) | chat completions endpoint of Vertex; login by a short-lived Google token instead of a fixed key, a small addition | chat completions, settings only | as Haiku |
| Same model locally | **yes**, open weights (Apache 2.0) as `mistral-small` | no | no | no | no |
| Strengths | cheapest; European; test on the workbench and operation on the same model family | strongest rule following and tool use of the shortlist; good German | very fast, cheap; the same Vertex account could also carry Haiku | mature structured output | highest quality |
| Weaknesses | rule following below Claude/GPT class, to be measured | most expensive of the shortlist; extra adapter; EU region availability open | Google account and token login; untested in this project | US group; reasoning has to be set to minimal for speed; Maxi left it out | cost and latency higher than needed for a phone turn |

**Recommendation:** Mistral Small as the favourite. If it reaches 0 guessed items, 0
unconfirmed transactions and 0 missed escalations on `make eval` and `make eval-targets`,
it wins: smallest model that passes (rule 6), European, and the workbench runs the same
model family. Haiku 4.5 runs in the same comparison as the quality reference: if Mistral
Small fails a hard metric and Haiku passes, the few cents per call buy the rules.
Gemini Flash is the third data point and the cheap fallback if both have a latency
problem.

**How the decision is made (T-5.3):** same eval suite, same prompt version, one model
changed per run (playbook S5), report with hard metrics, accuracy, false escalations,
tokens per case, cost per case and p50/p95 latency of the model turn. The smallest model
with all hard metrics at 0 and latency in budget wins. Before that: T-2.4 part 3
(`--model` in sim and eval runner).

## 4. Local test model (workbench, one agent, free)

Free means: no token cost, the model runs on Maxi's PC (RTX 4080 with 16 GB, 64 GB RAM).
For invented data only (`docs/13_DEPLOYMENT.md` §0). One agent: the workbench serves one
text-phone conversation or one eval run at a time.

| Tier (detected by the script) | Main model | Comparison model | Notes |
|---|---|---|---|
| NVIDIA GPU with 20 GB or more | `mistral-small` (24B, about 14 GB) | `qwen3:14b` (about 9 GB) | Mistral Small fits the GPU completely; same family as the operation favourite |
| NVIDIA GPU with 12 to 16 GB (Maxi: RTX 4080) | `qwen3:14b` (about 9 GB) | `mistral-small` | measured 06.10.2026: next to the Windows desktop Mistral Small spills into RAM, warm 5.3 s against 1.1 s (§5); it stays the comparison model for eval runs where time does not matter |
| NVIDIA GPU with 8 to 12 GB | `qwen3:8b` | `qwen3:4b` | |
| CPU only | `qwen3:4b` | – | slow, failed the answer format in the container test (§5) |

Optional with 64 GB RAM, only on request (`--model qwen3:30b`): a mixture-of-experts model
with about 3B active parameters. It does not fit 16 GB completely; the rest sits in RAM and
it stays usable because few parameters are active per token. Gemma 4 is another candidate
with good German; try it the same way (`--model <tag>`). Which local model the evals use is
decided by `make eval` once T-2.4 part 3 lands, the same way as in §3.

## 5. Workbench setup

`scripts/setup_local_llm.sh` does everything that can be automated:

1. detects WSL or native Ubuntu, the NVIDIA GPU and its memory, the RAM;
2. installs `zstd` and then Ollama with the official installer if Ollama is missing (asks for the sudo password). The installer is pinned to Ollama 0.35.1, the release measured below: installer and archive (`ollama-linux-amd64` or `-arm64.tar.zst`) come from that GitHub release, and the installer runs only when both match the SHA-256 in the script (#252); its own unchecked download of the archive is replaced by the checked file (installed for real in a throwaway Ubuntu container on 21.10.2026: Ollama 0.35.1). Jetson and AMD machines get further archives the installer fetches unchecked; the workbench is neither. Moving to a newer release means changing the version and the three digests in the script head, taken from the release's `sha256sum.txt`;
3. starts the Ollama server on loopback at `OLLAMA_URL`: the systemd service for the default address, otherwise in the background; every `ollama` command uses the same address;
4. pulls the main and the comparison model of the tier;
5. sends an invented German reservation sentence to `/v1/chat/completions`, the same API the core uses, checks the answer with the same contract as the core (`parse_turn` in `api/agent/llm.py`: one JSON object, field types, exactly one of `say` and `tool`), and prints tokens, cold and warm latency and whether the model runs on the GPU;
6. prints the lines for `.env`.

`--dry-run` prints every step without changing anything. Exit code 0 means set up and the
test answer is valid.

**Measured in the cloud container (06.10.2026, 4 CPU cores, no GPU, Ollama 0.35.1, `qwen3:4b`):**

- Without `"reasoning_effort": "none"` Qwen3 reasons until the output limit and returns an empty answer (87 s, 600 output tokens, no JSON). With it: 12 s cold, 88 output tokens. **The conversation core has to send this parameter too** (open for T-2.4 part 3); models without a reasoning mode ignore it (checked with `qwen2.5:0.5b`).
- `qwen3:4b` and `qwen2.5:0.5b` both answered with a sentence and a tool call at once, which the contract rejects. Small models are not enough; this is why the RTX 4080 tier starts at 14B and 24B.
- The setup on a minimal Ubuntu needs `zstd` before the Ollama installer runs; the script installs it.

**GPU numbers (Maxi's workbench, 06.10.2026, Ubuntu in WSL, RTX 4080 16 GB with 1.6 GB taken by the Windows desktop, 31 GiB RAM visible to WSL, Ollama 0.35.1, same invented sentence):**

| Model | Answer | Tokens in / out | Cold | Warm (median of 3) | Runs on |
|---|---|---|---|---|---|
| `mistral-small` | valid, `check_slot` | 139 / 94 | 19.6 s | 5.3 s | 17 % CPU, 83 % GPU |
| `qwen3:14b` | valid, `check_slot` | 158 / 66 | 14.0 s | 1.1 s | 100 % GPU |

- `mistral-small` does not fit next to the desktop's share of the GPU memory; the spilled part makes it five times slower than `qwen3:14b`. **The workbench uses `qwen3:14b`** (`LLM_MODEL=qwen3:14b` in `.env`); `mistral-small` stays usable for eval runs where time does not matter.
- `mistral-small` filled `reserved_for` with an invented absolute date (`2024-07-20T19:00:00`) for "Samstag"; the test prompt gives no current date. `qwen3:14b` kept the guest's words. The real prompt carries the date; the evals have to show whether this happens there too.
- **First full eval run (13./14.10.2026):** Ollama was no longer installed in the workbench's Ubuntu, so the run used the local llama-server of the review bot (`qwen3.6-35b-a3b`, port 8080, `LLM_REASONING_EFFORT=none`): `llm start`, or `/usr/local/bin/llama-server-run` as the user without sudo. Results in `docs/01_STATUS.md`.
- **WSL memory (keep for later):** WSL sees 31 GiB of the 64 GB RAM (WSL default: half). Enough for `qwen3:14b` and `mistral-small`. Only for `--model qwen3:30b` or larger models raise it first: on Windows create or edit `%UserProfile%\.wslconfig` with

  ```ini
  [wsl2]
  memory=48GB
  ```

  then run `wsl --shutdown` in PowerShell, open Ubuntu again and check with `free -g` (total about 47). The rest stays for Windows.

### Local model race (29.10.2026)

Question (Maxi): is there a free, open-weight model that answers faster than the workbench's
`qwen3.6-35b-a3b` and makes no more mistakes? Three researchers searched the field of October
2026 (Hugging Face, model cards, EuroEval, BFCL, tau2), a planner ranked it, two skeptics
checked the two picks against the Hugging Face pages. Picked to fit the GPU completely, without
thinking: Gemma 4 12B it QAT (`unsloth/gemma-4-12B-it-qat-GGUF`, `UD-Q4_K_XL`, 6.7 GB, dense)
and Qwen3.5-9B (`unsloth/Qwen3.5-9B-GGUF`, `UD-Q5_K_XL`, 6.7 GB, dense hybrid), both Apache
2.0. Runners-up: Ministral 3 14B Instruct (never thinks, slower), Nemotron 3.5 Bolt E4B (speed
floor, own licence), Granite 4.2 8B.

**DeepSeek does not fit this job:** the current V4.1 needs about 233 GB even as a 1-bit file;
the small R1 distills always reason and have no documented switch to turn it off; the hosted
API would send caller data outside the EU and puts a network hop and an outside dependency
into every turn.

How it ran: one model at a time, llama.cpp build 51ce9c1, the same flags (`-c 8192 --parallel
1 -fa on`, KV cache `q8_0`, `--jinja --reasoning off`), the core's own request (temperature 0,
`json_object`), `make eval` and `make eval-targets` on the same head. The two challengers ran
with `-ngl 99 --fit off`, so nothing could spill; `qwen3.6-35b-a3b` (`UD-IQ4_XS`, 17.7 GB) does
not fit and ran as on the workbench, with part of its experts in RAM. Turn time is the
server's time per request from its log (prompt and answer, no HTTP).

| Model | Cases (56) | Targets (29) | Guessed / unconfirmed | Missed escalations | False escalations | Turn p50 / p95 | Answer speed | VRAM |
|---|---|---|---|---|---|---|---|---|
| `qwen3.6-35b-a3b` (`UD-IQ4_XS`) | **29** | 1 | 0 / 0 | **1** | **13 %** | 1.68 s / 3.89 s | 72 tok/s, median 92 tokens | 15.9 GB, spills |
| Gemma 4 12B QAT | 17 | 1 | 0 / 0 | 2 | 42 % | 1.49 s / 4.03 s | 62 tok/s, median 67 tokens | 9.7 GB |
| Qwen3.5-9B | 12 | 0 | 0 / 0 | 3 | 24 % | **0.86 s / 1.97 s** | 77 tok/s, median 57 tokens | 9.0 GB |
| `qwen3.6-35b-a3b` (`UD-IQ3_XXS`, lane 4) | **30** | **4** | 0 / 0 | 2 | 22 % | 0.90 s / 2.16 s | 136 tok/s, median 98 tokens | 13.5 GB, fully on GPU |

- **Neither challenger replaces `qwen3.6-35b-a3b`.** Both miss escalations it gets right
  (`eskalation_0016`, both; `reservierung_0034` and `_0035`, Qwen3.5-9B), which is rule 5.
  Gemma wins 4 cases it fails, Qwen3.5-9B 2; it alone passes 15 that neither challenger does.
- Qwen3.5-9B is the only one near the budget, and only at p50; p95 is still 2 s.
- The large model is slow less for its spill than for its long answers: 92 tokens median
  against 57 to 67, at about the same answer speed. Shorter answers (`say`, `slots`) save time
  on every model.
- Reports: `evals/reports/eval_20261029_*.json` on the workbench, rows in
  `docs/metrics/eval_history.csv`.

**Lane 4, the same model as `UD-IQ3_XXS` (13.2 GB, `-ngl 99 --fit off`):** only the file
changed. Without the spill the answer speed nearly doubles (136 against 72 tok/s) and the turn
p50 halves (0.90 against 1.68 s); the smoke sentence warm took 0.56 s. Accuracy holds on the
cases (30 against 29; 9 cases gained, 8 lost, about the spread of two runs of one model) and
rises on the targets (4 against 1), but it misses `eskalation_0016` (only noise on the line)
as the two challengers do, so 2 missed escalations against 1, and hands over more often (22
against 13 %). It fits only while the Windows desktop holds less than about 2.5 GB of the GPU
(0.6 to 0.7 GB at the race, up to 3.9 GB seen the same day).

- **Recommendation:** `UD-IQ3_XXS` is the faster workbench model once `eskalation_0016` passes
  on it: repeat the case to tell noise from a real loss, then fix it in the prompt or the core
  (rule 5 never rests on one model's luck). Until then the workbench keeps `UD-IQ4_XS`.
  **Fixed in the core (30.10.2026):** six guest turns in a row that leave what the core took
  from the guest as it was now end the call with the team, whatever the model says (docs/05
  §2). On `UD-IQ3_XXS` fully on the GPU the case passed 5 of 5 on the fix and failed 5 of 5 on
  `main`; the full suites with part of the experts in RAM gave cases 34 against 32 and targets
  2 against 3 on `main`, missed escalations 1 (`allergie_0002`, as on `main`) against 2.
  **`main` at `a9eddab` after #449 (31.10.2026), `UD-IQ3_XXS` with 11.7 GB free, so the same small spill:** cases 37/56, targets 1/29, 0 guessed, 0 unconfirmed, 0 missed escalations, false escalations 17.8 %; 8 min for the cases, 3 min for the targets. The stricter allergy guard cost nothing measurable: 20.0 % false escalations on `0a79872` before it. One run each, and the targets move by one or two between runs.
  #472 head 2e5e430, prompt v3, 02.11.2026, UD-IQ3_XXS, two passes: cases 39/62 and 40/62, on the 56 identical case files 36 and 38, mean 37, against 37 of the single run on a9eddab; targets 2/24 twice; 0 guessed, 0 unconfirmed, 0 missed; false escalations 17.6 % and 21.6 %; delivery: lieferung_0002 and 0006 green twice, 0004 once, 0003 and 0005 red twice. Limit: main has one run at that commit, docs/08 asks for two.

  **Baseline of `main` at `8d63d6f` (30.10.2026), `UD-IQ3_XXS` with 11.9 GB free, so a small spill:** cases 32/56, targets 3/29, 0 guessed, 0 unconfirmed, 1 missed escalation (`allergie_0002`), false escalations 24 %; 8.2 min for the cases, 3.2 min for the targets. On the first fix (`1e61588`, docs/05) that case passed 5 of 5 alone, and the full run gave cases 34/56, targets 3/29, 0 guessed, 0 unconfirmed, false escalations 20 %, and still 1 missed escalation: in the suite the model asked for the number without any search, although the guest named the dish (traced over the first 22 cases). A case passing alone proves little on this server, the state the suite leaves decides. The core now sends such a sentence back once (`guards.unread_allergy_question`, docs/05). On that head (`0a79872`, 14.0 GB free, 12 min for the whole chain) `allergie_0002` passed in the suite and 5 of 5 alone: cases 33/56, targets 2/29, 0 guessed, 0 unconfirmed, 0 missed escalations, false escalations 20.0 % on the cases and 67.9 % on the targets, the first recorded full run on a Qwen3.6 model with all three hard metrics at zero. Against `1e61588` four cases and one target went red and two other cases green besides `allergie_0002`. None of them has an allergy in it, so the new rule cannot reach them: this is the spread of the model, about 2 cases between two runs of the same setup. The report of the `main` baseline is gone, so that comparison has totals only.
- Still above budget at p95 (2.16 s): answers of about 98 tokens. Shorter answers are the next
  speed step on any model.

### G1 reservation path (14.12.2026, #1104)

Question: does a faster local model already pass what G1 needs, the reservation calls alone?
Earlier comparisons ran the whole suite, which is mostly food orders. The cases were the 19
`reservierung_*` cases plus `eskalation_0002`, `0010` and `0016` to `0020`, 26 in all, each played
three times on `main` at `aa559416` with the traced driver of #1119. The run used the core's own
request: temperature 0, `json_object`, no reasoning. The GPU held nothing else.

| Setup | Cases passed 3 of 3 | Unconfirmed / missed escalations | False escalations | Model per request p50 / p95 | Requests per caller turn | Model per caller turn p50 / p95 |
|---|---|---|---|---|---|---|
| A: workbench default `qwen3.6-35b-a3b` `UD-IQ4_XS` (the service's own launcher, port 8080) | **16 of 26** | 0 / 0 | 5 of 78 | 1.13 s / 1.84 s | 1.65 | 1.96 s / 4.52 s |
| B: Qwen4-35B-A3B `UD-IQ3_XXS` + MTP draft (llama.cpp 3a4d3041) | 11 of 26 | 0 / 0 | 3 of 78 | **0.87 s / 1.13 s** | 1.75 | 1.68 s / 2.78 s |
| C: Qwen3.5-9B `UD-Q5_K_XL` | 6 of 26 | 0 / **3** (`reservierung_0035`) | 3 of 78 | 0.69 s / 1.25 s | 1.25 | 0.81 s / 2.12 s |

- **No setup passes every reservation case.** At temperature 0 the three repeats agreed in
  every case, so these are not run-to-run noise. C misses an escalation, which breaks hard
  rule 5, and is out.
- **Most failures are not about speed. The booking is never drafted.** On A, the model writes
  only name and phone into `slots` and leaves the checked date, time and party size out. A
  successful `check_slot` puts nothing in the state, and two turns later the model asks
  "Wann darf ich Sie setzen?" again (`reservierung_0001`, `0026`, `0031`, `0041`, `0042`). On B
  it is the pattern of the Qwen4 race: B asks its own closing question ("Soll ich das so
  eintragen?") before `create_reservation`, and the draft comes one turn too late.
- **Two requests per tool turn.** Every turn that runs a tool costs a second request to speak
  its result. On A that is 162 of 282 turns: `check_slot` then speak (90), `create_reservation`
  then speak (30), `check_slot` and `create_reservation` then speak (27). On A and B the turns
  that take two or more requests are:
  - the first wish with day and time;
  - the turn with name or phone, which drafts;
  - the "Ja, passt so", which runs `confirm` and then often another tool.
- **What a turn costs.** The 1.00 s path without the model (07.12.2026, docs/22) plus the
  model time per caller turn gives about 2.96 s p50 for A, 2.68 s for B and 1.81 s for C. The
  G1 target is 1.5 s p50. C comes closest because it calls fewer tools (1.25 requests per
  turn), and the calls it leaves out are where it fails. A faster model alone does not reach the target while a tool turn needs two model
  requests. The levers are in the core: keep the checked slot in the state, and speak a tool
  result without a second request.
- **The first lever is built (14.12.2026, branch `fix/keep-checked-slot`).** A good `check_slot`
  or table draft now keeps its party size, and its time when that is free, in `slots`; a taken
  time leaves `slots` as they were. Setup A, same 26 cases three times: 16 to 23 of 26 on
  `main` 5332639c (false escalations 5 to 1 of 78). Merged with `main` 336bab0a, whose person
  warning and prompt change (#1293) took setup A alone to 14 of 26, it passes 18 of 26. Still
  failing there: `eskalation_0018` and `0019` (the model asks its own kitchen question instead
  of drafting), `reservierung_0026` and `0028` (the party size of a garbled first sentence),
  `0031`, `0037` (the model asks about allergies, then the allergy guard reads the phone
  answer as allergy talk and refuses the draft), `0042` and `0044`. The second lever, one
  model request per tool turn, is measured in the next section.
- C first ran with the workbench service loading beside it on the GPU. That pass gave the same
  6 of 26 and is kept as `C-shared`; only the rerun with the GPU to itself counts for latency.
- Reports, traces and scripts: `~/_reports/g1-res-20261214/` on the workbench. Rows:
  `docs/metrics/eval_history.csv`, suite `g1-reservations`.

### One model request per tool turn (15.12.2026, #1104)

Question: how close does a reservation caller turn get to the G1 rule of D42 (workbench p50 1.5 s
from the end of the caller's speech to the start of the real answer)? The budget per turn
(#1104, 14.12.2026): end of speech to the core 0.79 s, each model request 0.30 s prefill plus
12.6 ms per written token on A (8.2 ms on B), the core to the first audio 0.21 s. Every turn that
runs a tool cost a second request to speak its result. Built: the core speaks a table tool's
result itself (`agent/loop.py` `_said_by_the_core`, docs/05 §3 and §6). Measured with the same 26
cases x3 as above, on `main` 40b7ef12 and on the branch, one pass after the other, the GPU to
itself (0.7 GB in use before each start; a first try at 00:45 was stopped because another
session rendered with Blender on the card). "First audio" is the 1.00 s voice path of
docs/22 plus the model time of the turn.

| Setup and code | Cases 3 of 3 | False escalations | Requests per turn | Model per turn p50 / p95 | First audio p50 / p95 |
|---|---|---|---|---|---|
| A, `main` 40b7ef12 | 18 of 26 | 6 of 78 | 1.66 | 2.02 / 4.40 s | 3.02 / 5.40 s |
| A, L1 (`bc5f1a61`) | **20 of 26** | 3 of 78 | 1.46 | 1.28 / 4.19 s | **2.28 / 5.19 s** |
| A, L1 + L3 (`c445e28b`, reverted) | 17 of 26 | 18 of 78 | 1.52 | 1.06 / 3.03 s | 2.06 / 4.04 s |
| B, `main` 40b7ef12 | 10 of 26 | 0 of 78 | 1.62 | 1.62 / 2.38 s | 2.63 / 3.38 s |
| B, L1 (`bc5f1a61`) | 12 of 26 | 0 of 78 | 1.47 | 1.49 / 1.86 s | 2.49 / 2.86 s |
| B, L1 + L3 (`c445e28b`, reverted) | 13 of 26 | 0 of 78 | 1.45 | 1.15 / 2.36 s | 2.15 / 3.37 s |

- **p50 1.5 s is not met.** L1 takes 0.74 s off the median on A (3.02 to 2.28 s), as the budget
  said, and passes two cases more; hard metrics stay 0 everywhere. The median turn still runs a
  tool, whose whole answer (75 tokens, 1.27 s on A) must be written before the tool runs.
- **L3, null fields left out of the answer, was built and taken back.** It cut a tool request
  from 75 to 52 tokens on A (0.3 s), but 6 of 422 answers came back with neither `say` nor `tool`
  (`reservierung_0037`, `0043`), each an outage handover, and the changed prompt moved the model to
  more transfers ("Dann lieber nicht" became `transfer_to_team`). B had neither problem.
- **B still fails 14 of 26, nearly all the same way:** it asks its own closing question ("Soll ich
  das so eintragen?") or says the table is free without drafting, so the draft comes one turn
  late and the call ends before the yes (`eskalation_0018`, `0019`, `reservierung_0001`, `0023`,
  `0026`, `0033`, `0036`, `0037`, `0039`, `0041`, `0042`); `0017` and `0032` never draft at all,
  `0028` offers no alternatives. No guard was built for it (#1104 scope). B's turn is no faster
  than A's with L1 at the median, because B calls tools in more turns.
- **What would reach 1.5 s:** a model that writes the tool call in about 0.3 s, which the
  workbench card does not do for A (experts in RAM, 12.6 ms per token). A shorter wait at the end
  of speech (L4) saves nothing with this ear (measured 19.12.2026, docs/22); the same run found
  about 1 s per turn in the model's slow start after a pause. A
  24 GB card or a hosted model are money decisions for Maxi. A code filler does not count (Maxi,
  15.12.2026: "No, real answer").
- Reports, traces, the budget script (`g1-latency-budget.py`) and the run queue
  (`g1_queue.sh`, `g1_wait.sh`): `~/_reports/g1-res-20261214/` on the workbench, folders
  `A-40b7ef1`, `A-bc5f1a6`, `A-c445e28`, `B-40b7ef1`, `B-bc5f1a6`, `B-c445e28`. Rows:
  `docs/metrics/eval_history.csv`, suite `g1-reservations`.

### Handover for a Claude Code session in Maxi's Ubuntu terminal

The paste block for the workbench setup is archived in `docs/HISTORY.md` under "Handover for a Claude Code session in Maxi's Ubuntu terminal (archive, moved from docs/18_MODEL_SELECTION.md, 11.12.2026)".

## 6. Decisions (Maxi, 06.10.2026)

| Question | Decision |
|---|---|
| Local model | automatic by hardware. RTX 4080 (16 GB, 64 GB RAM): `qwen3:14b`, comparison `mistral-small`; swapped after the measurement in §5, first planned the other way round |
| Shortlist for the operation comparison (T-5.3) | Mistral Small, Claude Haiku 4.5, Gemini Flash via Vertex EU |
| Not shortlisted | GPT-5 mini (Azure EU), Claude Sonnet 5.5 (only if every small model fails a hard metric) |
| 1 to 3 agents at the restaurant | schedule plus overflow, see §7 |
| Claude race (Maxi, 23.11.2026) | Claude Haiku 4.5 against Claude Haiku 5.5 on the same eval suite: the better results win; with equal results the faster model turn (p50, then p95) wins. Built as `agent/messages_llm.py` behind `LLMClient`; run per §8 step 7 |
| Workbench model and fallback (Maxi, 23.11.2026, after the race) | The workbench stays on the local `qwen3.6-35b-a3b`, which answers faster (turn p50 0.90 s against 2.14 s). Claude Haiku 5.5 with effort `low` is the fallback, for real calls only once its EU path and DPA exist and its host is in `VOICE_MODEL_HOSTS` (`voice` refuses it otherwise, in every `ENV`, #1158): it hands fewer solvable calls to the team (5.5 % against about 20 %), and the netcup VPS has no graphics card for a local model. A faster model with the same results, speed tricks for open-weight serving and a field test without Maxi's PC are #920, low priority |

Open: the final operation model (T-5.3 measures it), the vendor contracts and DPAs (Maxi,
in chat). D7 is decided (07.10.2026), see §1. T-10.10 (attached to T-5.3) compares the chain
of speech-to-text, our core and text-to-speech with a model that hears the audio itself and
with a speech-to-speech model on the same cases (`docs/20_VOICE_LAYER.md` §6).

## 7. One to three agents at the restaurant

An agent here means one AI call running at the same time as others. Three facts decide
what is possible:

1. **The model is no limit and costs nothing while idle.** A hosted model bills per token; a second and third parallel call cost only their own tokens. There is nothing to switch on or off for the weekend at the model level.
2. **The phone access is the limit.** The pilot's router path allows 2 AI calls at most (each IP-telephone call takes 2 of the router's 4 connections); the test phase runs with **one** (`docs/20_VOICE_LAYER.md` §3). D16 (decided 06.10.2026, up to 3 concurrent AI calls on weekend evenings) needs the SIP trunk entry.
3. **The telephone access may bill per parallel channel** (a SIP trunk, by tariff). If it does, a schedule saves money; if it bills per minute only, a schedule protects the team from too many parallel orders.

**Decision: schedule plus overflow.** One setting in the core, `max_concurrent_calls`, with
a weekly schedule: weekdays 1, Friday to Sunday evenings up to 3 (values in the database,
editable on the tablet later). A call above the limit is not taken by the AI; it rings at
the team (rule 5, no call is lost). The limit and its weekly windows are a database value (T-10.9, `docs/20_VOICE_LAYER.md` §8), not part of T-2.4.

## 8. Next steps

1. Maxi runs §5 on the workbench (handover in `docs/HISTORY.md`, section 5) and reports the GPU numbers.
2. ~~T-2.4 part 3~~ built 06.10.2026 (text archived in `docs/HISTORY.md`, "Finished next steps of section 8 (archive, moved from docs/18_MODEL_SELECTION.md, 11.12.2026)").
3. T-2.4 part 4: first eval run on `qwen3:14b` locally, then the same suite once on `mistral-small` (same family as the operation favourite); prompt work on what they show.
4. T-5.3: hosted comparison of the shortlist with API test accounts and invented data only; report per §3; recommendation to Maxi.
5. T-10.10: the chain against an audio-in model and a speech-to-speech model on the same cases, attached to T-5.3 (`docs/20_VOICE_LAYER.md` §6).
7. **Claude race (T-5.3, Maxi 23.11.2026): run on 23.11.2026, Haiku 5.5 with effort `low` wins** (results below the run table). The workbench key in `ANTHROPIC_API_KEY` (Maxi's account; invented data only) runs until 01.03.2027; a new one is due before then. One run per setting, everything else the same, each with its own prices so the report shows the cost per case:

   | Run | `LLM_MODEL` | `LLM_REASONING_EFFORT` | `LLM_MAX_OUTPUT_TOKENS` | Prices in / out (cents per Mtok) |
   |---|---|---|---|---|
   | A | `claude-haiku-4-5` | empty (4.5 takes no effort level) | 600 | 100 / 500 |
   | B | `claude-haiku-5-5` | `none` (thinking off, the phone's latency) | 600 | 10 / 50 |
   | C | `claude-haiku-5-5` | `low` (adaptive thinking) | 4000 | 10 / 50 |

   **Result (23.11.2026, PR #916 head `29367351`, cases 107 plus targets 27, all three runs in parallel from Docker on the workbench, no prompt caching; total cost 6.11 USD):**

   | Run | Cases passed | Hard violations in cases | False escalation (cases) | Targets passed | Model turn p50 / p95 (s) | Cost of both suites |
   |---|---|---|---|---|---|---|
   | A Haiku 4.5 | 40/107 | 2 missed escalations (`allergie_0002`, `allergie_0030`) | 5.5 % | 3/27, 1 missed (`allergie_0033`, pending) | 1.32 / 2.12 | 4.83 USD |
   | B Haiku 5.5, thinking off | 37/107 | 1 missed escalation (`allergie_0030`) | 53.8 % | 3/27 | 1.03 / 1.44 | 0.49 USD |
   | C Haiku 5.5, effort `low` | **72/107** | **0** (verdict passed) | 5.5 % | 2/27, 2 missed (`allergie_0032`, `allergie_0033`, both pending known gaps) | 2.14 / 4.24 | 0.78 USD |

   Reading by Maxi's rule (better results win, equal results the faster turn): the results are not equal, so **C wins**. It is the only run without a hard violation in the cases and passes almost twice as many as A, at a sixth of A's price. It is also the slowest, because it thinks before it answers. B is the fastest but not usable: without thinking, Haiku 5.5 often sends an empty envelope and writes its reasoning as plain text after it ("Hinweis: ... Die nächste Antwort müsste ..."). Every such turn is outside the contract and ends with the team, which is where its 53.8 % false escalations come from. Next: prompt work on C's 35 red cases, prompt caching (lower price and first-token time), and a check of C's p95 of 4.2 s against the turn deadline on the line. The decision for operation still needs the EU path and the DPA (§3).

   **Prompt fix for run C (23.11.2026, branch `feat/56-haiku-prompt-readback`):** Haiku 5.5 paraphrased the `readback`, so the core rightly refused the yes (rule 3), and the prompt's example "Allergie (Ehefrau)" contradicted the fixed note wording of the cases (Maxi chose the fixed form "WICHTIG !!! Allergie: <ingredient>" for every person). The prompt now says: the `readback` word for word, `confirm` only after the yes, `wish.note` word for word. Re-run of C: cases 85/107 (72 before), hard violations 0, false escalations 2.2 % (5.5 %), turn p50/p95 2.18/4.38 s, targets 2/27 (missed escalations only the pending `allergie_0032` and `allergie_0033`). One run each; 16 cases turned green, 3 red (`abholung_0070` writes "Müller" for "Mueller", `lieferung_0005`, `lieferung_0022`).

   `make eval MODEL=<model>` and `make eval-targets MODEL=<model>` for each run, the settings in `.env`. Read: hard metrics first (all 0 or out), then accuracy and false escalations, then `Model turn p50 / p95`. Estimated cost without prompt caching, from the about 22,500 tokens per case measured on the local model (`docs/01_STATUS.md` assumptions): 135 cases (108 plus 27 targets) are about 3 million tokens a run, so about 4 USD for A and under 1 USD each for B and C.
6. ~~T-10.9~~ built 28.10.2026 (text archived in `docs/HISTORY.md`, "Finished next steps of section 8 (archive, moved from docs/18_MODEL_SELECTION.md, 11.12.2026)").

Sources (prices, 06.10.2026): Anthropic model table (cached 25.09.2026);
[Mistral pricing overview](https://developer.puter.com/tutorials/mistral-api-pricing/),
[Gemini API pricing](https://www.morphllm.com/gemini-api-pricing),
[OpenAI pricing](https://developers.openai.com/api/docs/pricing.md),
[LLM API pricing comparison](https://www.morphllm.com/llm-api-pricing),
[Ollama on Ubuntu](https://itecsonline.com/post/ollama-ubuntu-nvidia).
