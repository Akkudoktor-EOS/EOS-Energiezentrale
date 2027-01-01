<script setup lang="ts">
import { computed, ref } from 'vue'
import { useHost, useSnapshot } from '@/composables/useHost'
import type { GridHistory } from '@/types/gridObservation'
import { createFormat } from '@/utils/format'
import { seriesForWeek } from './gridWeek'
import { phaseComparison, spectrum } from './gridPatterns'

const props = defineProps<{ report: GridHistory }>()
const host = useHost()
const snapshot = useSnapshot()
const { t, decimal } = host
const format = createFormat(host, () => snapshot.value.zone)
const stamp = (time:number) => format.date(time,{day:'numeric', month:'short',hour:'2-digit', minute:'2-digit'})
const percent = (v:number) => decimal(v*100,1)+' %'
const width = (fraction:number) => ({ width:Math.max(0,Math.min(1,fraction))*100+'%' })

const data = computed(() => seriesForWeek(props.report.history, props.report.calibration.status === 'ready'))
const keys = ['raw','clean','power','pv','price'] as const
const labels = { raw:'pMeasured', clean:'pCorrected', power:'power', pv:'pv', price:'price' }
const units = { raw:'V', clean:'V', power:'kW', pv:'kW', price:'ct/kWh' }
const selected = ref<typeof keys[number]>('clean')
const rows = computed(() => keys.map(key => ({ key, result:spectrum(data.value[key],data.value.times) })))
const current = computed(() => rows.value.find(r => r.result && r.key===selected.value) ?? rows.value.find(r=>r.result))

// Period in hours on a log axis. Each stem is a single Fourier bin, not a smoothed curve.
const plot = computed(() => {
  const s = current.value?.result
  if (!s) return null
  const hours = s.n/4
  const x = (period:number) => 100*Math.log(2*period)/Math.log(2*hours)
  const max = Math.max(.05,Math.ceil(s.peak*20)/20)
  let path = ''
  for (let k=1; k<s.bins.length; k++) {
    path += 'M'+x(hours/k).toFixed(3)+' 100v-'+(100*s.bins[k]!/max).toFixed(3)
  }
  return { path, max, ticks:[.5,2,8,24,hours].map(h=>({h,x:x(h)})),
    peakX:x(s.period), peakY:100*(1-s.peak/max) }
})

const pca = computed(() => phaseComparison(data.value))
const comparison = computed(() => {
  const p = pca.value
  return p ? [
    { label:'pMeasured', value:p.raw },
    { label:'pCorrected', value:p.clean },
    { label:'pTest', value:p.test },
  ] : []
})
const advantage = computed(() => {
  const test = pca.value?.test
  if (!test) return ''
  const delta = Math.round((test.pc-test.common)*10000)/100
  return (delta>0 ? '+' : '')+decimal(delta,2).replace(/^-/,'−')
})
</script>

