import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flush, languagePack, testContext } from '@/test/host'
import { mountSettings } from '@/test/mount'
import type { ClimateDeviceSettings, ClimateLoad, ClimateView } from '@/types/climate'
import type { BackendRequest, PanelSnapshot } from '@/types/host'
import { RequestError } from '@/utils/bridge'

const NOW = Date.parse('2026-12-19T10:00:00Z')
const MOUNT_ID = 'climate-root'
let root: HTMLElement
beforeEach(() => {
  root = document.createElement('div')
  root.id = MOUNT_ID
  document.body.append(root)
})
afterEach(() => root.remove())

const DEFAULT_DEVICE: ClimateDeviceSettings = {
  entity: '', room_entity: '', occupancy_entity: '', nominal_w: 2000, reheat_w: null, boost_w: null, gap_hold_k: 1, gap_reheat_k: 3,
  gap_boost_k: 4, sensor_offset_k: 0, comfort_margin_k: 0.2, hold_c: 16, manual_c: 21, hvac_mode: 'heat', fan_high: '', fan_quiet: '', plan_max_age_min: 15,
  manual_pause_min: 60, repeat_min: 0,
}
const LIVING: ClimateDeviceSettings = { ...DEFAULT_DEVICE, entity: 'climate.living', room_entity: 'sensor.room', fan_high: 'Max' }
const candidates = (configured: string[]): ClimateLoad['candidates'] => ({
  climate: [
    { entity: 'climate.living', name: 'Living room unit', state: 'heat', hvac_modes: ['off', 'heat'], fan_modes: ['Auto', 'Min', 'Max'], assumed_state: false, setpoint: true, suggested_fan_high: 'Max', suggested_fan_quiet: 'Min', configured: configured.includes('climate.living') },
    { entity: 'climate.bedroom', name: 'Bedroom unit', state: 'off', hvac_modes: ['off', 'heat', 'cool'], fan_modes: ['Auto', 'Quiet', 'High'], assumed_state: true, setpoint: true, suggested_fan_high: 'High', suggested_fan_quiet: 'Quiet', configured: configured.includes('climate.bedroom') },
  ],
  temperature: [{ entity: 'sensor.room', name: 'Room' }, { entity: 'sensor.bedroom', name: 'Bedroom temperature' }],
  occupancy: [{ entity: 'binary_sensor.home', name: 'Someone home' }],
})
const load = (devices: ClimateDeviceSettings[] = [LIVING], mode: ClimateLoad['mode'] = 'shadow'): ClimateLoad => ({
  mode, devices, candidates: candidates(devices.map(device => device.entity)), storage_error: false, status: null,
  defaults: { room_entity: 'sensor.room', device: DEFAULT_DEVICE },
})
const view = (overrides: Partial<ClimateView> = {}): ClimateView => ({
  mode: 'shadow', planning: true, presence: { state: 'sent', key: 'zone1-presence' }, devices: [{
    id: 'living', entity: 'climate.living', name: 'Living room unit', status: 'shadow', applied: null, plan_w: 3000, room_c: 19, target_c: 21,
    wanted: { setpoint_c: 23, fan_mode: 'Max', hvac_mode: 'heat', kind: 'plan', reason: 'plan_boost' }, warnings: [],
  }], ...overrides,
})

function open(options: { snapshot?: Partial<PanelSnapshot> & { climate?: ClimateView }; request?: (action: string, values: Record<string, unknown>) => unknown } = {}) {
  const calls: [string, Record<string, unknown>][] = []
  const request = vi.fn(async (action: string, values: Record<string, unknown> = {}) => {
    calls.push([action, values])
    if (options.request) return options.request(action, values)
    return action === 'climate' ? load() : {}
  }) as unknown as BackendRequest
  const refresh = vi.fn(async () => undefined)
  const context = testContext({ code: 'de', snapshot: { zone: 'Europe/Berlin', settings: {}, climate: view(), ...options.snapshot } as PanelSnapshot, request, now: NOW, refresh })
  mountSettings(context, MOUNT_ID, { historyStatus: 'history_available' })
  const messages = languagePack('de').messages
  const $ = <T extends Element = HTMLElement>(selector: string) => root.querySelector<T>(selector)
  const text = (selector: string) => $(selector)?.textContent?.replace(/\s+/g, ' ').trim() ?? ''
  const click = async (selector: string) => { $<HTMLElement>(selector)?.click(); await flush() }
  const set = async (selector: string, value: string) => {
    const element = $<HTMLInputElement | HTMLSelectElement>(selector)!
    element.value = value
    element.dispatchEvent(new Event(element.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }))
    await flush()
  }
  const show = async () => { await click('[data-section="heat"]') }
  return { calls, refresh, messages, $, text, click, set, show }
}

