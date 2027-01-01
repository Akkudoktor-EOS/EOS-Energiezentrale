<script setup lang="ts">
import { computed, ref } from 'vue'
import CheckMarket from '@/components/check/CheckMarket.vue'
import CheckWhatIfChange from '@/components/check/CheckWhatIfChange.vue'
import CheckWhatIfHow from '@/components/check/CheckWhatIfHow.vue'
import CheckWhatIfNote from '@/components/check/CheckWhatIfNote.vue'
import { useWhatIfStore } from '@/stores/whatIf'
import type { Span, TariffKey } from '@/types/whatIf'
import { createWhatIfTexts, MODULE_KWP, roundedAbout } from '@/utils/whatIf'

/**
 * What more solar or more storage would bring: sliders over the calculated steps, what a storage brings by its size and
 * on which days today's one was too small. The backend calculates; the only calculation here is the years until the
 * cost the person sets is paid.
 */
const props = defineProps<{ span: Span }>()
const { host, report } = useWhatIfStore()
const { t, decimal } = host
const texts = createWhatIfTexts(host)

const result = computed(() => (report.value?.tariff.state === 'needs_market' ? null : report.value?.result ?? null))
const keys = computed(() => result.value?.tariffs.map(row => row.key).filter(key => result.value?.tables[key]) ?? [])
const wanted = ref<TariffKey | null>(null)
const selected = computed<TariffKey | null>(() => {
  const data = result.value
  if (!data) return null
  return wanted.value && data.tables[wanted.value] ? wanted.value : data.selected
})
const table = computed(() => (selected.value ? result.value?.tables[selected.value] ?? null : null))

/** The house never feeds in and nobody can say how much of its solar power stays unused: so what a storage brings is
 * unknown, and there is no slider for it. */
const uncounted = computed(() => result.value?.curtailed?.counted === false)
/** What the page cannot answer yet and what is missing for it, mostly the sun data, which come with the exchange prices;
 * empty when nothing is missing. */
const needs = computed(() => {
  if (!result.value || (!result.value.sun_unknown && !uncounted.value)) return ''
  const lacks = result.value.curtailed?.needs
  if (lacks === 'size' || lacks === 'storage') return t(`check.what.uncounted_${lacks}`)
  const what = uncounted.value ? 'check.what.uncounted' : 'check.what.no_sun'
  return t(report.value!.germany ? what : `${what}_abroad`)
})
const curtailed = computed(() => {
  const data = result.value
  if (!data?.curtailed?.counted) return ''
  const kwh = decimal(roundedAbout(data.curtailed.kwh!), 0)
  return data.period.whole_year ? t('check.what.curtailed_year', { kwh }) : t('check.what.curtailed_months', { count: data.months, kwh })
})

/** The sliders start at the recommendation, without one at 10 kWh more storage or, where that is unknown, at 4 kWp more
 * solar, and then stay where the person puts them. */
const solarStep = ref<number | null>(null)
const storageStep = ref<number | null>(null)
const row = computed(() => {
  const best = result.value?.best
  const start = Math.max(0, table.value?.solar.indexOf(best ? best.solar : uncounted.value ? 4 : 0) ?? 0)
  return Math.min(solarStep.value ?? start, (table.value?.solar.length ?? 1) - 1)
})
const add = computed(() => {
  if (uncounted.value) return 0
  const added = table.value?.added ?? [0]
  const wantedKwh = result.value?.best?.storage ?? 10
  const start = added.findIndex(value => value >= wantedKwh - 0.05)
  return Math.min(storageStep.value ?? (start < 0 ? added.length - 1 : start), added.length - 1)
})
const kwp = computed(() => table.value?.solar[row.value] ?? 0)
const kwh = computed(() => table.value?.added[add.value] ?? 0)
const column = computed(() => (table.value?.now ?? 0) + add.value)
const wholeYear = computed(() => Boolean(result.value?.period.whole_year))
/** The chosen solar as the headings below name it; empty without any. */
const withSolar = computed(() => (kwp.value ? t(result.value?.has_solar ? 'check.what.added_solar' : 'check.what.first_solar', { kwp: decimal(kwp.value, 1) }) : ''))

