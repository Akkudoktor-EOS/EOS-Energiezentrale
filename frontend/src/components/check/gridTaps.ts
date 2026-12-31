import type {GridHistory} from '@/types/gridObservation'
import {isNumber} from '@/utils/format'

export const MINUTE=60_000
export type TapEvent={
  time:string; before:number; after:number; dv:number; dp:number; pct:number
  delta:number[]; delta_p:number[]; ranges:number[]
  hold_v:number|null; hold_p:number|null; merged:number
  status:'lasting'|'faded'|'powerShift'|'unknownHold'
}
export type TapWeek={
  status:'loading'|'ready'|'partial';start:string;end:string;count:number;expected:number
  valid:number;invalid:number;pairs:number;events:TapEvent[]
}
const triple=(x:unknown):x is number[]=>Array.isArray(x)&&x.length===3&&x.every(isNumber)
const optional=(v:unknown)=>v===null||isNumber(v)
export function readWeek(data:unknown,end:number):TapWeek|null {
  const d=data as TapWeek & {source:string}
  if(!d||d.source!=='shelly'||!['loading','ready','partial'].includes(d.status)
    ||Date.parse(d.end)!==end||Date.parse(d.start)!==end-10080*MINUTE||d.expected!==10080
    ||![d.count,d.valid,d.invalid,d.pairs].every(x=>Number.isInteger(x)&&x>=0&&x<=10080)
    ||!Array.isArray(d.events)||d.events.length>10080)return null
  let previous=end-10080*MINUTE
  for(const e of d.events){
    if(!e||typeof e.time!=='string')return null
    const ms=Date.parse(e.time)
    if(!Number.isFinite(ms)||ms%MINUTE!==0||ms<=previous||ms>=end-MINUTE
      ||![e.before,e.after,e.dv,e.dp,e.pct].every(isNumber)||!triple(e.delta)||!triple(e.delta_p)||!triple(e.ranges)
      ||!optional(e.hold_v)||!optional(e.hold_p)||!Number.isInteger(e.merged)||e.merged<1
      ||!['lasting','faded','powerShift','unknownHold'].includes(e.status))return null
    previous=ms
  }
  return d
}

export function quarter(report:GridHistory,ms:number){
  const first=report.history[0]
  if(!first)return -1
  const i=Math.floor((ms-Date.parse(first.time))/(15*MINUTE))
  const p=report.history[i]
  return p && ms>=Date.parse(p.time)&&ms<Date.parse(p.time)+15*MINUTE?i:-1
}
export function tapStats(events:TapEvent[],report:GridHistory){
  const sorted=events.map(e=>Math.abs(e.dv)).sort((a,b)=>a-b)
  const n=sorted.length
  const median=n?(sorted[Math.floor((n-1)/2)]!+sorted[Math.floor(n/2)]!)/2:null
  const up=events.filter(e=>e.dv>0).length
  const levels=events.map(e=>report.history[quarter(report,Date.parse(e.time))]?.index).filter(isNumber)
  return {median,up,down:n-up,lasting:events.filter(e=>e.status==='lasting').length,
    known:levels.length,neutral:levels.filter(v=>v===0).length}
}
type Pin={event:TapEvent; left:number;clock:string}
type Day={key:string;ms:number;pins:Pin[]}
export function tapDays(week:TapWeek,zone:string|undefined){
  const opts=zone?{timeZone:zone}:{}
  const day=new Intl.DateTimeFormat('sv-SE',{...opts,year:'numeric',month:'2-digit',day:'2-digit'})
  const hm=new Intl.DateTimeFormat('en-GB',{...opts,hour:'2-digit',minute:'2-digit',hourCycle:'h23'})
  const days=new Map<string,Day>()
  const start=Date.parse(week.start),end=Date.parse(week.end)
  // Step in UTC. Labels and positions on a civil-day axis use the installation's zone.
  function row(ms:number){
    const key=day.format(ms)
    if(!days.has(key))days.set(key,{key,ms,pins:[]})
    return days.get(key)!
  }
  for(let t=start;t<end;t+=60*MINUTE)row(t)
  row(end-1)
  for(const event of week.events){
    const t=Date.parse(event.time),clock=hm.format(t)
    const left=100*(Number(clock.slice(0,2))*60+Number(clock.slice(-2)))/1440
    row(t).pins.push({event,left,clock})
  }
  return Array.from(days.values()).sort((a,b)=>a.key.localeCompare(b.key))
}

export type MinuteSample={volts:number[];mean:number;power:number}
export function tapTrace(reply:unknown,center:number){
  const data=reply as {status:string;source:string;minutes:unknown[]}
  const samples=Array<MinuteSample|null>(21).fill(null)
  if(!data||data.status!=='ready'||data.source!=='shelly'||!Array.isArray(data.minutes))return samples
  const seen=new Set<number>()
  for(const row of data.minutes){
    const r=row as {time:string;volts:number[];min_v:number[];max_v:number[];power:number}
    if(!r||typeof r.time!=='string')continue
    const i=10+(Date.parse(r.time)-center)/MINUTE
    if(!Number.isInteger(i)||i<0||i>20)continue
    if(seen.has(i)){samples[i]=null;continue}
    seen.add(i)
    if(!triple(r.volts)||!isNumber(r.power)||!triple(r.min_v)||!triple(r.max_v)||
       r.volts.some((v,j)=>v<r.min_v[j]!-.002||v>r.max_v[j]!+.002))continue
    samples[i]={volts:r.volts,mean:r.volts.reduce((a,b)=>a+b)/3,power:r.power}
  }
  return samples
}
export function linePath(values:(number|null)[],low:number,high:number){
  return values.map((v,i)=>v==null?'':(values[i-1]==null?'M':'L')+
    (1000*i/(values.length-1)).toFixed(2)+' '+(94-88*(v-low)/(high-low)).toFixed(2)).join('')
}

/** Shift by whole UTC quarters. No inference across gaps or beyond the observed week. */
export function tapContrast(
  events:readonly Pick<TapEvent,'time'|'dv'>[], report:GridHistory, offset:-1|0|1,
  observed?:ReadonlySet<number>,
){
  const occupied=new Set<number>()
  const levels=[-2,-1,0,1,2]
  const histogram=levels.map(level=>({level,count:0,up:0,down:0}))
  let known=0,neutral=0
  for(const event of events){
    const ms=Date.parse(event.time)
    const center=quarter(report,ms)
    if(center<0)continue
    occupied.add(center)
    const index=quarter(report,ms+offset*15*MINUTE)
    const r=histogram.find(item=>item.level===report.history[index]?.index)
    if(!r)continue
    r.count++
    if(event.dv>0)r.up++
    else r.down++
    if(r.level===0)neutral++
    known++
  }
  // Denominator: every available starting quarter with a following quarter.
  // Two events in that following interval still count as one occupied interval.
  const rates=[{zero:false,count:0,total:0},{zero:true,count:0,total:0}]
  report.history.forEach((p,i)=>{
    const next=report.history[i+1]
    if(!isNumber(p.index)||!levels.includes(p.index)||!next||
       Date.parse(next.time)-Date.parse(p.time)!==15*MINUTE)return
    if(observed&&!observed.has(i+1))return
    const bucket=rates[p.index===0?1:0]!
    bucket.total++
    if(occupied.has(i+1))bucket.count++
  })
  return {histogram,known,neutral,rates}
}
