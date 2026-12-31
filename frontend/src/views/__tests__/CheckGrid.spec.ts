import { afterEach, describe, expect, it, vi } from 'vitest'
import { backend } from '@/test/backend'
import { flush, testContext } from '@/test/host'
import { createApp, h, shallowRef } from 'vue'
import { HOST, SNAPSHOT } from '@/composables/useHost'
import CheckGrid from '@/components/check/CheckGrid.vue'
import type { BackendRequest } from '@/types/host'

const end = Date.parse('2026-03-29T14:00:00Z')
const sensors = [{ id: 'sensor.meter_voltage', name: 'Meter L1' }]
const setup = { status: 'setup', sensors, voltages: [] }
const rows = Array.from({ length: 2016 }, (_, i) => ({
  time: new Date(end - (2016 - i) * 300_000).toISOString(),
  volts: [i === 2012 ? null : i >= 2013 ? 226 : 232 + Math.sin(i / 30)], power: null,
}))
const ready = { ...setup, status: 'ready', minute_source: null, voltages: [sensors[0]!.id], ...backend<object>('grid_observation', rows) }
const root = document.createElement('div')
root.id = 'grid-test'
let app: ReturnType<typeof createApp>
const tick = shallowRef(end)
const visible = shallowRef(false)
let clock: { now: number }
const get = (selector: string) => root.querySelector<HTMLElement>(selector)!
const click = async (selector: string) => { get(selector).click(); await flush() }
async function open(answers: unknown[], code: 'de' | 'en' | 'es' = 'de') {
  document.body.append(root)
  const request = vi.fn(async (action: string, _values?: object) => {
    if (action !== 'grid_observation') return null
    const reply = answers.shift()
    if (reply instanceof Error) throw reply
    return reply
  })
  const context = testContext({ code, snapshot: { zone: 'Europe/Berlin' }, request: request as BackendRequest, now: end })
  clock = context.clock
  tick.value = end
  visible.value = true
  app = createApp({ render: () => visible.value ? h(CheckGrid, { tick: tick.value }) : null })
  app.provide(HOST, { ...context, locale: context.getLocale })
  app.provide(SNAPSHOT, shallowRef(context.snapshot))
  app.mount(root)
  await flush()
  return request
}
async function openDetail(answers:unknown[],code:'de'|'en'|'es'='de') {
  const request=await open(answers,code)
  if (get('[data-mode="voltage"]')) await click('[data-mode="voltage"]')
  return request
}
afterEach(() => {
  app?.unmount()
  root.remove()
  localStorage.clear()
})

describe('grid index in the check', () => {
  it.each(['de', 'en', 'es'] as const)('opens an isolated history, preserving missing bins in %s', async code => {
    const request = await openDetail([ready], code)
    const chart = get('[role="slider"]')
    expect(chart.getAttribute('aria-valuemax')).toBe('95')
    expect(get('[data-index]').dataset.index).toBe('-2')
    expect(get('[data-basis]').dataset.basis).toBe('raw')
    expect(root.textContent).not.toContain('{')
    chart.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }))
    await flush()
    expect(get('[data-index]').dataset.index).toBe('missing')
    await click('[data-days="7"]')
    expect(chart.getAttribute('aria-valuemax')).toBe('671')
    expect(request.mock.calls.filter(([action]) => action === 'grid_observation')).toHaveLength(1)
    expect(request).toHaveBeenCalledTimes(1)
  })

  it('lets the browser choose voltage channels and reset to automatic selection', async () => {
    const request = await openDetail([setup, ready, setup])
    const select = get('[data-block="grid"] .cg-fields select') as HTMLSelectElement
    select.value = sensors[0]!.id
    select.dispatchEvent(new Event('change'))
    await flush()
    await click('[data-grid="apply"]')
    expect(request).toHaveBeenLastCalledWith('grid_observation', { voltages: ['sensor.meter_voltage'] })
    expect(get('[data-index]').dataset.index).toBe('-2')
    await click('[data-grid="auto"]')
    expect(request).toHaveBeenLastCalledWith('grid_observation', { voltages: [] })
    expect(get('[role="slider"]')).toBeNull()
  })

  it('does not present a broken or missing recorder as a neutral reading', async () => {
    await openDetail([new Error('private error'), { ...setup, status: 'unavailable' }, ready])
    expect(root.textContent).not.toContain('private error')
    await click('[data-grid="retry"]')
    expect(get('[data-index]')).toBeNull()
    await click('[data-grid="retry"]')
    expect(get('[data-index]').dataset.index).toBe('-2')
    expect((get('[data-block="grid"] .cg-fields select') as HTMLSelectElement).value).toBe(sensors[0]!.id)
  })

  it('keeps the measured curve while there is too little reference history', async () => {
    const partial = backend<object>('grid_observation', rows.slice(-96))
    await openDetail([{ ...ready, ...partial }])
    expect(get('[data-basis]').dataset.basis).toBe('none')
    expect(get('[data-index]').dataset.index).toBe('missing')
    expect(get('.cg-curve').getAttribute('d')).toContain('L')
    expect(get('.cg-plot .cg-typical')).toBeNull()
  })

  it('only reloads a visible chart and leaves the selected point in place', async () => {
    const request = await openDetail([ready, ready])
    const chart = get('[role="slider"]')
    chart.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }))
    await flush()
    const before = chart.getAttribute('aria-valuetext')
    // The local clock jumped forward between the two ends of this 24-hour window.
    expect(before).toContain('15:00')
    clock.now = tick.value = end + 1000
    await flush()
    expect(request.mock.calls.filter(([action]) => action === 'grid_observation')).toHaveLength(1)
    clock.now = tick.value = end + 300_000
    await flush()
    expect(chart.getAttribute('aria-valuetext')).toBe(before)
    expect(request.mock.calls.filter(([action]) => action === 'grid_observation')).toHaveLength(2)
    visible.value = false
    await flush()
    clock.now = tick.value = end + 600_000
    await flush()
    expect(request.mock.calls.filter(([action]) => action === 'grid_observation')).toHaveLength(2)
  })
})

