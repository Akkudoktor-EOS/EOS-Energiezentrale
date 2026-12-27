<script setup lang="ts">
import { computed } from 'vue'
import type { Host } from '@/types/host'
import type { PlantCheckReport } from '@/types/plantCheck'
import type { CheckArea, Span, WhatIfReport } from '@/types/whatIf'
import { createWhatIfTexts } from '@/utils/whatIf'

/** One tile per area with its most important figure; it chooses the area shown below. */
const props = defineProps<{ host: Host, checks: PlantCheckReport | null, report: WhatIfReport | null, span: Span, selected: CheckArea }>()
const emit = defineEmits<{ select: [area: CheckArea] }>()
const { t, decimal } = props.host
const texts = createWhatIfTexts(props.host)

interface Tile {
  readonly area: CheckArea
  readonly title: string
  readonly tone: 'sun' | 'good' | 'store'
  readonly path: string
  readonly value: string
  readonly line: string
}

const health = computed(() => {
  const data = props.checks
  if (!data || data.status !== 'ready') return { tone: 'sun' as const, value: '–', line: t('check.tile.checking') }
  if (!data.checked) return { tone: 'sun' as const, value: '–', line: t('check.tile.unchecked') }
  const count = data.warnings
  if (!count) {
    const total = data.ring.length
    return { tone: 'good' as const, value: t('check.tile.health_fine'), line: t('check.tile.health_checked', { checked: total - (data.counts.unknown ?? 0), total }) }
  }
  return {
    tone: 'sun' as const,
    value: count === 1 ? t('check.tile.health_one') : t('check.tile.health_many', { count }),
    line: t('check.tile.health_look'),
  }
})

const base = computed(() => {
  const data = props.checks?.potential
  if (!data) return { value: '–', line: t('check.tile.checking') }
  if (data.state === 'unknown') return { value: '–', line: t('check.tile.base_unknown') }
  return { value: t('plant_check.watts', { watts: decimal(data.base_w, 0) }), line: t('check.tile.base_line') }
})

/** Why the two tiles of the calculation have no figure; null when they have one. */
const without = computed(() => {
  const data = props.report
  if (!data || data.status === 'collecting') return t(data && !data.checking ? 'check.tile.missing' : 'check.tile.computing')
  if (!data.result) return t('check.tile.missing')
  return data.tariff.state === 'needs_market' ? t('check.tile.market') : null
})

const whatIf = computed(() => {
  const result = props.report?.result
  if (without.value !== null || !result) return { value: '–', line: without.value ?? '' }
  if (!result.period.whole_year) return { value: t('check.tile.what_months', { count: result.months }), line: t('check.tile.what_months_line') }
  const best = result.tiles.what_if
  if (!best) {
    // Solar or a storage was not looked at, mostly without the sun data: nothing may be called fine yet.
    if (result.sun_unknown || result.curtailed?.counted === false) {
      const market = props.report!.germany && (result.curtailed?.needs ?? 'sun') === 'sun'
      return { value: '–', line: t(market ? 'check.tile.market' : 'check.tile.missing') }
    }
    return { value: t('check.tile.what_fine'), line: t('check.tile.what_fine_line') }
  }
  // The tip is solar or storage, never both; what the house has none of yet is not "more".
  const key = best.solar ? (result.has_solar ? 'solar' : 'first_solar') : (result.has_storage ? 'storage' : 'first_storage')
  return {
    value: texts.gain(best[props.span]),
    line: t(`check.tile.what_${key}`, { when: texts.when(props.span, result), kwp: decimal(best.solar, 1), kwh: decimal(best.storage, 1) }),
  }
})

const tariff = computed(() => {
  const result = props.report?.result
  if (without.value !== null || !result) return { value: '–', line: without.value ?? '' }
  const tile = result.tiles.tariff[props.span]
  if (!tile) return { value: '–', line: t('check.tile.no_comparison') }
  if (tile.case === 'unknown') return { value: texts.name(tile.key), line: t('check.tile.cheapest_other') }
  if (tile.case === 'fits') return { value: t('check.tile.tariff_fine'), line: t('check.tile.tariff_fine_line') }
  if (tile.case === 'fee') return { value: t('check.tile.tariff_fee'), line: t('check.tile.tariff_fee_line') }
  const line = tile.case === 'beats_fixed' ? 'check.tile.against_fixed'
    : tile.without ? `check.tile.without.${tile.without}` : `check.tile.by.${tile.key}`
  return { value: `−${texts.euro(tile.value!)}`, line: t(line, { when: texts.when(props.span, result) }) }
})

const tiles = computed<readonly Tile[]>(() => [
  { area: 'health', title: t('check.tile.health'), path: 'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18ZM8.5 12.2l2.4 2.4 4.6-4.8', ...health.value },
  { area: 'base', title: t('check.tile.base'), tone: 'store', path: 'M9 3v5M15 3v5M6.5 8h11v3a5.5 5.5 0 0 1-11 0ZM12 16.5V21', ...base.value },
  { area: 'whatif', title: t('check.tile.what'), tone: 'sun', path: 'M6 5h12l2.5 10h-17ZM4.8 10h14.4M10 5l-1 10M14 5l1 10M12 15v4M8.5 19h7', ...whatIf.value },
  { area: 'tariff', title: t('check.tile.tariff'), tone: 'good', path: 'M6 3h12v18l-2-1.4-2 1.4-2-1.4-2 1.4-2-1.4L6 21ZM15 8.6a3.2 3.2 0 1 0 0 4.8M8 10h5M8 12h5', ...tariff.value },
])
</script>

<template>
  <div class="ck-tiles" role="group" :aria-label="t('check.tile.label')">
    <button
      v-for="tile in tiles" :key="tile.area" type="button" class="ck-tile" :class="`ck-${tile.tone}`" :data-area="tile.area"
      :aria-pressed="selected === tile.area" @click="emit('select', tile.area)"
    >
      <svg class="ck-tile-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path :d="tile.path" /></svg>
      <b>{{ tile.title }}</b>
      <strong>{{ tile.value }}</strong>
      <span>{{ tile.line }}</span>
    </button>
  </div>
</template>