/** The cost starts with the usual one of what is added and stays what the person sets. */
const ownCost = ref<number | null>(null)
const assumed = (name: 'solar_cost_eur' | 'storage_cost_eur') => report.value?.assumptions[name].value ?? 0
const usualCost = computed(() => Math.round((assumed('solar_cost_eur') * kwp.value + assumed('storage_cost_eur') * kwh.value) / 50) * 50)
const cost = computed(() => ownCost.value ?? usualCost.value)
const costMax = computed(() => {
  const solar = Math.max(...(table.value?.solar ?? [0]))
  const storage = Math.max(...(table.value?.added ?? [0]))
  return Math.ceil(Math.max(cost.value, 1.5 * (assumed('solar_cost_eur') * solar + assumed('storage_cost_eur') * storage)) / 1000) * 1000 || 1000
})

const figure = computed(() => {
  const data = result.value
  const current = table.value
  if (!data || !current) return null
  const saved = current[props.span][row.value]![column.value]!
  const kind = saved < 0 ? 'more' : 'less'
  const note = props.span === 'month' ? t(`check.what.${kind}_month`)
    : data.period.whole_year ? t(`check.what.${kind}_year`) : t(`check.what.${kind}_months`, { count: data.months })
  return { value: texts.euro(Math.abs(saved)), note }
})

/** What the chosen step saves in a whole year; decides whether it may be called worthwhile. */
const yearSaving = computed(() => table.value?.year[row.value]?.[column.value] ?? 0)
const tooDear = computed(() => !!cost.value && cost.value / yearSaving.value > 30)

const sentence = computed(() => {
  const data = result.value
  const current = table.value
  if (!data || !current) return ''
  if (!kwp.value && !kwh.value) return t('check.what.hint')
  if (yearSaving.value <= -1) return t('check.what.costs_more')
  if (yearSaving.value < 1) return t('check.what.saves_nothing')
  if (kwp.value && kwh.value) {
    const part = current[`storage_${props.span}`][row.value]![add.value]!
    return part < 1 ? t('check.what.none_from_storage') : t('check.what.from_storage', { value: texts.money(part) })
  }
  if (!kwh.value) return current.surplus_paid ? t('check.what.spring') : ''
  if (current[`enough_${props.span}`][row.value]) return t('check.what.enough')
  if (!data.has_storage) return t('check.what.first')
  // Calling more storage worthwhile is a recommendation: it needs a year of measurements and has to pay for itself.
  return wholeYear.value && !tooDear.value ? t('check.what.more_helps') : ''
})

/** Cost through the saving of a year, also while the last month is shown. */
const paid = computed(() => {
  if (!table.value || !wholeYear.value || (!kwp.value && !kwh.value) || !cost.value || yearSaving.value < 1) return ''
  if (tooDear.value) return t('check.what.never')
  const years = Math.max(1, Math.round(cost.value / yearSaving.value))
  return years === 1 ? t('check.what.paid_one') : t('check.what.paid', { years })
})

