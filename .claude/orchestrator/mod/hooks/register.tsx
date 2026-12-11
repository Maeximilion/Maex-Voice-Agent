// orchestrator: the local clock of the Orchestrator (successor of the chain command).
// The hosted coordinator cannot read plan usage, so this mod does, in the one
// session where `/orch on <repo-path>` ran: every minute it reads usage, runs the
// tested pacing core scripts/orch/pace.py, draws a pane and wakes its own session
// with the ORCH-STATUS line when something changed. Every other session: silent.
//
// Pane: structure and UX rules from ui-ux-pro-max (state in words beside every
// colour, never colour alone; buttons named by their action; status rows apart
// from action buttons). Palette: the repository brand (api/gui/static/app.css).
import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type {
  OrchestratorConfig,
  OrchestratorFlags,
  OrchestratorKey,
  OrchestratorMode,
  OrchestratorPace,
  OrchestratorProfile,
  OrchestratorReading,
  OrchestratorReport,
  OrchestratorTick,
  OrchestratorWake,
} from '../types'

const PANE = 'orchestrator'
const REPORT_TOOL = 'mcp__orchestrator__report'
const STATUS_TOOL = 'mcp__orchestrator__status'
const USAGE_TOOL = 'mcp__ccd_session_mgmt__get_usage'

export const TICK_MS = 60_000
export const WAKE_GAP_MS = 3 * 60_000
export const HEARTBEAT_MS = 50 * 60_000
// A wake whose submit has not settled after this long no longer blocks the next one.
export const WAKE_STUCK_MS = 10 * 60_000
export const WINDOW_MS = 300 * 60_000
export const PACE_TIMEOUT_MS = 20_000
export const DEFAULT_STOP = 90
export const DEFAULT_ROUTE = 'claude-opus-5-5 high'
// S2: the only program this mod runs.
export const INTERPRETER: readonly string[] = ['py', '-3.14']
// S1: the only tools this mod calls, each after $.tool.check said allow.
export const SAFE_TOOLS: ReadonlySet<string> = new Set([
  'mcp__ccd_session_mgmt__get_usage',
  'mcp__ccd_session_mgmt__list_sessions',
  'mcp__ccd_session_mgmt__get_session',
])
// S5: denied in the active session unless the main turn began with the person's prompt.
export const GUARDED_TOOLS: ReadonlySet<string> = new Set([
  'mcp__ccd_session__start_session',
  'mcp__ccd_session_mgmt__unarchive_session',
  'mcp__ccd_session__hand_off_to_session',
  'mcp__ccd_session__move_to_cloud',
  'CronCreate',
  'RemoteTrigger',
  'mcp__scheduled-tasks__create_scheduled_task',
  'mcp__scheduled-tasks__run_scheduled_task',
  'mcp__scheduled-tasks__update_scheduled_task',
])
// #1193: denied in any turn while the day's budget or the weekly stop holds the round.
export const SESSION_TOOLS: ReadonlySet<string> = new Set([
  'mcp__ccd_session__start_session',
  'mcp__ccd_session_mgmt__unarchive_session',
  'mcp__ccd_session__hand_off_to_session',
  'mcp__ccd_session__move_to_cloud',
])
export const PERSON_ORIGINS: ReadonlySet<string> = new Set(['composer', 'bridge'])
export const MODES: readonly OrchestratorMode[] = ['SUPER_SLOW', 'SLOW', 'NORMAL', 'TURBO', 'ULTRA']
export const PROFILES: readonly OrchestratorProfile[] = ['ultra', 'max']
// Ultra profile: Turbo and Ultra wake the head again once ahead moved this far since the last wake.
export const AHEAD_STEP = 2
export const FORWARD =
  'Act on this line as .claude/commands/orchestrator.md sections 2 and 4 say, then end your turn.'

// Maex Voice Agent brand (api/gui/static/app.css).
const BG = '#0D0819'
const SURFACE = '#17102B'
const TEXT = '#F1ECFF'
const MUTED = '#A89CCB'
const ACCENT = '#E8FF2E'
const WARN = '#C7AEFF'
const VIOLET = '#7B2FFF'
const DANGER = '#FF5277'

const DEFAULT_CONFIG: OrchestratorConfig = {
  active: false,
  sessionId: null,
  repo: null,
  hold: false,
  pin: null,
  weeklyStop: DEFAULT_STOP,
}
const EMPTY_TICK: OrchestratorTick = {
  pace: null,
  at: null,
  paceAt: null,
  reading: null,
  failures: 0,
  errors: [],
  key: null,
}
const EMPTY_WAKE: OrchestratorWake = { lastAt: null, line: null, pending: false, count: 0, ahead: null, note: null }

const CONFIG_REF = { plugin: 'orchestrator', key: 'config' } as const
const REPORT_REF = { plugin: 'orchestrator', key: 'report' } as const
const configAtom = atom(CONFIG_REF, DEFAULT_CONFIG, { shape: 'config-1' })
const reportAtom = atom(REPORT_REF, null as OrchestratorReport | null, {
  shape: 'report-1',
})
const tickAtom = atom({ plugin: 'orchestrator', key: 'tick' } as const, EMPTY_TICK, { shape: 'tick-2' })
const wakeAtom = atom({ plugin: 'orchestrator', key: 'wake' } as const, EMPTY_WAKE, { shape: 'wake-1' })
const flagsAtom = atom({ plugin: 'orchestrator', key: 'flags' } as const, { skipped: [], notified: [] } as OrchestratorFlags, {
  shape: 'flags-1',
})
const originAtom = atom({ plugin: 'orchestrator', key: 'origin' } as const, null as string | null)

// Settings and the last report stay with the conversation: a resume or an app restart brings them back.
async function keepConfig($: EngineInterface, change: (c: OrchestratorConfig) => OrchestratorConfig) {
  const value = change(await read($, configAtom))
  await $.state.set(CONFIG_REF, { shape: 'config-1', value }, { lasts: 'transcript' })
}

