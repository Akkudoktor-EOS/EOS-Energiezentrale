<script setup lang="ts">
import { computed } from 'vue'
import type { CheckItem, CheckSystem } from '@/types/plantCheck'
import type { PlantCheckTexts } from '@/utils/plantCheck'

/** One card per solar system: the yield of the last months and whether anything stands out. */
const props = defineProps<{ systems: readonly CheckSystem[], findings: readonly CheckItem[], texts: PlantCheckTexts }>()
const emit = defineEmits<{ open: [signature: string] }>()

const cards = computed(() => props.systems.map((system, index) => {
  const found = system.findings.map(signature => props.findings.find(item => item.signature === signature))
    .filter((item): item is CheckItem => !!item)
  // The warning first, as the list below does.
  const first = found.find(item => item.severity === 'warning') ?? found[0]
  return {
    key: `${system.name}:${index}`,
    name: system.name,
    state: system.state,
    target: first?.signature,
    ...props.texts.system(system, first ? props.texts.shortOf(first) : ''),
  }
}))
</script>

<template>
  <div class="pc-systems" data-block="systems">
    <component
      :is="card.target ? 'button' : 'div'" v-for="card in cards" :key="card.key" class="pc-box pc-system"
      :class="`pc-is-${card.state}`" :type="card.target ? 'button' : undefined" @click="card.target && emit('open', card.target)"
    >
      <span class="pc-system-head">
        <b>{{ card.name }}</b>
        <svg class="pc-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
          <path v-if="card.state === 'warning'" d="M12 4 2.5 20h19L12 4ZM12 10v4.5M12 17.5v.01" />
          <path v-else-if="card.state === 'info'" d="M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18ZM12 11v5M12 8v.01" />
          <path v-else-if="card.state === 'ok'" d="m5 13 4 4L19 7" />
          <path v-else d="M5 12h14" />
        </svg>
      </span>
      <span class="pc-system-total">{{ card.total }}</span>
      <span class="pc-months" role="img" :aria-label="card.label">
        <i v-for="bar in card.bars" :key="bar.key" :title="bar.title"><u :style="{ height: bar.height }" /></i>
      </span>
      <span class="pc-system-state">{{ card.stateText }}</span>
    </component>
  </div>
</template>