describe('connection quality and scaling', () => {
  it('distinguishes high voltage, independent frequency and actual phase values', async () => {
    const high = backend<{ history: object[] }>('grid_observation', rows.map((r,i) =>
      i >= 2013 ? { ...r, volts: [242] } : r))
    await openDetail([{ ...ready, ...high, frequency_sensors: ['sensor.meter_frequency'],
      voltage_band: { expected: 1008, phases: [{ count: 1000, in_band: 997, in_outer: 998, min: 193, max: 254 }] },
      history: high.history.map((p,i) => ({...p, frequency: i === 671 ? 49.982 : null})) }])
    expect(get('[data-index]').dataset.index).toBe('2')
    expect(get('[data-rule="2"]').textContent).toContain('U >')
    expect(get('[data-hz]').textContent).toContain('49,982')
    expect(get('[data-model="2"]').textContent).toContain('55,9')
    expect((get('[data-grid-trace]') as HTMLDetailsElement).open).toBe(false)
    expect(get('[data-quality]').textContent).toContain('207')
    expect(get('[data-quality]').textContent).toContain('253')
    expect(get('[data-quality]').textContent).toContain('49,5')
    expect(get('[data-quality]').textContent).toContain('10 s')
    expect(get('[data-phase="1"]').textContent).toContain('254')
    await click('[data-mode="frequency"]')
    expect(get('.cg-frequency').getAttribute('d')).not.toContain('NaN')
    await click('[data-days="7"]')
    await click('[data-mode="voltage"]')
    await click('[data-min]')
    expect(get('[data-hz]').textContent).toContain('—')
    await click('[data-max]')
    expect(get('[data-index]').dataset.index).toBe('2')
    expect(get('[data-hz]').textContent).toContain('49,982')
  })
  it('keeps missing frequency distinct from a measured 50 Hz', async () => {
    await openDetail([ready])
    await click('[data-mode="frequency"]')
    expect(get('[data-hz]').textContent).toContain('—')
    expect(get('[data-frequency-gap]')).not.toBeNull()
    await click('[data-mode="voltage"]')
    expect(get('.cg-curve').getAttribute('d')).toContain('L')
  })
})