const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v)
const finite = (v: unknown): number | undefined => (typeof v === 'number' && Number.isFinite(v) ? v : undefined)
const message = (err: unknown) => (err instanceof Error ? err.message : String(err))
const oneLine = (v: unknown) => String(v ?? '').replace(/\s+/g, ' ').trim().slice(0, 300)
const iso = (ms: number) => new Date(ms).toISOString()

// ---------------------------------------------------------------- pure parts

const MODE_WORDS: Record<OrchestratorMode, string> = {
  SUPER_SLOW: 'Super slow',
  SLOW: 'Slow',
  NORMAL: 'Normal',
  TURBO: 'Turbo',
  ULTRA: 'Ultra',
}

// A checkout path as /orch on takes it: absolute, forward slashes, no trailing slash.
export function normRepo(raw: string): string | null {
  const path = raw.trim().replace(/^["']|["']$/g, '').replace(/\\/g, '/').replace(/\/+$/, '')
  if (!/^([A-Za-z]:\/|\/)/.test(path) || /[\r\n\0]/.test(path) || path.split('/').includes('..')) return null
  return path
}

// S2: the argument vector of the one program this mod runs.
export const paceArgv = (repo: string): string[] => [...INTERPRETER, `${repo}/scripts/orch/pace.py`, 'tick']

// The config comes back from the transcript, which anyone who can edit the file can change:
// checked on every read, and an invalid one counts as the clock off.
export function isValidConfig(c: OrchestratorConfig): boolean {
  return (
    isRecord(c) &&
    typeof c.active === 'boolean' &&
    (c.sessionId === null || typeof c.sessionId === 'string') &&
    (c.repo === null || (typeof c.repo === 'string' && normRepo(c.repo) === c.repo)) &&
    typeof c.hold === 'boolean' &&
    (c.pin === null || MODES.includes(c.pin)) &&
    (c.profile === undefined || c.profile === null || PROFILES.includes(c.profile)) &&
    finite(c.weeklyStop) !== undefined &&
    c.weeklyStop >= 1 &&
    c.weeklyStop <= 100
  )
}

// What get_usage answered, as text (the tool's own reply) or already parsed. prev is the last
// reading: its assumed 5-hour reset is kept, so the line does not move every minute (#1193 item 12).
export function parseUsage(
  raw: unknown,
  now: number,
  prev: OrchestratorReading | null = null,
): Omit<OrchestratorReading, 'readingAt'> | string {
  let data = raw
  if (isRecord(data) && Array.isArray(data.content)) {
    const block = data.content.find(b => isRecord(b) && b.type === 'text')
    data = isRecord(block) ? block.text : undefined
  }
  if (typeof data === 'string') {
    try {
      data = JSON.parse(data)
    } catch {
      return 'usage answer is not JSON'
    }
  }
  const plan = isRecord(data) && isRecord(data.plan) ? data.plan : null
  if (plan === null) return 'usage answer has no plan'
  if (plan.status !== 'ok') return `plan usage is ${oneLine(plan.status)}`
  const windows = Array.isArray(plan.windows) ? plan.windows.filter(isRecord) : []
  const week = windows.find(w => /weekly/i.test(String(w.label)) && /all models/i.test(String(w.label)))
  if (week === undefined) return 'usage lacks the weekly all-models window'
  // get_usage leaves the 5-hour window out until the first request of a new one: unused, so fresh from now.
  // now + 300 minutes is the latest end such a window can have, so pace.py never sees time it lacks.
  const listed = windows.find(w => /5-hour/i.test(String(w.label)))
  const five: Record<string, unknown> = listed ?? { percentUsed: 0 }
  const used5h = finite(five.percentUsed)
  const weekPct = finite(week.percentUsed)
  let resetsAt = typeof five.resetsAt === 'string' && Number.isFinite(Date.parse(five.resetsAt)) ? five.resetsAt : null
  const isAssumed = resetsAt === null && used5h === 0
  // A window nobody has used yet may come without a reset: it counts as a fresh one from the first
  // tick that saw it so, and that assumed reset stays until it passes or a real one appears.
  if (isAssumed)
    resetsAt =
      prev?.assumedReset === true && Date.parse(prev.resetsAt) > now ? prev.resetsAt : iso(now + WINDOW_MS)
  if (used5h === undefined || weekPct === undefined || resetsAt === null) return 'usage window values are missing'
  const weekReset = typeof week.resetsAt === 'string' && Number.isFinite(Date.parse(week.resetsAt)) ? week.resetsAt : null
  return {
    used5h,
    resetsAt,
    weekPct,
    plan: planNameOf(plan),
    weekResetsAt: weekReset,
    fiveListed: listed !== undefined,
    assumedReset: isAssumed,
  }
}

// get_usage names the plan in plan.plan ("Ultra"); one line of at most 40 characters, else none.
function planNameOf(plan: Record<string, unknown>): string | null {
  const name = plan.plan
  return typeof name === 'string' && name.trim() && name.length <= 40 && !/[\r\n]/.test(name) ? name.trim() : null
}

// The one JSON object pace.py tick reads on stdin.
export function buildTick(
  config: OrchestratorConfig,
  report: OrchestratorReport | null,
  prev: OrchestratorPace | null,
  reading: OrchestratorReading,
  now: number,
): Record<string, unknown> {
  return {
    used_5h: reading.used5h,
    resets_at: reading.resetsAt,
    week_pct: reading.weekPct,
    weekly_stop: config.weeklyStop,
    reserved: report?.reserved ?? 0,
    prev_mode: prev?.mode ?? 'NORMAL',
    prev_week_stopped: prev?.week_stopped ?? false,
    last_release: report?.last_release ?? null,
    reading_at: iso(reading.readingAt),
    working_opus: report?.working_opus ?? 0,
    working_sonnet: report?.working_sonnet ?? 0,
    ship_working: report?.ship_working ?? true,
    next_item_route: report?.next_item_route ?? DEFAULT_ROUTE,
    next_item_trigger: report?.next_item_trigger ?? false,
    now: iso(now),
    pin_mode: config.pin,
    plan: reading.plan ?? null,
    profile: config.profile ?? null,
    week_resets_at: reading.weekResetsAt ?? null,
    five_listed: reading.fiveListed ?? true,
    heavy_granted: report?.heavy_granted ?? false,
    record: true,
  }
}

export function parsePace(stdout: string): OrchestratorPace | string {
  let out: unknown
  try {
    out = JSON.parse(stdout)
  } catch {
    return 'pace.py printed no JSON'
  }
  if (
    !isRecord(out) ||
    !MODES.includes(out.mode as OrchestratorMode) ||
    typeof out.release !== 'boolean' ||
    typeof out.reason !== 'string' ||
    typeof out.heavy_ok !== 'boolean' ||
    typeof out.week_stopped !== 'boolean' ||
    typeof out.line !== 'string' ||
    !out.line.startsWith('ORCH-STATUS ') ||
    /[\r\n]/.test(out.line)
  )
    return 'pace.py printed an unexpected object'
  return {
    mode: out.mode as OrchestratorMode,
    ahead: finite(out.ahead) ?? 0,
    used: finite(out.used) ?? 0,
    mtr: finite(out.mtr) ?? 0,
    wall: finite(out.wall) ?? 0,
    hold: typeof out.hold === 'string' ? out.hold : null,
    release: out.release,
    reason: out.reason,
    heavy_ok: out.heavy_ok,
    week_free: finite(out.week_free) ?? 0,
    week_stopped: out.week_stopped,
    agents: finite(out.agents) ?? null,
    // A pace.py from before #1193 prints none of these: today's pacing, the max profile.
    profile: out.profile === 'ultra' ? 'ultra' : 'max',
    cap: finite(out.cap) ?? null,
    day_end: typeof out.day_end === 'string' ? out.day_end : null,
    unpin: out.unpin === true,
    record_error: typeof out.record_error === 'string' ? oneLine(out.record_error) : null,
    line: out.line,
  }
}

// A manual hold forces release=no with reason "hold manual", in the line too.
export function applyHold(pace: OrchestratorPace, isHeld: boolean): OrchestratorPace {
  if (!isHeld) return pace
  return {
    ...pace,
    release: false,
    reason: 'hold manual',
    line: pace.line.replace(/ release=\S+ reason=\S+/, ' release=no reason=hold-manual'),
  }
}

export const wakeKey = (pace: OrchestratorPace, isHeld: boolean, weeklyStop: number): OrchestratorKey => ({
  mode: pace.mode,
  release: pace.release,
  hold: isHeld ? 'manual' : pace.hold,
  heavy: pace.heavy_ok,
  stop: `${weeklyStop}/${pace.week_stopped ? 'stopped' : 'open'}`,
})

// A change worth a wake: release yes -> no alone is not one (nothing new may start).
export function isChange(prev: OrchestratorKey | null, cur: OrchestratorKey): boolean {
  if (prev === null) return true
  return (
    prev.mode !== cur.mode ||
    (!prev.release && cur.release) ||
    prev.hold !== cur.hold ||
    prev.heavy !== cur.heavy ||
    prev.stop !== cur.stop
  )
}

// Ultra profile, Turbo or Ultra: ahead moved AHEAD_STEP points since the last wake.
export function isAheadMove(pace: OrchestratorPace, wake: OrchestratorWake): boolean {
  if (pace.profile !== 'ultra' || (pace.mode !== 'TURBO' && pace.mode !== 'ULTRA')) return false
  const last = wake.ahead ?? null
  return last !== null && Math.abs(pace.ahead - last) >= AHEAD_STEP
}

// At most one wake per 3 minutes, the latest change winning; a heartbeat after 50 quiet minutes
// while threads work, or (isAlwaysBeat, the ultra profile) whenever the clock is on, holds included.
export function decideWake(
  wake: OrchestratorWake,
  changed: boolean,
  working: number,
  now: number,
  isAlwaysBeat = false,
): { wake: boolean; pending: boolean } {
  const isDue = changed || wake.pending
  const isFree = wake.lastAt === null || now - wake.lastAt >= WAKE_GAP_MS
  if (isDue) return isFree ? { wake: true, pending: false } : { wake: false, pending: true }
  if ((working > 0 || isAlwaysBeat) && wake.lastAt !== null && now - wake.lastAt >= HEARTBEAT_MS)
    return { wake: true, pending: false }
  return { wake: false, pending: false }
}

export const wakeText = (line: string, note: string | null = null) => `${line}\n${note ? `${note}\n` : ''}${FORWARD}`

export const unpinNote = (mode: OrchestratorMode) =>
  `${MODE_WORDS[mode]} over: the pin is cleared and Auto runs; tell the extra lanes "fast mode over".`

// The coordinator's report, checked field by field; a string is the error.
export function toReport(input: Record<string, unknown>, at: number): OrchestratorReport | string {
  const count = (key: string) => {
    const v = input[key]
    return typeof v === 'number' && Number.isInteger(v) && v >= 0 && v <= 50 ? v : undefined
  }
  const opus = count('working_opus')
  const sonnet = count('working_sonnet')
  if (opus === undefined || sonnet === undefined) return 'working_opus and working_sonnet must be whole numbers from 0 to 50.'
  const last = input.last_release
  if (
    last !== null &&
    (typeof last !== 'string' || !/(Z|[+-]\d\d:\d\d)$/.test(last) || !Number.isFinite(Date.parse(last)))
  )
    return 'last_release must be null or an ISO time with a timezone.'
  const route = input.next_item_route
  if (typeof route !== 'string' || !route.trim() || route.length > 100 || /[\r\n]/.test(route))
    return 'next_item_route must be one line of 1 to 100 characters, such as "claude-opus-5-5 high".'
  if (typeof input.next_item_trigger !== 'boolean') return 'next_item_trigger must be true or false.'
  const reserved = finite(input.reserved)
  if (reserved === undefined || reserved < 0 || reserved > 100) return 'reserved must be week points from 0 to 100.'
  const ship = input.ship_working ?? true
  const heavy = input.heavy_granted ?? false
  if (typeof ship !== 'boolean' || typeof heavy !== 'boolean')
    return 'ship_working and heavy_granted must be true or false when given.'
  return {
    working_opus: opus,
    working_sonnet: sonnet,
    last_release: last,
    next_item_route: route.trim(),
    next_item_trigger: input.next_item_trigger,
    reserved,
    ship_working: ship,
    heavy_granted: heavy,
    at,
  }
}

// What holds the round against new sessions (#1193): the day's budget or the weekly stop.
export function sessionBlock(pace: OrchestratorPace | null): string | null {
  if (pace === null) return null
  if (pace.hold === 'budget') return "today's share of the weekly limit is used (until the next day)"
  if (pace.week_stopped) return 'the weekly stop is on (/orch stop <n> moves it)'
  return null
}

// S5: null lets the call pass, a string denies it.
export function guardVerdict(
  tool: string,
  isActive: boolean,
  origin: string | null,
  block: string | null = null,
): string | null {
  if (!GUARDED_TOOLS.has(tool) || !isActive) return null
  if (block !== null && SESSION_TOOLS.has(tool))
    return `orchestrator: ${tool} is held because ${block}; /orch off lifts the guard.`
  if (origin !== null && PERSON_ORIGINS.has(origin)) return null
  return `orchestrator: ${tool} runs only in a turn the person started here (this turn began from ${origin ?? 'an unknown origin'}).`
}

export function parseMode(raw: string): OrchestratorMode | null {
  const mode = raw.trim().toUpperCase().replace(/[- ]/g, '_')
  return MODES.includes(mode as OrchestratorMode) ? (mode as OrchestratorMode) : null
}

export function berlinTime(ms: number): string {
  try {
    return new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Europe/Berlin',
      hour: '2-digit',
      minute: '2-digit',
    }).format(ms)
  } catch {
    // shortcut: no time zone data in this environment, so UTC; add an offset table if it ever shows.
    return `${iso(ms).slice(11, 16)} UTC`
  }
}

