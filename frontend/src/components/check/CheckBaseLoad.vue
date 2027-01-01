<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { Host } from '@/types/host'
import type { CheckPotential } from '@/types/plantCheck'
import type { WhatIfFeed, WhatIfShare } from '@/types/whatIf'
import { createPlantCheckTexts, savingOf } from '@/utils/plantCheck'

/**
 * What runs all the time, on a usual quiet day, and three things to try: use less of it and what that is worth, feed in
 * the same all the time, or put a small solar system on the balcony. The backend works out the shares; the money of a
 * saving follows its formula.
 */
const props = defineProps<{ host: Host, potential: CheckPotential, feed: WhatIfFeed | null, share: WhatIfShare | null }>()
const { t, decimal } = props.host
const texts = createPlantCheckTexts(props.host)

type Mode = 'less' | 'feed' | 'balcony'
const wanted = ref<Mode>('less')
const tip = computed(() => (props.potential.state === 'tip' ? props.potential : null))
const quiet = computed(() => (props.potential.state === 'unknown' ? null : props.potential))
/** Feeding in and the balcony need the quiet day for their picture and the values of the calculation. */
const modes = computed(() => {
  const list: { mode: Mode, label: string }[] = [{ mode: 'less', label: t('check.base.mode_less') }]
  if (quiet.value && props.feed?.constant) list.push({ mode: 'feed', label: t('check.base.mode_feed') })
  if (quiet.value && props.feed?.balcony) list.push({ mode: 'balcony', label: t('check.base.mode_balcony') })
  return list
})
const mode = computed<Mode>(() => (modes.value.some(item => item.mode === wanted.value) ? wanted.value : 'less'))

/** The saving the person chose, in W. */
const chosen = ref(0)
watch(tip, value => {
  if (value && (!chosen.value || chosen.value > value.max_w)) chosen.value = Math.min(value.watts, value.max_w)
}, { immediate: true })
const saving = computed(() => (tip.value ? savingOf(tip.value, chosen.value) : null))
const amount = computed(() => {
  const value = saving.value
  if (!value) return ''
  return value.low === null
    ? t('plant_check.kwh', { kwh: decimal(value.kwh, 0) })
    : t('plant_check.range', { low: decimal(value.low, 0), high: decimal(value.high ?? 0, 0) })
})

/** Steps of the other two sliders; feeding in starts near what always runs, the balcony with 800 W. */
const feedStep = ref<number | null>(null)
const balconyStep = ref<number | null>(null)
function nearest(steps: readonly number[], value: number): number {
  return steps.reduce((best, step, index) => (Math.abs(step - value) < Math.abs(steps[best]! - value) ? index : best), 0)
}
const feeding = computed(() => {
  const feed = props.feed
  if (!feed?.constant || !feed.constant_verdict) return null
  const index = Math.min(feedStep.value ?? nearest(feed.steps, quiet.value?.base_w ?? 300), feed.steps.length - 1)
  return {
    index, watts: feed.steps[index]!, max: feed.steps.length - 1,
    percent: Math.round(feed.constant[index]! * 100), verdict: feed.constant_verdict[index]!,
  }
})
const balcony = computed(() => {
  const feed = props.feed
  if (!feed?.balcony || !feed.balcony_day) return null
  const index = Math.min(balconyStep.value ?? nearest(feed.balcony_steps, 800), feed.balcony_steps.length - 1)
  return {
    index, watts: feed.balcony_steps[index]!, max: feed.balcony_steps.length - 1,
    percent: Math.round(feed.balcony[index]! * 20) * 5, day: feed.balcony_day[index]!,
  }
})

