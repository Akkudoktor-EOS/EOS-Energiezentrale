<script setup lang="ts">
import { computed } from 'vue'
import CheckMarket from '@/components/check/CheckMarket.vue'
import { useWhatIfStore } from '@/stores/whatIf'

/** What the comparison and the tariff area say before their figures: what is missing, running or unknown. */
const store = useWhatIfStore()
const { host, report, loading, error } = store
const { t } = host

const day = (value: string) =>
  new Intl.DateTimeFormat(host.locale(), { day: 'numeric', month: 'long', timeZone: 'UTC' }).format(new Date(`${value}T12:00:00Z`))

const failed = computed(() => error.value || (report.value?.status === 'collecting' && !report.value.checking))
const collecting = computed(() => !failed.value && (!report.value || report.value.status === 'collecting'))
const missing = computed(() => {
  const value = report.value?.missing
  return value ? { code: value.code, text: t(`check.note.${value.code}`, { date: value.date ? day(value.date) : '' }) } : null
})
/** Said before the figures when today's tariff cannot be calculated: the price used instead. */
const standIn = computed(() => {
  const data = report.value
  if (!data?.result || (data.tariff.state !== 'unknown' && data.tariff.state !== 'abroad')) return null
  const price = host.decimal(data.assumptions.fixed_price_ct.value, 1)
  return data.tariff.state === 'unknown'
    ? { name: 'unknown', text: t('check.note.unknown_tariff', { price }) }
    : { name: 'abroad', text: t('check.note.abroad', { price }) }
})
</script>

<template>
  <div v-if="failed" class="ck-note" data-note="failed">
    <p>{{ t('check.note.failed') }}</p>
    <button type="button" class="btn" :disabled="loading" @click="store.load(true)">{{ t('plant_check.retry') }}</button>
  </div>
  <p v-else-if="collecting" class="ck-note" data-note="collecting">{{ t('check.note.collecting') }}</p>
  <template v-else-if="report">
    <p v-if="report.checking" class="ck-small" role="status">{{ t('check.note.updating') }}</p>
    <p v-if="report.problems.length" class="pc-problem tone-warn" role="status">{{ t('check.note.partly') }}</p>
    <div v-if="missing" class="ck-note" :data-note="missing.code">
      <p>{{ missing.text }}</p>
      <a v-if="missing.code === 'no_grid' || missing.code === 'mismatch'" class="plan-link" href="/config/energy">{{ t('check.note.dashboard') }}</a>
    </div>
    <div v-if="report.result?.solar_missing" class="ck-note" data-note="solar_missing">
      <p>{{ t('check.note.solar_missing') }}</p>
      <a class="plan-link" href="/config/energy">{{ t('check.note.dashboard') }}</a>
    </div>
    <div v-if="report.result?.export_missing" class="ck-note" data-note="export_missing">
      <p>{{ t('check.note.export_missing') }}</p>
      <a class="plan-link" href="/config/energy">{{ t('check.note.dashboard') }}</a>
    </div>
    <CheckMarket v-if="report.result && report.tariff.state === 'needs_market'" />
    <p v-if="standIn" class="ck-note" :data-note="standIn.name">{{ standIn.text }}</p>
    <p v-if="report.market.failed" class="ck-note" data-note="market_failed">{{ t('check.market.failed') }}</p>
  </template>
</template>