export function ago(then: number | null, now: number): string {
  if (then === null) return 'never'
  const min = Math.floor(Math.max(0, now - then) / 60_000)
  if (min < 1) return 'under 1 min ago'
  return min < 60 ? `${min} min ago` : `${Math.floor(min / 60)} h ${min % 60} min ago`
}

const lanesOf = (line: string) => /\blanes=(\d+)\/(\d+)/.exec(line)
const signed = (n: number) => `${n > 0 ? '+' : ''}${n.toFixed(1)}`
const HOLD_WORDS: Record<string, string> = {
  wall: 'by the wall',
  budget: "by the day's budget, until the next day",
  stale: 'stale reading',
}

// ---------------------------------------------------------------- S1: the one call helper

export type SafeCall = { ok: true; payload: unknown } | { ok: false; isSkipped: boolean; reason: string }

// Every $.tool.call of this mod goes through here: allowlisted, checked first, called only on allow.
export async function safeCall($: EngineInterface, tool: string, input: Record<string, unknown>): Promise<SafeCall> {
  if (!SAFE_TOOLS.has(tool)) return { ok: false, isSkipped: true, reason: `${tool} is not on the allowlist` }
  const verdict = await $.tool.check({ tool, input })
  if (verdict.decision !== 'allow')
    return { ok: false, isSkipped: true, reason: `${tool} skipped: the permission check said ${verdict.decision}` }
  const ran = await $.tool.call({ tool, ...input } as never)
  if (ran.deny !== undefined) return { ok: false, isSkipped: false, reason: `${tool} denied: ${oneLine(ran.deny)}` }
  if (ran.isError) return { ok: false, isSkipped: false, reason: `${tool} failed: ${oneLine(ran.text)}` }
  return { ok: true, payload: ran.text ?? ran.result }
}

