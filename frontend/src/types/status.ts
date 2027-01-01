/** Control state and notices as the backend sends them (status.py); the browser only presents them. */
import type { PlantCheckSummary } from '@/types/plantCheck'
import type { WhatIfSummary } from '@/types/whatIf'

export type Severity = 'error' | 'warning' | 'info'

export interface Notice {
  readonly id?: string
  readonly code?: string
  readonly scope?: string
  readonly severity?: Severity
  /** Text key of the message, e.g. "notice.eos". */
  readonly message: string
  /** Measurement keys the message names ({values}). */
  readonly measurements?: readonly string[]
  /** Powers in W the message names by their key, e.g. {eos}. */
  readonly powers_w?: Readonly<Record<string, number>>
  readonly vehicle_name?: string
  readonly since?: string
  /** A browser-side problem (connection, view loading); never reported to the backend. */
  readonly browser?: boolean
}

export interface ResolvedNotice {
  readonly id?: string
  readonly code: string
  readonly scope?: string
  readonly severity?: Severity
  readonly since?: string
  readonly at: string
}

export interface ControlArea {
  readonly available: boolean
  readonly enabled: boolean
  readonly release_pending: boolean
}

export type ControlKey = 'vehicle' | 'battery'

/** One finding of the check of the house measurements (plausibility.py); the numbers stay in the backend text keys. */
export interface CheckFinding {
  readonly code: string
  /** "warning" is a clear finding that is named when the control starts, "info" a calm note. */
  readonly severity?: string
  readonly fields?: readonly string[]
  readonly numbers?: Readonly<Record<string, number>>
}

export interface MeasurementCheck {
  readonly status: 'ok' | 'finding' | 'note' | 'no_data'
  readonly findings?: readonly CheckFinding[]
  readonly checks?: readonly string[]
  readonly hours?: number
  readonly house?: string
  readonly source?: string | null
  readonly reason?: string | null
  readonly time?: string | null
  /** A clear finding exists, and whether the person confirmed exactly these findings when the control started. */
  readonly clear?: boolean
  readonly confirmed?: boolean
}

/** What a control area is set to: off, shadow mode (computes, sends nothing) or on. */
export type ControlTarget = 'off' | 'shadow' | 'on'

/** One command EOS would have sent in shadow mode; repeats of the same command are counted. */
export interface ShadowCommand {
  readonly mode?: string | null
  /** An event without a write, e.g. a confirmation that cannot arrive. */
  readonly event?: string
  /** Entity → value. */
  readonly writes: Readonly<Record<string, string>>
  readonly at: string
  readonly last: string
  readonly count: number
}

export interface ShadowArea {
  /** Shadow mode can be chosen. */
  readonly available: boolean
  /** The device has a connection of its own: shadow mode cannot hold its commands back. */
  readonly direct: boolean
  readonly active: boolean
  /** Changes with every recorded command and repeat. */
  readonly version: number
  readonly commands?: readonly ShadowCommand[]
}

/** Shadow mode per area, with the recorded commands when asked for (action `shadow`). */
export type ShadowView = Readonly<Partial<Record<ControlKey, ShadowArea>>>

export interface StatusSnapshot {
  readonly control_status?: string
  readonly armed?: boolean
  readonly release_pending?: boolean
  readonly eos_run?: { readonly state?: string; readonly elapsed_s?: number } | null
  readonly next_mode?: { readonly battery?: { readonly time?: string; readonly mode?: string } | null }
  readonly control?: Readonly<Partial<Record<ControlKey, ControlArea>>>
  readonly shadow?: ShadowView
  readonly notices?: readonly Notice[]
  readonly resolved_notices?: readonly ResolvedNotice[]
  readonly settings?: Readonly<Record<string, unknown>>
  readonly features?: Readonly<Record<string, boolean>>
  readonly zone?: string
  readonly appliances?: readonly { readonly auto: boolean }[]
  readonly measurement_check?: MeasurementCheck | null
  /** Short form of the plant check; null before its first run. */
  readonly plant_check?: PlantCheckSummary | null
  /** What the system saves in a year, for the start page; null without that figure. */
  readonly what_if?: WhatIfSummary | null
}
