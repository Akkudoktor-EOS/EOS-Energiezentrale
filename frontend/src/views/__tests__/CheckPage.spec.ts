import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { WHAT_IF_POLL_MS } from '@/stores/whatIf'
import { backend } from '@/test/backend'
import { flush, languagePack, testContext } from '@/test/host'
import { mountPlantCheck } from '@/test/mount'
import type { BackendRequest, PanelSnapshot } from '@/types/host'
import type { PlantCheckReport } from '@/types/plantCheck'
import type { WhatIfExchange, WhatIfReport, WhatIfTable, WhatIfTariffTile, WhatIfUse } from '@/types/whatIf'
import { roundedAbout } from '@/utils/whatIf'

const NOW = Date.parse('2026-05-02T07:00:00Z')
const MOUNT_ID = 'check-page-root'
let root: HTMLElement

const CHECKS = backend<Record<string, PlantCheckReport>>('plantCheck', { full: { site: 'example' } }, { now: NOW }).full!
const FINE: PlantCheckReport = { ...CHECKS, warnings: 0, counts: { ok: 7, info: 1, unknown: 1 } }

// Every answer of the calculation, built by the real backend for an invented house.
const VIEWS = backend<Record<string, WhatIfReport>>('whatIf', {
  year: { base_w: 310 },
  limited: { run: { steerable: false } },
  reduced: { run: { grid_fee: 'modul1' } },
  dark: { run: { solar: false, storage: false, sun: false }, market: { consent: false, loaded: false } },
  darkAbroad: { run: { solar: false, storage: false, sun: false, germany: false }, market: { consent: false, loaded: false }, germany: false },
  selling: { run: { selling: true } },
  foreign: { run: { germany: false }, germany: false },
  offer: { run: { market: false }, market: { consent: false, loaded: false } },
  months: { run: { days: 150 } },
  unknown: { run: { state: 'unknown', kind: 'unknown' } },
  market: { run: { state: 'needs_market', kind: 'dynamic', market: false }, market: { consent: false, loaded: false } },
  abroad: { run: { state: 'abroad', kind: 'unknown', market: false, germany: false, price_ct: 21.4 }, market: { consent: false, loaded: false }, germany: false },
  grid: { run: { missing: { code: 'no_grid' } } },
  days: { run: { missing: { code: 'too_few_days', date: '2026-07-15' } } },
  bare: { run: { solar: false, storage: false } },
  storageOnly: { run: { solar: false } },
  solarOnly: { run: { storage: false } },
  counted: { findings: [{ code: 'storage_in_yield', subject: 'Balkon', numbers: { until: '2026-03-10' } }] },
  countedNow: { findings: [{ code: 'storage_on_meter', subject: 'Dach', numbers: {} }] },
  curtailed: { run: { curtailed: { state: 'unwanted', needs: null, kwh: 312.4 } } },
  curtailedMonths: { run: { days: 150, curtailed: { state: 'limited', needs: null, kwh: 818 } } },
  uncounted: { run: { curtailed: { state: 'uncounted', needs: 'sun', kwh: 8 }, market: false }, market: { consent: false, loaded: false } },
  uncountedSize: { run: { curtailed: { state: 'uncounted', needs: 'size', kwh: 8 } } },
  uncountedStorage: { run: { curtailed: { state: 'unknown', reason: 'own_storage' }, never: true } },
  uncountedAbroad: { run: { curtailed: { state: 'uncounted', needs: 'sun', kwh: 0 }, market: false, germany: false }, market: { consent: false, loaded: false }, germany: false },
  noExport: { run: { curtailed: { state: 'unknown', reason: 'no_export' } } },
  failedMarket: { market: { failed: true } },
  running: { first: true, checking: true },
  never: { first: true },
})

beforeEach(() => {
  root = document.createElement('div')
  root.id = MOUNT_ID
  document.body.append(root)
})
afterEach(() => {
  root.remove()
  vi.useRealTimers()
})

async function open(answers: (WhatIfReport | Error)[], checks: PlantCheckReport = FINE, code: 'de' | 'en' | 'es' = 'de') {
  const queue = [...answers]
  const request = vi.fn(async (action: string) => {
    if (action === 'plant_check') return checks
    const answer = queue.length > 1 ? queue.shift()! : queue[0]!
    if (answer instanceof Error) throw answer
    return answer
  })
  const context = testContext({ code, snapshot: { zone: 'Europe/Berlin' } as PanelSnapshot, request: request as unknown as BackendRequest, now: NOW })
  const page = mountPlantCheck(context, MOUNT_ID)
  await flush()
  const $ = <T extends Element = HTMLElement>(selector: string) => root.querySelector<T>(selector)
  const clean = (element: Element | null | undefined) => element?.textContent?.replace(/[ \t\n]+/g, ' ').trim() ?? ''
  const text = (selector: string) => clean($(selector))
  const all = (selector: string) => [...root.querySelectorAll(selector)].map(clean)
  const click = async (selector: string) => {
    $(selector)?.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await flush()
  }
  const tile = (area: string) => ({
    value: text(`[data-area="${area}"] strong`),
    line: text(`[data-area="${area}"] span`),
    pressed: $(`[data-area="${area}"]`)?.getAttribute('aria-pressed'),
  })
  return { request, page, $, text, all, click, tile }
}

describe('money at the top', () => {
  it('rounds coarser the larger the amount is', () => {
    expect([roundedAbout(2374), roundedAbout(1001), roundedAbout(999), roundedAbout(104), roundedAbout(99.4), roundedAbout(-0.4)])
      .toEqual([2350, 1000, 1000, 100, 99, 0])
    expect(Object.is(roundedAbout(-0.4), 0)).toBe(true)
  })

  it('shows what was saved and lets the person choose the time', async () => {
    const view = VIEWS.year!
    const saved = view.result!.saved!
    const page = await open([view])
    expect(page.text('[data-block="money"] p')).toBe('Deine Anlage spart dir')
    expect(page.text('.ck-big')).toBe(`rund ${roundedAbout(saved.year).toLocaleString('de-DE')} €`)
    expect(page.text('[data-block="money"] .ck-small'))
      .toBe('Gemessen: So viel mehr hätte dein Strom ohne Solar und Speicher gekostet, zum Preis von heute.')
    expect(page.all('[data-block="money"] .ck-switch button')).toEqual(['Letzter Monat', 'Letztes Jahr'])
    expect(page.$('[data-span="year"]')?.getAttribute('aria-pressed')).toBe('true')
    await page.click('[data-span="month"]')
    expect(page.text('.ck-big')).toBe(`rund ${roundedAbout(saved.month)} €`)
    expect(page.$('[data-span="month"]')?.getAttribute('aria-pressed')).toBe('true')
  })

  it('names the months below a year and the price of an unknown tariff', async () => {
    const page = await open([VIEWS.months!])
    expect(page.all('[data-block="money"] .ck-switch button')).toEqual(['Letzter Monat', 'Letzte 5 Monate'])
    page.page.app.unmount()
    const unknown = await open([VIEWS.unknown!])
    expect(unknown.text('[data-block="money"] .ck-small')).toContain('bei 35 ct je kWh')
  })

  it('says that the saving is a bit too high while a solar meter counted a storage', async () => {
    const page = await open([VIEWS.counted!])
    const note = () => page.text('[data-note="too_high"]')
    expect(note()).toBe('Etwas zu hoch: Bei „Balkon“ zählte bis zum 10. März ein Speicher als Solarertrag mit.')
    // Its days are over before the last month.
    await page.click('[data-span="month"]')
    expect(page.$('[data-note="too_high"]')).toBeNull()
    page.page.app.unmount()
    const still = await open([VIEWS.countedNow!])
    await still.click('[data-span="month"]')
    expect(still.text('[data-note="too_high"]')).toBe('Etwas zu hoch: Bei „Dach“ zählt ein Speicher als Solarertrag mit.')
  })

  it('says when the saving is only right without feed-in, because the dashboard has none', async () => {
    const page = await open([VIEWS.noExport!])
    expect(page.text('[data-note="no_export"]')).toBe('Nur richtig, wenn deine Anlage nichts einspeist: Im Energie-Dashboard steht keine Einspeisung.')
    page.page.app.unmount()
    expect((await open([VIEWS.year!])).$('[data-note="no_export"]')).toBeNull()
  })

  it('asks again once a finding is hidden, so that the note goes with it', async () => {
    let hidden = false
    const request = vi.fn(async (action: string, values: Record<string, unknown>) => {
      if (action !== 'plant_check') return hidden ? VIEWS.year! : VIEWS.countedNow!
      if ('dismiss' in values) hidden = true
      return hidden ? { ...CHECKS, findings: CHECKS.findings.slice(1), hidden: 1 } : CHECKS
    })
    const context = testContext({ code: 'de', snapshot: {} as PanelSnapshot, request: request as unknown as BackendRequest, now: NOW })
    const { app } = mountPlantCheck(context, MOUNT_ID)
    await flush()
    expect(root.querySelector('[data-note="too_high"]')).not.toBeNull()
    root.querySelector('[data-block="health"] .pc-dismiss')!.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await flush()
    expect(root.querySelector('[data-note="too_high"]')).toBeNull()
    expect(request.mock.calls.filter(([action]) => action === 'what_if')).toHaveLength(2)
    app.unmount()
  })

  it('says that the system costs more than it saves, without a sign, for the chosen time', async () => {
    const view = structuredClone(VIEWS.year!)
    Object.assign(view.result!.saved!, { year: 640, month: -7 })
    const page = await open([view])
    expect(page.text('[data-block="money"] p')).toBe('Deine Anlage spart dir')
    await page.click('[data-span="month"]')
    expect([page.text('[data-block="money"] p'), page.text('.ck-big')]).toEqual(['Deine Anlage kostet dich mehr, als sie spart', 'rund 7 €'])
    expect(page.text('[data-block="money"] .ck-small'))
      .toBe('Gemessen: So viel weniger hätte dein Strom ohne Solar und Speicher gekostet, zum Preis von heute.')
  })

  it('has no money without a saving, without today’s price and without measurements', async () => {
    for (const view of [VIEWS.market!, VIEWS.grid!, VIEWS.days!, VIEWS.never!]) {
      const page = await open([view])
      expect(page.$('[data-block="money"]')).toBeNull()
      page.page.app.unmount()
    }
  })
})