// ---------------------------------------------------------------- the clock

// Module values: a hot reload drops them, and with them the old timer (`every` stops at a reload).
let timer: { cancel: () => void } | null = null
let isTicking = false
// A command, tool call or press that changed the config while a tick ran: one more tick follows it.
let isTickAgain = false
// When the wake in flight was submitted; null while none is.
let wakeSentAt: number | null = null

async function isActiveHere($: EngineInterface): Promise<boolean> {
  const config = await read($, configAtom)
  return (
    isValidConfig(config) && config.active && config.sessionId !== null && config.sessionId === (await $.session.id())
  )
}

function startClock($: EngineInterface) {
  if (timer !== null) return
  timer = $.clock.every(TICK_MS, () => {
    void tick($, true)
  })
}

function stopClock() {
  timer?.cancel()
  timer = null
}

async function ensureClock($: EngineInterface) {
  if (timer === null && (await isActiveHere($))) startClock($)
}

const openPane = ($: EngineInterface) => $.ui.open({ id: PANE, title: 'Orchestrator', backgroundColor: BG })

async function noteSkip($: EngineInterface, tool: string, isSkipped: boolean) {
  await update($, flagsAtom, f => {
    const skipped = isSkipped ? [...new Set([...f.skipped, tool])] : f.skipped.filter(t => t !== tool)
    return { ...f, skipped }
  })
}

