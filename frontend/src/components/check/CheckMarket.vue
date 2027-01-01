<script setup lang="ts">
import { computed } from 'vue'
import { useWhatIfStore } from '@/stores/whatIf'

/**
 * The exchange prices, in Germany only: the offer to load them, nothing being loaded before the person asks for it,
 * or where they come from and the way to stop loading them.
 */
const store = useWhatIfStore()
const { host, report, loading } = store
const { t } = host
const offer = computed(() => Boolean(report.value?.germany && !report.value.market.consent))
const arriving = computed(() => Boolean(report.value?.market.consent && !report.value.market.loaded && report.value.checking))
</script>

<template>
  <div v-if="offer" class="ck-market">
    <p>{{ t('check.market.text') }}</p>
    <button type="button" class="btn primary" :disabled="loading" @click="store.market(true)">{{ t('check.market.load') }}</button>
  </div>
  <p v-if="arriving" class="ck-small" role="status">{{ t('check.market.loading') }}</p>
  <p v-if="report?.market.consent" class="ck-small ck-source">
    <span>{{ t('check.market.source') }}</span>
    <button type="button" class="ck-link" :disabled="loading" @click="store.market(false)">{{ t('check.market.stop') }}</button>
  </p>
</template>
