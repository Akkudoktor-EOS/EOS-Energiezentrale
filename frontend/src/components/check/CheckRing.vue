<script setup lang="ts">
import { computed } from 'vue'
import type { CheckRingPart } from '@/types/plantCheck'

/** A ring with one part per check in the colour of its state, with an optional count in the middle. */
const props = defineProps<{
  parts: readonly CheckRingPart[]
  size: number
  /** Says for screen readers what the ring shows; without it the ring is decoration next to a text. */
  label?: string
  value?: string
  caption?: string
}>()

/** Each part takes ten units of the circle, with a gap of 1.4. */
const segments = computed(() => props.parts.map((part, index) => ({
  ...part,
  dash: `8.6 ${10 * props.parts.length - 8.6}`,
  offset: -(10 * index + 0.7),
})))
</script>

<template>
  <svg
    class="pc-ring" viewBox="0 0 120 120" :width="size" :height="size" :role="label ? 'img' : undefined" :aria-label="label"
    :aria-hidden="label ? undefined : 'true'" focusable="false"
  >
    <circle v-if="!parts.length" class="pc-ring-empty" cx="60" cy="60" r="50" />
    <circle
      v-for="segment in segments" :key="segment.check" :class="`pc-ring-${segment.state}`" cx="60" cy="60" r="50"
      :pathLength="10 * parts.length" :stroke-dasharray="segment.dash" :stroke-dashoffset="segment.offset" transform="rotate(-90 60 60)"
    />
    <template v-if="value">
      <text class="pc-ring-value" x="60" y="62">{{ value }}</text>
      <text class="pc-ring-caption" x="60" y="80">{{ caption }}</text>
    </template>
  </svg>
</template>
