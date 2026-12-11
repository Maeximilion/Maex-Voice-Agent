import { expect, mock, test } from 'claude-code/testing'
import type { Engine } from 'claude-code/testing'
import type { On } from 'claude-code'

import {
  applyHold,
  decideWake,
  FORWARD,
  GUARDED_TOOLS,
  guardVerdict,
  HEARTBEAT_MS,
  isChange,
  isValidConfig,
  normRepo,
  paceArgv,
  parseMode,
  parsePace,
  parseUsage,
  safeCall,
  sessionBlock,
  toReport,
  unpinNote,
  WAKE_GAP_MS,
  wakeKey,
  wakeText,
} from './register'

const T0 = Date.parse('2026-12-10T12:00:00Z')
const MIN = 60_000
const REPO = 'C:/repo'
const USAGE_TOOL = 'mcp__ccd_session_mgmt__get_usage'
const USAGE = JSON.stringify({
  plan: {
    status: 'ok',
    plan: 'Ultra',
    windows: [
      { label: '5-hour limit', percentUsed: 24, resetsAt: '2026-12-10T15:10:00.191Z', resetsIn: '3h 10m' },
      { label: 'Weekly · all models', percentUsed: 7, resetsAt: '2026-12-13T20:00:00.192Z', resetsIn: '3d 6h' },
      { label: 'Weekly · Fable', percentUsed: 6, resetsAt: '2026-12-13T20:00:00.192Z', resetsIn: '3d 6h' },
    ],
  },
})

const line = (mode: string, release: string, reason: string, heavy = 'yes') =>
  `ORCH-STATUS mode=${mode} ahead=-3.0 used=24 reset=15:10Z release=${release} reason=${reason} lanes=0/3 heavy=${heavy} week=7/90 agents=5`

type Pace = Record<string, unknown> & { line: string }
const pace = (over: Partial<Pace> = {}): Pace => ({
  mode: 'NORMAL',
  ahead: -3,
  used: 24,
  mtr: 190,
  wall: 96,
  hold: null,
  release: true,
  reason: 'ok',
  heavy_ok: true,
  week_free: 83,
  week_stopped: false,
  agents: 5,
  line: line('NORMAL', 'yes', 'ok'),
  ...over,
})

type Run = { argv: readonly string[]; init?: { cwd?: string; stdin?: string; timeoutMs?: number } }

