<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {useHost,useSnapshot} from '@/composables/useHost'
import {createFormat} from '@/utils/format'
import {weekTracks,block,type ChartData} from './gridWeekPlot'
import {hasMinuteSource} from './gridMinute'
import type {GridHistory} from '@/types/gridObservation'
import type {Value} from './gridWeek'
import GridBalance from './GridBalance.vue'

const props=defineProps<{
  chart:ChartData; report:GridHistory; fine:boolean; pos:number; marks:readonly number[]
  voltage:number; watts:number; when:string
}>()
const emit=defineEmits<{pick:[i:number]; inspect:[]; latest:[]}>()
const host=useHost(), snapshot=useSnapshot()
const dateFmt=createFormat(host,()=>snapshot.value.zone)
const {decimal,t}=host
const format=(v:Value|undefined,places=2,sign=false)=>v==null?'—':(sign&&v>0?'+':'')+decimal(v,places).replace(/^-/, '−')
const signed=(v:Value|undefined)=>format(v,0,true)
const labels={clean:'corrected',index:'step',power:'power',price:'price',pv:'pv',spread:'spread',dv:'voltageRate',dp:'powerRate',phases:'gPhases'}
const en=ref(false)
const boundaries=ref(true)
const showPhases=ref(true)
const ratePhases=defineModel<boolean>('ratePhases',{default:false})
const hours=defineModel<number>('hours',{default:168})
const start=ref(0)
const len=computed(()=>props.chart.raw.length)
const count=computed(()=>Math.min(len.value,props.fine?hours.value*12:len.value))
const end=computed(()=>start.value+count.value)
const offset=computed(()=>props.pos-start.value)
const pin=computed(()=>100*(offset.value+.5)/count.value+'%')
const slot=computed(()=>props.fine?300000:900000)
const divisions=computed(()=>count.value===2016||count.value===672?7:6)
function center(){
  start.value=Math.max(0,Math.min(len.value-count.value,props.pos-Math.floor(count.value/2)))
}
watch([hours,len],center,{immediate:true})
watch(()=>props.pos,()=>{if(props.pos<start.value||props.pos>=end.value)center()})
function pan(dir:number) {
  const d=Math.min(len.value-count.value,Math.max(0,start.value+dir*count.value))-start.value
  start.value+=d
  emit('pick',props.pos+d)
}
const ticks=computed(()=>{
  const base=Date.parse(props.report.history[0]!.time)+start.value*slot.value
  const days=count.value*slot.value>86400000
  return Array.from({length:divisions.value+1},(_,i)=>{
    const at=base+i*count.value/divisions.value*slot.value
    const clock=dateFmt.date(at,{hour:'2-digit',minute:'2-digit'})
    return {text:days?dateFmt.date(at,{day:'2-digit',month:'2-digit'}):clock,clock:days?clock:''}
  })
})
const limits=computed(()=>boundaries.value && props.report.basis!=='none' && props.report.limits.length===4?props.report.limits:[])
const steps=computed(()=>props.fine && props.report.voltages.length===3)
const tracks=computed(()=>weekTracks(props.chart,limits.value,en.value,props.fine,ratePhases.value,props.voltage,props.watts,start.value,count.value,props.report.voltages.length)
  .filter(r=>showPhases.value||!['phases','spread'].includes(r.name)))
const marked=computed(()=>props.marks.filter(i=>i>=start.value&&i<end.value))
const shade=computed(()=>props.fine?'':marked.value.map(i=>block(i-start.value,count.value,0,100)).join(''))
const current=computed(()=>tracks.value.map(({name,unit})=>
  t('grid.'+labels[name])+' '+(name==='phases'?props.chart.phases[props.pos]?.map(v=>format(v)).join(' / ')??'—':
    name==='index'?signed(props.chart.index[props.pos]):format(props.chart[name][props.pos])+' '+unit)
).join(', '))
function keys(e:KeyboardEvent) {
  const jump=props.fine?12:4
  const changes:Record<string,number>={ArrowLeft:-1,ArrowRight:1,ArrowDown:-1,ArrowUp:1,Home:-count.value,End:count.value,PageDown:-jump,PageUp:jump}
  const change=changes[e.key]
  if(change!=null){e.preventDefault();emit('pick',Math.min(end.value-1,Math.max(start.value,props.pos+change)))}
}
function seek(e:PointerEvent,isStep:boolean) {
  const el=e.currentTarget as HTMLElement
  const r=el.getBoundingClientRect()
  if(e.type==='pointerdown')el.setPointerCapture?.(e.pointerId)
  if(!r.width)return
  const index=start.value+Math.max(0,Math.min(count.value-1,Math.floor((e.clientX-r.left)/r.width*count.value)))
  if(isStep && marked.value.length && e.type==='pointerdown'){
    const target=marked.value.reduce((a,b)=>Math.abs(a-index)<=Math.abs(b-index)?a:b)
    if(Math.abs(target-index)*r.width/count.value<=5){emit('pick',target);return}
  }
  emit('pick',index)
}
</script>

