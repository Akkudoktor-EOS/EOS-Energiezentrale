<script setup lang="ts">
import { computed } from 'vue'
import { useDeviceStore } from '@/stores/device'
import type { StorageWrites } from '@/types/device'

/** How often the settings of each storage inverter were written; counts and limits come from the backend. */
const props = defineProps<{ storages: readonly StorageWrites[] }>()
const { host, format } = useDeviceStore()
const { t } = host
const slowed = computed(() => props.storages.some(storage => storage.over_limit))

/** Translated name of a setting; numbered settings share one text, unknown ones show their key. */
function label(key: string): string {
  const numbered = /^(.+)_(\d+)$/.exec(key)
  const text = host.lookup(`writes.setting.${numbered ? numbered[1] : key}`)
  return text ? text.replace('{n}', numbered?.[2] ?? '') : key
}
</script>

<template>
  <section id="write-rate" class="plan-panel">
    <template v-for="(storage, index) in storages" :key="index">
      <h2>{{ t('writes.title') }}<template v-if="storages.length > 1"> · {{ storage.name }}</template></h2>
      <p>{{ t('writes.summary', { today: storage.today, hour: storage.hour, since: format.when(storage.since) }) }}</p>
      <div v-if="storage.settings.length" class="diagnostics-scroll">
        <table class="diagnostics">
          <thead>
            <tr>
              <th>{{ t('writes.setting') }}</th><th class="num">{{ t('writes.hour') }}</th>
              <th class="num">{{ t('writes.today') }}</th><th class="num">{{ t('writes.limit') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in storage.settings" :key="row.key" :class="{ warn: row.over_limit }">
              <td>{{ label(row.key) }}<strong v-if="row.over_limit"> · {{ t('writes.exceeded') }}</strong></td>
              <td class="num">{{ row.hour }}</td><td class="num">{{ row.today }}</td>
              <td class="num">{{ row.transient ? t('writes.unlimited') : storage.limit }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else>{{ t('writes.empty') }}</p>
    </template>
    <p v-if="slowed" class="warn">{{ t('writes.slowed') }}</p>
    <p class="footnote">{{ t('writes.footnote') }}</p>
  </section>
</template>
