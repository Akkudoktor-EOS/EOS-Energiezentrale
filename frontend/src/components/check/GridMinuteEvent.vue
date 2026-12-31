<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { useHost, useSnapshot } from '@/composables/useHost'
import type { GridHistory } from '@/types/gridObservation'
import type { Step, analyseSteps } from './gridSteps'
import { hasMinuteSource, minuteSlots, minuteMatch, readCurve, fiveSlots, makeChart } from './gridMinute'

const props=defineProps<{
  report:GridHistory; source:ReturnType<typeof analyseSteps>; step:Step; voltage:number; watts:number
}>()
const host=useHost()
const snapshot=useSnapshot()
const dateFmt=computed(()=>new Intl.DateTimeFormat(host.locale(),{
  ...(snapshot.value.zone?{timeZone:snapshot.value.zone}:{}),hour:'2-digit',minute:'2-digit',hourCycle:'h23',
}))
const {decimal,t}=host
const center=computed(()=>props.step.b.time)
const clock=(m:number)=>dateFmt.value.format(center.value+m*60_000)
const show=(n:number|null|undefined,d=2,sign=false)=>{
  if(n==null)return '—'
  const value=Math.abs(n)<.5*10**(-d)?0:n
  return (sign&&value>0?'+':'')+decimal(value,d).replace(/^-/,'−')
}
const minutes=shallowRef(minuteSlots(null,0))
const loading=ref(false)
const failed=ref(false)
const retry=ref(0)
const cursor=ref(0)
const span=ref(30)
const phases=ref(false)
const coarse=ref(false)
const phaseLevel=ref(false)
const five=computed(()=>fiveSlots(props.source,props.step))
const check=computed(()=>minuteMatch(minutes.value,props.step,props.voltage,props.watts))
const partner=computed(()=>check.value.hit)
const capable=computed(()=>hasMinuteSource(props.report))
const meter=computed(()=>JSON.stringify([props.report.voltages,props.report.grid_entity,props.report.grid_factor]))
// The same selected instant can survive several refreshes of the weekly report.
// Only a changed selection, a different meter or a deliberate retry starts a request.
watch([center,meter,retry,capable] as const,async([stamp],_previous,cleanup)=>{
  let current=true
  cleanup(()=>{current=false})
  minutes.value=minuteSlots(null,stamp)
  cursor.value=0
  loading.value=capable.value
  failed.value=false
  if(!capable.value)return
  try{
    const reply=await host.request<unknown>('grid_observation',{
      voltages:[...props.report.voltages],minute_at:new Date(stamp).toISOString(),
    })
    if(current)minutes.value=minuteSlots(reply,stamp)
  }catch{
    if(current)failed.value=true
  }finally{
    if(current)loading.value=false
  }
},{immediate:true})

