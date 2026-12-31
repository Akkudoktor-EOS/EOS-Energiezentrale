<script setup lang="ts">
import {computed,ref} from 'vue'
import {useHost} from '@/composables/useHost'
import type {GridHistory} from '@/types/gridObservation'
import {linePath,tapContrast,type TapWeek} from './gridTaps'

import type { Step } from './gridSteps'

const props=defineProps<{
  report:GridHistory
  week?:TapWeek|null
  coarse?:{events:readonly Step[];steps:readonly (Step|null)[]}
}>()
const {decimal,t}=useHost()
const levels=[-2,-1,0,1,2]
const events=computed(()=>props.coarse
  ? props.coarse.events.map(e=>({time:new Date(e.b.time).toISOString(),dv:e.dv}))
  : props.week?.events??[])
const observed=computed(()=>{
  if(!props.coarse)return undefined
  const steps=props.coarse.steps
  const quarters=new Set<number>()
  for(let i=0;i<steps.length;i+=3){
    if(steps[i]&&steps[i+1]&&steps[i+2])quarters.add(i/3)
  }
  return quarters
})
const offset=ref<-1|0|1>(0)
const stats=computed(()=>tapContrast(events.value,props.report,offset.value,observed.value))
const quarters=computed(()=>props.report.history.filter(x=>x.index!=null&&levels.includes(x.index)))
const atZero=computed(()=>quarters.value.filter(x=>x.index===0).length)
// Dorn et al., KIT, doi:10.5281/zenodo.22826984 (CC BY 4.0).
// 2026-03-05 01:45 UTC. 100-ms samples averaged by second, expressed as percent
// change from each channel's first ten-second median. LV is the three-phase mean.
const traces=[
  {label:'110 kV',values:[0.013,-0.01,-0.014,0.004,0.021,0.021,0.01,-0.01,-0.006,-0.004,-0.023,0.003,0.011,-0.014,-0.017,-0.04,-0.043,-0.03,-0.04,-0.032,-0.021,-0.026,-0.021,0.037,0,0.004,-0.007,0.01,0.021,0.032,0.031,0.001,-0.009,0.008,-0.012,-0.011,-0.009,-0.023,-0.011,0.002,-0.004,0.018,-0.004,-0.008,-0.002,-0.04,-0.032,-0.029,-0.035,-0.044,-0.035,-0.03,-0.034,-0.038,-0.044,-0.014,-0.035,-0.017,0.002,-0.011]},
  {label:'20 kV',values:[0.015,-0.006,-0.014,0.002,0.018,0.019,0.008,-0.01,-0.006,-0.002,-0.021,0.003,0.013,-0.009,0.361,0.66,0.668,0.677,0.637,0.653,0.664,0.656,0.66,0.714,0.679,0.679,0.423,-0.002,-0.006,0.008,0.015,-0.007,-0.019,-0.008,-0.025,-0.025,-0.023,-0.037,-0.029,-0.014,-0.02,-0.003,-0.022,-0.024,0.3,0.638,0.653,0.648,0.639,0.635,0.644,0.649,0.643,0.641,0.635,0.341,-0.048,-0.044,-0.025,-0.03]},
  {label:'400 V',values:[0.014,-0.004,-0.01,0.003,0.018,0.018,0.008,-0.011,-0.006,-0.003,-0.019,0.002,0.013,-0.01,0.377,0.667,0.682,0.69,0.643,0.666,0.678,0.672,0.675,0.725,0.692,0.692,0.42,0.009,0.002,0.018,0.028,0.005,-0.006,0.003,-0.016,-0.012,-0.012,-0.027,-0.021,-0.006,-0.011,0.005,-0.014,-0.015,0.324,0.649,0.664,0.66,0.649,0.647,0.653,0.66,0.655,0.651,0.647,0.34,-0.043,-0.036,-0.02,-0.027]},
].map(x=>({...x,d:linePath(x.values,-.2,.9)}))
</script>
<template>
  <div class="gt-check" data-tap-check>
    <div>
      <b>{{ t('grid.tHome') }}</b>
      <div class="cg-row">
        <small>{{ t('grid.hits') }} · 15 min</small>
        <div class="ck-switch">
          <button type="button" data-before :aria-pressed="offset===-1" @click="offset=-1">{{ t('grid.before') }}</button>
          <button type="button" data-during :aria-pressed="offset===0" @click="offset=0">{{ t(coarse?'grid.tSteps':'grid.mMinute') }}</button>
          <button type="button" data-after :aria-pressed="offset===1" @click="offset=1">{{ t('grid.after') }}</button>
        </div>
      </div>
      <small v-if="offset===0">{{ t(coarse?'grid.fiveRank':'grid.tNiveau') }}</small>
      <small v-else>{{ t('grid.tLevel') }} · {{ offset===-1?'−15':'+15' }} min · ↑ {{ t('grid.tUp') }} · ↓ {{ t('grid.tDown') }}</small>
      <template v-if="stats.known">
        <div class="gt-hist">
          <div v-for="r in stats.histogram" :key="r.level" :class="r.level<0?'gt-down':r.level>0?'gt-up':''">
            <b>{{ r.count }}</b><small v-if="r.count">↑{{ r.up }} ↓{{ r.down }}</small><i :style="{height:86*r.count/stats.known+'px'}"></i>
            <span>{{ r.level>0?'+':'' }}{{ r.level }}</span>
          </div>
        </div>
        <b>{{ t('grid.tAtZero') }}</b>
        <div class="cg-row" data-tap-rate>
          <small>{{ t('grid.tCandidates') }} · {{ stats.neutral }} / {{ stats.known }}</small>
          <b>{{ decimal(100*stats.neutral/stats.known,1) }} %</b>
        </div>
        <div v-if="quarters.length" class="cg-row" data-week-rate>
          <small>{{ t('grid.tLevel') }} · 15 min · {{ atZero }} / {{ quarters.length }}</small>
          <b>{{ decimal(100*atZero/quarters.length,1) }} %</b>
        </div>
        <small>{{ t('grid.tUnranked') }} · {{ events.length-stats.known }}</small>
      </template>
      <small v-else>{{ t('grid.tNoRank') }}</small>
      <template v-if="offset===-1&&(coarse||week?.status==='ready')">
        <b>{{ t('grid.tLevel') }} → {{ t('grid.tCandidates') }} · +15 min</b>
        <small>{{ t(coarse?'grid.fiveFollow':'grid.minuteFollow') }}</small>
        <div v-for="r in stats.rates" :key="String(r.zero)" class="cg-row" data-lag-rate>
          <small>{{ t('grid.tLevel') }} {{ r.zero?'= 0':'≠ 0' }} · {{ r.count }} / {{ r.total }}</small>
          <b>{{ r.total?decimal(100*r.count/r.total,1)+' %':'—' }}</b>
        </div>
      </template>
      <p>{{ t('grid.tRankHelp') }}</p>
      <small v-if="report.limits.length===4">{{ t('grid.gLimits') }} · {{ t(report.basis==='corrected'?'grid.corrected':'grid.raw') }}<br>
        {{ report.limits.map(n=>decimal(n,2)+' V').join(' · ') }}</small>
    </div>
    <div>
      <b>{{ t('grid.tExample') }}</b>
      <small>KIT Campus Nord · 05.03.2026 · 01:45 UTC</small>
      <div v-for="(row,i) in traces" :key="row.label" class="gt-kit">
        <b>{{ row.label }}</b>
        <svg viewBox="0 0 1000 100" preserveAspectRatio="none" aria-hidden="true">
          <path d="M0 78h1000 M250 0v100 M500 0v100 M750 0v100" stroke="var(--edge)"/>
          <path :d="row.d" fill="none" :stroke="'var(--gl-l'+(i+1)+')'" stroke-width="2"/>
        </svg>
        <small><span>{{ decimal(.9,1) }} %</span><span>−{{ decimal(.2,1) }} %</span></small>
      </div>
      <div class="gt-ticks"><span v-for="v in [0,15,30,45,59]" :key="v">{{ v }} s</span></div>
      <small>{{ t('grid.tNorm') }}</small>
      <p>{{ t('grid.tField') }}</p>
      <small>{{ t('grid.tAttribution') }} · <a href="https://doi.org/10.5281/zenodo.22826984" target="_blank" rel="noopener noreferrer">Dorn et al., KIT</a> ·
        <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noopener noreferrer">CC BY 4.0</a></small>
    </div>
  </div>
</template>
