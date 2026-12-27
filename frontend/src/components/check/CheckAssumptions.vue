<script setup lang="ts">
import { computed, ref } from 'vue'
import { useWhatIfStore } from '@/stores/whatIf'
import type { AssumptionName } from '@/types/whatIf'

/** What cannot be measured, for the person to change. Outside Germany there are no exchange prices and no section 14a. */
const store = useWhatIfStore()
const { host, report, loading } = store
const { t, decimal } = host
const GERMAN: readonly AssumptionName[] = ['surcharge_ct', 'reduction_eur', 'marketing_fee_eur']
const NAMES: readonly AssumptionName[] = [
  'fixed_price_ct', 'feed_in_ct', 'new_feed_in_ct', 'surcharge_ct', 'reduction_eur', 'marketing_fee_eur', 'solar_cost_eur',
  'storage_cost_eur',
]
const invalid = ref('')

const fields = computed(() => {
  const data = report.value
  if (!data) return []
  // Today's feed-in payment only says something with a solar system.
  const shown = NAMES.filter(name => (data.germany || !GERMAN.includes(name))
    && (name !== 'feed_in_ct' || data.result?.has_solar))
  return shown.map(name => ({
    name,
    label: t(`check.assume.${name}`),
    ...data.assumptions[name],
    min: data.limits[name][0],
    max: data.limits[name][1],
  }))
})

/** A value within the limits is sent at once; another one only says what is allowed. */
function save(name: AssumptionName, min: number, max: number, event: Event): void {
  const input = event.target as HTMLInputElement
  const value = input.value.trim() === '' ? NaN : Number(input.value)
  if (!Number.isFinite(value) || value < min || value > max) {
    invalid.value = t('check.assume.range', { min: decimal(min, 0), max: decimal(max, 0) })
    return
  }
  invalid.value = ''
  void store.assume({ [name]: value })
}

function reset(): void {
  invalid.value = ''
  void store.assume(null)
}
</script>

<template>
  <details v-if="fields.length" class="ck-how ck-assume">
    <summary>{{ t('check.assume.title') }}</summary>
    <div class="ck-fields">
      <label v-for="field in fields" :key="field.name" :data-field="field.name">
        <span>{{ field.label }}<em v-if="field.recognised">{{ t('check.assume.recognised') }}</em></span>
        <input type="number" step="any" inputmode="decimal" :min="field.min" :max="field.max" :value="field.value" @change="save(field.name, field.min, field.max, $event)">
      </label>
    </div>
    <p v-if="invalid" class="pc-problem tone-warn" role="alert">{{ invalid }}</p>
    <button type="button" class="btn" :disabled="loading" @click="reset">{{ t('check.assume.reset') }}</button>
  </details>
</template>
