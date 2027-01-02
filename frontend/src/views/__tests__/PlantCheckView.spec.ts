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

// What the yearly calculation found out about solar power that nothing took.
const CURTAILED = {
  state: 'unwanted', no_feed_in: false, storage: true, from: '2025-08-20', whole_year: true, days: 41, recent_days: 4, blind_days: 0,
  kwh: 312.4, recent_kwh: 52.3, unwanted_kwh: 187, eur: 13, recent_since: '2026-08-13', unwanted_since: '2026-08-03',
  weeks: [['2026-07-27', 0, 0], ['2026-08-03', 150, 0], ['2026-08-10', 3, 27]],
  periods: [
    { from: '2026-08-03', to: '2026-08-09', kwh: 151.2, why: 'silent' }, { from: '2026-07-30', to: '2026-08-01', kwh: 88.6, why: 'price' },
    { from: '2025-10-04', to: '2025-10-04', kwh: 6.2, why: 'full' },
  ],
}

// While nobody can say how much it was.
const NO_AMOUNT = { needs: 'sun', kwh: null, recent_kwh: null, unwanted_kwh: null, eur: null }

const WHOLE_YEAR = Array.from({ length: 53 }, (_, week) => [new Date(Date.UTC(2025, 7, 18 + 7 * week)).toISOString().slice(0, 10), 5, 40])

/** An energy meter of EOS as the plant check gets it. */
const meter = (state: string, more: object = {}) =>
  ({ state, others: [], key: 'energiezentrale-x', available: true, own_sensor: false, learns: null, former: false, ...more })

