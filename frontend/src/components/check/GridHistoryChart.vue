<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useHost, useSnapshot } from '@/composables/useHost'
import type { GridHistory } from '@/types/gridObservation'
import GridContext from './GridContext.vue'
import GridQuality from './GridQuality.vue'
import GridWeek from './GridWeek.vue'
import GridTrace from './GridTrace.vue'
import { createFormat } from '@/utils/format'

const props = defineProps<{ report: GridHistory }>()
const host = useHost()
const snapshot = useSnapshot()
const format = createFormat(host, () => snapshot.value.zone)
const { decimal, t } = host
const sections=['state','gradients','analysis'] as const
const detailModes=['state','voltage','frequency'] as const
type Mode=typeof sections[number] | typeof detailModes[number]
const mode=ref<Mode>('state')
const section=computed(()=>mode.value==='analysis'||mode.value==='gradients'?mode.value:'state')
const detail=computed(()=>mode.value==='voltage'||mode.value==='frequency')
const week=ref(false)
const full=computed(()=>!detail.value || week.value)
function switchMode(name:Mode){
  if(name==='voltage'||name==='frequency'){
    if(pinned.value && (!detail.value || !props.report.history.slice(-96).some(p=>p.time===pinned.value)))week.value=true
  }
  mode.value=name
}
const points = computed(() => full.value ? props.report.history : props.report.history.slice(-96))
const last = computed(() => points.value.length - 1)
// Keep the chosen instant through a recorder refresh; null follows the latest completed slot.
const pinned = ref<string | null>(null)
const cursor = computed(() => {
  const offset = pinned.value === null ? -1 : points.value.findIndex(p => p.time === pinned.value)
  return offset >= 0 ? offset : last.value
})
const point = computed(() => points.value[cursor.value]!)
const valid = computed(() => points.value.some(p => p.mean !== null))
const cal = computed(() => props.report.calibration)
const adjusted = computed(() => cal.value.status === 'ready')
const volts = (v: number | null) => v === null ? '—' : decimal(v, 2) + ' V'
const level = (n: number | null) => n === null ? '—' : n > 0 ? '+' + n : String(n).replace('-', '−')
const power = computed(() => {
  const watts = point.value.power
  if (watts === null) return '—'
  return (watts>0?'+':'')+(Math.abs(watts) < 1000 ? decimal(Math.round(watts) || 0, 0) + ' W' : decimal(watts / 1000, 2) + ' kW')
})
const peak = computed(() => {
  let index = -1, max = -1
  points.value.forEach((p, i) => {
    if (p.mean === null || p.corrected === null) return
    const delta = Math.abs(p.corrected - p.mean)
    if (delta > max) { index = i; max = delta }
  })
  return index
})
const delta = computed(() => {
  const { mean, corrected } = point.value
  if (mean === null || corrected === null) return '—'
  const shift = Math.round((corrected - mean) * 1000) / 1000 || 0
  return (shift > 0 ? '+' : '') + decimal(shift, 3).replace(/^-/, '−') + ' V'
})
const label = computed(() => {
  const n = point.value.index
  if (n === null) return t(props.report.basis === 'none' ? 'grid.missing' : 'grid.gap')
  return t(n > 0 ? 'grid.increase' : n < 0 ? 'grid.decrease' : 'grid.typical')
})
const stamp = computed(() => {
  const start = Date.parse(point.value.time)
  return format.date(start, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) +
    ' – ' + format.date(start + 900_000, { hour: '2-digit', minute: '2-digit', timeZoneName: 'short' })
})
const aria = computed(() => [stamp.value, level(point.value.index), label.value, volts(point.value.mean),
  adjusted.value ? volts(point.value.corrected) : '', power.value].filter(Boolean).join(', '))
const ticks = computed(() => {
  const count = full.value ? 7 : 4
  const start = Date.parse(points.value[0]!.time)
  const opts: Intl.DateTimeFormatOptions = full.value ? { day: '2-digit', month: '2-digit' } : { hour: '2-digit', minute: '2-digit' }
  return Array.from({ length: count + 1 }, (_, i) => format.date(start + i * points.value.length / count * 900_000, opts))
})

