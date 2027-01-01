/** Wording of the money, comparison and tariff parts of the check page: the backend calculates, this only formats. */
import type { Host } from '@/types/host'
import type { Span, TariffKey, WhatIfResult } from '@/types/whatIf'

/** Rounded for "about", euros or kWh: from 1,000 to 50, from 100 to 10, below to 1. */
export function roundedAbout(value: number): number {
  const size = Math.abs(value)
  const step = size >= 1000 ? 50 : size >= 100 ? 10 : 1
  return Math.sign(value) * Math.round(size / step) * step || 0
}

/** One added module in kWp, only to say how many modules a step of more solar is. */
export const MODULE_KWP = 0.45

export function createWhatIfTexts(host: Host) {
  const { t, decimal } = host
  // A real minus sign, as the tiles use it.
  const minus = (text: string) => text.replace('-', '−')
  const money = (value: number) => minus(decimal(roundedAbout(value), 0))
  const euro = (value: number) => t('check.what.eur', { value: money(value) })
  return {
    money,
    /** To the whole euro, as measured or calculated: "−7". */
    exact: (value: number) => minus(decimal(Math.round(value) || 0, 0)),
    /** "about 2,300 €". */
    about: (value: number) => t('check.money.about', { value: money(value) }),
    /** "640 €". */
    euro,
    /** With its sign: "+640 €", "−7 €". */
    gain: (value: number) => `${roundedAbout(value) < 0 ? '' : '+'}${euro(value)}`,
    /** What a figure of the chosen time stands for: "a year", "last month" or "in 5 months". */
    when(span: Span, result: WhatIfResult): string {
      if (span === 'month') return t('check.when.month')
      return result.period.whole_year ? t('check.when.year') : t('check.when.months', { count: result.months })
    },
    name: (key: TariffKey) => t(`check.name.${key}`),
  }
}

export type WhatIfTexts = ReturnType<typeof createWhatIfTexts>
