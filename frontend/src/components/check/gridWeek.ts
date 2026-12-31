/** Pure client-side statistics on the observations already fetched for the panel. */
import type { GridPoint } from '@/types/gridObservation'
import { isNumber } from '@/utils/format'

export type Value = number | null
export type Values = readonly Value[]
export const filters = ['all','minus','plus','cheap','dear','sun','jump','spread'] as const
export type Filter = typeof filters[number]
const finite = (v: unknown) => isNumber(v) ? v : null

/** Do not bridge a missing value, missing timestamp or a change in resolution. */
export function difference(x: Values, times?: readonly number[]): Value[] {
  return x.map((v,i) => {
    const prev = x[i-1]
    if (v == null || prev == null || times && times[i]! - times[i-1]! !== 900_000) return null
    return v - prev
  })
}

/** Spearman ranks, one-based, with the mean rank for ties. */
export function rank(x: readonly number[]) {
  const order = x.map((_,i) => i).sort((a,b) => x[a]! - x[b]!)
  const ranks = new Array<number>(x.length)
  for (let i=0; i<order.length;) {
    let end=i+1
    while (end<order.length && x[order[end]!] === x[order[i]!]) end++
    for (let j=i; j<end; j++) ranks[order[j]!] = (i+end+1)/2
    i=end
  }
  return ranks
}

export function correlation(a: Values, b: Values, spearman = false) {
  let x:number[]=[], y:number[]=[]
  a.forEach((v,i) => {
    const w=b[i]
    if (isNumber(v) && isNumber(w)) { x.push(v); y.push(w) }
  })
  const n=x.length
  if (n<3) return {n,value:null}
  const flat = (values: number[]) =>
    Math.max(...values)-Math.min(...values) < 1e-10
  // Check before ranking as even tiny roundoff in a constant gradient could give a spurious rank.
  if (flat(x) || flat(y)) return {n,value:null}
  if (spearman) { x=rank(x); y=rank(y) }
  const avg = (v:number[]) => v.reduce((sum,z)=>sum+z,0)/n
  const mx=avg(x), my=avg(y)
  let xx=0, yy=0, xy=0
  for (let i=0; i<n; i++) {
    const dx=x[i]!-mx, dy=y[i]!-my
    xx+=dx*dx; yy+=dy*dy; xy+=dx*dy
  }
  const value = xy / Math.sqrt(xx*yy)
  return {n,value:Number.isFinite(value) ? Math.min(1,Math.max(-1,value)) : null}
}

export function tail(values: Values, high: boolean, positive = false): Value {
  const sorted=values.filter(isNumber).sort((a,b)=>a-b)
  if (sorted.length<10 || sorted[0]===sorted.at(-1)) return null
  const u=(sorted.length-1)*(high ? .9 : .1), i=Math.floor(u)
  const cut=sorted[i]!+(u-i)*(sorted[i+1]!-sorted[i]!)
  // If the 90th percentile is zero, use only actual increases / production.
  if (positive && cut<=0) return sorted.find(v=>v>0) ?? null
  return cut
}

function phaseMeans(p: GridPoint) {
  const r=p.readings
  const count=r?.[0]?.volts.length
  if (!r || r.length!==3 || !count || count>3 || !r.every(s=>s.volts.length===count && s.volts.every(isNumber))) return null
  return Array.from({length:count},(_,j)=>r.reduce((sum,s)=>sum+s.volts[j]!,0)/3)
}

export function seriesForWeek(points: readonly GridPoint[], corrected: boolean) {
  const phases=points.map(phaseMeans)
  const times=points.map(p=>Date.parse(p.time))
  const clean=points.map(p=>corrected ? finite(p.corrected) : null)
  return {
    times, clean, raw:points.map(p=>finite(p.mean)),
    index:points.map((p,i)=>clean[i]!=null ? finite(p.index) : null),
    price:points.map(p=>finite(p.price_ct)), pv:points.map(p=>finite(p.pv_kw)),
    power:points.map(p=>p.power!=null ? finite(p.power/1000) : null),
    jump:difference(clean,times), phases, spread:phases.map(u=>u && u.length>=2 ? Math.max(...u)-Math.min(...u) : null),
  }
}

export function selectBins(s: ReturnType<typeof seriesForWeek>, key:Filter) {
  const high = key!=='cheap'
  const data = key==='jump' ? s.jump.map(v=>v==null ? null : Math.abs(v)) :
    key==='spread' ? s.spread : key==='sun' ? s.pv : s.price
  const exact = key==='minus' || key==='plus'
  const cut = exact || key==='all' ? null : tail(data,high,key==='sun'||key==='jump'||key==='spread')
  const ids:number[]=[]
  const totals=[0,0,0,0,0]
  s.index.forEach((v,i) => {
    const z=data[i]
    if (key==='all' || (exact ? v===(key==='minus'?-2:2) :
        cut!=null && z!=null && (high ? z>=cut : z<=cut))) {
      ids.push(i)
      if (v!=null) totals[v+2]=totals[v+2]!+1
    }
  })
  return {ids, totals, cut, missing:ids.length-totals.reduce((a,b)=>a+b,0)}
}
