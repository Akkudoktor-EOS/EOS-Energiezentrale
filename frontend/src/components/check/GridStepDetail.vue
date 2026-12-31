<script setup lang="ts">
import { computed } from 'vue'
import { useHost,useSnapshot } from '@/composables/useHost'
import { createFormat } from '@/utils/format'
import { STEP_MS, type Step, type analyseSteps } from './gridSteps'
const props=defineProps<{ source:ReturnType<typeof analyseSteps>; step:Step; status:string|undefined }>()
const emit=defineEmits<{pick:[i:number]}>()
const host=useHost()
const snapshot=useSnapshot()
const dateFmt=createFormat(host,()=>snapshot.value.zone)
const {decimal,t}=host
const show=(v:number|null,places=2,sign=false)=>v==null?'—':(sign&&v>0?'+':'')+decimal(v,places).replace(/^-/, '−')
const rows=computed(()=>{
  const {a,b,delta,dv,dp}=props.step
  return [...delta.map((d,i)=>({name:'L'+(i+1),a:a.u[i]!,b:b.u[i]!,d,unit:'V',digits:2})),
    {name:'Ø',a:a.mean,b:b.mean,d:dv,unit:'V',digits:2},
    {name:'P',a:a.p,b:b.p,d:dp,unit:'W',digits:1},
    {name:t('grid.gSpread'),a:a.spread,b:b.spread,d:b.spread-a.spread,unit:'V',digits:2}]
})
const clock=(offset:number)=>dateFmt.date(props.step.b.time+offset*STEP_MS,{hour:'2-digit',minute:'2-digit'})
const zoom=computed(()=>{
  const {i,b}=props.step
  const samples=Array.from({length:12},(_,k)=>{
    const sample=props.source.samples[i+k-6]
    return sample && sample.time===b.time+(k-6)*STEP_MS ?sample:null
  })
  const values=samples.flatMap(s=>s?s.u:[])
  const min=Math.floor(Math.min(...values)-.2),max=Math.ceil(Math.max(...values)+.2)
  const getY=(u:number)=>96-92*(u-min)/(max-min)
  const path=[0,1,2].map(j=>samples.map((s,k)=>s?(samples[k-1]?'V':'M'+k*50+' ')+getY(s.u[j]!).toFixed(2)+'H'+(k+1)*50:'').join(''))
  return {min,max,path}
})
function select(e:MouseEvent){
  const r=(e.currentTarget as HTMLElement).getBoundingClientRect()
  if(r.width)emit('pick',props.step.i-6+Math.max(0,Math.min(11,Math.floor(12*(e.clientX-r.left)/r.width))))
}
</script>
<template>
  <div class="gl-detail" data-gradient-detail>
    <div>
      <div class="cg-row"><b>{{ t('grid.gTrace') }}</b><small>{{ clock(-6) }} – {{ clock(6) }}</small></div>
      <div class="gl-zoom">
        <svg @click="select" viewBox="0 0 600 100" preserveAspectRatio="none" aria-hidden="true">
          <rect x="200" width="100" height="100" fill="var(--cg-raw)" opacity=".10"/>
          <rect x="300" width="100" height="100" fill="var(--cg-clean)" opacity=".12"/>
          <path v-for="k in 11" :key="k" :d="'M'+k*50+' 0v100'" stroke="var(--edge)"/>
          <path d="M0 4H600M0 50H600M0 96H600" stroke="var(--edge)"/>
          <path d="M300 0v100" stroke="var(--ink)" stroke-dasharray="4 2"/>
          <path v-for="(line,j) in zoom.path" :key="j" :d="line" fill="none" :stroke="'var(--gl-l'+(j+1)+')'" stroke-width="2.3"/>
        </svg>
        <div><small v-for="u in [zoom.max,(zoom.max+zoom.min)/2,zoom.min]" :key="u">{{ show(u,1) }} V</small></div>
      </div>
      <div class="cg-row gl-clock"><span v-for="k in [-6,-3,0,3,6]" :key="k">{{ clock(k) }}</span></div>
    </div>
    <table class="cw-table gl-table">
      <thead><tr><th>5 min</th><th>{{ clock(-1) }}</th><th>{{ clock(0) }}</th><th>Δ</th></tr></thead>
      <tbody><tr v-for="(r,j) in rows" :key="r.name">
        <th :style="j<3?{color:'var(--gl-l'+(j+1)+')'}:{}">{{ r.name }}</th>
        <td>{{ show(r.a,r.digits) }}</td><td>{{ show(r.b,r.digits) }}</td>
        <td><b>{{ show(r.d,r.digits,true) }} {{ r.unit }}</b></td>
      </tr></tbody>
    </table>
    <div class="cg-row gl-check"><span>{{ t('grid.gBrief') }}</span>
      <b>ΔŪ {{ show(step.holdV,2,true) }} V</b>
      <b>ΔP {{ show(step.holdP,1,true) }} W</b>
      <strong :class="status==='lasting'?'cg-clean-text':''">{{ t('grid.'+(status||'gNoEvent')) }}</strong>
    </div>
  </div>
</template>