describe('the calculation for the selected quarter', () => {
  it('identifies measured inputs, their role and the active threshold, including a gap', async () => {
    const request = await openDetail([{ ...ready, grid_entity: 'sensor.exchange', grid_factor: -1 }])
    const trace = get('[data-grid-trace]')
    expect(get('[data-model-detail]')).toBeNull()
    expect(trace.textContent).toContain('Meter L1')
    expect(trace.textContent).toContain('sensor.meter_voltage')
    expect(trace.textContent).toContain('sensor.exchange')
    expect(trace.textContent).toContain('226 V')
    expect(trace.textContent).toContain('alle drei Phasen')
    expect(trace.querySelectorAll('tbody tr')).toHaveLength(2)
    expect(get('[data-rule="-2"]').getAttribute('aria-current')).toBe('true')
    expect(get('[data-verdict]').textContent).toContain('226 V <')
    get('[role="slider"]').dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }))
    await flush()
    expect(get('[data-verdict]').textContent).toContain('Messlücke')
    expect(trace.querySelector('[aria-current="true"]')).toBeNull()
    expect(trace.querySelector('tbody tr')?.textContent).toContain('—')
    expect(request.mock.calls.filter(([action]) => action === 'grid_observation')).toHaveLength(1)
  })
  it('explains the signed correction, calibration, phase means and a zero power crossing', async () => {
    const clean = rows.map(({ time }, i) => {
      const power = i % 12 < 6 ? 0 : -4000
      const u = 232 + Math.sin(i / 36) - power / 5000
      return { time, volts: [u - 1, u, u + 1], power }
    })
    await openDetail([{ ...ready, voltages: ['sensor.v1', 'sensor.v2', 'sensor.v3'], ...backend<object>('grid_observation', clean) }])
    expect(get('[data-basis]').dataset.basis).toBe('corrected')
    expect(get('[data-grid-trace]').querySelectorAll('tbody tr')).toHaveLength(4)
    expect(get('[data-adjustment]').textContent).toContain('V/kW')
    expect(get('[data-adjustment]').textContent).toContain('−4 kW')
    expect(get('[data-validation]').textContent).toContain('30 %')
    get('[role="slider"]').dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }))
    await flush()
    expect(get('[data-adjustment]').textContent).toContain('0 kW')
  })
  it('does not show a threshold rule without sufficient history', async () => {
    await openDetail([{ ...ready, ...backend<object>('grid_observation', rows.slice(-96)) }])
    expect(get('[data-rule]')).toBeNull()
    expect(get('[data-model-detail]')).toBeNull()
    expect(get('[data-verdict]').textContent).toContain('Index nicht verfügbar')
    expect(get('[data-grid-trace]').textContent).toContain('461')
  })
  it.each(['de','en','es'] as const)('traces both curves to signed five-minute values and the actual reference in %s', async code => {
    const clean = rows.map(({ time }, i) => {
      const power = i === 2014 ? 17000 : i % 12 < 6 ? -2000 : 5000
      const u = 231 + Math.sin(i / 36) - power / 5000
      return { time, volts: [u - 1, u, u + 1], power }
    })
    const answer = backend<{ history: object[] }>('grid_observation', clean)
    const request = await openDetail([{ ...ready, voltages: ['sensor.a', 'sensor.b', 'sensor.c'], ...answer }], code)
    expect(get('[data-index]')).not.toBeNull()
    expect(root.querySelectorAll('[data-model]')).toHaveLength(5)
    expect(get('[data-model="-2"]').textContent).toContain('45 %')
    expect(get('[data-model-detail]').textContent).toContain('kVA')
    expect(get('[data-model][aria-current]').dataset.model).toBe(get('[data-index]').dataset.index)
    const actual = get('[data-verdict]').textContent
    await click('[data-scenario="remote"]')
    expect(get('[data-model="-2"]').textContent).toContain('37 %')
    expect(get('[data-verdict]').textContent).toBe(actual)
    expect(root.textContent).not.toContain('}}')
    expect(get('.cg-plot .cg-adjusted').getAttribute('d')).toContain('L')
    expect(get('.cg-plot .cg-faint').getAttribute('d')).not.toEqual(get('.cg-plot .cg-adjusted').getAttribute('d'))
    expect(get('[data-grid-trace]').textContent).toContain('Home Assistant')
    expect(get('[data-delta]').textContent).toContain('+')
    expect(get('[data-adjustment]').textContent).toContain('9 kW')
    expect(get('[data-k]').textContent).toContain('V/kW')
    expect(get('[data-example]').textContent).toContain('V/kW')
    expect(get('[data-factors]').textContent).toContain('↑')
    expect(get('[data-grid-trace] tfoot').querySelectorAll('tr')).toHaveLength(3)
    const chart = get('[role="slider"]')
    chart.dispatchEvent(new KeyboardEvent('keydown', { key: 'Home', bubbles: true }))
    await flush()
    expect(get('[data-delta]').textContent).toContain('−')
    expect(get('[data-grid-trace]').textContent).not.toContain('Shelly')
    await click('[data-peak]')
    expect(chart.getAttribute('aria-valuenow')).toBe('95')
    expect(get('[data-adjustment]').textContent).toContain('9 kW')
    expect(root.textContent).not.toContain('{')
    expect(request.mock.calls.filter(([action]) => action === 'grid_observation')).toHaveLength(1)
  })
})

