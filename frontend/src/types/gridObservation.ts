/** Read-only recorder history. A gap (null) differs from an ordinary voltage (0). */
interface GridReading {
  readonly frequency?: number | null
  readonly frequencies?: readonly (number | null)[]
  readonly volts: readonly (number | null)[]
  readonly power: number | null
}

export interface GridPoint {
  readonly price_ct?: number | null
  readonly pv_kw?: number | null
  readonly frequency?: number | null
  readonly readings?: readonly GridReading[]
  readonly time: string
  readonly index: -2 | -1 | 0 | 1 | 2 | null
  readonly mean: number | null
  readonly corrected: number | null
  readonly power: number | null
}

interface Sources {
  readonly sensors: readonly { id: string; name: string }[]
  readonly voltages: readonly string[]
}

export interface GridHistory extends Sources {
  readonly price_entity?: string | null
  readonly pv_entity?: string | null
  readonly status: 'ready'
  readonly frequency_sensors?: readonly string[]
  readonly voltage_band?: {
    readonly expected: number
    readonly phases: readonly {
      readonly count: number
      readonly min: number | null
      readonly max: number | null
      readonly in_band: number
      readonly in_outer: number
    }[]
  }
  readonly minute_source: 'shelly' | null
  readonly grid_entity?: string | null
  readonly grid_factor?: number
  readonly history: readonly GridPoint[]
  readonly basis: 'raw' | 'corrected' | 'none'
  readonly limits: readonly number[]
  readonly reference_count: number
  readonly calibration: {
    readonly status: 'ready' | 'phases' | 'power' | 'insufficient' | 'unstable'
    readonly slope: number | null
    readonly candidate?: number | null
    readonly q25?: number | null
    readonly q75?: number | null
    readonly learn_up?: number
    readonly learn_down?: number
    readonly test_up?: number
    readonly test_down?: number
    readonly example?: { delta_kw: number; delta_v: number; slope: number } | null
    readonly before: number | null
    readonly after: number | null
    readonly learn_coverage?: number | null
    readonly test_coverage?: number | null
    readonly learn_both?: boolean
    readonly test_both?: boolean
    readonly learn_count: number
    readonly test_count: number
  }
}

export type GridObservation = GridHistory | (Sources & { readonly status: 'setup' | 'unavailable' })
