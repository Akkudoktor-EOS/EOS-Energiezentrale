/**
 * Consumption and cost report as the backend sends it (accounting.py, action "accounting").
 * The browser only words and draws these values; it never derives prices or shares itself.
 */
type Num = number | null | undefined

export type Source = 'pv' | 'battery' | 'grid' | 'unknown'
export type Period = 'day' | 'month' | 'year'
export type ChartUnit = 'kw' | 'kwh' | 'eur'

export interface Amount {
  readonly kwh: number
  readonly cost_eur?: Num
  readonly cost_available?: boolean
  readonly cost_partial?: boolean
  readonly estimated?: boolean
  readonly energy_estimated?: boolean
  readonly average_price_ct?: Num
  readonly share_percent?: Num
  readonly sources: Readonly<Partial<Record<Source, SourceAmount>>>
}

export type SourceAmount = Omit<Amount, 'sources'>

export interface Bin extends Amount {
  readonly time: string
}

export interface ConsumerEntry {
  readonly total: Amount
  readonly bins: readonly Bin[]
}

export interface OriginPart {
  readonly kwh: number
  readonly price_ct?: Num
  readonly cost_eur?: Num
}

export interface Fact {
  readonly id: string
  readonly unit?: 'hour' | 'day' | 'month'
  readonly time?: string
  readonly key?: string
  readonly kwh?: number
  readonly eur?: number
  readonly percent?: Num
  readonly count?: number
  readonly days?: number
  readonly cost_available?: boolean
  readonly cost_partial?: boolean
  readonly cost_eur?: Num
  readonly self_percent?: Num
  readonly self_price_ct?: Num
  readonly grid_price_ct?: Num
  readonly export_kwh?: number
  readonly import_kwh?: number
}

export interface ReportView {
  readonly self_percent?: Num
  readonly per_day_kwh?: Num
  readonly pv_kwh?: Num
  readonly battery_own_kwh?: Num
  readonly savings_eur?: Num
  readonly grid_price_ct?: Num
  readonly grid_kwh?: number
  readonly grid_cost_eur?: Num
  readonly self_kwh?: number
  readonly self_price_ct?: Num
  readonly self_cost_eur?: Num
  readonly self_origin?: Readonly<Partial<Record<'pv_direct' | 'battery_pv' | 'battery_grid' | 'battery_unknown', OriginPart>>>
  readonly unknown_kwh?: number
  readonly cost_available?: boolean
  readonly cost_partial?: boolean
  readonly cost_eur?: Num
  readonly facts?: readonly Fact[]
}

export type PvFlowKey = 'house' | 'car' | 'heat' | 'storage' | 'export'
export type PvGapKey = 'battery_pv' | 'battery_grid' | 'battery_unknown' | 'grid' | 'unknown'

export interface BalanceBin {
  readonly time: string
  readonly pv_kwh?: number
  readonly grid_import_kwh?: number
  readonly grid_import_eur?: Num
  readonly export_kwh?: number
  readonly export_eur?: Num
  readonly cost_partial?: boolean
  readonly pv_flow?: Readonly<Partial<Record<PvFlowKey, number>>>
  readonly pv_gap?: Readonly<Partial<Record<PvGapKey, number>>>
}

export interface Balance {
  readonly pv_kwh: number
  readonly export_kwh: number
  readonly export_eur?: Num
  readonly feed_in_price_ct?: Num
  readonly grid_import_kwh: number
  readonly grid_import_cost_eur?: Num
  readonly grid_import_price_ct?: Num
  readonly grid_balance_eur?: Num
  /** Some of the grid import (consumers and storage), or of the grid balance, has no known price. */
  readonly grid_cost_partial?: boolean
  readonly grid_balance_partial?: boolean
  readonly storage_grid_kwh?: number
  readonly self_consumption_percent?: Num
  readonly autarky_percent?: Num
  readonly own_kwh?: Num
  readonly total_cost_eur?: Num
  readonly net_eur?: Num
  readonly base_days: number
  readonly base_price_eur_month?: number
  readonly base_segments?: readonly (BasePrice & { readonly start: string; readonly end: string; readonly days: number; readonly cost_eur: number })[]
  readonly base_eur?: number
  readonly cost_partial?: boolean
  readonly bins?: readonly BalanceBin[]
  readonly pv_flow?: Readonly<Record<PvFlowKey, number>>
  readonly pv_use?: Readonly<Record<'direct' | 'storage' | 'export', { readonly kwh: number; readonly share_percent?: Num }>>
  readonly pv_gap?: Readonly<Partial<Record<PvGapKey, number>>>
}

export interface ProfilePoint {
  readonly time: string
  readonly source_estimated?: boolean
  readonly solar?: Num
  readonly grid?: { readonly import?: Num; readonly export?: Num }
  readonly pv_flow?: Readonly<Partial<Record<PvFlowKey, number>>>
  readonly pv_gap?: Readonly<Partial<Record<PvGapKey, number>>>
  readonly [consumer: string]: unknown
}

export interface PowerProfile {
  readonly step_s?: number
  readonly gap_s?: number
  readonly points: readonly ProfilePoint[]
}

export interface PvForecast {
  readonly kwh: number
  readonly complete?: boolean
  readonly bins?: readonly { readonly time: string; readonly kwh?: number }[]
  readonly points?: readonly { readonly time: string; readonly end: string; readonly w?: number }[]
}