/** What a storage of each size brings against none, in a box of 100 by 100 with the height of the largest step. */
const curve = computed(() => {
  const data = result.value
  const current = table.value
  if (!data || !current || uncounted.value) return null
  const rows = current[`curve_${props.span}`]
  const values = rows[row.value]!
  // A flat line at nothing tells nothing; the sentence above says it.
  if (Math.max(...values) < 1) return null
  const sizes = current.sizes
  const largest = sizes[sizes.length - 1]! || 1
  // The height follows the chosen row: with more solar a storage brings much more, and a small one would look flat.
  const top = Math.max(1, ...values) * 1.25
  // Below zero only where a storage costs more than it brings.
  const bottom = Math.min(0, ...values)
  const x = (size: number) => Math.round((1000 * size) / largest) / 10
  const y = (value: number) => Math.round(1000 - (1000 * (value - bottom)) / (top - bottom)) / 10
  const points = sizes.map((size, index) => `${x(size)},${y(values[index]!)}`)
  const now = current.now
  const to = column.value
  const area = (first: number, last: number) =>
    last > first ? [`${x(sizes[first]!)},${y(0)}`, ...points.slice(first, last + 1), `${x(sizes[last]!)},${y(0)}`].join(' ') : ''
  // A label above its point ends there, the curve left of it being lower; one below starts there.
  const mark = (kind: 'now' | 'more', index: number, value: string, label: string) => {
    const left = x(sizes[index]!)
    const above = kind === 'now' ? left >= 14 : left > 75
    return { kind, x: left, y: y(values[index]!), above, value, label }
  }
  const marks = []
  if (sizes[now]) {
    marks.push(mark('now', now, texts.euro(values[now]!), t('check.what.curve_now')))
    if (to > now) marks.push(mark('more', to, texts.gain(values[to]! - values[now]!), t('check.what.curve_more', { kwh: decimal(kwh.value, 1) })))
  } else {
    // Without a storage today the curve needs one value to be read by: of the chosen size, else of a usual one.
    const shown = to > now ? to : Math.max(1, sizes.indexOf(10) < 0 ? sizes.length - 1 : sizes.indexOf(10))
    marks.push(mark('more', shown, texts.gain(values[shown]!), t('check.what.curve_with', { kwh: decimal(sizes[shown]!, 1) })))
  }
  const step = largest > 30 ? 10 : 5
  const ticks = Array.from({ length: Math.floor(largest / step) }, (_, index) => (index + 1) * step)
  const size = decimal(sizes[now]!, 1)
  const value = texts.money(values[now]!)
  const label = !sizes[now] ? t('check.what.curve_label_none', { size: decimal(sizes[to] || largest, 1), value: texts.money(values[sizes[to] ? to : sizes.length - 1]!) })
    : to > now ? t('check.what.curve_label_more', { size, value, kwh: decimal(kwh.value, 1), more: texts.money(values[to]!) })
      : t('check.what.curve_label', { size, value })
  // With more solar chosen the curve shows what a storage would bring then, and says so.
  const sun = withSolar.value
  const title = props.span === 'month' ? t(sun ? 'check.what.curve_month_solar' : 'check.what.curve_month', { solar: sun })
    : data.period.whole_year ? t(sun ? 'check.what.curve_year_solar' : 'check.what.curve_year', { solar: sun })
      : t(sun ? 'check.what.curve_months_solar' : 'check.what.curve_months', { count: data.months, solar: sun })
  return {
    title, label, marks,
    line: points.join(' '),
    today: area(0, now),
    added: area(now, to),
    // The last number stands at the end of the axis instead of reaching beyond it.
    ticks: ticks.map(tick => ({ at: x(tick), label: t('check.what.axis', { size: tick }) })),
  }
})

/** One line per day: what today's storage holds, what a bigger one would and what none would. */
const days = computed(() => {
  const data = result.value
  const current = table.value
  if (!data || !current || !data.has_storage || !data.work.length || uncounted.value) return null
  const work = data.work[row.value]!
  const today = current.sizes[current.now]!
  const more = current.sizes[column.value]!
  const top = Math.max(more, ...data.work.flat()) * 1.08 || 1
  const y = (value: number) => Math.round(1000 - (1000 * value) / top) / 10
  const bars = work.flatMap((value, index) => [
    { kind: 'fits', from: 0, to: Math.min(value, today) },
    { kind: 'more', from: today, to: Math.min(value, more) },
    { kind: 'not', from: more, to: value },
  ].filter(part => part.to > part.from).map(part => ({
    key: `${index}:${part.kind}`, kind: part.kind, x: index + 0.14, y: y(part.to), height: Math.round((y(part.from) - y(part.to)) * 10) / 10,
  })))
  // With more solar chosen the days are those the house would have then, next to the ones of today.
  const sun = withSolar.value
  const count = data.too_small[row.value]![0]!
  const left = data.too_small[row.value]![add.value]!
  const before = data.too_small[0]![0]!
  const values = { count, days: work.length, kwh: decimal(kwh.value, 1), more: left, solar: sun, before }
  const small = !add.value ? (sun ? (before ? 'check.what.days_solar' : 'check.what.days_solar_fine_today') : 'check.what.days_small')
    : left ? (sun ? 'check.what.days_solar_more' : 'check.what.days_small_more')
      : sun ? 'check.what.days_solar_none' : 'check.what.days_small_none'
  // Next to the solar power that stayed unused it says for what the storage was enough.
  const enough = !sun ? (curtailed.value ? 'check.what.days_enough_use' : 'check.what.days_enough') : before ? 'check.what.days_solar_enough' : 'check.what.days_solar_enough_too'
  const title = t(count ? small : enough, values)
  const first = Date.parse(`${data.period.from}T12:00:00Z`)
  const month = new Intl.DateTimeFormat(host.locale(), { month: 'short', timeZone: 'UTC' })
  const months = work.map((_, index) => new Date(first + index * 86_400_000))
    .flatMap((day, index) => (day.getUTCDate() === 1 ? [{ left: (100 * index) / work.length, label: month.format(day) }] : []))
  return {
    title, bars, months, width: work.length,
    today: y(today), more: add.value ? y(more) : null,
    label: sun ? t('check.what.days_label_solar', { size: decimal(today, 1), title })
      : t('check.what.days_label', { size: decimal(today, 1), count, days: work.length }),
  }
})

