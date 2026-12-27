import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PLANT_CHECK_POLL_MS } from '@/stores/plantCheck'
import { backend } from '@/test/backend'
import { flush, languagePack, testContext } from '@/test/host'
import { mountPlantCheck } from '@/test/mount'
import type { BackendRequest, PanelSnapshot } from '@/types/host'
import type { CheckItem, PlantCheckReport } from '@/types/plantCheck'
import { savingOf } from '@/utils/plantCheck'

const NOW = Date.parse('2026-08-20T07:00:00Z')
const MOUNT_ID = 'plant-check-root'
let root: HTMLElement

// Every view the page shows in these tests, built by the real checks of the backend in one call.
const VIEWS = backend<Record<string, PlantCheckReport>>('plantCheck', {
  full: { site: 'example' },
  hidden: { site: 'example', dismissed: ['S5'] },
  empty: { site: 'empty', problems: ['recorder_missing'] },
  stopped: { site: 'stopped' },
  first: { site: 'none', checking: true },
  failed: { site: 'none' },
}, { now: NOW })

const SNAPSHOT = { zone: 'Europe/Berlin' }
// These tests look at the checks; the rest of the page has no figures yet.
const NO_FIGURES = backend<Record<string, unknown>>('whatIf', { none: { first: true } }).none

beforeEach(() => {
  root = document.createElement('div')
  root.id = MOUNT_ID
  document.body.append(root)
})
afterEach(() => {
  root.remove()
  vi.useRealTimers()
})

/** The page with answers of the backend: each request of the checks takes the next one, the last one repeats. */
async function open(answers: (PlantCheckReport | Error)[], code: 'de' | 'en' | 'es' = 'de', snapshot: object = SNAPSHOT) {
  const queue = [...answers]
  const request = vi.fn(async (action: string) => {
    if (action === 'what_if') return NO_FIGURES
    const answer = queue.length > 1 ? queue.shift()! : queue[0]!
    if (answer instanceof Error) throw answer
    return answer
  }) as unknown as BackendRequest
  const context = testContext({ code, snapshot: snapshot as PanelSnapshot, request, now: NOW })
  const page = mountPlantCheck(context, MOUNT_ID)
  await flush()
  const $ = <T extends Element = HTMLElement>(selector: string) => root.querySelector<T>(selector)
  const clean = (element: Element | null | undefined) => element?.textContent?.replace(/[ \t\n]+/g, ' ').trim() ?? ''
  const text = (selector: string) => clean($(selector))
  const all = (selector: string) => [...root.querySelectorAll(selector)].map(clean)
  const titles = (block: string) => all(`[data-block="${block}"] h3`)
  const click = async (element: Element | null | undefined) => {
    element?.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await flush()
  }
  const show = (area: string) => click($(`[data-area="${area}"]`))
  await show('health')
  return { request: vi.mocked(request), page, $, text, all, titles, click, show }
}