describe('weekly analysis inside the monitor', () => {
  it.each(['de','en','es'] as const)('compares the same week, keeps the selected quarter and reads no plans (%s)', async code => {
    const history=rows.filter((_,i)=>i%3===0).map((r,i)=>({
      time:r.time, index:i===4?-2:i===650?2:0, mean:230+i/100, corrected:231+i/100,
      power:1000, pv_kw:i/100, price_ct:60-i/10
    }))
    const request=await open([{...ready,history, basis:'corrected',calibration:{status:'ready',slope:1},
      price_entity:'sensor.price',pv_entity:'sensor.pv'}],code)
    await click('[data-mode="analysis"]')
    const slider=get('[data-week] [role="slider"]')
    expect(slider.getAttribute('aria-valuemax')).toBe('671')
    expect(get('[data-corr="clean-price"]').textContent).toContain('−1')
    expect(get('[data-corr="clean-pv"]').textContent).toContain('+1')
    await click('[data-filter="cheap"]')
    expect(get('[data-total]').textContent).toContain('68')
    await click('[data-filter="minus"]')
    expect(slider.getAttribute('aria-valuenow')).toBe('4')
    expect(get('[data-week-index]').textContent).toContain('−2')
    await click('[data-filter="plus"]')
    expect(slider.getAttribute('aria-valuenow')).toBe('650')
    await click('[data-filter="sun"]')
    await click('[data-hit="next"]')
    expect(slider.getAttribute('aria-valuenow')).toBe('651')
    await click('[data-differences]')
    expect(get('[data-corr="clean-pv"]').textContent).toContain('—')
    expect(get('[data-week]').textContent).not.toContain('grid.')
    expect(get('[data-week]').textContent).not.toContain('{')
    await click('[data-mode="state"]')
    await click('[data-mode="voltage"]')
    expect(get('[role="slider"]').getAttribute('aria-valuenow')).toBe('651')
    expect(request.mock.calls.filter(([action,args])=>action==='grid_observation' && !('minute_at' in (args??{})))).toHaveLength(1)
  })
  it('does not silently substitute measured voltage or 0 for missing sources', async () => {
    await open([ready])
    await click('[data-mode="analysis"]')
    expect(get('[data-corr="index-price"]').textContent).toContain('—')
    expect(get('[data-filter="minus"]').hasAttribute('disabled')).toBe(true)
    expect(get('[data-filter="cheap"]').hasAttribute('disabled')).toBe(true)
    expect(get('[data-week]').textContent).not.toMatch(/NaN|undefined|Infinity/)
    expect(get('[data-week-index]').textContent).toContain('—')
  })
})

