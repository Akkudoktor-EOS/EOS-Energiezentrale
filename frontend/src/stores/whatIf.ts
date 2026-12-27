/** The money, comparison and tariff parts of the check page: the last answer of the backend and the requests of the page. */
import { inject, shallowRef, type InjectionKey, type ShallowRef } from 'vue'
import type { Host } from '@/types/host'
import type { AssumptionName, StorageMode, WhatIfReport } from '@/types/whatIf'

/** A shown answer is reloaded at most this often while the page follows the panel refreshes. */
export const WHAT_IF_MAX_AGE_MS = 60_000
/** While a calculation is running the page asks again after this time. */
export const WHAT_IF_POLL_MS = 3_000

export interface WhatIfStore {
  readonly host: Host
  readonly report: ShallowRef<WhatIfReport | null>
  readonly loading: ShallowRef<boolean>
  readonly error: ShallowRef<boolean>
  /** Load the answer; without force one younger than WHAT_IF_MAX_AGE_MS is kept. */
  load(force?: boolean): Promise<void>
  /** Set assumptions, or with null go back to the usual ones; `reduced`: the house gets the flat reduction already. */
  assume(values: (Partial<Record<AssumptionName, number>> & { storage_mode?: StorageMode, reduced?: boolean }) | null): Promise<void>
  /** Load the exchange prices, or delete them and load them no more. */
  market(load: boolean): Promise<void>
}

export const WHAT_IF_STORE: InjectionKey<WhatIfStore> = Symbol('eos-what-if')

export function createWhatIfStore(host: Host): WhatIfStore {
  const report = shallowRef<WhatIfReport | null>(null)
  const loading = shallowRef(false)
  const error = shallowRef(false)
  let loadedAt = 0

  async function send(values: Record<string, unknown>): Promise<void> {
    loading.value = true
    error.value = false
    try {
      report.value = await host.request<WhatIfReport>('what_if', values)
    } catch {
      // The panel bridge already reported the request; the page only says that it failed.
      error.value = true
    } finally {
      loadedAt = Date.now()
      loading.value = false
    }
  }

  return {
    host,
    report,
    loading,
    error,
    async load(force = false) {
      if (loading.value || (!force && (report.value || error.value) && Date.now() - loadedAt < WHAT_IF_MAX_AGE_MS)) return
      await send({})
    },
    assume: values => send({ assumptions: values }),
    market: load => send({ market: load }),
  }
}

export function useWhatIfStore(): WhatIfStore {
  const store = inject(WHAT_IF_STORE)
  if (!store) throw new Error('What-if store is not provided')
  return store
}