// One notification per kind until its condition clears.
async function syncNotices($: EngineInterface, wanted: Record<string, string | null>) {
  const flags = await read($, flagsAtom)
  const notified = new Set(flags.notified)
  for (const [kind, text] of Object.entries(wanted)) {
    if (text === null) {
      notified.delete(kind)
    } else if (!notified.has(kind)) {
      notified.add(kind)
      try {
        await $.ui.notify(text, { title: 'Orchestrator', key: kind })
      } catch {
        // A notification that cannot be raised is no tick failure.
      }
    }
  }
  await update($, flagsAtom, f => ({ ...f, notified: [...notified] }))
}

const isWakeBusy = (now: number) => wakeSentAt !== null && now - wakeSentAt < WAKE_STUCK_MS

// Only the minute timer calls this. A submit that fails or is dropped puts the wake back
// as pending with its old time, so the next tick delivers it.
function submitWake($: EngineInterface, line: string, note: string | null, prevWake: OrchestratorWake, now: number) {
  wakeSentAt = now
  const putBack = async (why: string) => {
    await update($, wakeAtom, w => ({
      ...w,
      lastAt: prevWake.lastAt,
      ahead: prevWake.ahead ?? null,
      note: w.note ?? note,
      pending: true,
    }))
    await update($, tickAtom, t => ({ ...t, errors: [...t.errors, { at: now, text: `wake failed: ${why}` }].slice(-5) }))
  }
  // S3: text only; never asUser, consent or any other attestation.
  void $.prompt
    .submit({ text: wakeText(line, note) })
    .then(
      r => (r.drop === undefined ? undefined : putBack(`dropped: ${oneLine(r.drop)}`)),
      err => putBack(message(err)),
    )
    .catch(() => {})
    .finally(() => {
      if (wakeSentAt === now) wakeSentAt = null
    })
}

// A tick from a command, a tool call or a press never wakes: a submit made while that hook
// runs (a timer of its own firing in that time included) counts as the hook's own. It leaves
// the wake pending and the next minute tick delivers it. While a tick runs, one follows it.
async function tickSoon($: EngineInterface): Promise<OrchestratorPace | null> {
  if (isTicking) {
    isTickAgain = true
    return null
  }
  return tick($, false)
}

// One tick, single flight: null when skipped (one runs) or the clock is off here.
export async function tick($: EngineInterface, canWake: boolean): Promise<OrchestratorPace | null> {
  if (isTicking) return null
  isTicking = true
  let pace: OrchestratorPace | null = null
  try {
    pace = await tickOnce($, canWake)
  } catch (err) {
    await update($, tickAtom, t => ({
      ...t,
      failures: t.failures + 1,
      errors: [...t.errors, { at: Date.now(), text: `tick failed: ${message(err)}` }].slice(-5),
    }))
  } finally {
    isTicking = false
  }
  if (isTickAgain) {
    isTickAgain = false
    void tick($, false)
  }
  return pace
}

async function tickOnce($: EngineInterface, canWake: boolean): Promise<OrchestratorPace | null> {
  if (!(await isActiveHere($))) return null
  const config = await read($, configAtom)
  if (config.repo === null) return null
  const now = await $.clock.now()
  const prev = await read($, tickAtom)
  const report = await read($, reportAtom)
  const errors: string[] = []

  let reading = prev.reading
  const usage = await safeCall($, USAGE_TOOL, { session_id: 'self' })
  await noteSkip($, USAGE_TOOL, !usage.ok && usage.isSkipped)
  if (usage.ok) {
    const parsed = parseUsage(usage.payload, now, prev.reading)
    if (typeof parsed === 'string') errors.push(parsed)
    else reading = { ...parsed, readingAt: now }
  } else errors.push(usage.reason)

  // A failed read still ticks on the last reading, so pace.py's stale rules hold the round.
  let pace: OrchestratorPace | null = null
  if (reading === null) errors.push('no usage reading yet')
  else {
    try {
      const run = await $.process.run(paceArgv(config.repo), {
        cwd: config.repo,
        stdin: JSON.stringify(buildTick(config, report, prev.pace, reading, now)),
        timeoutMs: PACE_TIMEOUT_MS,
      })
      const parsed =
        run.exitCode === 0 ? parsePace(run.stdout) : `pace.py exit ${run.exitCode}: ${oneLine(run.stderr.split('\n')[0])}`
      if (typeof parsed === 'string') errors.push(parsed)
      else {
        pace = applyHold(parsed, config.hold)
        if (parsed.record_error !== null) errors.push(`record: ${parsed.record_error}`)
      }
    } catch (err) {
      errors.push(`pace.py did not run: ${message(err)}`)
    }
  }

  // A fast mode pinned in the ultra profile ended (pace.py already ran Auto): clear the pin, tell the head.
  let note: string | null = null
  // Only a fast pin ends by itself; a Slow or Super slow pin stays whatever pace.py says.
  if (pace?.unpin && (config.pin === 'TURBO' || config.pin === 'ULTRA')) {
    const ended = config.pin
    note = unpinNote(ended)
    // A pin Maxi changed while this tick ran is his newer word: it stays.
    await keepConfig($, c => (c.pin === ended ? { ...c, pin: null } : c))
  }

  const failures = errors.length > 0 ? prev.failures + 1 : 0
  const key = pace === null ? prev.key : wakeKey(pace, config.hold, config.weeklyStop)
  await update($, tickAtom, t => ({
    pace: pace ?? t.pace,
    at: now,
    paceAt: pace === null ? t.paceAt : now,
    reading,
    failures,
    // A good tick clears the list: the pane shows only what is going wrong now.
    errors: errors.length === 0 ? [] : [...t.errors, ...errors.map(text => ({ at: now, text }))].slice(-5),
    key,
  }))

  const flags = await read($, flagsAtom)
  await syncNotices($, {
    wall: pace?.hold === 'wall' ? 'Hold by the wall: the 5-hour window reached the wall, nothing new starts.' : null,
    budget:
      pace?.hold === 'budget' ? "Hold by the budget: today's share of the weekly limit is used, nothing new starts." : null,
    'weekly-stop': pace?.week_stopped ? `Weekly stop: the week is at its stop of ${config.weeklyStop}.` : null,
    'ticks-failed': failures >= 3 ? `Three ticks in a row failed: ${errors[0] ?? 'see the pane'}` : null,
    'skipped-call':
      flags.skipped.length > 0 ? `A tool call was skipped by the permission check: ${flags.skipped.join(', ')}.` : null,
  })

  if (pace !== null) {
    if (note !== null) await update($, wakeAtom, w => ({ ...w, note }))
    const wake = await read($, wakeAtom)
    const working = (report?.working_opus ?? 0) + (report?.working_sonnet ?? 0)
    const changed =
      isChange(prev.key, key ?? wakeKey(pace, config.hold, config.weeklyStop)) || note !== null || isAheadMove(pace, wake)
    const decision = decideWake(wake, changed, working, now, pace.profile === 'ultra')
    if (decision.wake && canWake && !isWakeBusy(now)) {
      const carried = wake.note ?? null
      await update($, wakeAtom, w => ({
        lastAt: now,
        line: pace.line,
        pending: false,
        count: w.count + 1,
        ahead: pace.ahead,
        note: null,
      }))
      submitWake($, pace.line, carried, wake, now)
    } else {
      const pending = decision.pending || decision.wake
      if (pending !== wake.pending) await update($, wakeAtom, w => ({ ...w, pending }))
    }
  }

  return pace
}

