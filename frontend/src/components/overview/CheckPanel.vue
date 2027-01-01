<script setup lang="ts">
import { computed } from 'vue'
import CheckRing from '@/components/check/CheckRing.vue'
import { useOverviewStore } from '@/stores/overview'
import { createPlantCheckTexts } from '@/utils/plantCheck'
import { createWhatIfTexts } from '@/utils/whatIf'

/**
 * The plant check on the start page: how many things to look at, which ones and what the system saves in a year, or
 * without that figure what could be saved.
 */
const { host, snapshot } = useOverviewStore()
const { t } = host
const texts = createPlantCheckTexts(host)
const money = createWhatIfTexts(host)

const summary = computed(() => snapshot.value.plant_check ?? null)
const heading = computed(() => {
  const data = summary.value
  if (!data) return t('plant_check.card_waiting')
  if (!data.checked) return t('plant_check.card_unchecked')
  const count = data.warnings.length
  if (!count) return t('plant_check.card_none')
  return count === 1 ? t('plant_check.card_one') : t('plant_check.card', { count })
})
// The sensors and systems of the warnings, a warning about the whole plant named by its check; else the states.
const detail = computed(() => {
  const data = summary.value
  if (!data) return ''
  if (!data.warnings.length) return texts.legend(data.counts).map(entry => entry.text).join(', ')
  return [...new Set(data.warnings.map(item => item.subject || t(`plant_check.check.${item.check}`)))].join(', ')
})
const saved = computed(() => snapshot.value.what_if?.saved_year ?? null)
const largest = computed(() => (saved.value === null && summary.value?.largest ? texts.largest(summary.value.largest) : null))
</script>

<template>
  <a class="plan-panel pc-card" href="#check">
    <CheckRing :parts="summary?.ring ?? []" :size="56" />
    <div class="pc-card-text">
      <h2>{{ heading }}</h2>
      <p v-if="detail">{{ detail }}</p>
    </div>
    <div v-if="saved !== null" class="pc-card-money"><span>{{ t('check.card.saves') }}</span> <b>{{ money.about(saved) }}</b> <span>{{ t('plant_check.year') }}</span></div>
    <div v-else-if="largest" class="pc-card-money"><b>{{ largest.value }}</b><span>{{ t('plant_check.year') }}</span></div>
    <svg class="pc-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="m9 6 6 6-6 6" /></svg>
  </a>
</template>
