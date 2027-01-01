<script setup lang="ts">
import { computed, ref } from 'vue'
import { useWhatIfStore } from '@/stores/whatIf'
import type { AssumptionName, StorageMode } from '@/types/whatIf'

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
const details = ref<HTMLDetailsElement | null>(null)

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

/** Enter also takes a value that already stands there as the own one; a changed one is sent by the change. */
function keep(name: AssumptionName, value: number, event: Event): void {
  if (Number((event.target as HTMLInputElement).value) === value) void store.assume({ [name]: value })
}

function choose(event: Event): void {
  invalid.value = ''
  void store.assume({ storage_mode: (event.target as HTMLSelectElement).value as StorageMode })
}

function reset(): void {
  invalid.value = ''
  void store.assume(null)
}

/** Opens the fields and goes to one of them. */
function enter(name: AssumptionName): void {
  if (!details.value) return
  details.value.open = true
  const input = details.value.querySelector<HTMLInputElement>(`[data-field="${name}"] input`)
  input?.focus()
  input?.select()
}
defineExpose({ enter })
</script>

<template>
  <details v-if="fields.length" ref="details" class="ck-how ck-assume">
    <summary>{{ t('check.assume.title') }}</summary>
    <div class="ck-fields">
      <label v-for="field in fields" :key="field.name" :data-field="field.name">
        <span>{{ field.label }}<em v-if="field.recognised">{{ t('check.assume.recognised') }}</em></span>
        <input
          type="number" step="any" inputmode="decimal" :min="field.min" :max="field.max" :value="field.value"
          @change="save(field.name, field.min, field.max, $event)" @keydown.enter="keep(field.name, field.value, $event)"
        >
        <small v-if="field.name === 'marketing_fee_eur'">{{ t('check.assume.marketing_fee_hint') }}</small>
      </label>
      <label v-if="report?.mode" data-field="storage_mode">
        <span>{{ t('check.assume.storage_mode') }}</span>
        <select :value="report.mode.value" @change="choose">
          <option v-for="option in report.mode.options" :key="option" :value="option">{{ t(`check.assume.mode.${option}`) }}</option>
        </select>
      </label>
    </div>
    <p v-if="invalid" class="pc-problem tone-warn" role="alert">{{ invalid }}</p>
    <button type="button" class="btn" :disabled="loading" @click="reset">{{ t('check.assume.reset') }}</button>
  </details>
</template>
