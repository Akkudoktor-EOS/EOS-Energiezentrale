<script setup lang="ts">
import { computed } from 'vue'
import { useWhatIfStore } from '@/stores/whatIf'
import type { Span, TariffKey } from '@/types/whatIf'
import { createWhatIfTexts } from '@/utils/whatIf'

/** How the figures of more solar and storage are calculated, what is taken for the storage and how close it comes. */
const props = defineProps<{ span: Span, tariff: TariffKey, /** What the storage does already stands above. */ named: boolean }>()
const { host, report } = useWhatIfStore()
const { t, decimal } = host
const texts = createWhatIfTexts(host)

const paragraphs = computed(() => {
  const data = report.value!.result!
  const table = data.tables[props.tariff]!
  const lines = [data.period.whole_year ? t('check.what.how_year') : t('check.what.how_months', { count: data.months })]
  // While nobody knows what a storage brings, nothing is said about one.
  if (data.curtailed?.counted !== false) {
    const storage = data.storage
    const grid = table.mode === 'grid' || table.mode === 'both'
    if (storage) {
      lines.push(t('check.what.how_storage', {
        low: decimal(storage.low, 0), high: decimal(storage.high, 0),
        charge: decimal(storage.charge_kw, 1), discharge: decimal(storage.discharge_kw, 1),
      }))
      if (grid && storage.grid_kw === 0) lines.push(t('check.what.how_no_grid'))
      else if (grid && storage.grid_kw < storage.charge_kw) lines.push(t('check.what.how_grid', { grid: decimal(storage.grid_kw, 1) }))
      lines.push(...storage.assumed.filter(name => name !== 'grid' || grid).map(name => t(`check.what.assumed.${name}`)))
    } else lines.push(t('check.what.how_new_storage'))
    if (!props.named && props.tariff !== 'fixed') lines.push(t(`check.what.mode.${table.mode}`))
    if (report.value!.mode) lines.push(t('check.what.how_mode'))
    lines.push(t('check.what.how_threshold'))
    if (table.faster) {
      const value = table.faster[props.span]
      lines.push(value >= 1 ? t('check.what.faster', { value: texts.money(value), when: texts.when(props.span, data) }) : t('check.what.faster_nothing'))
    }
  }
  const proof = data.proof
  if (proof) lines.push(t('check.what.proof', { calculated: texts.exact(proof.calculated), metered: texts.exact(proof.metered) }))
  if (proof && !proof.close) lines.push(t('check.what.far'))
  lines.push(t('check.what.basis', { measured: data.period.measured, days: data.period.days }))
  return lines
})
</script>

<template>
  <details class="ck-how" data-how>
    <summary>{{ t('check.what.how') }}</summary>
    <p v-for="line in paragraphs" :key="line">{{ line }}</p>
  </details>
</template>
