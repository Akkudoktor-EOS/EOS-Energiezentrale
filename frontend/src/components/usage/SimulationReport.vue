<script setup lang="ts">
import { computed } from 'vue'
import KpiCards from '@/components/device/KpiCards.vue'
import CompareChart from '@/components/usage/CompareChart.vue'
import { useViewport } from '@/composables/useViewport'
import { useUsageStore } from '@/stores/usage'
import type { CompareHome } from '@/types/usage'
import { isNumber } from '@/utils/format'
import { COMPARE_COLORS, compareOf, createCompareCharts, type CompareBin } from '@/utils/simulationCharts'
import { slotsOf, type Slot } from '@/utils/usageCharts'

/**
 * Real operation beside the simulated home without control (savings.py): key figures, a table of
 * real, simulated and difference values, and charts per hour, day or month. All values come
 * from the backend; this view only formats and draws them.
 */
const store = useUsageStore()
const { host, text, period, report } = store
const { t, decimal } = host
const viewport = useViewport()
const charts = createCompareCharts(decimal)

const savings = computed(() => report.value?.savings ?? null)
const view = computed(() => savings.value?.compare ?? null)
/** Vehicle charging of the period, or null when no vehicle charged or reported a SoC. */
const vehicle = computed(() => {
  const value = view.value?.vehicle
  return value && (value.real_kwh > 0.001 || value.sim_kwh > 0.001 || isNumber(value.real_soc)) ? value : null
})
const bins = computed<readonly CompareBin[]>(() => savings.value?.bins ?? [])
const slots = computed(() => slotsOf(report.value, period.value, host.locale(), store.zone()))
const approx = computed(() => (savings.value?.estimated ? '≈ ' : ''))

const money = (value: number | null | undefined) => (isNumber(value) ? approx.value + text.money(value) : '—')
const energy = (value: number | null | undefined) => (isNumber(value) ? text.energy(value) : '—')
const percent = (value: number | null | undefined) => (isNumber(value) ? `${decimal(value, 0)} %` : '—')
const signed = (value: number, format: (amount: number) => string) => `${value > 0 ? '+' : value < 0 ? '−' : '±'}${format(Math.abs(value))}`

const cards = computed(() => {
  const value = savings.value
  const homes = view.value
  if (!value || !homes) return []
  return [
    { title: t('usage.simulation_cost_real'), value: money(homes.real.cost_eur), context: t('usage.simulation_cost_real_note') },
    { title: t('usage.simulation_cost_sim'), value: money(homes.sim.cost_eur), context: t('usage.simulation_cost_sim_note') },
    { title: t('usage.control_savings_total'), value: text.savingsText(value), context: t('usage.simulation_saving_note') },
    { title: t('usage.simulation_autarky'), value: percent(homes.real.autarky_percent), context: t('usage.simulation_vs', { value: percent(homes.sim.autarky_percent) }) },
  ]
})

