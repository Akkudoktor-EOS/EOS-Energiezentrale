import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { backend } from '@/test/backend'
import { flush, testContext } from '@/test/host'
import { mountAppliances } from '@/test/mount'
import type { BackendRequest, PanelSnapshot } from '@/types/host'
import { RequestError } from '@/utils/bridge'

const NOW = Date.parse('2026-11-11T12:00:00Z')
const PLUG = 'switch.dishwasher'
const PROGRAM = 'select.dishwasher_active_program'
const MACHINE = { name: 'Geschirrspüler', kind: 'dishwasher', energy_wh: 1200, duration_min: 180, entity: PROGRAM, program: 'eco_50',
  release_entity: 'binary_sensor.dishwasher_remote_start', state_entity: 'sensor.dishwasher_operation_state', state_ready: ['ready'], state_running: ['run', 'delayedstart'],
  power_switch: 'switch.dishwasher_power' }
const DISHWASHER = { name: 'Geschirrspüler', kind: 'dishwasher', energy_wh: 1200, duration_min: 180 }
let root: HTMLElement

beforeEach(() => {
  root = document.createElement('div')
  root.id = 'appliances-root'
  document.body.append(root)
})
afterEach(() => {
  root.remove()
  vi.unstubAllGlobals()
})

function open(rows: readonly unknown[], options: { planned?: number[][]; answer?: BackendRequest; status?: string; choices?: Record<string, unknown>; patch?: Record<string, unknown> } = {}) {
  const sent: Record<string, unknown>[] = []
  const toast = vi.fn()
  const request = (async (action: string, values: Record<string, unknown> = {}) => {
    expect(action).toBe('appliances')
    if (Object.keys(values).length) {
      sent.push(values)
      if (options.answer) return options.answer(action, values)
    }
    return { appliances: [], choices: options.choices ?? { control: [{ entity: PLUG, name: 'Steckdose Küche' }], power: [] } }
  }) as BackendRequest
  const computed = rows.length ? backend<Record<string, unknown>[]>('appliances', rows, { now: NOW, planned: options.planned ?? [] }) : []
  const appliances = options.patch ? computed.map(item => ({ ...item, ...options.patch })) : computed
  const context = testContext({ snapshot: { zone: 'Europe/Berlin', appliances, appliances_status: options.status ?? null } as unknown as PanelSnapshot, request, now: NOW })
  mountAppliances(context, 'appliances-root', toast)
  const click = async (action: string) => {
    root.querySelector<HTMLButtonElement>(`[data-appliance-action="${action}"]`)!.click()
    await flush()
  }
  const fill = async (name: string, value: string | boolean) => {
    const field = root.querySelector<HTMLInputElement>(`[name="${name}"]`)!
    if (typeof value === 'boolean') {
      field.checked = value
      field.dispatchEvent(new Event('change'))
    } else {
      field.value = value
      field.dispatchEvent(new Event(field.tagName === 'SELECT' ? 'change' : 'input'))
    }
    await flush()
  }
  const submit = async () => {
    root.querySelector('form')!.dispatchEvent(new Event('submit'))
    await flush()
  }
  const actions = () => [...root.querySelectorAll<HTMLElement>('.appliance-card [data-appliance-action]')].map(item => item.dataset['applianceAction'])
  return { sent, toast, click, fill, submit, actions, text: (selector: string) => root.querySelector(selector)?.textContent?.trim() ?? '' }
}

