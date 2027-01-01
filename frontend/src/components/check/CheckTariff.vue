<script setup lang="ts">
import { computed, ref } from 'vue'
import CheckAssumptions from '@/components/check/CheckAssumptions.vue'
import CheckMarket from '@/components/check/CheckMarket.vue'
import CheckWhatIfNote from '@/components/check/CheckWhatIfNote.vue'
import { useWhatIfStore } from '@/stores/whatIf'
import type { Span, TariffKey } from '@/types/whatIf'
import { createWhatIfTexts } from '@/utils/whatIf'

/** The electricity costs of the house at each tariff, the one of today marked, and whether it fits. */
const props = defineProps<{ span: Span }>()
const store = useWhatIfStore()
const { host, report, loading } = store
const { t, decimal } = host
const texts = createWhatIfTexts(host)

const result = computed(() => (report.value?.tariff.state === 'needs_market' ? null : report.value?.result ?? null))
const verdict = computed(() => result.value?.tiles.tariff[props.span] ?? null)
/** A past time is told as it was: a winter month is no advice. */
const heading = computed(() => {
  const value = verdict.value
  if (!value) return t('check.tile.tariff')
  if (value.case === 'unknown') return t(`check.tariff.best.${value.key}`)
  if (value.case === 'fee') return t('check.tariff.depends')
  if (value.case !== 'cheaper') return t('check.tariff.fits')
  return value.without ? t(`check.tariff.without.${value.without}`) : t(`check.tariff.was.${value.key}`)
})
/** Why today's tariff fits, or what is missing to say so. */
const reason = computed(() => {
  const data = result.value
  const value = verdict.value
  if (!data || !value) return ''
  if (value.case === 'beats_fixed') {
    return t(data.foreseen ? 'check.tariff.fits_fixed_most' : 'check.tariff.fits_fixed', { value: texts.euro(value.value!), when: texts.when(props.span, data) })
  }
  if (value.case === 'fee') return t('check.tariff.depends_why')
  return value.case === 'fits' ? t('check.tariff.fits_even') : ''
})
const sub = computed(() => {
  const data = result.value
  if (!data) return ''
  if (props.span === 'month') return t('check.tariff.sub_month')
  return data.period.whole_year ? t('check.tariff.sub_year') : t('check.tariff.sub_months', { count: data.months })
})

/** Without a device to dim there is no "plus": section 14a stands last and direct marketing goes without it. */
function label(key: TariffKey): string {
  const data = result.value!
  if (key === 'fixed') return t('check.bar.fixed', { price: decimal(report.value!.assumptions.fixed_price_ct.value, 1) })
  if (!data.steerable && key === 'section14a') return t('check.name.section14a')
  if (!data.steerable && key === 'marketing') return t('check.bar.marketing_alone')
  return t(`check.bar.${key}`)
}
/** All bars share one zero line, placed in percent of the track: costs go to the right of it, and where the house gets
 *  more than it pays, the bar goes to the left. */
const axis = computed(() => {
  const values = result.value?.tariffs.map(row => row[props.span]) ?? []
  const low = Math.min(0, ...values)
  const length = Math.max(Math.max(0, ...values) - low, 1)
  return { signed: low < 0, zero: (-low * 100) / length, length }
})
/** A bar from the zero line, at least 1 % long and never out of the track. */
function place(value: number) {
  const { zero, length } = axis.value
  const width = Math.max(1, Math.round((1000 * Math.abs(value)) / length) / 10)
  const left = Math.round(10 * Math.max(0, Math.min(value < 0 ? zero - width : zero, 100 - width))) / 10
  return { width: `${width}%`, marginLeft: left ? `${left}%` : undefined }
}
/** The tariffs the backend marks are green, the others grey; the bars are as long as the costs are high. */
const bars = computed(() => {
  const data = result.value
  if (!data) return []
  return data.tariffs.map(row => ({
    key: row.key,
    label: label(row.key),
    today: row.key === data.own,
    good: verdict.value?.good.includes(row.key) ?? false,
    minus: row[props.span] < 0,
    style: place(row[props.span]),
    value: t('check.what.eur', { value: texts.exact(row[props.span]) }),
  }))
})
/** What of the fee and of the flat reduction the bars already count; the button about the reduction follows it. */
const included = computed(() => {
  const flat = result.value?.flat
  const [reduced, sold] = (['section14a', 'marketing'] as const).map(key => bars.value.some(bar => bar.key === key))
  if (!flat) return reduced || sold ? t('check.tariff.included') : ''
  const parts = sold ? [t('check.tariff.fee_included')] : []
  if (flat.case !== 'open') parts.push(t('check.tariff.flat_every'))
  else if (reduced) parts.push(t('check.tariff.flat_only'))
  return parts.join(' ')
})
/** The flat reduction goes with the device: worth a word while nobody said whether the house gets it. */
const tip = computed(() => {
  const flat = result.value?.flat
  return flat?.case === 'open' ? t('check.tariff.flat_open', { value: t('check.what.eur', { value: texts.exact(flat.eur) }) }) : ''
})
const limited = computed(() => result.value?.steerable === false && bars.value.some(bar => bar.key === 'section14a'))

