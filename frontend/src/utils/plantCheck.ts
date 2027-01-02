/** Wording of the plant check page: the backend finds and calculates, this only formats. */
import type { Host } from '@/types/host'
import type { CheckItem, CheckPotential, CheckState, CheckSystem, CheckTip, CurtailedWhy } from '@/types/plantCheck'
import type { CheckFinding } from '@/types/status'
import { createMeasurementCheck } from '@/utils/measurementCheck'
import { roundedAbout } from '@/utils/whatIf'

export interface CheckRow {
  readonly title: string
  readonly text: string
}

/** The money of a saving, or the energy when there is no price. */
export interface CheckValue {
  readonly value: string
  readonly note: string
}

const MEASUREMENTS = new Set(['M1', 'M2'])
/** Findings of one system that the check of the measurements does not know. */
const STORAGE = new Set(['storage_in_yield', 'storage_on_meter'])
const STATES: readonly CheckState[] = ['ok', 'warning', 'info', 'unknown']

/** A further sentence of a finding, shown when the backend says it applies. */
const HINTS = [
  ['causes', 'plant_check.causes_hint'],
  ['limited', 'plant_check.limited_hint'],
  ['storage_gone', 'plant_check.storage_gone_hint'],
  ['snow', 'plant_check.snow_hint'],
  ['heating', 'plant_check.heating_hint'],
  ['curtailed', 'plant_check.curtailed_hint'],
  ['inverter_hint', 'plant_check.inverter_hint'],
  ['load_unused', 'plant_check.load_unused_hint'],
  ['solar_unused', 'plant_check.solar_unused_hint'],
  ['curtailed_whole', 'plant_check.curtailed.whole_hint'],
  ['curtailed_part', 'plant_check.curtailed.part_hint'],
  ['curtailed_money', 'plant_check.curtailed.money_hint'],
  ['curtailed_storage', 'plant_check.curtailed.storage_hint'],
] as const

/** The same formula as in the backend: watts × 8.76 × share from the grid × price, shown as a range. */
export function savingOf(potential: Extract<CheckPotential, { state: 'tip' }>, watts: number) {
  const kwh = watts * 8.76
  const { share, price, spread } = potential
  if (share === null || price === null) return { kwh: Math.round(kwh), low: null, high: null }
  const money = kwh * share * price
  return { kwh: Math.round(kwh), low: Math.round(money * (1 - spread)), high: Math.round(money * (1 + spread)) }
}

