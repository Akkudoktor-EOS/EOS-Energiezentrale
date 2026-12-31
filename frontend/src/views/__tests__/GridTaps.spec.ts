import {describe,expect,it,vi} from 'vitest'
import {createApp,h,nextTick,shallowRef} from 'vue'
import {HOST,SNAPSHOT} from '@/composables/useHost'
import {testContext,flush} from '@/test/host'
import type {BackendRequest} from '@/types/host'
import type {GridHistory} from '@/types/gridObservation'
import GridTaps from '@/components/check/GridTaps.vue'
import GridWeek from '@/components/check/GridWeek.vue'
import {tapContrast,tapStats, readWeek, tapDays, tapTrace} from '@/components/check/gridTaps'

const end=Date.parse('2026-03-29T13:00:00Z')
const iso=(i:number)=>new Date(end+i*60000).toISOString()
const history=Array.from({length:672},(_,i)=>({time:iso((i-672)*15),index:i===670?-1:0}))
const report={voltages:['L1','L2','L3'],minute_source:'shelly',history,limits:[],basis:'corrected'} as unknown as GridHistory
const evt=(i:number,dv:number)=>({time:iso(i),before:232,after:232+dv,dv,dp:3,pct:dv/2.32,delta:[dv,dv,dv],
  delta_p:[1,1,1],ranges:[4,4,4],hold_p:3,hold_v:dv,status:'lasting',merged:1})
