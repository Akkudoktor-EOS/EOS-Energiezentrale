<script setup lang="ts">
import {computed,ref,shallowRef,watch} from 'vue'
import {useHost,useSnapshot} from '@/composables/useHost'
import {createFormat} from '@/utils/format'
import {linePath,MINUTE,tapTrace,type TapEvent} from './gridTaps'
import type {GridHistory} from '@/types/gridObservation'
import {hasMinuteSource} from './gridMinute'

const props=defineProps<{event:TapEvent;report:GridHistory}>()
const host=useHost(), snap=useSnapshot()
const {decimal,t}=host
const date=createFormat(host,()=>snap.value.zone)
const center=computed(()=>Date.parse(props.event.time))
const clock=(i:number)=>date.date(center.value+(i-10)*MINUTE,{hour:'2-digit',minute:'2-digit'})
const slots=shallowRef(tapTrace(null,0))
const pos=ref(10)
const pending=ref(false)
const retry=ref(0)
const phases=ref(false)
const capable=computed(()=>hasMinuteSource(props.report))
watch([center,()=>props.report.voltages.join(),retry,capable],async ([at],_,onCleanup)=>{
  let active=true
  onCleanup(()=>{active=false})
  pending.value=capable.value
  pos.value=10
  slots.value=tapTrace(null,at)
  if(!capable.value)return
  try {
    const reply=await host.request('grid_observation',{
      voltages:[...props.report.voltages],minute_at:new Date(Math.floor(at/(5*MINUTE))*5*MINUTE).toISOString(),
    })
    if(active)slots.value=tapTrace(reply,at)
  } catch {
    // The independently validated event summary remains available if its window is missing.
  } finally {if(active)pending.value=false}
},{immediate:true})
const chosen=computed(()=>slots.value[pos.value])
const n=computed(()=>slots.value.filter(Boolean).length)
const series=computed(()=>{
  const values=(j:number)=>slots.value.map(x=>!x?null:j===-1?x.mean:x.volts[j]!)
  const lines=phases.value?[0,1,2].map(j=>({values:values(j),label:'L'+(j+1),color:'var(--gl-l'+(j+1)+')'})):
    [{values:values(-1),label:'Ø',color:'var(--cg-clean)'}]
  const all=lines.flatMap(c=>c.values).filter((v):v is number=>v!=null)
  const low=Math.floor(Math.min(...all)-.2),high=Math.ceil(Math.max(...all)+.2)
  return {low,high,lines:lines.map(c=>({...c,d:linePath(c.values,low,high)}))}
})
function seek(e:PointerEvent){
  const el=e.currentTarget as HTMLElement
  const r=el.getBoundingClientRect()
  if(r.width)pos.value=Math.min(20,Math.max(0,Math.round((e.clientX-r.left)*20/r.width)))
  if(e.type==='pointerdown')el.setPointerCapture?.(e.pointerId)
}
function move(e:KeyboardEvent){
  const delta:Record<string,number>={ArrowLeft:-1,ArrowRight:1,Home:-20,End:20}
  if(delta[e.key]!=null){pos.value=Math.min(20,Math.max(0,pos.value+delta[e.key]!));e.preventDefault()}
}
const reading=computed(()=>clock(pos.value)+' · '+(chosen.value?decimal(chosen.value.mean,2)+' V · '+decimal(chosen.value.power,1)+' W':'—'))
</script>
<template>
  <div data-tap-trace class="gt-trace">
    <small v-if="pending" role="status">{{ t('grid.mPreview') }}</small>
    <template v-else-if="n">
      <div class="cg-row">
        <time>{{ reading }}</time>
        <div class="ck-switch">
          <button type="button" :aria-pressed="!phases" @click="phases=false">{{ t('grid.mMean') }}</button>
          <button type="button" :aria-pressed="phases" @click="phases=true">L1 · L2 · L3</button>
        </div>
      </div>
      <div class="gt-wave">
        <div role="slider" tabindex="0" :aria-label="t('grid.tTrace')" aria-valuemin="0" aria-valuemax="20"
          :aria-valuenow="pos" :aria-valuetext="reading" @keydown="move"
          @pointerdown="seek" @pointermove="($event.pointerType==='mouse'||$event.buttons===1)&&seek($event)">
          <svg viewBox="0 0 1000 100" preserveAspectRatio="none" aria-hidden="true">
            <rect x="475" width="50" height="100" fill="var(--accent)" opacity=".16"/>
            <path d="M0 6h1000 M0 50h1000 M0 94h1000 M250 0v100 M750 0v100" stroke="var(--edge)"/>
            <path v-for="l in series.lines" :key="l.label" :d="l.d" data-minute-line :stroke="l.color" stroke-width="2" fill="none"/>
            <path :d="'M'+pos*50+' 0v100'" stroke="var(--ink)" stroke-dasharray="4 3"/>
          </svg>
          <div class="gt-ticks"><span v-for="i in [0,5,10,15,20]" :key="i">{{ clock(i) }}</span></div>
        </div>
        <div class="gt-scale"><span v-for="y in [series.high,(series.low+series.high)/2,series.low]" :key="y">{{ decimal(y,1) }} V</span></div>
      </div>
      <div class="cg-row">
        <small v-for="l in series.lines" :key="l.label" :style="{color:l.color}">{{ l.label }} {{ l.values[pos]==null?'—':decimal(l.values[pos]!,2) }} V</small>
        <small>Shelly · 1 min · {{ n }}/21</small>
      </div>
    </template>
    <div v-else class="cg-jumps">
      <small>{{ t('grid.tNoDetail') }}</small>
      <button v-if="capable" type="button" @click="retry++">{{ t('grid.tRetry') }}</button>
    </div>
  </div>
</template>