const coverage=computed(()=>{
  const slots=minutes.value.slice(60-span.value,60+span.value)
  return {count:slots.filter(Boolean).length,phase:slots.filter(z=>z?.watts).length,
    coarse:five.value.slice((60-span.value)/5,(60+span.value)/5).every(Boolean)}
})
const hasMinutes=computed(()=>coverage.value.count>0)
const fine=computed(()=>hasMinutes.value && (!phases.value || !coarse.value))
const colors=['var(--gl-l1)','var(--gl-l2)','var(--gl-l3)']
const tracks=computed(()=>{
  const phaseSeries=(key:'voltage'|'gradient'|'phasePower'|'watts',interval:1|5)=>colors.map((color,j)=>({
    color,interval,values:readCurve(interval===1?minutes.value:five.value,interval,key,j),
  }))
  const meanSeries=(key:'voltage'|'gradient'|'power')=>{
    const list=[{color:'var(--cg-clean)',interval:5 as const,values:readCurve(five.value,5,key)}]
    return hasMinutes.value?[{color:'var(--cg-raw)',interval:1 as const,values:readCurve(minutes.value,1,key)},...list]:list
  }
  const bipolar=phaseLevel.value?'watts':'phasePower'
  return [
    ...(['voltage','gradient'] as const).map(key=>makeChart(key,phases.value?phaseSeries(key,fine.value?1:5):meanSeries(key),span.value)),
    makeChart('power',meanSeries('power'),span.value),
    ...(coverage.value.phase?[makeChart(bipolar,phaseSeries(bipolar,1),span.value)]:[]),
  ]
})
const names={voltage:'voltage',gradient:'mGrad',power:'power',watts:'mLevel',phasePower:'mVariation'}
const units={voltage:'V',gradient:'V/min',power:'W',watts:'W',phasePower:'W/min'}
const stepSize=computed(()=>hasMinutes.value?1:5)
const location=computed(()=>50+50*(cursor.value+stepSize.value/2)/span.value)
const rows=computed(()=>tracks.value.map(r=>({
  key:r.key,
  title:t('grid.'+names[r.key]),
  unit:units[r.key],
  readouts:r.curves.map((c,j)=>{
    const value=c.values[Math.floor((60+cursor.value)/c.interval)]
    const label=(r.key==='watts'||r.key==='phasePower'||(phases.value&&r.key!=='power'))?'L'+(j+1):c.interval+' min'
    return {label,color:c.color,value:show(value,r.key==='gradient'?3:r.key==='voltage'?2:1,r.key!=='voltage')}
  }),
})))
const spoken=computed(()=>[clock(cursor.value),...rows.value.map(r=>r.title+' '+r.readouts.map(v=>v.label+' '+v.value+' '+r.unit).join(', '))].join(', '))
const ticks=computed(()=>Array.from({length:7},(_,i)=>clock(span.value*(i-3)/3)))
const reference=computed(()=>partner.value?.offset??0)
const detail=computed(()=>{
  const a=minutes.value[59+reference.value],b=minutes.value[60+reference.value]
  return colors.map((color,j)=>({
    color,label:'L'+(j+1),du:props.step.delta[j]!,
    minute:a&&b?b.u[j]!-a.u[j]!:null,
    dp:a?.watts&&b?.watts?b.watts[j]!-a.watts[j]!:null,
  }))
})
const maxDelta=computed(()=>Math.max(...props.step.delta.map(Math.abs),1))
function choose(m:number){
  const step=stepSize.value
  cursor.value=Math.max(-span.value,Math.min(span.value-step,Math.floor(m/step)*step))
}
watch([span,stepSize],()=>choose(cursor.value))
function seek(e:PointerEvent){
  const graph=(e.currentTarget as HTMLElement).getBoundingClientRect()
  if(graph.width)choose(((e.clientX-graph.left)/graph.width*2-1)*span.value)
}
function move(e:KeyboardEvent){
  const step=stepSize.value
  const offsets:Record<string,number>={ArrowLeft:-step,ArrowDown:-step,ArrowRight:step,ArrowUp:step,PageUp:5,PageDown:-5,
    Home:-2*span.value,End:2*span.value}
  const offset=offsets[e.key]
  if(offset!=null){e.preventDefault();e.stopPropagation();choose(cursor.value+offset)}
}
</script>

