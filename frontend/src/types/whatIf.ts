/** What more solar, more storage or another tariff would bring, as the backend sends it (`request('what_if')`). */

/** The areas of the check page. */
export type CheckArea = 'health' | 'base' | 'whatif' | 'tariff'
/** The whole measured time or its last 30 days. */
export type Span = 'year' | 'month'
export type TariffKey = 'fixed' | 'dynamic' | 'section14a' | 'marketing' | 'own'
export type AssumptionName =
  | 'fixed_price_ct' | 'feed_in_ct' | 'new_feed_in_ct' | 'surcharge_ct' | 'reduction_eur' | 'marketing_fee_eur' | 'solar_cost_eur'
  | 'storage_cost_eur'

/** What the storage does: charge solar only, also from the grid, solar only and sell, or charge from the grid and sell. */
export type StorageMode = 'solar' | 'grid' | 'sell' | 'both'

/** How much more or less a storage has to do than today's, in percent. */
export interface WhatIfChange {
  readonly case: 'less' | 'same' | 'more'
  readonly value: number
}

/** What the plan of one step does: kWh, EUR and hours. */
export interface WhatIfUse {
  readonly bought: number
  readonly spent: number
  readonly sold: number
  readonly earned: number
  /** Solar power nothing took, null when nobody knows what there was. */
  readonly unused: number | null
  /** What the storage gives, its hours nearly full and what it gives per kWh of its size; null without a storage. */
  readonly given: number | null
  readonly high_hours: number | null
  readonly per_kwh: number | null
  /** Against today's storage in percent; null without one. */
  readonly work: WhatIfChange | null
}

export interface WhatIfField {
  readonly value: number
  readonly usual: number
  /** The value comes from the recognised tariff of today. */
  readonly recognised: boolean
}

/** Euros saved against today at one tariff, for every step of more solar (rows) and size of the storage (columns). */
export interface WhatIfTable {
  /** More kWp of each row; only `[0]` without a basis for more solar. */
  readonly solar: readonly number[]
  /** Storage sizes of the columns in kWh, as sold. */
  readonly sizes: readonly number[]
  /** Column of today's storage. */
  readonly now: number
  /** More storage of the columns from today's on in kWh. */
  readonly added: readonly number[]
  readonly year: readonly (readonly number[])[]
  readonly month: readonly (readonly number[])[]
  /** What a storage of each size brings against none. */
  readonly curve_year: readonly (readonly number[])[]
  readonly curve_month: readonly (readonly number[])[]
  /** What only the added storage brings, per row and step of `added`. */
  readonly storage_year: readonly (readonly number[])[]
  readonly storage_month: readonly (readonly number[])[]
  /** Per row: today's storage is big enough. */
  readonly enough_year: readonly boolean[]
  readonly enough_month: readonly boolean[]
  /** What new modules feed in earns something: only then most of what they bring comes in spring and summer. */
  readonly surplus_paid: boolean
  /** What the storage does in this calculation. */
  readonly mode: StorageMode
  /** What twice the power saves instead of more kWh, in EUR; null when not calculated. */
  readonly faster: Readonly<Record<Span, number>> | null
  /** Per row of more solar and step of more storage; `[0][0]` is the system of today. */
  readonly use_year: readonly (readonly WhatIfUse[])[]
  readonly use_month: readonly (readonly WhatIfUse[])[]
}

export interface WhatIfTariffCost {
  readonly key: TariffKey
  /** Electricity costs in EUR, feed-in deducted. */
  readonly year: number
  readonly month: number
}

export interface WhatIfTariffTile {
  /** Another tariff is clearly cheaper, today's is clearly cheaper than a fixed price, neither, today's is unknown, or it
   * depends on the fee of selling at the exchange, which nobody entered. */
  readonly case: 'cheaper' | 'beats_fixed' | 'fits' | 'unknown' | 'fee'
  /** The cheapest tariff, or for 'cheaper' the one that has what is new with it; today's for 'beats_fixed', 'fits' and
   * 'fee'. */
  readonly key: TariffKey
  /** EUR: what the cheaper one saves, or what today's saves against the fixed price; else null. */
  readonly value: number | null
  /** The cheaper one is today's without direct marketing or without §14a. */
  readonly without: 'marketing' | 'section14a' | null
  /** The tariffs the bars mark. */
  readonly good: readonly TariffKey[]
}

