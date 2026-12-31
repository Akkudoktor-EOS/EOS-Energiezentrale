/** Work only on raw, simultaneous readings already included in the panel response. */
import type { GridPoint } from '@/types/gridObservation'
import { isNumber } from '@/utils/format'

export const STEP_MS = 300_000
type Sample = { time:number; u: number[]; mean:number; p:number; spread:number }
export type Step = { i:number; a:Sample; b:Sample; delta:number[]; dv:number; dp:number;
  holdV:number|null; holdP:number|null; common:boolean }

function sample(p:GridPoint,j:number):Sample|null {
  if (p.readings?.length!==3) return null
  const r=p.readings[j]
  const time=Date.parse(p.time)+j*STEP_MS
  if (!r || !Number.isFinite(time) || r.volts.length!==3 || !r.volts.every(isNumber) || !isNumber(r.power)) return null
  const u=[...r.volts]
  return {time,u,mean:(u[0]!+u[1]!+u[2]!)/3,p:r.power,spread:Math.max(...u)-Math.min(...u)}
}

function adjacent(a:Sample|null|undefined,b:Sample|null|undefined) {
  return a && b && b.time-a.time===STEP_MS
}
const round=(v:number)=>Math.round(v*1e9)/1e9 || 0

export function analyseSteps(history:readonly GridPoint[]) {
  const samples=history.flatMap(p=>[0,1,2].map(j=>sample(p,j)))
  const steps:(Step|null)[]=samples.map((b,i)=>{
    const a=samples[i-1]
    if (!a || !b || !adjacent(a,b)) return null
    const delta=b.u.map((v,k)=>round(v-a.u[k]!))
    const dv=round(b.mean-a.mean)
    const dp=round(b.p-a.p)
    const common=delta.every(v=>v*Math.sign(dv)>=1)
    const left=samples[i-2], right=samples[i+1]
    // The median of two five-minute values is their arithmetic mean.
    const hold=(key:'mean'|'p')=>left && right && adjacent(left,a) && adjacent(b,right)
      ? round((b[key]+right[key]-a[key]-left[key])/2) : null
    return {i,a,b,delta,dv,dp,common,holdV:hold('mean'),holdP:hold('p')}
  })
  let widest=-1
  samples.forEach((s,i)=>{ if(s && s.spread>(samples[widest]?.spread??-1)) widest=i })
  return {samples,steps,widest}
}
export function holdStatus(s:Step,volts:number,watts:number) {
  if(s.holdV==null || s.holdP==null) return 'unknownHold'
  if(Math.abs(s.holdP)>watts) return 'powerShift'
  return s.holdV*Math.sign(s.dv)>=volts?'lasting':'faded'
}

export function filterSteps(series:ReturnType<typeof analyseSteps>,volts:number,watts:number) {
  const valid=series.steps.filter((s):s is Step=>s!==null)
  const common=valid.filter(s=>s.common && Math.abs(s.dv)>=volts)
  const events=common.filter(s=>Math.abs(s.dp)<=watts).map(s=>({...s,status:holdStatus(s,volts,watts)}))
  return {pairs:valid.length,common:common.length,events}
}
