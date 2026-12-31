import { describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, shallowRef } from 'vue'
import { HOST, SNAPSHOT } from '@/composables/useHost'
import { flush, testContext } from '@/test/host'
import type { BackendRequest } from '@/types/host'
import type { GridHistory } from '@/types/gridObservation'
import { analyseSteps } from '@/components/check/gridSteps'
import { minuteSlots, minuteMatch, readCurve, fiveSlots, makeChart } from '@/components/check/gridMinute'
import GridMinuteEvent from '@/components/check/GridMinuteEvent.vue'

const center=Date.parse('2026-03-29T13:00:00Z')
const stamp=(m:number)=>new Date(center+60_000*m).toISOString()
const source=analyseSteps(Array.from({length:8},(_,q)=>({
  time:stamp(q*15-60),index:null,corrected:null,mean:null,power:null,
  readings:[0,1,2].map(()=>({volts:q<4?[229,230,231]:[230,232,234],power:q<4?0:200})),
})))
const step=source.steps[12]!
const sample=(offset:number)=>({
  time:stamp(offset),volts:offset>=-2?[230,232,234]:[229,230,231],
  power:offset>=-2?200:0,watts:offset>=-2?[250,-100,50]:[100,-100,0],
})
const minutes=()=>Array.from({length:120},(_,i)=>sample(i-60))
const answer=(rows=minutes())=>({status:'ready',source:'shelly',minutes:rows})

describe('minute evidence for a five minute grid event',()=>{
  it('tests three simultaneous changes and two full windows with inclusive limits',()=>{
    const slots=minuteSlots(answer(),center)
    expect(minuteMatch(slots,step,2,200).hit).toMatchObject({offset:-2,dv:2,dp:200,holdV:2,holdP:200})
    expect(minuteMatch(slots,step,2,199).hit).toBeNull()
    expect(minuteMatch(slots,step,2.1,200).hit).toBeNull()
    const changed=minutes()
    changed[58]!.volts=[228,233,235]
    expect(minuteMatch(minuteSlots(answer(changed),center),step,2,200).hit).toBeNull()
    const pulse=minutes().map((row,i)=>i>58?{...row,volts:[229,230,231]}:row)
    expect(minuteMatch(minuteSlots(answer(pulse),center),step,2,200).hit).toBeNull()
    const varying=minutes().map((row,i)=>i>58?{...row,power:240}:row)
    expect(minuteMatch(minuteSlots(answer(varying),center),step,2,200).hit).toBeNull()
    const missing=minuteSlots(answer(minutes().filter((_,i)=>i!==53)),center)
    expect(minuteMatch(missing,step,2,200)).toMatchObject({hit:null,complete:false})
  })
  it('preserves actual signed phase changes, gaps, ambiguous timestamps and rejects foreign data',()=>{
    const rows=minutes()
    rows[55]!.power=NaN
    rows[57]!.watts=[0,5]
    rows.push(sample(7))
    const slots=minuteSlots(answer(rows),center)
    expect(slots[55]).toBeNull()
    expect(slots[67]).toBeNull()
    const du=readCurve(slots,1,'gradient',0)
    expect(du[55]).toBeNull()
    expect(du[56]).toBeNull()
    expect(du[58]).toBe(1)
    expect(readCurve(slots,1,'phasePower',0)[58]).toBeNull()
    expect(readCurve(slots,1,'phasePower',1)[59]).toBe(0)
    expect(readCurve(slots,1,'watts',1)[58]).toBe(-100)
    expect(readCurve(slots,1,'phasePower',2)[58]).toBeNull()
    const f=fiveSlots(source,step)
    expect(f[21]?.mean).toBe(232)
    expect(minuteSlots({...answer(),source:'other'},center).every(r=>!r)).toBe(true)
    expect(readCurve(f,5,'gradient')[12]).toBeCloseTo(.4)
    expect(minuteSlots({status:'unavailable'},center).every(r=>!r)).toBe(true)
    const chart=makeChart('gradient',[{color:'gray',values:du,interval:1}],15)
    expect(chart.guides.some(g=>g.value===0)).toBe(true)
    expect(chart.curves[0]!.path.match(/M/g)).toHaveLength(3)
  })
  it('drops stale replies when navigating and never requests an energy plan',async()=>{
    let late!: (x:unknown)=>void
    const first=new Promise<unknown>(resolve=>{late=resolve})
    const request=vi.fn().mockReturnValueOnce(first).mockResolvedValueOnce({status:'unavailable'})
      .mockResolvedValueOnce(answer()).mockRejectedValueOnce(new Error('private'))
    const context=testContext({request:request as BackendRequest,now:center,snapshot:{zone:'Europe/Berlin'}})
    const report=shallowRef({voltages:['sensor.a','sensor.b','sensor.c'],minute_source:'shelly'} as unknown as GridHistory)
    const active=shallowRef(step)
    const app=createApp({render:()=>h(GridMinuteEvent,{report:report.value,source,step:active.value,voltage:2,watts:200})})
    app.provide(HOST,{...context,locale:context.getLocale})
    app.provide(SNAPSHOT,shallowRef(context.snapshot))
    const root=document.createElement('div')
    const get=(q:string)=>root.querySelector<HTMLElement>(q)
    try{
      app.mount(root)
      await nextTick()
      expect(request).toHaveBeenCalledWith('grid_observation',{voltages:report.value.voltages,minute_at:stamp(0)})
      active.value={...step}
      await nextTick()
      expect(request).toHaveBeenCalledTimes(1)
      active.value=source.steps[13]!
      await flush()
      late(answer())
      await flush()
      expect(get('[data-minute-track="voltage"]')).toBeTruthy()
      expect(get('[data-minute-track="phasePower"]')).toBeNull()
      active.value=step
      await flush()
      expect(get('[data-minute-match]')!.textContent).toContain('14:58')
      get('[data-minute-mode="phases"]')!.click()
      get('[data-minute-span="15"]')!.click()
      await nextTick()
      expect(get('[data-minute-track="phasePower"]')).toBeTruthy()
      expect(get('[data-minute-track="gradient"]')!.querySelectorAll('[data-curve]')).toHaveLength(3)
      expect(get('[role="slider"]')!.getAttribute('aria-valuemin')).toBe('-15')
      expect(root.textContent).not.toMatch(/NaN|undefined|grid\./)
      active.value=source.steps[13]!
      await flush()
      expect(get('[data-minute-track="phasePower"]')).toBeNull()
      expect(root.textContent).not.toContain('private')
      request.mockResolvedValueOnce(answer())
      get('[data-minute-retry]')!.click()
      await flush()
      expect(get('[data-minute-track="phasePower"]')).toBeTruthy()
      report.value={...report.value,minute_source:null}
      await flush()
      expect(get('[data-minute-track="phasePower"]')).toBeNull()
      expect(get('[data-minute-track="gradient"]')).toBeTruthy()
      expect(get('[data-minute-retry]')).toBeNull()
      expect(request.mock.calls.map(args=>args[0])).toEqual(Array(5).fill('grid_observation'))
    }finally{app.unmount()}
  })
})