// ---------------------------------------------------------------- /orch

const USAGE =
  'Usage: /orch on <repo-path> | off | status | hold | release | pin <SUPER_SLOW|SLOW|NORMAL|TURBO|ULTRA> | auto | stop <n> | profile <ultra|max|plan>'

async function statusText($: EngineInterface): Promise<string> {
  const config = await read($, configAtom)
  const t = await read($, tickAtom)
  const now = await $.clock.now()
  if (!(await isActiveHere($))) return 'The clock is off in this session.'
  const failed = t.at !== t.paceAt ? `, the last tick ${ago(t.at, now)} failed` : ''
  return `${t.pace?.line ?? 'No ORCH-STATUS line yet.'} (from the tick ${ago(t.paceAt, now)}${failed}${config.pin ? ', mode pinned' : ''}${config.profile ? `, profile ${config.profile} pinned` : ''}${config.hold ? ', hold on' : ''})`
}

async function runCommand($: EngineInterface, args: string, originKind: string): Promise<string> {
  const trimmed = args.trim()
  const [word = 'status'] = trimmed.split(/\s+/)
  const sub = word.toLowerCase()
  const rest = trimmed.slice(word.length).trim()
  if (sub === 'status') return statusText($)
  // The model must not point the clock at another script or change its settings.
  if (!PERSON_ORIGINS.has(originKind)) return 'Only a command the person typed changes the clock.'

  if (sub === 'on') {
    const repo = normRepo(rest)
    if (repo === null) return 'Give the absolute path of the checkout: /orch on <repo-path>.'
    const sessionId = await $.session.id()
    await keepConfig($, c => ({ ...(isValidConfig(c) ? c : DEFAULT_CONFIG), active: true, sessionId, repo }))
    startClock($)
    void openPane($)
    const pace = await tickSoon($)
    return `Clock on for ${repo}. ${pace?.line ?? 'The first tick recorded an error; see the pane.'}`
  }
  if (!(await isActiveHere($))) return 'The clock is off in this session; /orch on <repo-path> starts it.'

  if (sub === 'off') {
    await keepConfig($, c => ({ ...c, active: false }))
    stopClock()
    await $.ui.close({ id: PANE })
    return 'Clock off.'
  }
  let change: ((c: OrchestratorConfig) => OrchestratorConfig) | null = null
  if (sub === 'hold') change = c => ({ ...c, hold: true })
  else if (sub === 'release') change = c => ({ ...c, hold: false })
  else if (sub === 'auto') change = c => ({ ...c, pin: null })
  else if (sub === 'pin') {
    const mode = parseMode(rest)
    if (mode === null) return `Pin one of ${MODES.join(', ')}.`
    change = c => ({ ...c, pin: mode })
  } else if (sub === 'stop') {
    const stop = Number(rest)
    if (!Number.isFinite(stop) || stop < 1 || stop > 100) return 'The weekly stop is a number from 1 to 100.'
    change = c => ({ ...c, weeklyStop: stop })
  } else if (sub === 'profile') {
    const name = rest.toLowerCase()
    // "plan" (or "auto") hands the choice back to get_usage's plan name.
    if (name === 'plan' || name === 'auto') change = c => ({ ...c, profile: null })
    else if (PROFILES.includes(name as OrchestratorProfile)) change = c => ({ ...c, profile: name as OrchestratorProfile })
    else return `Pin the profile ${PROFILES.join(' or ')}, or "plan" to follow the plan name.`
  }
  if (change === null) return USAGE
  await keepConfig($, change)
  await tickSoon($)
  return statusText($)
}

// ---------------------------------------------------------------- the pane

async function statusJson($: EngineInterface): Promise<Record<string, unknown>> {
  const [config, t, report, wake, flags] = await Promise.all([
    read($, configAtom),
    read($, tickAtom),
    read($, reportAtom),
    read($, wakeAtom),
    read($, flagsAtom),
  ])
  return {
    line: t.pace?.line ?? null,
    pace: t.pace,
    pinned: config.pin,
    profile: t.pace?.profile ?? null,
    profile_pinned: config.profile ?? null,
    hold: config.hold,
    weekly_stop: config.weeklyStop,
    repo: config.repo,
    last_tick: t.at === null ? null : iso(t.at),
    last_good_tick: t.paceAt === null ? null : iso(t.paceAt),
    reading: t.reading,
    report,
    last_wake: wake.lastAt === null ? null : iso(wake.lastAt),
    wake_pending: wake.pending,
    failures: t.failures,
    errors: t.errors.map(x => ({ at: iso(x.at), text: x.text })),
    skipped_calls: flags.skipped,
  }
}

