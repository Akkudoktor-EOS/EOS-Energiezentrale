/**
 * The check of the house measurements: the backend (plausibility.py) finds, the browser only words it.
 * Clear findings are named when the control starts; calm notes and the full result are in the diagnostics.
 */
import type { Host } from '@/types/host'
import type { CheckFinding, MeasurementCheck } from '@/types/status'

/** More than this many lines would not be read; the backend sorts warnings before notes. */
export const MAX_LINES = 3
const NAMES = ['solar', 'grid', 'house', 'battery'] as const

export function createMeasurementCheck(host: Pick<Host, 't' | 'decimal'>) {
  const { t, decimal } = host
  const names = (finding: CheckFinding) => (finding.fields ?? []).filter(field => (NAMES as readonly string[]).includes(field)).map(field => t(`check.name.${field}`)).join(', ')
  const line = (finding: CheckFinding) => t(`check.finding.${finding.code}`, { name: names(finding), watts: decimal(Math.round(finding.numbers?.['mean_w'] ?? 0), 0) })
  const clear = (check: MeasurementCheck | null | undefined) => (check?.findings ?? []).filter(finding => finding.severity === 'warning')
  return {
    line,
    /** The clear findings the person has not confirmed yet; asked when the control starts. */
    unconfirmed: (check: MeasurementCheck | null | undefined) => (check?.clear && !check.confirmed ? clear(check).slice(0, MAX_LINES).map(line) : []),
    /** Whether the take-over request has to carry the confirmation. */
    needsConfirmation: (check: MeasurementCheck | null | undefined) => Boolean(check?.clear && !check.confirmed),
    /** Result of the last check as lines for the diagnostics (title, state, findings, hint). */
    summary(check: MeasurementCheck | null | undefined, when: string): { readonly state: string; readonly findings: readonly string[]; readonly notes: readonly string[]; readonly info: readonly string[] } | null {
      if (!check) return null
      const findings = (check.findings ?? [])
      const warnings = findings.filter(finding => finding.severity === 'warning').map(line)
      const notes = findings.filter(finding => finding.severity !== 'warning').map(line)
      const full = (check.checks ?? []).some(name => name === 'balance' || name === 'consumption')
      const state = check.status === 'no_data' ? `diagnostics.check_none.${check.reason ?? 'pending'}` : findings.length ? '' : full ? 'diagnostics.check_ok' : 'diagnostics.check_ok_partial'
      const info = [
        ...(check.status !== 'no_data' && check.source ? [t('diagnostics.check_time', { time: when, hours: check.hours ?? 0, source: t(`diagnostics.check_source.${check.source}`) })] : []),
        ...(check.clear ? [t(check.confirmed ? 'diagnostics.check_confirmed' : 'diagnostics.check_unconfirmed')] : []),
      ]
      return { state: state ? t(state) : '', findings: warnings, notes, info }
    },
  }
}