describe('household appliances', () => {
  it('creates an appliance, assigns its switch and closes the form', async () => {
    const { sent, toast, click, fill, submit, text } = open([])
    expect(text('.appliance-empty')).toContain('Geschirrspüler')
    await click('add')
    const auto = root.querySelector<HTMLInputElement>('[name="auto"]')!
    expect(auto.disabled).toBe(true)
    await fill('name', 'Geschirrspüler')
    await fill('energy_wh', '1.2')
    await fill('duration_min', '3.25')
    await fill('entity', PLUG)
    expect(root.querySelector('form')?.textContent).toContain('Steckdose Küche')
    await fill('auto', true)
    await submit()
    expect(sent).toEqual([{ save: { name: 'Geschirrspüler', kind: 'dishwasher', entity: PLUG, power_entity: '', energy_wh: 1200, duration_min: 195,
      window_start: '00:00', window_end: '00:00', repeat: 'request', auto: true, shadow: false } }])
    expect(root.querySelector('form')).toBeNull()
    expect(toast).toHaveBeenCalledWith('Gerät gespeichert')
  })

  it('offers the trial run only with an assigned entity and without the automatic start, and sends it', async () => {
    const { sent, click, fill, submit } = open([])
    await click('add')
    const shadow = root.querySelector<HTMLInputElement>('[name="shadow"]')!
    expect(shadow.disabled).toBe(true)
    await fill('name', 'Geschirrspüler')
    await fill('entity', PLUG)
    expect(shadow.disabled).toBe(false)
    await fill('shadow', true)
    await fill('auto', true)
    expect(shadow.disabled).toBe(true)
    await fill('auto', false)
    await submit()
    expect(sent[0]!['save']).toMatchObject({ entity: PLUG, auto: false, shadow: true })
  })

  it('shows the last start that the trial run recorded', async () => {
    const at = new Date(NOW - 10 * 3600_000).toISOString()
    const { text } = open([{ config: { ...MACHINE, auto: false, shadow: true }, action: 'schedule' }],
      { patch: { shadow_start: { at, program: 'eco_50' } } })
    expect(text('[data-shadow-start]')).toMatch(/^Probebetrieb: Start \d{2}:\d{2} protokolliert, Programm /)
  })

  it('shows no recorded start for an appliance without one', async () => {
    const { text } = open([{ config: { ...MACHINE, auto: false, shadow: true } }])
    expect(text('[data-shadow-start]')).toBe('')
  })

  it('marks the rejected field, keeps the entries and focuses it', async () => {
    const { click, fill, submit } = open([], { answer: async () => { throw new RequestError('', 'invalid_settings', 'appliances', { reason: 'entity_in_use', fields: ['entity'] }) } })
    await click('add')
    await fill('entity', PLUG)
    await submit()
    const field = root.querySelector<HTMLInputElement>('[name="entity"]')!
    expect(field.value).toBe(PLUG)
    expect(field.getAttribute('aria-invalid')).toBe('true')
    expect(document.activeElement).toBe(field)
    expect(root.querySelector('form')?.textContent).toContain('wird schon von einem anderen Gerät')
  })

  it('edits only after loading the stored values', async () => {
    const { sent, click, submit } = open([{ config: { ...DISHWASHER, entity: PLUG, auto: true, window_start: '08:00', window_end: '18:00' } }])
    await click('edit')
    await submit()
    expect(sent).toEqual([{ save: { ...DISHWASHER, id: 'geschirrspuler', entity: PLUG, power_entity: '', window_start: '08:00', window_end: '18:00', repeat: 'request', auto: true, shadow: false } }])
  })

  it.each([
    [undefined, undefined, 'Nicht eingeplant', ['schedule', 'start', 'edit', 'remove']],
    ['schedule', undefined, 'wartet auf den nächsten EOS-Plan', ['start', 'cancel', 'edit', 'remove']],
    ['schedule', [[2, 5]], 'Geplant von 15:00 bis 18:00', ['start', 'cancel', 'edit', 'remove']],
    ['schedule', [[-0.05, 3]], 'Jetzt ist die geplante Zeit (bis 16:00)', ['start', 'cancel', 'edit', 'remove']],
    ['start', undefined, 'Läuft seit 13:00, voraussichtlich bis 16:00', ['finish']],
  ])('offers what is possible in the state after %s with the plan %j', async (action, planned, state, expected) => {
    const { text, actions } = open([{ config: DISHWASHER, action }], planned ? { planned } : {})
    expect(text('.appliance-state')).toContain(state)
    expect(actions()).toEqual(expected)
  })

  it('asks for the program of a selection, presets the chosen one and sends what releases and confirms the start', async () => {
    const choices = { control: [{ entity: PROGRAM, name: 'Geschirrspüler Aktives Programm' }], power: [],
      release: [{ entity: MACHINE.release_entity, name: 'Geschirrspüler Fernstart' }], state: [{ entity: MACHINE.state_entity, name: 'Geschirrspüler Betriebszustand' }],
      switch: [{ entity: MACHINE.power_switch, name: 'Geschirrspüler Einschalter' }],
      programs: { [PROGRAM]: ['eco_50', 'auto_2'] }, chosen: { [PROGRAM]: 'eco_50' } }
    const { sent, click, fill, submit } = open([], { choices })
    await click('add')
    expect(root.querySelector('[name="program"]')).toBeNull()
    await fill('name', 'Geschirrspüler')
    await fill('energy_wh', '1.2')
    await fill('duration_min', '3')
    await fill('entity', PROGRAM)
    const program = root.querySelector<HTMLInputElement>('[name="program"]')!
    expect(program.value).toBe('')
    program.dispatchEvent(new Event('focus'))
    await flush()
    expect(program.value).toBe('eco_50')
    expect([...root.querySelectorAll('#appliance-programs option')].map(item => item.getAttribute('value'))).toEqual(['eco_50', 'auto_2'])
    await fill('release_entity', MACHINE.release_entity)
    await fill('state_entity', MACHINE.state_entity)
    await fill('power_switch', MACHINE.power_switch)
    expect(root.querySelector('form')?.textContent).toContain('Geschirrspüler Einschalter')
    await fill('state_ready', 'ready')
    await fill('state_running', 'run, delayedstart,')
    await submit()
    expect(sent).toEqual([{ save: { name: 'Geschirrspüler', kind: 'dishwasher', entity: PROGRAM, power_entity: '', energy_wh: 1200, duration_min: 180,
      window_start: '00:00', window_end: '00:00', repeat: 'request', auto: false, shadow: false, program: 'eco_50', release_entity: MACHINE.release_entity,
      state_entity: MACHINE.state_entity, state_ready: ['ready'], state_running: ['run', 'delayedstart'], power_switch: MACHINE.power_switch } }])
  })

  it('edits a stored selection with all its program values and shows why its start waits', async () => {
    const { sent, click, submit, text } = open([{ config: MACHINE }], { patch: { hint: 'release_missing' } })
    expect(text('.appliance-card [data-hint]')).toBe('Fernstart an der Maschine freigeben')
    expect(root.querySelector('.appliance-card [data-advice]')).toBeNull()
    await click('edit')
    expect(root.querySelector<HTMLInputElement>('[name="state_running"]')!.value).toBe('run, delayedstart')
    expect(root.querySelector<HTMLInputElement>('[name="power_switch"]')!.value).toBe(MACHINE.power_switch)
    await submit()
    expect(sent).toEqual([{ save: { ...DISHWASHER, id: 'geschirrspuler', entity: PROGRAM, power_entity: '', window_start: '00:00', window_end: '00:00', repeat: 'request', auto: false, shadow: false,
      program: 'eco_50', release_entity: MACHINE.release_entity, state_entity: MACHINE.state_entity, state_ready: ['ready'], state_running: ['run', 'delayedstart'],
      power_switch: MACHINE.power_switch } }])
  })

  it('shows the programs as Home Assistant names them while storing and sending the option itself', async () => {
    const choices = { control: [{ entity: PROGRAM, name: 'Geschirrspüler Aktives Programm' }], power: [],
      programs: { [PROGRAM]: ['eco_50', 'auto_2', 'unnamed_3'] }, chosen: { [PROGRAM]: 'eco_50' },
      labels: { [PROGRAM]: { eco_50: 'Eco 50 °C', auto_2: 'Auto 2' } } }
    const { sent, click, fill, submit, text } = open([{ config: MACHINE }], { choices })
    // The card names the program; the form offers the names beside the options and names the one entered.
    await flush()
    expect(text('.appliance-card [data-program]')).toBe('Programm: Eco 50 °C')
    await click('edit')
    expect([...root.querySelectorAll('#appliance-programs option')].map(item => [item.getAttribute('value'), item.textContent])).toEqual(
      [['eco_50', 'Eco 50 °C'], ['auto_2', 'Auto 2'], ['unnamed_3', '']])
    const program = root.querySelector<HTMLInputElement>('[name="program"]')!
    expect(program.value).toBe('eco_50')
    expect(program.parentElement!.querySelector('small')!.textContent).toBe('Eco 50 °C')
    await fill('program', 'auto_2')
    expect(program.parentElement!.querySelector('small')!.textContent).toBe('Auto 2')
    await fill('program', 'unnamed_3')
    expect(program.parentElement!.querySelector('small')!.textContent).toContain('EOS auswählt')
    await fill('program', 'auto_2')
    await submit()
    expect((sent[0]!['save'] as Record<string, unknown>)['program']).toBe('auto_2')
  })

  it('shows a program without a name as it is', async () => {
    const choices = { control: [], power: [], programs: { [PROGRAM]: ['eco_50'] }, labels: { 'select.other': { eco_50: 'Fremd' } } }
    const { text } = open([{ config: MACHINE }], { choices })
    await flush()
    expect(text('.appliance-card [data-program]')).toBe('Programm: eco_50')
  })

  it('names no program for an appliance that a switch starts', async () => {
    const { text } = open([{ config: DISHWASHER }])
    await flush()
    expect(root.querySelector('.appliance-card')).not.toBeNull()
    expect(text('.appliance-card [data-program]')).toBe('')
  })

  it('says that a device switched on does not get ready, without an error', async () => {
    const { text } = open([{ config: MACHINE }], { patch: { hint: 'power_on_unanswered' } })
    expect(text('.appliance-card [data-hint]')).toContain('eingeschaltet')
    expect(root.querySelector('.appliance-card .field-error')).toBeNull()
  })

  it('points a power switch of a device that starts programs to the program selection without touching it', async () => {
    const { sent, text } = open([{ config: { ...DISHWASHER, entity: PLUG } }], { patch: { advice: 'program_start' } })
    expect(text('.appliance-card [data-advice]')).toContain('Programmauswahl')
    expect(root.querySelector('.appliance-card [data-hint]')).toBeNull()
    expect(sent).toEqual([])
  })

  it('schedules on request and deletes only after confirmation', async () => {
    const { sent, click } = open([{ config: DISHWASHER }])
    await click('schedule')
    const answer = vi.fn(() => false)
    vi.stubGlobal('confirm', answer)
    await click('remove')
    answer.mockReturnValue(true)
    await click('remove')
    expect(sent).toEqual([{ schedule: 'geschirrspuler' }, { remove: 'geschirrspuler' }])
  })

  it('explains why EOS cannot plan and offers no changes to unreadable data', async () => {
    const { text } = open([], { status: 'unreadable' })
    expect(text('.appliance-alert')).toContain('appliances.json')
    expect(root.querySelector('[data-appliance-action="add"]')).toBeNull()
  })
})
