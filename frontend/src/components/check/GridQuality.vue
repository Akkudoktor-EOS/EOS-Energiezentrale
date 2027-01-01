<script setup lang="ts">
import { computed } from 'vue'
import { useHost } from '@/composables/useHost'
import type { GridHistory, GridPoint } from '@/types/gridObservation'

const props = defineProps<{ report: GridHistory; point: GridPoint }>()
const { t, decimal } = useHost()
const approx = computed(() => props.report.voltage_band)
const bands = computed(() => approx.value?.phases ?? [])
const count = computed(() => props.report.history.filter(p => p.frequency != null).length)
const phases = computed(() => props.report.voltages.map((_, i) => {
  const values = props.point.readings?.map(s => s.volts[i] ?? null) ?? []
  return values.length === 3 && values.every(v => v != null) ? values.reduce((a,b) => a+b, 0) / 3 : null
}))
const fmt = (v: number | null | undefined, digits = 1) => v == null ? '—' : decimal(v, digits)
const pct = (v: number, x: number, y: number) => Math.max(0, Math.min(100, 100*(v-x)/(y-x))) + '%'
</script>
<template>
  <section class="cg-quality" data-quality>
    <div class="cg-row"><b>{{ t('grid.near') }}</b><small>{{ t('grid.absolute') }} · 15 min</small></div>
    <div class="cg-gauges">
      <div>
        <div class="cg-qvalues">
          <span v-for="(v,i) in phases" :key="i" :class="{ 'cg-warn': v != null && (v<207 || v>253) }">
            L{{ i+1 }} <b>{{ fmt(v) }} V</b>
          </span>
        </div>
        <div class="cg-track" aria-hidden="true">
          <i v-for="(v,i) in phases" :key="i" v-show="v!=null"
            :style="{left:pct(v ?? 230,207,253), top: (i*4-1)+'px'}" />
        </div>
        <div class="cg-row cg-ruler"><span>207 V</span><b>230 V</b><span>253 V</span></div>
        <small>95 % · 10 min · {{ t('grid.week') }}</small>
      </div>
      <div>
        <div class="cg-row cg-qvalues">
          <span>{{ t('grid.frequency') }}</span>
          <b data-hz :class="{ 'cg-warn': point.frequency!=null && Math.abs(point.frequency-50)>0.5 }">{{ fmt(point.frequency,3) }} Hz</b>
        </div>
        <div class="cg-track" aria-hidden="true">
          <i v-if="point.frequency != null" :style="{left:pct(point.frequency,49.5,50.5),top:'3px'}" />
        </div>
        <div class="cg-row cg-ruler"><span>{{ fmt(49.5) }} Hz</span><b>50 Hz</b><span>{{ fmt(50.5) }} Hz</span></div>
        <small>{{ fmt(99.5) }} % · 10 s · {{ t('grid.yearPeriod') }}</small>
      </div>
    </div>
    <details class="cg-details">
      <summary>{{ t('grid.quality') }} · 5 min → 15 min</summary>
      <p>{{ t('grid.sample') }}</p>
      <b>{{ t('grid.voltage') }} · {{ t('grid.rawband') }}</b>
      <p>{{ t('grid.rms') }}</p>
      <small>{{ t('grid.vapprox') }}</small>
      <div class="cg-phase" v-for="(b,i) in bands" :key="i" :data-phase="i+1">
        <b>L{{i+1}}</b>
        <div><b>{{ fmt(b.min,2) }} – {{ fmt(b.max,2) }} V</b>
          <small>{{ b.count }} / {{ approx?.expected }} {{ t('grid.covered') }}</small></div>
        <div><b>{{ b.count ? fmt(100*b.in_band/b.count,2)+' %' : '—' }} {{ t('grid.band') }}</b>
          <small>{{ b.count ? b.count-b.in_outer : '—' }} {{ t('grid.outside') }}</small></div>
      </div>
      <b>{{ t('grid.frequency') }} · {{ count }}/{{ report.history.length }} × 15 min</b>
      <p>{{ t('grid.freqtext') }}</p>
      <small>{{ t('grid.freqsource') }} · {{ report.frequency_sensors?.join(' · ') || '—' }}</small>
      <p>{{ t('grid.nocert') }}</p>
    </details>
  </section>
</template>