// The world beneath the mod: every call it makes lands in these lists.
function world(on: On) {
  const w = {
    clock: mock.clock(on, { now: T0 }),
    decision: 'allow' as 'allow' | 'ask' | 'deny',
    pace: pace(),
    exitCode: 0,
    gate: null as Promise<void> | null,
    // What the engine beneath does with a submitted prompt: a drop reason, or a wait before it enters.
    drop: null as string | null,
    submitGate: null as Promise<void> | null,
    checks: [] as string[],
    calls: [] as string[],
    runs: [] as Run[],
    submits: [] as Record<string, unknown>[],
    notices: [] as { text: string; key?: string }[],
    mcp: 0,
    usage: USAGE,
  }
  on('session.id', () => ({ value: 'S1' }))
  on('command.register', () => ({ value: { command: 'orch' } }))
  on('tool.register', (_, e) => ({ value: { tool: `mcp__orchestrator__${e.name}` } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('ui.close', () => ({ value: undefined }))
  on('ui.notify', (_, e) => {
    w.notices.push({ text: e.text, key: e.key })
    return { value: { isSent: true, channel: 'client' } }
  })
  on('mcp.call', () => {
    w.mcp += 1
    return { value: { content: [], isError: false } }
  })
  on('tool.check', (_, e) => {
    w.checks.push(e.tool)
    return { decision: w.decision }
  })
  on('tool.call', (_, e) => {
    w.calls.push(String(e.tool))
    return e.tool === USAGE_TOOL ? ({ result: {}, text: w.usage } as never) : { result: 'ran' }
  })
  on('process.run', async (_, e) => {
    w.runs.push(e as Run)
    if (w.gate) await w.gate
    return {
      value: {
        exitCode: w.exitCode,
        stdout: w.exitCode === 0 ? JSON.stringify(w.pace) : '',
        stderr: w.exitCode === 0 ? '' : 'pace: boom',
        isStdoutTruncated: false,
        isStderrTruncated: false,
      },
    }
  })
  on('prompt.submit', async (_, e) => {
    w.submits.push(e as unknown as Record<string, unknown>)
    if (w.submitGate) await w.submitGate
    return w.drop === null ? { text: e.text } : { drop: w.drop }
  })
  on('turn.complete', (_, e) => ({ text: e.answer }))
  return w
}

const typed = (args: string) => ({ command: 'orch', args, origin: { kind: 'composer' } }) as never
const stdinOf = (run: Run | undefined) => JSON.parse(run?.init?.stdin ?? '{}') as Record<string, unknown>
const config = (over: Record<string, unknown> = {}) => ({
  active: true,
  sessionId: 'S1',
  repo: REPO,
  hold: false,
  pin: null,
  weeklyStop: 90,
  ...over,
})
// A config the transcript brought back, as the store answers it until the mod writes its own.
function seedConfig(on: On, value: Record<string, unknown>) {
  let seed: Record<string, unknown> | null = value
  on('state.set', (_, e, next) => {
    if ((e as { key?: string }).key === 'config') seed = null
    return next(e)
  })
  on('state.get', (_, e, next) =>
    (e as { key?: string }).key === 'config' && seed !== null
      ? ({ value: { value: { shape: 'config-1', value: seed }, version: 1 } } as never)
      : next(e),
  )
}
const turnEnd = (agentId?: string) =>
  ({ answer: '', durationMs: 1, isAborted: false, turnId: 't9', reason: 'answer', ...(agentId ? { agentId } : {}) }) as never

async function startOn($: Engine, on: On) {
  const w = world(on)
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const r = await $.command.run(typed(`on ${REPO}`))
  await w.clock.settle()
  return { w, text: r.text ?? '' }
}

// ---------------------------------------------------------------- pure parts

test('parseUsage reads the 5-hour and the weekly all-models window', () => {
  expect(parseUsage(USAGE, T0)).toEqual({
    used5h: 24,
    resetsAt: '2026-12-10T15:10:00.191Z',
    weekPct: 7,
    plan: 'Ultra',
    weekResetsAt: '2026-12-13T20:00:00.192Z',
    fiveListed: true,
    assumedReset: false,
  })
  expect(parseUsage({ content: [{ type: 'text', text: USAGE }] }, T0)).toEqual(parseUsage(USAGE, T0))
  expect(parseUsage(JSON.parse(USAGE), T0)).toEqual(parseUsage(USAGE, T0))
  expect(parseUsage(JSON.stringify({ plan: { status: 'unavailable' } }), T0)).toBe('plan usage is unavailable')
  expect(parseUsage('{not json', T0)).toBe('usage answer is not JSON')
  const fableOnly = JSON.stringify({ plan: { status: 'ok', windows: [{ label: 'Weekly · Fable', percentUsed: 6 }] } })
  expect(typeof parseUsage(fableOnly, T0)).toBe('string')
})

test('an unused 5-hour window without a reset counts as a fresh one from now; a used one is an error', () => {
  const windows = (five: Record<string, unknown>) =>
    JSON.stringify({
      plan: { status: 'ok', windows: [{ label: '5-hour limit', ...five }, { label: 'Weekly · all models', percentUsed: 7 }] },
    })
  expect(parseUsage(windows({ percentUsed: 0 }), T0)).toEqual({
    used5h: 0,
    resetsAt: '2026-12-10T17:00:00.000Z',
    weekPct: 7,
    plan: null,
    weekResetsAt: null,
    fiveListed: true,
    assumedReset: true,
  })
  expect(parseUsage(windows({ percentUsed: 10 }), T0)).toBe('usage window values are missing')
})

test('a fresh window that get_usage leaves out counts as unused from now; a missing weekly window stays an error', () => {
  const weekOnly = (label: string) =>
    JSON.stringify({ plan: { status: 'ok', windows: [{ label, percentUsed: 7 }, { label: 'Weekly · Fable', percentUsed: 6 }] } })
  expect(parseUsage(weekOnly('Weekly · all models'), T0)).toEqual({
    used5h: 0,
    resetsAt: '2026-12-10T17:00:00.000Z',
    weekPct: 7,
    plan: null,
    weekResetsAt: null,
    fiveListed: false,
    assumedReset: true,
  })
  expect(parseUsage(weekOnly('5-hour limit'), T0)).toBe('usage lacks the weekly all-models window')
})

test('a config from the transcript is checked: a bad repo, pin or stop counts as invalid', () => {
  expect(isValidConfig(config() as never)).toBe(true)
  expect(isValidConfig(config({ repo: 'C:/repo/../other' }) as never)).toBe(false)
  expect(isValidConfig(config({ repo: 'C:\\repo' }) as never)).toBe(false)
  expect(isValidConfig(config({ repo: 'relative' }) as never)).toBe(false)
  expect(isValidConfig(config({ pin: 'FAST' }) as never)).toBe(false)
  expect(isValidConfig(config({ weeklyStop: 0 }) as never)).toBe(false)
  expect(isValidConfig(config({ weeklyStop: '90' }) as never)).toBe(false)
  expect(isValidConfig(config({ active: 'yes' }) as never)).toBe(false)
  // A config from before #1193 has no profile; a pinned one must be known.
  expect(isValidConfig(config({ profile: 'ultra', pin: 'ULTRA' }) as never)).toBe(true)
  expect(isValidConfig(config({ profile: null }) as never)).toBe(true)
  expect(isValidConfig(config({ profile: 'pro' }) as never)).toBe(false)
})

test('parsePace refuses an object without a one-line ORCH-STATUS line', () => {
  expect(parsePace(JSON.stringify(pace()))).toMatchObject({ mode: 'NORMAL', release: true })
  expect(typeof parsePace(JSON.stringify(pace({ line: 'hello' })))).toBe('string')
  expect(typeof parsePace(JSON.stringify(pace({ line: `${line('NORMAL', 'yes', 'ok')}\nmore` })))).toBe('string')
  expect(typeof parsePace(JSON.stringify(pace({ mode: 'FAST' })))).toBe('string')
  expect(parsePace('nope')).toBe('pace.py printed no JSON')
})

test('a manual hold forces release=no reason hold manual, in the line too', () => {
  const held = applyHold(parsePace(JSON.stringify(pace())) as never, true)
  expect(held.release).toBe(false)
  expect(held.reason).toBe('hold manual')
  expect(held.line).toBe(line('NORMAL', 'no', 'hold-manual'))
  const free = parsePace(JSON.stringify(pace())) as never
  expect(applyHold(free, false)).toBe(free)
})

test('isChange: mode, release no to yes, hold, heavy step and weekly stop; not release yes to no', () => {
  const p = parsePace(JSON.stringify(pace())) as never as Parameters<typeof wakeKey>[0]
  const base = wakeKey(p, false, 90)
  expect(isChange(null, base)).toBe(true)
  expect(isChange(base, base)).toBe(false)
  expect(isChange(base, { ...base, mode: 'SLOW' })).toBe(true)
  expect(isChange(base, { ...base, release: false })).toBe(false)
  expect(isChange({ ...base, release: false }, base)).toBe(true)
  expect(isChange(base, wakeKey(p, true, 90))).toBe(true)
  expect(isChange(base, { ...base, hold: 'wall' })).toBe(true)
  expect(isChange(base, { ...base, heavy: false })).toBe(true)
  expect(isChange(base, wakeKey(p, false, 80))).toBe(true)
  expect(isChange(base, wakeKey({ ...p, week_stopped: true }, false, 90))).toBe(true)
})

test('decideWake: one wake per 3 minutes, a pending change waits, a heartbeat after 50 quiet minutes', () => {
  const none = { lastAt: null, line: null, pending: false, count: 0 }
  expect(decideWake(none, true, 0, T0)).toEqual({ wake: true, pending: false })
  const woke = { ...none, lastAt: T0 }
  expect(decideWake(woke, true, 0, T0 + WAKE_GAP_MS - 1)).toEqual({ wake: false, pending: true })
  expect(decideWake({ ...woke, pending: true }, false, 0, T0 + WAKE_GAP_MS)).toEqual({ wake: true, pending: false })
  expect(decideWake(woke, false, 2, T0 + HEARTBEAT_MS - 1)).toEqual({ wake: false, pending: false })
  expect(decideWake(woke, false, 2, T0 + HEARTBEAT_MS)).toEqual({ wake: true, pending: false })
  expect(decideWake(woke, false, 0, T0 + HEARTBEAT_MS)).toEqual({ wake: false, pending: false })
})

test('toReport checks each field', () => {
  const good = {
    working_opus: 2,
    working_sonnet: 1,
    last_release: '2026-12-10T11:52:00Z',
    next_item_route: 'claude-sonnet-5-5 medium',
    next_item_trigger: false,
    reserved: 6,
  }
  expect(toReport(good, T0)).toEqual({ ...good, ship_working: true, heavy_granted: false, at: T0 })
  expect(toReport({ ...good, ship_working: false, heavy_granted: true }, T0)).toMatchObject({
    ship_working: false,
    heavy_granted: true,
  })
  expect(typeof toReport({ ...good, heavy_granted: 'yes' }, T0)).toBe('string')
  expect(toReport({ ...good, last_release: null }, T0)).toMatchObject({ last_release: null })
  expect(typeof toReport({ ...good, working_opus: -1 }, T0)).toBe('string')
  expect(typeof toReport({ ...good, working_sonnet: 1.5 }, T0)).toBe('string')
  expect(typeof toReport({ ...good, last_release: '2026-12-10T11:52:00' }, T0)).toBe('string')
  expect(typeof toReport({ ...good, next_item_route: '' }, T0)).toBe('string')
  expect(typeof toReport({ ...good, next_item_trigger: 'no' }, T0)).toBe('string')
  expect(typeof toReport({ ...good, reserved: 101 }, T0)).toBe('string')
})

test('S2: the only argument vector is py -3.14 <repo>/scripts/orch/pace.py tick; repo paths are absolute', () => {
  expect(paceArgv(REPO)).toEqual(['py', '-3.14', 'C:/repo/scripts/orch/pace.py', 'tick'])
  expect(normRepo(' "C:\\Users\\Maxi\\repo\\" ')).toBe('C:/Users/Maxi/repo')
  expect(normRepo('/home/x/repo/')).toBe('/home/x/repo')
  expect(normRepo('repo')).toBe(null)
  expect(normRepo('C:/repo/../other')).toBe(null)
  expect(normRepo('C:/repo\n--x')).toBe(null)
})

test('S5 verdict: guarded tools need a composer or bridge turn in the active session; missing origin denies', () => {
  for (const tool of GUARDED_TOOLS) {
    expect(guardVerdict(tool, true, 'composer')).toBe(null)
    expect(guardVerdict(tool, true, 'bridge')).toBe(null)
    expect(typeof guardVerdict(tool, true, 'plugin')).toBe('string')
    expect(typeof guardVerdict(tool, true, null)).toBe('string')
    expect(guardVerdict(tool, false, null)).toBe(null)
  }
  expect(guardVerdict('Read', true, null)).toBe(null)
  expect(parseMode('super-slow')).toBe('SUPER_SLOW')
  expect(parseMode('ultra')).toBe('ULTRA')
  expect(parseMode('fast')).toBe(null)
})

// ---------------------------------------------------------------- S1

test('S1: a tool off the allowlist is refused without a check or a call', async ($, on) => {
  const w = world(on)
  const r = await safeCall($ as never, 'mcp__ccd_session_mgmt__send_message', { text: 'x' })
  expect(r).toMatchObject({ ok: false, isSkipped: true })
  expect(w.checks).toEqual([])
  expect(w.calls).toEqual([])
})

test('S1: an ask skips the usage call, records it and notifies once', async ($, on) => {
  const w = world(on)
  w.decision = 'ask'
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.command.run(typed(`on ${REPO}`))
  await w.clock.advance(MIN)
  expect(w.checks).toEqual([USAGE_TOOL, USAGE_TOOL])
  expect(w.calls).toEqual([])
  expect(w.runs).toEqual([])
  expect(w.notices.filter(n => n.key === 'skipped-call').length).toBe(1)
  const status = JSON.parse(String((await $.tool.call({ tool: 'mcp__orchestrator__status' })).result))
  expect(status.skipped_calls).toEqual([USAGE_TOOL])
  // Allowed again: the flag clears and the tick runs pace.py.
  w.decision = 'allow'
  await w.clock.advance(MIN)
  expect(w.calls).toEqual([USAGE_TOOL])
  expect(w.runs.length).toBe(1)
})

// ---------------------------------------------------------------- the clock

test('/orch on ticks: usage, pace.py with the tick JSON, one wake without asUser (S2, S3, S4)', async ($, on) => {
  const { w, text } = await startOn($, on)
  expect(text).toContain(line('NORMAL', 'yes', 'ok'))
  // The mod's own check, then the call's (a call raises tool.check again beneath the plugins).
  expect(w.checks).toEqual([USAGE_TOOL, USAGE_TOOL])
  expect(w.calls).toEqual([USAGE_TOOL])
  expect(w.runs.length).toBe(1)
  const run = w.runs[0]
  expect(run?.argv).toEqual(paceArgv(REPO))
  expect(run?.init?.timeoutMs).toBe(20_000)
  expect(run?.init?.cwd).toBe(REPO)
  expect(stdinOf(run)).toEqual({
    used_5h: 24,
    resets_at: '2026-12-10T15:10:00.191Z',
    week_pct: 7,
    weekly_stop: 90,
    reserved: 0,
    prev_mode: 'NORMAL',
    prev_week_stopped: false,
    last_release: null,
    reading_at: '2026-12-10T12:00:00.000Z',
    working_opus: 0,
    working_sonnet: 0,
    ship_working: true,
    next_item_route: 'claude-opus-5-5 high',
    next_item_trigger: false,
    now: '2026-12-10T12:00:00.000Z',
    pin_mode: null,
    plan: 'Ultra',
    profile: null,
    week_resets_at: '2026-12-13T20:00:00.192Z',
    five_listed: true,
    heavy_granted: false,
    record: true,
  })
  // The command's own tick never wakes; the next minute tick delivers the pending wake.
  expect(w.submits.length).toBe(0)
  await w.clock.advance(MIN)
  // S3: the wake is plain text, never the person's words.
  expect(w.submits.length).toBe(1)
  const wake = w.submits[0] ?? {}
  expect(wake.text).toBe(wakeText(line('NORMAL', 'yes', 'ok')))
  expect(String(wake.text).endsWith(FORWARD)).toBe(true)
  expect((wake.origin as { asUser?: unknown }).asUser).toBe(undefined)
  expect('asUser' in wake).toBe(false)
  // Every minute one more tick; nothing changed, so no second wake.
  await w.clock.advance(4 * MIN)
  expect(w.runs.length).toBe(6)
  expect(w.submits.length).toBe(1)
  // S4: only the usage read and pace.py, nothing else.
  expect([...new Set(w.calls)]).toEqual([USAGE_TOOL])
  expect(w.runs.every(r => r.argv.join(' ') === paceArgv(REPO).join(' '))).toBe(true)
  expect(w.mcp).toBe(0)
  expect((await $.command.run(typed('status'))).text).toContain(line('NORMAL', 'yes', 'ok'))
  expect((await $.command.run(typed('off'))).text).toBe('Clock off.')
  await w.clock.advance(5 * MIN)
  expect(w.runs.length).toBe(6)
})

test('a command the model ran changes nothing; another session stays silent', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const r = await $.command.run({ command: 'orch', args: `on ${REPO}`, origin: { kind: 'plugin', name: 'x' } } as never)
  expect(r.text).toBe('Only a command the person typed changes the clock.')
  expect((await $.command.run({ command: 'orch', args: `on ${REPO}` } as never)).text).toBe(
    'Only a command the person typed changes the clock.',
  )
  await w.clock.advance(10 * MIN)
  expect(w.runs).toEqual([])
  expect(w.checks).toEqual([])
  expect(w.submits).toEqual([])
  expect((await $.tool.call({ tool: 'mcp__orchestrator__status' })).result).toBe(
    'The orchestrator clock is off in this session.',
  )
  expect((await $.tool.call({ tool: 'mcp__orchestrator__report', working_opus: 1 } as never)).result).toBe(
    'The orchestrator clock is off in this session.',
  )
})

test('single flight: a tick while one runs is skipped', async ($, on) => {
  const { w } = await startOn($, on)
  let open: () => void = () => {}
  w.gate = new Promise<void>(resolve => {
    open = resolve
  })
  await w.clock.advance(MIN)
  await w.clock.advance(MIN)
  await w.clock.advance(MIN)
  expect(w.runs.length).toBe(2)
  // session.start again on this copy keeps the flight: the next tick is still skipped.
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await w.clock.advance(MIN)
  expect(w.runs.length).toBe(2)
  w.gate = null
  open()
  await w.clock.settle()
  await w.clock.advance(MIN)
  expect(w.runs.length).toBe(3)
})

test('a command during a running tick gets a tick of its own right after it', async ($, on) => {
  const { w } = await startOn($, on)
  let open: () => void = () => {}
  w.gate = new Promise<void>(resolve => {
    open = resolve
  })
  await w.clock.advance(MIN)
  expect(w.runs.length).toBe(2)
  await $.command.run(typed('pin slow'))
  expect(w.runs.length).toBe(2)
  w.gate = null
  open()
  await w.clock.settle()
  expect(w.runs.length).toBe(3)
  expect(stdinOf(w.runs[2]).pin_mode).toBe('SLOW')
})

test('a wake the engine drops is put back and delivered by the next tick', async ($, on) => {
  const { w } = await startOn($, on)
  w.drop = 'busy'
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(1)
  w.drop = null
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(2)
  expect(w.submits[1]?.text).toBe(wakeText(line('NORMAL', 'yes', 'ok')))
  await w.clock.advance(5 * MIN)
  expect(w.submits.length).toBe(2)
})

test('a wake that never settles blocks the next one for 10 minutes at most', async ($, on) => {
  const { w } = await startOn($, on)
  let open: () => void = () => {}
  w.submitGate = new Promise<void>(resolve => {
    open = resolve
  })
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(1)
  w.pace = pace({ mode: 'SLOW', line: line('SLOW', 'yes', 'ok') })
  await w.clock.advance(9 * MIN)
  expect(w.submits.length).toBe(1)
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(2)
  expect(w.submits[1]?.text).toBe(wakeText(line('SLOW', 'yes', 'ok')))
  w.submitGate = null
  open()
  await w.clock.settle()
})

test('a config from the transcript that fails the check keeps the clock off; /orch on replaces it', async ($, on) => {
  const w = world(on)
  seedConfig(on, config({ repo: 'C:/repo/../x', pin: 'FAST' }))
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await w.clock.advance(3 * MIN)
  expect(w.runs).toEqual([])
  expect((await $.tool.call({ tool: 'mcp__orchestrator__status' })).result).toBe(
    'The orchestrator clock is off in this session.',
  )
  await $.command.run(typed(`on ${REPO}`))
  expect(w.runs.length).toBe(1)
  expect(stdinOf(w.runs[0]).pin_mode).toBe(null)
})

test('wakes: a change within 3 minutes waits, the latest wins; a heartbeat after 50 minutes with threads working', async ($, on) => {
  const { w } = await startOn($, on)
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(1)
  w.pace = pace({ mode: 'SLOW', line: line('SLOW', 'yes', 'ok') })
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(1)
  w.pace = pace({ mode: 'SUPER_SLOW', line: line('SUPER_SLOW', 'yes', 'ok') })
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(1)
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(2)
  expect(w.submits[1]?.text).toBe(wakeText(line('SUPER_SLOW', 'yes', 'ok')))
  // release yes -> no alone wakes nobody.
  w.pace = pace({ mode: 'SUPER_SLOW', release: false, reason: 'gap 5m left', line: line('SUPER_SLOW', 'no', 'gap-5m-left') })
  await w.clock.advance(5 * MIN)
  expect(w.submits.length).toBe(2)
  // A report of working threads: one heartbeat 50 minutes after the last wake.
  const reported = await $.tool.call({
    tool: 'mcp__orchestrator__report',
    working_opus: 1,
    working_sonnet: 0,
    last_release: null,
    next_item_route: 'claude-opus-5-5 high',
    next_item_trigger: false,
    reserved: 0,
  } as never)
  expect(reported.result).toBe(line('SUPER_SLOW', 'no', 'gap-5m-left'))
  expect(stdinOf(w.runs[w.runs.length - 1]).working_opus).toBe(1)
  await w.clock.advance(40 * MIN)
  expect(w.submits.length).toBe(2)
  await w.clock.advance(10 * MIN)
  expect(w.submits.length).toBe(3)
})

test('the report tool refuses bad input', async ($, on) => {
  await startOn($, on)
  const r = await $.tool.call({ tool: 'mcp__orchestrator__report', working_opus: 'two' } as never)
  expect(r.deny ?? r.text).toContain('working_opus')
})

test('hold, pin and stop reach the tick; a manual hold wakes once its 3 minutes allow', async ($, on) => {
  const { w } = await startOn($, on)
  await w.clock.advance(3 * MIN)
  const held = await $.command.run(typed('hold'))
  expect(held.text).toContain(line('NORMAL', 'no', 'hold-manual'))
  expect(w.submits.length).toBe(1)
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(2)
  expect(w.submits[1]?.text).toBe(wakeText(line('NORMAL', 'no', 'hold-manual')))
  await $.command.run(typed('pin turbo'))
  expect(stdinOf(w.runs[w.runs.length - 1]).pin_mode).toBe('TURBO')
  await $.command.run(typed('stop 80'))
  expect(stdinOf(w.runs[w.runs.length - 1]).weekly_stop).toBe(80)
  await $.command.run(typed('auto'))
  expect(stdinOf(w.runs[w.runs.length - 1]).pin_mode).toBe(null)
  expect((await $.command.run(typed('pin fast'))).text).toContain('Pin one of')
  expect((await $.command.run(typed('stop 0'))).text).toContain('from 1 to 100')
})

test('notifications: one per kind until it clears (wall, weekly stop, three failed ticks)', async ($, on) => {
  const { w } = await startOn($, on)
  w.pace = pace({ hold: 'wall', release: false, reason: 'hold wall', week_stopped: true })
  await w.clock.advance(3 * MIN)
  const count = (key: string) => w.notices.filter(n => n.key === key).length
  expect(count('wall')).toBe(1)
  expect(count('weekly-stop')).toBe(1)
  w.pace = pace()
  await w.clock.advance(MIN)
  w.pace = pace({ hold: 'wall', release: false, reason: 'hold wall' })
  await w.clock.advance(MIN)
  expect(count('wall')).toBe(2)
  w.exitCode = 1
  await w.clock.advance(2 * MIN)
  expect(count('ticks-failed')).toBe(0)
  await w.clock.advance(3 * MIN)
  expect(count('ticks-failed')).toBe(1)
})

test('S5: in the active session a guarded tool is denied unless the turn began with the person', async ($, on) => {
  const { w } = await startOn($, on)
  // No prompt began this turn yet: fail closed.
  const first = await $.tool.call({ tool: 'CronCreate', cron: '0 * * * *', prompt: 'x' } as never)
  expect(first.deny ?? first.text).toContain('orchestrator')
  await $.prompt.submit({ text: 'wake', origin: { kind: 'plugin', name: 'orchestrator' } } as never)
  const woken = await $.tool.call({ tool: 'mcp__ccd_session__start_session', prompt: 'x' } as never)
  expect(woken.deny ?? woken.text).toContain('orchestrator')
  expect(w.calls.includes('CronCreate')).toBe(false)
  expect(w.calls.includes('mcp__ccd_session__start_session')).toBe(false)
  await $.prompt.submit({ text: 'please', origin: { kind: 'composer' } } as never)
  await $.tool.call({ tool: 'CronCreate', cron: '0 * * * *', prompt: 'x' } as never)
  expect(w.calls.includes('CronCreate')).toBe(true)
  // A plugin prompt joining that turn takes the grant away.
  await $.prompt.submit({ text: 'more', turnId: 't1', origin: { kind: 'plugin', name: 'x' } } as never)
  const joined = await $.tool.call({ tool: 'RemoteTrigger', action: 'run' } as never)
  expect(joined.deny ?? joined.text).toContain('orchestrator')
  // An unguarded tool always passes.
  await $.tool.call({ tool: 'Read', file_path: 'a.md' } as never)
  expect(w.calls.includes('Read')).toBe(true)
})

test('S5: the grant ends with the main turn, not with an agent turn; a dropped prompt grants nothing', async ($, on) => {
  const { w } = await startOn($, on)
  await $.prompt.submit({ text: 'please', origin: { kind: 'composer' } } as never)
  await $.turn.complete(turnEnd('a1'))
  await $.tool.call({ tool: 'CronCreate', cron: '0 * * * *', prompt: 'x' } as never)
  expect(w.calls.filter(t => t === 'CronCreate').length).toBe(1)
  await $.turn.complete(turnEnd())
  const after = await $.tool.call({ tool: 'CronCreate', cron: '0 * * * *', prompt: 'x' } as never)
  expect(after.deny ?? after.text).toContain('orchestrator')
  w.drop = 'refused'
  await $.prompt.submit({ text: 'please', origin: { kind: 'composer' } } as never)
  const dropped = await $.tool.call({ tool: 'CronCreate', cron: '0 * * * *', prompt: 'x' } as never)
  expect(dropped.deny ?? dropped.text).toContain('orchestrator')
  expect(w.calls.filter(t => t === 'CronCreate').length).toBe(1)
})

test('S5: in a session without the clock the guard lets everything pass', async ($, on) => {
  const w = world(on)
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.tool.call({ tool: 'CronCreate', cron: '0 * * * *', prompt: 'x' } as never)
  expect(w.calls).toEqual(['CronCreate'])
})

// ---------------------------------------------------------------- the pane

const PANE = {
  plugin: 'orchestrator',
  component: 'Pane',
  requestId: 'orchestrator',
  props: {
    title: 'Orchestrator',
    isFocused: false,
    bodyColumns: 60,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 },
    view: {},
  },
} as const

test('the pane shows the status in words and its buttons act, on every surface', async ($, on) => {
  const { w } = await startOn($, on)
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /Normal · Auto/ }))?.text).toBe('Normal · Auto')
    // Auto names the mode it runs, in a row and on that mode's button.
    expect(await ui.find({ type: 'Text', text: 'Normal · chosen by Auto' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: 'Normal · now' })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /Slow · now/ })).toBe(undefined)
    expect(await ui.find({ type: 'Text', text: /yes · ok/ })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /24 % used · reset 16:10 Berlin/ })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /7 % used · stop at 90 %/ })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /0 working of 3 lanes/ })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /5 at once/ })).toBeDefined()
    await ui.unmount()
  }
  // A failed tick: the values are marked as older, the error shows; a good tick clears it.
  w.exitCode = 1
  await w.clock.advance(MIN)
  let ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /yes · ok · from 1 min ago/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /under 1 min ago, failed · from 1 min ago/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /pace.py exit 1/ })).toBeDefined()
  await ui.unmount()
  w.exitCode = 0
  await w.clock.advance(MIN)
  ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /pace.py exit 1/ })).toBe(undefined)
  expect(await ui.find({ type: 'Text', text: /from .* ago/ })).toBe(undefined)
  await ui.press({ key: 'hold' })
  expect(stdinOf(w.runs[w.runs.length - 1]).pin_mode).toBe(null)
  expect(await ui.find({ type: 'Text', text: /manual, nothing new starts/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'Release hold' })).toBeDefined()
  await ui.press({ key: 'mode-SLOW' })
  expect(stdinOf(w.runs[w.runs.length - 1]).pin_mode).toBe('SLOW')
  // A pinned mode is lit as the choice; no button says "now".
  expect(await ui.find({ type: 'Text', text: /· now/ })).toBe(undefined)
  await ui.press({ key: 'off' })
  expect(await ui.find({ type: 'Text', text: /Clock off in this session/ })).toBeDefined()
  await ui.unmount()
})