describe('plant check page', () => {
  it('shows the state at a glance', async () => {
    const page = await open([VIEWS.full!])
    expect(page.request).toHaveBeenCalledWith('plant_check', {})
    expect(page.text('[data-block="head"] h2')).toBe('3 Dinge solltest du dir ansehen')
    expect(page.text('.pc-stand')).toBe('Stand 20.08.2026 · Schaut nur zu und ändert nichts.')
    expect(page.all('[data-block="head"] .pc-key')).toEqual(['4 in Ordnung', '3 auffällig', '2 zur Info'])
    expect(page.$('[data-block="head"] .pc-ring')?.getAttribute('aria-label')).toBe('4 von 9 Prüfungen in Ordnung')
    expect(root.querySelectorAll('[data-block="head"] .pc-ring circle')).toHaveLength(9)
  })

  it('shows one card per system and leads to what stands out about it', async () => {
    const page = await open([VIEWS.full!])
    expect(page.all('.pc-system b')).toEqual(['Dach', 'Carport', 'Anbau', 'Werkstatt'])
    expect(page.all('.pc-system-total')[0]).toBe('6.574 kWh in 10 Monaten')
    expect(page.all('.pc-system-state')).toEqual(['unauffällig', 'liefert weniger', 'mehr als eingetragen', 'unauffällig'])
    // Twelve months, the missing ones empty.
    const bars = [...root.querySelectorAll<HTMLElement>('.pc-system:first-child .pc-months u')]
    expect(bars).toHaveLength(12)
    expect([bars[0]!.style.height, bars[2]!.style.height === '0']).toEqual(['0px', false])
    const scroll = vi.fn()
    const target = root.querySelector<HTMLElement>('[data-signature^="jump:carport:"]')!
    target.scrollIntoView = scroll
    await page.click(page.$('button.pc-system'))
    expect(scroll).toHaveBeenCalled()
    expect(document.activeElement).toBe(target)
    expect(target.dataset.signature).toBe('jump:carport:2026-08-02')
  })

  it('shows what stands out with its picture and the money of the grid draw', async () => {
    const page = await open([VIEWS.full!])
    expect(page.titles('findings')).toEqual([
      'Carport liefert deutlich weniger als früher', 'Anbau passt nicht zur Einstellung',
      'Strom aus dem Netz trotz geladenem Speicher', 'Stromzähler fehlt jeden Tag zur gleichen Zeit', 'Nachts läuft mehr als sonst',
    ])
    const findings = page.text('[data-block="findings"]')
    // A percent sign never starts a line of its own.
    expect(findings).toContain('Seit dem 2. August nur noch rund 35\u00a0% von früher, gemessen an den anderen Anlagen.')
    expect(findings).toContain('Dach lief normal weiter. Sieh nach, ob Schatten, Schmutz, Schnee oder ein Defekt dahintersteckt.')
    expect(findings).toContain('Liefert bis zu 1,2 kW, in EOS sind 0,4 kWp eingetragen.')
    expect(findings).toContain('Von 02:00 bis 02:25 Uhr kommen keine Werte, an 7 der letzten 7 Tage.')
    expect(findings).toContain('rund 420 W, davor rund 310 W')
    expect(findings).toContain('Das sind rund 57–107 € im Jahr.')
    const [days, weeks] = [...root.querySelectorAll('[data-block="findings"] .pc-columns')]
    expect(days?.getAttribute('aria-label')).toBe('Ertrag je Tag: vor dem 2. August rund 5,3 kWh, danach rund 1,9 kWh.')
    expect(days?.querySelectorAll('i').length).toBeGreaterThan(20)
    expect(weeks?.querySelectorAll('i')).toHaveLength(26)
    expect(page.text('[data-block="findings"] .pc-key.pc-dashed')).toBe('Eintrag 0,4 kWp')
    expect(page.all('.pc-compare b')).toEqual(['310\u00a0W', '420\u00a0W'])
    // The day of the change stands under its own bar.
    expect(page.all('[data-block="findings"] article:first-child .pc-axis span')).toEqual(['19. Juli', '2. Aug.', '15. Aug.'])
    expect(root.querySelector<HTMLElement>('.pc-split')?.style.left).toBe('50%')
    // The missing time of day and the grid draw of each night have their picture too.
    expect(page.$('.pc-day')?.getAttribute('aria-label')).toBe('Ein Tag von 0 bis 24 Uhr: Von 02:00 bis 02:25 Uhr fehlen die Werte.')
    expect(root.querySelectorAll('.pc-day u')).toHaveLength(1)
    expect(root.querySelectorAll('.pc-nights i')).toHaveLength(14)
    expect(page.$('.pc-nights')?.getAttribute('aria-label')).toBe('Netzbezug je Nacht in den letzten 14 Nächten: höchstens 90 W.')
    expect(page.text('.pc-key.pc-draw')).toBe('Netzbezug je Nacht, W')
  })

  it('draws a time of day that runs over midnight in two parts', async () => {
    const full = VIEWS.full!
    const gap = full.findings.find(item => item.code === 'gap_daily')!
    await open([{ ...full, findings: [{ ...gap, chart: { type: 'gap', parts: [[0, 60], [1380, 1440]] } }] }])
    const parts = [...root.querySelectorAll<HTMLElement>('.pc-day u')]
    expect(parts.map(part => part.style.width)).toEqual(['4.2%', '4.2%'])
  })

  it('lets the person choose a saving and shows what it is worth', async () => {
    const page = await open([VIEWS.full!])
    await page.show('base')
    expect(page.text('.ck-base h2')).toBe('310 W laufen bei dir immer, Tag und Nacht')
    expect(page.all('.ck-base > div:first-child p')).toEqual(['Das sind 2.700 kWh im Jahr.'])
    expect(page.text('.ck-base')).toContain('So sieht ein ruhiger Tag bei dir aus (6. August bis 19. August).')
    expect(page.text('.ck-result p')).toBe('Der untere Teil läuft Tag und Nacht durch.')
    expect(page.text('.ck-figure .ck-big')).toBe('24–45 €')
    expect(root.querySelectorAll('.ck-day g')).toHaveLength(24)
    const slider = page.$<HTMLInputElement>('.ck-slider input')!
    expect([slider.min, slider.max, slider.step, slider.value]).toEqual(['10', '200', '10', '50'])
    slider.value = '100'
    slider.dispatchEvent(new Event('input'))
    await flush()
    expect(page.text('.ck-slider output')).toBe('100 W')
    expect(slider.getAttribute('aria-valuetext')).toBe('100 W')
    expect(page.text('.ck-figure .ck-big')).toBe('48–90 €')
    // What is saved is taken from what always runs.
    const night = [...root.querySelectorAll('.ck-day g[data-hour="0"] rect')]
    expect(night.map(part => part.getAttribute('height'))).toEqual(['32.3', '15.4', '0'])
  })

  it('shows energy instead of money without a price and says when there is little to get', async () => {
    const full = VIEWS.full!
    const potential = full.potential as Extract<PlantCheckReport['potential'], { state: 'tip' }>
    expect(savingOf({ ...potential, price: null }, 50)).toEqual({ kwh: 438, low: null, high: null })
    let page = await open([{ ...full, potential: { ...potential, price: null }, largest: null }])
    await page.show('base')
    expect(page.text('.ck-figure .ck-big')).toBe('438 kWh')
    page.page.app.unmount()
    const little = { state: 'little', why: 'base', base_w: 80, base_kwh: 700, nights: 14, from: '2026-08-06', to: '2026-08-19', day: potential.day, now_w: null, may_include_heating: false } as const
    page = await open([{ ...full, potential: little }])
    await page.show('base')
    expect(page.text('.ck-base h2')).toBe('80 W laufen bei dir immer, Tag und Nacht')
    expect(page.text('.ck-result p')).toContain('Nur rund 80 W laufen bei dir immer.')
    expect([page.$('.ck-slider'), page.$('.ck-figure')]).toEqual([null, null])
  })

  it('says what runs at night in the season of heating and when the heating may be in the figure', async () => {
    const full = VIEWS.full!
    const potential = full.potential as Extract<PlantCheckReport['potential'], { state: 'tip' }>
    let page = await open([{ ...full, potential: { ...potential, now_w: 1200 } }])
    await page.show('base')
    expect(page.all('[data-note="heating"]')).toEqual(['Zurzeit sind es nachts mindestens 1.200 W, meist wegen der Heizung.'])
    page.page.app.unmount()
    page = await open([{ ...full, potential: { ...potential, may_include_heating: true } }])
    await page.show('base')
    expect(page.all('[data-note="heating"]')).toEqual(['Heizt du mit Strom, steckt das hier mit drin.'])
    page.page.app.unmount()
    page = await open([full])
    await page.show('base')
    expect(page.all('[data-note="heating"]')).toEqual([])
  })

  it('words the findings of a storage and of a limit', async () => {
    const full = VIEWS.full!
    const [drop] = full.findings
    const storage: CheckItem = {
      ...drop!, check: 'M2', code: 'storage_in_yield', severity: 'info', subject: 'Balkon', signature: 'storage:balkon',
      numbers: { days: 40, peak_kw: 1.9, rated_kw: 0.8, until: '2026-06-16' },
      chart: { type: 'days', split: '2026-06-17', values: [['2026-06-16', 4, 1.5], ['2026-06-17', 2.5, 0]] },
    }
    const limited = { ...drop!, numbers: { ...drop!.numbers, causes: false, limited: true, limit_kw: 0.8, storage_gone: true } }
    const page = await open([{ ...full, findings: [storage, limited] }])
    expect(page.titles('findings')[0]).toBe('Balkon: Bis zum 16. Juni zählte ein Speicher mit')
    const [first, second] = [...root.querySelectorAll('[data-block="findings"] article')].map(article => article.textContent ?? '')
    expect(first).toContain('An 40 Tagen kam auch im Dunkeln Strom, tagsüber bis 1,9 kW bei 0,8 kWp.')
    expect(second).toContain('Seitdem ist bei rund 0,8 kW Schluss.')
    expect(second).toContain('Vielleicht wurde ein Speicher abgeklemmt')
    expect(second).not.toContain('Schatten, Schmutz, Schnee oder ein Defekt')
    expect(page.$('[data-block="findings"] .pc-columns')?.getAttribute('aria-label')).toBe(
      'Ertrag je Tag vom 16. Juni bis 17. Juni, tagsüber und nachts.')
  })

  it('adds the further sentence a finding calls for', async () => {
    const full = VIEWS.full!
    const [drop, peak] = full.findings
    const page = await open([{ ...full, findings: [
      { ...drop!, severity: 'info', numbers: { ...drop!.numbers, curtailed: true } },
      { ...peak!, code: 'peak_low', numbers: { rated_kw: 5, peak_kw: 1, inverter_hint: true } },
    ] }])
    const findings = page.text('[data-block="findings"]')
    expect(findings).toContain('Weil fast nichts eingespeist wurde, kann auch das Abregeln bei vollem Speicher der Grund sein.')
    expect(findings).toContain('oder die Eintragung ist zu groß. Begrenzt ein kleinerer Wechselrichter die Leistung, '
      + 'kannst du das bei der PV-Fläche in EOS eintragen.')
  })

  it('lists what is in order, what is still open and a few notices', async () => {
    const snapshot = {
      ...SNAPSHOT,
      notices: Array.from({ length: 4 }, (_, index) => ({ id: `n${index}`, code: 'eos', severity: 'warning', message: 'notice.eos' })),
      resolved_notices: Array.from({ length: 3 }, (_, index) => ({ code: 'eos', at: `2026-08-20T0${index}:00:00Z` })),
    }
    const page = await open([VIEWS.full!], 'de', snapshot)
    expect(page.titles('ok')).toEqual(['Messwerte des Hauses', 'Solarleistung in der Nacht', 'Aussetzer am Tag', 'Ausfall einer Solaranlage'])
    expect(page.text('[data-block="unknown"]')).toContain('Zu „Werkstatt“ passt kein Eintrag in EOS.')
    expect(root.querySelectorAll('[data-block="notices"] .pc-notice:not(.pc-resolved)')).toHaveLength(3)
    expect(root.querySelectorAll('[data-block="notices"] .pc-resolved')).toHaveLength(2)
    expect(page.$('[data-block="notices"] a')?.getAttribute('href')).toBe('#notices')
    expect(page.text('[data-block="notices"] h2')).toBe('Meldungen')
  })

  it('hides a finding on request and shows the hidden ones again', async () => {
    const page = await open([VIEWS.full!, VIEWS.hidden!, VIEWS.full!])
    const signature = VIEWS.full!.findings[0]!.signature
    const asked = () => page.request.mock.calls.filter(([action]) => action === 'plant_check').at(-1)
    await page.click(page.$('[data-block="findings"] .pc-dismiss'))
    expect(asked()).toEqual(['plant_check', { dismiss: signature }])
    // A hidden finding can change what the page says about the saving, so that is asked for again.
    expect(page.request).toHaveBeenLastCalledWith('what_if', {})
    expect(page.titles('findings')).toHaveLength(4)
    expect(page.text('.pc-hidden')).toContain('Eine Meldung ist ausgeblendet.')
    await page.click(page.$('.pc-hidden button'))
    expect(asked()).toEqual(['plant_check', { restore: true }])
    expect(page.request).toHaveBeenLastCalledWith('what_if', {})
    expect(page.titles('findings')).toHaveLength(5)
    expect(page.$('.pc-hidden')).toBeNull()
  })

  it('says since when a system yields nothing, whether it sends zero or no values at all', async () => {
    const page = await open([VIEWS.stopped!])
    expect(page.titles('findings')).toEqual(['Garage liefert nichts mehr', 'Schuppen liefert nichts mehr'])
    const [garage, shed] = page.all('[data-block="findings"] article > p')
    expect(garage).toMatch(/^Seit dem 15\. August kommt nichts mehr, davor waren es rund [\d,]+ kWh am Tag\. Sieh nach Sicherung, Wechselrichter und Stecker\.$/)
    expect(shed).toContain('Seit dem 12. August kommen keine Werte mehr')
    expect(page.$('[data-block="findings"] .pc-columns')?.getAttribute('aria-label'))
      .toMatch(/^Ertrag je Tag: vor dem 15\. August rund [\d,]+ kWh, danach nichts\.$/)
    expect(page.all('.pc-system-state')).toEqual(['unauffällig', 'liefert nichts', 'liefert nichts'])
  })

  it('asks again while the backend is still checking', async () => {
    vi.useFakeTimers()
    const queue = [VIEWS.first!, VIEWS.full!]
    const request = vi.fn(async (action: string) => (action === 'what_if' ? NO_FIGURES : queue.length > 1 ? queue.shift()! : queue[0]!))
    const asked = () => request.mock.calls.filter(([action]) => action === 'plant_check').length
    const context = testContext({ code: 'de', snapshot: {} as PanelSnapshot, request: request as unknown as BackendRequest, now: NOW })
    const { app } = mountPlantCheck(context, MOUNT_ID)
    await vi.advanceTimersByTimeAsync(0)
    expect(root.textContent).toContain('Die erste Prüfung läuft.')
    expect(root.querySelector('[data-block="findings"]')).toBeNull()
    await vi.advanceTimersByTimeAsync(PLANT_CHECK_POLL_MS)
    expect(asked()).toBe(2)
    expect(root.querySelector('[data-block="findings"]')).not.toBeNull()
    await vi.advanceTimersByTimeAsync(5 * PLANT_CHECK_POLL_MS)
    expect(asked()).toBe(2)
    app.unmount()
  })

  it('says when it could not be loaded and tries again on request', async () => {
    for (const answer of [new Error('offline'), VIEWS.failed!]) {
      root.replaceChildren()
      const page = await open([answer, VIEWS.full!])
      expect(page.text('.pc-note')).toContain('Der Anlagen-Check konnte nicht geladen werden.')
      await page.click(page.$('.pc-note button'))
      expect(page.$('[data-block="findings"]')).not.toBeNull()
      page.page.app.unmount()
    }
  })

  it('never calls something in order that could not be checked and names what is missing', async () => {
    const page = await open([VIEWS.empty!])
    expect(page.text('.pc-problem')).toContain('weil der Recorder nicht läuft')
    expect(page.text('[data-block="head"] h2')).toBe('Noch nicht genug Werte zum Prüfen')
    expect(page.all('[data-block="head"] .pc-key')).toEqual(['9 noch offen'])
    expect(page.text('.pc-ring')).toBe('')
    expect([page.$('[data-block="ok"]'), page.$('[data-block="findings"]'), page.$('.pc-system')]).toEqual([null, null, null])
    expect(page.titles('unknown')).toHaveLength(9)
    expect(page.text('[data-block="unknown"]')).toContain('Es gibt keinen Sensor für den Ertrag der Solaranlage.')
    expect(page.text('[data-block="notices"] .pc-notice')).toBe('Keine offenen Meldungen.')
    await page.show('base')
    expect(page.text('.ck-base h2')).toBe('Grundlast: noch nicht messbar')
    expect(page.$('.ck-slider')).toBeNull()
  })

  it.each(['en', 'es'] as const)('words every block in %s', async code => {
    const texts = languagePack(code).messages
    const page = await open([VIEWS.full!], code)
    expect(page.text('h1')).toBe(texts['plant_check.title'])
    expect(page.titles('findings')).toHaveLength(5)
    expect(page.all('.pc-system')).toHaveLength(4)
    expect(root.textContent).not.toContain('{')
    expect([...root.querySelectorAll('[aria-label]')].map(element => element.getAttribute('aria-label')).join(' ')).not.toContain('{')
  })
})
