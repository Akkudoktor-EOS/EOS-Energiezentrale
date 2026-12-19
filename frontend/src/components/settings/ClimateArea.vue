<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useClimate } from '@/composables/useClimate'
import { useSettingsStore } from '@/stores/settings'
import { CLIMATE_MODES, type ClimateDeviceSettings, type ClimateDeviceView, type ClimateMode, type ClimateView } from '@/types/climate'
import { createFormat } from '@/utils/format'

/**
 * Area "Wärme": climate devices set from the EOS heat plan. Off does nothing, trial operation
 * computes and shows the set points without writing, on sends them. The backend decides and
 * validates everything; this page only edits the settings and shows what the backend reports.
 */
const props = defineProps<{ view: ClimateView | undefined; zone: string | undefined }>()
const { host } = useSettingsStore()
const { t } = host
const format = createFormat(host, () => props.zone)
const climate = useClimate(host)
const { loaded, drafts, busy, message, dirty, free } = climate
const adding = ref('')
const asking = ref(false)
onMounted(() => { void climate.load() })

const mode = computed<ClimateMode>(() => props.view?.mode ?? loaded.value?.mode ?? 'off')
const temperatures = computed(() => loaded.value?.candidates.temperature ?? [])
const occupancy = computed(() => loaded.value?.candidates.occupancy ?? [])
const candidate = (entity: string) => loaded.value?.candidates.climate.find(item => item.entity === entity)
const status = (device: ClimateDeviceSettings): ClimateDeviceView | undefined => props.view?.devices.find(item => item.entity === device.entity)
const known = (entities: readonly { entity: string }[], value: string) => value === '' || entities.some(item => item.entity === value)
const knownFan = (device: ClimateDeviceSettings, value: string) => value === '' || (candidate(device.entity)?.fan_modes ?? []).includes(value)
const label = (device: ClimateDeviceSettings) => status(device)?.name || candidate(device.entity)?.name || device.entity
const temperature = (value: number | null | undefined) => (typeof value === 'number' ? `${host.decimal(value, 1)} °C` : '–')

function summary(device: ClimateDeviceSettings) {
  const row = status(device)
  if (!row) return mode.value === 'off' ? t('climate.status_idle') : t('climate.status_unknown')
  const parts = [t(`climate.status_${row.status}`)]
  const wanted = row.wanted
  if (wanted && row.status !== 'unavailable') {
    if (wanted.setpoint_c !== null) parts.push(`${t('climate.wanted')}: ${temperature(wanted.setpoint_c)}`)
    if (wanted.fan_mode) parts.push(`${t('climate.fan')}: ${wanted.fan_mode}`)
    parts.push(t(`climate.reason_${wanted.reason}`))
  }
  if (row.room_c !== null && row.room_c !== undefined) parts.push(`${t('climate.room')}: ${temperature(row.room_c)}`)
  if (typeof row.plan_w === 'number') {
    parts.push(t(row.plan_basis === 'electric' ? 'climate.planned_electric' : 'climate.planned_heat', { value: host.decimal(row.plan_w, 0) }))
  }
  if (row.protecting && wanted?.reason !== 'comfort_protection') parts.push(t('climate.protecting'))
  if (row.paused_until) parts.push(t('climate.paused_until', { time: format.when(row.paused_until) }))
  for (const warning of row.warnings ?? []) parts.push(t(`climate.warning_${warning}`))
  return parts.join(' · ')
}

const presence = computed(() => props.view?.presence)
const presenceText = computed(() => (presence.value && presence.value.state !== 'none'
  ? t(`climate.presence_${presence.value.state}`, { key: presence.value.key }) : ''))

function choose(next: ClimateMode) {
  if (next === mode.value || busy.value) return
  if (next === 'on') { asking.value = true; return }
  asking.value = false
  void climate.setMode(next)
}
function confirm() { asking.value = false; void climate.setMode('on') }
function addDevice() {
  if (!adding.value) return
  climate.add(adding.value)
  adding.value = ''
}
</script>