test('the pane in a fork that brought the config back shows only that the clock is off', async ($, on) => {
  const w = world(on)
  seedConfig(on, config({ sessionId: 'PARENT' }))
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /Clock off in this session/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'Hold' })).toBe(undefined)
  await ui.unmount()
  await w.clock.advance(3 * MIN)
  expect(w.runs).toEqual([])
})

// ---------------------------------------------------------------- #1193: plan profiles

const ultraLine = (mode: string, ahead: string, release = 'yes', reason = 'ok') =>
  `ORCH-STATUS mode=${mode} ahead=${ahead} today=25/89.1 day_end=23:00Z release=${release} reason=${reason} lanes=0/5 heavy=yes week=25/97 agents=8 profile=ultra`
const ultraPace = (over: Partial<Pace> = {}): Pace =>
  pace({
    mode: 'ULTRA',
    ahead: -53.2,
    profile: 'ultra',
    cap: 89.06,
    day_end: '2026-12-11T23:00:00+00:00',
    unpin: false,
    record_error: null,
    line: ultraLine('ULTRA', '-53.2'),
    ...over,
  })
const WEEK_ONLY = JSON.stringify({
  plan: {
    status: 'ok',
    plan: 'Ultra',
    windows: [{ label: 'Weekly · all models', percentUsed: 25, resetsAt: '2026-12-13T20:00:00.192Z' }],
  },
})