type Row = { label: string; real: string; sim: string; diff: string; sum?: boolean }
/** Table rows: real, simulated and the difference real − simulated. */
const rows = computed<Row[]>(() => {
  const homes = view.value
  if (!homes) return []
  const kwh = (label: string, key: keyof CompareHome): Row => {
    const real = (homes.real[key] as number | undefined) ?? 0
    const sim = (homes.sim[key] as number | undefined) ?? 0
    return { label, real: energy(real), sim: energy(sim), diff: signed(real - sim, text.energy) }
  }
  const share = (label: string, key: 'autarky_percent' | 'self_consumption_percent'): Row => {
    const real = homes.real[key]
    const sim = homes.sim[key]
    return { label, real: percent(real), sim: percent(sim), diff: isNumber(real) && isNumber(sim) ? signed(real - sim, value => `${decimal(value, 0)} %`) : '—' }
  }
  const soc = (homes.real.soc ?? null) !== null || (homes.sim.soc ?? null) !== null
  const car = vehicle.value
  const cost = (label: string, real: number | null | undefined, sim: number): Row =>
    ({ label, real: money(real), sim: money(sim), diff: isNumber(real) ? signed(real - sim, text.money) : '—' })
  // Vehicle charging and the rest of the home are listed separately below the home totals.
  const split: Row[] = car && homes.other ? [
    { label: t('usage.simulation_vehicle_energy'), real: energy(car.real_kwh), sim: energy(car.sim_kwh), diff: signed(car.real_kwh - car.sim_kwh, text.energy) },
    ...(isNumber(car.real_soc) || isNumber(car.sim_soc)
      ? [{ label: t('usage.simulation_vehicle_soc'), real: percent(car.real_soc), sim: percent(car.sim_soc), diff: '' }] : []),
    cost(t('usage.simulation_vehicle_cost'), car.real_cost_eur, car.sim_cost_eur),
    cost(t('usage.simulation_other_cost'), homes.other.real_cost_eur, homes.other.sim_cost_eur),
  ] : []
  // The heat pump once the simulated home ran its normal twin (SG-Ready control).
  const heat = homes.heat
  const heatRows: Row[] = heat ? [
    { label: t('usage.simulation_heat_energy'), real: energy(heat.real_kwh), sim: energy(heat.sim_kwh), diff: signed(heat.real_kwh - heat.sim_kwh, text.energy) },
    cost(t('usage.simulation_heat_cost'), heat.real_cost_eur, heat.sim_cost_eur),
  ] : []
  return [
    { label: t('usage.simulation_pv'), real: energy(homes.pv_kwh), sim: energy(homes.pv_kwh), diff: '' },
    kwh(t('usage.simulation_load'), 'load_kwh'),
    kwh(t('usage.import'), 'import_kwh'),
    kwh(t('usage.feed_in'), 'export_kwh'),
    kwh(t('usage.simulation_charge'), 'charge_kwh'),
    kwh(t('usage.simulation_discharge'), 'discharge_kwh'),
    share(t('usage.simulation_autarky'), 'autarky_percent'),
    share(t('usage.simulation_self_consumption'), 'self_consumption_percent'),
    ...(soc ? [{ label: t('usage.simulation_soc_end'), real: percent(homes.real.soc), sim: percent(homes.sim.soc), diff: '' }] : []),
    ...split,
    ...heatRows,
    { label: t('usage.simulation_cost'), real: money(homes.real.cost_eur), sim: money(homes.sim.cost_eur), diff: signed(homes.real.cost_eur - homes.sim.cost_eur, text.money), sum: true },
  ]
})

/** The heat pump twin of the period: SG-Ready beside normal operation, or null without SG-Ready. */
const twin = computed(() => savings.value?.heat_twin ?? null)
const twinCards = computed(() => {
  const value = twin.value
  return value ? [{ title: t('usage.twin_saving'), value: money(value.saving_eur), context: percent(value.percent) }] : []
})
const twinRows = computed<Row[]>(() => {
  const value = twin.value
  if (!value) return []
  const kwh = (label: string, optimized: number, normal: number): Row =>
    ({ label, real: energy(optimized), sim: energy(normal), diff: signed(optimized - normal, text.energy) })
  return [
    kwh(t('usage.twin_energy'), value.optimized_kwh, value.normal_kwh),
    kwh(t('usage.twin_dhw'), value.optimized_dhw_kwh, value.normal_dhw_kwh),
    { label: t('usage.twin_cost'), real: money(value.optimized_eur), sim: money(value.comparison_eur), diff: signed(value.optimized_eur - value.comparison_eur, text.money), sum: true },
  ]
})
const twinNotes = computed(() => {
  const value = twin.value
  if (!value) return []
  return [
    t('usage.twin_measured', { energy: energy(value.measured_kwh) }),
    ...(isNumber(value.coverage) && value.coverage < 0.99 ? [t('usage.twin_coverage', { percent: percent(value.coverage * 100) })] : []),
    ...(value.uncalibrated ? [t('usage.twin_uncalibrated')] : []),
    t('usage.twin_note'),
  ]
})

