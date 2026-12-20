<script setup lang="ts">
import { computed, ref } from 'vue'
import GridEditor from '@/components/profiles/GridEditor.vue'
import { useSettingsStore } from '@/stores/settings'
import { axisOf } from '@/utils/forecastGeometry'
import { outdoorColor } from '@/utils/operatingColors'
import { gridProblems, gridRange, type Grid } from '@/utils/profileCurves'
import { EFFICIENCY_GRID_RULES, editGridValues, type GridEdit } from '@/utils/profileDocs'
import { axisUnit, axisUnitText } from '@/utils/profileModel'

const props = defineProps<{
  id: string
  title: string
  grid: Grid | null
  reference: Grid | null
  referenceLabel: string
  capacity: number | null
  known: number | null
  scales: boolean
  measured: boolean
  removable: boolean
}>()
const emit = defineEmits<{ change: [grid: Grid | null]; clearKnown: [] }>()
const { host } = useSettingsStore()
const { t, decimal } = host
const inPower = ref(true)
const unit = computed(() => axisUnit({
  battery: true, last: props.grid?.cols.at(-1) ?? 0, scale_w: inPower.value ? props.capacity : null,
}))
const unitText = computed(() => axisUnitText(unit.value.unit, t))
const xLabel = computed(() => t(unit.value.unit === 'c_rate' ? 'profiles.unit_c_rate' : 'profiles.axis_efficiency_power'))

const chart = computed(() => {
  const grid = props.grid
  const factor = unit.value.factor
  if (!grid || gridProblems(grid, EFFICIENCY_GRID_RULES).length) return null
  const bounds = gridRange(grid)
  const end = grid.cols.at(-1)! * factor
  if (!bounds || !Number.isFinite(end)) return null
  const x = axisOf(0, end > 0 ? Math.max(end, 1e-12) : 1)
  const min = bounds[0] * 100
  const max = bounds[1] * 100
  const y = axisOf(Math.max(0, Math.min(min - 1, max - 5)), Math.min(100, max + 1))
  const px = (value: number) => 3 + (value - x.min) / (x.max - x.min) * 94
  const py = (value: number) => 97 - (value - y.min) / (y.max - y.min) * 94
  const xStep = x.ticks[1]! - x.ticks[0]!
  const digits = Math.max(unit.value.digits, Math.ceil(-Math.log10(xStep)))
  return {
    xTicks: x.ticks.map(value => ({ position: px(value), label: decimal(value, digits) })),
    yTicks: y.ticks.map(value => ({ position: py(value), label: decimal(value, 0) })),
    series: grid.rows.map((temperature, index) => {
      const points = grid.cols.map((rate, col) => ({ x: px(rate * factor), y: py(grid.values[index]![col]! * 100), rate }))
      const left = { x: px(0), y: points[0]!.y }
      const right = { x: px(x.max), y: points.at(-1)!.y }
      return {
        temperature,
        color: outdoorColor(temperature, grid.rows[0]!, grid.rows.at(-1)!),
        zero: left,
        points: points.filter(point => point.rate > 0),
        line: [left, ...points, right].map(point => `${point.x},${point.y}`).join(' '),
      }
    }),
  }
})

function edit(change: GridEdit) {
  if (props.grid) emit('change', editGridValues(props.grid, change, EFFICIENCY_GRID_RULES).grid)
}
</script>

<template>
  <section class="pe-curve pe-direction" :data-efficiency-map="id">
    <h3>{{ title }}</h3>
    <p class="footnote">{{ t('profiles.efficiency_map_hint') }}</p>
    <p v-if="known !== null" class="footnote" data-map-override>
      {{ t(scales ? 'profiles.efficiency_map_scaled' : 'profiles.efficiency_map_constant', { value: decimal(known * 100, 2) }) }}
      <button type="button" class="btn ghost" data-map-clear-known @click="emit('clearKnown')">{{ t('profiles.single_remove') }}</button>
    </p>
    <p v-else-if="measured" class="footnote">{{ t('profiles.efficiency_map_measured') }}</p>
    <div v-if="capacity !== null && grid" class="fc-choice" role="group" :aria-label="t('profiles.unit_choice')">
      <button type="button" :aria-pressed="inPower" data-map-power @click="inPower = true">{{ t('profiles.axis_efficiency_power') }}</button>
      <button type="button" :aria-pressed="!inPower" data-map-crate @click="inPower = false">{{ t('profiles.unit_c_rate') }}</button>
    </div>
    <template v-if="chart">
      <div class="series-legend">
        <span v-for="series in chart.series" :key="series.temperature"><i :style="{ '--series': series.color }" />{{ decimal(series.temperature, 3) }} °C</span>
      </div>
      <div class="chart forecast pe-chart" :data-map-chart="id">
        <div class="forecast-axis" aria-hidden="true">
          <span v-for="tick in chart.yTicks" :key="tick.position" :style="{ top: `${tick.position}%` }">{{ tick.label }}</span>
        </div>
        <div class="interactive-plot pe-plot op-plot">
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" role="img" :aria-label="t('profiles.efficiency_map_chart', { title, unit: unitText })">
            <path v-for="tick in chart.yTicks" :key="`y${tick.position}`" class="guide" :d="`M0 ${tick.position}H100`" />
            <path v-for="tick in chart.xTicks" :key="`x${tick.position}`" class="guide day" :d="`M${tick.position} 0V100`" />
            <polyline v-for="series in chart.series" :key="series.temperature" class="op-line" data-map-series :points="series.line" :style="{ '--series': series.color }" />
          </svg>
          <template v-for="series in chart.series" :key="series.temperature">
            <span class="pe-dot pe-map-zero" aria-hidden="true" data-map-zero
                  :style="{ left: `${series.zero.x}%`, top: `${series.zero.y}%`, borderColor: series.color }" />
            <span v-for="point in series.points" :key="point.rate" class="pe-dot" aria-hidden="true"
                  :style="{ left: `${point.x}%`, top: `${point.y}%`, background: series.color }" />
          </template>
        </div>
        <div class="pe-xaxis" aria-hidden="true">
          <span v-for="tick in chart.xTicks" :key="tick.position" :style="{ left: `${tick.position}%` }">{{ tick.label }}</span>
        </div>
      </div>
      <p class="footnote pe-axes">{{ t('profiles.axes_efficiency', { unit: unitText }) }}</p>
      <p class="footnote" data-map-zero-note>{{ t('profiles.efficiency_map_zero') }}</p>
    </template>
    <GridEditor v-if="grid" :id="id" title="" :grid="grid" :rules="EFFICIENCY_GRID_RULES"
                :row-label="t('profiles.axis_temperature')" row-unit="°C" :col-label="xLabel" :col-unit="unitText" :col-factor="unit.factor"
                :value-label="t('profiles.axis_efficiency')" value-unit="%" :factor="100" :digits="2"
                :reference="reference" :reference-label="referenceLabel" tone="efficiency" @edit="edit" />
    <p v-else class="field-error" role="alert">{{ t('profiles.efficiency_map_invalid') }}</p>
    <p v-if="removable"><button type="button" class="btn ghost" data-remove-efficiency-map @click="emit('change', null)">{{ t('profiles.efficiency_map_remove') }}</button></p>
  </section>
</template>