<template>
  <section class="gm-event" data-minute-event :aria-label="t('grid.mWindow')" :aria-busy="loading">
    <div class="gm-cards">
      <div v-for="(sample,j) in [step.a,step.b]" :key="j">
        <small>{{ t(j?'grid.after':'grid.before') }} · {{ clock(5*j-5) }}–{{ clock(5*j) }}</small>
        <b>{{ show(sample.mean) }} V</b>
        <small>{{ show(sample.p,1,true) }} W</small>
      </div>
      <div><small>ΔŪ · {{ t('grid.mStep') }}</small><b>{{ show(step.dv,2,true) }} V</b>
        <small>{{ show(step.dv/5,3,true) }} V/min</small></div>
      <div><small>{{ t('grid.power') }} · ΔP</small><b>{{ show(step.dp,1,true) }} W</b>
        <small>±{{ decimal(watts,0) }} W</small></div>
    </div>

    <div v-if="loading || (capable && (coverage.count<2*span || coverage.phase<coverage.count)) || !coverage.coarse"
      class="gm-info" role="status">
      <span v-if="loading">{{ t('grid.mPreview') }}</span>
      <template v-else>
        <span v-if="capable && !hasMinutes">{{ t(failed?'grid.mFailed':'grid.mEmpty') }}</span>
        <span v-else-if="capable && coverage.count<2*span">{{ coverage.count }}/{{ 2*span }} {{ t('grid.mPartial') }}</span>
        <span v-if="coverage.phase<coverage.count">{{ t('grid.mNoPower') }}</span>
        <span v-if="!coverage.coarse">{{ t('grid.mNoFive') }}</span>
        <button v-if="capable && coverage.phase<2*span" class="plan-link" type="button" data-minute-retry
          @click="retry++">{{ t('grid.retry') }}</button>
      </template>
    </div>

    <div class="cg-row">
      <div class="gm-tools">
        <div class="ck-switch">
          <button type="button" data-minute-mode="mean" :aria-pressed="!phases" @click="phases=false">{{ t('grid.mMean') }}</button>
          <button type="button" data-minute-mode="phases" :aria-pressed="phases" @click="phases=true">L1 · L2 · L3</button>
        </div>
        <div v-if="phases && hasMinutes" class="ck-switch">
          <button type="button" :aria-pressed="fine" @click="coarse=false">1 min</button>
          <button type="button" :aria-pressed="!fine" @click="coarse=true">5 min</button>
        </div>
        <div class="ck-switch" role="group" :aria-label="t('grid.mWindow')">
          <button v-for="m in [15,30,60]" :key="m" type="button" :data-minute-span="m"
            :aria-pressed="span===m" @click="span=m">{{ m===15?'30 min':m/30+' h' }}</button>
        </div>
      </div>
      <div class="gm-tools">
        <span v-if="hasMinutes" class="cg-raw-text">━ 1 min · Shelly</span>
        <span class="cg-clean-text">━ 5 min · Home Assistant</span>
      </div>
    </div>
    <div class="cg-row gm-read" :aria-label="t('grid.mTrace')" :title="t('grid.mRead')">
      <span>{{ t('grid.mSelected') }} <b>{{ clock(cursor) }}</b> · {{ t('grid.tip') }}</span>
      <div class="gm-tools">
        <button v-if="partner" type="button" class="plan-link" @click="choose(partner.offset)">{{ t('grid.mMinute') }} · {{ clock(partner.offset) }}</button>
        <button type="button" class="plan-link" @click="choose(0)">{{ t('grid.mEvent') }} · {{ clock(0) }}</button>
      </div>
    </div>
    <div class="gm-sync" role="slider" tabindex="0" :aria-label="t('grid.mRead')" :aria-valuemin="-span"
      :aria-valuemax="span-stepSize" :aria-valuenow="cursor" :aria-valuetext="spoken" @keydown="move">
      <div v-for="(r,j) in tracks" :key="r.key" class="gm-track" :data-minute-track="r.key">
        <div class="gm-name">
          <strong>{{ rows[j]!.title }} · {{ rows[j]!.unit }}</strong>
          <small v-if="r.key==='phasePower'||r.key==='watts'">1 min</small>
          <small v-else-if="phases&&r.key!=='power'">{{ fine?1:5 }} min</small>
          <span v-for="v in rows[j]!.readouts" :key="v.label" :style="{color:v.color}">{{ v.label }} <b>{{ v.value }}</b></span>
        </div>
        <div class="gm-chart" @pointerdown="seek" @pointermove="($event.pointerType==='mouse'||$event.buttons===1)&&seek($event)">
          <svg viewBox="0 0 1000 100" preserveAspectRatio="none" aria-hidden="true">
            <rect :x="500-5000/span" y="0" :width="5000/span" height="100" fill="var(--cg-raw)" opacity=".10"/>
            <rect x="500" y="0" :width="5000/span" height="100" fill="var(--cg-clean)" opacity=".12"/>
            <path v-for="k in 5" :key="k" :d="'M'+1000*k/6+' 0v100'" stroke="var(--edge)"/>
            <path v-for="g in r.guides" :key="'g'+g.value" :d="'M0 '+g.y+'H1000'"
              :stroke="g.value===0?'var(--dim)':'var(--edge)'" :stroke-width="g.value===0?1.5:1" />
            <path v-for="(c,k) in r.curves" :key="'c'+k" :data-curve="k" :d="c.path" fill="none"
              :stroke="c.color" :stroke-width="c.interval===5?2.3:1.75" stroke-linejoin="round"/>
            <path d="M500 0V100" stroke="var(--ink)" stroke-width="1.2" stroke-dasharray="4 4"/>
          </svg>
          <small v-for="g in r.guides" :key="g.value" class="gm-y" :style="{top:g.y+'%'}">{{ show(g.value,3) }}</small>
          <span v-if="!r.guides.length" class="gm-nodata">{{ t('grid.gap') }}</span>
          <i class="gm-cursor" :style="{left:location+'%'}"></i>
        </div>
      </div>
      <div class="gm-axis"><small v-for="(time,j) in ticks" :key="j" :style="{left:100*j/6+'%'}">{{ time }}</small></div>
    </div>
    <div class="cg-row gm-options">
      <small>{{ t('grid.mMark') }}</small>
      <div v-if="coverage.phase" class="ck-switch">
        <button type="button" :aria-pressed="!phaseLevel" @click="phaseLevel=false">ΔP · W/min</button>
        <button type="button" :aria-pressed="phaseLevel" @click="phaseLevel=true">P · W</button>
      </div>
    </div>
    <div class="gm-compare">
      <section>
        <div class="cg-row"><b>{{ t('grid.mPhaseStep') }}</b>
          <small>{{ t('grid.mSpread') }} {{ show(step.a.spread) }} → {{ show(step.b.spread) }} V</small></div>
        <table class="gm-table">
          <thead><tr><th></th><th>ΔU · 5 min</th><template v-if="hasMinutes"><th>ΔU · 1 min</th><th>ΔP · 1 min</th></template></tr></thead>
          <tbody><tr v-for="r in detail" :key="r.label">
            <th :style="{color:r.color}" scope="row">{{ r.label }}</th>
            <td><div class="gm-bar">
              <span><i :style="{background:r.color,left:50+50*Math.min(0,r.du)/maxDelta+'%',width:Math.abs(r.du)*50/maxDelta+'%'}"></i></span>
              <b>{{ show(r.du,2,true) }} V</b></div></td>
            <td v-if="hasMinutes">{{ show(r.minute,2,true) }} V</td>
            <td v-if="hasMinutes">{{ show(r.dp,1,true) }} W</td>
          </tr></tbody>
        </table>
        <small>5 min · {{ clock(0) }} <template v-if="hasMinutes"> &nbsp; / &nbsp; 1 min · {{ clock(reference) }}</template></small>
      </section>
      <section>
        <div class="cg-row"><b>{{ t(hasMinutes?'grid.mCheck':'grid.gBrief') }}</b><small v-if="hasMinutes">±5 min</small></div>
        <table class="gm-table">
          <thead><tr><th>{{ t('grid.mCompare') }}</th><th>ΔŪ</th><th>ΔP</th></tr></thead>
          <tbody>
            <tr><th scope="row">5 min · {{ clock(0) }}</th><td>{{ show(step.dv,2,true) }} V</td><td>{{ show(step.dp,1,true) }} W</td></tr>
            <tr><th scope="row">{{ t('grid.gBrief') }}</th><td>{{ show(step.holdV,2,true) }} V</td><td>{{ show(step.holdP,1,true) }} W</td></tr>
            <tr v-if="partner"><th scope="row">1 min · {{ clock(partner.offset) }}</th><td>{{ show(partner.dv,2,true) }} V</td><td>{{ show(partner.dp,1,true) }} W</td></tr>
            <tr v-if="partner"><th scope="row">{{ t('grid.median') }} · 10 min</th><td>{{ show(partner.holdV,2,true) }} V</td><td>{{ show(partner.holdP,1,true) }} W</td></tr>
          </tbody>
        </table>
        <small v-if="hasMinutes && !loading" data-minute-match :class="partner?'cg-clean-text':''">
          <template v-if="partner">{{ t('grid.mFound') }} · {{ clock(partner.offset) }}<template v-if="check.count>1"> · {{ check.count }} {{ t('grid.found') }}</template></template>
          <template v-else>{{ t(check.complete?'grid.mNotFound':'grid.unknownHold') }}</template>
        </small>
      </section>
    </div>
    <details class="cg-details">
      <summary>{{ t('grid.mHow') }}</summary>
      <p>{{ t('grid.mRaw') }}</p>
      <p>Ū = (U₁ + U₂ + U₃) / 3 · ΔX = X(t) − X(t − Δt) · g = ΔX / Δt · Δt {{ hasMinutes?'∈ {1, 5}':'= 5' }} min</p>
      <p v-if="hasMinutes">{{ t('grid.mPartner') }}</p>
      <p>|ΔŪ| ≥ {{ show(voltage) }} V · sign(ΔŪ) × ΔUᵢ ≥ 1 V · |ΔP| ≤ {{ show(watts,0) }} W</p>
      <p>{{ t('grid.mDirection') }} <template v-if="hasMinutes">{{ t('grid.mSame') }}</template></p>
    </details>
  </section>
</template>
