import { describe, expect, it } from 'vitest'
import { analyseSteps, filterSteps } from '@/components/check/gridSteps'
import type { GridPoint } from '@/types/gridObservation'

function bins() {
  const values=[[229,230,231],[229,230,231],[230,232,234],[230,232,234],[230,232,234],[230,232,234]]
  return [0,1].map(q=>({
    time:new Date(q*900000).toISOString(),mean:228,corrected:232,index:0 as const, power:20,
    readings:values.slice(q*3,q*3+3).map((volts,i)=>({volts:volts as (number|null)[],power:(3*q+i<2?0:200) as number|null}))
  })) satisfies GridPoint[]
}
const inspect=(p:GridPoint[],volts=2,watts=200)=>filterSteps(analyseSteps(p),volts,watts)
describe('common steps on aligned five-minute means',()=>{
  it('includes exact thresholds on uncorrected phase readings and checks two complete windows',()=>{
    const p=bins()
    const {events,pairs}=inspect(p)
    expect(pairs).toBe(5)
    expect(events).toHaveLength(1)
    expect(events[0]).toMatchObject({i:2,dv:2,dp:200,delta:[1,2,3],holdV:2,holdP:200,status:'lasting'})
    expect(inspect(p,2,199).events).toEqual([])
    expect(inspect(p,2.1).events).toEqual([])
    p[1]!.readings[0]!.power=220
    expect(inspect(p).events[0]!.status).toBe('powerShift')
    p[1]!.readings[0]!.power=null
    expect(inspect(p).events[0]!.status).toBe('unknownHold')
  })
  it('distinguishes a brief pulse and a decline, never promotes opposite phases',()=>{
    const p=bins()
    p[1]!.readings.forEach(r=>{r.volts=[229,230,231];r.power=0})
    expect(inspect(p).events.map(e=>[e.i,e.status])).toEqual([[2,'faded'],[3,'faded']])
    p[0]!.readings[2]!.volts=[228,234,236]
    expect(inspect(p).events).toEqual([])
    p[0]!.readings[2]!.volts=[229.9,234,236]
    expect(inspect(p).events).toEqual([])
    p[0]!.readings[2]!.volts=[226,227,228]
    expect(inspect(p).events[0]!.dv).toBe(-3)
  })
  it('never interpolates gaps, missing readings or a partial quarter',()=>{
    const p=bins()
    p[1]!.time=new Date(1800000).toISOString()
    expect(inspect(p).pairs).toBe(4)
    expect(inspect(p).events[0]!.status).toBe('unknownHold')
    p[1]!.time=new Date(900000).toISOString()
    p[0]!.readings[1]!.volts[2]=null
    expect(inspect(p).events).toEqual([])
    p[0]!.readings.pop()
    expect(inspect(p).pairs).toBe(2)
    expect(inspect([]).events).toHaveLength(0)
  })
})