/** What selling at the exchange brings against the feed-in payment, to hold against the own bill; the fee stands apart,
 *  because the bill has already deducted it. */
const exchange = computed(() => {
  const data = result.value
  const money = data?.exchange?.[props.span]
  if (!data || !money) return ''
  const eur = (value: number) => t('check.what.eur', { value: texts.exact(Math.abs(value)) })
  const lines = [t(data.exchange!.premium ? 'check.tariff.exchange_premium' : 'check.tariff.exchange', { earned: eur(money.earned), instead: eur(money.instead) })]
  if (money.more) lines.push(t(money.more > 0 ? 'check.tariff.exchange_more' : 'check.tariff.exchange_less', { value: eur(money.more) }))
  const left = money.left > 0 ? 'check.tariff.exchange_left' : money.left ? 'check.tariff.exchange_loss' : 'check.tariff.exchange_even'
  return [...lines, t(left, { value: eur(money.left), when: texts.when(props.span, data) })].join(' ')
})
/** The fee in the bars while nobody entered it. */
const fee = computed(() => (result.value?.exchange?.fee_known === false
  ? t('check.tariff.fee_assumed', { value: t('check.what.eur', { value: texts.exact(report.value!.assumptions.marketing_fee_eur.value) }) }) : ''))
const assumptions = ref<InstanceType<typeof CheckAssumptions> | null>(null)
</script>

<template>
  <article class="pc-box ck-area" data-block="tariff">
    <div>
      <h2>{{ heading }}</h2>
      <p v-if="reason" data-reason>{{ reason }}</p>
      <p v-if="sub">{{ sub }}</p>
    </div>
    <CheckWhatIfNote />
    <template v-if="result">
      <ul class="ck-bars" :class="{ 'ck-signed': axis.signed }" :style="axis.signed ? { '--ck-zero': `${axis.zero}%` } : undefined">
        <li v-for="bar in bars" :key="bar.key" :data-tariff="bar.key" :class="{ 'ck-is-today': bar.today, 'ck-is-good': bar.good }">
          <span>{{ bar.label }} <em v-if="bar.today">{{ t('check.tariff.today') }}</em></span>
          <i aria-hidden="true"><u :class="{ 'ck-minus': bar.minus }" :style="bar.style" /></i>
          <b>{{ bar.value }}</b>
        </li>
      </ul>
      <div v-if="tip" class="ck-tip" data-note="flat">
        <p>{{ tip }}</p>
        <button type="button" class="ck-link" :disabled="loading" @click="store.assume({ reduced: true })">{{ t('check.tariff.flat_yes') }}</button>
      </div>
      <p v-if="exchange" data-note="exchange">{{ exchange }}</p>
      <p v-if="fee" class="ck-small" data-note="fee">
        {{ fee }} <button type="button" class="ck-link" @click="assumptions?.enter('marketing_fee_eur')">{{ t('check.tariff.fee_enter') }}</button>
      </p>
      <p v-if="axis.signed" class="ck-small" data-note="minus">{{ t('check.tariff.minus') }}</p>
      <p v-if="limited" class="ck-small" data-note="steerable">{{ t('check.tariff.not_steerable') }}</p>
      <p class="ck-small" data-note="steered">{{ t(result.foreseen ? 'check.tariff.steered_foreseen' : 'check.tariff.steered') }}</p>
      <p v-if="included" class="ck-small" data-note="included">
        {{ included }} <button v-if="result.flat?.case === 'known'" type="button" class="ck-link" :disabled="loading" @click="store.assume({ reduced: false })">{{ t('check.tariff.flat_no') }}</button>
      </p>
    </template>
    <CheckAssumptions v-if="result" ref="assumptions" />
    <CheckMarket v-if="report?.result && report.tariff.state !== 'needs_market'" />
  </article>
</template>