/** What the plan of today and of the chosen step does, null while nothing is chosen. */
const change = computed(() => {
  const rows = table.value?.[`use_${props.span}`]
  return rows && (kwp.value || kwh.value) ? { today: rows[0]![0]!, after: rows[row.value]![add.value]! } : null
})
/** More storage next to the one the house has. */
const bigger = computed(() => Boolean(add.value && result.value?.has_storage))
const work = computed(() => {
  const value = bigger.value ? change.value?.after.work : null
  return value ? `${t(`check.what.work_${value.case}`, { percent: decimal(value.value, 0) })} ${t('check.what.ageing_open')}` : ''
})
const selling = computed(() => Boolean(report.value?.germany && selected.value && result.value?.selling_keys.includes(selected.value)))
/** Not every marketer takes a storage that also charges from the grid; who sells already knows theirs. */
const ask = computed(() => table.value?.mode === 'both' && !result.value?.exchange?.sells_today)

const solarText = (value: number) =>
  value ? t(result.value?.has_solar ? 'check.what.solar_value' : 'check.what.solar_new', { kwp: decimal(value, 1), modules: Math.round(value / MODULE_KWP) })
    : t('check.what.nothing')
const storageText = (value: number) =>
  value ? t(result.value?.has_storage ? 'check.what.storage_value' : 'check.what.storage_new', { kwh: decimal(value, 1) }) : t('check.what.nothing')
const slide = (event: Event) => Number((event.target as HTMLInputElement).value)
</script>