test('item 12: an assumed 5-hour reset stays until it passes or a real one appears', () => {
  const first = parseUsage(WEEK_ONLY, T0) as never as Parameters<typeof parseUsage>[2] & object
  expect(first).toMatchObject({ resetsAt: '2026-12-10T17:00:00.000Z', assumedReset: true, fiveListed: false })
  const reading = { ...(first as object), readingAt: T0 } as never
  expect(parseUsage(WEEK_ONLY, T0 + 7 * MIN, reading)).toMatchObject({ resetsAt: '2026-12-10T17:00:00.000Z' })
  // Past the assumed reset: a new one from now.
  expect(parseUsage(WEEK_ONLY, T0 + 301 * MIN, reading)).toMatchObject({ resetsAt: '2026-12-10T22:01:00.000Z' })
  // A real window replaces it.
  expect(parseUsage(USAGE, T0 + MIN, reading)).toMatchObject({ resetsAt: '2026-12-10T15:10:00.191Z', assumedReset: false })
  // A reading kept from an older mod has no flag: a fresh assumption, as before.
  const old = { used5h: 0, resetsAt: '2026-12-10T16:00:00.000Z', weekPct: 7, readingAt: T0 }
  expect(parseUsage(WEEK_ONLY, T0 + MIN, old)).toMatchObject({ resetsAt: '2026-12-10T17:01:00.000Z' })
})