const freq = computed(() => mode.value === 'frequency')
const hz = (v: number | null | undefined) => v == null ? '—' : decimal(v,3)+' Hz'
const step = computed(() => 1000 / points.value.length)
const showBand = ref(false)
const enView = computed(() => !freq.value && showBand.value)
const enMarks = [195.5, 207, 230, 253]
// Compare the reference band only with uncorrected phase readings.
const channels = computed(() => enView.value ? props.report.voltages.map((_,j) =>
  points.value.map(p => {
    const values=p.readings?.map(r=>r.volts[j])
    return values?.length===3 && values.every(v=>v!=null) ? (values[0]!+values[1]!+values[2]!)/3 : null
  })) : [])
const axis = computed<{min:number; max:number; gap?:number}>(() => {
  const values = points.value.flatMap(p => freq.value ? [p.frequency] : [p.mean,p.corrected])
    .filter((v): v is number => v != null)
  if (freq.value) {
    const radius = Math.max(.02, Math.ceil(Math.max(0,...values.map(v => Math.abs(v-50)))*100)/100)
    return { min: 50-radius, max: 50+radius }
  }
  if (enView.value) {
    values.push(...enMarks)
    for (const phase of channels.value) for (const v of phase) if (v!=null) values.push(v)
  } else values.push(...props.report.limits)
  if (!values.length) return { min: 229, max: 231 }
  const lo = Math.min(...values)-.35, hi = Math.max(...values)+.35
  const gap = [.5,1,2,2.5,5,10,20,25,50,100].find(d=>hi-lo<=6*d) ?? 100
  return { min: Math.floor(lo/gap)*gap, max: Math.ceil(hi/gap)*gap, gap }
})
const y = (v:number) => 184 - (v-axis.value.min)*172/(axis.value.max-axis.value.min)
const guides = computed(() => {
  const {min,max}=axis.value
  const gap=axis.value.gap
  if (gap==null) return [max,(max+min)/2,min]
  return Array.from({length:Math.round((max-min)/gap)+1},(_,i)=>max-i*gap)
})
const limits = computed(() => props.report.limits.length === 4 && props.report.basis!=='none' && !freq.value
  ? props.report.limits : [])
const modeValid = computed(() => freq.value ? points.value.some(p=>p.frequency!=null) : valid.value)
const canRank = computed(() => !freq.value && !enView.value && props.report.basis!=='none')
const bounds = computed(() => {
  const values=enView.value ? enMarks : limits.value
  let previous=-10
  // Only the callout labels move apart. Each line stays exactly at its own voltage.
  return values.map((v,i)=>({ v, i })).reverse().map(({v,i},j)=>{
    previous=Math.min(184-(values.length-1-j)*21,Math.max(previous+21,y(v)))
    return { v, i, position:previous, tag:enView.value ? '' : ['−2','−1','+1','+2'][i] }
  })
})
const focusX = computed(() => (cursor.value+.5)*step.value)
const samples = computed(() => points.value.map(p=>adjusted.value ? p.corrected : p.mean))
function extreme(high:boolean) {
  let index = -1, best = high ? -Infinity : Infinity
  samples.value.forEach((v,i) => {
    if (v!=null && (high ? v>best : v<best)) { index=i; best=v }
  })
  return index
}
const low = computed(() => extreme(false))
const high = computed(() => extreme(true))
const showsGap = computed(() => enView.value ? channels.value.some(row=>row.some(v=>v==null)) : points.value.some(p => freq.value ? p.frequency==null : p.mean==null || (adjusted.value && p.corrected==null)))
function line(values:readonly (number|null|undefined)[]) {
  let path='', gap=true
  values.forEach((v,i) => {
    if (v!=null) path+=(gap ? 'M':'L')+((i+.5)*step.value).toFixed(2)+' '+y(v).toFixed(2)+(gap?'h.1':'')
    gap=v==null
  })
  return path
}
const rawLine = computed(() => line(points.value.map(p=>p.mean)))
const correctedLine = computed(() => line(points.value.map(p=>p.corrected)))
const hzLine = computed(() => line(points.value.map(p=>p.frequency)))
const channelLines = computed(() => channels.value.map(row=>line(row)))
const gapLine = computed(() => points.value.map((p,i) => {
  if (enView.value ? channels.value.every(row=>row[i]!=null) :
      freq.value ? p.frequency!=null : p.mean!=null && (!adjusted.value || p.corrected!=null)) return ''
  return 'M'+(i*step.value).toFixed(2)+' 12h'+step.value.toFixed(2)+'v172h-'+step.value.toFixed(2)+'Z'
}).join(''))
const bars = computed(() => {
  const paths = { increase:'', decrease:'', typical:'', missing:'' }
  points.value.forEach(({index:n},i) => {
    const key=n===null ? 'missing' : n===0 ? 'typical' : n>0 ? 'increase' : 'decrease'
    const h=n===null ? 72 : n===0 ? 2 : -n*18
    const top=n===null ? 209 : n===0 ? 244 : 245
    const w=step.value*(n&&!week.value ? .9 : 1)
    paths[key]+='M'+((i+.5)*step.value-w/2).toFixed(2)+' '+top+'h'+w.toFixed(2)+'v'+h+'h-'+w.toFixed(2)+'Z'
  })
  return paths
})

