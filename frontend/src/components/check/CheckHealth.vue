<script setup lang="ts">
import { computed, ref } from 'vue'
import CheckChart from '@/components/check/CheckChart.vue'
import CheckNotices from '@/components/check/CheckNotices.vue'
import CheckRing from '@/components/check/CheckRing.vue'
import CheckSystems from '@/components/check/CheckSystems.vue'
import { usePlantCheckStore } from '@/stores/plantCheck'
import { createPlantCheckTexts } from '@/utils/plantCheck'

/**
 * Whether everything runs: the state of every check at a glance, the yield of each solar system, what stands out with its
 * picture, what is in order or not yet checkable, and a short look at the notices. The backend checks; this only words
 * and shows it.
 */
defineProps<{ /** When the checks ran, or that they run. */ stand: string }>()
const store = usePlantCheckStore()
const { host, report, loading, error } = store
const { t } = host
const texts = createPlantCheckTexts(host)
const root = ref<HTMLElement | null>(null)

const ready = computed(() => report.value?.status === 'ready')
// A first run that ended without a result failed; the page says so instead of waiting.
const failed = computed(() => error.value || (report.value?.status === 'collecting' && !report.value.checking))

const head = computed(() => {
  const data = report.value
  if (!data) return null
  const total = data.ring.length
  const ok = data.counts.ok ?? 0
  return {
    ring: data.ring,
    value: data.checked ? `${ok}/${total}` : '',
    label: t('plant_check.ring_label', { ok, total }),
    headline: texts.headline(data.warnings, data.checked),
    legend: texts.legend(data.counts),
  }
})

const importTip = computed(() => report.value?.tips.find(tip => tip.code === 'battery_import'))
const findings = computed(() => (report.value?.findings ?? []).map(item => ({
  ...texts.finding(item),
  signature: item.signature,
  warning: item.severity === 'warning',
  chart: item.chart,
  label: texts.chartLabel(item),
  // What is set in EOS can be changed right there; the check itself changes nothing.
  settings: item.check === 'E1',
  // The money of the grid draw belongs to its finding.
  money: item.check === 'A13' && importTip.value ? t('plant_check.money_year', { value: texts.money(importTip.value.numbers) }) : '',
})))
const fine = computed(() => (report.value?.ok ?? []).map((item, index) => ({ key: `${item.check}:${index}`, ...texts.state(item) })))
const open = computed(() => (report.value?.unknown ?? []).map((item, index) => ({ key: `${item.check}:${item.subject}:${index}`, ...texts.state(item) })))
const problems = computed(() => (report.value?.problems ?? []).map(code => ({ code, text: t(`plant_check.problem.${code}`) })))
const hidden = computed(() => {
  const count = report.value?.hidden ?? 0
  if (!count) return ''
  return count === 1 ? t('plant_check.hidden_one') : t('plant_check.hidden', { count })
})

/** A system card leads to its finding below. */
function show(signature: string): void {
  const target = [...(root.value?.querySelectorAll<HTMLElement>('[data-signature]') ?? [])]
    .find(element => element.dataset['signature'] === signature)
  if (!target) return
  const still = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  target.scrollIntoView?.({ behavior: still ? 'auto' : 'smooth', block: 'start' })
  target.focus({ preventScroll: true })
}
</script>

<template>
  <div ref="root" class="ck-health" data-block="health">
    <div v-if="failed" class="plan-panel pc-note">
      <p>{{ t('plant_check.load_failed') }}</p>
      <button type="button" class="btn" :disabled="loading" @click="store.load(true)">{{ t('plant_check.retry') }}</button>
    </div>
    <div v-else-if="report?.status === 'collecting' || (!report && loading)" class="plan-panel pc-note">
      <p>{{ t('plant_check.collecting') }}</p>
    </div>
    <p v-for="problem in problems" :key="problem.code" class="pc-problem tone-warn" role="status">{{ problem.text }}</p>

    <template v-if="ready && head">
      <div class="pc-box pc-head" data-block="head">
        <CheckRing :parts="head.ring" :size="112" :value="head.value" :caption="t('plant_check.ring_center')" :label="head.label" />
        <div class="pc-head-text">
          <h2>{{ head.headline }}</h2>
          <p class="pc-stand" role="status">{{ stand }} · {{ t('plant_check.watches') }}</p>
          <p class="pc-legend">
            <span v-for="entry in head.legend" :key="entry.state" class="pc-key" :class="`pc-is-${entry.state}`">{{ entry.text }}</span>
          </p>
        </div>
      </div>

      <CheckSystems v-if="report!.systems.length" :systems="report!.systems" :findings="report!.findings" :texts="texts" @open="show" />

      <div v-if="findings.length" class="pc-findings" data-block="findings">
        <article
          v-for="row in findings" :key="row.signature" class="pc-box pc-finding" :class="row.warning ? 'tone-warn' : 'tone-info'"
          :data-signature="row.signature" tabindex="-1"
        >
          <h3>
            <svg class="pc-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
              <path v-if="row.warning" d="M12 4 2.5 20h19L12 4ZM12 10v4.5M12 17.5v.01" />
              <path v-else d="M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18ZM12 11v5M12 8v.01" />
            </svg>
            {{ row.title }}
          </h3>
          <p>{{ row.text }}</p>
          <p v-if="row.money" class="pc-money">{{ row.money }}</p>
          <CheckChart v-if="row.chart" :chart="row.chart" :label="row.label" :texts="texts" />
          <a v-if="row.settings" class="plan-link" href="#settings/wizard">{{ t('plant_check.meters_link') }}</a>
          <button type="button" class="pc-dismiss" :title="t('plant_check.dismiss_info')" :disabled="loading" @click="store.dismiss(row.signature)">{{ t('plant_check.dismiss') }}</button>
        </article>
      </div>
      <p v-if="hidden" class="pc-hidden footnote">
        {{ hidden }} <button type="button" class="pc-dismiss" :disabled="loading" @click="store.restore()">{{ t('plant_check.restore') }}</button>
      </p>

      <div class="pc-bottom">
        <div class="pc-box pc-states">
          <div v-if="fine.length" data-block="ok">
            <h2>{{ t('plant_check.ok_title') }}</h2>
            <div v-for="row in fine" :key="row.key" class="pc-state">
              <svg class="pc-icon tone-ok" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="m5 13 4 4L19 7" /></svg>
              <div><h3>{{ row.title }}</h3><p>{{ row.text }}</p></div>
            </div>
          </div>
          <div v-if="open.length" data-block="unknown">
            <h2>{{ t('plant_check.unknown_title') }}</h2>
            <div v-for="row in open" :key="row.key" class="pc-state">
              <svg class="pc-icon tone-off" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M5 12h14" /></svg>
              <div><h3>{{ row.title }}</h3><p>{{ row.text }}</p></div>
            </div>
          </div>
        </div>
        <CheckNotices />
      </div>
    </template>
  </div>
</template>
