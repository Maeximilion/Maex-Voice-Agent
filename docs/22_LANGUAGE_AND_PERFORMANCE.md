# 22 – Language choices and measured performance

Assessment of `fbbdadd90249cf23e35d35ccc327b6f9027d44a0` (05.11.2026). This is
source inspection, not a new latency benchmark. Python remains the backend default.
TypeScript is the direction for browser code: Maxi chose the gradual path on
09.11.2026 (#553), and the toolchain exists since 10.11.2026 (section "Browser
code in TypeScript" below).

## What this repository actually runs

Python 3.12 coordinates FastAPI, SQLAlchemy, the conversation loop and the voice
session. Jinja/HTMX render the UI; handwritten JavaScript handles browser events,
including the floor plan; it moves to TypeScript file by file (#626). Python does not
execute those interactions in the browser.

The expensive engines are not all Python: llama.cpp serves the model separately;
Whisper uses CTranslate2 (native C++/CUDA), Piper uses ONNX, and Pydantic's validation
core is Rust. A different orchestration language does not make the same model or
GPU intrinsically faster. There is no evidence that Python was selected because
Claude can write it better than other languages.

Source-level candidates to **measure**, not established defects:

- `api/agent/llm.py` receives a complete model response; the conversation loop may
  make several model/tool hops. Separate model time from Python CPU time.
- The Whisper adapter waits about 700 ms for an utterance end. Reducing this trades
  latency against cutting off the caller; existing audio evals must still pass.
- `api/telephony/session.py` joins speech chunks before playback. Evaluate time to
  audible output and confirmation/read-back guarantees before changing buffering.
- Voice sessions use a worker and queue per call. Measure queuing, CPU contention
  and memory at 1–3 simultaneous simulated calls; do not mistake this architecture
  for proven event-loop blocking or a proven GIL bottleneck.
- Database queries, repeated serialization, network waits and hardware/model
  settings can dominate even when the application code is efficient.

The historical model results in [18](18_MODEL_SELECTION.md) and speech results in
[20](20_VOICE_LAYER.md) describe particular configurations. They are neither fresh
measurements nor the end-to-end caller delay. For example, accelerating a 30 ms
Python step tenfold in a 3,000 ms turn saves only 27 ms overall.

## Language comparison

Qualitative tendencies for comparable implementations, not universal rankings:

| Language/runtime | CPU work and latency | Strength here | Costs and safety limits |
|---|---|---|---|
| Python/CPython | Pure Python loops often slower; native extensions can be fast; synchronous waits still wait | Existing domain/evals, speech/ML ecosystem, rapid maintenance | Gradual typing needs enforcement; CPU-bound Python threads can contend; validate external data |
| TypeScript/Node.js | Runs as JavaScript; JIT can perform well; CPU work can block the event loop | Typed browser logic and shared API shapes | Build step, runtime validation still needed; types are erased, no inherent speed gain over equivalent JS |
| Go | Compiled, good concurrent services; GC and scheduling still affect tails | Small network services if profiling justifies a boundary | New runtime/build and integration; GC is not hard real-time |
| Rust | Native performance, no tracing GC; strong memory/data-race checks in safe code | Narrow proven CPU/audio hotspot or native extension | Higher implementation effort, FFI/unsafe boundaries and integration need care |
| Java/JVM | Strong optimized throughput; warm-up and GC matter | Mature service tooling and concurrency | Memory/runtime operations and a second ecosystem |
| C#/.NET | JIT or AOT, strong throughput; GC characteristics matter | Typed services with mature tooling | Additional runtime/toolchain; no demonstrated project advantage yet |
| C++ | Native performance and precise resource control | Existing inference engines; specialist native libraries | Manual memory/lifetime hazards and maintenance cost; not the default application rewrite |

No language removes authentication, logic, SQL, dependency or deployment risks.
TypeScript and Python both need runtime boundary validation; Rust's memory safety
is valuable but does not prevent a wrong price or an unconfirmed order.

Benchmarks Game compares particular algorithm implementations; TechEmpower compares
web stacks under specified workloads. Neither predicts this voice pipeline's
model, audio, database or concurrency delay. Do not turn a synthetic speed ratio
into a promised customer latency saving. Reproduce project workloads instead.

## Measurement and release gate

[Issue #550](https://github.com/Maeximilion/Maex-Voice-Agent/issues/550), T-10.14,
measures p50/p95 from **end of caller speech to first audible output**. Record full
SHA, environment/hardware/model, scenario/sample counts, failures, cold/warm runs
and 1, 2 and 3 concurrent simulated calls. Attribute turn detection, STT, each
LLM/tool hop, Python CPU versus native work, DB/network waits, queueing, TTS and
audio transport. Preserve span overlap instead of adding durations twice. Reuse
#400's audio evals and coordinate with #56/#398's model/engine comparisons.

The existing tool p95 budget is <300 ms with a local database. The end-to-end
target is **p50 1.5 s and p95 2.5 s** from the end of the caller's speech to the
first audible answer (Maxi, 27.11.2026, by popup on #550).

### Result of 28.11.2026 (#550)

Conclusion: `python -m evals.latency` on the workbench (qwen3.6-35b-a3b, `--parallel 1`, six synthetic scenarios, one run of 24 min) missed the 2.5 s target at every level: 5.22, 7.08 and 7.60 s p50 at one, two and three simultaneous calls, the model taking 72 to 81 % of a turn (1.9 to 2.0 requests per turn). Without the model the path takes 1.41 to 1.50 s p50 (turn end 0.77 s, ear 0.3 to 0.5 s, mouth and line about 0.15 s). Python is not the bottleneck (core work 4 ms p50, tools 9 to 11 ms p50), so no rewrite and #551 stays blocked. Setup, tables, stage times and the cold-start and limits notes are archived in `docs/HISTORY.md` under "Result of 28.11.2026 (#550), setup, tables and findings (archive, moved from docs/22_LANGUAGE_AND_PERFORMANCE.md, 11.12.2026)".

### Result of 07.12.2026 (#1104)

The same call (`--calls 1,2,3 --rounds 6`, six caller lines) after the ear began to ask its
engine during the turn end (#1161): commit `855516ed`, the same machine, card, model and
engines as on 28.11.2026, 24 min, one run. Another session's throwaway Compose stack ran beside
it (load average 3.6 to 4.7 of 32 threads, no graphics card use). A wrapper around the unchanged
harness counted the ear's early engine requests; every figure is on #1104.

| Calls | Turn end | Wait for the ear | Ear | Handoff | Total | Without the model |
|---|---|---|---|---|---|---|
| 1 | 0.35 / 0.38 | 0 / 0 | 0.47 / 0.59 | 0.001 / 0.054 | 4.35 / 6.43 s | 1.00 / 1.21 s |
| 2 | 0.34 / 0.38 | 0 / 0 | 0.43 / 1.12 | 0.001 / 0.28 | 5.61 / 9.07 s | 1.00 / 1.69 s |
| 3 | 0.35 / 0.38 | 0 / 0.39 | 0.40 / 1.35 | 0.003 / 0.14 | 6.81 / 11.29 s | 1.05 / 1.99 s |

- **The path without the model is 0.4 to 0.5 s shorter at the median** (1.48 to 1.00 s at one
  call), as the stand-in predicted: from the end of speech to the core's turn 0.78 to 0.80 s p50
  at every level, about 1.30 s before. "Turn end" now ends when the ear asks its engine; the turn
  still ends after 0.7 s, so an ear that is done sooner waits in "Handoff".
- **The target is still missed**, by the model: its share of a turn 77 to 83 % (p50), 1.80 / 2.75 s
  per request at one call; 7 of 18 calls at three went to the team at the turn deadline, none at
  one and two. Not heard, as on 28.11.2026: 3, 7 and 6 short caller lines.
- **No engine request in vain.** All 147 utterances were asked early and the early text was used:
  one engine request per utterance, as before. The synthetic caller never pauses 0.3 to 0.7 s
  inside a line, so the cost of a real caller's hesitations is not measured here; one such pause
  costs one more ear request (0.40 to 0.47 s of the card at p50) and the lock wait it puts before
  another call's request. The ear's engine time was 3.0, 5.5 and 7.2 % of each level's wall time;
  the card as a whole (model and ear) averaged 19 % utilisation, 15.9 of 16 GB at most.

### Result of 19.12.2026 (#1104 L4): a shorter turn end saves nothing

`evals.latency` at one call on commit `3feccf73`, the same machine, card, model and engines, the
card free of renders. A throwaway wrapper swapped the six scenarios for 16 G1 cases (the calm
`reservierung_*` cases, `eskalation_0010`, `eskalation_0018`) and kept the events; order 0.7, 0.5,
0.5, 0.7 s, 16 calls each. Files: `~/_reports/l4-1104-20261219/` on the workbench.

| `VOICE_TURN_END_SECONDS` | Turns with an answer | Whole turn | Without the model | End of speech to the core | Model per request |
|---|---|---|---|---|---|
| 0.7 | 117 of 128 | 3.57 / 5.56 s | 1.10 / 1.34 s | 0.89 / 1.04 s | 2.28 / 2.98 s |
| 0.5 | 117 of 127 | 3.79 / 6.02 s | 1.08 / 1.37 s | 0.86 / 1.03 s | 2.31 / 3.16 s |

- **The wait is no longer what a turn waits for.** Since #1161 the ear asks its engine 0.36 s after
  the speech and needs 0.53 s, so the text is there after 0.89 s, later than either turn end. Only
  4 of 117 turns at 0.7 s had their text before the turn end. The 0.2 s the budget on #1104 gave L4
  do not exist with this ear; the difference in the whole turn is the model's. The default stays
  0.7 s.
- **What it would cost.** 176 spoken reservation lines (44 lines, four Piper voices) and 144 other
  lines: none cut at 0.7, 0.6 or 0.5 s. A phone number said in three groups is cut from a set pause
  of 0.4 to 0.5 s at 0.7 s, and of 0.2 to 0.3 s at 0.5 s (the voice's own silence comes on top).
- **D42 is missed on the phone path by more than the text runs said:** 3.57 s against 2.28 s p50 of
  15.12.2026 (docs/18), which had no ear on the card and no pauses between requests.
- **After a pause the model starts about 1 s late.** llama-server's own timing of requests with
  100 to 260 new tokens: prefill 1.4 s p50 when the request comes 2 s or more after the last one
  (n = 258), 0.36 s right behind it (n = 105). The first request of every caller turn pays it. The
  cause is not found yet (docs/24).
- **About half of the closing "Ja, passt so." went unheard, at both settings** (25 of 50 in the six
  runs): docs/20 §12, "A short answer after the silence of a read-back".

Rerun it on the workbench (the speech kit's model files, the model on port 8080):

    docker compose --profile voice run --rm --no-deps --user "$(id -u):$(id -g)" \
      -e HOME=/tmp -v "$PWD:/app" -w /app \
      -e LLM_BASE_URL=http://host.docker.internal:8080/v1 -e GIT_SHA="$(git rev-parse HEAD)" \
      voice python -m evals.latency --run-dir evals/reports/latency [--calls 1,2,3] [--rounds 6]

`LLM_WARM_UP_AFTER_SECONDS` of `.env` goes along: `-e LLM_WARM_UP_AFTER_SECONDS=0` repeats the run of
28.11.2026. The table of the workbench's model below is `=0` and `=480` with `--calls 1 --rounds 1
--turns 2` on main, the head and a patched copy (a fresh process always sends the request).

**The warm-up at a call's start against a fake server (30.11.2026, #1105).** Not the
workbench's model, which was off, and not the command above: `CallHandler` with its
real client against a local HTTP server with one slot, first come, first served, asleep
at the start. Measured with the first version of the request (one word), its token
takes 0.1 s; the built one carries a turn's beginning and takes the slot 2.3 to 2.9 s
on the workbench (next block). A turn is two requests of 2.0 s (the
workbench's median above), the turn deadline is 10 s; ear and mouth are not in it, and
the script is not in the repository. Seconds from the end of the caller's first sentence
to the answer, for a sentence that ends 8, 12 and 16 s into the call:

| Load of the model | Without | One-word warm-up, the turn sends its own request beside it | One-word warm-up, the turn waits for it first |
|---|---|---|---|
| 0 s (awake) | 4.1 / 4.1 / 4.1 | 4.1 / 4.1 / 4.1 | 4.1 / 4.1 / 4.1 |
| 3 s | 7.1 / 7.1 / 7.1 | 4.1 / 4.1 / 4.1 | 4.1 / 4.1 / 4.1 |
| 10 s | team / team / team | 6.3 / 4.1 / 4.1 | 6.2 / 4.1 / 4.1 |
| 20 s | team / team / team | team / team / 8.2 | team / team / 8.2 |
| server refuses, answers 500 or hangs | team | team | team |
| awake, and hangs on the warm-up alone | 4.1 | team | team |

"team" comes after 10.0 s, or at once when the server refuses or fails, the same with and
without. With the built request's 2.3 to 2.9 s in the slot instead of 0.1 s (the same fake,
which has no prompt cache), the 10 s load gives 8.4 / 4.4 / 4.1 to 9.0 / 5.0 / 4.1, and at 20 s
all three reach the team.

- **The turn does not wait for the warm-up.** Waiting gains nothing: the turn waits for
  the load either way. The fake server answers in the order of arrival; llama.cpp gives
  requests that came while it slept or loaded no fixed order, so there the turn may be
  answered first.
- **A load longer than the ring (#1182, at most 6 s), the greeting and the first sentence still eats into the turn.** At
  20 s the early callers reach the team as before, all three with the built request. The
  workbench's load takes 4 to 7 s
  from the page cache and 23 s from the disk (below); the 10.0 s above were the turn
  deadline that cut the request off.
- **The harm that sends a caller to the team, beside the one below:** a server that is awake and hangs on the request in its only
  slot. The caller, who would have been answered, reaches the team (rule 5); the setting
  turns the warm-up off.
- **Beside a running call:** the model's own answers hold the warm-up off for the length
  of the setting, until a call's request gets no answer (a 5xx, a refused connection, or a
  timeout a minute after the last answer). A call that starts then, or once the setting has
  run out, while another call's turn waits for its model can send one between that turn's
  requests: 0.1 s here, 2.3 to 2.9 s with the built request, which can push a turn already
  close to 10 s over it. Three calls talking in the
  same second overload the one slot with an awake model as well (one is answered, two
  reach the team, the same with and without).
- **Measured since on the workbench's model:** the next block.

**The same on the workbench's model (30.11.2026, #1105).** `evals.latency` (one call, two
turns, a pickup; the ear on the graphics card; head `35069027` for the one-word request, a copy
of it with only the request changed for the one built now, main `3b37d788`), llama-server with
one slot and `--sleep-idle-seconds 600`, model file 17.7 GB, every run after the server had gone
to sleep by itself (or, "awake", after another run). Seconds of `core` of the first and, where it
got that far, the second turn; each is one run:

| Server | Off | One word ("Hallo", the first version) | A turn's beginning (built now, measured on a patched copy) |
|---|---|---|---|
| asleep, file in the page cache (logged for the 6.6 only) | 7.5, 5.7 (load 4.3) | 3.7, 5.2 (load 5.3) | 2.0, team after 4 requests (load 6.6) |
| awake | 1.95, 5.4 and 1.70, team after 5 requests | 2.70, 5.4 and 2.32, 5.4 | 2.19, 6.7 |
| asleep, slow load | team (load 14.3, disturbed) | team (load 18.9) | not run |
| asleep, file dropped from the cache | team (load 22.6) | team (load 23.0) | not run |

"Off" is main for the runs after a sleep and the head with 0 for "awake". "Team" comes after
10.0 s, the turn deadline. What the numbers rest on:

- **Single runs.** Nothing here is a distribution. "Off" and "one word" awake ran twice,
  off first each time; the built request ran awake once, after its own run after a sleep, so
  its slot stood in another state. Every first turn was one request; the run above counts 1.9 to 2.0
  on average, and a first sentence that needs a tool takes two.
- **Not a controlled set.** The first run of main (14.3) ran beside an orphaned search that
  held one core on Windows; the share in the page cache was not logged before 14:04 UTC. The
  run "awake, one word" of 13:41 UTC ended at a load average of 6.3 (the others at 3.3 to
  4.1); where that came from is not in the data. The load of
  22.6 s is from the server's journal: the copied log of that run ends before the load does.
- **The artificial drop:** before the two runs of the last row the pages of the model file
  were dropped with `posix_fadvise(DONTNEED)` while the server slept (share of the file in
  the page cache 1.00 before, 0.00 after; 1.00 and 0.75 at the end). With
  the 6.6 s of the run whose share was 1.00 it shows that the page cache makes a difference of
  about 16 s. The runs of 4.3 and 5.3 s are taken to have come from it, and the slow ones of
  14.3 and 18.9 s are not explained: the share is not known for earlier; the
  samples since 14:04 UTC say nothing about how often a file lies in the cache over a day.
- **What the warm-up bought:** with the file cached the first turn was about 3.8 s shorter
  (one word) and 5.5 s shorter (built now); in both cases the caller was answered without
  it, too. No run had off failing and the warm-up saving the call. **By arithmetic, not
  measured:** it starts about 10 s before the turn's request, so a first turn of one
  request is answered up to a load of about 16 s (one word) and 15 s (built now), off up to
  about 7 s; of two requests (about 2.5 s more) up to about 14, 12.6 and 4.3 s. One slot;
  with more slots the turn evaluates the same beginning beside a warm-up still running.
  Since 12.12.2026 (#1182) the call rings on until the warm-up is answered, at most 6 s
  after `voice` got it, so a load that ran past that start gains up to 6 s more by the
  same arithmetic (a first turn of one request up to about 21 s); not measured either.
- **What it costs an awake server**, first turn (later turns are not established): the one-word request cost
  0.75 and 0.62 s on the first turn, because its small prompt does not match the slot, which
  is taken by LRU, with the prompt cache saved and restored (1.0 to 1.3 s, twice). The
  built request does not do that, but holds the slot 2.3 to 2.9 s before the turn (the
  awake one 2.3 s although most of the beginning was in the cache: 516 of 2,666 tokens
  evaluated), and the first turn was 2.19 against 1.70 and 1.95 s. Its second turn was 6.7 s
  against 5.2 to 5.7 s in the five others of two requests; after its run after a sleep the
  second turn took four requests and reached the team. The off run of 14:03 UTC reached it
  with five. Whether the request slows later turns is not established; the repeat has to
  report both turns.
- **The evaluated tokens:** after a sleep 104 new tokens instead of 2,754 (the turn's
  beginning was in the cache); awake, off evaluated 706 and 516, one word 516 and 516, the
  built request 104, in about the same 0.7 to 1.4 s. A first sentence that asks for delivery
  gets the longer answer format; its first turn then shares 8,718 of the 9,557 characters of the
  warm-up's system message (91 percent, and 84 of its own); what that costs was not measured.
- **The mouth and the ear:** the first turn's ear took 0.3 to 0.9 s, the mouth 0.05 to
  0.4 s in all runs, beside a load as well as without one (ear on the processor not
  measured).
- **Corrections to numbers given while it ran:** a head start of 14.9 s and "9.1 s in
  the queue" were read off the server's cancel lines, which come 0.9 to 1.2 s after every
  load (its own poll), and are withdrawn. From the runs that went through the head start
  is 9.9 to 10.9 s.

[Issue #551](https://github.com/Maeximilion/Maex-Voice-Agent/issues/551), T-10.15,
is low priority, carries `status: blocked`, and is natively blocked by #550.
Before starting even a comparative backend implementation, require all of:

1. An agreed end-to-end target missed reproducibly on representative workloads.
2. A named Python/runtime hotspot with quantified contribution, separated from
   model, SQL, network, native engine and hardware delays.
3. A fair assessment of simpler algorithms, queries, batching, concurrency,
   streaming where safe, and native libraries within the current architecture.
4. Maxi's recorded decision to release a **targeted** comparison, including
   correctness/eval, fallback, maintenance and deployment acceptance criteria.

Closing #550 alone does not release #551. Keep the blocked label and task status
until that evidence and decision are recorded. No evidence means no rewrite;
a native extension or one isolated service may suffice. This gate affects the
language research task, not unrelated merges or normal Python fixes.

## Type checking and browser interfaces

[Issue #552](https://github.com/Maeximilion/Maex-Voice-Agent/issues/552), T-0.12,
builds on closed #249: mypy already runs, but its non-strict configuration does
not check unannotated function bodies by default. Baseline the gaps, then add
annotations and stricter module-level checking in small changes. Do not hide the
baseline with blanket `Any`, ignores or missing-import suppression. Keep runtime
validation and regression tests. Medium priority, absent a concrete severe bug.

**Baseline and first step (11.11.2026, mypy 2.4.1, 511 source files).** Measured
on `main` at ef1c4fc before any change:

| Setting | Errors | Where |
|---|---|---|
| the old configuration | 0 | – |
| `--check-untyped-defs` | 544 in 75 files | only `api/tests`: 258 `union-attr` (attribute access on an Optional row), 86 `operator`, 86 `arg-type`, 61 `index` |
| `--strict` | 9600 in 297 files | about 282 outside `api/tests`; most of all are `no-untyped-def` (5738) and `no-untyped-call` (2728) |

The first step, all in `pyproject.toml` `[tool.mypy]`, which CI and `make lint`
both read:

- `check_untyped_defs` is on for every path. The 75 test modules that still fail
  it are listed by name as the baseline; a module leaves the list in the change
  that makes it pass, and a new module never joins it.
- `api.core`, `api.domain.calls` and `api.domain.delivery` are checked with the
  per-module flags of `--strict`, named one by one: a `strict = true` in an
  override section applied to the whole run in the test of 11.11.2026. Getting
  there needed only the three bare `dict` annotations of `api/core/tool_log.py`.
- No `Any`, no `type: ignore` and no new missing-import suppression were added.

**Second step (11.11.2026): the test baseline is empty.** All 75 test modules
pass `check_untyped_defs`, so its override section is gone and every path is
checked. Most fixes narrow an Optional with `assert x is not None` where the test
already relied on the value; test doubles now match the protocol or class they
stand in for. One production annotation was wrong: `api.db.get_db` returns a
`Generator`, not an `Iterator`. Six `type: ignore` with a named code and two
`cast` were added, each where a test deliberately breaks a type: a bare string
for a card number, a settings field named by a parameter, a method patched on an
instance, an attribute set on a double, a stub call object that only carries
`.state`.

**Third step (11.11.2026): the inner layers are strict.** Counted first with
`mypy --strict` (9064 errors in 296 files, about 280 outside `api/tests`), then
`api.domain` as a whole, `api.models`, `api.schemas`, `api.events`,
`api.agent` and `api.tools` (already clean) joined `api.core` in the strict
list, so the agent's whole path from tool call to table is strict. 75 errors, nearly all
annotations: a JSONB column or payload is `dict[str, Any]` (or a list of
those), the honest type of a JSON value and narrower than the bare `dict` it
replaces; a tuple of SQL filters is `tuple[ColumnElement[bool], ...]`; a value
read with `getattr` or out of a JSON payload is bound to an annotated name
before it is returned. Behaviour stays the same. The strict list also turns on
`possibly-undefined`, which `--strict` leaves off: during this step a
misindented `return` after an `if` passed every other check and failed only
in the evals, and this flag reports it. `no_implicit_reexport` moved
five imports in tests and one in `api/gui/orders_view.py` to the module that
defines the name. One `type: ignore[no-untyped-def]` was added: the wrap
serializer in `api/schemas/menu.py` must stay without a return annotation,
because Pydantic reads it and would replace the documented schema with a free
`dict` (review PR #139). `provision.missing` keeps `Any` for a mapped class that
carries `tenant_id`, which `GuiAccount` does without the `TenantScoped` mixin.

**Fourth step (14.11.2026): the jobs, the operator dashboard and the voice
layer are strict.** `api.jobs`, `api.dashboard` and `api.telephony` joined the
strict list; 37 errors in 18 files. Most were annotations: `array[int]`,
`dict[str, Any]`, `Mapped[Any]`, `CursorResult[*tuple[Any, ...]]` for the
`rowcount` of an UPDATE or DELETE, and a typed name for a value that comes as
`Any` (a JSON body, the `run` that argparse's `set_defaults` stores). Three were
more: `wave.open` gets its default mode `"rb"` spelled out, which selects the
typed reader; `telephony/router.py` takes the `Starlette` app, whose `state`
is typed, so its `type: ignore` went; and `speech_spike.main` binds
`menu_text` to `None` before the branch that reads a recorded run, where it was
unbound but never read. `no_implicit_reexport` moved 16 references in six tests to the
home module of the name (`os`, `httpx`, `SpikeError`, `token_hash`,
`start_call`); `monkeypatch.setattr(os, "getuid", ...)` patches the same module
object as `spike.os` did. The speech spike's tests give the kit its own copy of
`os`, so its root test patches the name by its string path instead. Behaviour
stays the same.

**Fifth step (15.11.2026): `api.kitchen`, `api.ops`, `api.services` and the
top modules `api.config`, `api.db` and `api.main` are strict.** Five errors:
`/health` returns `dict[str, str]`, and `api.config` names its four imports
from `api.core.tokens` as `X as X`, so the ten modules and tests that import
them from there keep doing so under `no_implicit_reexport`.

**Sixth step (15.11.2026): `printbridge` and `sim` are strict.** Four
`no-any-return` errors on a JSON value went to a typed name, and
`api/tests/test_sim_replay.py` reads `end_call` and `ConversationLoop` from
their home modules (`api.domain.calls`, `api.agent.loop`) instead of from
`sim.session`, which only imports them; the patches by name on `sim.session`
stay.

**Seventh step (15.11.2026): `api.gui`, `db`, `evals` and `scripts` are
strict, and so is the package root `api`.** Measured on `main` at 69ef367 with
the new strict list: 222 errors in 37 files (48 in `api/gui`, 8 in `db`, 28 in
`evals`, 97 in `scripts`, 41 in `api/tests`). Most were annotations again: a
JSON value or page context is `dict[str, Any]`, a `gh` runner is
`Callable[[str], list[dict[str, Any]]]`, a value that comes as `Any` (a JSON
body, `scalar_one()`, `getsockname()`, numpy's `tobytes()`) is bound to an
annotated name before it is returned. `_RevalidatedStatic.file_response` spells
out the signature of Starlette's `StaticFiles.file_response`. `_done_when`
asserts `done_at`, which `list_history` only returns when set; the old code
failed on `None` in `to_local` as well. `api/gui/access.py` imports
`same_origin` from `api.core.origin` instead of through `api.gui.session`, and
the 41 test errors were all `no_implicit_reexport`: the tests patch `os`,
`subprocess`, `time`, `SimCall` and `resolve_tenant` on their home modules and
import `is_yes` from `api.agent.consent` and `ProjectError` from
`scripts.project_report`, the same objects as before. One `type: ignore` went
(`scripts/call_log.py`, no longer needed). Behaviour stays the same; the whole suite ran
green against a scratch database before the change was opened.

Every path in `files` is now in the strict list except `api/tests`, which stays
at `check_untyped_defs`: test doubles, monkeypatched callables and fixtures
without annotations are the bulk of the remaining `--strict` errors there, and
annotating them would add noise without catching production bugs. That ends
T-0.12; a new package joins the strict list in the change that adds it.

## Browser code in TypeScript

**Decision (Maxi, 09.11.2026, [#553](https://github.com/Maeximilion/Maex-Voice-Agent/issues/553), T-3.17):**
the gradual path. New browser logic is written in TypeScript and the handwritten
JavaScript is migrated file by file; Jinja2, HTMX and SSE stay, and the backend
stays Python. A separate TypeScript interface that replaces the templates was not
chosen; it can be looked at again with a measured need. TypeScript adds static
checks and compiles to JavaScript: it does not make the same code run faster, and
`any` or a type assertion switches a check off.

**Standing rule (Maxi, 10.11.2026):** what runs in the browser is TypeScript from
now on, and no language moves back. A task that needs or uses controls writes
their logic in `api/gui/ts/`; no new handwritten `.js` file, no new inline script.
New logic in a file not migrated yet migrates that file first or in the same pull
request; a small fix may stay JavaScript. Jinja2 and HTMX keep rendering the
pages, the backend stays Python. The convention is `CLAUDE.md` section 8, the
check is `api/tests/test_browser_code_language.py`, whose list of JavaScript
files not yet migrated only shrinks.

**Toolchain (built 10.11.2026):**

| Part | How |
|---|---|
| Sources | `api/gui/ts/<name>.ts`, one file per script |
| Compiler | `typescript` pinned to an exact version in `package.json` and `package-lock.json`; no bundler, no framework, no other package |
| Build | `npm ci` once, then `npm run build` (`tsc`, settings in `tsconfig.json`) writes `api/gui/static/<name>.js`; `npm run check` only checks types |
| Output | ES modules for `target` ES2020, loaded by `<script type="module">`; one module imports another by its relative URL (`./raumplan-geometry.js`) |
| Committed output | The compiled `.js` is in git. The server image carries no Node, so `make up`, the Dockerfile and the deployment did not change, and a developer who does not touch browser code needs no Node |
| CI | Job `browser` (part of the required check `test`) runs `npm ci` and `npm run build` and fails on a type error or when the committed output differs from a fresh build |
| Strictness | `strict`, `noUncheckedIndexedAccess`, `exactOptionalPropertyTypes`: the set `tsc --init` writes |
| Caching | `/gui/static/` answers with `Cache-Control: no-cache` (`api/gui/__init__.py`): the browser asks again on every use and gets a 304 while the file is unchanged, so a page never runs the script of an older build. the page's address of `raumplan.js` carries `?v=2` once, because a copy cached before this header existed would have been run as a module; the import of the geometry inside it names no number, since TypeScript cannot resolve a specifier with a query (nothing is deployed outside the workbench, so no browser holds an older copy) |
| Updates | Dependabot, ecosystem `npm`, monthly; a compiler bump that changes the output fails CI until `npm run build` ran |

**The rule at the boundaries.** A type describes only what the compiler was told.
Data that comes from outside the program (JSON from `fetch`, SSE payloads, `data-*`
attributes, cookies) enters typed code as `unknown` and passes a small hand-written
check that names what is wrong; no validation library. What cannot be read is
refused whole instead of being drawn from `undefined`. The first case is `toClient`
in `raumplan-geometry.ts`: it reads the server's room document field by field and
refuses a fixture of an unknown kind, which the next save would otherwise delete on
the server. Prices, confirmations and permissions stay decided on the server
(hard rules 1 and 3); a check in the browser never replaces the server's.

**Migrating a file:** move it to `api/gui/ts/`, type it, build, load it as a module
in its template, add its output to `.gitattributes`, and keep the behaviour: a pure
part runs against the old file on random input before the old file goes (done for
the geometry on 10.11.2026: 20,000 rounds over every exported function, identical).

| File | State |
|---|---|
| `raumplan-geometry` | TypeScript since 10.11.2026 |
| `base` | TypeScript since 10.11.2026 (#626), loaded as a module by `base.html` |
| `raumplan` | TypeScript since 10.11.2026 (#626), loaded as a module that imports the compiled geometry |
| `app` | TypeScript since 10.11.2026 (#626), loaded as a module by `betrieb/index.html`. What htmx and the server's `HX-Trigger` hand over in an event's detail is read as `unknown` and checked field by field; a notice that is no text is not shown, and a question whose request cannot be released sends nothing and shows the red bar. Old and new file ran the same 47-step session in a headless browser against a mocked server: page, focus, scroll positions and tones identical in the 45 steps with real events; the two steps with a deliberately empty detail differ as intended (the old file threw and drew an empty note) |
| `dev-console` | TypeScript since 10.11.2026 (#626): the red bar of the simulator console, an inline script before; loaded as a module by `dev/console.html` |
| `passkey` | TypeScript from its first line (16.11.2026, #571): the passkey ceremonies of the operator dashboard, loaded as a module by its sign-in, step-up and factors pages. The options are the server's JSON and go through the browser's own parser; nothing is decided in the browser |

No handwritten script is left in `api/gui/static/`; the list in
`api/tests/test_browser_code_language.py` is empty. No template carries a script
of its own either: the inline script of the dev console (`dev/console.html`,
`ENV=dev` only) is `api/gui/ts/dev-console.ts` since 10.11.2026 (Maxi's word,
#626), so that list is empty too.

**Claude's choices, 10.11.2026** (Maxi asked for the most reliable way): the output
is committed instead of built in a Node stage of the Dockerfile, which would put
Node on every developer's machine because the dev stack mounts the checkout; ES
modules instead of globals, so files import each other without a bundler; ES2020
as the oldest syntax the output uses, so the tablet's browser must be from 2020
or later (to confirm on the pilot's tablet in T-3.5).

## Review signals for both reviewers

Both Claude Code and Codex reviewers inspect affected code for evidenced latency,
CPU/concurrency, memory, serialization, typing and runtime/library constraints.
Separate Python CPU from model/native-engine time, audio buffering, SQL and network
waits. Start with the root cause and a fix within the current architecture; a
language preference or hypothetical speedup is not an inline defect. Apply the
existing severity, concrete-scenario and finding-count rules unchanged.

The working agent collects credible unmeasured signals in measurement issue #550
(location, triggering workload and proposed measurement), rather than creating an
issue or full audit after every push. A measured Python limitation may justify a
targeted comparison only through the blocked task #551 and the evidence/owner
release gate in `docs/22_LANGUAGE_AND_PERFORMANCE.md`. Closing #550 alone does not
release it. TypeScript UI strategy (#553) and gradual mypy hardening (#552) are
separate decisions, not an instruction to rewrite Python. Follow-up review scope
and the flexible three-round rule stay unchanged. Hosted review instructions
cannot guarantee what a bot executes internally.

The rule above is the authoritative one (moved unchanged from `CLAUDE.md`
section 6 on 12.11.2026, #695); `AGENTS.md` and the requests in
[21](21_REVIEW_AUTOMATION.md) refer to it. Inspect affected paths for evidenced
CPU saturation, excessive work/allocations, blocking, queue/concurrency problems,
serialization, typing gaps and runtime/library constraints. The working agent
collects credible unmeasured signals in #550 with location, scenario and proposed
measurement. Reuse that issue rather than opening one per push.

A concrete regression still gets a short English inline finding under the
existing severity and count limits. A language preference or hypothetical speedup
is not a defect. Examples: a measured Python CPU hotspot can justify profiling;
a slow SQL query calls for query evidence; model wait calls for model/hop analysis;
TTS buffering calls for audio timing and safety checks. None alone authorizes a
rewrite. Follow-up reviews keep the existing scope and flexible review-loop rules.
Hosted bot instructions are guidance, not a guarantee of internal execution or cost.

## References

- [TypeScript: erased types](https://www.typescriptlang.org/docs/handbook/2/basic-types.html)
- [Node.js: do not block the event loop](https://nodejs.org/en/learn/asynchronous-work/dont-block-the-event-loop)
- [CTranslate2](https://github.com/OpenNMT/CTranslate2), [Pydantic core](https://github.com/pydantic/pydantic-core)
- [Benchmarks Game](https://benchmarksgame-team.pages.debian.net/benchmarksgame/fastest/python3-node.html)
- [TechEmpower benchmarks](https://www.techempower.com/benchmarks/)
