<script setup lang="ts">
import { computed } from 'vue'
import { useStatusStore } from '@/stores/status'

/** A short look at the notices: a few open and resolved ones, with the way to all of them. */
const OPEN = 3
const RESOLVED = 2

const { host, notices, snapshot, texts } = useStatusStore()
const open = computed(() => notices.value.slice(0, OPEN).map((notice, index) => ({
  key: notice.id ?? `${notice.message}:${index}`,
  ...texts.card(notice, false),
})))
const resolved = computed(() => (snapshot.value.resolved_notices ?? []).slice(0, RESOLVED).map((item, index) => ({
  key: `${item.id ?? item.code}:${item.at}:${index}`,
  ...texts.resolved(item),
})))
</script>

<template>
  <div class="pc-box" data-block="notices">
    <h2>{{ host.t('plant_check.notices') }}</h2>
    <p v-for="notice in open" :key="notice.key" class="pc-notice" :class="`tone-${notice.tone}`">
      <b>{{ notice.text }}</b>
      <small><span class="pc-severity">{{ notice.severity }}</span><template v-if="notice.meta"> · {{ notice.meta }}</template></small>
    </p>
    <p v-if="!open.length" class="pc-notice">{{ host.t('plant_check.notices_none') }}</p>
    <p v-for="item in resolved" :key="item.key" class="pc-notice pc-resolved">
      <b>{{ item.text }}</b>
      <small>{{ item.detail }}</small>
    </p>
    <a class="plan-link" href="#notices">{{ host.t('plant_check.all_notices') }}</a>
  </div>
</template>
