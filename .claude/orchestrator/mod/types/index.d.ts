// Contract of the orchestrator mod: every $.state value it owns.

export type OrchestratorMode = 'SUPER_SLOW' | 'SLOW' | 'NORMAL' | 'TURBO' | 'ULTRA'

// Plan profile of scripts/orch/pace.py (#1193): ultra paces the week, max the 5-hour window.
export type OrchestratorProfile = 'ultra' | 'max'

// Set by /orch and the pane's buttons; kept with the transcript.
export type OrchestratorConfig = {
  // The clock runs only while this is true and sessionId is this session's id.
  active: boolean
  sessionId: string | null
  // Absolute path of the checkout whose scripts/orch/pace.py runs.
  repo: string | null
  // Manual hold: forces release=no with reason "hold manual".
  hold: boolean
  // A pinned mode, or null for Auto.
  pin: OrchestratorMode | null
  weeklyStop: number
  // A pinned plan profile, or null (missing in configs from before #1193) for the plan's own.
  profile?: OrchestratorProfile | null
}

// What the coordinator last reported through mcp__orchestrator__report.
export type OrchestratorReport = {
  working_opus: number
  working_sonnet: number
  last_release: string | null
  next_item_route: string
  next_item_trigger: boolean
  reserved: number
  // Optional since #1193 (defaults true and false): for the burn log.
  ship_working: boolean
  heavy_granted: boolean
  // When the report was stored, epoch milliseconds.
  at: number
}

// One usage reading: the 5-hour window and the weekly all-models window.
export type OrchestratorReading = {
  used5h: number
  resetsAt: string
  weekPct: number
  readingAt: number
  // Since #1193; missing in a reading kept from an older mod.
  // get_usage's plan name, such as "Ultra".
  plan?: string | null
  // The weekly all-models reset.
  weekResetsAt?: string | null
  // get_usage listed the 5-hour window.
  fiveListed?: boolean
  // resetsAt was assumed (now + 300 minutes), not read: kept until a real one appears.
  assumedReset?: boolean
}

// What pace.py tick prints, after the manual hold was applied.
export type OrchestratorPace = {
  mode: OrchestratorMode
  ahead: number
  used: number
  mtr: number
  wall: number
  hold: string | null
  release: boolean
  reason: string
  heavy_ok: boolean
  week_free: number
  week_stopped: boolean
  agents: number | null
  profile: OrchestratorProfile
  // Ultra profile: today's cap in week points and the end of today (ISO); null in max.
  cap: number | null
  day_end: string | null
  // A pinned fast mode reached its exit border: the mod clears the pin.
  unpin: boolean
  // The burn log or the gate feed failed this tick.
  record_error: string | null
  line: string
}

// The facts a wake compares between two ticks.
export type OrchestratorKey = {
  mode: OrchestratorMode
  release: boolean
  hold: string | null
  heavy: boolean
  stop: string
}

export type OrchestratorTick = {
  pace: OrchestratorPace | null
  // The last finished tick, epoch milliseconds.
  at: number | null
  // The last tick that produced the pace shown; older than `at` when a tick failed since.
  paceAt: number | null
  reading: OrchestratorReading | null
  // Ticks in a row that recorded an error.
  failures: number
  errors: { at: number; text: string }[]
  key: OrchestratorKey | null
}

export type OrchestratorWake = {
  lastAt: number | null
  line: string | null
  // A change is waiting for the 3 minutes between wakes to pass.
  pending: boolean
  count: number
  // ahead at the last wake (Turbo and Ultra wake again after a 2-point move); missing before #1193.
  ahead?: number | null
  // Text the next wake carries after the line ("Ultra over ..."); missing before #1193.
  note?: string | null
}

export type OrchestratorFlags = {
  // Tools whose call was skipped (S1): not on the allowlist, or the check said ask or deny.
  skipped: string[]
  // Notification kinds raised and not yet cleared.
  notified: string[]
}

declare module 'claude-code' {
  interface PluginState {
    orchestrator: {
      config: Shaped<OrchestratorConfig>
      report: Shaped<OrchestratorReport | null>
      tick: Shaped<OrchestratorTick>
      wake: Shaped<OrchestratorWake>
      flags: Shaped<OrchestratorFlags>
      // PromptOrigin kind of the prompt that began the current main turn; null between turns.
      origin: string | null
    }
  }
}
