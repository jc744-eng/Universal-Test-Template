<template>
  <template v-if="compact">
    <button v-if="clock" type="button" class="btn btn-sm runtime-link" :class="clock.level"
      :title="description" :aria-label="description" data-testid="aup-clock-link" @click="$emit('open')">
      <UiIcon name="clock" />
      <span>AUP</span>
      <span v-if="clock.level==='expired'">已到时 · 待核对</span>
      <span v-else-if="clock.level==='unknown'">时间待核对</span>
      <template v-else><span class="remaining-label">预计剩余</span><b>{{ clock.text }}</b></template>
    </button>
    <button v-else-if="liveLabel" class="btn btn-sm v4-live" @click="$emit('open')">{{ liveLabel }}</button>
  </template>
  <section v-else ref="details" class="runtime" :class="clock?.level" aria-label="AUP 运行倒计时" data-testid="aup-countdown">
    <div class="time-value">
      <UiIcon name="clock" />
      <div v-if="clock">
        <span>{{ clock.level === 'expired' ? '预计时长已用完' : '预计剩余时间' }}</span>
        <strong role="timer" aria-live="off">{{ clock.text }}</strong>
      </div>
      <span v-else>请同步核对运行时间</span>
      <slot />
    </div>
    <div v-if="clock" class="time-detail">
      <template v-if="clock.end">
        <div class="time-range"><span>本场 {{ clock.minutes }} 分钟</span><span>预计 <b>{{ clock.end }}</b> 到时</span></div>
        <div class="time-track" aria-hidden="true"><span :style="{ width: clock.percent + '%' }"></span></div>
      </template>
      <span class="time-note" role="status">{{ clock.note }}</span>
    </div>
  </section>
</template>

<script setup>
import { computed, inject, ref, watch } from 'vue'
import UiIcon from './UiIcon.vue'
import { cloudTimeKey } from '../useCloudTime'
import { liveLabel } from '../selection'

const props=defineProps({ compact: Boolean, focusRequest:Number })
defineEmits(['open'])
const { clock } = inject(cloudTimeKey)
const details=ref(null)
let lastRequest=0
watch([details,()=>props.focusRequest],([section,request])=>{
  if(!section || !request || request===lastRequest)return
  lastRequest=request
  section.scrollIntoView({block:'center'})
},{flush:'post'})
const description = computed(() => {
  const t = clock.value
  if (!t) return ''
  const time = t.end ? '预计剩余 ' + t.text + '，预计 ' + t.end + ' 到时。' : ''
  const memory = liveLabel.value.includes('可用') ? ' ' + liveLabel.value : ''
  return '查看 AUP 运行环境。' + time + t.note + memory
})
</script>

<style scoped>
.runtime,.runtime-link {
  --ink:#254db1; --line:#ccdcff; --paper:#f3f7ff; --fill:#4264da;
  color:var(--ink); background:var(--paper); border-color:var(--line);
}
.warning,.unknown { --ink:#874907; --line:#f4d496; --paper:#fffaed; --fill:#d98c16; }
.urgent,.expired { --ink:#ab232e; --line:#fac5cd; --paper:#fff5f5; --fill:#dc394c; }
.runtime-link { flex:none; gap:6px; white-space:nowrap; font-variant-numeric:tabular-nums; }
.runtime-link:hover:not(:disabled) { color:var(--ink); border-color:var(--fill); background:var(--paper); }
.runtime-link b { font-size:14px; }
.runtime { padding:12px 14px; display:grid; gap:9px; border:1px solid var(--line); border-radius:11px; min-width:0; scroll-margin-block:95px 22px }
.time-value { display:flex; flex-wrap:wrap; gap:7px; align-items:center; font-size:13px; font-weight:600; }
.time-value>div { display:flex; flex:1 1 auto; flex-wrap:wrap; align-items:center; gap:5px 9px; }
.time-value>.ui-icon { font-size:20px; }
.time-value strong { font-size:24px; line-height:1.15; font-weight:700; font-variant-numeric:tabular-nums; }
.time-detail { flex:1; min-width:0; }
.time-range { display:flex; align-items:baseline; justify-content:space-between; flex-wrap:wrap; gap:3px 12px; font-size:13px; }
.time-range b { font-variant-numeric:tabular-nums; }
.time-track { margin:6px 0; height:6px; background:var(--line); border-radius:6px; overflow:hidden; }
.time-track span { display:block; height:100%; border-radius:inherit; background:var(--fill); }
.time-note { display:block; font-size:12px; line-height:1.5; }
@media(max-width:1080px) {
  .remaining-label { display:none; }
}
@media(max-width:670px) {
  .time-value strong { font-size:22px; }
  .runtime-link { padding-inline:7px; gap:4px; }
}
@media(max-width:560px) {
  :global(.main .topbar:has(.runtime-link)) { flex-wrap:wrap; }
  :global(.topbar:has(.runtime-link) .topbar-title) { flex:1; }
  :global(.topbar:has(.runtime-link) .topbar-right) { flex:1 0 100%; }
  .runtime-link { margin-right:auto; }
  .remaining-label { display:inline; }
}
@media(max-width:420px) {
  .runtime-link .ui-icon { display:none; }
  .runtime-link b { font-size:13px; }
}
</style>
