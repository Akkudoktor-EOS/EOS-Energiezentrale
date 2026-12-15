/** Backend data of the device pages (live values, history, forecast rows and EOS mode timeline). */
import type { CarSnapshot } from '@/types/car'
import type { SavingsTwin } from '@/types/usage'

/** Device pages with their own route; "car" also has the vehicle pages "car/<id>". */
export type DeviceKey = 'solar' | 'grid' | 'battery' | 'house' | 'heat' | 'car' | 'energy'

/** One row of the local/Influx history or of the EOS forecast: a time slot with values by key. */
export interface SeriesRow {
  readonly time: string
  readonly end?: string
  readonly [key: string]: unknown
}

export interface PanelHistory {
  readonly local: readonly SeriesRow[]
  readonly influx: readonly SeriesRow[]
  /** Local history per vehicle id. */
  readonly vehicles?: Readonly<Record<string, readonly SeriesRow[]>>
}

/** A displayed value retained or aligned by the backend while the live reading is missing. */
export interface RetainedValue {
  readonly value?: number | null
  readonly age_s?: number
  readonly transition_held?: boolean
  readonly aligned?: boolean
}

export interface ModeInterval {
  /** Milliseconds since the epoch. */
  readonly start: number
  readonly end: number
  readonly mode: string | null
  readonly kind: 'history' | 'plan'
  /** Planned battery intervals: what the battery does according to the forecast. */
  readonly effect?: BatteryEffect
}

export type BatteryEffect = 'charge_pv' | 'charge_grid' | 'discharge' | 'hold'

export interface PvForecastTotal {
  readonly kwh?: number | null
  readonly total_kwh?: number | null
  readonly includes_measured?: boolean
  readonly complete?: boolean
}

/** SG-Ready state the backend recommends from the EOS heat plan, and the contacts it switched. */
export interface SgReadyView {
  readonly mode: 'shadow' | 'control'
  readonly state: 1 | 2 | 4
  readonly reason: string
  readonly held?: boolean
  readonly since?: string
  readonly planned_w?: number | null
  readonly baseline_w?: number | null
  /** Confirmed state of the relay contacts (3 between two commands), null when unknown; absent without relays. */
  readonly relay_state?: 1 | 2 | 3 | 4 | null
  /** Fixed reason why the contacts differ from the recommendation. */
  readonly relay_note?: string | null
  /** EEBus flexibility: 4 while a run started by the integration is scheduled or running, otherwise 2; null when unknown; absent without EEBus. */
  readonly flex_state?: 2 | 4 | null
  /** Offer state the heat pump reports (available, running, paused, …), null when unknown. */
  readonly flex_offer?: string | null
  /** Fixed reason why the flexibility differs from the recommendation. */
  readonly flex_note?: string | null
}

/** One operation of the heat pump twin (heating.twin): its room, cylinder and electrical input now. */
export interface HeatTwinVariant {
  readonly room_c?: number | null
  readonly dhw_c?: number | null
  readonly power_w?: number | null
  readonly charging?: boolean
}

/** The heat pump twin for the heat pump page: its state and today's comparison. */
export interface HeatTwinView {
  readonly status: 'ready' | 'unavailable'
  /** Fixed reason of the status, shown translated. */
  readonly reason: string
  readonly calibrated: boolean
  readonly factor: number | null
  readonly normal?: HeatTwinVariant
  readonly optimized?: HeatTwinVariant
  readonly today?: SavingsTwin | null
}

export interface DeviceSnapshot extends Omit<CarSnapshot, 'live' | 'display' | 'pv_forecast_totals' | 'forecast'> {
  readonly sg_ready?: SgReadyView | null
  readonly heat_twin?: HeatTwinView | null
  readonly live: Readonly<Record<string, unknown>> & CarSnapshot['live']
  readonly display?: Readonly<Record<string, RetainedValue | null | undefined>>
  readonly flow_display?: Readonly<Record<string, RetainedValue | null | undefined>>
  readonly forecast?: readonly SeriesRow[]
  readonly history?: readonly SeriesRow[]
  readonly mode_timeline?: Readonly<Partial<Record<'battery' | 'car', readonly ModeInterval[]>>>
  readonly upcoming_plan?: Readonly<Partial<Record<'battery' | 'car', readonly { readonly time: string; readonly mode: string }[]>>>
  readonly pv_forecast_totals?: readonly PvForecastTotal[]
  readonly features?: Readonly<Record<string, boolean>>
  readonly vehicle_forecast_source?: string | null
}
