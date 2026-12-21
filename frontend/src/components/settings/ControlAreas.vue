<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { useSettingsStore } from '@/stores/settings'
import type { ControlArea, ControlKey, ControlTarget, MeasurementCheck, ShadowCommand, ShadowView } from '@/types/status'
import { createFormat } from '@/utils/format'
import { createMeasurementCheck } from '@/utils/measurementCheck'

/**
 * Storage and vehicle charging control are set separately to off, shadow mode (EOS computes and
 * records the commands, nothing is written) or on; the backend reports which areas have a matching
 * device and which of them can run in shadow mode. Each change needs a confirmation.
 */
const props = defineProps<{
  control: Readonly<Partial<Record<ControlKey, ControlArea>>> | undefined
  check: MeasurementCheck | null | undefined
  shadow?: ShadowView | undefined
  zone?: string | undefined
}>()
const { host, ready, control } = useSettingsStore()
const { t } = host
const { confirming, busy, result } = control
const root = ref<HTMLElement | null>(null)
// A clear finding of the check of the measurements, named once when an area is taken over.
const found = computed(() => createMeasurementCheck(host).unconfirmed(props.check))
const format = createFormat(host, () => props.zone)

const KEYS = ['battery', 'vehicle'] as const
const TARGETS = ['off', 'shadow', 'on'] as const satisfies readonly ControlTarget[]
// Commands shown per area; the backend keeps more.
const SHOWN = 20

const commands = ref<Partial<Record<ControlKey, readonly ShadowCommand[]>>>({})
const listFailed = ref(false)
let loading = false

// Changes whenever an area in shadow mode records a command or repeats it.
const stamp = computed(() => KEYS.map(key => (props.shadow?.[key]?.active ? `${key}:${props.shadow[key]?.version}` : '')).join('|'))

async function load() {
  if (loading) return
  loading = true
  const asked = stamp.value
  try {
    const answer = await host.request<ShadowView>('shadow')
    commands.value = { battery: answer.battery?.commands ?? [], vehicle: answer.vehicle?.commands ?? [] }
    listFailed.value = false
  } catch {
    listFailed.value = true
  } finally {
    loading = false
  }
  if (asked !== stamp.value && stamp.value.replace(/\|/g, '') !== '') await load()
}
watch(stamp, value => {
  if (value.replace(/\|/g, '') !== '') void load()
}, { immediate: true })

function listed(key: ControlKey) {
  return (commands.value[key] ?? []).slice(0, SHOWN).map(command => ({
    key: `${command.at}|${command.event ?? ''}`,
    time: format.dateTime(command.at),
    mode: command.mode ?? '',
    event: command.event ? host.lookup(`control.shadow_event.${command.event}`) ?? command.event : '',
    repeated: command.count > 1 ? t('control.shadow_repeated', { count: command.count, time: format.clock(command.last) }) : '',
    writes: Object.entries(command.writes),
  }))
}

const areas = computed(() => KEYS.map(key => {
  const view = props.control?.[key]
  const available = Boolean(view?.available)
  const mode = control.mode(key)
  const shadow = props.shadow?.[key]
  const asked = confirming.value === key && available
  const from = mode
  const to = control.target.value
  const texts: string[] = []
  if (asked) {
    if (to === 'on') texts.push(t(`control.area_confirm.${key}`))
    else if (to === 'off') texts.push(t(from === 'shadow' ? 'control.shadow_stop' : `control.area_release_confirm.${key}`))
    else {
      if (from === 'on') texts.push(t(`control.area_release_confirm.${key}`))
      texts.push(t('control.shadow_confirm'))
    }
  }
  return {
    key,
    available,
    mode,
    shadowAvailable: Boolean(shadow?.available),
    direct: Boolean(shadow?.direct),
    state: !available ? t(`control.area_unavailable.${key}`)
      : t(view?.release_pending ? 'control.area_releasing' : mode === 'on' ? 'control.area_on' : mode === 'shadow' ? 'control.area_shadow' : 'control.area_off'),
    confirming: asked,
    texts,
    confirmLabel: t(to === 'on' ? 'control.take_confirm' : to === 'shadow' ? 'control.shadow_start' : from === 'shadow' ? 'control.shadow_stop_confirm' : 'control.release_confirm'),
    danger: to === 'off' && from === 'on',
    // Only "on" starts control; shadow mode writes nothing and has no finding to confirm.
    takesOver: asked && to === 'on',
    list: mode === 'shadow' ? listed(key) : [],
  }
}))

async function ask(key: ControlKey, target: ControlTarget) {
  if (control.mode(key) === target) return
  control.ask(key, target)
  await nextTick()
  root.value?.querySelector<HTMLButtonElement>(`[data-control-area="${key}"] [data-area-action="confirm"]`)?.focus()
}
</script>

<template>
  <div id="control-areas" ref="root" class="control-areas">
    <div v-for="area in areas" :key="area.key" class="control-area" :data-control-area="area.key">
      <div><strong>{{ t(`control.area.${area.key}`) }}</strong><small class="control-area-state">{{ area.state }}</small></div>
      <div v-if="area.available" class="segctl small" role="group" :aria-label="t(`control.area.${area.key}`)">
        <button
          v-for="target in TARGETS"
          :key="target"
          type="button"
          data-area-action="set"
          :data-target="target"
          :aria-pressed="area.mode === target"
          :disabled="!ready || busy || Boolean(confirming) || (target === 'shadow' && !area.shadowAvailable && area.mode !== 'shadow')"
          @click="ask(area.key, target)"
        >{{ t(`control.mode_${target}`) }}</button>
      </div>
      <small v-if="area.available" class="control-area-note" data-shadow-note>{{ t(area.direct ? 'control.shadow_direct' : 'control.shadow_info') }}</small>
      <div v-if="area.confirming" class="control-area-confirm">
        <p v-for="text in area.texts" :key="text">{{ text }}</p>
        <div v-if="area.takesOver && found.length" class="check-confirm" data-check-confirm>
          <b>{{ t('control.take_check') }}</b>
          <ul><li v-for="item in found" :key="item">{{ item }}</li></ul>
          <p class="footnote">{{ t('control.take_check_hint') }}</p>
        </div>
        <div class="status-actions">
          <button type="button" :class="area.danger ? 'btn danger' : 'btn primary'" data-area-action="confirm" :disabled="busy" @click="control.confirm(area.key)">
            {{ area.confirmLabel }}
          </button>
          <button type="button" class="btn ghost" data-area-action="cancel" :disabled="busy" @click="control.cancel()">{{ t('control.cancel') }}</button>
        </div>
      </div>
      <div v-if="area.mode === 'shadow' && area.available" class="control-area-commands" data-shadow-commands>
        <strong>{{ t('control.shadow_commands') }}</strong>
        <small v-if="listFailed">{{ t('control.shadow_unavailable') }}</small>
        <small v-else-if="!area.list.length">{{ t('control.shadow_waiting') }}</small>
        <ol v-else>
          <li v-for="item in area.list" :key="item.key">
            <span>{{ item.time }}<template v-if="item.mode"> · {{ item.mode }}</template><template v-if="item.repeated"> · {{ item.repeated }}</template></span>
            <small v-if="item.event">{{ item.event }}</small>
            <small v-for="[entity, value] in item.writes" :key="entity"><code>{{ entity }}</code> → {{ value }}</small>
          </li>
        </ol>
      </div>
    </div>
  </div>
  <p id="control-result" class="footnote" role="status">{{ result }}</p>
</template>
