<script setup lang="ts">
import {computed,ref,shallowRef,watch} from 'vue'
import {useHost,useSnapshot} from '@/composables/useHost'
import {createFormat} from '@/utils/format'
import type {GridHistory} from '@/types/gridObservation'
import GridTapTrace from './GridTapTrace.vue'
import GridIndexCheck from './GridIndexCheck.vue'
import {MINUTE,quarter,tapDays,tapStats,readWeek,type TapWeek,type TapEvent} from './gridTaps'
import {hasMinuteSource} from './gridMinute'

const props=defineProps<{report:GridHistory}>()
const emit=defineEmits<{locate:[i:number]}>()
const host=useHost(),snapshot=useSnapshot()
const date=createFormat(host,()=>snapshot.value.zone)
const {decimal,t}=host
const fmt=(n:number|null|undefined,places=2,sign=false)=>n==null?'—':(sign&&n>0?'+':'')+decimal(n,places).replace(/^-/,'−')
const stamp=(ms:number|string)=>date.date(typeof ms==='string'?Date.parse(ms):ms,
  {day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',timeZoneName:'short'})
const day=(ms:number)=>date.date(ms,{day:'2-digit',month:'2-digit'})
const end=computed(()=>Date.parse(props.report.history.at(-1)?.time??'')+15*MINUTE)
const meter=computed(()=>JSON.stringify([props.report.voltages,props.report.grid_entity,props.report.grid_factor]))
const week=shallowRef<TapWeek|null>(null)
const retry=ref(0)
const failed=ref(false)
const selected=ref('')
const compare=ref(false)
const capable=computed(()=>hasMinuteSource(props.report)&&Number.isFinite(end.value))
watch([end,meter,retry,capable],([until],previous,onCleanup)=>{
  let active=true
  let timer:ReturnType<typeof setTimeout>|undefined
  onCleanup(()=>{active=false;clearTimeout(timer)})
  if(previous?.[1]!==meter.value)selected.value=''
  week.value=null
  failed.value=false
  if(!capable.value)return
  async function poll(){
    if(!active||!capable.value)return
    try{
      const data=await host.request('grid_observation',{tap_week:new Date(until).toISOString(),voltages:[...props.report.voltages]})
      if(!active)return
      const next=readWeek(data,until)
      if(!next){failed.value=true;return}
      week.value=next
      if(next.status==='loading')timer=setTimeout(poll,7000)
    }catch{if(active)failed.value=true}
  }
  void poll()
},{immediate:true})
const loading=computed(()=>capable.value&&!failed.value&&(!week.value||week.value.status==='loading'))
const days=computed(()=>week.value?tapDays(week.value,snapshot.value.zone??undefined):[])
const events=computed(()=>week.value?.events??[])
const stats=computed(()=>tapStats(events.value,props.report))
const chosen=computed(()=>events.value.find(e=>e.time===selected.value)??events.value.at(-1))
const index=computed(()=>chosen.value?events.value.indexOf(chosen.value):-1)
const q=computed(()=>chosen.value?quarter(props.report,Date.parse(chosen.value.time)):-1)
const loc=computed(()=>q.value<0?-1:q.value*3+Math.floor((Date.parse(chosen.value!.time)-Date.parse(props.report.history[q.value]!.time))/(5*MINUTE)))
const maxPhase=computed(()=>Math.max(...(chosen.value?.delta??[]).map(Math.abs),1))
function move(d:number){
  const n=events.value.length
  if(n)selected.value=events.value[(index.value+n+d)%n]!.time
}
function label(e:TapEvent){
  return stamp(e.time)+' · '+fmt(e.dv,2,true)+' V · '+fmt(e.dp,1,true)+' W'
}
</script>
<template>
  <section class="gt-panel" data-taps>
    <div class="cg-row">
      <b class="gt-title">{{ t('grid.tTitle') }}</b>
      <div class="ck-switch">
        <button type="button" :aria-pressed="!compare" @click="compare=false">{{ t('grid.tWeek') }}</button>
        <button type="button" data-index-check :aria-pressed="compare" @click="compare=true">{{ t('grid.tTest') }}</button>
      </div>
    </div>
    <small>{{ t('grid.tCaution') }}</small>
    <div v-if="!capable" class="gt-status">{{ t('grid.tMeter') }}</div>
    <div v-else-if="failed||loading||week?.status==='partial'" class="gt-status" role="status">
      <span>{{ t(failed?'grid.tFailed':loading?'grid.tLoading':'grid.tPartial') }}</span>
      <progress v-if="loading" :value="week?.count??0" max="10080"/>
      <b v-if="week">{{ week.count }} / {{ week.expected }} min</b>
      <button v-if="!loading" class="gn-link" type="button" data-tap-retry @click="retry++">{{ t('grid.tRetry') }}</button>
    </div>
    <template v-if="week">
      <div class="cg-row gt-scope"><small>Shelly · {{ stamp(week.start) }} – {{ stamp(week.end) }}</small>
        <small>{{ t('grid.tValid') }} {{ week.valid }} / {{ week.expected }} min · {{ t('grid.tRejected') }} {{ week.invalid }}</small>
      </div>
    </template>
    <GridIndexCheck v-if="compare" :week="week" :report="report"/>
    <template v-else-if="week">
      <div v-if="events.length" class="gt-stats">
        <span>{{ t('grid.tCandidates') }}<b>{{ events.length }}</b></span>
        <span>{{ t('grid.tUp') }}<b class="gt-up">↑ {{ stats.up }}</b></span>
        <span>{{ t('grid.tDown') }}<b class="gt-down">↓ {{ stats.down }}</b></span>
        <span>{{ t('grid.median') }} |ΔŪ|<b>{{ fmt(stats.median) }} V</b></span>
        <span data-tap-level>{{ t('grid.tAtZero') }}<b>{{ stats.neutral }} / {{ stats.known }}</b></span>
      </div>
      <p v-else-if="!loading">{{ t(week.pairs?'grid.tEmpty':'grid.tNoPairs') }}</p>
      <template v-if="events.length">
        <div class="gt-days" :aria-label="t('grid.tWeek')" role="group">
          <div class="gt-hours"><small v-for="i in [0,4,8,12,16,20,24]" :key="i">{{ String(i).padStart(2,'0') }}:00</small></div>
          <div v-for="d in days" :key="d.key" class="gt-day">
            <time>{{ day(d.ms) }}</time>
            <div class="gt-lane">
              <button type="button" v-for="p in d.pins" :key="p.event.time" :title="label(p.event)"
                data-tap-pin :aria-label="label(p.event)" :aria-pressed="chosen?.time===p.event.time"
                :class="[p.event.dv>0?'gt-up':'gt-down',{'gt-right':p.left>55}]"
                :style="{left:p.left+'%'}" @click="selected=p.event.time">
                <i>{{ p.event.dv>0?'↑':'↓' }}</i>
                <span v-if="d.pins.every(q=>q===p||Math.abs(q.left-p.left)>(p.left<=55&&q.left>55||q.left<=55&&p.left>55?37:20))">{{ p.clock }}<em> · {{ fmt(p.event.dv,2,true) }} V</em></span>
              </button>
            </div>
          </div>
        </div>
        <div v-if="chosen" class="gt-entry">
          <div class="cg-jumps">
            <button type="button" :disabled="events.length<2" :aria-label="t('grid.backhit')" @click="move(-1)">‹</button>
            <b>{{ index+1 }}/{{ events.length }}</b>
            <button type="button" :disabled="events.length<2" :aria-label="t('grid.nexthit')" @click="move(1)">›</button>
          </div>
          <select :aria-label="t('grid.chooseEvent')" :value="chosen.time" @change="selected=($event.target as HTMLSelectElement).value">
            <option v-for="e in [...events].reverse()" :key="e.time" :value="e.time">{{ label(e) }}</option>
          </select>
          <button v-if="loc>=0" type="button" class="gn-link" data-tap-show @click="emit('locate',loc)">{{ t('grid.overview') }} →</button>
        </div>
        <section v-if="chosen" data-tap-selected class="gt-detail">
          <div class="cg-row gt-focus">
            <div><time>{{ stamp(chosen.time) }}</time><strong :class="chosen.dv>0?'gt-up':'gt-down'">{{ fmt(chosen.dv,2,true) }} V · {{ fmt(chosen.pct,2,true) }} %</strong></div>
            <div><small>{{ t('grid.tSides') }}</small><b>{{ fmt(chosen.before) }} → {{ fmt(chosen.after) }} V</b></div>
            <div><small>ΔP · {{ t('grid.power') }}</small><b>{{ fmt(chosen.dp,1,true) }} W</b></div>
            <div data-tap-sequence>
              <small>{{ t('grid.tLevel') }} · 15 min</small>
              <span><span :title="t('grid.before')">{{ fmt(q>=0?report.history[q-1]?.index:null,0,true) }}</span>
                → <b :title="t('grid.mMinute')">{{ fmt(report.history[q]?.index,0,true) }}</b> →
                <span :title="t('grid.after')">{{ fmt(q>=0?report.history[q+1]?.index:null,0,true) }}</span></span>
            </div>
          </div>
          <div class="gt-comparison">
            <GridTapTrace :event="chosen" :report="report"/>
            <div class="gt-phases">
              <div><small></small><small>ΔU</small><small>ΔP</small><small>Max−Min</small></div>
              <div v-for="(v,j) in chosen.delta" :key="j">
                <b :style="{color:'var(--gl-l'+(j+1)+')'}">L{{ j+1 }}</b>
                <div :class="v>0?'gt-up':'gt-down'"><b>{{ fmt(v,2,true) }} V</b><div class="gt-base"><i :style="{width:50*Math.abs(v)/maxPhase+'%',left:50+50*Math.min(0,v)/maxPhase+'%'}"/></div></div>
                <span>{{ fmt(chosen.delta_p[j],1,true) }} W</span>
                <span data-tap-range>{{ fmt(chosen.ranges[j]) }} V</span>
              </div>
              <small>ΔŪ · {{ t('grid.median') }} ±10 min</small>
              <b>{{ fmt(chosen.hold_v,2,true) }} V · {{ fmt(chosen.hold_p,1,true) }} W</b>
              <small>{{ t('grid.'+chosen.status) }}<template v-if="chosen.merged>1"> · {{ chosen.merged }} {{ t('grid.tMerged') }}</template></small>
            </div>
          </div>
        </section>
      </template>
      <details class="cg-details">
        <summary>{{ t('grid.tMethod') }} · {{ week.pairs }} {{ t('grid.tTriples') }}</summary>
        <p>{{ t('grid.tRule') }}</p>
        <p>ΔUᵢ = Uᵢ(t + 1 min) − Uᵢ(t − 1 min) · ΔŪ = (ΔU₁ + ΔU₂ + ΔU₃) / 3</p>
        <p>{{ t('grid.tStable') }}</p>
        <p>{{ t('grid.tQuality') }}</p>
      </details>
    </template>
  </section>
</template>
