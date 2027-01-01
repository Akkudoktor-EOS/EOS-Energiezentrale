/** All arrays have fixed time slots. No replacement of missing one-minute data with coarser samples. */
import { isNumber } from '@/utils/format'
import type { GridHistory } from '@/types/gridObservation'
import { STEP_MS, type Step, type analyseSteps } from './gridSteps'

const MINUTE=STEP_MS/5
type Value = number | null
type Reading = {mean:number; u:readonly number[]; p:number; watts?:readonly number[] | null}
type Samples = readonly (Reading|null)[]
type Trace = 'voltage'|'gradient'|'power'|'phasePower'|'watts'
type Curve = {color:string; values:Value[]; interval:1|5}
type Comparison = {offset:number;dv:number;dp:number;holdV:number;holdP:number}

/** Only the backend can associate three selected channels with a usable meter. */
export function hasMinuteSource(report:GridHistory) {
  return report.minute_source==='shelly' && report.voltages.length===3 && new Set(report.voltages).size===3
}

function triple(a:unknown):a is number[] {
  return Array.isArray(a) && a.length===3 && a.every(isNumber)
}
export function minuteSlots(payload:unknown,center:number):Samples {
  const slots=Array<Reading|null>(120).fill(null)
  const data=payload as {status?:string;source?:string;minutes?:unknown[]}|null
  if (data?.status!=='ready' || data.source!=='shelly' || !Array.isArray(data.minutes)) return slots
  const seen=new Set<number>()
  for(const item of data.minutes) {
    const row=item as {time?:string;volts?:unknown;power?:unknown;watts?:unknown}|null
    if(typeof row?.time!=='string' || !/(?:Z|[+-]\d\d:\d\d)$/.test(row.time)) continue
    const index=(Date.parse(row.time)-center)/MINUTE+60
    if(!Number.isInteger(index)||index<0||index>=120)continue
    if(seen.has(index)){slots[index]=null;continue}
    seen.add(index)
    if(!triple(row.volts)||!isNumber(row.power))continue
    const u=row.volts
    slots[index]={u,mean:(u[0]!+u[1]!+u[2]!)/3,p:row.power,watts:triple(row.watts)?row.watts:null}
  }
  return slots
}

export function fiveSlots(source:ReturnType<typeof analyseSteps>,step:Step):Samples {
  return Array.from({length:24},(_,j)=>{
    const x=source.samples[step.i+j-12]
    return x && x.time===step.b.time+(j-12)*STEP_MS ? x : null
  })
}

const rounded=(x:number)=>Math.round(x*1e9)/1e9 || 0
function median10(rows:Samples,key:'mean'|'p') {
  const values=rows.map(r=>r![key]).sort((a,b)=>a-b)
  return (values[4]!+values[5]!)/2
}

/** The minute comparison uses its own pair and two full ten-minute medians. */
export function minuteMatch(slots:Samples,step:Step,voltage:number,watts:number) {
  const direction=Math.sign(step.dv)
  const matches:Comparison[]=[]
  let complete=true
  for(let offset=-5;offset<=5;offset++){
    const i=60+offset
    const a=slots[i-1],b=slots[i]
    const before=slots.slice(i-10,i), after=slots.slice(i,i+10)
    if (!a || !b || before.length!==10 || after.length!==10 || before.includes(null) || after.includes(null)) {
      complete=false
      continue
    }
    const dv=rounded(b.mean-a.mean),dp=rounded(b.p-a.p)
    if(direction*dv<voltage || Math.abs(dp)>watts ||
      b.u.some((v,j)=>direction*rounded(v-a.u[j]!)<1)) continue
    const holdV=rounded(median10(after,'mean')-median10(before,'mean'))
    const holdP=rounded(median10(after,'p')-median10(before,'p'))
    if(direction*holdV>=voltage && Math.abs(holdP)<=watts)matches.push({offset,dv,dp,holdV,holdP})
  }
  matches.sort((a,b)=>Math.abs(a.offset)-Math.abs(b.offset))
  return {hit:matches[0]??null,complete,count:matches.length}
}

/** Backward differences are expressed per minute and never bridge a missing slot. */
export function readCurve(slots:Samples,interval:1|5,key:Trace,phase?:number):Value[] {
  const values=slots.map(r=>{
    if(!r)return null
    if(key==='power')return r.p
    if(key==='watts'||key==='phasePower')return phase==null?null:r.watts?.[phase]??null
    return phase==null?r.mean:r.u[phase]??null
  })
  if(key!=='gradient' && key!=='phasePower')return values
  return values.map((v,i)=>{
    const prev=values[i-1]
    return v==null || prev==null?null:rounded((v-prev)/interval)
  })
}

/** Scale from the visible interval only. Signed gradients share a symmetric zero line. */
export function makeChart(key:Trace,series:Curve[],span:number) {
  const visible=series.map(c=>({...c,points:c.values.slice((60-span)/c.interval,(60+span)/c.interval)}))
  const valid=visible.flatMap(c=>c.points.filter(isNumber))
  const signed=key==='gradient'||key==='phasePower'
  const floor=key==='voltage' ? .5 : key==='gradient' ? .1 : 1
  const lo=Math.min(...valid),hi=Math.max(...valid)
  const desired=Math.max(floor,signed?Math.max(-lo,hi)/2:(hi-lo)/3)
  const scale=10**Math.floor(Math.log10(desired))
  const unit=([1,2,2.5,5,10].find(d=>d*scale>=desired)??10)*scale
  const bottom=signed?-2:Math.floor(lo/unit)
  const top=signed?2:Math.max(bottom+1,Math.ceil(hi/unit))
  const y=(v:number)=>94-88*(v/unit-bottom)/(top-bottom)
  const guides=Array.from({length:valid.length?top-bottom+1:0},(_,i)=>{
    const value=rounded((top-i)*unit)
    return {value,y:y(value)}
  })
  const curves=visible.map(c=>{
    let path=''
    const dx=1000/c.points.length
    c.points.forEach((v,i)=>{
      if(v==null)return
      path+=(c.points[i-1]==null?'M'+(dx*i).toFixed(2)+' ':'V')+y(v).toFixed(2)+'H'+(dx*(i+1)).toFixed(2)
    })
    return {color:c.color,interval:c.interval,values:c.values,path}
  })
  return {key,curves,guides}
}
