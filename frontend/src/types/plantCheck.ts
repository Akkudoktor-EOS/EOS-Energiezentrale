/** Report of the plant check as the backend sends it (`request('plant_check')`). */

/** The yield of days, split into what came in the light and in the dark. */
export interface CheckChartDays {
  readonly type: 'days'
  /** First day after the change (YYYY-MM-DD); null while there is none yet. */
  readonly split: string | null
  /** `[date, kWh in the light, kWh in the dark]`. */
  readonly values: readonly (readonly [string, number, number])[]
}

/** The best hour of each week, with what is entered in EOS. */
export interface CheckChartWeeks {
  readonly type: 'weeks'
  readonly entered: number
  /** `[monday, highest kW]`, null for a week without values. */
  readonly values: readonly (readonly [string, number | null])[]
}

/** Two powers side by side. */
export interface CheckChartCompare {
  readonly type: 'compare'
  readonly unit: 'W'
  readonly entered: number
  readonly measured: number
}

/** A day from 0 to 24 o'clock with the times that are missing, in minutes after midnight. */
export interface CheckChartGap {
  readonly type: 'gap'
  readonly parts: readonly (readonly [number, number])[]
}

/** The grid draw of each night in W. */
export interface CheckChartNights {
  readonly type: 'nights'
  /** `[date of the evening, W]`, null for a night with too few hours. */
  readonly values: readonly (readonly [string, number | null])[]
}

/** Why nothing took the solar power: the storage sent no values, had room and did not charge, was full, did not charge
 * without saying how full it was, is not there, or the exchange paid nothing. */
export type CurtailedWhy = 'silent' | 'blocked' | 'full' | 'idle' | 'open' | 'price'

/** Solar power that nothing took, per week, and the times with the most of it. */
export interface CheckChartCurtailed {
  readonly type: 'curtailed'
  /** `[monday, kWh probably not meant to be, kWh meant to be]`. */
  readonly values: readonly (readonly [string, number, number])[]
  /** The largest first. */
  readonly periods: readonly { readonly from: string, readonly to: string, readonly kwh: number, readonly why: CurtailedWhy }[]
}

export type CheckChartData =
  | CheckChartDays | CheckChartWeeks | CheckChartCompare | CheckChartGap | CheckChartNights | CheckChartCurtailed

export interface CheckItem {
  /** Number of the check, for example `S5`. */
  readonly check: string
  readonly state: 'finding' | 'ok' | 'unknown'
  /** What was seen, or for `unknown` why nothing could be checked. */
  readonly code: string
  readonly severity: 'warning' | 'info'
  /** Name of the sensor or system, empty for the plant as a whole. */
  readonly subject: string
  readonly numbers: Readonly<Record<string, number | string | boolean | readonly string[] | null>>
  readonly chart: CheckChartData | null
  /** Findings only: stays the same while the finding stays the same. */
  readonly signature: string
}

export interface CheckTip {
  readonly code: 'standby' | 'battery_import'
  readonly numbers: Readonly<Record<string, number>>
}

export type CheckState = 'ok' | 'warning' | 'info' | 'unknown'

/** One check of the ring at the top. */
export interface CheckRingPart {
  readonly check: string
  readonly state: CheckState
}

export interface CheckSystem {
  readonly name: string
  readonly state: CheckState
  /** `[first day of the month, kWh]` of the last twelve months, the running one last. */
  readonly months: readonly (readonly [string, number | null])[]
  /** kWh of the months with values, null without any. */
  readonly total_kwh: number | null
  /** Signatures of the findings about this system. */
  readonly findings: readonly string[]
}

interface QuietDays {
  /** What runs all the time, in W, and the energy of a year of it in kWh. */
  readonly base_w: number
  readonly base_kwh: number
  readonly nights: number
  /** First and last day of the nights it comes from. */
  readonly from: string
  readonly to: string
  /** The median consumption of each local hour of these days in W. */
  readonly day: readonly (number | null)[]
  /** In the season of heating: what runs at night at present, in W, when that is clearly more; else null. */
  readonly now_w: number | null
  /** There are no warm months to tell the heating apart, so it may be part of what always runs. */
  readonly may_include_heating: boolean
}

/** What could be saved around the clock. */
export type CheckPotential =
  | (QuietDays & {
    readonly state: 'tip'
    readonly watts: number
    readonly max_w: number
    /** Share of the consumption that comes from the grid, and the price in EUR per kWh; null when unknown. */
    readonly share: number | null
    readonly price: number | null
    /** The money is shown as this much above and below. */
    readonly spread: number
  })
  | (QuietDays & { readonly state: 'little', readonly why: 'base' | 'money' })
  | { readonly state: 'unknown', readonly reason: string }

export interface PlantCheckReport {
  readonly status: 'collecting' | 'ready'
  /** A run is in progress; the page asks again until it has ended. */
  readonly checking: boolean
  readonly checked_at: string | null
  readonly duration_s: number | null
  readonly problems: readonly ('recorder_missing' | 'timeout' | 'recorder_failed')[]
  readonly findings: readonly CheckItem[]
  readonly ok: readonly CheckItem[]
  readonly unknown: readonly CheckItem[]
  readonly tips: readonly CheckTip[]
  /** Number of findings hidden with "that is how it is here". */
  readonly hidden: number
  readonly ring: readonly CheckRingPart[]
  readonly counts: Partial<Readonly<Record<CheckState, number>>>
  /** False while nothing at all could be looked at. */
  readonly checked: boolean
  readonly warnings: number
  readonly systems: readonly CheckSystem[]
  readonly potential: CheckPotential | null
  /** The tip with the most to gain. */
  readonly largest: CheckTip | null
}

/** The short form of the report that every snapshot carries; null before the first run. */
export interface PlantCheckSummary {
  readonly checked_at: string
  readonly ring: readonly CheckRingPart[]
  readonly counts: Partial<Readonly<Record<CheckState, number>>>
  readonly checked: boolean
  readonly warnings: readonly { readonly check: string, readonly code: string, readonly subject: string }[]
  readonly largest: CheckTip | null
}