const events=[evt(-166,4),evt(-17,-3)]
const week={status:'ready',source:'shelly',start:iso(-10080),end:iso(0),count:10080,valid:10030,invalid:50,pairs:9970,expected:10080,events}
function minutes(i:number){
  return {source:'shelly',status:'ready',minutes:Array.from({length:21},(_,j)=>({
    time:iso(i+j-10),volts:[231,232,233],min_v:[230,231,232],max_v:[232,233,234],power:47,
  }))}
}
function mountWeek(request:BackendRequest){
  const ctx=testContext({request,now:end,snapshot:{zone:'Europe/Berlin'}})
  const onSelect=vi.fn(),onOpenState=vi.fn()
  const app=createApp({render:()=>h(GridWeek,{report,section:'gradients',cursor:671,stamp:'',onSelect,onOpenState})})
  app.provide(HOST,{...ctx,locale:ctx.getLocale})
  app.provide(SNAPSHOT,shallowRef(ctx.snapshot))
  const root=document.createElement('div')
  app.mount(root)
  const click=(q:string)=>root.querySelector<HTMLElement>(q)!.click()
  return {app,root,click,onSelect,onOpenState}
}
describe('tap candidates from the physical meter',()=>{
  it('never requests a week without a matching source and drops an outstanding reply when it disappears',async()=>{
    let finish!:(value:unknown)=>void
    const request=vi.fn().mockReturnValueOnce(new Promise(resolve=>{finish=resolve}))
    const ctx=testContext({request:request as BackendRequest,now:end,snapshot:{zone:'Europe/Berlin'}})
    const active=shallowRef<GridHistory>({...report,minute_source:null})
    const app=createApp({render:()=>h(GridTaps,{report:active.value})})
    app.provide(HOST,{...ctx,locale:ctx.getLocale})
    app.provide(SNAPSHOT,shallowRef(ctx.snapshot))
    const root=document.createElement('div')
    try{
      app.mount(root)
      expect(request).not.toHaveBeenCalled()
      active.value=report
      await nextTick()
      expect(request).toHaveBeenCalledTimes(1)
      active.value={...report,minute_source:null}
      await nextTick()
      finish(week)
      await flush()
      expect(root.querySelector('[data-tap-pin]')).toBeNull()
      expect(request).toHaveBeenCalledTimes(1)
    }finally{app.unmount()}
  })
  it('counts unique following quarters and preserves missing ranks at the boundaries',()=>{
    const rows=readWeek({...week,events:[evt(-10078,4),evt(-10,4),evt(-5,-4)]},end)!.events
    const before=tapContrast(rows,report,-1)
    expect(before.known).toBe(2)
    expect(before.rates).toEqual([{zero:false,count:1,total:1},{zero:true,count:0,total:670}])
    expect(before.histogram[1]).toEqual({level:-1,count:2,up:1,down:1})
    expect(tapContrast(rows,report,1).known).toBe(1)
    expect(tapContrast(rows,report,0).neutral).toBe(3)
  })
  it('rejects invalid archives, duplicate or unordered minutes and incomplete phase data',()=>{
    for(const patch of [
      {source:'other'},{status:'unavailable'},{start:iso(-10079)},{expected:10079},
      {count:10081},{valid:-1},{invalid:1.5},{pairs:null},{events:null},
      {events:[...events].reverse()},{events:[events[0],events[0]]},
    ])expect(readWeek({...week,...patch},end),JSON.stringify(patch)).toBeNull()
    for(const patch of [
      {time:iso(-10080)},{time:iso(-1)},{time:iso(-1.5)},{time:'invalid'},
      {delta:[2,2]},{delta_p:[1,null,1]},{ranges:[3,3,Infinity]},
      {hold_v:'3'},{hold_p:NaN},{merged:0},{status:'other'},
    ])expect(readWeek({...week,events:[{...events[0],...patch}]},end),JSON.stringify(patch)).toBeNull()
    const edge={...evt(-2,3),hold_v:null,hold_p:null,status:'unknownHold'}
    expect(readWeek({...week,events:[edge]},end)?.events).toEqual([edge])
  })
  it('polls only in the open tab, stops on completion and locates the selected event in the overview',async()=>{
    vi.useFakeTimers()
    const loading={...week,status:'loading',count:400,valid:400,invalid:0,pairs:398,events:[]}
    const request=vi.fn().mockResolvedValueOnce(loading).mockResolvedValueOnce(week)
      .mockResolvedValueOnce(minutes(-17)).mockResolvedValueOnce(minutes(-166))
    const {app,root,click,onSelect,onOpenState}=mountWeek(request as BackendRequest)
    try{
      expect(request).not.toHaveBeenCalled()
      click('[data-view="taps"]')
      await vi.advanceTimersByTimeAsync(6999)
      expect(request).toHaveBeenCalledTimes(1)
      expect(root.querySelector('progress')?.value).toBe(400)
      await vi.advanceTimersByTimeAsync(1)
      expect(request).toHaveBeenNthCalledWith(2,'grid_observation',{tap_week:iso(0),voltages:report.voltages})
      expect(root.querySelector('progress')).toBeNull()
      expect(root.querySelectorAll('[data-tap-pin]')).toHaveLength(2)
      click('[data-tap-pin]')
      await vi.advanceTimersByTimeAsync(14000)
      expect(request).toHaveBeenCalledTimes(4)
      expect(request).toHaveBeenLastCalledWith('grid_observation',{minute_at:iso(-170),voltages:report.voltages})
      click('[data-tap-show]')
      expect(onSelect).toHaveBeenCalledWith(660) // -166 min falls in the quarter starting at -180 min.
      expect(onOpenState).toHaveBeenCalledTimes(1)
    }finally{app.unmount();vi.useRealTimers()}
  })
  it('offers a manual retry after an error and cancels pending polling when the tab unmounts',async()=>{
    vi.useFakeTimers()
    const request=vi.fn().mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({...week,status:'loading',events:[]})
    const {app,root,click}=mountWeek(request as BackendRequest)
    try{
      click('[data-view="taps"]')
      await vi.advanceTimersByTimeAsync(14000)
      expect(request).toHaveBeenCalledTimes(1)
      expect(root.querySelector('[data-tap-selected]')).toBeNull()
      click('[data-tap-retry]')
      await vi.advanceTimersByTimeAsync(0)
      expect(root.querySelector('progress')).not.toBeNull()
      click('[data-view="steps"]')
      await vi.advanceTimersByTimeAsync(14000)
      expect(root.querySelector('[data-taps]')).toBeNull()
      expect(request).toHaveBeenCalledTimes(2)
    }finally{app.unmount();vi.useRealTimers()}
  })
  it('distinguishes gaps, zero levels, selected minutes and local days across DST',()=>{
    const result=readWeek(week,end)!
    expect(readWeek({...week,end:iso(-15)},end)).toBeNull()
    expect(readWeek({...week,events:[evt(2,4)]},end)).toBeNull()
    expect(readWeek({...week,events:[{...events[0],dv:NaN}]},end)).toBeNull()
    const counts=tapStats(result.events,report)
    expect(counts).toMatchObject({median:3.5,neutral:1,known:2,up:1,down:1})
    expect(tapStats(result.events,{...report,history:[]})).toMatchObject({neutral:0,known:0})
    expect(tapDays(result,'Europe/Berlin').flatMap(d=>d.pins)).toHaveLength(2)
    expect(tapDays(result,'Europe/Berlin').at(-1)?.pins.at(-1)?.clock).toBe('14:43')
    const sample=minutes(-17)
    sample.minutes[4]!.min_v=[233,233,233]
    expect(tapTrace(sample,end-17*60000)[4]).toBeNull()
    expect(tapTrace(sample,end-17*60000)[10]?.power).toBe(47)
    expect(tapTrace(null,end)).toHaveLength(21)
  })
  it.each(['de','en','es'] as const)('shows voltage and time, loads the actual event minute and changes selection (%s)',async code=>{
    const request=vi.fn().mockResolvedValueOnce(week).mockResolvedValueOnce(minutes(-17)).mockResolvedValueOnce(minutes(-166))
    const ctx=testContext({code,request:request as BackendRequest,now:end,snapshot:{zone:'Europe/Berlin'}})
    const app=createApp({render:()=>h(GridTaps,{report})})
    app.provide(HOST,{...ctx,locale:ctx.getLocale})
    app.provide(SNAPSHOT,shallowRef(ctx.snapshot))
    const root=document.createElement('div')
    const get=(q:string)=>root.querySelector<HTMLElement>(q)!
    try{
      app.mount(root)
      await flush();await nextTick()
      expect(request).toHaveBeenNthCalledWith(1,'grid_observation',{voltages:report.voltages,tap_week:iso(0)})
      expect(request).toHaveBeenNthCalledWith(2,'grid_observation',{voltages:report.voltages,minute_at:iso(-20)})
      expect(root.querySelectorAll('[data-tap-pin]')).toHaveLength(2)
      expect(get('[data-tap-selected]').textContent).toContain('14:43')
      expect(Array.from(root.querySelectorAll('[data-tap-range]'),el=>el.textContent)).toEqual(['4 V','4 V','4 V'])
      expect(get('[data-tap-level]').textContent).toContain('1 / 2')
      expect(get('[data-tap-trace] path[data-minute-line]')?.getAttribute('d')).toMatch(/L/)
      get('[data-tap-pin]').click()
      await flush()
      expect(get('[data-tap-selected]').textContent).toContain('+4')
      expect(request).toHaveBeenLastCalledWith('grid_observation',{voltages:report.voltages,minute_at:iso(-170)})
      get('[data-index-check]').click()
      await flush()
      expect(get('[data-tap-rate]').textContent).toContain('1 / 2')
      expect(get('[data-week-rate]').textContent).toContain('671 / 672')
      get('[data-before]').click()
      await nextTick()
      expect(get('[data-tap-rate]').textContent).toContain('2 / 2')
      expect(get('[data-lag-rate]').textContent).toContain('0 / 1')
      get('[data-after]').click()
      await nextTick()
      expect(root.querySelector('[data-lag-rate]')).toBeNull()
      expect(root.querySelectorAll('[data-tap-check] svg')).toHaveLength(3)
      expect(root.textContent).not.toMatch(/NaN|undefined|grid\./)
    }finally{app.unmount()}
  })
})