describe('five-minute gradient view',()=>{
  it('compares generic five-minute hits with the prior index and excludes unobservable follow-up intervals',async()=>{
    const history=rows.filter((_,i)=>i%3===0).map((r,q)=>({
      time:r.time, index:[1,4,8].includes(q)?-1:0, mean:231,corrected:null,power:0,
      readings:[0,1,2].map(j=>({
        volts:q===9&&j===1?[null,231,231]:q===2&&j===1?[234,234,234]:[231,231,231],
        power:0
      }))
    }))
    const request=await open([{...ready,history,voltages:['L1','L2','L3']}])
    await click('[data-mode="gradients"]')
    expect(get('[data-open-taps]')).toBeNull()
    await click('[data-compare-steps]')
    await click('[data-before]')
    // Two opposite changes in one quarter count once. Missing measurements in quarter 9
    // disqualify the preceding quarter 8 as an observation opportunity.
    expect(get('[data-lag-rate]').textContent).toContain('1 / 2')
    expect(get('[data-tap-rate]').textContent).toContain('0 / 2')
    expect(get('[data-during]').textContent).toContain('5 min')
    await click('[data-after]')
    expect(get('[data-tap-rate]').textContent).toContain('2 / 2')
    expect(get('[data-lag-rate]')).toBeNull()
    expect(request).toHaveBeenCalledTimes(1)
  })

  it.each(['de','en','es'] as const)('shows synchronized phase steps, updates filters and shares the selected quarter (%s)',async code=>{
    const history=rows.filter((_,i)=>i%3===0).map((r,q)=>({
      time:r.time,index:0,mean:232,corrected:232,power:0,readings:[0,1,2].map(j=>{
        const high=q*3+j>=31 && q*3+j<102
        return {volts:high?[232,233,234]:[230,231,232],power:high?140:0}
      })
    }))
    const request=await open([{...ready,history,voltages:['L1','L2','L3']}],code)
    expect(get('[data-open-taps]')).toBeNull()
    await click('[data-mode="gradients"]')
    expect(get('[data-view="taps"]')).toBeNull()
    expect(get('[data-minute-track="gradient"]')).toBeTruthy()
    expect(get('[data-minute-event]').textContent).toContain('5 min · Home Assistant')
    expect(get('[data-minute-match]')).toBeNull()
    expect(get('[data-minute-retry]')).toBeNull()
    expect(get('[data-event-count]').textContent).toContain('2')
    expect(get('[data-gradient-detail]').textContent).toContain('−140')
    await click('[data-event="prev"]')
    expect(get('[data-gradient-detail]').textContent).toContain('+140')
    expect(get('[data-gradient-detail]').textContent).toContain('L3')
    await click('[data-watts="100"]')
    expect(get('[data-event-count]').textContent).toContain('0')
    await click('[data-watts="200"]')
    expect(get('[data-gradients]').textContent).not.toContain('grid.')
    expect(get('[data-gradients]').textContent).not.toMatch(/NaN|undefined|Infinity|\{[a-zA-Z]/)
    await click('[data-mode="analysis"]')
    expect(get('[data-week] [role=slider]').getAttribute('aria-valuenow')).toBe('10')
    expect(request).toHaveBeenCalledTimes(1)
  })
  it.each([1,2])('plots only the available channels for %i voltage sensors and explains missing events',async n=>{
    const volts=Array.from({length:n},(_,i)=>230+i)
    const request=await open([{...ready,voltages:volts.map((_,i)=>'sensor.v'+i),
      ...backend<object>('grid_observation',rows.map(r=>({...r,volts,power:100})))}])
    expect(root.querySelectorAll('[data-track="phases"] .gl-phase')).toHaveLength(n)
    expect(get('[data-track="phases"]').textContent).not.toContain('L3')
    expect(!!get('[data-track="spread"]')).toBe(n===2)
    expect(get('[data-rate-phases]')).toBeNull()
    expect(get('[data-open-taps]')).toBeNull()
    await click('[data-mode="analysis"]')
    expect(root.querySelectorAll('[data-track="phases"] .gl-phase')).toHaveLength(n)
    await click('[data-science="patterns"]')
    expect(get('[data-patterns-panel]').textContent).not.toContain('PCA')
    await click('[data-mode="gradients"]')
    expect(get('[data-gradient-missing]').textContent?.length).toBeGreaterThan(10)
    expect(root.querySelector('[data-gradient-detail]')).toBeNull()
    expect(get('[data-view="taps"]')).toBeNull()
    expect(request).toHaveBeenCalledTimes(1)
  })
})

describe('numeric guides, phases and PV in the meter balance',()=>{
  it('keeps marker values, phase spreads, thresholds and net power distinct from PV output',async()=>{
    const history=rows.filter((_,i)=>i%3===0).map(r=>({
      time:r.time,index:0,mean:236,corrected:235.6,power:-2000,pv_kw:5,
      readings:[0,1,2].map(()=>({volts:[232,236,240],power:-2000}))
    }))
    await openDetail([{...ready,history,voltages:['L1','L2','L3'],basis:'corrected',limits:[230,231,237,238],
      calibration:{status:'ready',slope:0.2}}])
    expect(root.querySelectorAll('path[data-index-bound]')).toHaveLength(4)
    expect(get('[data-voltage-pv]').textContent).toContain('5 kW')
    await click('[data-en-band]')
    expect(root.querySelectorAll('path[data-en-bound]')).toHaveLength(4)
    await click('[data-mode="analysis"]')
    expect(get('[data-balance]').textContent).toContain('−2 kW')
    expect(get('[data-shift]').textContent).toContain('0,4 V')
    expect(get('[data-track=spread]').textContent).toContain('8 V')
    expect(root.querySelectorAll('[data-track=clean] [data-guide]')).toHaveLength(4)
    await click('[data-week-en]')
    expect(root.querySelectorAll('[data-track=phases] [data-guide]')).toHaveLength(4)
    await click('[data-mode="gradients"]')
    expect(get('[data-balance]').textContent).toContain('235,6 V')
    expect(get('[data-shift]').textContent).toContain('0,4 V')
  })
})

describe('the grid dashboard starts with synchronized measurements',()=>{
  it('uses the highlighted five-minute pair even when a detected event is elsewhere',async()=>{
    const history=rows.filter((_,i)=>i%3===0).map((r,q)=>({
      time:r.time, index:0, mean:231,corrected:231,power:0,
      readings:[0,1,2].map(j=>({volts:q===671 && j===2?[234,234,234]:[231,231,231],power:0}))
    }))
    const request=await open([{...ready,history,voltages:['L1','L2','L3'],minute_source:'shelly'}])
    await click('[data-hours="6"]')
    await click('[data-rate-phases]')
    const plot=get('[data-week] [role=slider]')
    plot.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft',bubbles:true}))
    await flush()
    await click('[data-inspect]')
    expect(get('[data-event-list]')).toBeTruthy()
    expect(get('[data-minute-event]')).toBeTruthy()
    const minutes=()=>request.mock.calls.flatMap(([key,args])=>key==='grid_observation' && args && 'minute_at' in args ? [args.minute_at] : [])
    expect(minutes()).toEqual([rows[2014]!.time])
    await click('[data-event="next"]')
    expect(minutes()).toEqual([rows[2014]!.time,rows[2015]!.time])
    await click('[data-mode="state"]')
    expect(get('[data-week] [role=slider]').getAttribute('aria-valuenow')).toBe('71')
    expect(get('[data-hours="6"]').getAttribute('aria-pressed')).toBe('true')
    expect(get('[data-rate-phases]').getAttribute('aria-pressed')).toBe('true')
    expect(get('[data-axis-after=dv] .cw-axis').textContent).toEqual(get('[data-axis-after=pv] .cw-axis').textContent)
    expect(get('[data-axis-after=dv] .cw-axis').children).toHaveLength(7)
  })
  it.each(['de','en','es'] as const)('uses signed line plots with physical rates, keeps events and analysis separate (%s)',async code=>{
    const history=rows.filter((_,i)=>i%3===0).map((r,q)=>({
      time:r.time, index:0, mean:231,corrected:231,power:0,price_ct:36,pv_kw:1,
      readings:[0,1,2].map(j=>({volts:q===671 && j===2?[233,234,235]:[230,231,232],power:q===671 && j===2?150:0}))
    }))
    const request=await open([{...ready,history,voltages:['L1','L2','L3'],basis:'corrected',calibration:{status:'ready',slope:0.21}}],code)
    expect(get('[data-mode="state"]').getAttribute('aria-pressed')).toBe('true')
    expect(root.querySelectorAll('[data-grid-sections] button')).toHaveLength(3)
    const slider=get('[data-week] [role=slider]')
    expect(slider.getAttribute('aria-valuemax')).toBe('2015')
    for(const key of ['clean','phases','spread','dv','dp','power','index','price','pv']){
      expect(get('[data-track="'+key+'"]')).toBeTruthy()
    }
    const dv=get('[data-track="dv"]')
    expect(dv.querySelector('path[data-rate="mean"]')?.getAttribute('d')).toMatch(/L/)
    expect(dv.textContent).toMatch(/\+0[,.]6 V\/min/)
    expect(get('[data-track="dp"]').textContent).toContain('+30 W/min')
    expect(get('[data-minute-event]')).toBeNull()
    await click('[data-rate-phases]')
    expect(dv.querySelectorAll('path[data-rate="phase"]')).toHaveLength(3)
    await click('[data-hours="6"]')
    expect(slider.getAttribute('aria-valuemax')).toBe('71')
    expect(request.mock.calls.filter(([key])=>key==='grid_observation')).toHaveLength(1)
    await click('[data-mode="analysis"]')
    expect(get('[data-corr="clean-price"]')).toBeTruthy()
    await click('[data-science="patterns"]')
    expect(get('[data-patterns-panel]')).toBeTruthy()
    expect(get('[data-minute-event]')).toBeNull()
    await click('[data-mode="gradients"]')
    expect(get('[data-minute-event]')).toBeTruthy()
    expect(get('[data-event-count]').textContent).toContain('1')
    expect(get('[data-track="dv"]')).toBeNull()
    expect(root.textContent).not.toMatch(/grid\.|NaN|undefined|Infinity/)
  })
})
