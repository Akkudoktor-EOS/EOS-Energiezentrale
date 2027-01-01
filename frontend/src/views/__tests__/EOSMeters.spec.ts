import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, shallowRef, type App } from 'vue'
import EOSMeters from '@/components/settings/EOSMeters.vue'
import { createSettingsStore, SETTINGS_STORE, type EOSMeter, type SettingsSnapshot } from '@/stores/settings'
import { flush, testContext, type TestContext } from '@/test/host'
import type { BackendRequest, PanelSnapshot } from '@/types/host'
import { RequestError } from '@/utils/bridge'

const row = (name: string, state: EOSMeter['state'], others: string[] = [], available = true): EOSMeter =>
  ({ name, state, others, available, problem: state === 'parallel' || state === 'outdated' })
let app: App
let root: HTMLElement
let host: TestContext
let request: ReturnType<typeof vi.fn>
let refresh: ReturnType<typeof vi.fn>

function mount(meters: EOSMeter[]) {
  host = testContext({ snapshot: {} as PanelSnapshot, request: request as BackendRequest, now: 0, code: 'de', refresh: refresh as () => Promise<void> })
  const settings = createSettingsStore({ ...host, locale: host.getLocale }, shallowRef<SettingsSnapshot>({}), { toast: vi.fn(), costsChanged: vi.fn() })
  app = createApp({ render: () => h(EOSMeters, { meters }) })
  app.provide(SETTINGS_STORE, settings)
  app.mount(root)
}
const select = (name: string) => root.querySelector<HTMLSelectElement>(`[name="meter_${name}"]`)
const options = (name: string) => [...select(name)?.options ?? []].map(option => option.value)
async function choose(name: string, value: string) {
  select(name)!.value = value
  select(name)!.dispatchEvent(new Event('change', { bubbles: true }))
  await flush()
}
const submit = async () => { root.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); await flush() }

beforeEach(() => {
  root = document.createElement('div'); document.body.append(root)
  request = vi.fn(async () => ({ ok: true }))
  refresh = vi.fn(async () => undefined)
})
afterEach(() => { app?.unmount(); root.remove() })

describe('energy meters of EOS', () => {
  it('offers what fits the state and names the other meters', () => {
    mount([row('solar', 'own'), row('grid_import', 'other', ['meter']), row('grid_export', 'missing', [], false), row('load', 'parallel', ['sensor.house'])])
    expect(select('solar')).toBeNull()
    expect(select('grid_export')).toBeNull()
    expect(options('grid_import')).toEqual(['', 'send'])
    expect(options('load')).toEqual(['', 'send', 'keep', 'leave'])
    expect(root.querySelector('[data-meter="load"]')!.textContent).toContain('sensor.house')
    expect(root.querySelector('[data-meter-problem]')).not.toBeNull()
  })

  it('sends only what was chosen, and nothing without a choice', async () => {
    mount([row('grid_import', 'other', ['meter']), row('load', 'parallel', ['meter2'])])
    await submit()
    expect(request).not.toHaveBeenCalled()
    expect(root.querySelector<HTMLButtonElement>('button')!.disabled).toBe(true)
    await choose('load', 'send')
    await submit()
    expect(request.mock.calls).toEqual([['eos_setup', { operation: 'meters', choices: { load: 'send' } }]])
    expect(refresh).toHaveBeenCalledOnce()
    expect(root.textContent).toContain(host.t('meters.done'))
  })

  it('says why EOS did not take the change and keeps the choice', async () => {
    request.mockRejectedValue(new RequestError('', 'invalid_settings', 'eos_setup', { reason: 'setup_save_failed' }))
    mount([row('load', 'parallel', ['meter'])])
    await choose('load', 'keep')
    await submit()
    expect(root.querySelector('[role="status"]')!.textContent).not.toBe('')
    expect(select('load')!.value).toBe('keep')
    expect(refresh).not.toHaveBeenCalled()
  })

  it('lets a former key be renewed while nothing is measured, but no other meter be replaced', () => {
    mount([row('solar', 'outdated', [], false), row('grid_import', 'other', ['meter'], false), row('load', 'parallel', ['meter'], false)])
    expect(options('solar')).toEqual(['', 'send'])
    expect(select('grid_import')).toBeNull()
    expect(options('load')).toEqual(['', 'keep', 'leave'])
  })

  it('shows no alarm when everything is right', () => {
    mount([row('load', 'accepted', ['roof'])])
    expect(root.querySelector('[data-meter-problem]')).toBeNull()
    expect(options('load')).toEqual(['', 'send', 'keep'])
  })
})
