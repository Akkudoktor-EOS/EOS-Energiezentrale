<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useHost, useSnapshot } from '@/composables/useHost'
import type { GridHistory } from '@/types/gridObservation'
import { correlation, difference, filters, selectBins, seriesForWeek, type Filter, type Value } from './gridWeek'

import { createFormat } from '@/utils/format'
import { useGridSteps, type Section } from './useGridSteps'
import { hasMinuteSource } from './gridMinute'
import { fineData, type ChartData } from './gridWeekPlot'
import GridBalance from './GridBalance.vue'
import GridTaps from './GridTaps.vue'
import GridIndexCheck from './GridIndexCheck.vue'
import GridMinuteEvent from './GridMinuteEvent.vue'
import GridPatterns from './GridPatterns.vue'
import GridTrend from './GridTrend.vue'
import GridStepDetail from './GridStepDetail.vue'

const props = defineProps<{ report: GridHistory; section:Section; cursor: number; stamp: string }>()
const emit = defineEmits<{ select: [index: number]; openEvents:[]; openState:[]; latest:[] }>()
const host=useHost()
const snapshot=useSnapshot()
const dateFmt=createFormat(host,()=>snapshot.value.zone)
const { decimal, t }=host
const data = computed(() => seriesForWeek(props.report.history, props.report.basis==='corrected'))
const n = computed(() => props.report.history.length)
const format = (v: Value | undefined, places=2, sign=false) => v==null ? '—' :
  (sign && v>0 ? '+' : '') + decimal(v,places).replace(/^-/, '−')
const signed = (v: Value | undefined) => format(v,0,true)
const selected = ref<Filter>('all')
const threePhases=computed(()=>props.report.voltages.length===3)
const multiplePhases=computed(()=>props.report.voltages.length>=2)
const canReadMinutes=computed(()=>hasMinuteSource(props.report))
const bins = computed(() => filters.filter(key=>key!=='spread'||multiplePhases.value)
  .map(key=>({key,...selectBins(data.value,key)})))
