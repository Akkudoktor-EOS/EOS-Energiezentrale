import { describe, expect, it } from 'vitest'
import { correlation, difference, tail, seriesForWeek, selectBins, rank } from '@/components/check/gridWeek'
import type { GridPoint } from '@/types/gridObservation'

describe('weekly comparison based on simultaneous pairs', () => {
  it('keeps negative and zero prices, ties and missing data distinct', () => {
    expect(correlation([0,2,null,4], [-1,0,10,1])).toEqual({ value: 1, n:3 })
    expect(correlation([0,2,4,0],[null,1,1,1])).toEqual({ value:null, n:3 })
    expect(correlation([0,1,2], [null,1,2])).toEqual({ value:null, n:2 })
    expect(rank([3,5,3,1])).toEqual([2.5,4,2.5,1])
    expect(correlation([1,1,3,null,4], [4,4,3,10,1], true).value).toBeCloseTo(-1,10)
    expect(difference([1,4,null,6,6])).toEqual([null,3,null,null,0])
  })
  it('uses inclusive deciles without ranking missing or constant series', () => {
    const prices = Array.from({length:672},(_,i)=>i-40)
    expect(tail(prices,false)).toBeCloseTo(27.1)
    expect(tail(prices,true)).toBeCloseTo(563.9)
    expect(tail(Array(672).fill(0),true)).toBeNull()
    expect(tail([1,2,3],false)).toBeNull()
    expect(tail([...Array(20).fill(0),5],true,true)).toBe(5)
  })
  it('shows phase spread independent of the common correction, never uses an uncorrected index', () => {
    const raw: GridPoint[] = Array.from({length:12}, (_,i)=>({
      time:new Date(900000*i).toISOString(), mean:230, corrected:231, index:0, power:1, pv_kw:i, price_ct:10-i,
      readings:Array(3).fill({volts:[220+i,230,240], power:1})
    }))
    raw[4]={...raw[4]!, mean:228, corrected:226, index:-2}
    raw[5]={...raw[5]!, time:new Date(900000*5+10).toISOString(), readings:[{volts:[null,228,240],power:1}]}
    const s=seriesForWeek(raw,true)
    expect(s.spread[0]).toBe(20)
    expect(s.spread[5]).toBeNull()
    expect(s.jump[4]).toBe(-5)
    expect(s.jump[5]).toBeNull()
    expect(selectBins(s,'minus').ids).toEqual([4])
    expect(selectBins(s,'plus').ids).toEqual([])
    expect(selectBins(s,'cheap').ids).toEqual([10,11])
    expect(selectBins(s,'sun').ids).toEqual([10,11])
    expect(selectBins(seriesForWeek(raw,false),'minus').ids).toEqual([])
  })
})