test('item 12: minute ticks in a fresh window send pace.py the same reset', async ($, on) => {
  const w = world(on)
  w.usage = WEEK_ONLY
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.command.run(typed(`on ${REPO}`))
  await w.clock.advance(5 * MIN)
  const resets = new Set(w.runs.map(r => stdinOf(r).resets_at))
  expect([...resets]).toEqual(['2026-12-10T17:00:00.000Z'])
  expect(stdinOf(w.runs[0]).five_listed).toBe(false)
})

test('a usage read that fails ("plan usage is unavailable") stays soft: the last reading ticks on', async ($, on) => {
  const { w } = await startOn($, on)
  w.usage = JSON.stringify({ plan: { status: 'unavailable' } })
  await w.clock.advance(MIN)
  expect(w.runs.length).toBe(2)
  expect(stdinOf(w.runs[1]).week_pct).toBe(7)
  expect(w.notices.filter(n => n.key === 'ticks-failed').length).toBe(0)
  const status = JSON.parse(String((await $.tool.call({ tool: 'mcp__orchestrator__status' })).result))
  expect(status.errors.map((e: { text: string }) => e.text)).toEqual(['plan usage is unavailable'])
})

test('parsePace reads the profile keys; a pace.py from before #1193 counts as the max profile', () => {
  expect(parsePace(JSON.stringify(ultraPace()))).toMatchObject({ profile: 'ultra', cap: 89.06, unpin: false })
  const { profile, cap, day_end, unpin, record_error, ...old } = pace()
  expect(parsePace(JSON.stringify(old))).toMatchObject({ profile: 'max', cap: null, day_end: null, unpin: false })
  expect(parsePace(JSON.stringify(pace({ mode: 'ULTRA' })))).toMatchObject({ mode: 'ULTRA' })
})

