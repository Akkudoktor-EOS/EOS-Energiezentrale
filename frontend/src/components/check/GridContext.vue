<script setup lang="ts">
import { computed, ref } from 'vue'
import { useHost } from '@/composables/useHost'
import type { GridHistory, GridPoint } from '@/types/gridObservation'
import { examples } from './gridExamples'

const props = defineProps<{ report: GridHistory; point: GridPoint }>()
const { t, decimal } = useHost()
const scenarios = ['distributed', 'remote', 'raised'] as const
const scenario = ref<typeof scenarios[number]>('distributed')
const bands = [-2, -1, 0, 1, 2]
const level = (n: number) => n > 0 ? '+' + n : String(n).replace('-', '−')
const selected = computed(() => props.report.basis === 'corrected' ? props.point.index : null)
const rows = computed(() => examples[scenario.value])
const current = computed(() => rows.value.find(r => r.index === selected.value))
const context = computed(() => {
  if (props.point.index === null) return props.report.basis === 'none' ? 'grid.missing' : 'grid.gap'
  if (selected.value === null) return 'grid.raw_notice'
  return ['grid.weak', 'grid.outer', 'grid.edge'][Math.abs(selected.value)]!
})
const percent = (n: number, total: number) => decimal(n * 100 / total, 1) + ' %'
const position = (v: number) => (v / 4) + '%'
</script>
<template>
  <section class="cg-context" data-context>
    <div class="cg-row"><strong>{{ t('grid.observed') }}</strong>
      <span>{{ t('grid.rankLabel') }} {{ point.index === null ? '—' : level(point.index) }}</span>
    </div>
    <div class="cg-scale" :aria-label="t('grid.rank')" role="group">
      <span v-for="band in bands" :key="band" :data-band="band"
        :aria-current="point.index === band ? 'true' : undefined">{{ level(band) }}</span>
    </div>
    <div class="cg-row cg-ends"><span>{{ t('grid.low') }}</span><span>{{ t('grid.typical') }}</span><span>{{ t('grid.high') }}</span></div>
    <p>{{ t(context) }}</p>
    <details class="cg-details cg-model">
      <summary>{{ t('grid.transformer') }} · 250 kVA</summary>
      <div class="cg-row">
        <b class="cg-model-tag">{{ t('grid.sim') }}</b>
        <div class="ck-switch cg-scenarios" role="group" :aria-label="t('grid.scenario')">
          <button v-for="name in scenarios" :key="name" type="button" :data-scenario="name"
            :aria-pressed="scenario === name" @click="scenario = name">{{ t('grid.' + name) }}</button>
        </div>
      </div>
      <p>{{ t(current ? 'grid.simNote' : 'grid.simRaw') }}</p>
      <div class="cg-model-row cg-model-head"><span>{{ t('grid.rankLabel') }}</span>
        <span>{{ t('grid.apparent') }} · kVA</span><span>{{ t('grid.median') }}</span><span>{{ t('grid.nominal') }}</span></div>
      <div v-for="row in rows" :key="row.index" class="cg-model-row" :data-model="row.index"
        :aria-current="row.index === selected ? 'true' : undefined">
        <b>{{ level(row.index) }}</b>
        <div class="cg-range" role="img" :aria-label="t('grid.midrange') + ' · ' + decimal(row.lo, 1) + ' – ' + decimal(row.hi, 1) + ' kVA'">
          <i :style="{left:position(row.lo), width:position(row.hi - row.lo)}" />
          <span :style="{left:position(row.median)}" />
        </div>
        <span>{{ decimal(row.median, 1) }}</span><b>{{ percent(row.over, row.n) }}</b>
      </div>
      <div class="cg-model-row cg-model-axis" aria-hidden="true"><span></span>
        <div><span>0</span><span>250</span><span>400</span></div>
      </div>
      <p>{{ t('grid.range') }}</p>
      <div v-if="current" class="cg-split" data-model-detail>
        <strong>{{ t('grid.rankLabel') }} {{ level(current.index) }} · {{ current.over }} {{ t('grid.count') }} {{ decimal(current.n, 0) }} {{ t('grid.above') }}</strong>
        <div class="cg-meter" aria-hidden="true"><span :style="{width: 100 * current.over / current.n + '%'}" /></div>
        <div class="cg-row"><span>{{ t('grid.import') }} {{ current.buy }} · {{ t('grid.export') }} {{ current.over - current.buy }}</span>
          <span>{{ decimal(current.n - current.over, 0) }} {{ t('grid.under') }}</span></div>
        <span>{{ t('grid.midrange') }} · {{ decimal(current.lo, 1) }} – {{ decimal(current.hi, 1) }} kVA</span>
      </div>
      <p>{{ t('grid.extremes') }}</p>
      <p class="cg-model-foot">{{ t('grid.conditions') }}</p>
      <details class="cg-details">
        <summary>{{ t('grid.riddle') }}</summary>
        <p>{{ t('grid.exampleModel') }}</p>
        <div v-for="(v, i) of [101.2, 272.5]" :key="v" class="cg-pair">
          <b>{{ i ? 'B' : 'A' }} · 227 V</b>
          <div class="cg-range"><i :style="{left:0, width:position(v)}" /></div>
          <span>{{ decimal(v, 1) }} kVA</span>
        </div>
      </details>
    </details>
  </section>
</template>