// ---------------------------------------------------------------- hooks

const REPORT_SCHEMA = {
  type: 'object',
  required: ['working_opus', 'working_sonnet', 'last_release', 'next_item_route', 'next_item_trigger', 'reserved'],
  properties: {
    working_opus: { type: 'integer', minimum: 0, description: 'Build threads on Opus working now.' },
    working_sonnet: { type: 'integer', minimum: 0, description: 'Build threads on Sonnet working now.' },
    last_release: { type: ['string', 'null'], description: 'ISO time of the last brief released, or null.' },
    next_item_route: { type: 'string', description: 'Route of the next item, e.g. "claude-opus-5-5 high".' },
    next_item_trigger: { type: 'boolean', description: 'Whether the next item carries an xhigh trigger.' },
    reserved: { type: 'number', minimum: 0, description: 'Week points held for released trigger items.' },
    ship_working: { type: 'boolean', description: 'Whether the ship lane works now (default true).' },
    heavy_granted: { type: 'boolean', description: 'Whether a granted heavy step runs now (default false).' },
  },
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    // No timer of an earlier session; a tick or wake in flight keeps its flag (a rerun on this copy).
    stopClock()
    await $.command.register({
      name: 'orch',
      description:
        'Orchestrator clock of this session: on <repo-path>, off, status, hold, release, pin <mode>, auto, stop <n>, profile <ultra|max|plan>',
      argumentHint: 'on <repo-path> | off | status | hold | release | pin <mode> | auto | stop <n> | profile <name>',
    })
    await $.tool.register({
      name: 'report',
      description:
        'Orchestrator clock: store what the coordinator reported (working build threads, last release, next item route and trigger, reserved week points, and optionally whether the ship lane works and a heavy step is granted, for the burn log); answers the new ORCH-STATUS line. Works only in the session where /orch on ran.',
      inputSchema: REPORT_SCHEMA,
    })
    await $.tool.register({
      name: 'status',
      description: 'Orchestrator clock: the latest status as JSON. Works only in the session where /orch on ran.',
      inputSchema: { type: 'object', properties: {} },
    })
    // A reload or a resume of the active session gets its clock and pane back; every other session stays silent.
    if (await isActiveHere($)) {
      startClock($)
      void openPane($)
    }

    return next(e)
  })

  on('command.run', { command: 'orch' }, async ($, e) => ({ text: await runCommand($, e.args, e.origin?.kind ?? 'unknown') }))

  // The origin of the prompt that began the main turn, for the guard (S5).
  on('prompt.submit', async ($, e, next) => {
    const kind = e.origin?.kind ?? 'unknown'
    const before = await read($, originAtom)
    // Written before the turn can run a tool; a prompt from anyone else joining the turn
    // takes the person's grant away (fail closed).
    if (e.turnId === undefined || !PERSON_ORIGINS.has(kind)) await update($, originAtom, () => kind)
    await ensureClock($)
    const r = await next(e)
    // A dropped prompt starts or joins no turn: its origin must not stay behind.
    if (r.drop !== undefined) await update($, originAtom, () => before)

    return r
  }).catch(($, e, next) => next(e))

  on('turn.complete', async ($, e, next) => {
    if (e.agentId === undefined) await update($, originAtom, () => null)

    return next(e)
  }).catch(($, e, next) => next(e))

  // S5: deny only; any other tool, and any other session, passes untouched.
  on('tool.call', async ($, e, next) => {
    const tool = String(e.tool)
    if (!GUARDED_TOOLS.has(tool)) return next(e)
    const verdict = guardVerdict(
      tool,
      await isActiveHere($),
      await read($, originAtom),
      sessionBlock((await read($, tickAtom)).pace),
    )

    return verdict === null ? next(e) : { deny: verdict }
  }).catch(($, e, next) =>
    next.called ? next(e) : GUARDED_TOOLS.has(String(e.tool)) ? { deny: 'orchestrator: its guard failed.' } : next(e),
  )

  on('tool.call', { tool: REPORT_TOOL }, async ($, e) => {
    if (!(await isActiveHere($))) return { result: 'The orchestrator clock is off in this session.' }
    const report = toReport(e as Record<string, unknown>, await $.clock.now())
    if (typeof report === 'string') return { deny: report }
    await $.state.set(REPORT_REF, { shape: 'report-1', value: report }, { lasts: 'transcript' })
    const pace = await tickSoon($)
    const last = (await read($, tickAtom)).pace?.line
    if (pace !== null) return { result: pace.line }

    return { result: `${last ?? 'No ORCH-STATUS line yet.'} (a tick was running or failed; the report counts from the next tick)` }
  })

  on('tool.call', { tool: STATUS_TOOL }, async $ => {
    if (!(await isActiveHere($))) return { result: 'The orchestrator clock is off in this session.' }

    return { result: JSON.stringify(await statusJson($)) }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button } = $.ui.resolve(e)
    const config = await read($, configAtom)
    // A fork or resume that brought the config back has no clock here: nothing live to draw.
    if (!(await isActiveHere($)))
      return (
        <Box padding="sm" backgroundColor={BG}>
          <Text color={MUTED}>Clock off in this session. /orch on &lt;repo-path&gt; starts it.</Text>
        </Box>
      )
    const t = await read($, tickAtom)
    const report = await read($, reportAtom)
    const wake = await read($, wakeAtom)
    const flags = await read($, flagsAtom)
    const now = await $.clock.now()
    const pace = t.pace
    const isUltra = pace?.profile === 'ultra'
    const lanes = pace ? lanesOf(pace.line) : null
    // The last tick failed: the values shown come from an older one.
    const isOld = t.at !== t.paceAt
    const from = isOld ? ` · from ${ago(t.paceAt, now)}` : ''
    const row = (label: string, value: string, color: string = TEXT) => (
      <Box flexDirection="row" gap="sm">
        <Text color={MUTED}>{`${label}:`}</Text>
        <Text color={color} tabular>
          {value}
        </Text>
      </Box>
    )
    // Lit buttons sit on the brand violet in light text; the rest in muted violet.
    // isNow marks the mode Auto runs at the moment (accent, not the violet of a choice).
    const button = (key: string, words: string, isLit: boolean, onPress: () => unknown, isNow = false) => (
      <Box paddingX="xs" {...(isLit ? { backgroundColor: VIOLET } : {})}>
        <Button key={key} plain onPress={onPress}>
          {isLit ? (
            <Text backgroundColor={VIOLET} color={TEXT} weight="bold">
              {words}
            </Text>
          ) : isNow ? (
            <Text color={ACCENT} weight="bold">{`${words} · now`}</Text>
          ) : (
            <Text color={WARN}>{words}</Text>
          )}
        </Button>
      </Box>
    )
    const change = async (fn: (c: OrchestratorConfig) => OrchestratorConfig) => {
      await keepConfig($, fn)
      await tickSoon($)
    }
    const off = async () => {
      await keepConfig($, c => ({ ...c, active: false }))
      stopClock()
      await $.ui.close({ id: PANE })
    }

    return (
      <Box flexDirection="column" gap="sm" padding="sm" backgroundColor={BG}>
        <Box flexDirection="row" justifyContent="space-between" alignItems="center" gap="sm">
          <Text color={TEXT} size="heading" weight="bold">
            Orchestrator
          </Text>
          <Text color={pace ? TEXT : MUTED} weight="bold">
            {pace ? `${MODE_WORDS[pace.mode]} · ${config.pin ? 'pinned' : 'Auto'}` : 'No tick yet'}
          </Text>
        </Box>
        <Box flexDirection="column" gap="xs" backgroundColor={SURFACE} paddingX="sm" paddingY="xs">
          {pace ? (
            <Box flexDirection="column" gap="xs">
              {row('Mode', `${MODE_WORDS[pace.mode]} · ${config.pin ? 'pinned' : 'chosen by Auto'}`)}
              {row('Release',`${pace.release ? 'yes' : 'no'} · ${pace.reason}${from}`, pace.release ? ACCENT : WARN)}
              {isUltra
                ? row(
                    'Today',
                    `${t.reading?.weekPct ?? '?'} % of cap ${pace.cap?.toFixed(1) ?? '?'} % · ahead ${signed(pace.ahead)} · ${MODE_WORDS[pace.mode]}${pace.day_end ? ` · next day ${berlinTime(Date.parse(pace.day_end))} Berlin` : ''}`,
                    pace.hold === 'budget' ? DANGER : TEXT,
                  )
                : row('Ahead', `${signed(pace.ahead)} points`)}
              {(!isUltra || t.reading?.fiveListed === true) &&
                row(
                  '5-hour',
                  t.reading
                    ? `${pace.used} % used · reset ${berlinTime(Date.parse(t.reading.resetsAt))} Berlin`
                    : `${pace.used} % used`,
                )}
              {row(
                'Week',
                `${t.reading ? `${t.reading.weekPct} % used` : 'no reading yet'} · stop at ${config.weeklyStop} %${pace.week_stopped ? ' · stopped' : ''}`,
                pace.week_stopped ? DANGER : TEXT,
              )}
              {row(
                'Heavy step',
                pace.heavy_ok ? 'ok' : isUltra ? 'deferred to the next day' : 'deferred to after the reset',
                pace.heavy_ok ? TEXT : WARN,
              )}
              {row('Agents today', pace.agents === null ? 'no limit' : `${pace.agents} at once`)}
              {row('Build threads', lanes ? `${lanes[1]} working of ${lanes[2]} lanes` : 'unknown')}
              {pace.hold !== null && row('Hold', HOLD_WORDS[pace.hold] ?? pace.hold, DANGER)}
            </Box>
          ) : (
            <Text color={MUTED}>Waiting for the first tick.</Text>
          )}
          {config.hold && row('Hold', 'manual, nothing new starts', WARN)}
          {row('Last report', ago(report?.at ?? null, now))}
          {row('Last tick', isOld ? `${ago(t.at, now)}, failed${from}` : ago(t.at, now), isOld ? WARN : TEXT)}
          {row('Last wake', wake.lastAt === null ? 'never' : `${ago(wake.lastAt, now)}${wake.pending ? ' · change pending' : ''}`)}
          {flags.skipped.length > 0 && row('Skipped calls', flags.skipped.join(', '), DANGER)}
          {t.errors.length === 0
            ? row('Errors', 'none')
            : t.errors.slice(-3).map(x => row(`Error ${berlinTime(x.at)}`, x.text, DANGER))}
        </Box>
        <Box flexDirection="row" gap="sm" flexWrap="wrap">
          {button('hold', config.hold ? 'Release hold' : 'Hold', config.hold, () =>
            change(c => ({ ...c, hold: !c.hold })),
          )}
          {button('auto', 'Auto', config.pin === null, () => change(c => ({ ...c, pin: null })))}
          {MODES.map(m =>
            button(
              `mode-${m}`,
              MODE_WORDS[m],
              config.pin === m,
              () => change(c => ({ ...c, pin: m })),
              config.pin === null && pace?.mode === m,
            ),
          )}
          {button('off', 'Off', false, off)}
        </Box>
        <Text color={MUTED} size="footnote">
          {config.repo
            ? `Pace core: ${config.repo}/scripts/orch/pace.py · profile ${pace?.profile ?? 'unknown'}${config.profile ? ' (pinned)' : ' (by plan)'} · ticks every minute`
            : ''}
        </Text>
      </Box>
    )
  })
}
