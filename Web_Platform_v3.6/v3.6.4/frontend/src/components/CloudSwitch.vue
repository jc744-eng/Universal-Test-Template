<template>
  <div v-if="state && state.mode !== 'mock'" class="cloud-switch" data-testid="aup-runtime">
    <span class="pill" :class="state.enabled ? (state.offline_substitute ? 'pill-warning' : 'pill-success') : 'pill-muted'"
          :data-testid="state.enabled ? 'cm-live-mode-pill' : 'aup-disabled'" aria-live="polite">
      {{ label }}
    </span>
    <button v-if="state.can_switch" type="button" class="btn btn-sm" :class="{'btn-primary': !state.enabled}"
            :disabled="busy || blocked" data-testid="aup-toggle" @click="toggle">
      {{ busy ? '正在核对…' : state.enabled ? '关闭云端' : '启用云端' }}
    </button>
    <span v-if="state.can_switch" class="small muted">
      {{ state.enabled ? '仅关闭网站连接，不代替 GPU 关机' : '只检查连接，不启动 GPU' }}
    </span>
    <span v-if="failure" role="alert" class="small switch-error">{{ failure }}</span>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import { api } from '../api'

const props = defineProps({ state: Object, blocked: Boolean })
const emit = defineEmits(['changed'])
const busy = ref(false)
const failure = ref('')
const label = computed(() => {
  if (!props.state.enabled) return 'AUP 云端未启用'
  if (props.state.offline_substitute) return '离线替代云端（live 生产调用链）'
  return props.state.token_configured ? 'AUP 真实云端已启用' : 'AUP 已启用 · 缺少凭据'
})

// Other tabs receive a refresh signal only. Only the server can supply the mode.
const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('utt-aup-runtime') : null
async function sync() {
  try {
    const latest = await api.aupRuntime()
    if (latest.revision !== props.state?.revision) emit('changed', latest)
  } catch {
    failure.value = '云端状态未确认，请刷新页面。'
  }
}
if (channel) channel.onmessage = sync
onBeforeUnmount(() => { if (channel) { channel.onmessage = null; channel.close() } })

async function toggle() {
  if (busy.value || !props.state?.can_switch || props.blocked) return
  busy.value = true
  failure.value = ''
  try {
    const latest = await api.setAupRuntime(!props.state.enabled, props.state.revision)
    if (channel?.onmessage) channel.postMessage('refresh')
    emit('changed', latest)
  } catch (e) {
    failure.value = e.message || '切换失败，请确认云端状态。'
    await sync()
  } finally {
    busy.value = false
  }
}
</script>

<style scoped>
.cloud-switch { display:flex; flex-wrap:wrap; gap:8px; align-items:center; min-width:0; }
.switch-error { flex-basis:100%; color:var(--danger); overflow-wrap:anywhere; }
</style>