/** Charts of the twin per hour, day or month; the day adds room and cylinder at the end of each hour. */
const optimized = t('usage.twin_optimized')
const normal = t('usage.twin_normal')
const measured = t('usage.twin_measured_label')
const twinOf = (bin: CompareBin) => bin.heat_twin ?? null
const twinCostChart = computed(() => (twin.value ? charts.bars(t('usage.twin_cost_chart'), bins.value, slots.value, [
  { label: optimized, color: COMPARE_COLORS.heat, value: bin => twinOf(bin)?.optimized_eur ?? null },
  { label: normal, color: COMPARE_COLORS.sim, value: bin => twinOf(bin)?.comparison_eur ?? null },
], (bin, slot) => line(slot, [`${optimized} ${money(twinOf(bin)?.optimized_eur)}`, `${normal} ${money(twinOf(bin)?.comparison_eur)}`,
  `${t('usage.twin_saving')} ${money(twinOf(bin)?.saving_eur)}`]), viewport.value, 2) : null))
const twinSavingChart = computed(() => (twin.value ? charts.lines(t('usage.twin_saving_chart'), bins.value, slots.value, [
  { label: t('usage.simulation_cumulative'), color: COMPARE_COLORS.saving, value: bin => twinOf(bin)?.cumulative_saving_eur ?? null },
], (bin, slot) => line(slot, [`${t('usage.simulation_cumulative')} ${money(twinOf(bin)?.cumulative_saving_eur)}`,
  `${t('usage.simulation_in_bin')} ${money(twinOf(bin)?.saving_eur)}`]), viewport.value, undefined, 2) : null))
const twinEnergyChart = computed(() => (twin.value ? charts.bars(t('usage.twin_energy_chart'), bins.value, slots.value, [
  { label: optimized, color: COMPARE_COLORS.heat, value: bin => twinOf(bin)?.optimized_kwh ?? null },
  { label: normal, color: COMPARE_COLORS.sim, value: bin => twinOf(bin)?.normal_kwh ?? null },
  { label: measured, color: COMPARE_COLORS.heatSim, value: bin => twinOf(bin)?.measured_kwh ?? null },
], (bin, slot) => {
  const value = twinOf(bin)
  return line(slot, [`${optimized} ${energy(value?.optimized_kwh)}`, `${normal} ${energy(value?.normal_kwh)}`, `${measured} ${energy(value?.measured_kwh)}`,
    `${t('usage.twin_dhw')} ${energy(value?.optimized_dhw_kwh)} / ${energy(value?.normal_dhw_kwh)}`])
}, viewport.value) : null))
type Place = 'room' | 'dhw'
const celsius = (value: number | null | undefined) => (isNumber(value) ? `${decimal(value, 1)} °C` : '—')
/** Temperatures at the end of each hour of the day, on an axis around their own range. */
function temperatureChart(place: Place, title: string) {
  if (!twin.value || period.value !== 'day') return null
  const key = (variant: 'normal' | 'optimized' | 'measured') => `${place}_${variant}` as const
  const value = (bin: CompareBin, variant: 'normal' | 'optimized' | 'measured') => twinOf(bin)?.temperatures?.[key(variant)] ?? null
  const values = bins.value.flatMap(bin => (['normal', 'optimized', 'measured'] as const).map(variant => value(bin, variant))).filter(isNumber)
  if (!values.length) return null
  const range: [number, number] = [Math.floor(Math.min(...values)) - 1, Math.ceil(Math.max(...values)) + 1]
  return charts.lines(title, bins.value, slots.value, [
    { label: optimized, color: COMPARE_COLORS.heat, value: bin => value(bin, 'optimized') },
    { label: normal, color: COMPARE_COLORS.sim, value: bin => value(bin, 'normal'), dashed: true },
    { label: measured, color: COMPARE_COLORS.real, value: bin => value(bin, 'measured') },
  ], (bin, slot) => line(slot, [`${optimized} ${celsius(value(bin, 'optimized'))}`, `${normal} ${celsius(value(bin, 'normal'))}`,
    `${measured} ${celsius(value(bin, 'measured'))}`]), viewport.value, range, 0)
}
const roomChart = computed(() => temperatureChart('room', t('usage.twin_room_chart')))
const dhwChart = computed(() => temperatureChart('dhw', t('usage.twin_dhw_chart')))
const twinLegends = computed(() => ({
  pair: [{ label: optimized, color: COMPARE_COLORS.heat }, { label: normal, color: COMPARE_COLORS.sim }],
  saving: [{ label: t('usage.simulation_cumulative'), color: COMPARE_COLORS.saving }],
  energy: [{ label: optimized, color: COMPARE_COLORS.heat }, { label: normal, color: COMPARE_COLORS.sim }, { label: measured, color: COMPARE_COLORS.heatSim }],
  temperature: [{ label: optimized, color: COMPARE_COLORS.heat }, { label: normal, color: COMPARE_COLORS.sim, dashed: true },
    { label: measured, color: COMPARE_COLORS.real }],
}))