test('a pinned fast mode that ended is cleared and the head is told once', async ($, on) => {
  const { w } = await startOn($, on)
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(1)
  await $.command.run(typed('pin ultra'))
  expect(stdinOf(w.runs[w.runs.length - 1]).pin_mode).toBe('ULTRA')
  w.pace = ultraPace({ mode: 'TURBO', ahead: -9.5, unpin: true, line: ultraLine('TURBO', '-9.5') })
  await w.clock.advance(3 * MIN)
  const told = w.submits.filter(s => String(s.text).includes(unpinNote('ULTRA')))
  expect(told.length).toBe(1)
  expect(String(told[0]?.text)).toBe(wakeText(ultraLine('TURBO', '-9.5'), unpinNote('ULTRA')))
  expect(stdinOf(w.runs[w.runs.length - 1]).pin_mode).toBe(null)
  expect((await $.command.run(typed('status'))).text).not.toContain('mode pinned')
})

test('ultra profile: Turbo and Ultra wake again after a 2-point move; Normal does not', async ($, on) => {
  const { w } = await startOn($, on)
  w.pace = ultraPace()
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(1)
  w.pace = ultraPace({ ahead: -51.5 })
  await w.clock.advance(4 * MIN)
  expect(w.submits.length).toBe(1)
  w.pace = ultraPace({ ahead: -51.2, line: ultraLine('ULTRA', '-51.2') })
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(2)
  // Normal in the ultra profile: moves alone wake nobody.
  w.pace = ultraPace({ mode: 'NORMAL', ahead: 0, line: ultraLine('NORMAL', '+0.0') })
  await w.clock.advance(4 * MIN)
  const n = w.submits.length
  w.pace = ultraPace({ mode: 'NORMAL', ahead: 2.5, line: ultraLine('NORMAL', '+2.5') })
  await w.clock.advance(4 * MIN)
  expect(w.submits.length).toBe(n)
})

