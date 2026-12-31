<script setup lang="ts">
import { ref, useId } from 'vue'
import CheckGrid from '@/components/check/CheckGrid.vue'
import { useHost } from '@/composables/useHost'

defineProps<{ tick: number }>()
const { t } = useHost()
const expanded = ref(false)
const target = useId()
</script>

<template>
  <div class="grid-monitor">
    <button type="button" class="plan-link" data-area="grid" :aria-expanded="expanded"
      :aria-controls="target" @click="expanded = !expanded">
      {{ t('grid.monitor') }} · {{ t('grid.alpha') }}
      <span aria-hidden="true">{{ expanded ? '▴' : '▾' }}</span>
    </button>
    <div :id="target" :hidden="!expanded">
      <CheckGrid v-if="expanded" :tick="tick" />
    </div>
  </div>
</template>