/** What selling at the exchange brings today's house, in whole EUR that add up. */
export interface WhatIfExchangeMoney {
  /** What the exchange pays, and what the feed-in rate would. */
  readonly earned: number
  readonly instead: number
  /** How much more the power from the grid costs then; below 0 it costs less. */
  readonly more: number
  /** What is left before the fee of the marketer; below 0 a loss. */
  readonly left: number
}

/** Selling at the exchange against the feed-in rate at the same prices of the grid; null for a time in which nothing
 * changes. */
export interface WhatIfExchange extends Readonly<Record<Span, WhatIfExchangeMoney | null>> {
  /** The market premium is in it. */
  readonly premium: boolean
  /** The house sells at the exchange already. */
  readonly sells_today: boolean
  /** The person entered the fee of the marketer; else it is assumed. */
  readonly fee_known: boolean
}

/** A solar meter that counted a storage as yield on days of the span; `until`: the last one, null while it still counts. */
export interface WhatIfTooHigh {
  readonly name: string
  readonly until: string | null
}

/** What the calculation takes for today's storage. */
export interface WhatIfStorage {
  /** Lowest and highest charge in percent. */
  readonly low: number
  readonly high: number
  readonly charge_kw: number
  readonly discharge_kw: number
  readonly grid_kw: number
  /** What of it the settings do not say. */
  readonly assumed: readonly ('window' | 'power' | 'grid')[]
}

export interface WhatIfResult {
  readonly period: {
    readonly from: string
    readonly to: string
    readonly days: number
    readonly measured: number
    readonly whole_year: boolean
  }
  /** Months measured, for a period below a year. */
  readonly months: number
  /** Today's tariff among the tables, null when unknown. */
  readonly own: TariffKey | null
  /** The tariff shown first. */
  readonly selected: TariffKey
  /** kWh used and produced in the period. */
  readonly load: number
  readonly solar: number
  readonly has_solar: boolean
  readonly has_storage: boolean
  /** In the order of the bars. */
  readonly tariffs: readonly WhatIfTariffCost[]
  /** The house has a device that section 14a may dim; else section 14a is only shown. */
  readonly steerable: boolean
  /** The house has no solar and the sun data of the country is missing, so nothing is known about what solar brings. */
  readonly sun_unknown: boolean
  /** Sunny days show less consumption at noon than at night: a solar system is probably missing in the dashboard. */
  readonly solar_missing: boolean
  /** The energy dashboard has no feed-in, so a surplus passes for consumption. */
  readonly export_missing: boolean
  /** Solar power that nothing took in the whole time, which the figures count; `counted` is false when nobody can say how
   * much it was, so what a storage brings is unknown, and `needs` names what is missing for it: the sun data, the right
   * size of the system in EOS or the counter of a storage behind the modules. Null without any worth a word; `kwh` is null
   * while it is not counted. */
  readonly curtailed: { readonly counted: boolean, readonly kwh: number | null, readonly needs: 'sun' | 'size' | 'storage' | null } | null
  /** Nobody can say whether solar power stayed unused. */
  readonly curtailed_open: boolean
  /** Null without a storage. */
  readonly storage: WhatIfStorage | null
  /** What the system saves, 0 or below when it costs as much or more; null without a system or without today's price.
   * `price_ct`: the price used for an unknown tariff. */
  readonly saved: {
    readonly year: number
    readonly month: number
    readonly price_ct: number | null
    readonly too_high: Readonly<Record<Span, WhatIfTooHigh | null>>
  } | null
  /** The last 30 days as calculated and as the meter counted them. */
  readonly proof: { readonly calculated: number, readonly metered: number, readonly close: boolean } | null
  /** Null where no tariff sells at the exchange. */
  readonly exchange: WhatIfExchange | null
  /** The flat reduction of section 14a in EUR a year, which goes with the device to dim and not with the tariff. 'open':
   * nobody said whether the house gets it, so only the tariffs of section 14a count it; 'known' by what the setup or the
   * person says and 'sure' by the windows of today's tariff, every tariff counts it. Null for a house that gets none. */
  readonly flat: { readonly case: 'open' | 'known' | 'sure', readonly eur: number } | null
  /** A storage is planned at changing prices, with weather and prices known: in everyday life it brings a little less. */
  readonly foreseen: boolean
  readonly tables: Readonly<Partial<Record<TariffKey, WhatIfTable>>>
  /** Per row of more solar, what a storage would have had to hold on each day in kWh; empty without a storage. */
  readonly work: readonly (readonly number[])[]
  /** Per row of more solar and step of more storage, the days on which it was too small. */
  readonly too_small: readonly (readonly number[])[]
  readonly tiles: {
    readonly what_if: { readonly solar: number, readonly storage: number, readonly year: number, readonly month: number } | null
    readonly tariff: Readonly<Record<Span, WhatIfTariffTile | null>>
  }
  readonly best: { readonly solar: number, readonly storage: number, readonly year: number, readonly paid: number } | null
  readonly feed: WhatIfFeed
  /** What always runs, as a part of everything used in a year; null without a whole year. */
  readonly base_share: WhatIfShare | null
  /** Tariffs that sell at the exchange. */
  readonly selling_keys: readonly TariffKey[]
}