const real = t('usage.simulation_real')
const sim = t('usage.simulation_sim')
const home = (bin: CompareBin) => compareOf(bin)
const line = (slot: Slot, parts: string[]) => [slot.label, ...parts].join(' · ')

const costChart = computed(() => charts.bars(t('usage.simulation_cost_chart'), bins.value, slots.value, [
  { label: real, color: COMPARE_COLORS.real, value: bin => bin.actual_eur },
  { label: sim, color: COMPARE_COLORS.sim, value: bin => bin.comparison_eur },
], (bin, slot) => line(slot, [`${real} ${money(bin.actual_eur)}`, `${sim} ${money(bin.comparison_eur)}`, `${t('usage.control_savings_total')} ${money(bin.saving_eur)}`]),
viewport.value, 2))

const savingChart = computed(() => charts.lines(t('usage.simulation_saving_chart'), bins.value, slots.value, [
  { label: t('usage.simulation_cumulative'), color: COMPARE_COLORS.saving, value: bin => bin.cumulative_saving_eur ?? null },
], (bin, slot) => line(slot, [`${t('usage.simulation_cumulative')} ${money(bin.cumulative_saving_eur)}`, `${t('usage.simulation_in_bin')} ${money(bin.saving_eur)}`]),
viewport.value, undefined, 2))

const gridChart = computed(() => charts.bars(t('usage.simulation_grid_chart'), bins.value, slots.value, [
  { label: `${t('usage.import')} · ${real}`, color: COMPARE_COLORS.import, value: bin => home(bin)?.real.import_kwh ?? null },
  { label: `${t('usage.import')} · ${sim}`, color: COMPARE_COLORS.importSim, value: bin => home(bin)?.sim.import_kwh ?? null },
  { label: `${t('usage.feed_in')} · ${real}`, color: COMPARE_COLORS.export, value: bin => -(home(bin)?.real.export_kwh ?? 0) },
  { label: `${t('usage.feed_in')} · ${sim}`, color: COMPARE_COLORS.exportSim, value: bin => -(home(bin)?.sim.export_kwh ?? 0) },
], (bin, slot) => {
  const value = home(bin)
  return line(slot, [`${t('usage.import')} ${energy(value?.real.import_kwh)} / ${energy(value?.sim.import_kwh)}`,
    `${t('usage.feed_in')} ${energy(value?.real.export_kwh)} / ${energy(value?.sim.export_kwh)}`, t('usage.simulation_real_sim')])
}, viewport.value))

