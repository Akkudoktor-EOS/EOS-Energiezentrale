import type { Values } from './gridWeek'
import { isNumber } from '@/utils/format'
import type { GridHistory } from '@/types/gridObservation'
import type { analyseSteps } from './gridSteps'
import type { seriesForWeek } from './gridWeek'

export type TrackKey='raw'|'clean'|'phases'|'spread'|'dv'|'dp'|'index'|'power'|'price'|'pv'
export type ChartData=Record<Exclude<TrackKey,'phases'>,Values> & {
  phases:readonly (number[]|null)[]; rates:readonly (number[]|null)[]
}
/** A five-minute slope in V/min or W/min. Never infer a slope from the tariff bins. */
export function fineData(report:GridHistory,d:ReturnType<typeof seriesForWeek>,source:ReturnType<typeof analyseSteps>):ChartData {
  const {steps}=source
  const k=report.calibration.status==='ready'?report.calibration.slope:null
  const hold=(a:Values)=>a.flatMap(v=>[v,v,v])
  const inputs=report.history.flatMap(p=>[0,1,2].map(j=>p.readings?.[j]))
  const phases=inputs.map(r=>r?.volts.length && r.volts.length===report.voltages.length && r.volts.every(isNumber) ?
    [...r.volts]:null)
  const raw=phases.map(u=>u?u.reduce((a,b)=>a+b,0)/u.length:null)
  const power=inputs.map(r=>r?.power!=null?r.power/1000:null)
  return {
    raw, power, clean:raw.map((v,i)=>v!=null && k!=null && power[i]!=null?v+k*power[i]:null),
    phases,spread:phases.map(u=>u && u.length>=2 ? Math.max(...u)-Math.min(...u):null),
    dv:steps.map(s=>s?s.dv/5:null), dp:steps.map(s=>s?s.dp/5:null),
    rates:steps.map(s=>s?s.delta.map(v=>v/5):null),
    price:hold(d.price),pv:hold(d.pv),index:hold(report.history.map(p=>p.index))
  }
}
const fmt=(v:number)=>v.toFixed(2)
export const block=(i:number,n:number,y:number,h:number)=>{
  const w=1000/n
  return 'M'+fmt(i*w)+' '+fmt(y)+'h'+fmt(w)+'v'+fmt(h)+'h-'+fmt(w)+'Z'
}
const colours=['var(--gl-l1)','var(--gl-l2)','var(--gl-l3)']
function linePath(list:Values,y:(v:number)=>number,rate:boolean) {
  const x=(i:number)=>fmt(1000*i/list.length)
  return list.map((v,i)=>{
    if(v==null)return ''
    if(rate)return (list[i-1]==null?'M':'L')+x(i+.5)+' '+fmt(y(v))+(list[i-1]==null?'h.01':'')
    return (list[i-1]==null?'M'+x(i)+' ':'V')+fmt(y(v))+'H'+x(i+1)
  }).join('')
}
export function weekTracks(d:ChartData,limits:readonly number[],en:boolean,fine:boolean,
  showRates:boolean,cutV:number,cutW:number,start:number,count:number,phaseCount:number) {
  const slice=(a:Values)=>a.slice(start,start+count)
  const phases=(a:ChartData['phases'])=>Array.from({length:phaseCount},(_,j)=>a.slice(start,start+count).map(p=>p?.[j]??null))
  function track(name:Exclude<TrackKey,'raw'>,unit:string) {
    const rate=name==='dv'||name==='dp'
    const sets:Values[]=name==='phases'?phases(d.phases):name==='clean'?[slice(d.raw),slice(d.clean)]:
      name==='dv'&&showRates?[...phases(d.rates),slice(d.dv)]:[slice(d[name])]
    const ticks=name==='clean'?limits:name==='phases'&&en?[195.5,207,230,253]:
      name==='dv'?[-cutV/5,cutV/5]:name==='dp'?[-cutW/5,cutW/5]:[]
    const valid=sets.flat().filter((v):v is number=>v!=null)
    const extent=[...valid,...ticks]
    if(['spread','power','pv','dv','dp'].includes(name))extent.push(0)
    const low=Math.min(...extent),high=Math.max(...extent)
    const unitStep=name==='dv' ? 0.1 : name==='dp'?(high-low>1000?500:50):
      name==='pv'||high-low<3 ? 0.5 : high-low>20?5:high-low>10?2:1
    let min=extent.length?Math.floor(low/unitStep)*unitStep:0
    let max=extent.length?Math.ceil(high/unitStep)*unitStep:1
    if(min===max)max=min+unitStep
    if(name==='index'){min=-2;max=2}
    if(rate){max=Math.max(-min,max);min=-max}
    const y=(v:number)=>94-(v-min)*88/(max-min)
    const curves=sets.map((list,j)=>{
      const phase=name==='phases'||(name==='dv'&&j<sets.length-1)
      return { list, phase, color:phase?colours[j]:name==='clean'&&j===0?'var(--cg-raw)':'currentColor',
        path:name==='index'?'':linePath(list,y,rate) }
    })
    const bars=(direction:number)=>name!=='index'?'':sets[0]!.map((v,i)=>
      v&&Math.sign(v)===direction?block(i,count,50,y(v)-50):'').join('')
    const gaps=sets[0]!.map((_,i)=>sets.every(l=>l[i]==null)?block(i,count,0,100):'').join('')
    return {name,unit,y,curves,present:valid.length>0,guides:[max,(min+max)/2,min],ticks,gaps,rate,
      upper:bars(1),lower:bars(-1),zero:min<0&&max>0?y(0):null}
  }
  return [track('clean','V'),...(fine&&phaseCount===3?[track('dv','V/min'),track('dp','W/min')]:[]),
    track('phases','V'),...(phaseCount>=2?[track('spread','V')]:[]),
    track('power','kW'),track('index',''),track('price','ct/kWh'),track('pv','kW')]
}