/** A share said as the nearest simple fraction, a bit more or less than it. */
export interface WhatIfShare {
  readonly fraction: string
  readonly about: 'over' | 'under' | 'even'
}

export type FeedVerdict = 'good' | 'part' | 'much'

/** Feeding in all the time and a balcony system. */
export interface WhatIfFeed {
  readonly steps: readonly number[]
  /** Share of the power of each step that the house uses itself. */
  readonly constant: readonly number[] | null
  readonly constant_verdict: readonly FeedVerdict[] | null
  /** Module power of each balcony step in Wp. */
  readonly balcony_steps: readonly number[]
  readonly balcony: readonly number[] | null
  /** The mean power of a balcony system per local hour, for each step, in W. */
  readonly balcony_day: readonly (readonly number[])[] | null
}

export type MissingCode =
  | 'no_grid' | 'solar_meter' | 'battery_meter' | 'capacity' | 'gaps' | 'mismatch' | 'too_few_days' | 'full_feed_in'
  | 'recorder'

export interface WhatIfReport {
  readonly status: 'collecting' | 'missing' | 'ready'
  /** A calculation is running; the page asks again until it has ended. */
  readonly checking: boolean
  readonly computed_at: string | null
  readonly missing: { readonly code: MissingCode, readonly date?: string } | null
  readonly problems: readonly string[]
  readonly germany: boolean
  /** Whether the exchange prices may be loaded, are there and the last load failed. */
  readonly market: { readonly consent: boolean, readonly loaded: boolean, readonly failed: boolean }
  /** 'needs_market': only in Germany, where the exchange prices can be loaded; 'abroad': the tariff follows them. */
  readonly tariff: { readonly state: 'recognised' | 'unknown' | 'needs_market' | 'abroad', readonly kind: string }
  readonly assumptions: Readonly<Record<AssumptionName, WhatIfField>>
  readonly limits: Readonly<Record<AssumptionName, readonly [number, number]>>
  /** What the storage does, as chosen or else as calculated, and the choices; null without a result. */
  readonly mode: { readonly value: StorageMode, readonly options: readonly StorageMode[] } | null
  readonly result: WhatIfResult | null
}

/** The short form that every snapshot carries for the start page; null while there is nothing to say. */
export interface WhatIfSummary {
  /** What the system saves in a year in EUR. */
  readonly saved_year: number
}
