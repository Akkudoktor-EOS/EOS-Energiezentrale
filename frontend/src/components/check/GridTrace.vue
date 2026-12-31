<script setup lang="ts">
import { computed } from 'vue'
import { useHost, useSnapshot } from '@/composables/useHost'
import { createFormat } from '@/utils/format'
import type { GridHistory, GridPoint } from '@/types/gridObservation'

const props = defineProps<{ report: GridHistory; point: GridPoint; stamp: string; level: string }>()
const host = useHost()
const snapshot = useSnapshot()
const { t } = host
const format = createFormat(host, () => snapshot.value.zone)
const cal = computed(() => props.report.calibration)
const adjusted = computed(() => cal.value.status === 'ready')
const used = computed(() => adjusted.value ? props.point.corrected : props.point.mean)
const readings = computed(() => props.point.readings ?? [])
const n = (v: number, digits = 6) => host.decimal(v, digits).replace(/^-/, '−')
const unit = (v: number | null | undefined, symbol: string, digits = 6) =>
  v == null ? '—' : n(v, digits) + ' ' + symbol
const volts = (v: number | null | undefined) => unit(v, 'V')
const paired = (fraction: number | null | undefined) => fraction == null ? '—' : unit(fraction * 100, '%', 2)
const clock = (i: number) => format.date(Date.parse(props.point.time) + 300_000 * i, { hour: '2-digit', minute: '2-digit' })
const source = (id: string) => props.report.sensors.find(s => s.id === id)?.name ?? id
const rows = computed(() => props.report.voltages.map((id, i) => {
  const values = readings.value.map(s => s.volts[i] ?? null)
  const mean = values.length === 3 && values.every(v => v !== null)
    ? values.reduce((a, b) => a + b, 0) / 3 : null
  return { id, values, mean }
}))
const steps = computed(() => readings.value.map(s => {
  const values = s.volts.filter((v): v is number => v !== null)
  const mean = values.length === rows.value.length && values.length
    ? values.reduce((a, b) => a + b, 0) / values.length : null
  const delta = s.power != null && cal.value.slope != null ? s.power * cal.value.slope / 1000 : null
  return { mean, delta, corrected: mean != null && delta != null ? mean + delta : null }
}))
const shift = computed(() => props.point.power != null && cal.value.slope != null
  ? props.point.power * cal.value.slope / 1000 : null)