<template>
  <section id="climate-area" class="climate-area">
    <h2>{{ t('climate.title') }}</h2>
    <p class="footnote">{{ t('climate.intro') }}</p>
    <p v-if="loaded?.storage_error || view?.storage_error" class="footnote" role="alert" data-climate-note="storage">{{ t('climate.storage_invalid') }}</p>
    <p v-if="view?.failed" class="footnote" role="alert" data-climate-note="failed">{{ t('climate.failed') }}</p>
    <div class="status-actions" role="group" :aria-label="t('climate.mode')">
      <button
        v-for="item in CLIMATE_MODES" :key="item" type="button" :class="item === mode ? 'btn primary' : 'btn'"
        :aria-pressed="item === mode" :data-climate-mode="item" :disabled="busy || !loaded" @click="choose(item)"
      >{{ t(`climate.mode_${item}`) }}</button>
    </div>
    <p class="footnote" data-climate-note="mode">{{ t(`climate.mode_help_${mode}`) }}</p>
    <div v-if="asking" class="control-area-confirm" data-climate-confirm>
      <p>{{ t('climate.confirm_on') }}</p>
      <div class="status-actions">
        <button type="button" class="btn primary" data-climate-action="confirm" :disabled="busy" @click="confirm">{{ t('climate.confirm') }}</button>
        <button type="button" class="btn ghost" data-climate-action="cancel" :disabled="busy" @click="asking = false">{{ t('control.cancel') }}</button>
      </div>
    </div>
    <p v-if="view && view.planning === false" class="footnote" data-climate-note="planning">{{ t('climate.no_planning') }}</p>
    <p v-if="presenceText" class="footnote" data-climate-note="presence">{{ presenceText }}</p>

    <div v-for="device in drafts" :key="device.entity" class="control-area" data-climate-device :data-entity="device.entity">
      <div>
        <strong>{{ label(device) }}</strong>
        <small class="control-area-state" data-climate-status>{{ summary(device) }}</small>
      </div>
      <button type="button" class="btn ghost" data-climate-action="remove" :disabled="busy" @click="climate.remove(device.entity)">{{ t('climate.remove') }}</button>
      <details class="expert" :open="Boolean(device.entity) && !device.room_entity">
        <summary>{{ t('climate.settings') }}</summary>
        <div class="fields">
          <label>{{ t('climate.room_sensor') }}
            <select v-model="device.room_entity" name="room_entity" required>
              <option value="">{{ t('climate.choose') }}</option>
              <option v-if="!known(temperatures, device.room_entity)" :value="device.room_entity">{{ device.room_entity }}</option>
              <option v-for="item in temperatures" :key="item.entity" :value="item.entity">{{ item.name }}</option>
            </select>
          </label>
          <label>{{ t('climate.occupancy_sensor') }}
            <select v-model="device.occupancy_entity" name="occupancy_entity">
              <option value="">{{ t('climate.none') }}</option>
              <option v-if="!known(occupancy, device.occupancy_entity)" :value="device.occupancy_entity">{{ device.occupancy_entity }}</option>
              <option v-for="item in occupancy" :key="item.entity" :value="item.entity">{{ item.name }}</option>
            </select>
          </label>
          <label>{{ t('climate.nominal_w') }}<input v-model.number="device.nominal_w" name="nominal_w" type="number" min="300" max="20000" step="50" required></label>
          <label>{{ t('climate.manual_c') }}<input v-model.number="device.manual_c" name="manual_c" type="number" min="5" max="30" step="0.5" required></label>
          <label>{{ t('climate.hold_c') }}<input v-model.number="device.hold_c" name="hold_c" type="number" min="5" max="30" step="0.5" required></label>
          <label>{{ t('climate.hvac_mode') }}
            <select v-model="device.hvac_mode" name="hvac_mode">
              <option v-for="item in candidate(device.entity)?.hvac_modes ?? [device.hvac_mode]" :key="item" :value="item">{{ item }}</option>
            </select>
          </label>
          <label>{{ t('climate.fan_high') }}
            <select v-model="device.fan_high" name="fan_high">
              <option value="">{{ t('climate.fan_unchanged') }}</option>
              <option v-if="!knownFan(device, device.fan_high)" :value="device.fan_high">{{ device.fan_high }}</option>
              <option v-for="item in candidate(device.entity)?.fan_modes ?? []" :key="item" :value="item">{{ item }}</option>
            </select>
          </label>
          <label>{{ t('climate.fan_quiet') }}
            <select v-model="device.fan_quiet" name="fan_quiet">
              <option value="">{{ t('climate.fan_unchanged') }}</option>
              <option v-if="!knownFan(device, device.fan_quiet)" :value="device.fan_quiet">{{ device.fan_quiet }}</option>
              <option v-for="item in candidate(device.entity)?.fan_modes ?? []" :key="item" :value="item">{{ item }}</option>
            </select>
          </label>
        </div>
        <details class="expert">
          <summary>{{ t('settings.expert') }}</summary>
          <p class="footnote">{{ t('climate.expert_info') }}</p>
          <div class="fields">
            <label>{{ t('climate.reheat_w') }}<input v-model="device.reheat_w" name="reheat_w" type="number" min="1" max="20000" step="10" :placeholder="t('climate.derived')"></label>
            <label>{{ t('climate.boost_w') }}<input v-model="device.boost_w" name="boost_w" type="number" min="1" max="20000" step="10" :placeholder="t('climate.derived')"></label>
            <label>{{ t('climate.gap_hold_k') }}<input v-model.number="device.gap_hold_k" name="gap_hold_k" type="number" min="0" max="6" step="0.5" required></label>
            <label>{{ t('climate.gap_reheat_k') }}<input v-model.number="device.gap_reheat_k" name="gap_reheat_k" type="number" min="0" max="8" step="0.5" required></label>
            <label>{{ t('climate.gap_boost_k') }}<input v-model.number="device.gap_boost_k" name="gap_boost_k" type="number" min="0" max="10" step="0.5" required></label>
            <label>{{ t('climate.sensor_offset_k') }}<input v-model.number="device.sensor_offset_k" name="sensor_offset_k" type="number" min="-5" max="8" step="0.5" required></label>
            <label>{{ t('climate.comfort_margin_k') }}<input v-model.number="device.comfort_margin_k" name="comfort_margin_k" type="number" min="0" max="2" step="0.1" required></label>
            <label>{{ t('climate.plan_max_age_min') }}<input v-model.number="device.plan_max_age_min" name="plan_max_age_min" type="number" min="5" max="120" step="1" required></label>
            <label>{{ t('climate.manual_pause_min') }}<input v-model.number="device.manual_pause_min" name="manual_pause_min" type="number" min="0" max="720" step="5" required></label>
            <label>{{ t('climate.repeat_min') }}<input v-model.number="device.repeat_min" name="repeat_min" type="number" min="0" max="240" step="5" required></label>
          </div>
        </details>
      </details>
    </div>

    <p v-if="loaded?.defaults.nominal_source === 'eos'" class="footnote" data-climate-note="nominal">{{ t('climate.nominal_from_eos', { power: host.decimal(loaded.defaults.device.nominal_w, 0) }) }}</p>
    <div v-if="loaded" class="fields">
      <label>{{ t('climate.add') }}
        <select v-model="adding" name="climate_candidate" :disabled="busy || !free.length">
          <option value="">{{ free.length ? t('climate.choose') : t('climate.no_candidates') }}</option>
          <option v-for="item in free" :key="item.entity" :value="item.entity">{{ item.name }} ({{ item.entity }})</option>
        </select>
      </label>
      <button type="button" class="btn" data-climate-action="add" :disabled="busy || !adding" @click="addDevice">{{ t('climate.add_button') }}</button>
    </div>
    <div v-if="dirty" class="status-actions">
      <button type="button" class="btn primary" data-climate-action="save" :disabled="busy" @click="climate.save()">{{ t('settings.save') }}</button>
      <button type="button" class="btn ghost" data-climate-action="discard" :disabled="busy" @click="climate.discard()">{{ t('settings.discard') }}</button>
    </div>
    <p class="footnote" role="status" data-climate-note="message">{{ message }}</p>
  </section>
</template>