/** Costs without and with control and the saving of one consumer or the whole home (savings.py). */
export interface SavingsEntry {
  readonly comparison_eur: number
  readonly actual_eur: number
  readonly saving_eur: number
  /** Saving in percent of the cost without control; null when that cost is too small to compare. */
  readonly percent: number | null
  readonly estimated: boolean
}

/** One home of the simulation comparison (savings.compare); amounts in kWh/EUR, shares in percent. */
export interface CompareHome {
  readonly load_kwh: number
  readonly import_kwh: number
  readonly export_kwh: number
  readonly charge_kwh: number
  readonly discharge_kwh: number
  readonly cost_eur: number
  readonly autarky_percent: number | null
  readonly self_consumption_percent: number | null
  /** Battery SoC at the end of the period, or null without a battery reading. */
  readonly soc: number | null
  /** Simulated home only: PV used directly and the value of the virtual battery's energy. */
  readonly direct_kwh?: number
  readonly battery_eur?: number
}

/** Vehicle charging of both homes, listed separately (savings.compare). */
export interface CompareVehicle {
  readonly real_kwh: number
  readonly sim_kwh: number
  readonly real_cost_eur: number | null
  readonly sim_cost_eur: number
  /** Vehicle SoC at the end of the period; null with several or without vehicles. */
  readonly real_soc: number | null
  readonly sim_soc: number | null
}

/** The real home beside the simulated home without control. */
export interface SavingsCompare {
  readonly pv_kwh: number
  readonly real: CompareHome
  readonly sim: CompareHome
  readonly vehicle?: CompareVehicle
  /** Costs of house and heat pump without the vehicles. */
  readonly other?: { readonly real_cost_eur: number; readonly sim_cost_eur: number }
  /** The heat pump separately, once the simulated home ran the normal twin (SG-Ready control). */
  readonly heat?: { readonly real_kwh: number; readonly sim_kwh: number; readonly real_cost_eur: number | null; readonly sim_cost_eur: number }
}

/**
 * The heat pump twin's normal operation (comparison) against SG-Ready (actual) in one period
 * (savings.twin_report); costs are the heat pump's extra cost over the home without it.
 */
export interface SavingsTwin extends SavingsEntry {
  readonly optimized_eur: number
  readonly normal_kwh: number
  readonly optimized_kwh: number
  readonly measured_kwh: number
  readonly normal_dhw_kwh: number
  readonly optimized_dhw_kwh: number
  /** Share of the period the twin covers, 0..1. */
  readonly coverage: number | null
  readonly uncalibrated: boolean
  /** Seconds in which the simulated home ran the normal twin (control operation). */
  readonly compared_seconds: number
  /** Room and cylinder of both twins and the measured ones at the end of the period, °C. */
  readonly temperatures?: Readonly<Partial<Record<'room_normal' | 'room_optimized' | 'room_measured' | 'dhw_normal' | 'dhw_optimized' | 'dhw_measured', number>>>
  /** Per chart bin: the twin's saving of the period up to the end of the bin. */
  readonly cumulative_saving_eur?: number
}

export interface SavingsTotal extends SavingsEntry {
  readonly car_eur: number
  readonly other_eur: number
  readonly car_actual_kwh: number
  readonly car_baseline_kwh: number
  readonly seconds: number
  readonly compare?: SavingsCompare
  readonly heat_twin?: SavingsTwin
}

/** Savings of the whole home, per consumer ('house', 'heat', 'car', 'car/<id>') and per chart bin. */
export interface Savings extends SavingsTotal {
  readonly consumers?: Readonly<Record<string, SavingsEntry>>
  /** Per chart bin; cumulative_saving_eur is the period's saving up to the end of the bin. */
  readonly bins?: readonly (SavingsTotal & { readonly time: string; readonly cumulative_saving_eur?: number })[]
  /** An open vehicle session still charged more than reality: corrected on unplug. */
  readonly vehicle_pending?: boolean
}

export interface Report {
  readonly date: string
  readonly end: string
  readonly hours?: readonly string[]
  readonly consumers: Readonly<Record<string, ConsumerEntry>>
  readonly total?: ConsumerEntry
  readonly views?: Readonly<Record<string, ReportView>>
  readonly balance?: Balance | null
  readonly overview?: { readonly consumers?: Readonly<Record<string, Amount | null>>; readonly total?: Amount | null }
  readonly power_profile?: PowerProfile | null
  readonly pv_forecast?: PvForecast | null
  readonly historical_error?: boolean
  readonly reconstructed?: boolean
  readonly started?: string | null
  readonly savings?: Savings | null
}

export interface BasePrice {
  readonly valid_from: string
  readonly period: 'month' | 'day'
  readonly amount_eur: number
  readonly grid_price_source?: 'dynamic' | 'fixed'
  readonly grid_price_ct?: number | null
}

/** Cost settings and their effective values (action "accounting" with period "day"). */
export interface CostSettings {
  readonly settings: Readonly<Record<string, string | number | readonly BasePrice[] | null | undefined>>
  readonly pv_price_ct?: Num
  readonly effective?: { readonly charge_efficiency: number; readonly discharge_efficiency: number; readonly capacity_wh: number } | null
  /** Lowest/highest power-dependent AC-side efficiency from the EOS profiles; null without curves. */
  readonly efficiency_curves?: { readonly inverter: boolean; readonly charge: readonly [number, number]; readonly discharge: readonly [number, number] } | null
  /** Fixed reason why curves are missing or lack the inverter. */
  readonly efficiency_curves_reason?: string | null
}
