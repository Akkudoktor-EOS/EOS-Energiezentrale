<script setup lang="ts">
import { computed, onMounted, ref, shallowRef, watch } from 'vue'
import { useHost } from '@/composables/useHost'
import type { GridObservation } from '@/types/gridObservation'
import GridHistoryChart from './GridHistoryChart.vue'

const props = defineProps<{ tick: number }>()
const { request, t, now } = useHost()
const KEY = 'eos-energiezentrale.grid-voltages'
const REFRESH_MS = 5 * 60_000
const data = shallowRef<GridObservation>()
const loading = ref(false)
const failed = ref(false)
const inputs = ref<string[]>([])
const selected = computed(() => inputs.value.filter(Boolean))
const canApply = computed(() => selected.value.length > 0 && new Set(selected.value).size === selected.value.length)
let lastRead = 0

function remembered(): string[] {
  try {
    const ids: unknown = JSON.parse(globalThis.localStorage?.getItem(KEY) ?? '[]')
    if (Array.isArray(ids) && ids.length <= 3 && ids.every(id => typeof id === 'string')) return ids
  } catch { /* Storage can be disabled or stale. Automatic detection still works. */ }
  return []
}
let choice = remembered()

async function load(ids = choice, explicit = false) {
  if (loading.value) return
  loading.value = true
  failed.value = false
  try {
    const result = await request<GridObservation>('grid_observation', { voltages: ids })
    // Keep an unfinished selection while refreshing, unless the active meter changed.
    if (explicit || data.value?.voltages.join() !== result.voltages.join()) {
      inputs.value = Array.from({ length: 3 }, (_, i) => result.voltages[i] ?? '')
    }
    data.value = result
    if (explicit && (!ids.length || result.status === 'ready')) {
      choice = ids
      try {
        if (ids.length) globalThis.localStorage?.setItem(KEY, JSON.stringify(ids))
        else globalThis.localStorage?.removeItem(KEY)
      } catch { /* Keep the display preference in this view if storage is blocked. */ }
    }
  } catch {
    // The panel bridge handles the error. Never present an old result as a fresh reading.
    data.value = undefined
    failed.value = true
  } finally {
    lastRead = now()
    loading.value = false
  }
}

onMounted(() => void load())
watch(() => props.tick, () => {
  if (data.value?.status === 'ready' && now() - lastRead >= REFRESH_MS) void load()
})
</script>

<template>
  <div class="pc-box ck-area ck-grid" data-block="grid" :aria-busy="loading">
    <div class="cg-heading cg-row">
      <h2>{{ t('grid.title') }} <span class="cg-tag">{{ t('grid.alpha') }}</span></h2>
      <small>{{ t('grid.note') }}</small>
    </div>
    <p v-if="loading && !data" role="status">{{ t('grid.loading') }}</p>
    <div v-if="failed || data?.status === 'unavailable'" role="status">
      <p>{{ t(failed ? 'grid.failed' : 'grid.unavailable') }}</p>
      <button type="button" class="plan-link" data-grid="retry" :disabled="loading" @click="load()">{{ t('grid.retry') }}</button>
    </div>
    <GridHistoryChart v-if="data?.status === 'ready'" :report="data" />
    <details v-if="data" class="cg-details" :open="data.status === 'setup'">
      <summary>{{ t('grid.sources') }} · {{ data.voltages.length }}</summary>
      <template v-if="data.sensors.length">
        <p>{{ t('grid.choose') }}</p>
        <div class="cg-fields">
          <label v-for="i in 3" :key="i">{{ t('grid.sensor', { n: i }) }}
            <select v-model="inputs[i - 1]" :disabled="loading">
              <option value="">{{ t('grid.none') }}</option>
              <option v-for="sensor in data.sensors" :key="sensor.id" :value="sensor.id"
                :disabled="inputs.includes(sensor.id) && inputs[i - 1] !== sensor.id">{{ sensor.name }} · {{ sensor.id }}</option>
            </select>
          </label>
        </div>
        <button type="button" class="cg-apply" data-grid="apply" :disabled="loading || !canApply"
          @click="load(selected, true)">{{ t('grid.apply') }}</button>
      </template>
      <p v-else>{{ t('grid.empty') }}</p>
      <button type="button" class="plan-link" data-grid="auto" :disabled="loading"
        @click="load([], true)">{{ t('grid.auto') }}</button>
    </details>
  </div>
</template>
