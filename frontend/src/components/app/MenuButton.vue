<script setup lang="ts">
/** Opens the sidebar of Home Assistant while it is hidden, like the menu button of its own pages. */
defineProps<{ label: string }>()
defineEmits<{ open: [] }>()
</script>

<template>
  <button type="button" class="ha-menu" :aria-label="label" :title="label" @click="$emit('open')">
    <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M3 6h18M3 12h18M3 18h18" /></svg>
  </button>
</template>
