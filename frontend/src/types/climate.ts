/** The heat area: climate devices set from the EOS heat plan (backend: bridge/climate.py). */

export const CLIMATE_MODES = ['off', 'shadow', 'on'] as const
export type ClimateMode = (typeof CLIMATE_MODES)[number]

/** Stored settings of one device; the backend validates every value and fills missing ones. */
export interface ClimateDeviceSettings {
  entity: string
  room_entity: string
  occupancy_entity: string
  nominal_w: number
  reheat_w: number | null
  boost_w: number | null
  gap_hold_k: number
  gap_reheat_k: number
  gap_boost_k: number
  sensor_offset_k: number
  comfort_margin_k: number
  hold_c: number
  manual_c: number
  hvac_mode: string
  fan_high: string
  fan_quiet: string
  plan_max_age_min: number
  manual_pause_min: number
  repeat_min: number
}

export interface ClimateCandidate {
  entity: string
  name: string
  state: string | null
  hvac_modes: string[]
  fan_modes: string[]
  assumed_state: boolean
  setpoint: boolean
  suggested_fan_high: string
  suggested_fan_quiet: string
  configured: boolean
}
export interface SensorCandidate { entity: string; name: string }

export interface DeviceWanted {
  setpoint_c: number | null
  fan_mode: string | null
  hvac_mode: string | null
  kind: string
  reason: string
}

/** What the backend decided and did for one device in the last cycle. */
export interface ClimateDeviceView {
  id: string
  entity: string
  name?: string | null
  status: string
  wanted?: DeviceWanted | null
  applied?: boolean | null
  /** Planned power of this device in W: the electrical input, or the heat when EOS delivers no electrical series. */
  plan_w?: number | null
  plan_basis?: 'electric' | 'heat' | null
  /** Comfort protection is active: the room is below the plan's minimum. */
  protecting?: boolean
  min_c?: number | null
  room_c?: number | null
  target_c?: number | null
  occupied?: boolean | null
  paused_until?: string | null
  warnings?: string[]
  state?: string | null
  fan_mode?: string | null
  setpoint_c?: number | null
  failure?: { reason: string; since: string } | null
}

export interface ClimateView {
  mode: ClimateMode
  devices: ClimateDeviceView[]
  /** False while the heat plan cannot exist: room and outdoor temperature are not configured. */
  planning?: boolean
  storage_error?: boolean
  failed?: boolean
  presence?: { state: 'none' | 'unknown' | 'pending' | 'sent' | 'channel_missing'; key: string }
}

export interface ClimateLoad {
  mode: ClimateMode
  devices: ClimateDeviceSettings[]
  candidates: { climate: ClimateCandidate[]; temperature: SensorCandidate[]; occupancy: SensorCandidate[] }
  defaults: { room_entity: string; device: ClimateDeviceSettings; nominal_source?: 'eos' | 'default' }
  storage_error: boolean
  status: ClimateView | null
}
