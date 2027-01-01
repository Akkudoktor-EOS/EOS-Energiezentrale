<script setup lang="ts">
import { computed } from 'vue'
import { useWhatIfStore } from '@/stores/whatIf'
import type { WhatIfUse } from '@/types/whatIf'
import { createWhatIfTexts } from '@/utils/whatIf'

/** What the plan does differently with the chosen step than with the system of today, as the backend calculated both. */
const props = defineProps<{ today: WhatIfUse, after: WhatIfUse, /** More storage next to today's. */ ageing: boolean }>()
const { host } = useWhatIfStore()
const { t, decimal } = host
const texts = createWhatIfTexts(host)

const kwh = (value: number) => t('plant_check.kwh', { kwh: decimal(value, 0) })
const eur = (value: number) => t('check.what.eur', { value: texts.exact(value) })

const rows = computed(() => {
  const both = [props.today, props.after] as const
  const row = (name: string, cell: (use: WhatIfUse) => readonly [string, string?]) => ({ name, cells: both.map(cell) })
  // Without a storage there is nothing to say about it.
  const stored = (name: 'given' | 'per_kwh' | 'high_hours', word: (value: number) => string) =>
    row(name, use => [use[name] === null ? '–' : word(use[name])])
  return [
    row('bought', use => [kwh(use.bought), eur(use.spent)]),
    ...(both.some(use => use.sold) ? [row('sold', use => [kwh(use.sold), eur(use.earned)])] : []),
    ...(both.some(use => use.unused !== 0) ? [row('unused', use => [use.unused === null ? t('check.what.unknown') : kwh(use.unused)])] : []),
    ...(both.some(use => use.given !== null)
      ? [stored('given', kwh), stored('per_kwh', kwh), stored('high_hours', value => t('check.what.hours', { value: decimal(value, 0) }))]
      : []),
  ]
})
</script>

<template>
  <details class="ck-how" data-change>
    <summary>{{ t('check.what.change') }}</summary>
    <table class="ck-change">
      <thead>
        <tr><td /><th scope="col">{{ t('check.what.change_today') }}</th><th scope="col">{{ t('check.what.change_after') }}</th></tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="row.name" :data-row="row.name">
          <th scope="row">{{ t(`check.what.row.${row.name}`) }}</th>
          <td v-for="(cell, index) in row.cells" :key="index"><span>{{ cell[0] }}</span><small v-if="cell[1]">{{ cell[1] }}</small></td>
        </tr>
      </tbody>
    </table>
    <p>{{ t('check.what.change_note') }}</p>
    <p v-if="ageing">{{ t('check.what.ageing') }}</p>
  </details>
</template>
