/**
 * Numeric source diagnostics of the settings: the backend supplies values, ages and the balance
 * rule; the browser shows them as tables and as an aligned plain-text report.
 */
import type { Host } from '@/types/host'
import type { MeasurementCheck } from '@/types/status'
import { createMeasurementCheck } from '@/utils/measurementCheck'
import { isNumber } from '@/utils/format'

export interface DiagnosticSource {
  readonly key: string
  readonly source?: string | null
  readonly source_type?: string | null
  readonly value?: number | null
  readonly unit: string
  readonly age_s?: number | null
  readonly available: boolean
  readonly reason?: string | null
  readonly max_age_s?: number | null
}

/** A heat pump input: a temperature (value) or the meaning of a state entity (state). */
export interface HeatPumpInput extends DiagnosticSource {
  readonly state?: boolean | null
}

export interface DiagnosticsView {
  readonly time?: string | null
  readonly sources?: readonly DiagnosticSource[]
  readonly derived?: Readonly<Record<string, number | null | undefined>>
  readonly balance?: { readonly residual_w?: number | null; readonly tolerance_w?: number | null; readonly balanced?: boolean } | null
  readonly complete?: boolean
  readonly estimates?: readonly { readonly key: string; readonly reason: string }[]
  readonly devices?: readonly { readonly name: string; readonly plugin?: string | null; readonly available?: boolean; readonly read_error?: string | null; readonly values?: Readonly<Record<string, number | null>> }[]
  readonly check?: MeasurementCheck | null
  readonly vehicles?: readonly { readonly name: string; readonly connected?: boolean; readonly car?: number | null; readonly car_soc?: number | null; readonly soc_source?: string | null; readonly car_range?: number | null }[]
  readonly heat_pump?: {
    readonly inputs?: readonly HeatPumpInput[]
    readonly sg_ready?: { readonly mode?: string; readonly relay_state?: number | null; readonly relay_note?: string | null; readonly flex_state?: number | null; readonly flex_offer?: string | null; readonly flex_note?: string | null; readonly state: number; readonly reason: string; readonly held?: boolean; readonly since?: string | null; readonly planned_w?: number | null; readonly baseline_w?: number | null } | null
  } | null
}

export interface SourceRow {
  readonly measurement: string
  /** Kind prefix ("Sensor: ") and the source name; sensors are shown as code. */
  readonly kind: string
  readonly source: string
  readonly code: boolean
  readonly value: string
  readonly age: string
  readonly status: string
  readonly warn: boolean
}

export interface DiagnosticsModel {
  readonly time: string
  readonly sources: readonly SourceRow[]
  readonly derived: readonly { readonly label: string; readonly value: string; readonly strong: boolean }[]
  readonly state: { readonly text: string; readonly warn: boolean }
  readonly estimates: readonly { readonly measurement: string; readonly reason: string }[]
  readonly devices: readonly { readonly title: string; readonly status: string; readonly values: readonly { readonly measurement: string; readonly value: string }[] }[]
  readonly vehicles: readonly { readonly name: string; readonly power: string; readonly soc: string }[]
  /** Heat pump inputs as source rows, then the SG-Ready recommendation as label/value rows. */
  readonly heatPump: { readonly inputs: readonly SourceRow[]; readonly sgReady: readonly { readonly label: string; readonly value: string }[] } | null
  /** The last check of the house measurements: its state, the clear findings, the notes and the details. */
  readonly check: { readonly state: string; readonly findings: readonly string[]; readonly notes: readonly string[]; readonly info: readonly string[] } | null
}