<template>
  <article class="pc-box ck-area" data-block="whatif">
    <h2>{{ t('check.what.title') }}</h2>
    <CheckWhatIfNote />
    <template v-if="result && table">
      <template v-if="needs">
        <p :data-note="uncounted ? 'uncounted' : 'sun'">{{ needs }}</p>
        <CheckMarket />
      </template>
      <div v-if="keys.length > 1" class="ck-switch" role="group" :aria-label="t('check.what.tariff_label')">
        <button v-for="key in keys" :key="key" type="button" :data-tariff="key" :aria-pressed="selected === key" @click="wanted = key">{{ texts.name(key) }}</button>
      </div>
      <label v-if="table.solar.length > 1" class="ck-slider" data-slider="solar">
        <span>{{ t(result.has_solar ? 'check.what.more_solar' : 'check.what.solar') }}</span>
        <input type="range" min="0" :max="table.solar.length - 1" step="1" :value="row" :aria-valuetext="solarText(kwp)" @input="solarStep = slide($event)">
        <output>{{ solarText(kwp) }}</output>
      </label>
      <label v-if="!uncounted" class="ck-slider" data-slider="storage">
        <span>{{ t(result.has_storage ? 'check.what.more_storage' : 'check.what.storage') }}</span>
        <input type="range" min="0" :max="table.added.length - 1" step="1" :value="add" :aria-valuetext="storageText(kwh)" @input="storageStep = slide($event)">
        <output>{{ storageText(kwh) }}</output>
      </label>
      <label v-if="wholeYear" class="ck-slider" data-slider="cost">
        <span>{{ t('check.what.cost') }}</span>
        <input type="range" min="0" :max="costMax" step="50" :value="cost" :aria-valuetext="t('check.what.eur', { value: decimal(cost, 0) })" @input="ownCost = slide($event)">
        <output>{{ t('check.what.eur', { value: decimal(cost, 0) }) }}</output>
      </label>
      <div class="ck-result">
        <p class="ck-sentence">{{ sentence }} {{ paid }}</p>
        <div v-if="figure" class="ck-figure">
          <p class="ck-big" aria-live="polite" aria-atomic="true">{{ figure.value }}</p>
          <p class="ck-small">{{ figure.note }}</p>
        </div>
      </div>
      <p v-if="work" class="ck-small" data-note="use">{{ work }}</p>

      <template v-if="curve">
        <h3>{{ curve.title }}</h3>
        <div class="ck-curve">
          <svg viewBox="0 0 100 100" preserveAspectRatio="none" role="img" :aria-label="curve.label">
            <polygon v-if="curve.today" class="ck-curve-today" :points="curve.today" />
            <polygon v-if="curve.added" class="ck-curve-added" :points="curve.added" />
            <polyline class="ck-curve-line" :points="curve.line" />
          </svg>
          <template v-for="mark in curve.marks" :key="mark.kind">
            <i class="ck-dot" :class="`ck-${mark.kind}`" :style="{ left: `${mark.x}%`, top: `${mark.y}%` }" aria-hidden="true" />
            <span
              class="ck-mark" :class="mark.above ? 'ck-above' : 'ck-below'" aria-hidden="true"
              :style="{ '--x': `${mark.x}%`, '--y': `${mark.y}%` }"
            ><b>{{ mark.value }}</b>{{ mark.label }}</span>
          </template>
        </div>
        <p class="ck-axis" aria-hidden="true">
          <span v-for="tick in curve.ticks" :key="tick.label" :class="{ 'ck-end': tick.at > 92 }" :style="{ '--x': `${tick.at}%` }">{{ tick.label }}</span>
        </p>
        <!-- On a narrow screen the labels would cross each other, so they stand below instead. -->
        <p class="pc-legend ck-curve-legend" aria-hidden="true">
          <span v-for="mark in curve.marks" :key="mark.kind" class="pc-key" :class="mark.kind === 'now' ? 'ck-key-always' : 'ck-key-sun'">{{ mark.value }} {{ mark.label }}</span>
        </p>
      </template>
      <p v-if="curtailed" class="ck-small" data-note="curtailed">{{ curtailed }}</p>
      <p v-if="result.curtailed_open" class="ck-small" data-note="curtailed_open">{{ t('check.what.curtailed_open') }}</p>
      <p v-if="selling" class="ck-small" data-note="mode">{{ t(`check.what.mode.${table.mode}`) }} {{ ask ? t('check.what.mode_ask') : '' }}</p>

      <template v-if="days">
        <h3 data-days>{{ days.title }}</h3>
        <p class="ck-small">{{ t('check.what.days_note') }}</p>
        <svg class="ck-days" :viewBox="`0 0 ${days.width} 100`" preserveAspectRatio="none" role="img" :aria-label="days.label">
          <rect v-for="bar in days.bars" :key="bar.key" :class="`ck-${bar.kind}`" :x="bar.x" :y="bar.y" width="0.72" :height="bar.height" />
          <line class="ck-today" x1="0" :x2="days.width" :y1="days.today" :y2="days.today" />
          <line v-if="days.more !== null" class="ck-bigger" x1="0" :x2="days.width" :y1="days.more" :y2="days.more" />
        </svg>
        <p class="ck-axis ck-months" aria-hidden="true"><span v-for="mark in days.months" :key="mark.left" :style="{ left: `${mark.left}%` }">{{ mark.label }}</span></p>
        <p class="pc-legend">
          <span class="pc-key ck-key-always">{{ t('check.what.fits') }}</span>
          <span v-if="days.more !== null" class="pc-key ck-key-sun">{{ t('check.what.fits_more', { kwh: decimal(kwh, 1) }) }}</span>
          <span class="pc-key ck-key-rest">{{ t('check.what.fits_not') }}</span>
        </p>
      </template>

      <CheckWhatIfChange v-if="change" :today="change.today" :after="change.after" :ageing="bigger" />
      <CheckWhatIfHow :span="span" :tariff="selected!" :named="selling" />
    </template>
    <CheckMarket v-if="report?.result && report.tariff.state !== 'needs_market' && !needs" />
  </article>
</template>
