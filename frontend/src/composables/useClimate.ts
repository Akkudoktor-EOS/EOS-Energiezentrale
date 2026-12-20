/** Settings of the heat area: mode and devices, edited as a draft and saved as a whole. */
import { computed, onBeforeUnmount, ref, shallowRef, toRaw } from 'vue'
import type { ClimateCandidate, ClimateDeviceSettings, ClimateLoad, ClimateMode } from '@/types/climate'
import type { Host } from '@/types/host'
import { RequestError } from '@/utils/bridge'

/** A reason and field names from the backend's allow-lists, as text; never the raw error. */
function failure(host: Host, error: unknown) {
  const reason = error instanceof RequestError ? error.reason : null
  let text = (reason ? host.lookup(`climate.error_${reason}`) : undefined) ?? host.t('climate.error_request')
  const fields = error instanceof RequestError ? error.fields : []
  if (fields.length) text += ` ${fields.map(key => host.lookup(`climate.field_${key}`) ?? host.t('climate.check_fields')).join(', ')}`
  return text
}

const NULLABLE = ['reheat_w', 'boost_w'] as const

/** Empty optional numbers are "not set" for the backend, which then derives them from the rated power. */
function normalised(device: ClimateDeviceSettings): ClimateDeviceSettings {
  const result = { ...device }
  for (const key of NULLABLE) {
    const value = result[key] as unknown
    result[key] = value === '' || value === null || value === undefined ? null : Number(value)
  }
  return result
}

export function useClimate(host: Host) {
  const loaded = shallowRef<ClimateLoad | null>(null)
  const drafts = ref<ClimateDeviceSettings[]>([])
  const busy = ref(false)
  const message = ref('')
  let mounted = true
  onBeforeUnmount(() => { mounted = false })

  const dirty = computed(() => Boolean(loaded.value)
    && JSON.stringify(drafts.value.map(normalised)) !== JSON.stringify(loaded.value?.devices))
  /** Climate entities not set up yet. */
  const free = computed<ClimateCandidate[]>(() => {
    const taken = new Set(drafts.value.map(device => device.entity))
    return (loaded.value?.candidates.climate ?? []).filter(item => !taken.has(item.entity))
  })

  async function run(values: Record<string, unknown>, keepDrafts: boolean) {
    if (busy.value) return
    busy.value = true
    message.value = ''
    try {
      const response = await host.request<ClimateLoad>('climate', values)
      if (!mounted) return
      loaded.value = response
      if (!keepDrafts) drafts.value = structuredClone(response.devices)
    } catch (error) {
      if (mounted) message.value = failure(host, error)
      busy.value = false
      return
    }
    // The change is stored; a failing refresh only delays the new status until the next poll.
    try { await host.refresh() } catch { /* shown with the next snapshot */ }
    if (mounted) busy.value = false
  }

  const load = () => run({ load: true }, false)
  /** Changing the mode keeps unsaved device edits; the backend only stores the mode. */
  const setMode = (mode: ClimateMode) => run({ mode }, true)
  const save = () => run({ devices: structuredClone(toRaw(drafts.value)).map(normalised) }, false)
  const discard = () => { drafts.value = structuredClone(loaded.value?.devices ?? []) }

  function add(entity: string) {
    const candidate = loaded.value?.candidates.climate.find(item => item.entity === entity)
    const defaults = loaded.value?.defaults
    if (!candidate || !defaults) return
    drafts.value.push({
      ...structuredClone(defaults.device),
      entity,
      room_entity: defaults.room_entity,
      hvac_mode: candidate.hvac_modes.includes('heat') ? 'heat' : defaults.device.hvac_mode,
      fan_high: candidate.suggested_fan_high,
      fan_quiet: candidate.suggested_fan_quiet,
    })
  }
  const remove = (entity: string) => { drafts.value = drafts.value.filter(device => device.entity !== entity) }

  return { loaded, drafts, busy, message, dirty, free, load, setMode, save, discard, add, remove }
}