const title = computed(() => {
  const value = quiet.value
  return value ? t('check.base.title', { base: decimal(value.base_w, 0) }) : `${t('check.tile.base')}: ${t('check.tile.base_unknown')}`
})
const year = computed(() => {
  const value = quiet.value
  if (!value) return ''
  const kwh = decimal(value.base_kwh, 0)
  if (!props.share) return t('check.base.year', { kwh })
  const fraction = t(`check.base.fraction.${props.share.fraction}`)
  return t('check.base.year_share', { kwh, share: t(`check.base.${props.share.about}`, { fraction }) })
})
/** In the season of heating: what runs at night at present, and whether the heating may be part of the figure. */
const heating = computed(() => {
  const value = quiet.value
  if (!value) return []
  return [
    ...(value.now_w ? [t('check.base.heating_now', { now: decimal(value.now_w, 0) })] : []),
    ...(value.may_include_heating ? [t('check.base.heating_inside')] : []),
  ]
})
/** The one sentence above the picture: from which days it is, or why there is none. */
const above = computed(() => {
  const value = props.potential
  if (value.state === 'unknown') return t(`plant_check.unknown.${value.reason}`)
  return t('plant_check.potential_day', { from: texts.day(value.from), to: texts.day(value.to) })
})
/** The one sentence below the picture and the controls. */
const below = computed(() => {
  const value = props.potential
  if (mode.value === 'feed' && feeding.value) return t(`check.base.${feeding.value.verdict}`)
  if (mode.value === 'balcony') return t('check.base.balcony_text')
  if (value.state === 'little') return t(`plant_check.potential_little_${value.why}`, { base: decimal(value.base_w, 0) })
  return value.state === 'tip' ? t('plant_check.potential_lower') : ''
})
const figure = computed(() => {
  if (mode.value === 'feed' && feeding.value) return { value: t('check.base.percent', { value: feeding.value.percent }), note: t('check.base.stays') }
  if (mode.value === 'balcony' && balcony.value) return { value: t('check.base.about_percent', { value: balcony.value.percent }), note: t('check.base.stays') }
  return tip.value ? { value: amount.value, note: t('plant_check.potential_less') } : null
})

/** Each hour of the usual day in a box of 240 by 100: what always runs, the chosen saving and what comes and goes. */
const picture = computed(() => {
  const value = quiet.value
  if (!value) return null
  const base = value.base_w
  const saved = mode.value === 'less' && tip.value ? Math.min(chosen.value, base) : 0
  const sun = mode.value === 'balcony' ? balcony.value?.day ?? null : null
  const flat = mode.value === 'feed' ? feeding.value?.watts ?? null : null
  const top = Math.max(...value.day.map(watts => watts ?? 0), base, flat ?? 0, ...(sun ?? [])) || 1
  const height = (watts: number) => Math.round((1000 * watts) / top) / 10
  const bars = value.day.map((watts, hour) => {
    const all = watts ?? 0
    const parts = [
      { kind: 'always', watts: Math.min(all, base - saved) },
      { kind: 'saved', watts: Math.max(0, Math.min(all, base) - (base - saved)) },
      { kind: 'rest', watts: Math.max(0, all - base) },
    ]
    let below = 0
    return {
      hour,
      title: watts === null
        ? t('plant_check.hour_empty', { from: hour, to: hour + 1 })
        : t('plant_check.hour_value', { from: hour, to: hour + 1, value: decimal(watts, 0) }),
      parts: parts.map(part => {
        below += part.watts
        return { kind: part.kind, y: 100 - height(below), height: height(part.watts) }
      }),
    }
  })
  const curve = sun
    ? sun.map((watts, hour) => `${hour * 10 + 5},${100 - height(watts)}`).join(' ')
    : flat !== null ? `0,${100 - height(flat)} 240,${100 - height(flat)}` : ''
  const known = value.day.filter((watts): watts is number => watts !== null)
  let label = t('plant_check.day_label', { min: decimal(Math.min(...known), 0), max: decimal(Math.max(...known), 0), base: decimal(base, 0) })
  if (flat !== null) label = t('check.base.feed_label', { watts: decimal(flat, 0) })
  if (sun) label = t('check.base.balcony_label', { watts: decimal(balcony.value!.watts, 0) })
  return { bars, curve, area: sun ? `5,100 ${curve} 235,100` : '', label }
})
</script>

