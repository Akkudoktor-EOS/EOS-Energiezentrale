import { computed, ref, watch } from 'vue'
import type { GridHistory } from '@/types/gridObservation'
import { analyseSteps, filterSteps } from './gridSteps'

export type Section='state'|'gradients'|'analysis'
export function useGridSteps(
  props: { report:GridHistory; section:Section; cursor:number },
  choose:(i:number)=>void,
) {
  const voltage=ref(2)
  const watts=ref(200)
  const source=computed(()=>analyseSteps(props.report.history))
  const result=computed(()=>filterSteps(source.value,voltage.value,watts.value))
  const events=computed(()=>result.value.events)
  const kept=computed(()=>events.value.filter(s=>s.status==='lasting').length)
  const ids=computed(()=>new Set(events.value.map(e=>e.i)))
  const sub=ref(2)
  const pos=computed(()=>props.section==='analysis'?props.cursor:props.cursor*3+sub.value)
  const step=computed(()=>source.value.steps[pos.value])
  const match=computed(()=>events.value.findIndex(e=>e.i===pos.value))
  const entry=computed(()=>events.value[match.value])
  function pick(i:number) {
    if (!Number.isInteger(i))return
    if (props.section==='analysis') {choose(i);return}
    const k=Math.min(source.value.steps.length-1,Math.max(0,i))
    sub.value=k%3
    choose(Math.floor(k/3))
  }
  function next(forward:boolean) {
    const found=events.value
    if(!found.length)return
    const ix=forward?found.find(e=>e.i>pos.value):[...found].reverse().find(e=>e.i<pos.value)
    pick((ix??(forward?found[0]!:found.at(-1)!)).i)
  }
  let inspect=false
  function inspectHere(){ inspect=true }
  function latest(){sub.value=2}
  watch(()=>props.section,section=>{
    if(section!=='gradients')return
    if(inspect){inspect=false;pick(pos.value);return}
    const target=entry.value??events.value.find(e=>Math.floor(e.i/3)===props.cursor)??events.value.at(-1)
    if(target)pick(target.i)
    else if(!step.value){
      const fallback=source.value.steps.filter(s=>s!=null).at(-1)?.i??-1
      if(fallback>=0)pick(fallback)
    }
  },{immediate:true})
  watch([voltage,watts],()=>{
    if(props.section==='gradients' && match.value<0 && events.value.length)next(true)
  })
  return {voltage,watts,source,result,events,kept,ids,pos,step,match,entry,pick,next,inspectHere,latest}
}
