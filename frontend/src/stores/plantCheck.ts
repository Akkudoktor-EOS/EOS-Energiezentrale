/** The plant check page: the last report of the backend and the requests of the page. */
import { inject, shallowRef, type InjectionKey, type ShallowRef } from 'vue'
import type { Host } from '@/types/host'
import type { PlantCheckReport } from '@/types/plantCheck'

/** A shown report is reloaded at most this often while the page follows the panel refreshes. */
export const PLANT_CHECK_MAX_AGE_MS = 60_000
/** While a run is in progress the page asks again after this time. */
export const PLANT_CHECK_POLL_MS = 3_000

export interface PlantCheckStore {
  readonly host: Host
  readonly report: ShallowRef<PlantCheckReport | null>
  readonly loading: ShallowRef<boolean>
  readonly error: ShallowRef<boolean>
  /** Load the report; without force one younger than PLANT_CHECK_MAX_AGE_MS is kept. */
  load(force?: boolean): Promise<void>
  /** "That is how it is here": hide the finding until it changes. */
  dismiss(signature: string): Promise<void>
  /** Show all hidden findings again. */
  restore(): Promise<void>
}

export const PLANT_CHECK_STORE: InjectionKey<PlantCheckStore> = Symbol('eos-plant-check')

export function createPlantCheckStore(host: Host): PlantCheckStore {
  const report = shallowRef<PlantCheckReport | null>(null)
  const loading = shallowRef(false)
  const error = shallowRef(false)
  let loadedAt = 0

  async function send(values: Record<string, unknown>): Promise<void> {
    loading.value = true
    error.value = false
    try {
      report.value = await host.request<PlantCheckReport>('plant_check', values)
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
      if (loading.value || (!force && (report.value || error.value) && Date.now() - loadedAt < PLANT_CHECK_MAX_AGE_MS)) return
      await send({})
    },
    dismiss: signature => send({ dismiss: signature }),
    restore: () => send({ restore: true }),
  }
}

export function usePlantCheckStore(): PlantCheckStore {
  const store = inject(PLANT_CHECK_STORE)
  if (!store) throw new Error('Plant check store is not provided')
  return store
}