// The day shows the battery SoC at the end of each hour; months and years the discharged energy.
const batteryChart = computed(() => (period.value === 'day'
  ? charts.lines(t('usage.simulation_soc_chart'), bins.value, slots.value, [
    { label: real, color: COMPARE_COLORS.battery, value: bin => home(bin)?.real.soc ?? null },
    { label: sim, color: COMPARE_COLORS.sim, value: bin => home(bin)?.sim.soc ?? null, dashed: true },
  ], (bin, slot) => line(slot, [`${real} ${percent(home(bin)?.real.soc)}`, `${sim} ${percent(home(bin)?.sim.soc)}`]), viewport.value, [0, 100], 0)
  : charts.bars(t('usage.simulation_discharge_chart'), bins.value, slots.value, [
    { label: real, color: COMPARE_COLORS.battery, value: bin => home(bin)?.real.discharge_kwh ?? null },
    { label: sim, color: COMPARE_COLORS.sim, value: bin => home(bin)?.sim.discharge_kwh ?? null },
  ], (bin, slot) => line(slot, [`${real} ${energy(home(bin)?.real.discharge_kwh)}`, `${sim} ${energy(home(bin)?.sim.discharge_kwh)}`]), viewport.value)))

// Charged energy of both vehicles as bars, their SoC at the end of each slot as lines (right axis).
const vehicleChart = computed(() => (vehicle.value ? charts.combo(t('usage.simulation_vehicle_chart'), bins.value, slots.value, [
  { label: `${t('usage.simulation_vehicle_charged')} · ${real}`, color: COMPARE_COLORS.car, value: bin => bin.car_actual_kwh },
  { label: `${t('usage.simulation_vehicle_charged')} · ${sim}`, color: COMPARE_COLORS.carSim, value: bin => bin.car_baseline_kwh },
], [
  { label: `SoC · ${real}`, color: COMPARE_COLORS.car, value: bin => home(bin)?.vehicle?.real_soc ?? null },
  { label: `SoC · ${sim}`, color: COMPARE_COLORS.sim, value: bin => home(bin)?.vehicle?.sim_soc ?? null, dashed: true },
], (bin, slot) => {
  const car = home(bin)?.vehicle
  return line(slot, [`${t('usage.simulation_vehicle_charged')} ${energy(bin.car_actual_kwh)} / ${energy(bin.car_baseline_kwh)}`,
    `SoC ${percent(car?.real_soc)} / ${percent(car?.sim_soc)}`, t('usage.simulation_real_sim')])
}, viewport.value) : null))

const legends = computed(() => ({
  pair: [{ label: real, color: COMPARE_COLORS.real }, { label: sim, color: COMPARE_COLORS.sim }],
  saving: [{ label: t('usage.simulation_cumulative'), color: COMPARE_COLORS.saving }],
  grid: [
    { label: `${t('usage.import')} · ${real}`, color: COMPARE_COLORS.import },
    { label: `${t('usage.import')} · ${sim}`, color: COMPARE_COLORS.importSim },
    { label: `${t('usage.feed_in')} · ${real}`, color: COMPARE_COLORS.export },
    { label: `${t('usage.feed_in')} · ${sim}`, color: COMPARE_COLORS.exportSim },
  ],
  battery: [{ label: real, color: COMPARE_COLORS.battery }, { label: sim, color: COMPARE_COLORS.sim, dashed: period.value === 'day' }],
  vehicle: [
    { label: `${t('usage.simulation_vehicle_charged')} · ${real}`, color: COMPARE_COLORS.car },
    { label: `${t('usage.simulation_vehicle_charged')} · ${sim}`, color: COMPARE_COLORS.carSim },
    { label: `SoC · ${real}`, color: COMPARE_COLORS.car, dashed: false },
    { label: `SoC · ${sim}`, color: COMPARE_COLORS.sim, dashed: true },
  ],
}))
const hint = computed(() => t('usage.simulation_hint'))
const virtualPrice = computed(() => {
  const value = view.value?.sim
  return value && (value.discharge_kwh ?? 0) > 0.001 && isNumber(value.battery_eur)
    ? t('usage.simulation_virtual_battery', { energy: energy(value.discharge_kwh), cost: money(value.battery_eur) })
    : ''
})
</script>

