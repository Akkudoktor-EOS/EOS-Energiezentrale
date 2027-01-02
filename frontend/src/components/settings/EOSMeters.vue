<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref } from 'vue'
import { meterChoices, type MeterChoice } from '@/composables/useEOSSetup'
import { useSettingsStore, type EOSMeter } from '@/stores/settings'
import { RequestError } from '@/utils/bridge'

/** Who sends EOS each energy. Shown in every section while a meter needs a decision, else next to the EOS wizard. */
const props = defineProps<{ meters: readonly EOSMeter[] }>()
const { host } = useSettingsStore()
const { t } = host
const chosen = reactive<Record<string, MeterChoice | ''>>({})
const busy = ref(false)
const message = ref('')
let mounted = true
onBeforeUnmount(() => { mounted = false })

const problem = computed(() => props.meters.some(row => row.problem))
function choices(row: EOSMeter): MeterChoice[] {
  if (row.state === 'own') return []
  // A former key is renewed or taken back even while nothing is measured: no other meter is lost by it.
  if (row.state === 'outdated') return ['send']
  if (row.state === 'missing') return row.available ? ['send'] : []
  return meterChoices(row).filter(choice => choice !== 'leave' || row.state === 'parallel')
}
// A choice the changed state no longer offers is not sent.
const answers = computed(() => Object.fromEntries(props.meters
  .filter(row => choices(row).some(choice => choice === chosen[row.name])).map(row => [row.name, chosen[row.name]])))
const open = computed(() => Object.keys(answers.value).length > 0)

async function apply() {
  if (busy.value || !open.value) return
  busy.value = true
  message.value = ''
  try {
    await host.request('eos_setup', { operation: 'meters', choices: answers.value })
    if (!mounted) return
    for (const name of Object.keys(chosen)) chosen[name] = ''
    message.value = t('meters.done')
    await host.refresh()
  } catch (error) {
    if (!mounted) return
    const reason = error instanceof RequestError ? error.reason : null
    message.value = (reason ? host.lookup(`wizard.error_${reason}`) : undefined) ?? t('wizard.error_request')
  } finally { if (mounted) busy.value = false }
}
</script>

<template>
  <section class="eos-meters" data-eos-meters>
    <h2>{{ t('meters.title') }}</h2>
    <p class="footnote">{{ t('meters.info') }}</p>
    <p v-if="problem" role="alert" data-meter-problem><strong>{{ t('meters.problem') }}</strong></p>
    <form novalidate @submit.prevent="apply">
      <div class="fields">
        <div v-for="row in meters" :key="row.name" :data-meter="row.name" :data-state="row.state">
          <label>{{ t(`meters.name_${row.name}`) }}
            <select v-if="choices(row).length" :value="chosen[row.name] ?? ''" :name="`meter_${row.name}`" :disabled="busy" @change="chosen[row.name] = ($event.target as HTMLSelectElement).value as MeterChoice">
              <option value="">{{ t('meters.choose') }}</option>
              <option v-for="choice in choices(row)" :key="choice" :value="choice">{{ t(`meters.${choice}`) }}</option>
            </select>
          </label>
          <p class="footnote">{{ t(`meters.state_${row.state}`, { others: row.others.join(', ') }) }}<template v-if="!row.available"> {{ t('meters.unavailable') }}</template></p>
        </div>
      </div>
      <p v-if="meters.some(row => row.name === 'load' && row.others.length)" class="footnote">{{ t('meters.load_note') }}</p>
      <p v-if="meters.some(row => row.others.length)" class="footnote">{{ t('meters.automation') }}</p>
      <button v-if="meters.some(row => choices(row).length)" type="submit" class="btn" :disabled="busy || !open">{{ t('meters.apply') }}</button>
      <p v-if="message" role="status">{{ message }}</p>
    </form>
  </section>
</template>