describe('tiles', () => {
  it('say at a glance what each area has', async () => {
    const view = VIEWS.year!
    const page = await open([view], CHECKS)
    expect(page.all('[data-area] b')).toEqual(['Läuft alles?', 'Grundlast', 'Was wäre, wenn?', 'Mein Tarif'])
    expect(page.tile('health')).toEqual({ value: '3 Sachen', line: 'solltest du dir ansehen', pressed: 'true' })
    expect(page.tile('base')).toEqual({ value: '310 W', line: 'laufen immer', pressed: 'false' })
    const best = view.result!.tiles.what_if
    expect(page.tile('whatif').value).toBe(best ? `+${roundedAbout(best.year).toLocaleString('de-DE')} €` : 'Passt so')
    const cheaper = view.result!.tiles.tariff.year!
    expect(cheaper).toMatchObject({ case: 'cheaper', key: 'section14a', without: null })
    expect(page.tile('tariff')).toMatchObject({ value: `−${roundedAbout(cheaper.value!)} €`, line: 'im Jahr durch §14a' })
  })

  it.each([
    ['storageOnly', 'im Jahr mit 4 kWp Solar'], ['bare', 'im Jahr mit 2 kWp Solar'],
    ['solarOnly', 'im Jahr mit 5 kWh Speicher'], ['year', 'im Jahr mit 5 kWh mehr Speicher'],
  ])('say "more" only of what the house already has (%s)', async (name, line) => {
    const page = await open([VIEWS[name]!])
    expect(page.tile('whatif').line).toBe(line)
  })

  it('say "more" solar to a house that has some', async () => {
    const view = structuredClone(VIEWS.year!)
    ;(view.result!.tiles as Record<string, unknown>).what_if = { solar: 4, storage: 0, year: 500, month: 40 }
    const page = await open([view])
    expect(page.tile('whatif').line).toBe('im Jahr mit 4 kWp mehr')
  })

  it('writes a recommendation that costs in the shown month with a minus', async () => {
    const view = structuredClone(VIEWS.year!)
    ;(view.result!.tiles as Record<string, unknown>).what_if = { solar: 0, storage: 5, year: 640, month: -7 }
    const page = await open([view])
    expect(page.tile('whatif').value).toBe('+640 €')
    await page.click('[data-span="month"]')
    expect(page.tile('whatif').value).toBe('−7 €')
  })

  it('open the checks only with warnings, else what would pay off', async () => {
    const page = await open([VIEWS.year!])
    expect(page.tile('health')).toEqual({ value: 'Alles gut', line: '10 von 11 geprüft', pressed: 'false' })
    expect(page.tile('whatif').pressed).toBe('true')
    await page.click('[data-area="health"]')
    expect(page.tile('health').pressed).toBe('true')
    expect(page.$('[data-block="health"]')).not.toBeNull()
  })

  it('never say a year without a year of measurements', async () => {
    const page = await open([VIEWS.months!])
    expect(page.tile('whatif')).toEqual({ value: '5 Monate', line: 'gemessen, ab einem Jahr mit Empfehlung', pressed: 'true' })
    expect(page.tile('tariff').line).not.toContain('im Jahr')
  })

  it('say in the tile why there is no figure', async () => {
    const lines: Record<string, string> = {
      market: 'Börsenpreise fehlen', grid: 'noch keine Zahlen', running: 'wird gerechnet', never: 'noch keine Zahlen',
    }
    for (const [name, line] of Object.entries(lines)) {
      const page = await open([VIEWS[name]!])
      expect([page.tile('whatif').value, page.tile('whatif').line, page.tile('tariff').line]).toEqual(['–', line, line])
      page.page.app.unmount()
    }
  })
})

describe('base load', () => {
  async function base(view: WhatIfReport, checks: PlantCheckReport = CHECKS) {
    const page = await open([view], checks)
    await page.click('[data-area="base"]')
    const slide = async (value: number) => {
      const slider = page.$<HTMLInputElement>('.ck-slider input')!
      slider.value = String(value)
      slider.dispatchEvent(new Event('input'))
      await flush()
    }
    return { ...page, slide }
  }

  it('offers to use less first and says what part of everything it is', async () => {
    const view = VIEWS.year!
    const page = await base(view)
    expect(page.all('[data-mode]')).toEqual(['Weniger verbrauchen', 'Dauernd einspeisen', 'Balkonsolar'])
    expect(page.$('[data-mode="less"]')?.getAttribute('aria-pressed')).toBe('true')
    expect(page.text('.ck-base h2')).toBe('310 W laufen bei dir immer, Tag und Nacht')
    expect(page.text('.ck-base > div:first-child p')).toBe('Das sind 2.700 kWh im Jahr, die Hälfte von allem.')
  })

  it('shows how much stays in the house when feeding in all the time', async () => {
    const view = VIEWS.year!
    const feed = view.result!.feed
    const page = await base(view)
    await page.click('[data-mode="feed"]')
    const start = feed.steps.indexOf(300)
    expect(page.text('.ck-slider output')).toBe('300 W')
    expect(page.text('.ck-figure .ck-big')).toBe(`${Math.round(feed.constant![start]! * 100)} %`)
    expect(page.text('.ck-figure .ck-small')).toBe('bleiben im Haus')
    const sentences = { good: 'Fast alles bleibt im Haus', part: 'Ein Teil geht ins Netz.', much: 'Das ist zu viel' }
    for (const index of [0, feed.steps.length - 1]) {
      await page.slide(index)
      expect(page.text('.ck-result p')).toContain(sentences[feed.constant_verdict![index]!])
    }
    expect(page.$('.ck-day polyline')).not.toBeNull()
    expect(page.all('.ck-base .pc-legend span')).toEqual(['läuft immer', 'kommt und geht', 'eingespeist'])
  })

  it('shows what a balcony system gives a house like this one', async () => {
    const view = VIEWS.year!
    const feed = view.result!.feed
    const page = await base(view)
    await page.click('[data-mode="balcony"]')
    expect(page.text('.ck-slider output')).toBe('800 W')
    expect(page.text('.ck-figure .ck-big')).toBe(`rund ${Math.round(feed.balcony![feed.balcony_steps.indexOf(800)]! * 20) * 5} %`)
    expect(page.text('.ck-result p')).toContain('wenn es sonst keine Solaranlage hat')
    expect(page.$('.ck-day polygon')).not.toBeNull()
    await page.slide(feed.balcony_steps.length - 1)
    expect(page.text('.ck-slider output')).toBe('2.000 W')
  })

  it('has only the saving without the values of the calculation', async () => {
    const page = await base(VIEWS.never!)
    expect(page.all('[data-mode]')).toEqual([])
    expect(page.$('.ck-slider')).not.toBeNull()
  })
})