describe('heat area', () => {
  it('loads settings and shows the wanted set point of a device in trial operation', async () => {
    const { calls, text, $, show, messages } = open()
    await flush()
    expect($('#climate-area')).toBeNull()
    await show()
    expect(calls).toContainEqual(['climate', { load: true }])
    expect(text('[data-climate-device] strong')).toBe('Living room unit')
    const status = text('[data-climate-status]')
    expect(status).toContain(messages['climate.status_shadow'])
    expect(status).toContain('Sollwert: 23 °C')
    expect(status).toContain('Lüfter: Max')
    expect(status).toContain(messages['climate.reason_plan_boost'])
    expect(status).toContain('Raum: 19 °C')
    expect($('[data-climate-mode="shadow"]')?.getAttribute('aria-pressed')).toBe('true')
    expect($('[data-climate-mode="on"]')?.getAttribute('aria-pressed')).toBe('false')
    expect(text('[data-climate-note="mode"]')).toBe(messages['climate.mode_help_shadow'])
  })

  it('switches trial operation and off at once, but asks before it writes to the devices', async () => {
    const { calls, click, $, text, show, refresh, messages } = open()
    await show()
    calls.length = 0
    await click('[data-climate-mode="on"]')
    expect(text('[data-climate-confirm]')).toContain(messages['climate.confirm_on'])
    expect(calls).toEqual([])
    await click('[data-climate-action="cancel"]')
    expect($('[data-climate-confirm]')).toBeNull()
    expect(calls).toEqual([])
    await click('[data-climate-mode="on"]')
    await click('[data-climate-action="confirm"]')
    expect(calls).toEqual([['climate', { mode: 'on' }]])
    expect(refresh).toHaveBeenCalled()
    calls.length = 0
    await click('[data-climate-mode="off"]')
    expect(calls).toEqual([['climate', { mode: 'off' }]])
  })

  it('adds a device with the suggested fan levels and the room sensor of the heat pump and saves nulls for empty thresholds', async () => {
    const { calls, click, set, $, show } = open()
    await show()
    expect($('[data-climate-action="save"]')).toBeNull()
    await set('[name="climate_candidate"]', 'climate.bedroom')
    await click('[data-climate-action="add"]')
    const cards = Array.from(root.querySelectorAll<HTMLElement>('[data-climate-device]'))
    expect(cards.map(card => card.dataset['entity'])).toEqual(['climate.living', 'climate.bedroom'])
    const bedroom = cards[1]!
    expect(bedroom.querySelector<HTMLSelectElement>('[name="fan_high"]')?.value).toBe('High')
    expect(bedroom.querySelector<HTMLSelectElement>('[name="fan_quiet"]')?.value).toBe('Quiet')
    expect(bedroom.querySelector<HTMLSelectElement>('[name="room_entity"]')?.value).toBe('sensor.room')
    expect(bedroom.querySelector<HTMLSelectElement>('[name="hvac_mode"]')?.value).toBe('heat')
    calls.length = 0
    await click('[data-climate-action="save"]')
    const [action, values] = calls[0]!
    expect(action).toBe('climate')
    const devices = (values as { devices: ClimateDeviceSettings[] }).devices
    expect(devices.map(device => device.entity)).toEqual(['climate.living', 'climate.bedroom'])
    expect(devices[1]).toMatchObject({ reheat_w: null, boost_w: null, nominal_w: 2000, comfort_margin_k: 0.2, manual_c: 21, repeat_min: 0 })
  })

  it('discards edits and removes a device only in the draft until it is saved', async () => {
    const { calls, click, $, show } = open()
    await show()
    calls.length = 0
    await click('[data-climate-action="remove"]')
    expect($('[data-climate-device]')).toBeNull()
    expect(calls).toEqual([])
    await click('[data-climate-action="discard"]')
    expect($('[data-climate-device]')).not.toBeNull()
    expect($('[data-climate-action="save"]')).toBeNull()
  })

  it('names the rejected reason and field of the backend and keeps the edits', async () => {
    const { click, set, text, $, show, messages } = open({
      request: (action, values) => {
        if (action === 'climate' && 'devices' in values) throw new RequestError('rejected', 'invalid_settings', 'climate', { reason: 'out_of_range', fields: ['nominal_w', 'unknown_field'] })
        return load()
      },
    })
    await show()
    await set('[name="nominal_w"]', '50')
    await click('[data-climate-action="save"]')
    expect(text('[data-climate-note="message"]')).toBe(`${messages['climate.error_out_of_range']} ${messages['climate.field_nominal_w']}, ${messages['climate.check_fields']}`)
    expect($<HTMLInputElement>('[name="nominal_w"]')?.value).toBe('50')
    expect($('[data-climate-action="save"]')).not.toBeNull()
  })

  it('says what is missing: the EOS presence channel, the heat plan, unreadable settings and a failed cycle', async () => {
    const { text, $, show, messages } = open({ snapshot: { climate: view({ planning: false, storage_error: true, failed: true, presence: { state: 'channel_missing', key: 'zone1-presence' } }) } })
    await show()
    expect(text('[data-climate-note="presence"]')).toBe(messages['climate.presence_channel_missing']!.replace('{key}', 'zone1-presence'))
    expect(text('[data-climate-note="planning"]')).toBe(messages['climate.no_planning'])
    expect(text('[data-climate-note="storage"]')).toBe(messages['climate.storage_invalid'])
    expect(text('[data-climate-note="failed"]')).toBe(messages['climate.failed'])
    expect($('[data-climate-note="storage"]')?.getAttribute('role')).toBe('alert')
  })

  it('shows a hand intervention with its end and a device that cannot be reached', async () => {
    const { text, show, messages } = open({ snapshot: { climate: view({ devices: [{
      id: 'living', entity: 'climate.living', status: 'manual', paused_until: '2026-12-19T11:30:00Z', warnings: ['fan_mode_unavailable'],
      wanted: { setpoint_c: 21, fan_mode: null, hvac_mode: null, kind: 'manual', reason: 'no_plan' } }] }) } })
    await show()
    const status = text('[data-climate-status]')
    expect(status).toContain(messages['climate.status_manual'])
    expect(status).toContain('pausiert bis')
    expect(status).toContain(messages['climate.warning_fan_mode_unavailable'])
    expect(text('[data-climate-device] strong')).toBe('Living room unit')
  })

  it('says which power the plan value is: the electrical input, or the heat when EOS delivers no electrical series', async () => {
    const heat = open()
    await heat.show()
    expect(heat.text('[data-climate-status]')).toContain(heat.messages['climate.planned_heat']!.replace('{value}', '3.000'))
    root.replaceChildren()
    const electric = open({ snapshot: { climate: view({ devices: [{ ...view().devices[0]!, plan_w: 800, plan_basis: 'electric' }] }) } })
    await electric.show()
    const status = electric.text('[data-climate-status]')
    expect(status).toContain('Plan: 800 W elektrisch')
    expect(status).not.toContain(electric.messages['climate.planned_heat']!.slice(0, 20))
  })

  it('shows the comfort protection once, as the reason or beside another one, and keeps the margin editable', async () => {
    const wanted = { setpoint_c: 22, fan_mode: 'Max', hvac_mode: 'heat', kind: 'plan' }
    const reason = open({ snapshot: { climate: view({ devices: [{ ...view().devices[0]!, protecting: true, wanted: { ...wanted, reason: 'comfort_protection' } }] }) } })
    await reason.show()
    const only = reason.text('[data-climate-status]')
    expect(only).toContain(reason.messages['climate.reason_comfort_protection'])
    expect(only).not.toContain(reason.messages['climate.protecting'])
    expect(reason.$<HTMLInputElement>('[name="comfort_margin_k"]')?.value).toBe('0.2')
    root.replaceChildren()
    const beside = open({ snapshot: { climate: view({ devices: [{ ...view().devices[0]!, protecting: true, wanted: { ...wanted, reason: 'plan_boost' } }] }) } })
    await beside.show()
    const both = beside.text('[data-climate-status]')
    expect(both).toContain(beside.messages['climate.reason_plan_boost'])
    expect(both).toContain(beside.messages['climate.protecting'])
  })

  it('names the rated power a new device starts from when it comes from the EOS heat source', async () => {
    const { text, $, show, messages } = open({ request: () => ({ ...load(), defaults: { room_entity: 'sensor.room', device: { ...DEFAULT_DEVICE, nominal_w: 1500 }, nominal_source: 'eos' } }) })
    await show()
    expect(text('[data-climate-note="nominal"]')).toBe(messages['climate.nominal_from_eos']!.replace('{power}', '1.500'))
    root.replaceChildren()
    const plain = open()
    await plain.show()
    expect(plain.$('[data-climate-note="nominal"]')).toBeNull()
    expect($).toBeDefined()
  })

  it('offers no further device when every candidate is set up', async () => {
    const { $, show, messages, text } = open({ request: () => load([LIVING, { ...LIVING, entity: 'climate.bedroom' }]) })
    await show()
    expect($<HTMLSelectElement>('[name="climate_candidate"]')?.disabled).toBe(true)
    expect(text('[name="climate_candidate"] option')).toBe(messages['climate.no_candidates'])
  })
})