const active = computed(() => bins.value.find(b=>b.key===selected.value)??bins.value[0]!)
const hit = computed(() => active.value.ids.indexOf(props.cursor))
function stepHit(forward: boolean) {
  const ids = active.value.ids
  if (!ids.length) return
  const i = forward ? ids.find(i=>i>props.cursor) : [...ids].reverse().find(i=>i<props.cursor)
  emit('select',i ?? (forward ? ids[0]! : ids.at(-1)!))
}
function apply(key: Filter) {
  selected.value=key
  if (hit.value<0) stepHit(true)
}
watch(bins,()=>{ if (active.value.key!==selected.value || !active.value.ids.length) selected.value='all' })
const cut = computed(() => {
  const {key,cut} = active.value
  if (cut==null) return ''
  const unit = key==='sun' ? ' kW' : ['jump','spread'].includes(key) ? ' V' : ' ct/kWh'
  return (key==='cheap'?'≤ ':'≥ ')+format(cut,3)+unit
})
const stats = ['raw','clean','index','power','spread'] as const
const compare = ['price','pv'] as const
const labels = { raw:'raw',clean:'corrected',index:'step',power:'power',price:'price',pv:'pv',spread:'spread',dv:'gDelta',phases:'gPhases' }
const diff = ref(false)
const ranks = ref(false)
const subset = ref(false)
const matrix = computed(() => {
  const s=data.value
  const col=(key:typeof stats[number] | typeof compare[number])=>{
    const v=diff.value ? difference(s[key],s.times) : s[key]
    return subset.value && selected.value!=='all' ? active.value.ids.map(i=>v[i]!) : v
  }
  return stats.filter(name=>name!=='spread'||multiplePhases.value)
    .map(name=>({name, cells:compare.map(key=>({ key,...correlation(col(name),col(key),ranks.value) }))}))
})
const hours=ref(168)
const ratePhases=ref(false)
const main=computed(()=>props.section==='state')
const gradients=computed(()=>props.section==='gradients')
const taps=ref(false)
const compareSteps=ref(false)
watch([gradients,canReadMinutes],()=>{if(!gradients.value||!canReadMinutes.value)taps.value=false})
const science=ref<'corr'|'patterns'>('corr')
const {voltage,watts,source,result,events,kept,pos,step,match,entry,pick,next,inspectHere,latest}=useGridSteps(props,i=>emit('select',i))
const time=(ms:number)=>dateFmt.date(ms,{day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit',timeZoneName:'short'})
const atTime=computed(()=>time(data.value.times[props.cursor]!+pos.value%3*300000))
const chart=computed<ChartData>(()=>props.section!=='analysis'? fineData(props.report,data.value,source.value)
  :{...data.value, dv:[],dp:[],rates:[]})
const marks=computed(()=>main.value?events.value.map(e=>e.i):selected.value==='all'?[]:active.value.ids)
function openTaps(){
  taps.value=true
  inspectHere()
  emit('openEvents')
}
function locateTap(i:number){
  pick(i)
  emit('openState')
}
function inspect(){
  inspectHere()
  emit('openEvents')
}
function reset(){
  latest()
  emit('latest')
}
</script>

<template>
  <div data-week class="cw-week gn-dashboard" :data-gradients="gradients?true:undefined">
    <template v-if="main">
      <div class="cg-row gn-summary">
        <div class="gt-index">
          <div>{{ t('grid.tLevel') }} · {{ t(report.basis==='corrected'?'grid.corrected':'grid.raw') }} · 15 min
            <b :data-index="chart.index[pos]??'missing'">{{ signed(chart.index[pos]) }}</b>
          </div>
          <div class="gt-rank" aria-hidden="true">
            <span v-for="i in [-2,-1,0,1,2]" :key="i" :class="i>0?'gt-up':i<0?'gt-down':''" :data-active="i===chart.index[pos]">{{ signed(i) }}</span>
          </div>
          <small>{{ t(chart.index[pos]==null?'grid.missing':chart.index[pos]!>0?'grid.increase':chart.index[pos]!<0?'grid.decrease':'grid.typical') }}</small>
        </div>
        <div v-if="threePhases" class="cg-jumps">
          <button type="button" :disabled="!events.length" :aria-label="t('grid.backhit')" @click="next(false)">‹</button>
          <button type="button" :disabled="!events.length" @click="emit('openEvents')">{{ events.length }} {{ t('grid.found') }} · 5 min ↗</button>
          <button type="button" :disabled="!events.length" :aria-label="t('grid.nexthit')" @click="next(true)">›</button>
          <button v-if="canReadMinutes" type="button" data-open-taps @click="openTaps">{{ t('grid.tButton') }} ↗</button>
        </div>
      </div>
      <GridTrend v-model:hours="hours" v-model:rate-phases="ratePhases"
        :chart="chart" :report="report" :fine="true" :pos="pos" :marks="marks" :voltage="voltage" :watts="watts"
        :when="atTime" @pick="pick" @latest="reset" @inspect="inspect"/>
    </template>
    <template v-else-if="gradients">
      <div v-if="canReadMinutes" class="ck-switch gn-science gt-views">
        <button type="button" data-view="steps" :aria-pressed="!taps" @click="taps=false">{{ t('grid.tSteps') }}</button>
        <button type="button" data-view="taps" :aria-pressed="taps" @click="taps=true">{{ t('grid.tButton') }}</button>
      </div>
      <small v-else-if="threePhases" class="cg-row"><b>Home Assistant · 5 min</b>{{ t('grid.tMeter') }}</small>
      <div v-if="!threePhases" data-gradient-missing>{{ t('grid.gNo') }}</div>
      <GridTaps v-else-if="canReadMinutes && taps" :report="report" @locate="locateTap"/>
      <template v-else>
      <div class="cg-row">
        <b>{{ t('grid.gTitle') }}</b>
        <div class="gl-choice"><small>|ΔŪ| ≥</small>
          <div class="ck-switch"><button v-for="v in [1.5,2,2.5]" :key="v" :data-volts="v" :aria-pressed="voltage===v" type="button" @click="voltage=v">{{ format(v,1) }} V</button></div>
          <small>|ΔP| ≤</small>
          <div class="ck-switch"><button v-for="w in [100,200,500]" :key="w" :data-watts="w" :aria-pressed="watts===w" type="button" @click="watts=w">{{ w }} W</button></div>
        </div>
      </div>
      <small>{{ t('grid.gInfo') }} {{ t('grid.gIso') }}</small>
      <div v-if="!result.pairs" data-gradient-missing>{{ t('grid.gNo') }}</div>
      <div v-else class="gl-funnel">
        <span>{{ t('grid.gPair') }} <b>{{ result.pairs }} / {{ n*3-1 }}</b></span>
        <span>{{ t('grid.gLimit') }} <b>{{ result.common }}</b></span>
        <span data-event-count><b>{{ events.length }}</b> {{ t('grid.found') }}</span>
        <span><b>{{ kept }}</b> {{ t('grid.gKeep') }}</span>
      </div>
      <div v-if="result.pairs" class="cg-row cg-timebar">
        <div class="cg-jumps">
          <button type="button" data-event="prev" :disabled="!events.length" :aria-label="t('grid.backhit')" @click="next(false)">‹</button>
          <time>{{ atTime }}</time>
          <button type="button" data-event="next" :disabled="!events.length" :aria-label="t('grid.nexthit')" @click="next(true)">›</button>
          <b v-if="entry" :class="entry.dv>0?'cw-plus':'cw-minus'">{{ entry.dv>0?'↑':'↓' }} {{ format(entry.dv,2,true) }} V · {{ format(entry.dp,1,true) }} W</b>
          <small>{{ entry?(match+1)+' / '+events.length:t('grid.gNoEvent') }}</small>
        </div>
        <div class="cg-jumps">
          <button type="button" data-widest :disabled="source.widest<0" @click="pick(source.widest)">{{ t('grid.gWide') }}</button>
          <button type="button" :disabled="!events.length" @click="pick(events.at(-1)!.i)">{{ t('grid.gLast') }}</button>
        </div>
      </div>
      <small v-if="result.pairs && !events.length">{{ t('grid.gEmpty') }}</small>

      <div v-if="result.pairs" class="gt-panel" data-five-check>
        <div class="cg-row">
          <button type="button" class="gn-link" data-compare-steps :aria-expanded="compareSteps"
            @click="compareSteps=!compareSteps">{{ t('grid.tTest') }} · Home Assistant · 5 min {{ compareSteps?'▴':'▾' }}</button>
        </div>
        <GridIndexCheck v-if="compareSteps" :report="report" :coarse="{events,steps:source.steps}"/>
      </div>
      <label v-if="events.length" class="gn-select">
        {{ t('grid.chooseEvent') }}
        <select data-event-list :value="entry?.i??''" @change="pick(Number(($event.target as HTMLSelectElement).value))">
          <option value="" disabled>{{ t('grid.gNoEvent') }}</option>
          <option v-for="e in [...events].reverse()" :key="e.i" :value="e.i">{{ time(e.b.time) }} · {{ format(e.dv,2,true) }} V · {{ format(e.dp,0,true) }} W</option>
        </select>
      </label>
      <GridMinuteEvent v-if="step" :report="report" :source="source" :step="step" :voltage="voltage" :watts="watts"/>
      <small v-else-if="result.pairs">{{ t('grid.gGap') }}</small>
      <details v-if="source.samples[pos]" class="cg-details">
        <summary>{{ t('grid.checkFive') }}</summary>
        <GridBalance :raw="chart.raw[pos]" :clean="chart.clean[pos]" :power="chart.power[pos]" :pv="chart.pv[pos]"
          :slope="report.calibration.slope" :fine="true"/>
        <GridStepDetail v-if="step" :step="step" :source="source" :status="entry?.status" @pick="pick"/>
        <small>{{ t('grid.gGuide') }} {{ t('grid.gFine') }}</small>
      </details>
      <details class="cg-details"><summary>{{ t('grid.gOpen') }}</summary>
        <p>{{ t('grid.gCalc') }}</p>
        <p>ΔUᵢ = Uᵢ(t) − Uᵢ(t − 5 min) · ΔŪ = (ΔU₁ + ΔU₂ + ΔU₃) / 3</p>
        <p>|ΔŪ| ≥ {{ format(voltage,1) }} V · sign(ΔŪ) × ΔUᵢ ≥ 1 V · |ΔPₙₑₜ| ≤ {{ watts }} W</p>
        <p>{{ t('grid.gMed') }}</p>
        <p>{{ t('grid.gCalcShort') }} {{ t('grid.gPlan') }} {{ t('grid.gCaution') }}</p>
        <p>{{ t('grid.gFoot') }}</p>
      </details>
      </template>
    </template>
    <template v-else>
      <div class="ck-switch gn-science">
        <button type="button" data-science="corr" :aria-pressed="science==='corr'" @click="science='corr'">{{ t('grid.compareWeek') }}</button>
        <button type="button" data-science="patterns" :aria-pressed="science==='patterns'" @click="science='patterns'">Fourier<template v-if="threePhases"> · PCA</template></button>
      </div>
      <template v-if="science==='corr'">
        <div class="cg-jumps cw-filters" role="group" :aria-label="t('grid.selection')">
          <button v-for="b in bins" :key="b.key" type="button" :data-filter="b.key" :disabled="!b.ids.length"
            :aria-pressed="selected===b.key" @click="apply(b.key)">{{ t('grid.'+b.key) }}</button>
        </div>
        <div class="cg-row cw-matches">
          <div class="cg-jumps">
            <b data-total>{{ active.ids.length }} {{ t('grid.found') }}</b>
            <span v-if="cut">{{ cut }}</span>
            <template v-if="selected!=='all'">
              <button type="button" data-hit="prev" :aria-label="t('grid.backhit')" @click="stepHit(false)">‹</button>
              <span>{{ hit<0?t('grid.nomatch'):(hit+1)+' / '+active.ids.length }}</span>
              <button type="button" data-hit="next" :aria-label="t('grid.nexthit')" @click="stepHit(true)">›</button>
            </template>
          </div>
          <div class="cw-counts" :aria-label="t('grid.hits')">
            <span>{{ t('grid.step') }}</span>
            <span v-for="(v,j) in active.totals" :key="j" :class="j>2?'cw-plus':j<2?'cw-minus':''">{{ signed(j-2) }} <b>× {{ v }}</b></span>
            <span v-if="active.missing">— × {{ active.missing }}</span>
          </div>
        </div>
        <div class="cw-values">
          <span>ΔU₀ / 15 min <b>{{ format(data.jump[cursor],2,true) }} V</b></span>
          <span>{{ t('grid.sign') }}</span>
        </div>
        <div class="cg-row cw-heading">
          <b>{{ t('grid.corr') }}</b>
          <div v-if="selected!=='all'" class="ck-switch">
            <button type="button" :aria-pressed="!subset" @click="subset=false">{{ t('grid.week') }}</button>
            <button type="button" :aria-pressed="subset" @click="subset=true">{{ t('grid.selection') }}</button>
          </div>
          <small v-else>{{ t('grid.week') }}</small>
          <div class="ck-switch">
            <button type="button" :aria-pressed="!diff" @click="diff=false">{{ t('grid.values') }}</button>
            <button type="button" data-differences :aria-pressed="diff" @click="diff=true">{{ t('grid.changes') }}</button>
          </div>
          <div class="ck-switch">
            <button type="button" :aria-pressed="!ranks" @click="ranks=false">Pearson</button>
            <button type="button" :aria-pressed="ranks" @click="ranks=true">Spearman</button>
          </div>
        </div>
        <table class="cw-table">
          <thead><tr><th>{{ diff?'Δ ':'' }}{{ ranks?'ρ':'r' }}</th>
            <th v-for="key in compare" :key="key">{{ t('grid.'+key) }}</th>
          </tr></thead>
          <tbody><tr v-for="row in matrix" :key="row.name" :data-series="row.name">
            <th scope="row">{{ t('grid.'+labels[row.name]) }}</th>
            <td v-for="c in row.cells" :key="c.key" :data-corr="row.name+'-'+c.key">
              <div class="cw-cell">
                <div class="cw-bar" aria-hidden="true"><i v-if="c.value!=null" :class="c.value<0?'cw-minus':'cw-plus'"
                  :style="{left:50+50*Math.min(0,c.value)+'%',width:Math.abs(c.value)*50+'%'}"></i></div>
                <b>{{ format(c.value,3,true) }}</b><small>n={{ c.n }}</small>
              </div>
            </td>
          </tr></tbody>
        </table>
        <small>{{ t('grid.sense') }}</small>
        <details class="cg-details">
          <summary>{{ t('grid.howweek') }}</summary>
          <p v-if="multiplePhases"><template v-if="threePhases">{{ t('grid.gCalcShort') }} </template>{{ t('grid.gPlan') }} {{ t('grid.gCaution') }}</p>
          <p>{{ t('grid.cuts') }}</p>
          <p>ΔU₀ = U₀(t) − U₀(t − 15 min)<template v-if="multiplePhases"> · {{ t('grid.spread') }} = max(Ūᵢ) − min(Ūᵢ)</template></p>
          <p>r = Σ[(x − x̄)(y − ȳ)] / √(Σ(x − x̄)² · Σ(y − ȳ)²) · ρ = r(rank x, rank y)</p>
          <p>{{ t('grid.stats') }} {{ t('grid.pair') }} {{ t('grid.bias') }}</p>
          <p>{{ t('grid.price') }} · {{ report.price_entity || '—' }} · {{ t('grid.pdetail') }}<br>
            {{ t('grid.pv') }} · {{ report.pv_entity || '—' }} · {{ t('grid.pvdetail') }}</p>
        </details>
        <div class="cg-row"><time>{{ stamp }}</time><div class="cg-jumps"><button type="button" @click="reset">{{ t('grid.latest') }}</button></div></div>
        <GridTrend :chart="chart" :report="report" :fine="false" :pos="pos" :marks="marks" :voltage="voltage" :watts="watts"
          :when="stamp" @pick="pick"/>
      </template>
      <div v-else data-patterns-panel><GridPatterns :report="report"/></div>
    </template>
  </div>
</template>