<template>
  <article class="pc-box ck-area ck-base" data-block="base">
    <div>
      <h2>{{ title }}</h2>
      <p v-if="year">{{ year }}</p>
      <p v-for="sentence in heating" :key="sentence" data-note="heating">{{ sentence }}</p>
    </div>
    <div v-if="modes.length > 1" class="ck-switch" role="group" :aria-label="t('check.base.mode_label')">
      <button v-for="item in modes" :key="item.mode" type="button" :data-mode="item.mode" :aria-pressed="mode === item.mode" @click="wanted = item.mode">{{ item.label }}</button>
    </div>
    <p>{{ above }}</p>
    <template v-if="picture">
      <svg class="ck-day" viewBox="0 0 240 100" preserveAspectRatio="none" role="img" :aria-label="picture.label">
        <polygon v-if="picture.area" class="ck-sun-area" :points="picture.area" />
        <g v-for="bar in picture.bars" :key="bar.hour" :data-hour="bar.hour">
          <title>{{ bar.title }}</title>
          <rect v-for="part in bar.parts" :key="part.kind" :class="`ck-${part.kind}`" :x="bar.hour * 10 + 0.5" :y="part.y" width="9" :height="part.height" />
        </g>
        <polyline v-if="picture.curve" class="ck-sun-line" :points="picture.curve" />
      </svg>
      <p class="pc-axis" aria-hidden="true"><span>{{ t('plant_check.axis_start') }}</span><span>6</span><span>12</span><span>18</span><span>24</span></p>
      <p class="pc-legend">
        <span class="pc-key ck-key-always">{{ t('plant_check.legend_always') }}</span>
        <span class="pc-key ck-key-rest">{{ t('plant_check.legend_rest') }}</span>
        <span v-if="mode === 'less' && tip" class="pc-key ck-key-saved">{{ t('plant_check.legend_saved') }}</span>
        <span v-else-if="mode === 'feed'" class="pc-key ck-key-sun">{{ t('check.base.legend_feed') }}</span>
        <span v-else-if="mode === 'balcony'" class="pc-key ck-key-sun">{{ t('check.base.legend_balcony') }}</span>
      </p>
    </template>
    <label v-if="mode === 'less' && tip" class="ck-slider">
      <span>{{ t('plant_check.slider_label') }}</span>
      <input v-model.number="chosen" type="range" min="10" :max="tip.max_w" step="10" :aria-valuetext="t('plant_check.watts', { watts: chosen })">
      <output>{{ t('plant_check.watts', { watts: chosen }) }}</output>
    </label>
    <label v-else-if="mode === 'feed' && feeding" class="ck-slider">
      <span>{{ t('check.base.feed_slider') }}</span>
      <input type="range" min="0" :max="feeding.max" step="1" :value="feeding.index" :aria-valuetext="t('plant_check.watts', { watts: feeding.watts })" @input="feedStep = Number(($event.target as HTMLInputElement).value)">
      <output>{{ t('plant_check.watts', { watts: decimal(feeding.watts, 0) }) }}</output>
    </label>
    <label v-else-if="mode === 'balcony' && balcony" class="ck-slider">
      <span>{{ t('check.base.balcony_slider') }}</span>
      <input type="range" min="0" :max="balcony.max" step="1" :value="balcony.index" :aria-valuetext="t('plant_check.watts', { watts: balcony.watts })" @input="balconyStep = Number(($event.target as HTMLInputElement).value)">
      <output>{{ t('plant_check.watts', { watts: decimal(balcony.watts, 0) }) }}</output>
    </label>
    <div class="ck-result">
      <p>{{ below }}</p>
      <div v-if="figure" class="ck-figure">
        <p class="ck-big" aria-live="polite" aria-atomic="true">{{ figure.value }}</p>
        <p class="ck-small">{{ figure.note }}</p>
      </div>
    </div>
  </article>
</template>