test('ultra profile: a heartbeat every 50 quiet minutes with no lane working, holds included', async ($, on) => {
  const { w } = await startOn($, on)
  w.pace = ultraPace({ hold: 'budget', release: false, reason: 'hold budget', line: ultraLine('ULTRA', '-53.2', 'no', 'hold-budget') })
  await w.clock.advance(MIN)
  const n = w.submits.length
  await w.clock.advance(49 * MIN)
  expect(w.submits.length).toBe(n)
  await w.clock.advance(MIN)
  expect(w.submits.length).toBe(n + 1)
  expect(w.notices.filter(x => x.key === 'budget').length).toBe(1)
})

test('decideWake: the ultra heartbeat beats without working lanes', () => {
  const woke = { lastAt: T0, line: null, pending: false, count: 1 }
  expect(decideWake(woke, false, 0, T0 + HEARTBEAT_MS, true)).toEqual({ wake: true, pending: false })
  expect(decideWake(woke, false, 0, T0 + HEARTBEAT_MS - 1, true)).toEqual({ wake: false, pending: false })
})

test('guard: the budget hold or the weekly stop denies new sessions even in the person\'s turn', async ($, on) => {
  expect(sessionBlock(null)).toBe(null)
  expect(sessionBlock(parsePace(JSON.stringify(ultraPace({ hold: 'budget' }))) as never)).toContain('share')
  expect(sessionBlock(parsePace(JSON.stringify(pace({ week_stopped: true }))) as never)).toContain('weekly stop')
  expect(sessionBlock(parsePace(JSON.stringify(pace({ hold: 'wall' }))) as never)).toBe(null)
  const blocked = guardVerdict('mcp__ccd_session__start_session', true, 'composer', 'the weekly stop is on')
  expect(blocked).toContain('/orch off')
  expect(guardVerdict('CronCreate', true, 'composer', 'the weekly stop is on')).toBe(null)
  expect(guardVerdict('mcp__ccd_session__start_session', false, null, 'the weekly stop is on')).toBe(null)

  const { w } = await startOn($, on)
  w.pace = ultraPace({ hold: 'budget', release: false, reason: 'hold budget' })
  await w.clock.advance(MIN)
  await $.prompt.submit({ text: 'please', origin: { kind: 'composer' } } as never)
  const denied = await $.tool.call({ tool: 'mcp__ccd_session__start_session', prompt: 'x' } as never)
  expect(denied.deny ?? denied.text).toContain("today's share")
  await $.tool.call({ tool: 'CronCreate', cron: '0 * * * *', prompt: 'x' } as never)
  expect(w.calls.includes('CronCreate')).toBe(true)
  expect(w.calls.includes('mcp__ccd_session__start_session')).toBe(false)
})