const signed = (v: number | null) => v == null ? '—' : (v >= .0005 ? '+' : '') + n(Math.round(v * 1000) / 1000 || 0, 3)
const quantity = (v: number | null) => v == null ? '—' : n(v, 3)
const validation = computed(() => {
  const { before, after } = cal.value
  return before != null && before > 0 && after != null ? (1 - after / before) * 100 : null
})
const span = computed(() => {
  const history = props.report.history
  if (history.length !== 672) return ''
  const stamp = (value: string) => format.date(Date.parse(value),
    { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', timeZoneName: 'short' })
  return stamp(history[0]!.time) + ' – ' + stamp(history[576]!.time)
})
// Present the backend's decision, preserving the strict outer comparisons even for ties.
const bands = computed(() => {
  if (props.report.limits.length !== 4) return []
  const [a, b, c, d] = props.report.limits.map(volts)
  return [
    { index: -2, label: '−2', rule: 'U < ' + a },
    { index: -1, label: '−1', rule: a + ' ≤ U < ' + b },
    { index: 0, label: '0', rule: b + ' ≤ U ≤ ' + c },
    { index: 1, label: '+1', rule: c + ' < U ≤ ' + d },
    { index: 2, label: '+2', rule: 'U > ' + d },
  ]
})
const verdict = computed(() => {
  const rule = bands.value.find(b => b.index === props.point.index)
  if (used.value == null) return t('grid.gap')
  if (!rule) return t('grid.missing')
  return rule.rule.replace('U', volts(used.value)) + '  →  ' + props.level
})
</script>

<template>
  <details class="cg-trace cg-details" data-grid-trace>
    <summary>{{ t('grid.trace') }} · {{ t('grid.inputs') }}</summary>
    <div class="cg-row">
      <strong v-if="adjusted">U₀ = (U₁ + U₂ + U₃) / 3 + k × P</strong>
      <time :datetime="point.time">{{ stamp }}</time>
    </div>
    <p v-if="!adjusted">{{ t('grid.excluded') }} {{ t('grid.cal.' + cal.status) }}</p>
    <details class="cg-details" open>
      <summary>1 · {{ t('grid.inputs') }} · {{ report.voltages.length }}/3</summary>
      <p><b>{{ t('grid.origin') }}</b> · Home Assistant · 3 × 5 min</p>
      <div v-if="readings.length === 3" class="cg-scroll">
        <table>
          <caption>{{ t('grid.bins') }}</caption>
          <thead><tr>
            <th scope="col">{{ t('grid.source') }}</th>
            <th v-for="i in 3" :key="i" scope="col">{{ clock(i - 1) }}</th>
            <th scope="col">Ø 15 min</th>
          </tr></thead>
          <tbody>
            <tr v-for="(row, i) in rows" :key="row.id">
              <th scope="row">U{{ i + 1 }} · V</th>
              <td v-for="(v, j) in row.values" :key="j">{{ v == null ? '—' : n(v, 3) }}</td>
              <td>{{ row.mean == null ? '—' : n(row.mean, 3) }}</td>
            </tr>
            <tr>
              <th scope="row">P · W</th>
              <td v-for="(s, j) in readings" :key="j">{{ s.power == null ? '—' : n(s.power, 2) }}</td>
              <td>{{ point.power == null ? '—' : n(point.power, 2) }}</td>
            </tr>
            <tr v-if="report.frequency_sensors?.length">
              <th scope="row">f · Hz</th>
              <td v-for="(sample, j) in readings" :key="j">{{ quantity(sample.frequency ?? null) }}</td>
              <td>{{ quantity(point.frequency ?? null) }}</td>
            </tr>
          </tbody>
          <tfoot v-if="adjusted">
            <tr class="cg-raw-text"><th scope="row">Ø U · V</th>
              <td v-for="(sample, j) in steps" :key="j">{{ quantity(sample.mean) }}</td>
              <td>{{ quantity(point.mean) }}</td>
            </tr>
            <tr><th scope="row">k × P · V</th>
              <td v-for="(sample, j) in steps" :key="j">{{ signed(sample.delta) }}</td>
              <td>{{ signed(shift) }}</td>
            </tr>
            <tr class="cg-clean-text"><th scope="row">U₀ · V</th>
              <td v-for="(sample, j) in steps" :key="j">{{ quantity(sample.corrected) }}</td>
              <td>{{ quantity(point.corrected) }}</td>
            </tr>
          </tfoot>
        </table>
      </div>
      <p v-else>{{ t('grid.no_bins') }}</p>
      <div v-for="(id, i) in report.voltages" :key="id" class="cg-source">
        <b>U{{ i + 1 }}</b><span>{{ source(id) }} <small v-if="source(id) !== id">{{ id }}</small></span>
      </div>
      <div class="cg-source">
        <b>P</b><span>{{ report.grid_entity || t('grid.none') }} <small>{{ t('grid.sign') }}
          <template v-if="report.grid_factor === -1"> · {{ t('grid.flipped') }}</template></small></span>
      </div>
      <p>{{ t('grid.average') }}</p>
      <div class="cg-formula" v-if="adjusted && point.mean != null">
        ({{ rows.map(row => quantity(row.mean)).join(' + ') }}) / 3 ≈ {{ volts(point.mean) }}
      </div>
    </details>
    <details v-if="adjusted || (cal.status !== 'phases' && cal.status !== 'power')" class="cg-details" open>
      <summary>2 · {{ t('grid.correction') }}</summary>
      <p v-if="adjusted" data-adjustment>
        {{ t('grid.effect') }}<br>
        <span v-if="point.power != null && point.mean != null && cal.slope != null" class="cg-formula">
          <span>{{ unit(cal.slope, 'V/kW') }} × ({{ unit(point.power / 1000, 'kW') }}) ≈ <b>{{ signed(shift) }} V</b></span>
          <strong>U₀ ≈ {{ volts(point.mean) }} {{ shift != null && shift < 0 ? '−' : '+' }}
            {{ volts(Math.abs(shift ?? 0)) }} ≈ {{ volts(point.corrected) }}</strong>
        </span>
        <strong v-else>{{ t('grid.gap') }}</strong>
      </p>
      <p v-if="cal.candidate != null" data-k>
        <strong>{{ t('grid.factor') }} · {{ unit(cal.candidate, 'V/kW') }}</strong><br>
        {{ t('grid.iqr') }} · {{ unit(cal.q25, 'V/kW', 4) }} – {{ unit(cal.q75, 'V/kW', 4) }}
      </p>
      <p v-if="cal.before != null && cal.after != null">
        {{ t('grid.jump') }}
        <strong v-if="validation !== null"> · {{ t('grid.reduction') }} {{ unit(validation, '%', 2) }}</strong>
        <span class="cg-jump">{{ t('grid.before') }}<i :style="{ width: 100 * cal.before / Math.max(cal.before, cal.after, 1e-9) + '%' }" />{{ unit(cal.before, 'V', 4) }}</span>
        <span class="cg-jump">{{ t('grid.after') }}<i :style="{ width: 100 * cal.after / Math.max(cal.before, cal.after, 1e-9) + '%' }" />{{ unit(cal.after, 'V', 4) }}</span>
      </p>
      <details class="cg-details" data-validation>
        <summary>{{ t('grid.validation') }}</summary>
        <p>{{ t('grid.fit') }}</p>
        <p v-if="cal.example" data-example>
          {{ t('grid.example') }}<br>
          −({{ unit(cal.example.delta_v, 'V') }}) / ({{ unit(cal.example.delta_kw, 'kW') }}) ≈
          {{ unit(cal.example.slope, 'V/kW') }}
        </p>
        <div data-factors>
          <p>{{ t('grid.training') }} · {{ cal.learn_count }} (min. 20)
            <span v-if="cal.learn_up != null"> · ↑ {{ cal.learn_up }} ↓ {{ cal.learn_down }}</span>
            · {{ t('grid.pairs') }} {{ paired(cal.learn_coverage) }}</p>
          <p>{{ t('grid.testing') }} · {{ cal.test_count }} (min. 10)
            <span v-if="cal.test_up != null"> · ↑ {{ cal.test_up }} ↓ {{ cal.test_down }}</span>
            · {{ t('grid.pairs') }} {{ paired(cal.test_coverage) }}</p>
        </div>
      </details>
    </details>
    <details class="cg-details" open>
      <summary>{{ adjusted || (cal.status !== 'phases' && cal.status !== 'power') ? '3' : '2' }} · {{ t('grid.limits') }} · {{ report.reference_count }}/576</summary>
      <p>{{ t(adjusted ? 'grid.rank_clean' : 'grid.rank_raw') }}</p>
      <div class="cg-verdict" data-verdict>{{ verdict }}</div>
      <p v-if="span">{{ span }}</p>
      <div v-for="band in bands" :key="band.index" class="cg-band" :data-rule="band.index"
        :aria-current="band.index === point.index ? 'true' : undefined">
        <b>{{ band.label }}</b><span>{{ band.rule }}</span><b v-if="band.index === point.index">✓</b>
      </div>
      <p v-if="!bands.length">{{ t('grid.noref') }}</p>
      <p>{{ t('grid.ranks') }}</p>
      <p>{{ t('grid.explain') }}</p>
    </details>
  </details>
</template>