describe('more solar and storage', () => {
  async function comparison(view: WhatIfReport) {
    const page = await open([view])
    await page.click('[data-area="whatif"]')
    const slider = (name: string) => page.$<HTMLInputElement>(`[data-slider="${name}"] input`)
    const slide = async (name: string, value: number | string) => {
      const input = slider(name)!
      input.value = String(value)
      input.dispatchEvent(new Event('input'))
      await flush()
    }
    const output = (name: string) => page.text(`[data-slider="${name}"] output`)
    return { ...page, slider, slide, output }
  }
  const euro = (value: number) => `${roundedAbout(Math.abs(value)).toLocaleString('de-DE')} €`

  it('opens at what pays off soonest with the figure of the calculated step', async () => {
    const view = VIEWS.year!
    const result = view.result!
    const table = result.tables[result.selected]!
    const add = table.added.indexOf(result.best!.storage)
    const page = await comparison(view)
    expect(page.text('[data-block="whatif"] h2')).toBe('Was bringt mehr Solar oder mehr Speicher?')
    expect(page.$(`[data-tariff="${result.selected}"]`)?.getAttribute('aria-pressed')).toBe('true')
    expect([page.slider('solar')!.value, page.slider('storage')!.value]).toEqual(['0', String(add)])
    expect([page.output('solar'), page.output('storage')]).toEqual(['nichts', '+5 kWh'])
    expect(page.slider('storage')!.getAttribute('aria-valuetext')).toBe('+5 kWh')
    expect(page.text('.ck-figure .ck-big')).toBe(euro(table.year[0]![table.now + add]!))
    expect(page.text('.ck-figure .ck-small')).toBe('weniger im Jahr')
    expect(page.text('.ck-sentence')).toMatch(/^Hier lohnt sich mehr Speicher noch\. Nach etwa \d+ Jahren bezahlt\.$/)
  })

  it('reads the calculated steps and calculates only the years', async () => {
    const view = VIEWS.year!
    const result = view.result!
    const table = result.tables[result.selected]!
    const page = await comparison(view)
    await page.slide('storage', 0)
    expect([page.text('.ck-sentence'), page.text('.ck-figure .ck-big')]).toEqual(['Schieb an den Reglern.', '0 €'])
    const most = table.solar.length - 1
    await page.slide('solar', most)
    expect(page.output('solar')).toBe('+8 kWp, rund 18 Module')
    expect(page.text('.ck-figure .ck-big')).toBe(euro(table.year[most]![table.now]!))
    expect(page.text('.ck-sentence')).toMatch(/^Das meiste kommt im Frühling und Sommer\. /)
    await page.slide('storage', 1)
    expect(page.text('.ck-figure .ck-big')).toBe(euro(table.year[most]![table.now + 1]!))
    expect(page.text('.ck-sentence'))
      .toContain(`Davon kommen ${euro(table.storage_year[most]![1]!)} vom Speicher.`)
    // The cost starts with the usual one of both and then stays what the person sets.
    expect(page.output('cost')).toBe('9.500 €')
    await page.slide('solar', 0)
    expect(page.output('cost')).toBe('1.500 €')
    await page.slide('cost', 50)
    expect(page.text('.ck-sentence')).toContain('Nach etwa einem Jahr bezahlt.')
    await page.slide('cost', page.slider('cost')!.max)
    expect(page.text('.ck-sentence')).toContain('Das bezahlt sich nicht.')
    const chosen = page.output('cost')
    await page.slide('solar', 1)
    expect(page.output('cost')).toBe(chosen)
  })

  it('shows the month and keeps the years of the whole year', async () => {
    const view = VIEWS.year!
    const result = view.result!
    const table = result.tables[result.selected]!
    const page = await comparison(view)
    const years = page.text('.ck-sentence')
    await page.click('[data-span="month"]')
    expect(page.text('.ck-figure .ck-big')).toBe(euro(table.month[0]![table.now + 1]!))
    expect(page.text('.ck-figure .ck-small')).toBe('weniger im letzten Monat')
    expect(page.text('.ck-sentence')).toBe(years)
    expect(page.text('[data-block="whatif"] h3')).toBe('So viel bringt ein Speicher im letzten Monat, je nach Größe')
  })

  it('names the months and no years below a year', async () => {
    const page = await comparison(VIEWS.months!)
    expect(page.slider('cost')).toBeNull()
    expect(page.output('storage')).toBe('+10 kWh')
    expect(page.text('.ck-figure .ck-small')).toBe('weniger in den letzten 5 Monaten')
    // No year, so nothing is recommended either.
    expect(page.text('.ck-sentence')).not.toContain('bezahlt')
    expect(page.text('.ck-sentence')).not.toContain('lohnt sich')
  })

  it('does not call more storage worthwhile when it never pays for itself', async () => {
    const page = await comparison(VIEWS.year!)
    await page.slide('cost', page.slider('cost')!.max)
    expect(page.text('.ck-sentence')).toBe('Das bezahlt sich nicht.')
  })

  it('draws what a storage brings by its size and on which days today’s was too small', async () => {
    const view = VIEWS.year!
    const result = view.result!
    const table = result.tables[result.selected]!
    const page = await comparison(view)
    const [now, more] = page.all('.ck-curve .ck-mark')
    expect(now).toBe(`${roundedAbout(table.curve_year[0]![table.now]!).toLocaleString('de-DE')} €dein Speicher heute`)
    expect(more).toContain('mit 5 kWh mehr')
    expect(page.$('.ck-curve svg')?.getAttribute('aria-label')).toContain('mit 5 kWh mehr')
    // The curve of the chosen row fills four fifths of the height, however much more solar would make a storage bring.
    const heights = page.$('.ck-curve-line')!.getAttribute('points')!.split(' ').map(point => Number(point.split(',')[1]))
    expect(Math.min(...heights)).toBe(20)
    const [small, left] = result.too_small[0]!
    expect(page.text('[data-days]'))
      .toBe(`An ${small} von 365 Tagen war dein Speicher zu klein, mit 5 kWh mehr ${left ? `noch an ${left}` : 'an keinem'}`)
    expect(root.querySelectorAll('.ck-days line')).toHaveLength(2)
    expect(root.querySelectorAll('.ck-days rect').length).toBeGreaterThan(365)
    await page.slide('storage', 0)
    expect(page.text('[data-days]')).not.toContain('mehr noch')
    expect(root.querySelectorAll('.ck-days line')).toHaveLength(1)
  })

  it('says with more solar chosen what the days and the curve would be then, next to today’s', async () => {
    const view = structuredClone(VIEWS.year!)
    const result = view.result!
    const solar = result.tables[result.selected]!.solar
    const counts = result.too_small as number[][]
    counts[0] = [45, 12, 0, 0]
    counts[solar.indexOf(4)] = [126, 80, 0, 0]
    counts[solar.indexOf(2)] = [0, 0, 0, 0]
    const page = await comparison(view)
    const days = () => page.text('[data-days]')
    const read = () => page.$('.ck-days')!.getAttribute('aria-label')
    expect(days()).toBe('An 45 von 365 Tagen war dein Speicher zu klein, mit 5 kWh mehr noch an 12')
    await page.slide('solar', solar.indexOf(4))
    const small = 'Mit 4 kWp mehr Solar wäre dein Speicher an 126 von 365 Tagen zu klein'
    expect(days()).toBe(`${small}, mit 5 kWh mehr noch an 80`)
    expect(read()).toBe(`Arbeit für deine 10 kWh an jedem Tag. ${days()}.`)
    expect(page.text('[data-block="whatif"] h3')).toBe('So viel bringt ein Speicher im Jahr mit 4 kWp mehr Solar, je nach Größe')
    await page.slide('storage', 2)
    expect(days()).toBe(`${small}, mit 10 kWh mehr an keinem`)
    await page.slide('storage', 0)
    expect(days()).toBe(`${small}, heute an 45`)
    await page.slide('solar', solar.indexOf(2))
    expect(days()).toBe('Mit 2 kWp mehr Solar würde dein Speicher immer reichen')
    await page.click('[data-span="month"]')
    expect(page.text('[data-block="whatif"] h3'))
      .toBe('So viel bringt ein Speicher im letzten Monat mit 2 kWp mehr Solar, je nach Größe')
    await page.slide('solar', 0)
    expect(days()).toBe('An 45 von 365 Tagen war dein Speicher zu klein')
    expect(read()).toBe('Arbeit für den Speicher an jedem Tag. Deine 10 kWh waren an 45 von 365 Tagen zu klein.')
  })

  it('names the solar of a house without any, and that its storage was enough so far', async () => {
    const view = VIEWS.storageOnly!
    const result = view.result!
    const solar = result.tables[result.selected]!.solar
    const page = await comparison(view)
    const days = () => page.text('[data-days]')
    await page.slide('storage', 0)
    await page.slide('solar', solar.indexOf(6))
    const count = result.too_small[solar.indexOf(6)]![0]!
    expect(count).toBeGreaterThan(0)
    expect(days()).toBe(`Mit 6 kWp Solar wäre dein Speicher an ${count} von 365 Tagen zu klein, heute an keinem`)
    await page.slide('solar', solar.indexOf(2))
    expect(days()).toBe('Auch mit 2 kWp Solar würde dein Speicher immer reichen')
  })

  it('says that more storage brings little once today’s is near its limit', async () => {
    const view = structuredClone(VIEWS.year!)
    const table = view.result!.tables[view.result!.selected]!
    ;(table.enough_year as boolean[])[0] = true
    const page = await comparison(view)
    expect(page.text('.ck-sentence')).toMatch(/^Mehr Speicher bringt dir kaum noch etwas\./)
  })

  it('draws a house without solar and storage without what it does not have', async () => {
    const page = await comparison(VIEWS.bare!)
    expect([page.text('[data-slider="solar"] span'), page.text('[data-slider="storage"] span')]).toEqual(['Solaranlage', 'Speicher'])
    expect([page.output('solar'), page.output('storage')]).toEqual(['2 kWp, rund 4 Module', 'nichts'])
    expect(page.$('.ck-days')).toBeNull()
    expect(page.$('.ck-curve .ck-now')).toBeNull()
    // Without a storage the curve still carries one value, so that it can be read.
    expect(page.text('.ck-curve .ck-mark')).toMatch(/^\+[\d.]+ €mit 10 kWh Speicher$/)
    // Without solar a storage saves nothing at a fixed price: say so, and draw no curve of nothing.
    await page.slide('solar', 0)
    await page.slide('storage', 1)
    expect([page.text('.ck-sentence'), page.text('.ck-figure .ck-big')]).toEqual(['Bei diesem Tarif spart das nichts.', '0 €'])
    expect(page.$('.ck-curve')).toBeNull()
  })

  it.each([
    ['dark', 'Für Solar fehlen noch die Sonnendaten.', 'Börsenpreise fehlen', 1],
    ['darkAbroad', 'Ohne eigene Solaranlage kann die Seite außerhalb Deutschlands noch nicht sagen', 'noch keine Zahlen', 0],
  ])('names no solar figure while the sun of the country is missing (%s)', async (name, sentence, tile, offers) => {
    const view = structuredClone(VIEWS[name]!)
    ;(view.result!.tiles as Record<string, unknown>).what_if = null
    const page = await open([view])
    expect(page.tile('whatif')).toMatchObject({ value: '–', line: tile })
    await page.click('[data-area="whatif"]')
    expect(page.text('[data-note="sun"]')).toContain(sentence)
    expect(root.querySelectorAll('.ck-market button.primary')).toHaveLength(offers)
    expect(page.$('[data-slider="solar"]')).toBeNull()
    expect(page.$('[data-slider="storage"]')).not.toBeNull()
  })

  it.each([
    ['curtailed', 'Im letzten Jahr blieben geschätzt 310 kWh Solarstrom ungenutzt, weil deine Anlage abgeregelt wurde. Sie sind hier mitgerechnet.'],
    ['curtailedMonths', 'In den letzten 5 Monaten blieben geschätzt 820 kWh Solarstrom ungenutzt, weil deine Anlage abgeregelt wurde. Sie sind hier mitgerechnet.'],
  ])('says how much solar power was curtailed and that it counts (%s)', async (name, sentence) => {
    const page = await comparison(VIEWS[name]!)
    expect(page.text('[data-note="curtailed"]')).toBe(sentence)
    expect(page.slider('storage')).not.toBeNull()
    page.page.app.unmount()
    expect((await comparison(VIEWS.year!)).$('[data-note="curtailed"]')).toBeNull()
  })

  it('says for what a storage was enough next to solar power that stayed unused', async () => {
    const view = structuredClone(VIEWS.curtailed!)
    ;(view.result!.too_small as number[][])[0]!.fill(0)
    const page = await comparison(view)
    expect(page.text('[data-days]')).toBe('Für deinen Verbrauch hat dein Speicher immer gereicht')
  })

  it.each([
    ['uncounted', 'kann die Seite erst mit den Sonnendaten schätzen', 'Börsenpreise fehlen', 1],
    ['uncountedAbroad', 'kann die Seite außerhalb Deutschlands noch nicht schätzen', 'noch keine Zahlen', 0],
    // The sun data would not help here.
    ['uncountedSize', 'erst schätzen, wenn in EOS die richtige Größe deiner Solaranlage steht', 'noch keine Zahlen', 0],
    ['uncountedStorage', 'Was mehr Speicher bringt, kann die Seite deshalb nicht schätzen', 'noch keine Zahlen', 0],
  ])('says nothing about a storage while nobody knows what stayed unused (%s)', async (name, sentence, tile, offers) => {
    const view = structuredClone(VIEWS[name]!)
    ;(view.result as { best: unknown }).best = null
    ;(view.result!.tiles as Record<string, unknown>).what_if = null
    const page = await comparison(view)
    expect(page.tile('whatif')).toMatchObject({ value: '–', line: tile })
    expect(page.text('[data-note="uncounted"]')).toContain(sentence)
    expect(root.querySelectorAll('.ck-market button.primary')).toHaveLength(offers)
    expect([page.slider('storage'), page.$('.ck-curve'), page.$('.ck-days'), page.$('[data-note="curtailed"]')]).toEqual([null, null, null, null])
    // What more solar brings is known: it starts at a usual size.
    expect(page.output('solar')).toBe('+4 kWp, rund 9 Module')
    await page.slide('solar', 0)
    expect(page.text('.ck-sentence')).toBe('Schieb an den Reglern.')
  })

  it('names the season of more solar only where its surplus is paid', async () => {
    const view = structuredClone(VIEWS.year!)
    const table = view.result!.tables[view.result!.selected]!
    const page = await comparison(view)
    await page.slide('storage', 0)
    await page.slide('solar', 2)
    expect(page.text('.ck-sentence')).toContain('Das meiste kommt im Frühling und Sommer.')
    page.page.app.unmount()
    ;(table as { surplus_paid: boolean }).surplus_paid = false
    const unpaid = await comparison(view)
    await unpaid.slide('storage', 0)
    await unpaid.slide('solar', 2)
    expect(unpaid.text('.ck-sentence')).not.toContain('Frühling')
  })

  it('asks for the missing feed-in before the figures, and only then', async () => {
    const page = await comparison(VIEWS.noExport!)
    expect(page.text('[data-note="export_missing"] p')).toContain('Im Energie-Dashboard steht keine Einspeisung.')
    expect(page.$('[data-note="export_missing"] a')?.getAttribute('href')).toBe('/config/energy')
    page.page.app.unmount()
    expect((await comparison(VIEWS.year!)).$('[data-note="export_missing"]')).toBeNull()
  })

  it('asks for a missing solar system before the figures, and only then', async () => {
    const view = structuredClone(VIEWS.year!)
    ;(view.result as { solar_missing: boolean }).solar_missing = true
    const page = await comparison(view)
    expect(page.text('[data-note="solar_missing"] p')).toContain('mittags weniger als nachts')
    expect(page.$('[data-note="solar_missing"] a')?.getAttribute('href')).toBe('/config/energy')
    page.page.app.unmount()
    expect((await comparison(VIEWS.year!)).$('[data-note="solar_missing"]')).toBeNull()
  })

  it('says above what the storage does for a tariff that sells, else only how it calculates', async () => {
    const view = VIEWS.selling!
    const page = await comparison(view)
    const note = () => page.text('[data-note="mode"]')
    const inHow = () => page.all('.ck-how[data-how] p').filter(line => line.startsWith('Gerechnet ist so'))
    const sentence = (key: 'own' | 'marketing' | 'dynamic') =>
      languagePack('de').messages[`check.what.mode.${view.result!.tables[key]!.mode}`]
    expect(page.$('[data-tariff="own"]')?.textContent).toContain('Dein Tarif heute')
    expect([note(), inHow()]).toEqual([sentence('own'), []])
    await page.click('[data-tariff="marketing"]')
    expect([note(), inHow()]).toEqual([sentence('marketing'), []])
    await page.click('[data-tariff="dynamic"]')
    expect([note(), inHow()]).toEqual(['', [sentence('dynamic')]])
    await page.click('[data-tariff="fixed"]')
    expect([note(), inHow()]).toEqual(['', []])
    expect(page.all('.ck-how[data-how] p')).toContain('Was der Speicher tun soll, kannst du bei „Mein Tarif“ unter „Annahmen ändern“ wählen.')
  })

  it.each([
    ['both', false, true],
    ['both', true, false],
    ['sell', false, false],
  ] as const)('tells who does not sell yet to ask the marketer about a storage that does both (%s, sells today: %s)', async (mode, today, asks) => {
    const view = structuredClone(VIEWS.year!)
    Object.assign(view.result!.tables.marketing!, { mode })
    Object.assign(view.result!.exchange!, { sells_today: today })
    const page = await comparison(view)
    await page.click('[data-tariff="marketing"]')
    const messages = languagePack('de').messages
    expect(page.text('[data-note="mode"]')).toBe([messages[`check.what.mode.${mode}`], ...asks ? [messages['check.what.mode_ask']] : []].join(' '))
  })

  /** The year view with its selected table changed. */
  function changed(edit: (table: WhatIfTable, result: NonNullable<WhatIfReport['result']>) => void, name = 'year') {
    const view = structuredClone(VIEWS[name]!)
    edit(view.result!.tables[view.result!.selected]!, view.result!)
    return view
  }

  it('says without a sign that a step costs more than today, and names no years', async () => {
    const view = changed(table => {
      for (const rows of [table.year, table.month] as number[][][]) rows[0]![table.now + 1] = -7
    })
    const page = await comparison(view)
    expect([page.text('.ck-sentence'), page.text('.ck-figure .ck-big'), page.text('.ck-figure .ck-small')])
      .toEqual(['Damit zahlst du mehr als heute.', '7 €', 'höhere Stromkosten im Jahr'])
    await page.click('[data-span="month"]')
    expect(page.text('.ck-figure .ck-small')).toBe('höhere Stromkosten im letzten Monat')
  })

  it('stands the areas of the curve on the zero line where a storage costs more than it brings', async () => {
    const view = changed(table => {
      (table.curve_year as number[][])[0] = table.sizes.map((_, index) => (index === 1 ? -100 : index * 20))
    })
    const page = await comparison(view)
    const points = (selector: string) => page.$(selector)!.getAttribute('points')!.split(' ').map(point => Number(point.split(',')[1]))
    const zero = points('.ck-curve-line')[0]!
    expect(zero).toBeLessThan(100)
    expect(points('.ck-curve-line')[1]).toBe(100)
    expect([points('.ck-curve-today')[0], points('.ck-curve-today').at(-1)]).toEqual([zero, zero])
  })

  it('says when the storage brings nothing next to more solar', async () => {
    const view = changed(table => {
      for (const row of table.storage_year as number[][]) row.fill(0)
    })
    const page = await comparison(view)
    await page.slide('solar', 2)
    expect(page.text('.ck-sentence')).toContain('Vom Speicher kommt dabei nichts.')
    expect(page.text('.ck-sentence')).not.toContain('Davon kommen')
  })

  it.each([
    ['less', 'Jede Kilowattstunde deines Speichers arbeitet dabei rund 12 % weniger.'],
    ['same', 'Jede Kilowattstunde deines Speichers arbeitet dabei etwa so viel wie heute.'],
    ['more', 'Jede Kilowattstunde deines Speichers arbeitet dabei rund 12 % mehr.'],
  ] as const)('says how much more storage makes each kWh work (%s)', async (kind, sentence) => {
    const view = changed(table => {
      (table.use_year[0]![1] as { work: WhatIfUse['work'] }).work = { case: kind, value: 12 }
    })
    const page = await comparison(view)
    expect(page.text('[data-note="use"]')).toBe(`${sentence} Was das für die Lebensdauer heißt, ist offen.`)
    // Without more storage there is nothing to compare.
    await page.slide('storage', 0)
    expect(page.$('[data-note="use"]')).toBeNull()
  })

  const whole = (value: number) => (Math.round(value) || 0).toLocaleString('de-DE').replace('-', '−')
  const cells = (page: { all: (selector: string) => string[] }, row: string) => page.all(`[data-row="${row}"] td`)

  it('shows next to each other what the plan does today and with the chosen step', async () => {
    const view = VIEWS.year!
    const table = view.result!.tables[view.result!.selected]!
    const [today, after] = [table.use_year[0]![0]!, table.use_year[0]![1]!]
    const page = await comparison(view)
    expect(page.all('[data-change] thead th')).toEqual(['heute', 'danach'])
    expect(cells(page, 'bought')).toEqual([today, after].map(use => `${whole(use.bought)} kWh${whole(use.spent)} €`))
    expect(cells(page, 'given')).toEqual([today, after].map(use => `${whole(use.given!)} kWh`))
    expect(cells(page, 'per_kwh')).toEqual([today, after].map(use => `${whole(use.per_kwh!)} kWh`))
    expect(cells(page, 'high_hours')).toEqual([today, after].map(use => `${whole(use.high_hours!)} Stunden`))
    expect(page.all('[data-change] p')).toEqual([
      'Beide Spalten sind gerechnet, als liefe alles nach Plan, nicht gemessen. Fast voll heißt: über 95 % geladen.',
      languagePack('de').messages['check.what.ageing'],
    ])
    await page.slide('storage', 0)
    expect(page.$('[data-change]')).toBeNull()
    await page.slide('solar', 2)
    expect(page.all('[data-change] p')).toHaveLength(1)
  })

  it('writes unknown and a dash where there is no figure and leaves out what is always nothing', async () => {
    const unknown = changed(table => {
      for (const use of [table.use_year[0]![0]!, table.use_year[0]![1]!]) Object.assign(use, { unused: null, sold: 0 })
    })
    const page = await comparison(unknown)
    expect(cells(page, 'unused')).toEqual(['unbekannt', 'unbekannt'])
    expect(page.$('[data-row="sold"]')).toBeNull()
    page.page.app.unmount()
    const none = await comparison(changed(table => {
      for (const use of [table.use_year[0]![0]!, table.use_year[0]![1]!]) Object.assign(use, { unused: 0, sold: 5, earned: -2 })
    }))
    expect(none.$('[data-row="unused"]')).toBeNull()
    expect(cells(none, 'sold')).toEqual(['5 kWh−2 €', '5 kWh−2 €'])
    none.page.app.unmount()
    // The first storage: none today, and no work of one to compare with.
    const first = await comparison(VIEWS.solarOnly!)
    for (const row of ['given', 'per_kwh', 'high_hours']) expect(cells(first, row)[0]).toBe('–')
    expect(cells(first, 'given')[1]).toMatch(/kWh$/)
    expect([first.$('[data-note="use"]'), first.all('[data-change] p').length]).toEqual([null, 1])
  })

  it('says when nobody can tell whether the system was curtailed', async () => {
    const page = await comparison(changed((_, result) => Object.assign(result, { curtailed_open: true })))
    expect(page.text('[data-note="curtailed_open"]')).toContain('Wenn ja, bringt Speicher mehr, als hier steht.')
    page.page.app.unmount()
    expect((await comparison(VIEWS.year!)).$('[data-note="curtailed_open"]')).toBeNull()
  })

  const STORAGE = { low: 6, high: 100, charge_kw: 5, discharge_kw: 4.54, grid_kw: 2.5, assumed: ['window', 'power', 'grid'] }
  const USED = 'Dein Speicher wird dabei zwischen 6 und 100 % genutzt, lädt mit höchstens 5 kW und liefert höchstens 4,5 kW. Mehr Speicher ändert daran nichts.'
  const ASSUMED = ['Welcher Bereich', 'Wie schnell er lädt oder liefert', 'Wie schnell er aus dem Netz']

  it.each([
    ['grid', 2.5, ['Aus dem Netz lädt er mit höchstens 2,5 kW.'], 3],
    // Chosen although EOS allows none.
    ['both', 0, ['In EOS darf er nicht aus dem Netz laden. Gerechnet wird, als dürfte er es mit derselben Leistung.'], 3],
    ['both', 5, [], 3],
    ['solar', 2.5, [], 2],
  ] as const)('says what it takes for today’s storage (%s, %s kW from the grid)', async (mode, grid, sentences, assumed) => {
    const page = await comparison(changed((table, result) => {
      Object.assign(table, { mode })
      Object.assign(result, { storage: { ...STORAGE, grid_kw: grid } })
    }))
    const lines = page.all('.ck-how[data-how] p')
    expect(lines.slice(1, 2 + sentences.length)).toEqual([USED, ...sentences])
    expect(ASSUMED.filter(start => lines.some(line => line.startsWith(start)))).toEqual(ASSUMED.slice(0, assumed))
  })

  it('takes a usual new storage without one today, and says nothing of one while it is unknown', async () => {
    const bare = await comparison(VIEWS.bare!)
    expect(bare.all('.ck-how[data-how] p')[1]).toBe('Ein neuer Speicher ist in der Rechnung in etwa zwei Stunden voll.')
    bare.page.app.unmount()
    const uncounted = await comparison(VIEWS.uncounted!)
    expect(uncounted.all('.ck-how[data-how] p').join(' ')).not.toMatch(/Speicher wird|neuer Speicher|Speicher tun|1 ct|Zum Vergleich|Annahmen ändern/)
  })

  it('compares with twice the power instead of more storage', async () => {
    const page = await comparison(changed(table => Object.assign(table, { faster: { year: 40, month: 0 } })))
    const line = () => page.all('.ck-how[data-how] p').find(text => text.startsWith('Zum Vergleich'))
    expect(line()).toContain('würde rund 40 € im Jahr sparen.')
    await page.click('[data-span="month"]')
    expect(line()).toContain('würde nichts sparen.')
  })

  it('writes amounts below zero with a real minus sign', async () => {
    const view = structuredClone(VIEWS.year!)
    ;(view.result as { proof: unknown }).proof = { calculated: -7, metered: -350, close: false }
    const page = await comparison(view)
    expect(page.all('.ck-how[data-how] p')).toContain('Zur Probe: Für den letzten Monat rechnet dieser Planer −7 €, dein Zähler kommt auf −350 €.')
  })

  it('says how it calculates and how close it is to the meter', async () => {
    const view = VIEWS.year!
    const proof = view.result!.proof!
    const page = await comparison(view)
    const [how, ...rest] = page.all('.ck-how[data-how] p')
    expect(how).toContain('der letzten zwölf Monate werden zweimal geplant')
    expect(rest).toContain(`Zur Probe: Für den letzten Monat rechnet dieser Planer ${proof.calculated} €, dein Zähler kommt auf ${proof.metered} €.`)
    expect(rest.some(line => line.startsWith('Die Rechnung passt hier nicht gut'))).toBe(!proof.close)
    expect(rest.at(-1)).toBe(`Grundlage: ${view.result!.period.measured} von 365 Tagen mit Messwerten.`)
  })

  it('offers the exchange prices and stops loading them', async () => {
    const offer = await comparison(VIEWS.offer!)
    expect(offer.text('.ck-market p')).toContain('Von deiner Anlage wird dabei nichts übertragen.')
    await offer.click('.ck-market button')
    expect(offer.request).toHaveBeenLastCalledWith('what_if', { market: true })
    offer.page.app.unmount()
    const page = await comparison(VIEWS.year!)
    expect(page.text('.ck-source span')).toBe('Preise: Bundesnetzagentur | SMARD.de')
    await page.click('.ck-source button')
    expect(page.request).toHaveBeenLastCalledWith('what_if', { market: false })
  })
})

