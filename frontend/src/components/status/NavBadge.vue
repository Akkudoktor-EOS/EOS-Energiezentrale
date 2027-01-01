<script setup lang="ts">
import { computed } from 'vue'
import { useStatusStore } from '@/stores/status'
import { toneOf } from '@/utils/status'

/** What the tab of the check counts: its warnings and the open notices from a warning up. Notes do not count. */
const { notices, snapshot } = useStatusStore()
const pressing = computed(() => notices.value.filter(notice => notice.severity !== 'info'))
const count = computed(() => pressing.value.length + (snapshot.value.plant_check?.warnings.length ?? 0))
// The notices are sorted, so the first one is the most severe; findings of the check are warnings.
const tone = computed(() => toneOf(pressing.value[0]?.severity))
</script>

<template>
  <span id="nav-badge"><span v-if="count" class="badge" :class="`tone-${tone}`">{{ count }}</span></span>
</template>