export function createDiagnostics(host: Pick<Host, 't' | 'decimal' | 'locale'>, zone: () => string | undefined) {
  const { t, decimal } = host
  const check = createMeasurementCheck(host)
  const digits = (unit: string) => (unit === 'W' ? 0 : unit === 'ct/kWh' ? 2 : 1)
  /** Table value: a typographic minus before the absolute value. */
  const number = (value: number | null | undefined, unit: string) => (isNumber(value) ? `${value < 0 ? '−' : ''}${decimal(Math.abs(value), digits(unit))} ${unit}` : '—')
  /** Plain text value, as the locale formats it. */
  const plainNumber = (value: number | null | undefined, unit: string) => (isNumber(value) ? `${decimal(value, digits(unit))} ${unit}` : '—')
  const age = (row: DiagnosticSource) => (isNumber(row.age_s) ? `${decimal(row.age_s, 0)} s` : '—')
  const status = (row: DiagnosticSource) => (row.available ? t('diagnostics.ok') : t(`diagnostics.reason.${row.reason ?? 'state_unavailable'}`, { age: row.max_age_s ?? '—' }))
  const kind = (row: DiagnosticSource) => (row.source_type ? `${t(`diagnostics.source_${row.source_type}`)}: ` : '')
  const deviceTitle = (device: NonNullable<DiagnosticsView['devices']>[number]) => device.name + (device.plugin ? ` · ${device.plugin}` : '')
  const deviceStatus = (device: NonNullable<DiagnosticsView['devices']>[number]) =>
    t(device.available ? 'diagnostics.device_ok' : 'diagnostics.device_incomplete') + (device.read_error ? ` · ${t('diagnostics.read_error', { error: device.read_error })}` : '')
  const connection = (item: NonNullable<DiagnosticsView['vehicles']>[number]) => `${item.name} · ${t(item.connected === false ? 'diagnostics.disconnected' : 'diagnostics.connected')}`
  const estimate = (item: { soc_source?: string | null }) => (item.soc_source === 'estimate' ? ` (${t('source.estimate')})` : '')
  const unitOf = (key: string) => (key === 'battery_soc' ? '%' : 'W')
  /** Value of a heat pump input: the temperature, or yes/no for a state entity. */
  const inputValue = (row: HeatPumpInput, format: typeof number) =>
    row.unit ? format(row.value, row.unit) : typeof row.state === 'boolean' ? t(row.state ? 'diagnostics.yes' : 'diagnostics.no') : '—'
  /** SG-Ready recommendation rows; shared by the table and the text export. */
  function sgReady(view: DiagnosticsView, format: typeof number): { label: string; value: string }[] {
    const item = view.heat_pump?.sg_ready
    if (!item) return []
    const reason = t(`sg_ready.reason.${item.reason}`) + (item.held ? ` · ${t('sg_ready.held')}` : '')
    return [
      { label: t('metric.sg_ready'), value: [item.mode ? t(`sg_ready.mode.${item.mode}`) : '', t(`sg_ready.state.${item.state}`), reason].filter(Boolean).join(' · ') },
      { label: t('diagnostics.sg_since'), value: stamp(item.since, { dateStyle: 'short', timeStyle: 'short' }) },
      { label: t('diagnostics.sg_planned'), value: format(item.planned_w, 'W') },
      { label: t('diagnostics.sg_baseline'), value: format(item.baseline_w, 'W') },
      ...(item.relay_state === undefined ? [] : [{
        label: t('metric.sg_relays'),
        value: [item.relay_state == null ? t('sg_ready.relay_unknown') : t(`sg_ready.state.${item.relay_state}`),
                item.relay_note ? t(`sg_ready.relay_note.${item.relay_note}`) : ''].filter(Boolean).join(' · '),
      }]),
      ...(item.flex_state === undefined ? [] : [{
        label: t('metric.sg_flex'),
        value: [item.flex_state == null ? t('sg_ready.relay_unknown') : t(`sg_ready.state.${item.flex_state}`),
                item.flex_offer ? t(`sg_ready.flex_offer.${item.flex_offer}`) : '',
                item.flex_note ? t(`sg_ready.flex_note.${item.flex_note}`) : ''].filter(Boolean).join(' · '),
      }]),
    ]
  }

  // Derived values in display order; shared by the table and the text export.
  function derived(view: DiagnosticsView) {
    const values = view.derived ?? {}
    const balance = view.balance
    const rows: [string, number | null | undefined, boolean][] = [
      ['diagnostics.house_total', values['house_total'], false], ['diagnostics.minus_car', values['car'], false],
      ['diagnostics.minus_heat', values['heat'], false], ['diagnostics.house', values['house'], true],
      ['diagnostics.house_total_measured', values['house_total_measured'], false],
      ['diagnostics.residual', balance?.residual_w, true], ['diagnostics.tolerance', balance?.tolerance_w, false],
    ]
    const state = view.complete === false ? 'incomplete' : !balance ? 'measured_missing' : balance.balanced ? 'balanced' : 'unbalanced'
    const estimates = (view.estimates ?? []).map(item => [item.key === 'house' ? 'diagnostics.house_label' : `measurement.${item.key}`, `diagnostics.estimate.${item.reason}`] as const)
    return { rows, state, estimates }
  }
  const stamp = (time: string | null | undefined, options: Intl.DateTimeFormatOptions) =>
    time ? new Intl.DateTimeFormat(host.locale(), { timeZone: zone(), ...options }).format(new Date(time)) : '—'

  const checked = (view: DiagnosticsView, options: Intl.DateTimeFormatOptions) => check.summary(view.check, stamp(view.check?.time, options))

  function model(view: DiagnosticsView | null | undefined): DiagnosticsModel | null {
    if (!view) return null
    const { rows, state, estimates } = derived(view)
    const heat = view.heat_pump
    return {
      time: t('diagnostics.time', { time: stamp(view.time, { timeStyle: 'medium' }) }),
      sources: (view.sources ?? []).map(row => ({
        measurement: t(`measurement.${row.key}`),
        kind: row.source ? kind(row) : '',
        source: row.source ?? '—',
        code: Boolean(row.source) && row.source_type === 'sensor',
        value: number(row.value, row.unit),
        age: age(row),
        status: status(row),
        warn: !row.available,
      })),
      derived: rows.map(([key, value, strong]) => ({ label: t(key), value: number(value, 'W'), strong })),
      state: { text: t(`diagnostics.${state}`), warn: state !== 'balanced' },
      estimates: estimates.map(([key, reason]) => ({ measurement: t(key), reason: t(reason) })),
      devices: (view.devices ?? []).map(device => ({
        title: deviceTitle(device),
        status: deviceStatus(device),
        values: Object.entries(device.values ?? {}).map(([key, value]) => ({ measurement: t(`measurement.${key}`), value: number(value, unitOf(key)) })),
      })),
      vehicles: (view.vehicles ?? []).map(item => ({
        name: connection(item),
        power: number(item.car, 'W'),
        soc: number(item.car_soc, '%') + estimate(item) + (isNumber(item.car_range) ? ` · ${number(item.car_range, 'km')}` : ''),
      })),
      heatPump: heat ? {
        inputs: (heat.inputs ?? []).map(row => ({
          measurement: t(`measurement.${row.key}`), kind: kind(row), source: row.source ?? '—', code: Boolean(row.source),
          value: inputValue(row, number), age: age(row), status: status(row), warn: !row.available,
        })),
        sgReady: sgReady(view, number),
      } : null,
      check: checked(view, { dateStyle: 'short', timeStyle: 'short' }),
    }
  }

  /** Plain-text copy of the same backend diagnostics for analysis outside the panel. */
  function text(view: DiagnosticsView | null | undefined): string {
    const plain = (value: unknown) => String(value ?? '').replace(/[\r\n\t]+/g, ' ').trim()
    const columns = (rows: readonly (readonly string[])[], right: readonly number[] = [1]) => {
      const widths = (rows[0] ?? []).map((_, index) => Math.max(...rows.map(row => plain(row[index]).length)))
      return rows.map(row => row.map((cell, index) => (right.includes(index) ? plain(cell).padStart(widths[index] ?? 0) : plain(cell).padEnd(widths[index] ?? 0))).join('  ').trimEnd())
    }
    const lines = [`EOS Energiezentrale · ${t('diagnostics.title')}`, `${t('diagnostics.time', { time: stamp(view?.time, { dateStyle: 'short', timeStyle: 'medium' }) })} (${view?.time ?? '—'})`, '']
    if (!view) return `${[...lines, t('diagnostics.empty')].join('\n')}\n`
    const source = (row: DiagnosticSource) => (row.source ? kind(row) + row.source : '—')
    lines.push(...columns([
      [t('diagnostics.measurement'), t('diagnostics.source'), t('diagnostics.value'), t('diagnostics.age'), t('diagnostics.status')],
      ...(view.sources ?? []).map(row => [t(`measurement.${row.key}`), source(row), plainNumber(row.value, row.unit), age(row), status(row)]),
    ], [2, 3]))
    const { rows, state, estimates } = derived(view)
    lines.push('', t('diagnostics.derived'), ...columns(rows.map(([key, value]) => [t(key), plainNumber(value, 'W')])), t(`diagnostics.${state}`))
    if (estimates.length) lines.push('', t('diagnostics.estimates'), ...columns(estimates.map(([key, reason]) => [t(key), t(reason)]), []))
    for (const device of view.devices ?? []) {
      lines.push('', `${t('diagnostics.devices')}: ${plain(deviceTitle(device))} · ${deviceStatus(device)}`,
        ...columns(Object.entries(device.values ?? {}).map(([key, value]) => [t(`measurement.${key}`), plainNumber(value, unitOf(key))])))
    }
    if ((view.vehicles ?? []).length) {
      lines.push('', t('diagnostics.vehicles'), ...columns((view.vehicles ?? []).map(item => [plain(connection(item)), plainNumber(item.car, 'W'), plainNumber(item.car_soc, '%') + estimate(item)]), [1, 2]))
    }
    const heat = view.heat_pump
    if (heat) {
      lines.push('', t('diagnostics.heat_pump'))
      if ((heat.inputs ?? []).length) {
        lines.push(...columns((heat.inputs ?? []).map(row => [t(`measurement.${row.key}`), source(row), inputValue(row, plainNumber), age(row), status(row)]), [2, 3]))
      }
      lines.push(...columns(sgReady(view, plainNumber).map(row => [row.label, row.value]), []))
    }
    const summary = checked(view, { dateStyle: 'short', timeStyle: 'short' })
    if (summary) {
      lines.push('', t('diagnostics.check_title'), ...[summary.state, ...summary.findings.map(item => `${t('diagnostics.check_finding')}: ${item}`),
        ...summary.notes.map(item => `${t('diagnostics.check_note')}: ${item}`), ...summary.info].filter(Boolean).map(plain))
    }
    return `${lines.join('\n')}\n`
  }

  /** File name of the text export, by the time of the diagnostics. */
  const fileName = (view: DiagnosticsView | null | undefined, now: string) => `eos-messwerte-${(view?.time ?? now).slice(0, 19).replace(/[:T]/g, '-')}.txt`

  return { model, text, fileName }
}

export type Diagnostics = ReturnType<typeof createDiagnostics>