<template>
  <div class="gn-trend">
    <div v-if="fine" class="cg-row gn-toolbar">
      <div class="ck-switch" role="group" :aria-label="t('grid.period')">
        <button v-for="h in [6,24,168]" :key="h" :data-hours="h" type="button" :aria-pressed="hours===h" @click="hours=h">{{ h===168?t('grid.week'):h+' h' }}</button>
      </div>
      <div class="cg-jumps gn-cursor">
        <button v-if="hours<168" type="button" :aria-label="t('grid.prevRange')" :disabled="start===0" @click="pan(-1)">«</button>
        <button type="button" :aria-label="t('grid.prev5')" :disabled="pos===0" @click="emit('pick',pos-1)">‹</button>
        <time>{{ when }}</time>
        <button type="button" :aria-label="t('grid.next5')" :disabled="pos===len-1" @click="emit('pick',pos+1)">›</button>
        <button v-if="hours<168" type="button" :aria-label="t('grid.nextRange')" :disabled="end===len" @click="pan(1)">»</button>
        <button type="button" @click="emit('latest')">{{ t('grid.latest') }}</button>
      </div>
      <button v-if="steps" type="button" class="gn-link" data-inspect :disabled="chart.dv[pos]==null" @click="emit('inspect')">{{ t(hasMinuteSource(report)?'grid.minuteZoom':'grid.tSteps') }} →</button>
    </div>
    <GridBalance :raw="chart.raw[pos]" :clean="chart.clean[pos]" :power="chart.power[pos]" :pv="chart.pv[pos]"
      :slope="report.calibration.slope" :fine="fine"/>
    <div class="cg-row gn-legend">
      <div v-if="steps" class="gn-dot-label"><i></i>{{ t('grid.rateMatches') }} · {{ marked.length }}</div>
      <small v-else-if="!fine">{{ t('grid.gFoot') }}</small>
      <div class="cg-jumps cw-filters">
        <button type="button" :aria-pressed="showPhases" @click="showPhases=!showPhases;en=false">{{ t('grid.gPhases') }}</button>
        <button v-if="steps" type="button" data-rate-phases :aria-pressed="ratePhases" @click="ratePhases=!ratePhases">{{ t('grid.ratesPhases') }}</button>
        <button type="button" data-week-limits :disabled="!report.limits.length" :aria-pressed="boundaries" @click="boundaries=!boundaries">{{ t('grid.gLimits') }}</button>
        <button type="button" data-week-en :aria-pressed="en" @click="en=!en;showPhases=true">{{ t('grid.gAbs') }}</button>
      </div>
    </div>
    <div class="cw-tracks gl-tracks" role="slider" tabindex="0" :aria-label="t(fine?'grid.ratePlot':'grid.analysis')"
      aria-valuemin="0" :aria-valuemax="count-1" :aria-valuenow="offset" :aria-valuetext="when+', '+current"
      @keydown="keys">
      <template v-for="r in tracks" :key="r.name">
        <div class="cw-track" :data-track="r.name">
          <div class="cw-label">
            <template v-if="r.name==='clean'">
              <span class="cg-raw-text">{{ t('grid.raw') }} <b>{{ format(chart.raw[pos]) }} V</b></span>
              <span class="cg-clean-text">{{ t('grid.corrected') }} <b>{{ format(chart.clean[pos]) }} V</b></span>
            </template>
            <template v-else-if="r.name==='phases'">
              <span v-for="(curve,j) in r.curves" :key="j" class="gl-phase" :style="{color:curve.color}">L{{ j+1 }} <b>{{ format(curve.list[offset]) }} V</b></span>
            </template>
            <span v-else-if="r.name==='index'">{{ t('grid.step') }} <b data-week-index>{{ signed(chart.index[pos]) }}</b></span>
            <span v-else>{{ t('grid.'+labels[r.name]) }} <b>{{ format(chart[r.name][pos],r.name==='dp'?1:r.name==='dv'?3:2,r.rate||r.name==='power') }} {{ r.unit }}</b></span>
            <small v-if="r.rate">±{{ format(r.ticks[1],3) }} {{ r.unit }}</small>
            <template v-if="r.name==='dv' && ratePhases">
              <small v-for="(v,j) in chart.rates[pos]" :key="j" :style="{color:'var(--gl-l'+(j+1)+')'}">L{{ j+1 }} {{ format(v,3,true) }}</small>
            </template>
          </div>
          <div class="cw-graph" @pointerdown="seek($event,r.name==='dv')" @pointermove="($event.buttons & 1) && seek($event,r.name==='dv')">
            <svg viewBox="0 0 1000 100" preserveAspectRatio="none" aria-hidden="true">
              <path v-for="d in divisions-1" :key="d" :d="'M'+(1000*d/divisions)+' 0v100'" stroke="var(--edge)"/>
              <path v-for="g in r.guides" :key="g" :d="'M0 '+r.y(g)+'h1000'" stroke="var(--dim)" stroke-dasharray="3 4" opacity=".24"/>
              <path v-if="r.zero!=null" :d="'M0 '+r.zero+'h1000'" stroke="var(--dim)" opacity=".55"/>
              <path v-if="r.gaps" :d="r.gaps" fill="var(--dim)" opacity=".16"/>
              <path v-if="shade" :d="shade" fill="var(--accent)" opacity=".24"/>
              <path v-for="(v,j) in r.ticks" :key="'bound'+j" :d="'M0 '+r.y(v)+'h1000'" :data-guide="j"
                :stroke="r.rate?'var(--dim)':r.name==='phases'?'var(--cg-clean)':j<2?'var(--cg-feed)':'var(--cg-load)'"
                :stroke-dasharray="j===0||j===3?'9 3':'3 4'" stroke-width="1.15" opacity=".94"/>
              <path v-for="(curve,j) in r.curves" :key="'line'+j" :d="curve.path" fill="none" :stroke="curve.color"
                :data-rate="r.rate?(curve.phase?'phase':'mean'):undefined" :stroke-width="curve.phase?1.15:1.55" :opacity="r.rate && curve.phase ? .8 : 1" :stroke-dasharray="r.name==='clean'&&j===0?'4 2':undefined"/>
              <path v-if="r.name==='dv'" :d="marked.map(i=>'M'+(1000*(i-start+.5)/count)+' '+r.y(chart.dv[i]??0)+'h.01').join('')"
                stroke="var(--gl-l3)" stroke-width="6" stroke-linecap="round" fill="none"/>
              <path v-if="r.upper" :d="r.upper" fill="var(--cg-load)" stroke="var(--cg-load)" stroke-width="0"/>
              <path v-if="r.lower" :d="r.lower" fill="var(--cg-feed)" stroke="var(--cg-feed)" stroke-width="0"/>
            </svg>
            <small v-if="!r.present" class="cw-empty">{{ t('grid.gapshort') }}</small>
            <i class="cw-mark" :style="{left:pin}">
              <template v-for="(curve,j) in r.curves" :key="j">
                <i v-if="curve.list[offset]!=null" :style="{top:r.y(curve.list[offset]!)+'%',color:curve.color}"></i>
              </template>
            </i>
          </div>
          <small class="cw-extents"><span v-for="g in r.guides" :key="g">{{ r.present ? format(g,2) : '—' }} {{ r.unit }}</span></small>
        </div>
        <div v-if="r.name==='clean' && limits.length" class="gl-limits">
          <small>{{ t('grid.gLimits') }} · {{ t(report.basis==='corrected'?'grid.corrected':'grid.raw') }} · 15 min</small>
          <span v-for="(v,j) in limits" :key="j" :class="j<2?'cw-minus':'cw-plus'">{{ signed([-2,-1,1,2][j]) }} · {{ format(v,2) }} V</span>
        </div>
        <small v-if="r.name==='phases' && en">{{ t('grid.gExplain') }}</small>
        <div v-if="r.name==='dv' || r.name==='pv'" class="gl-dates" :data-axis-after="r.name">
          <small>{{ when }}</small>
          <div class="cw-axis" :class="{'gn-days':ticks[0]?.clock}">
            <span v-for="(tick,i) in ticks" :key="i" :style="{left:100*i/divisions+'%'}">{{ tick.text }}<br v-if="tick.clock">{{ tick.clock }}</span>
          </div>
        </div>
      </template>
    </div>
    <small v-if="steps">{{ t('grid.rateEquation') }} · {{ t('grid.gFine') }}</small>
  </div>
</template>
