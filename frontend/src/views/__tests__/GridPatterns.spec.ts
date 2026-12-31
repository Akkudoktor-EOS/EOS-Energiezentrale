import { describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, shallowRef } from 'vue'
import { HOST, SNAPSHOT } from '@/composables/useHost'
import { testContext } from '@/test/host'
import { hostOf } from '@/test/mount'
import type { BackendRequest } from '@/types/host'
import type { GridHistory, GridPoint } from '@/types/gridObservation'
import GridPatterns from '@/components/check/GridPatterns.vue'
import { seriesForWeek } from '@/components/check/gridWeek'
import { phaseComparison, spectrum } from '@/components/check/gridPatterns'

const times = Array.from({ length: 672 }, (_, i) => 900_000 * i)
const cos = (i: number, days = 1) => Math.cos(2 * Math.PI * i * days / 96)

describe('weekly Fourier bands', () => {
  it('distinguishes a peak from its two neighbours, removing both offset and trend', () => {
    const x = times.map((_, i) => 50 - i / 2 + cos(i) + cos(i, 2) * 2)
    const result = spectrum(x, times)!
    expect(result.period).toBe(12)
    expect(result.bands[0]).toBeCloseTo(.2, 4)
    expect(result.bands[1]).toBeCloseTo(.8, 4)
    expect(result.bands[2]).toBeCloseTo(0, 5)
    expect(result.peak).toBeCloseTo(.8 * 2 / 3, 4)
    expect(result.bins.reduce((a,b) => a+b, 0)).toBeCloseTo(1, 10)
  })

  it('does not double the Nyquist term or invent a rhythm in a straight line', () => {
    const wave = times.map((_, i) => i % 2 ? -1 : 1)
    const result = spectrum(wave, times)!
    expect(result.period).toBe(.5)
    expect(result.peak).toBeCloseTo(2/3, 4)
    expect(spectrum(times.map(() => .1), times)).toBeNull()
    expect(spectrum(times.map((_,i) => 230 + i * .013), times)).toBeNull()
  })

  it('takes whole uninterrupted days only and prefers the most recent equal-length block', () => {
    const values = times.map((_,i) => i === 335 ? null : cos(i, 3))
    const result = spectrum(values, times)!
    expect(result.n).toBe(288)
    expect(result.start).toBe(times[384])
    expect(result.end).toBe(times.at(-1)! + 900_000)
    expect(result.period).toBe(8)
    expect(spectrum(values, times.map((t,i) => i % 240 === 1 ? t + 900_000 : t))).toBeNull()
    expect(spectrum(times.map((_,i) => i % 280 === 0 ? NaN : cos(i)), times)).toBeNull()
  })
})

function week(phase: (i: number) => number[], skip = -1) {
  const points = times.map((time,i): GridPoint => {
    const volts = phase(i).map(x => x + 230)
    const mean = volts.reduce((a,b) => a+b,0)/3
    return {
      time:new Date(time).toISOString(), mean, corrected:mean+cos(i), power:1000*cos(i), index:0,
      readings:Array.from({length:3}, () => ({volts:i === skip ? [null,230,230] : volts, power:1000*cos(i)})),
    }
  })
  return seriesForWeek(points, true)
}

describe('phase subspaces', () => {
  it('shifts each phase equally and excludes incomplete quarters', () => {
    const s = week(i => [-cos(i), 0, cos(i)], 449)
    const check = phaseComparison(s)!
    expect(check.raw.common).toBeCloseTo(0, 10)
    expect(check.clean.common).toBeCloseTo(.6, 10)
    expect(check.clean.pc).toBeCloseTo(1, 10)
    expect(check.test!.pc).toBeCloseTo(1, 10)
    expect([check.learnN, check.testN]).toEqual([448,223])
    expect(phaseComparison({...s, clean:times.map(() => null)})).toBeNull()
    expect(phaseComparison({...s, times:times.map((t,i) => i===1 ? t+1 : t)})).toBeNull()
  })

  it('never fits the PCA axis or origin on test rows, even when the dominant direction changes', () => {
    const s = week(i => {
      const v = i % 2 ? 1 : -1
      return (i < 448 ? [v,-v,0] : [3,3,3]).map(x => x - cos(i))
    })
    const check = phaseComparison(s)!
    expect(check.test!.common).toBeCloseTo(1, 10)
    expect(check.test!.pc).toBeCloseTo(0, 10)
    expect(check.clean.pc).toBeGreaterThan(.5)
  })

  it('does not choose an arbitrary training axis for a tied largest eigenvalue', () => {
    const angles = [[1,0,0],[0,1,0],[-1,0,0],[0,-1,0]]
    const s = week(i => angles[i % 4]!.map(v => v-cos(i)))
    expect(phaseComparison(s)!.clean.pc).toBeCloseTo(.5)
    expect(phaseComparison(s)!.test).toBeNull()
  })
})

describe('read-only display', () => {
  it.each(['de','en','es'] as const)('switches series and drops stale results on gaps in %s', async code => {
    const request = vi.fn()
    const context = testContext({ code, request:request as BackendRequest, snapshot:{zone:'Europe/Berlin'}, now:0 })
    const history = times.map((time,i): GridPoint => {
      const mean = 230 + cos(i)
      const power = 1000*cos(i,2)
      return {time:new Date(time).toISOString(), mean, corrected:mean + .2*power/1000, power,
        readings:Array.from({length:3}, () => ({volts:[mean+1,mean,mean-1],power})),
        price_ct:4*cos(i,3), pv_kw:null, index:0}
    })
    const report = shallowRef<GridHistory>({
      history, voltages:['a','b','c'], minute_source:null, sensors:[], limits:[], reference_count:576,
      basis:'corrected', status:'ready', calibration:{status:'ready',slope:.2,learn_count:25,test_count:13,
        before:1,after:.3},
    })
    const root = document.createElement('div')
    const app = createApp(() => h(GridPatterns, {report:report.value}))
    app.provide(HOST,hostOf(context))
    app.provide(SNAPSHOT,shallowRef(context.snapshot))
    try {
      app.mount(root)
      const plot = () => root.querySelector('.gp-figure')?.textContent
      expect(plot()).toContain('24 h')
      expect(root.querySelector('[data-projection="pTest"]')).not.toBeNull()
      expect(root.querySelector<HTMLButtonElement>('[data-spectrum="pv"] button')!.disabled).toBe(true)
      root.querySelector<HTMLButtonElement>('[data-spectrum="price"] button')!.click()
      await nextTick()
      expect(root.querySelector('.gp-caption')!.textContent).toContain('8 h')
      expect(root.textContent).not.toContain('{share}')
      report.value = {...report.value, history:history.map(p => ({...p,mean:null,corrected:null,price_ct:null,power:null}))}
      await nextTick()
      expect(plot()).toBeUndefined()
      expect(root.querySelector('[data-projection]')).toBeNull()
      expect(request).not.toHaveBeenCalled()
    } finally { app.unmount() }
  })
})