<template>
  <div class="gp-layout" data-patterns>
    <section class="gp-section">
      <strong class="gp-title">{{ t('grid.pFourier') }}</strong>
      <small>{{ t('grid.pBandHint') }}</small>
      <table class="gp-bars" :aria-label="t('grid.pFourier')">
        <thead><tr>
          <th scope="col">{{ t('grid.pSeries') }}</th>
          <th v-for="h in [24,12,8]" :key="h" scope="col">{{ h }} h</th>
        </tr></thead>
        <tbody>
          <tr v-for="r in rows" :key="r.key" :data-spectrum="r.key" :class="{ 'gp-on':current?.key===r.key }">
            <th scope="row">
              <button type="button" class="gp-pick" :disabled="!r.result" :aria-pressed="current?.key===r.key"
                @click="selected=r.key">
                {{ t('grid.'+labels[r.key]) }} <small>{{ units[r.key] }}<template v-if="r.result && r.result.n!==672"> · {{ r.result.n }}/672</template></small>
              </button>
            </th>
            <template v-if="r.result">
              <td v-for="(fraction,i) in r.result.bands" :key="i">
                {{ percent(fraction) }}
                <span class="gp-track" aria-hidden="true"><i :style="width(fraction)" /></span>
              </td>
            </template>
            <td v-else colspan="3" class="gp-gap">{{ t('grid.pGap') }}</td>
          </tr>
        </tbody>
      </table>
      <div v-if="current?.result && plot" class="gp-figure" aria-live="polite">
        <div class="gp-caption">
          <b>{{ t('grid.'+labels[current.key]) }}</b>
          <span>{{ t('grid.pPeak') }} <b>{{ decimal(current.result.period,2) }} h</b> · {{ percent(current.result.peak) }}</span>
        </div>
        <div class="gp-plot" aria-hidden="true">
          <span class="gp-max">{{ percent(plot.max) }}</span>
          <span class="gp-zero">0 %</span>
          <svg viewBox="0 0 100 100" preserveAspectRatio="none">
            <line v-for="tick in plot.ticks" :key="tick.h" :x1="tick.x" :x2="tick.x" y1="0" y2="100" />
            <path :d="plot.path" />
            <line class="gp-mark" :x1="plot.peakX" :x2="plot.peakX" :y1="plot.peakY" y2="100" />
          </svg>
          <span v-for="tick in plot.ticks" :key="tick.h" class="gp-tick" :style="{left:tick.x+'%'}">{{ decimal(tick.h,1) }} h</span>
        </div>
        <small>{{ stamp(current.result.start) }} – {{ stamp(current.result.end) }} · {{ current.result.n }} × 15 min</small>
      </div>
      <details class="gp-details">
        <summary>{{ t('grid.pHowSpectrum') }}</summary>
        <p>{{ t('grid.pWindows') }}</p>
        <p>{{ t('grid.pEquation') }}</p>
        <p>{{ t('grid.pCaution') }}</p>
      </details>
    </section>
    <section v-if="report.voltages.length===3" class="gp-section">
      <strong class="gp-title">{{ t('grid.pPca') }}</strong>
      <small>{{ t('grid.pPhaseHint') }}</small>
      <template v-if="pca">
        <table class="gp-bars gp-phases" :aria-label="t('grid.pPca')">
          <thead><tr>
            <th scope="col">{{ t('grid.pSeries') }}</th>
            <th scope="col">{{ t('grid.pMean') }}</th>
            <th scope="col">PCA</th>
          </tr></thead>
          <tbody><tr v-for="row in comparison" :key="row.label" :data-projection="row.label">
            <th scope="row">{{ t('grid.'+row.label) }}</th>
            <td v-for="method in (['common','pc'] as const)" :key="method">
              <template v-if="row.value">
                {{ percent(row.value[method]) }}
                <span class="gp-track" aria-hidden="true"><i :style="width(row.value[method])" /></span>
              </template>
              <template v-else>—</template>
            </td>
          </tr></tbody>
        </table>
        <small>{{ t('grid.pFit') }} {{ pca.learnN }}/448 · {{ t('grid.pFrom') }} {{ stamp(pca.split) }} · {{ pca.testN }}/224</small>
        <div v-if="pca.test" class="gp-result">
          <b>{{ t('grid.pGain') }} {{ advantage }} {{ t('grid.pPoints') }}</b>
          <span>{{ t('grid.pInterpret') }}</span>
        </div>
        <small v-else>{{ t('grid.pNoAxis') }}</small>
        <p class="gp-meaning">{{ t('grid.pDifferent',{share:percent(1-pca.clean.common)}) }}</p>
      </template>
      <p v-else class="gp-meaning">{{ t('grid.pNoPhases') }}</p>
      <details class="gp-details">
        <summary>{{ t('grid.pHowPca') }}</summary>
        <p>{{ t('grid.pProjection') }}</p>
        <p>{{ t('grid.pTestInfo') }}</p>
        <p>{{ t('grid.pLimit') }}</p>
      </details>
    </section>
  </div>
</template>