test('/orch profile pins a profile; plan hands it back; a record error shows as an error', async ($, on) => {
  const { w } = await startOn($, on)
  await $.command.run(typed('profile max'))
  expect(stdinOf(w.runs[w.runs.length - 1]).profile).toBe('max')
  expect((await $.command.run(typed('status'))).text).toContain('profile max pinned')
  await $.command.run(typed('profile plan'))
  expect(stdinOf(w.runs[w.runs.length - 1]).profile).toBe(null)
  expect((await $.command.run(typed('profile pro'))).text).toContain('ultra or max')
  w.pace = pace({ record_error: 'burn log: denied' })
  await w.clock.advance(MIN)
  const status = JSON.parse(String((await $.tool.call({ tool: 'mcp__orchestrator__status' })).result))
  expect(status.errors.map((e: { text: string }) => e.text)).toContain('record: burn log: denied')
})

test('the pane in the ultra profile shows today against the cap and hides an unlisted 5-hour window', async ($, on) => {
  const w = world(on)
  w.usage = WEEK_ONLY
  w.pace = ultraPace()
  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.command.run(typed(`on ${REPO}`))
  await w.clock.settle()
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /25 % of cap 89.1 % · ahead -53.2 · Ultra · next day 00:00 Berlin/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /% used · reset/ })).toBe(undefined)
  expect(await ui.find({ type: 'Text', text: /profile ultra \(by plan\)/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: 'Ultra · now' })).toBeDefined()
  await ui.unmount()
})

test('a pin Maxi changes while an unpinning tick runs stays', async ($, on) => {
  const { w } = await startOn($, on)
  await $.command.run(typed('pin ultra'))
  w.pace = ultraPace({ mode: 'TURBO', ahead: -9.5, unpin: true, line: ultraLine('TURBO', '-9.5') })
  let open: () => void = () => {}
  w.gate = new Promise<void>(resolve => {
    open = resolve
  })
  await w.clock.advance(MIN)
  await $.command.run(typed('pin slow'))
  w.gate = null
  open()
  await w.clock.settle()
  expect((await $.command.run(typed('status'))).text).toContain('mode pinned')
  w.pace = pace({ mode: 'SLOW', line: line('SLOW', 'yes', 'ok') })
  await w.clock.advance(MIN)
  expect(stdinOf(w.runs[w.runs.length - 1]).pin_mode).toBe('SLOW')
})