describe('my tariff', () => {
  async function tariff(view: WhatIfReport) {
    const page = await open([view])
    await page.click('[data-area="tariff"]')
    const enter = async (field: string, value: string) => {
      const input = page.$<HTMLInputElement>(`[data-field="${field}"] input`)!
      input.value = value
      input.dispatchEvent(new Event('change'))
      await flush()
    }
    return { ...page, enter }
  }

  it('draws what each tariff would cost and marks the one of today', async () => {
    const view = VIEWS.year!
    const result = view.result!
    const page = await tariff(view)
    expect(page.text('[data-block="tariff"] h2')).toBe('Mit §14a wäre es günstiger gewesen')
    expect(page.$('[data-reason]')).toBeNull()
    expect(page.text('[data-block="tariff"] > div p')).toBe('Stromkosten im letzten Jahr mit deinem Haus, je nach Tarif.')
    const rows = page.all('.ck-bars li')
    expect(rows).toHaveLength(result.tariffs.length)
    expect(rows[0]).toContain('Fester Preis, 35 ct heute')
    expect(page.all('.ck-bars b')[0]).toBe(`${result.tariffs[0]!.year} €`)
    // Green is what the backend names: the tariffs clearly cheaper than today's.
    const green = result.tariffs.filter(row => page.$(`.ck-bars [data-tariff="${row.key}"]`)?.className.includes('ck-is-good'))
    expect(green.map(row => row.key)).toEqual(result.tiles.tariff.year!.good)
    expect(result.tiles.tariff.year!.good).not.toContain('dynamic')
    expect(page.text('[data-note="steered"]')).toBe('So gerechnet, als hätte EOS die ganze Zeit gesteuert.')
    expect(page.text('[data-block="tariff"]')).toContain('Die pauschale Minderung nach §14a')
    await page.click('[data-span="month"]')
    expect(page.all('.ck-bars b')[0]).toBe(`${result.tariffs[0]!.month} €`)
    expect(page.text('[data-block="tariff"] > div p')).toBe('Stromkosten im letzten Monat mit deinem Haus, je nach Tarif.')
  })

  it.each<[Omit<WhatIfTariffTile, 'good'>, string, string, string, string]>([
    [{ case: 'fits', key: 'fixed', value: null, without: null },
      'Passt so', 'keiner ist deutlich günstiger', 'Dein Tarif passt', 'Keiner ist deutlich günstiger.'],
    [{ case: 'beats_fixed', key: 'dynamic', value: 640, without: null },
      '−640 €', 'im Jahr gegenüber festem Preis', 'Dein Tarif passt', 'Rund 640 € weniger im Jahr als mit festem Preis.'],
    [{ case: 'cheaper', key: 'section14a', value: 350, without: 'marketing' },
      '−350 €', 'im Jahr ohne Direktvermarktung', 'Ohne Direktvermarktung wäre es günstiger gewesen', ''],
    [{ case: 'cheaper', key: 'dynamic', value: 90, without: 'section14a' },
      '−90 €', 'im Jahr ohne §14a', 'Ohne §14a wäre es günstiger gewesen', ''],
    [{ case: 'unknown', key: 'dynamic', value: null, without: null },
      'Dynamisch', 'wäre für dich am günstigsten', 'Ein dynamischer Tarif ist für dich am günstigsten', ''],
    [{ case: 'fee', key: 'marketing', value: null, without: null },
      'Kommt drauf an', 'auf die Gebühr deines Vermarkters', 'Es kommt auf die Gebühr deines Vermarkters an',
      'Trag sie unten ein, dann siehst du, welcher Tarif günstiger war.'],
  ])('says %o in the tile and in the area', async (tile, value, line, heading, reason) => {
    const view = structuredClone(VIEWS.year!)
    ;(view.result!.tiles.tariff as Record<string, WhatIfTariffTile>).year = { ...tile, good: [tile.key] }
    const page = await tariff(view)
    expect(page.tile('tariff')).toMatchObject({ value, line })
    expect(page.text('[data-block="tariff"] h2')).toBe(heading)
    expect(page.$('[data-reason]')?.textContent ?? '').toBe(reason)
    expect([...root.querySelectorAll('.ck-bars .ck-is-good')].map(row => row.getAttribute('data-tariff'))).toEqual([tile.key])
  })

  it('says that the storage brings less in everyday life where it lives on knowing weather and prices', async () => {
    const view = structuredClone(VIEWS.year!)
    Object.assign(view.result!, { foreseen: true })
    ;(view.result!.tiles.tariff as Record<string, WhatIfTariffTile>).year = { case: 'beats_fixed', key: 'dynamic', value: 640, without: null, good: ['dynamic'] }
    const page = await tariff(view)
    expect(page.text('[data-reason]')).toBe('Bis zu 640 € weniger im Jahr als mit festem Preis.')
    expect(page.text('[data-note="steered"]')).toBe('So gerechnet, als hätte EOS die ganze Zeit gesteuert und Wetter und Preise vorher gekannt. '
      + 'Im Alltag bringt der Speicher bei schwankenden Preisen etwas weniger. Das Urteil oben berücksichtigt das, die Balken nicht.')
  })

  /** The year view with selling at the exchange as given. */
  function selling(values: Partial<WhatIfExchange>) {
    const view = structuredClone(VIEWS.year!)
    Object.assign(view.result!.exchange!, values)
    return view
  }

  it.each([
    [{ earned: 1480, instead: 290, more: 140, left: 1050 }, false,
      'Bei der Direktvermarktung bringt der Verkauf an der Börse 1.480 € (ohne Umsatzsteuer) statt 290 € Vergütung. Dafür zahlst du 140 € mehr für Strom aus dem Netz. '
      + 'Bleiben bis zu 1.050 € im Jahr, davon geht die Gebühr des Vermarkters ab.'],
    [{ earned: 90, instead: 80, more: -5, left: 15 }, true,
      'Bei der Direktvermarktung bringt der Verkauf an der Börse mit Marktprämie 90 € (ohne Umsatzsteuer) statt 80 € Vergütung. Für Strom aus dem Netz zahlst du 5 € weniger. '
      + 'Bleiben bis zu 15 € im Jahr, davon geht die Gebühr des Vermarkters ab.'],
    [{ earned: 75, instead: 75, more: 0, left: 0 }, true,
      'Bei der Direktvermarktung bringt der Verkauf an der Börse mit Marktprämie 75 € (ohne Umsatzsteuer) statt 75 € Vergütung. '
      + 'Bleiben 0 € im Jahr, und die Gebühr des Vermarkters kommt noch dazu.'],
    [{ earned: 109, instead: 119, more: 12, left: -22 }, false,
      'Bei der Direktvermarktung bringt der Verkauf an der Börse 109 € (ohne Umsatzsteuer) statt 119 € Vergütung. Dafür zahlst du 12 € mehr für Strom aus dem Netz. '
      + 'Das ist ein Minus von 22 € im Jahr, und die Gebühr des Vermarkters kommt noch dazu.'],
  ])('says what selling at the exchange brings, to hold against the own bill (%o)', async (year, premium, sentence) => {
    const page = await tariff(selling({ year, premium }))
    expect(page.text('[data-note="exchange"]')).toBe(sentence)
  })

  it('says it for the chosen time, and nothing where nothing changes or nothing can be sold', async () => {
    const page = await tariff(selling({ month: { earned: 33, instead: 4, more: 18, left: 11 }, year: null }))
    expect(page.$('[data-note="exchange"]')).toBeNull()
    await page.click('[data-span="month"]')
    expect(page.text('[data-note="exchange"]')).toContain('Bleiben bis zu 11 € im letzten Monat,')
    page.page.app.unmount()
    const steady = await tariff(VIEWS.offer!)
    expect([steady.$('[data-note="exchange"]'), steady.$('[data-note="fee"]')]).toEqual([null, null])
  })

  it('names an assumed fee and leads to its field until the person entered one', async () => {
    const page = await tariff(selling({ fee_known: false }))
    const fee = VIEWS.year!.assumptions.marketing_fee_eur.value
    expect(page.text('[data-note="fee"]')).toBe(`Angenommene Gebühr: ${fee} € im Jahr. Gebühr eintragen`)
    const fields = page.$<HTMLDetailsElement>('.ck-assume')!
    expect(fields.open).toBe(false)
    await page.click('[data-note="fee"] button')
    const input = page.$<HTMLInputElement>('[data-field="marketing_fee_eur"] input')!
    expect([fields.open, document.activeElement]).toEqual([true, input])
    expect(page.text('[data-field="marketing_fee_eur"] small')).toBe('Grundgebühr mal zwölf, steht auf deiner Abrechnung.')
    // Enter takes the value that stands there: the own fee may be just the assumed one.
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' }))
    await flush()
    expect(page.request).toHaveBeenLastCalledWith('what_if', { assumptions: { marketing_fee_eur: fee } })
    page.page.app.unmount()
    expect((await tariff(selling({ fee_known: true }))).$('[data-note="fee"]')).toBeNull()
  })

  /** The bars of the tariffs with these yearly costs, in the order of the page. */
  async function drawn(costs: readonly number[]) {
    const view = structuredClone(VIEWS.year!)
    ;(view.result as { tariffs: unknown }).tariffs = view.result!.tariffs.map((row, index) => ({ ...row, year: costs[index]! }))
    const page = await tariff(view)
    const bars = [...root.querySelectorAll<HTMLElement>('.ck-bars u')]
    return {
      page,
      zero: page.$('.ck-bars')!.style.getPropertyValue('--ck-zero'),
      widths: bars.map(bar => bar.style.width),
      starts: bars.map(bar => bar.style.marginLeft),
      left: bars.map(bar => bar.classList.contains('ck-minus')),
      values: page.all('.ck-bars b'),
    }
  }

  it('draws costs below zero to the left of a common zero line and says what a minus means', async () => {
    const all = await drawn([-350, -347, -478, -495])
    expect([all.zero, all.widths, all.starts]).toEqual(['100%', ['70.7%', '70.1%', '96.6%', '100%'], ['29.3%', '29.9%', '3.4%', '']])
    expect(all.left).toEqual([true, true, true, true])
    expect(all.values).toEqual(['−350 €', '−347 €', '−478 €', '−495 €'])
    expect(all.page.$('.ck-bars.ck-signed')).not.toBeNull()
    expect(all.page.text('[data-note="minus"]')).toBe('Minus heißt: Du bekommst mehr, als du zahlst.')
    all.page.page.app.unmount()
    // Both signs: zero stands where the lowest value ends, and a tiny bar still shows.
    const mixed = await drawn([21, -2, 10, 0])
    expect(Number.parseFloat(mixed.zero)).toBeCloseTo(200 / 23, 5)
    expect([mixed.widths, mixed.starts]).toEqual([['91.3%', '8.7%', '43.5%', '1%'], ['8.7%', '', '8.7%', '8.7%']])
    expect(mixed.left).toEqual([false, true, false, false])
    mixed.page.page.app.unmount()
    // Next to the end of the track the bar stays inside it.
    expect((await drawn([2, -2000, 2, 2])).starts).toEqual(['99%', '', '99%', '99%'])
  })

  it('draws costs above zero from the left without a zero line', async () => {
    const usual = await drawn([1000, 500, 250, 2])
    expect([usual.zero, usual.widths, usual.starts]).toEqual(['', ['100%', '50%', '25%', '1%'], ['', '', '', '']])
    expect(usual.left).toEqual([false, false, false, false])
    expect([usual.page.$('.ck-signed'), usual.page.$('[data-note="minus"]')]).toEqual([null, null])
  })

  it('shows section 14a last and says why where no device can be dimmed', async () => {
    const page = await tariff(VIEWS.limited!)
    expect([...root.querySelectorAll('.ck-bars li')].map(row => row.getAttribute('data-tariff')))
      .toEqual(['fixed', 'dynamic', 'marketing', 'section14a'])
    expect(page.all('.ck-bars li > span').slice(2)).toEqual(['Dynamisch mit Direktvermarktung', 'Dynamisch mit §14a'])
    expect(page.text('[data-note="steerable"]')).toContain('§14a gibt es nur mit Wärmepumpe')
    expect(root.querySelector('.ck-bars [data-tariff="section14a"].ck-is-good')).toBeNull()
    page.page.app.unmount()
    const usual = await tariff(VIEWS.year!)
    expect(usual.$('[data-note="steerable"]')).toBeNull()
    expect(usual.all('.ck-bars li > span')[2]).toBe('dazu §14a')
  })

  it('says that the flat reduction needs no other tariff until somebody said that the house gets it', async () => {
    const page = await tariff(VIEWS.year!)
    expect(page.text('[data-note="flat"] p')).toBe('Tipp: Die pauschale Minderung nach §14a, rund 125 € im Jahr, gibt es meist auch ohne neuen Tarif. '
      + 'Dafür muss dein Speicher, deine Wallbox oder deine Wärmepumpe beim Netzbetreiber als steuerbar angemeldet sein. Fehlt sie auf deiner Stromrechnung, frag deinen Stromanbieter.')
    expect(page.text('[data-note="included"]')).toBe('Die Gebühr der Direktvermarktung ist schon verrechnet. '
      + 'Die pauschale Minderung nach §14a ist nur in den Balken mit §14a abgezogen.')
    expect(page.text('[data-note="flat"] button')).toBe('Die bekomme ich schon')
    await page.click('[data-note="flat"] button')
    expect(page.request).toHaveBeenLastCalledWith('what_if', { assumptions: { reduced: true } })
    page.page.app.unmount()
    // Without the exchange prices the fixed price stands alone, and the tip is just as true.
    const alone = await tariff(VIEWS.offer!)
    expect([alone.all('.ck-bars li').length, alone.$('[data-note="flat"]') === null, alone.$('[data-note="included"]')]).toEqual([1, false, null])
    alone.page.app.unmount()
    for (const view of [VIEWS.limited!, VIEWS.foreign!]) {
      const other = await tariff(view)
      expect(other.$('[data-note="flat"]')).toBeNull()
      other.page.app.unmount()
    }
  })

  it('counts the flat reduction in every bar of a house that gets it, and lets the person say otherwise', async () => {
    const page = await tariff(VIEWS.reduced!)
    expect(page.$('[data-note="flat"]')).toBeNull()
    expect(page.text('[data-note="included"]')).toBe('Die Gebühr der Direktvermarktung ist schon verrechnet. '
      + 'Die pauschale Minderung nach §14a ist in jedem Balken schon abgezogen. Die bekomme ich nicht')
    await page.click('[data-note="included"] button')
    expect(page.request).toHaveBeenLastCalledWith('what_if', { assumptions: { reduced: false } })
    page.page.app.unmount()
    // The windows of today's tariff only come together with it: nothing to say otherwise, and without selling no fee.
    const view = structuredClone(VIEWS.reduced!)
    Object.assign(view.result!, { flat: { case: 'sure', eur: 125 }, tariffs: view.result!.tariffs.filter(row => row.key !== 'marketing') })
    const sure = await tariff(view)
    expect(sure.text('[data-note="included"]')).toBe('Die pauschale Minderung nach §14a ist in jedem Balken schon abgezogen.')
    expect(sure.$('[data-note="included"] button')).toBeNull()
  })

  it('names direct marketing and the own tariff plainly', async () => {
    const view = structuredClone(VIEWS.selling!)
    ;(view.result!.tiles.tariff as Record<string, unknown>).year = { case: 'unknown', key: 'marketing', value: null, without: null, good: ['marketing'] }
    const page = await tariff(view)
    expect(page.tile('tariff')).toMatchObject({ value: 'Direktvermarktung', line: 'wäre für dich am günstigsten' })
    // "heute" is a mark of its own behind the name, so the name must not say it as well.
    expect(page.text('.ck-bars [data-tariff="own"] > span')).toBe('Dein Tarif heute')
    expect(page.text('.ck-bars [data-tariff="own"] > span em')).toBe('heute')
  })

  it('lets the person change the assumptions within their limits', async () => {
    const view = VIEWS.year!
    const page = await tariff(view)
    expect(root.querySelectorAll('[data-field]')).toHaveLength(9)
    expect(page.$<HTMLInputElement>('[data-field="fixed_price_ct"] input')?.value).toBe('35')
    expect(Boolean(page.$('[data-field="fixed_price_ct"] em'))).toBe(view.assumptions.fixed_price_ct.recognised)
    await page.enter('fixed_price_ct', '30')
    expect(page.request).toHaveBeenLastCalledWith('what_if', { assumptions: { fixed_price_ct: 30 } })
    const calls = page.request.mock.calls.length
    const [min, max] = view.limits.fixed_price_ct
    await page.enter('fixed_price_ct', String(max + 1))
    expect(page.text('[role="alert"]')).toBe(`Erlaubt sind ${min} bis ${max}.`)
    await page.enter('fixed_price_ct', '')
    expect(page.request.mock.calls.length).toBe(calls)
    await page.click('.ck-assume button')
    expect(page.request).toHaveBeenLastCalledWith('what_if', { assumptions: null })
    expect(page.$('[role="alert"]')).toBeNull()
  })

  it('lets the person choose what the storage does', async () => {
    const view = VIEWS.year!
    const page = await tariff(view)
    const select = page.$<HTMLSelectElement>('[data-field="storage_mode"] select')!
    expect(select.value).toBe(view.mode!.value)
    expect([...select.options].map(option => option.value)).toEqual(view.mode!.options)
    expect(page.all('[data-field="storage_mode"] option'))
      .toEqual(view.mode!.options.map(option => languagePack('de').messages[`check.assume.mode.${option}`]))
    const other = view.mode!.options.find(option => option !== view.mode!.value)!
    select.value = other
    select.dispatchEvent(new Event('change'))
    await flush()
    expect(page.request).toHaveBeenLastCalledWith('what_if', { assumptions: { storage_mode: other } })
  })

  it('has no German assumptions abroad and only the offer while prices are missing', async () => {
    const abroad = await tariff(VIEWS.foreign!)
    expect([...root.querySelectorAll('[data-field]')].map(element => element.getAttribute('data-field')))
      .toEqual(['fixed_price_ct', 'feed_in_ct', 'new_feed_in_ct', 'solar_cost_eur', 'storage_cost_eur', 'storage_mode'])
    expect(abroad.$('.ck-market')).toBeNull()
    abroad.page.app.unmount()
    // Without a solar system there is no feed-in payment of today to say anything about.
    const bare = await tariff(VIEWS.bare!)
    expect(root.querySelector('[data-field="feed_in_ct"]')).toBeNull()
    expect(root.querySelector('[data-field="new_feed_in_ct"]')).not.toBeNull()
    bare.page.app.unmount()
    const page = await tariff(VIEWS.market!)
    expect(page.$('.ck-bars')).toBeNull()
    expect(page.$('.ck-assume')).toBeNull()
    expect(page.$('.ck-market button')).not.toBeNull()
  })
})