<template>
  <div id="simulation-report">
    <p v-if="!savings || !view" class="empty-state">{{ t('usage.simulation_empty') }}</p>
    <template v-else>
      <KpiCards :cards="cards" />
      <section class="plan-panel">
        <div class="panel-heading"><h2>{{ t('usage.simulation_table') }}</h2></div>
        <div class="compare-table" role="table" :aria-label="t('usage.simulation_table')">
          <div class="compare-row head" role="row">
            <span role="columnheader"></span><span role="columnheader">{{ real }}</span><span role="columnheader">{{ sim }}</span><span role="columnheader">{{ t('usage.simulation_diff') }}</span>
          </div>
          <div v-for="(row, index) in rows" :key="index" class="compare-row" :class="{ sum: row.sum }" role="row">
            <span role="rowheader">{{ row.label }}</span><span class="num" role="cell">{{ row.real }}</span><span class="num" role="cell">{{ row.sim }}</span><span class="num dim" role="cell">{{ row.diff }}</span>
          </div>
        </div>
        <p v-if="virtualPrice" class="footnote">{{ virtualPrice }}</p>
        <p v-if="savings.vehicle_pending" class="footnote">{{ t('usage.simulation_vehicle_pending') }}</p>
      </section>
      <section v-if="twin" class="plan-panel">
        <div class="panel-heading"><h2>{{ t('usage.twin_title') }}</h2></div>
        <KpiCards :cards="twinCards" />
        <div class="compare-table" role="table" :aria-label="t('usage.twin_title')">
          <div class="compare-row head" role="row">
            <span role="columnheader"></span><span role="columnheader">{{ t('usage.twin_optimized') }}</span><span role="columnheader">{{ t('usage.twin_normal') }}</span><span role="columnheader">{{ t('usage.simulation_diff') }}</span>
          </div>
          <div v-for="(row, index) in twinRows" :key="index" class="compare-row" :class="{ sum: row.sum }" role="row">
            <span role="rowheader">{{ row.label }}</span><span class="num" role="cell">{{ row.real }}</span><span class="num" role="cell">{{ row.sim }}</span><span class="num dim" role="cell">{{ row.diff }}</span>
          </div>
        </div>
        <p v-for="(note, index) in twinNotes" :key="index" class="footnote">{{ note }}</p>
        <div class="chart-panel compare-charts twin-charts">
          <CompareChart v-if="twinCostChart" :model="twinCostChart" :legend="twinLegends.pair" :hint="hint" />
          <CompareChart v-if="twinSavingChart" :model="twinSavingChart" :legend="twinLegends.saving" :hint="hint" />
          <CompareChart v-if="twinEnergyChart" :model="twinEnergyChart" :legend="twinLegends.energy" :hint="hint" />
          <CompareChart v-if="roomChart" :model="roomChart" :legend="twinLegends.temperature" :hint="hint" />
          <CompareChart v-if="dhwChart" :model="dhwChart" :legend="twinLegends.temperature" :hint="hint" />
        </div>
      </section>
      <section class="chart-panel compare-charts">
        <CompareChart v-if="costChart" :model="costChart" :legend="legends.pair" :hint="hint" />
        <CompareChart v-if="savingChart" :model="savingChart" :legend="legends.saving" :hint="hint" />
        <CompareChart v-if="gridChart" :model="gridChart" :legend="legends.grid" :hint="hint" />
        <CompareChart v-if="batteryChart" :model="batteryChart" :legend="legends.battery" :hint="hint" />
        <CompareChart v-if="vehicleChart" :model="vehicleChart" :legend="legends.vehicle" :hint="hint" />
      </section>
      <p class="footnote">{{ t('usage.simulation_note') }}</p>
    </template>
  </div>
</template>
