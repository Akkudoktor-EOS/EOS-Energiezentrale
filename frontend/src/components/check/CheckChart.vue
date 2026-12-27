<script setup lang="ts">
import { computed } from 'vue'
import type { CheckChartData } from '@/types/plantCheck'
import type { PlantCheckTexts } from '@/utils/plantCheck'

/**
 * The picture of a finding: the yield of days in the light and in the dark, the best hour of each week against the entry
 * in EOS, two powers side by side, the time of day that is missing, or the grid draw of each night.
 */
const props = defineProps<{
  chart: CheckChartData
  /** Says for screen readers what the picture shows. */
  label: string
  texts: PlantCheckTexts
}>()

const percent = (value: number, top: number) => `${Math.max(0, Math.round((1000 * value) / top) / 10)}%`

const days = computed(() => {
  const { chart, texts } = props
  if (chart.type !== 'days') return null
  const top = Math.max(...chart.values.map(([, light, dark]) => light + dark), 0) || 1
  const bars = chart.values.map(([date, light, dark]) => ({
    date,
    light: percent(light, top),
    dark: percent(dark, top),
    title: texts.dayValue(date, light, dark),
  }))
  // The day of a change stands under its bar; the first or last day makes room when it comes too close.
  const index = chart.split === null ? -1 : chart.values.findIndex(([date]) => date >= chart.split!)
  const at = index < 0 ? null : index / chart.values.length
  const first = at === null || at > .3 ? chart.values[0]?.[0] : undefined
  const last = at === null || at < .7 ? chart.values[chart.values.length - 1]?.[0] : undefined
  return {
    bars,
    first: first ? texts.shortDay(first) : '',
    split: at === null ? null : { left: percent(Math.min(.9, Math.max(.1, at)), 1), label: texts.shortDay(chart.split!) },
    last: last ? texts.shortDay(last) : '',
    dark: chart.values.some(([, , dark]) => dark > 0),
  }
})

const weeks = computed(() => {
  const { chart, texts } = props
  if (chart.type !== 'weeks') return null
  const values = chart.values.map(([, value]) => value ?? 0)
  const top = 1.05 * (Math.max(...values, chart.entered) || 1)
  const bars = chart.values.map(([date, value]) => ({
    date,
    height: value === null ? '0' : percent(value, top),
    title: texts.weekValue(date, value),
  }))
  const at = (index: number) => chart.values[index]?.[0]
  const axis = [at(0), at(Math.floor(chart.values.length / 2)), at(chart.values.length - 1)]
  return {
    bars,
    line: percent(chart.entered, top),
    axis: axis.map(date => (date ? texts.month(date) : '')),
    entry: texts.entryLine(chart.entered),
  }
})

const compare = computed(() => {
  const { chart, texts } = props
  if (chart.type !== 'compare') return null
  const top = Math.max(chart.entered, chart.measured) || 1
  return {
    bars: [
      { name: texts.compareNames[0], value: `${texts.number(chart.entered, 0)}\u00a0${chart.unit}`, width: percent(chart.entered, top) },
      { name: texts.compareNames[1], value: `${texts.number(chart.measured, 0)}\u00a0${chart.unit}`, width: percent(chart.measured, top) },
    ],
  }
})
const gap = computed(() => {
  const { chart } = props
  if (chart.type !== 'gap') return null
  // A part at the very end of the day stays inside the bar, however narrow it is.
  return chart.parts.map(([from, to]) => ({
    from,
    left: `min(${percent(from, 1440)}, calc(100% - 4px))`,
    width: percent(to - from, 1440),
  }))
})

const nights = computed(() => {
  const { chart, texts } = props
  if (chart.type !== 'nights') return null
  const top = Math.max(...chart.values.map(([, watts]) => watts ?? 0), 0) || 1
  const [first, last] = [chart.values[0]?.[0], chart.values[chart.values.length - 1]?.[0]]
  return {
    bars: chart.values.map(([date, watts]) => ({
      date, height: watts === null ? '0' : percent(watts, top), title: texts.nightValue(date, watts),
    })),
    first: first ? texts.shortDay(first) : '',
    last: last ? texts.shortDay(last) : '',
  }
})
</script>

<template>
  <div v-if="days" class="pc-chart">
    <div class="pc-columns" role="img" :aria-label="label">
      <i v-for="bar in days.bars" :key="bar.date" :title="bar.title">
        <u class="pc-light" :style="{ height: bar.light }" /><u class="pc-dark" :style="{ height: bar.dark }" />
      </i>
    </div>
    <p class="pc-axis">
      <span>{{ days.first }}</span>
      <span v-if="days.split" class="pc-split" :style="{ left: days.split.left }">{{ days.split.label }}</span>
      <span>{{ days.last }}</span>
    </p>
    <p class="pc-legend">
      <span class="pc-key pc-light">{{ texts.words.light }}</span>
      <span v-if="days.dark" class="pc-key pc-dark">{{ texts.words.dark }}</span>
      <span>{{ texts.words.kwhDay }}</span>
    </p>
  </div>
  <div v-else-if="weeks" class="pc-chart">
    <div class="pc-columns" role="img" :aria-label="label">
      <i v-for="bar in weeks.bars" :key="bar.date" :title="bar.title"><u class="pc-light" :style="{ height: bar.height }" /></i>
      <span class="pc-entered" :style="{ bottom: weeks.line }" />
    </div>
    <p class="pc-axis"><span v-for="(tick, index) in weeks.axis" :key="index">{{ tick }}</span></p>
    <p class="pc-legend">
      <span class="pc-key pc-light">{{ texts.words.weekBest }}</span><span class="pc-key pc-dashed">{{ weeks.entry }}</span>
    </p>
  </div>
  <div v-else-if="gap" class="pc-chart">
    <div class="pc-day" role="img" :aria-label="label">
      <u v-for="part in gap" :key="part.from" :style="{ left: part.left, width: part.width }" />
    </div>
    <p class="pc-axis" aria-hidden="true"><span>{{ texts.words.axisStart }}</span><span>6</span><span>12</span><span>18</span><span>24</span></p>
  </div>
  <div v-else-if="nights" class="pc-chart">
    <div class="pc-columns pc-nights" role="img" :aria-label="label">
      <i v-for="bar in nights.bars" :key="bar.date" :title="bar.title"><u class="pc-draw" :style="{ height: bar.height }" /></i>
    </div>
    <p class="pc-axis"><span>{{ nights.first }}</span><span>{{ nights.last }}</span></p>
    <p class="pc-legend"><span class="pc-key pc-draw">{{ texts.words.nightDraw }}</span></p>
  </div>
  <div v-else-if="compare" class="pc-compare" role="img" :aria-label="label">
    <div v-for="(bar, index) in compare.bars" :key="bar.name" class="pc-bar">
      <span>{{ bar.name }}</span><i :class="{ strong: index === 1 }" :style="{ width: bar.width }" /><b>{{ bar.value }}</b>
    </div>
  </div>
</template>
