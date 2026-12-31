import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mountDevice, mountUsage } from '@/test/mount'
import { history, NOW, snapshot } from '@/test/fixtures/device'
import { flush, testContext } from '@/test/host'
import type { BackendRequest, PanelSnapshot } from '@/types/host'

describe('optional grid monitor', () => {
  let root: HTMLElement
  beforeEach(() => {
    root = document.createElement('div')
    root.id = 'grid-monitor-root'
    document.body.append(root)
  })
  afterEach(() => { root.remove() })

  it.each(['device', 'report'])('only reads statistics on explicit open on the grid %s', async mode => {
    const request = vi.fn(async (action: string) => action === 'grid_observation'
      ? { status: 'setup', sensors: [], voltages: [] } : null)
    const context = {
      ...testContext({ code: 'de', snapshot: snapshot() as unknown as PanelSnapshot, request: request as BackendRequest, now: NOW }),
      getHistory: () => history(),
    }
    const page = mode === 'device' ? mountDevice(context, root.id) : mountUsage(context, root.id)
    const toggle = () => root.querySelector<HTMLButtonElement>('[data-area="grid"]')
    const requests = () => request.mock.calls.filter(([name]) => name === 'grid_observation')
    page.show('house')
    await flush()
    expect(toggle()).toBeNull()
    page.show('grid')
    await flush()
    expect(requests()).toHaveLength(0)
    expect(toggle()?.textContent).toContain('Netzmonitor')
    toggle()!.click()
    await flush()
    expect(toggle()?.getAttribute('aria-expanded')).toBe('true')
    expect(requests()).toHaveLength(1)
    expect(root.querySelector('[data-block="grid"]')?.textContent).toContain('Keine passende Spannung')
    toggle()!.click()
    await flush()
    expect(root.querySelector('[data-block="grid"]')).toBeNull()
    context.clock.now += 600_000
    page.show('grid')
    await flush()
    expect(requests()).toHaveLength(1)
    expect(toggle()?.getAttribute('aria-expanded')).toBe('false')
  })
})