// Every view the page shows in these tests, built by the real checks of the backend in one call.
const VIEWS = backend<Record<string, PlantCheckReport>>('plantCheck', {
  full: { site: 'example' },
  hidden: { site: 'example', dismissed: ['S5'] },
  empty: { site: 'empty', problems: ['recorder_missing'] },
  stopped: { site: 'stopped' },
  first: { site: 'none', checking: true },
  failed: { site: 'none' },
  curtailed: { curtailed: CURTAILED },
  unmeant: { curtailed: { ...CURTAILED, unwanted_kwh: 300, eur: 0.4, storage: false, weeks: [['2026-08-03', 300, 0]] } },
  recent: { curtailed: { ...CURTAILED, state: 'recent' } },
  meant: { curtailed: { ...CURTAILED, state: 'wanted', whole_year: false } },
  neverIn: { curtailed: { ...CURTAILED, state: 'limited', kwh: 3389.6, days: 233, periods: [], weeks: WHOLE_YEAR } },
  uncounted: { curtailed: { ...CURTAILED, ...NO_AMOUNT, state: 'uncounted', blind_days: 272 } },
  unclear: { curtailed: { ...CURTAILED, ...NO_AMOUNT, state: 'unclear', blind_days: 40 } },
  never: { curtailed: { ...CURTAILED, state: 'none' } },
  noExport: { curtailed: { state: 'unknown', reason: 'no_export' } },
  meters: { meters: { status: 'ready', rows: {
    grid_import: meter('parallel', { others: ['node_red'] }), load: meter('other', { others: ['sensor.a'], own_sensor: true, learns: false }),
    solar: meter('own', { learns: false }) } } },
  metersFine: { meters: { status: 'ready', rows: { load: meter('own', { learns: true }) } } },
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
    expect(page.all('[data-block="head"] .pc-key')).toEqual(['4 in Ordnung', '3 auffällig', '2 zur Info', '2 noch offen'])
    expect(page.$('[data-block="head"] .pc-ring')?.getAttribute('aria-label')).toBe('4 von 11 Prüfungen in Ordnung')
    expect(root.querySelectorAll('[data-block="head"] .pc-ring circle')).toHaveLength(11)
  })

  it('says what is wrong with the energy meters of EOS and leads to where they are set', async () => {
    const page = await open([VIEWS.meters!])
    expect(page.titles('findings')).toEqual([
      'Mehrere Zähler für dieselbe Energie in EOS', 'EOS liest noch Sensoren der Energiezentrale', 'EOS lernt noch nicht aus deinen Zählern'])
    const cards = page.all('[data-signature^="meters:"]')
    expect(cards[0]).toContain('Betrifft: Netzbezug.')
    expect(cards[1]).toContain('Betrifft: Hausverbrauch.')
    expect(cards[2]).toContain('LoadAkkudoktorAdjusted')
    expect(cards[2]).toContain('PV-Prognose an die gemessene Erzeugung anpassen')
    const links = [...root.querySelectorAll('[data-signature^="meters:"] a')]
    expect(links.map(link => link.getAttribute('href'))).toEqual(Array(3).fill('#settings/wizard'))
    expect(root.textContent).not.toContain('node_red')
  })

  it('links nothing else to the settings and names meters that are in order', async () => {
    const other = await open([VIEWS.full!])
    expect(other.$('[data-block="findings"] a')).toBeNull()
    root.replaceChildren()
    const page = await open([VIEWS.metersFine!])
    expect(page.titles('ok')).toContain('Energiezähler in EOS')
    expect(page.titles('findings')).toEqual([])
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

  it('shows when the solar system was curtailed and what of it was not meant to be', async () => {
    const page = await open([VIEWS.curtailed!])
    const finding = page.text('[data-block="findings"] article')
    expect(page.titles('findings')).toEqual(['Deine Solaranlage wurde abgeregelt'])
    expect(finding).toContain('Im letzten Jahr hat sie an 41 Tagen zusammen geschätzt 310 kWh weniger geliefert, als die Sonne hergab')
    expect(finding).toContain('Rund 190 kWh davon waren vermutlich nicht gewollt. Eingespeist hätte das etwa 13 € gebracht.')
    const bars = [...root.querySelectorAll<HTMLElement>('.pc-curtailed i')]
    expect(bars.map(bar => [...bar.querySelectorAll('u')].map(part => part.style.height))).toEqual([['0%', '0%'], ['100%', '0%'], ['2%', '18%']])
    expect(bars[1]!.title).toBe('Woche ab 3. August: 150 kWh vermutlich nicht gewollt, 0 kWh vermutlich gewollt')
    expect(page.$('.pc-curtailed')?.getAttribute('aria-label')).toBe('Solarstrom, der je Woche ungenutzt blieb: höchstens 150 kWh.')
    expect(page.all('.pc-chart .pc-legend .pc-key')).toEqual(['vermutlich nicht gewollt', 'vermutlich gewollt'])
    expect(page.text('.pc-chart h4')).toBe('Wann am meisten, mit der vermuteten Ursache')
    // Days that belong together as one time, the largest first; an earlier year is named.
    expect([...root.querySelectorAll('.pc-times li')].map(row => [...row.children].map(part => part.textContent?.replace(/\s/g, ' ')))).toEqual([
      ['3.–9. August', '150 kWh', 'Speicher ohne Messwerte'], ['30. Juli – 1. August', '89 kWh', 'Börsenpreis bei null oder darunter'],
      ['4. Oktober 2025', '6 kWh', 'Speicher voll, nichts eingespeist'],
    ])
  })

  it('names one kind only once and leaves out money of less than a euro', async () => {
    const page = await open([VIEWS.unmeant!])
    const finding = page.text('[data-block="findings"] article')
    expect(finding).toContain('Das war vermutlich nicht gewollt.')
    expect(finding).toContain('Hast du einen Speicher, der im Energie-Dashboard fehlt?')
    expect(finding).not.toContain('€')
    expect(page.all('.pc-chart .pc-legend .pc-key')).toEqual([])
  })

  it.each([
    ['recent', 'Deine Solaranlage wird abgeregelt', 'In den letzten 30 Tagen hat sie an 4 Tagen zusammen geschätzt 52 kWh weniger geliefert', ['Jul', 'Aug', 'Aug']],
    ['meant', 'Deine Solaranlage wurde abgeregelt', 'Seit dem 20. August 2025 hat sie an 41 Tagen', ['Jul', 'Aug', 'Aug']],
    // Over a whole year the axis names a month every quarter.
    ['neverIn', 'Ohne Einspeisung bleibt Solarstrom ungenutzt', 'an 233 Tagen zusammen geschätzt 3.400 kWh ungenutzt, weil deine Anlage nichts einspeist', ['Aug', 'Nov', 'Feb', 'Mai', 'Aug']],
    ['uncounted', 'Ohne Einspeisung bleibt Solarstrom ungenutzt', 'wurde an bis zu 272 Tagen abgeregelt', []],
  ])('words the other kinds of curtailing (%s)', async (name, title, sentence, axis) => {
    const page = await open([VIEWS[name]!])
    expect(page.titles('findings')).toEqual([title])
    expect(page.text('[data-block="findings"] article')).toContain(sentence)
    expect(page.$('.pc-curtailed') !== null).toBe(axis.length > 0)
    expect(page.all('.pc-axis span')).toEqual(axis)
    expect(page.$('.pc-times') !== null).toBe(axis.length > 0 && name !== 'neverIn')
  })

  it('says that a system was hardly curtailed, or what is missing to tell', async () => {
    const fine = await open([VIEWS.never!])
    expect(fine.text('[data-block="ok"]')).toContain('Deine Solaranlage wurde nach der Schätzung kaum abgeregelt.')
    fine.page.app.unmount()
    const page = await open([VIEWS.noExport!])
    expect(page.text('[data-block="unknown"]')).toContain('Im Energie-Dashboard steht keine Einspeisung.')
    page.page.app.unmount()
    // Nothing tells whether there was any: neither a finding nor in order, and no amount.
    const unclear = await open([VIEWS.unclear!])
    expect(unclear.text('[data-block="unknown"]')).toContain('Ob deine Solaranlage abgeregelt wurde, lässt sich an deinen Zählern nicht ablesen.')
    expect(root.textContent).not.toContain('0 kWh')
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
    expect(page.text('[data-block="unknown"]')).toContain('etwa zehn Minuten nach dem Start von Home Assistant')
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
    expect(page.all('[data-block="head"] .pc-key')).toEqual(['11 noch offen'])
    expect(page.text('.pc-ring')).toBe('')
    expect([page.$('[data-block="ok"]'), page.$('[data-block="findings"]'), page.$('.pc-system')]).toEqual([null, null, null])
    expect(page.titles('unknown')).toHaveLength(11)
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

  it.each(['en', 'es'] as const)('words what it says about curtailing in %s', async code => {
    for (const name of ['curtailed', 'unmeant', 'recent', 'meant', 'neverIn', 'uncounted', 'unclear', 'never', 'noExport']) {
      const page = await open([VIEWS[name]!], code)
      expect(root.textContent).not.toMatch(/\{|plant_check\./)
      expect([...root.querySelectorAll('[aria-label],[title]')].map(element => `${element.getAttribute('aria-label')} ${element.getAttribute('title')}`).join(' ')).not.toMatch(/\{|plant_check\./)
      page.page.app.unmount()
    }
  })
})