describe('what is missing', () => {
  async function note(view: WhatIfReport) {
    const page = await open([view])
    await page.click('[data-area="whatif"]')
    return page
  }

  it('names the dashboard without grid consumption and links it', async () => {
    const page = await note(VIEWS.grid!)
    expect(page.text('[data-note="no_grid"] p'))
      .toBe('Dafür braucht die Seite das Energie-Dashboard von Home Assistant mit deinem Netzbezug.')
    expect(page.$('[data-note="no_grid"] a')?.getAttribute('href')).toBe('/config/energy')
  })

  it('says from which day on there is something', async () => {
    const page = await note(VIEWS.days!)
    expect(page.text('[data-note="too_few_days"]')).toBe('Dafür fehlen noch Messwerte. Ab dem 15. Juli steht hier etwas.')
  })

  it('offers the exchange prices where the tariff needs them, in Germany only', async () => {
    const page = await note(VIEWS.market!)
    expect(page.text('.ck-market p')).toContain('smard.de')
    await page.click('.ck-market button')
    expect(page.request).toHaveBeenLastCalledWith('what_if', { market: true })
    page.page.app.unmount()
    const abroad = await note(VIEWS.abroad!)
    expect(abroad.$('.ck-market')).toBeNull()
    expect(abroad.text('[data-note="abroad"]'))
      .toBe('Dein Tarif folgt der Börse. Außerhalb Deutschlands rechnet die Seite mit deinem mittleren Preis, 21,4 ct je kWh.')
  })

  it('names the price used for a tariff it did not recognise and tells of a failed load', async () => {
    const unknown = await note(VIEWS.unknown!)
    expect(unknown.text('[data-note="unknown"]'))
      .toBe('Ich konnte deinen Tarif nicht erkennen und rechne mit 35 ct je kWh. Unter „Annahmen ändern“ kannst du deinen Preis eintragen.')
    unknown.page.app.unmount()
    const failed = await note(VIEWS.failedMarket!)
    expect(failed.text('[data-note="market_failed"]')).toContain('morgen versucht es die Seite noch einmal')
  })

  it('waits for the first calculation and tries again after a failed one', async () => {
    vi.useFakeTimers()
    const request = vi.fn(async (action: string) => (action === 'plant_check' ? FINE : queue.length > 1 ? queue.shift()! : queue[0]!))
    const queue: (WhatIfReport | Error)[] = [VIEWS.running!, VIEWS.year!]
    const context = testContext({ code: 'de', snapshot: {} as PanelSnapshot, request: request as unknown as BackendRequest, now: NOW })
    const { app } = mountPlantCheck(context, MOUNT_ID)
    await vi.advanceTimersByTimeAsync(0)
    expect(root.querySelector('[data-note="collecting"]')?.textContent).toContain('Die erste Rechnung läuft')
    await vi.advanceTimersByTimeAsync(WHAT_IF_POLL_MS)
    expect(root.querySelector('[data-block="money"]')).not.toBeNull()
    expect(request.mock.calls.filter(([action]) => action === 'what_if')).toHaveLength(2)
    app.unmount()
    vi.useRealTimers()
    root.replaceChildren()
    const page = await note(VIEWS.never!)
    expect(page.text('[data-note="failed"] p')).toBe('Die Rechnung konnte nicht geladen werden.')
    await page.click('[data-note="failed"] button')
    expect(page.request).toHaveBeenLastCalledWith('what_if', {})
  })

  it.each(['en', 'es'] as const)('words the frame in %s', async code => {
    const texts = languagePack(code).messages
    const page = await open([VIEWS.year!], CHECKS, code)
    expect(page.text('[data-block="money"] p')).toBe(texts['check.money.title'])
    expect(page.all('[data-area] b')).toEqual(
      [texts['check.tile.health'], texts['check.tile.base'], texts['check.tile.what'], texts['check.tile.tariff']])
    expect(root.textContent).not.toContain('{')
    expect([...root.querySelectorAll('[aria-label]')].map(element => element.getAttribute('aria-label')).join(' ')).not.toContain('{')
  })
})