export function createPlantCheckTexts(host: Host) {
  const { t, decimal } = host
  const measurement = createMeasurementCheck(host)
  const date = (value: string, options: Intl.DateTimeFormatOptions) =>
    new Intl.DateTimeFormat(host.locale(), { timeZone: 'UTC', ...options }).format(new Date(`${value}T12:00:00Z`))
  const day = (value: string) => {
    const year = new Date(host.now()).getUTCFullYear()
    return date(value, { day: 'numeric', month: 'long', ...(Number(value.slice(0, 4)) === year ? {} : { year: 'numeric' }) })
  }
  const shortDay = (value: string) => date(value, { day: 'numeric', month: 'short' })
  const month = (value: string) => date(value, { month: 'short' })
  /** From the first to the last day, as short as the language allows: "17.–31. August". */
  const days = (from: string, to: string) => {
    const year = new Date(host.now()).getUTCFullYear()
    return new Intl.DateTimeFormat(host.locale(), {
      timeZone: 'UTC', day: 'numeric', month: 'long', ...(Number(from.slice(0, 4)) === year ? {} : { year: 'numeric' }),
    }).formatRange(new Date(`${from}T12:00:00Z`), new Date(`${to}T12:00:00Z`))
  }
  const number = (item: CheckItem, key: string, digits = 0) => decimal(Number(item.numbers[key] ?? 0), digits)
  const about = (value: unknown) => decimal(roundedAbout(Number(value ?? 0)), 0)
  const money = (numbers: CheckTip['numbers']) =>
    typeof numbers['eur_low'] === 'number'
      ? t('plant_check.range', { low: decimal(numbers['eur_low'] ?? 0, 0), high: decimal(numbers['eur_high'] ?? 0, 0) })
      : t('plant_check.kwh', { kwh: decimal(numbers['kwh'] ?? 0, 0) })

  /** The numbers of a finding as they are named in its text. */
  function values(item: CheckItem): Record<string, string> {
    const name = item.subject
    if (item.check === 'D13') {
      return {
        name,
        period: item.numbers['whole_year'] === true
          ? t('plant_check.curtailed.year') : t('plant_check.curtailed.since', { day: day(String(item.numbers['from'])) }),
        days: number(item, 'days'),
        kwh: about(item.numbers['kwh']),
        unwanted: about(item.numbers['unwanted_kwh']),
        eur: about(item.numbers['eur']),
        recent_days: number(item, 'recent_days'),
        recent_kwh: about(item.numbers['recent_kwh']),
        blind_days: number(item, 'blind_days'),
      }
    }
    switch (item.code) {
      case 'no_yield':
        return { name, since: day(String(item.numbers['since'])), before: number(item, 'before_kwh', 1) }
      case 'gap_daily':
        return { name, start: String(item.numbers['start']), end: String(item.numbers['end']), days: number(item, 'days') }
      case 'drops':
        return { name, count: number(item, 'count'), minutes: number(item, 'minutes'), longest: number(item, 'longest') }
      case 'yield_drop':
        return {
          name,
          since: day(String(item.numbers['since'])),
          percent: decimal(100 * Number(item.numbers['share'] ?? 0), 0),
          before: number(item, 'before_kwh', 1),
          after: number(item, 'after_kwh', 1),
          partner: String(item.numbers['partner']),
          limit: number(item, 'limit_kw', 1),
        }
      case 'storage_in_yield':
      case 'storage_on_meter':
        return {
          name,
          days: number(item, 'days'),
          peak: number(item, 'peak_kw', 1),
          rated: number(item, 'rated_kw', 1),
          until: item.numbers['until'] ? day(String(item.numbers['until'])) : '',
        }
      case 'peak_high':
        return { name, measured: number(item, 'peak_kw', 1), rated: number(item, 'rated_kw', 1), since: day(String(item.numbers['since'])) }
      case 'peak_low':
        return { name, measured: number(item, 'peak_kw', 1), rated: number(item, 'rated_kw', 1) }
      case 'baseload_up':
        return { now: number(item, 'now_w'), before: number(item, 'before_w'), delta: number(item, 'delta_w') }
      case 'standby_import':
        return { watts: number(item, 'watts'), nights: number(item, 'nights'), hours: number(item, 'hours') }
      case 'meters_double':
      case 'meters_mixed':
      case 'meters_outdated':
      case 'meters_missing':
      case 'meters_own_sensor': {
        const energies = item.numbers['energies']
        return { energies: (Array.isArray(energies) ? energies : []).map(energy => t(`meters.name_${energy}`)).join(', ') }
      }
      default:
        return { name }
    }
  }

  const compareNames = [t('plant_check.before'), t('plant_check.last_week')] as const
  const words = {
    light: t('plant_check.light'),
    dark: t('plant_check.dark'),
    kwhDay: t('plant_check.kwh_day'),
    weekBest: t('plant_check.week_best'),
    nightDraw: t('plant_check.nights_legend'),
    axisStart: t('plant_check.axis_start'),
    unwanted: t('plant_check.curtailed.unwanted'),
    meant: t('plant_check.curtailed.meant'),
    kwhWeek: t('plant_check.curtailed.kwh_week'),
    times: t('plant_check.curtailed.times'),
  }

  return {
    day,
    shortDay,
    month,
    number: decimal,
    words,
    compareNames,
    dayValue: (value: string, light: number, dark: number) =>
      t('plant_check.day_value', { day: day(value), light: decimal(light, 1), dark: decimal(dark, 1) }),
    weekValue: (monday: string, value: number | null) =>
      value === null
        ? t('plant_check.week_empty', { day: day(monday) })
        : t('plant_check.week_value', { day: day(monday), value: decimal(value, 1) }),
    entryLine: (entered: number) => t('plant_check.entry_line', { value: decimal(entered, 1) }),
    nightValue: (evening: string, watts: number | null) =>
      watts === null
        ? t('plant_check.night_empty', { day: day(evening) })
        : t('plant_check.night_value', { day: day(evening), value: decimal(watts, 0) }),
    curtailedValue: (monday: string, unwanted: number, meant: number) =>
      t('plant_check.curtailed.week', { day: day(monday), unwanted: decimal(unwanted, 0), meant: decimal(meant, 0) }),
    /** A time in which the system was curtailed: when, how much and why nothing took the power. */
    curtailedTime: (time: { from: string, to: string, kwh: number, why: CurtailedWhy }) => ({
      key: time.from,
      days: days(time.from, time.to),
      kwh: t('plant_check.kwh', { kwh: about(time.kwh) }),
      why: t(`plant_check.curtailed.why.${time.why}`),
    }),
    /** What the picture of a finding shows, for screen readers. */
    chartLabel(item: CheckItem): string {
      const chart = item.chart
      if (!chart) return ''
      if (chart.type === 'gap') {
        return t('plant_check.gap_label', { start: String(item.numbers['start']), end: String(item.numbers['end']) })
      }
      if (chart.type === 'curtailed') {
        const highest = Math.max(...chart.values.map(([, unwanted, meant]) => unwanted + meant), 0)
        return t('plant_check.curtailed.label', { max: decimal(highest, 0) })
      }
      if (chart.type === 'nights') {
        const highest = Math.max(...chart.values.map(([, watts]) => watts ?? 0), 0)
        return t('plant_check.nights_label', { count: chart.values.length, max: decimal(highest, 0) })
      }
      if (chart.type === 'days') {
        if (item.code === 'no_yield' && chart.split) {
          return t('plant_check.stopped_label', { since: day(chart.split), before: number(item, 'before_kwh', 1) })
        }
        if (item.code === 'yield_drop' && chart.split) {
          return t('plant_check.days_label', {
            since: day(chart.split), before: number(item, 'before_kwh', 1), after: number(item, 'after_kwh', 1),
          })
        }
        const first = chart.values[0]?.[0]
        const last = chart.values[chart.values.length - 1]?.[0]
        return t('plant_check.storage_label', { from: first ? day(first) : '', to: last ? day(last) : '' })
      }
      if (chart.type === 'weeks') {
        const highest = Math.max(...chart.values.map(([, value]) => value ?? 0), 0)
        return t('plant_check.weeks_label', { max: decimal(highest, 1), entered: decimal(chart.entered, 1) })
      }
      return t('plant_check.compare_label', {
        first: compareNames[0], first_value: decimal(chart.entered, 0),
        second: compareNames[1], second_value: decimal(chart.measured, 0), unit: chart.unit,
      })
    },
    finding(item: CheckItem): CheckRow {
      if (MEASUREMENTS.has(item.check) && !STORAGE.has(item.code)) {
        const fields = item.numbers['fields']
        const found: CheckFinding = {
          code: item.code,
          severity: item.severity,
          fields: Array.isArray(fields) ? fields.map(String) : [],
          numbers: { mean_w: Number(item.numbers['mean_w'] ?? 0) },
        }
        return { title: t(`plant_check.title_of.${item.code === 'pv_at_night' ? 'pv_at_night' : 'measurement'}`), text: measurement.line(found) }
      }
      const context = values(item)
      const hints = HINTS.filter(([flag]) => item.numbers[flag] === true).map(([, key]) => t(key, context))
      // A stopped system whose values stopped coming too is worded for that.
      const text = item.numbers['silent'] === true ? `${item.code}_silent` : item.code
      return {
        title: t(`plant_check.title_of.${item.code}`, context),
        text: [t(`plant_check.text_of.${text}`, context), ...hints].join(' '),
      }
    },
    /** Name and short result of a check that is in order or could not be done. */
    state(item: CheckItem): CheckRow {
      const context: Record<string, string> = { name: item.subject }
      for (const key of ['producers', 'watts', 'sensors']) {
        if (typeof item.numbers[key] === 'number') context[key] = decimal(Number(item.numbers[key]), 0)
      }
      return {
        title: t(`plant_check.check.${item.check}`),
        text: t(`plant_check.${item.state === 'ok' ? 'ok' : 'unknown'}.${item.code}`, context),
      }
    },
    /** The line at the top: how many things to look at. */
    headline(warnings: number, checked: boolean): string {
      if (!checked) return t('plant_check.headline_unchecked')
      if (!warnings) return t('plant_check.headline_none')
      return warnings === 1 ? t('plant_check.headline_one') : t('plant_check.headline', { count: warnings })
    },
    /** The states that occur, with their number. */
    legend(counts: Partial<Readonly<Record<CheckState, number>>>) {
      return STATES.filter(state => (counts[state] ?? 0) > 0)
        .map(state => ({ state, text: t(`plant_check.legend.${state}`, { count: counts[state] ?? 0 }) }))
    },
    money,
    largest(tip: CheckTip): CheckValue {
      return {
        value: money(tip.numbers),
        note: tip.code === 'standby'
          ? t('plant_check.year_with', { watts: decimal(tip.numbers['watts'] ?? 0, 0) })
          : t('plant_check.year'),
      }
    },
    /** The card of one system: its sum, the text of its state and what its bars show. */
    system(card: CheckSystem, shortOf: string) {
      const known = card.months.filter(([, value]) => value !== null)
      const total = card.total_kwh === null
        ? t('plant_check.system_empty')
        : t(known.length === 1 ? 'plant_check.system_total_one' : 'plant_check.system_total', {
          kwh: decimal(card.total_kwh, 0), months: known.length,
        })
      const state = shortOf || t(card.state === 'unknown' ? 'plant_check.system_unknown' : 'plant_check.system_ok')
      const top = Math.max(...known.map(([, value]) => value ?? 0), 0) || 1
      const bars = card.months.map(([start, value]) => ({
        key: start,
        height: value === null ? '0' : `${Math.round((100 * value) / top)}%`,
        title: value === null
          ? t('plant_check.month_empty', { month: date(start, { month: 'long', year: 'numeric' }) })
          : t('plant_check.month_value', { month: date(start, { month: 'long', year: 'numeric' }), kwh: decimal(value, 0) }),
      }))
      return {
        total,
        stateText: state,
        bars,
        label: t('plant_check.month_label', { name: card.name, values: bars.map(bar => bar.title).join(', ') }),
      }
    },
    shortOf: (item: CheckItem) => t(`plant_check.short_of.${item.code}`),
  }
}

export type PlantCheckTexts = ReturnType<typeof createPlantCheckTexts>