const selectedV = computed(() => freq.value ? point.value.frequency : adjusted.value ? point.value.corrected : point.value.mean)
function choose(i: number) {
  pinned.value = points.value[Math.max(0, Math.min(last.value, i))]!.time
}
function seek(event: PointerEvent) {
  const box = (event.currentTarget as HTMLElement).getBoundingClientRect()
  if (box.width) choose(Math.floor((event.clientX - box.left) / box.width * points.value.length))
}
function move(event: KeyboardEvent) {
  const changes: Record<string, number> = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1, PageUp: 4, PageDown: -4,
    Home: -last.value, End: last.value }
  const delta = changes[event.key]
  if (delta !== undefined) {
    event.preventDefault()
    choose(cursor.value + delta)
  }
}
watch(week, () => {
  if (pinned.value && !points.value.some(p => p.time === pinned.value)) pinned.value = null
})
</script>

<template>
  <div class="gn-sections" role="group" data-grid-sections :aria-label="t('grid.title')">
    <button v-for="name in sections" :key="name" type="button" :data-mode="name" :aria-pressed="section===name" @click="switchMode(name)">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path v-if="name==='state'" d="M2 12h5l3-9 4 18 3-9h5"/>
        <path v-else-if="name==='gradients'" d="M3 19V5m0 14h18M4 15h6V8h5v5h6"/>
        <path v-else d="M3 20h18M6 16v-6m6 6V4m6 12v-4"/>
      </svg>{{ name==='state'?t('grid.tabstate'):name==='gradients'?t('grid.tabgradients'):t('grid.tabanalysis') }}
    </button>
  </div>
  <div v-if="section==='state'" class="cg-row gn-tools">
    <div class="ck-switch" role="group" :aria-label="t('grid.overview')">
      <button v-for="name in detailModes" :key="name" type="button" :data-mode="name==='state'?undefined:name"
        :aria-pressed="mode===name" @click="switchMode(name)">{{ t(name==='state'?'grid.overview':'grid.'+name) }}</button>
    </div>
    <div v-if="detail" class="ck-switch" role="group" :aria-label="t('grid.period')">
      <button type="button" data-days="1" :aria-pressed="!week" @click="week=false">{{ t('grid.day') }}</button>
      <button type="button" data-days="7" :aria-pressed="week" @click="week=true">{{ t('grid.week') }}</button>
    </div>
    <small v-else>{{ t('grid.gRaw') }}</small>
  </div>
  <div v-if="detail" class="cg-row cg-timebar">
    <div><button type="button" :aria-label="t('grid.prev')" :disabled="!cursor" @click="choose(cursor-1)">‹</button>
      <time :datetime="point.time">{{ stamp }}</time>
      <button type="button" :aria-label="t('grid.next')" :disabled="cursor===last" @click="choose(cursor+1)">›</button>
    </div>
    <button type="button" class="plan-link" :disabled="pinned===null" @click="pinned=null">{{ t('grid.latest') }}</button>
  </div>
  <GridWeek v-if="!detail" :section="section" :report="report" :cursor="cursor" :stamp="stamp"
    @select="choose" @open-events="switchMode('gradients')" @open-state="switchMode('state')" @latest="pinned=null" />
  <template v-else>
  <div class="cg-summary" :data-basis="report.basis">
    <div class="cg-index" :data-index="point.index ?? 'missing'">
      <strong>{{ level(point.index) }}</strong>
      <div><b>{{ label }}</b><small>{{ t(adjusted?'grid.afterlabel':'grid.rawonly') }}</small></div>
    </div>
    <div class="cg-sum">
      <div><small>{{ t('grid.raw') }}</small><b class="cg-raw-text">{{ volts(point.mean) }}</b></div>
      <template v-if="adjusted">
        <div><small>{{ t('grid.fx') }}</small><b data-delta>{{ delta }}</b></div>
        <span>≈</span>
        <div><small>{{ t('grid.corrected') }}</small><b class="cg-clean-text">{{ volts(point.corrected) }}</b></div>
      </template>
    </div>
    <div class="cg-equation" v-if="adjusted">
      <b>U₀ = Ø U + k × Pₙₑₜ</b>
      <span>k = {{ decimal(cal.slope ?? 0,4) }} V/kW</span>
      <span data-voltage-pv>{{ t('grid.pv') }} {{ point.pv_kw==null?'—':decimal(point.pv_kw,3)+' kW' }} · {{ t('grid.gNet') }}</span>
      <span>{{ t(point.power==null || !point.power?'grid.power':point.power>0?'grid.griduse':'grid.feedback') }} {{ power }}</span>
    </div>
    <small v-else>{{ t('grid.cal.'+cal.status) }}</small>
  </div>
  <small v-if="!freq && adjusted">{{ t('grid.gFoot') }}</small>
  <p v-if="report.basis==='none'">{{ t('grid.noref') }}</p>
  <div class="cg-row cg-tools" v-if="!freq">
    <div class="ck-switch">
      <button type="button" data-local-band :aria-pressed="!enView" @click="showBand=false">{{ t('grid.vLocal') }}</button>
      <button type="button" data-en-band :aria-pressed="enView" @click="showBand=true">{{ t('grid.near') }}</button>
    </div>
    <div v-if="enView" class="cg-legend">
      <span v-for="(row,i) in channels" :key="i" :class="'cs-v-phase'+i">L{{ i+1 }} · {{ volts(row[cursor]??null) }}</span>
    </div>
    <div v-else class="cg-legend">
      <span :class="adjusted?'cg-faint':'cg-measured'">{{ t('grid.raw') }}</span>
      <span v-if="adjusted" class="cg-adjusted">{{ t('grid.corrected') }}</span>
      <span v-if="showsGap" class="cg-gapkey">{{ t('grid.gapshort') }}</span>
    </div>
    <small v-if="enView">{{ t('grid.vReference') }}</small>
    <small v-else-if="limits.length">{{ t('grid.normal') }} · {{ decimal(limits[1]!,2) }} – {{ decimal(limits[2]!,2) }} V</small>
  </div>
  <div v-else class="cg-row cg-tools">
    <strong>{{ hz(point.frequency) }}</strong><small>{{ t('grid.fnote') }}</small>
  </div>
  <p v-if="freq && !modeValid" role="status" data-frequency-gap>{{ t('grid.freqgap') }}</p>
  <p v-if="!freq && !valid" role="status">{{ t('grid.nodata') }}</p>
  <div v-if="modeValid" class="cg-frame" :class="{ 'cg-voltage-only':!canRank, 'cs-v-chart':!freq, 'cs-v-labelled':bounds.length }">
    <div class="cg-axis" aria-hidden="true">
      <span v-for="v in guides" :key="v" data-voltage-scale :style="{top:y(v)/(canRank?2.9:1.96)+'%'}">{{ decimal(v,freq?2:1) }} {{ freq?'Hz':'V' }}</span>
      <template v-if="canRank">
        <span v-for="n in [2,0,-2]" :key="n" :style="{top:(245-n*18)/2.9+'%'}">{{ level(n) }}</span>
      </template>
    </div>
    <div class="cg-plot" role="slider" tabindex="0" :aria-label="t('grid.chart')" :aria-valuemin="0"
      :aria-valuemax="last" :aria-valuenow="cursor"
      :aria-valuetext="freq ? stamp+', '+hz(point.frequency) : enView ? stamp+', '+channels.map((row,j)=>'L'+(j+1)+' '+volts(row[cursor]??null)).join(', ') : aria"
      @keydown="move" @pointerdown="seek" @pointermove="e=>{ if(e.buttons) seek(e) }">
      <svg :viewBox="canRank?'0 0 1000 290':'0 0 1000 196'" preserveAspectRatio="none" aria-hidden="true">
        <rect v-if="enView" x="0" :y="y(253)" width="1000" :height="y(207)-y(253)" class="cg-zone"/>
        <rect v-else-if="limits.length" x="0" :y="y(limits[2]!)" width="1000" :height="y(limits[1]!)-y(limits[2]!)" class="cg-zone"/>
        <path v-for="v in guides" :key="v" :d="'M0 '+y(v)+'H1000'" class="cg-guide"/>
        <path v-for="d in ticks.length-2" :key="'x'+d" :d="'M'+1000*d/(ticks.length-1)+' 12V184'" class="cg-guide"/>
        <path v-for="b in bounds" :key="'limit'+b.i" :d="'M0 '+y(b.v)+'H1000'" class="cs-v-line"
          :data-index-bound="enView?undefined:b.tag" :data-en-bound="enView?b.v:undefined"/>
        <path v-if="showsGap" :d="gapLine" class="cg-break"/>
        <path v-if="freq" :d="hzLine" class="cg-curve cg-frequency"/>
        <template v-else-if="enView">
          <path v-for="(d,i) in channelLines" :key="i" :d="d" class="cg-curve cs-v-phase" :class="'cs-v-phase'+i"/>
        </template>
        <template v-else>
          <path :d="rawLine" class="cg-curve" :class="{ 'cg-faint': adjusted }"/>
          <path v-if="adjusted" :d="correctedLine" class="cg-curve cg-adjusted"/>
        </template>
        <g v-if="canRank">
          <path d="M0 209H1000M0 245H1000M0 281H1000" class="cg-guide"/>
          <path v-for="(d,kind) in bars" :key="kind" :d="d" :class="'cg-'+kind"/>
        </g>
        <path :d="'M'+focusX+' 4V'+(canRank?284:193)" class="cg-cursor"/>
      </svg>
      <template v-if="enView">
        <template v-for="(row,i) in channels" :key="i">
          <i v-if="row[cursor]!=null" class="cg-pin cs-v-dot" :class="'cs-v-phase'+i"
            :style="{left:focusX/10+'%',top:y(row[cursor]!)/1.96+'%'}"/>
        </template>
      </template>
      <i v-else-if="selectedV!=null" class="cg-pin" :style="{left:focusX/10+'%',top:y(selectedV)/(canRank?2.9:1.96)+'%'}" />
      <div class="cg-times" aria-hidden="true"><span v-for="(tick,i) in ticks" :key="i"
        :style="{left:100*i/(ticks.length-1)+'%'}">{{ tick }}</span></div>
    </div>
    <div v-if="bounds.length" class="cs-v-boundaries">
      <svg :viewBox="canRank?'0 0 16 290':'0 0 16 196'" preserveAspectRatio="none" aria-hidden="true">
        <path v-for="b in bounds" :key="b.i" :d="'M0 '+y(b.v)+'L12 '+b.position+'h4'" class="cs-v-line"
          :data-side="enView?'en':b.i<2?'low':'high'"/>
      </svg>
      <span v-for="b in bounds" :key="b.i" :style="{top:b.position/(canRank?2.9:1.96)+'%'}"
        :data-side="enView?'en':b.i<2?'low':'high'"><b v-if="b.tag">{{ b.tag }}</b>{{ volts(b.v) }}</span>
    </div>
  </div>
  <div class="cg-row cg-tools" v-if="!freq && !enView && valid">
    <div class="cg-legend" v-if="canRank"><b>{{ t('grid.step') }}</b>
      <span class="cg-decrease">− {{ t('grid.low') }}</span><span class="cg-increase">+ {{ t('grid.high') }}</span>
    </div>
    <div class="cg-jumps">
      <button type="button" data-min v-if="low>=0" @click="choose(low)">{{ t('grid.min') }} · {{ volts(samples[low]??null) }}</button>
      <button type="button" data-max v-if="high>=0" @click="choose(high)">{{ t('grid.max') }} · {{ volts(samples[high]??null) }}</button>
      <button type="button" data-peak v-if="peak>=0" @click="choose(peak)">{{ t('grid.peak') }}</button>
    </div>
  </div>
  <small v-if="freq">{{ t('grid.sample') }}</small>
  <GridQuality :report="report" :point="point" />
  </template>
  <GridTrace v-if="mode!=='gradients'" :report="report" :point="point" :stamp="stamp" :level="level(point.index)" />
  <GridContext v-if="detail" :report="report" :point="point" />
</template>
