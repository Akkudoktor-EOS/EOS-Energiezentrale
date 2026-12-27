<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import CheckBaseLoad from '@/components/check/CheckBaseLoad.vue'
import CheckHealth from '@/components/check/CheckHealth.vue'
import CheckTariff from '@/components/check/CheckTariff.vue'
import CheckTiles from '@/components/check/CheckTiles.vue'
import CheckWhatIf from '@/components/check/CheckWhatIf.vue'
import { useSnapshot } from '@/composables/useHost'
import { PLANT_CHECK_POLL_MS, usePlantCheckStore } from '@/stores/plantCheck'
import { WHAT_IF_POLL_MS, useWhatIfStore } from '@/stores/whatIf'
import type { CheckArea, Span } from '@/types/whatIf'
import { createFormat } from '@/utils/format'
import { createPlantCheckTexts } from '@/utils/plantCheck'
import { createWhatIfTexts, roundedAbout } from '@/utils/whatIf'

/**
 * The check page: what the system saved, one tile per area and the chosen area below. The backend checks and
 * calculates; this page only words and shows it.
 */
const props = defineProps<{ /** Time of the panel snapshot; a newer one may reload the reports. */ tick: number }>()
const checks = usePlantCheckStore()
const whatIf = useWhatIfStore()
const { host } = checks
const { t, decimal } = host
const snapshot = useSnapshot()
const format = createFormat(host, () => snapshot.value.zone)
const texts = createWhatIfTexts(host)
const { day } = createPlantCheckTexts(host)

// While the backend is working the page asks again; a report replaces itself when it is done.
function poll(store: { report: { value: { checking: boolean } | null }, load(force?: boolean): Promise<void> }, delay: number) {
  let timer: ReturnType<typeof setTimeout> | undefined
  watch(() => store.report.value, value => {
    clearTimeout(timer)
    if (value?.checking) timer = setTimeout(() => void store.load(true), delay)
  })
  onBeforeUnmount(() => clearTimeout(timer))
}
poll(checks, PLANT_CHECK_POLL_MS)
poll(whatIf, WHAT_IF_POLL_MS)
// The saving says when a finding makes it too high: ask again once the findings changed, also by hiding one.
watch(() => checks.report.value?.findings.map(item => item.signature).join('|'), (_, before) => {
  if (before !== undefined) void whatIf.load(true)
})
onMounted(() => {
  void checks.load(true)
  void whatIf.load(true)
})
watch(() => props.tick, () => {
  void checks.load()
  void whatIf.load()
})

const stand = computed(() => {
  const data = checks.report.value
  if (!data) return checks.loading.value ? t('plant_check.checking') : ''
  if (data.checking) return t('plant_check.checking')
  return data.checked_at ? t('plant_check.stand', { date: format.date(Date.parse(data.checked_at), { dateStyle: 'medium' }) }) : ''
})

/** What the person chose, else what the page shows first: the checks with warnings, else what would pay off. */
const chosen = ref<CheckArea | null>(null)
watch(() => checks.report.value, data => {
  if (chosen.value === null && data?.status === 'ready') chosen.value = data.warnings ? 'health' : 'whatif'
}, { immediate: true })
const area = computed<CheckArea>(() => chosen.value ?? 'health')

const result = computed(() => whatIf.report.value?.result ?? null)
const wanted = ref<Span>('year')
/** What the system saved; without it there is no choice of the time either. */
const money = computed(() => {
  const data = result.value
  const saved = data?.saved
  if (!data || !saved) return null
  const parts = data.has_solar && data.has_storage ? 'both' : data.has_solar ? 'solar' : 'storage'
  const price = saved.price_ct === null ? t('check.money.today') : t('check.money.price', { price: decimal(saved.price_ct, 1) })
  const high = saved.too_high[wanted.value]
  // Below zero the system costs more than it saves: the title says so and the amount stands without a sign.
  const more = roundedAbout(saved[wanted.value]) < 0
  return {
    title: t(more ? 'check.money.title_more' : 'check.money.title'),
    amount: texts.about(Math.abs(saved[wanted.value])),
    high: !high ? '' : high.until ? t('check.money.too_high', { name: high.name, date: day(high.until) })
      : t('check.money.too_high_now', { name: high.name }),
    note: t(more ? 'check.money.note_more' : 'check.money.note', { parts: t(`check.money.${parts}`), price }),
    unsure: data.export_missing ? t('check.money.no_export') : '',
    year: data.period.whole_year ? t('check.money.year') : t('check.money.months', { count: data.months }),
  }
})
const span = computed<Span>(() => (money.value ? wanted.value : 'year'))
</script>

<template>
  <section id="check">
    <div class="page-top">
      <div><p class="eyebrow">{{ t('section.notices') }}</p><h1>{{ t('plant_check.title') }}</h1></div>
      <span v-if="stand && checks.report.value?.status !== 'ready'" class="tag" role="status">{{ stand }}</span>
    </div>

    <div v-if="money" class="pc-box ck-money" data-block="money">
      <div>
        <p>{{ money.title }}</p>
        <p class="ck-big" aria-live="polite" aria-atomic="true">{{ money.amount }}</p>
        <p class="ck-small">{{ money.note }}</p>
        <p v-if="money.high" class="ck-small" data-note="too_high">{{ money.high }}</p>
        <p v-if="money.unsure" class="ck-small" data-note="no_export">{{ money.unsure }}</p>
      </div>
      <div class="ck-switch" role="group" :aria-label="t('check.money.span_label')">
        <button type="button" data-span="month" :aria-pressed="span === 'month'" @click="wanted = 'month'">{{ t('check.money.month') }}</button>
        <button type="button" data-span="year" :aria-pressed="span === 'year'" @click="wanted = 'year'">{{ money.year }}</button>
      </div>
    </div>

    <CheckTiles :host="host" :checks="checks.report.value" :report="whatIf.report.value" :span="span" :selected="area" @select="chosen = $event" />

    <CheckHealth v-if="area === 'health'" :stand="stand" />
    <template v-else-if="area === 'base'">
      <CheckBaseLoad
        v-if="checks.report.value?.potential" :host="host" :potential="checks.report.value.potential"
        :feed="result?.feed ?? null" :share="result?.base_share ?? null"
      />
      <div v-else class="plan-panel pc-note"><p>{{ t('plant_check.collecting') }}</p></div>
    </template>
    <CheckWhatIf v-else-if="area === 'whatif'" :span="span" />
    <CheckTariff v-else :span="span" />
  </section>
</template>
