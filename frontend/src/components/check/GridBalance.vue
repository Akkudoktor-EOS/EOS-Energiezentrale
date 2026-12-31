<script setup lang="ts">
import { useHost } from '@/composables/useHost'
defineProps<{raw :number|null|undefined; clean :number|null|undefined; power :number|null|undefined; pv :number|null|undefined; slope:number|null; fine?:boolean}>()
const {decimal,t}=useHost()
const v=(z:number|null|undefined,k=2,signed=false)=>z==null?'—':
  (signed && z>0?'+':'')+decimal(z,k).replace(/^-/, '−')
</script>
<template>
  <div class="gl-balance" data-balance>
    <div><small>{{ t('grid.pv') }} · 15 min</small><b>{{ v(pv,3) }} kW</b></div>
    <span aria-hidden="true">→</span>
    <div><small>{{ t('grid.gNet') }} · {{ fine?5:15 }} min</small><b>{{ v(power,3,true) }} kW</b></div>
    <div class="gl-math" v-if="raw!=null && clean!=null && power!=null && slope!=null">
      <small>{{ t('grid.raw') }} + k × Pₙₑₜ = {{ t('grid.corrected') }}</small>
      <b><span class="cg-raw-text">{{ v(raw,3) }} V</span> {{ clean>=raw?'+':'−' }}
        <span data-shift>{{ v(Math.abs(clean-raw),3) }} V</span> ≈ <span class="cg-clean-text">{{ v(clean,3) }} V</span></b>
    </div>
    <div v-if="slope!=null && clean!=null"><small>k</small><b>{{ v(slope,4) }} V/kW</b></div>
    <small v-else>{{ t('grid.rawonly') }}</small>
  </div>
</template>
