<template>
  <div class="model-connection" :data-testid="testId">
    <LocalCatalog v-if="local" :prefix="testId" :endpoint="endpoint" :model="model" readonly />
    <div v-else class="inline-row">
      <button type="button" class="btn btn-sm" :disabled="busy || !canCheck" @click="probe">
        {{ busy ? '正在检查…' : cloud ? '检查连通性' : '检查模型目录' }}
      </button>
      <span class="small muted" v-if="cloud">只查 AUP 状态与仓库元数据，不启动 GPU。</span>
      <span class="small muted" v-else>目录检查可选，使用{{ authLabel }}，不会推理。查询失败仍可手填模型 ID。请先确认服务商的查询收费规则。</span>
    </div>
    <div v-if="result" role="status" class="small alert connection-report"
         :class="result.ok ? 'alert-success' : (result.connected ? 'alert-warning' : 'alert-danger')">
      <template v-if="result.repository && result.aup">
        <strong>{{ result.mode === 'disabled' ? '云端已停用' : result.simulated ? '模拟环境' : '真实云端' }}</strong>
        <div>AUP · {{ result.aup.message }}</div>
        <div>仓库 · {{ result.repository.message }} {{ result.repository.revision?.slice(0, 12) }}</div>
        <div v-if="result.cache">上次缓存记录 · {{ result.cache.label }} {{ result.cache.checked_at }}</div>
        <div>本次未加载模型，未验证推理能力。</div>
      </template>
      <template v-else>{{ result.message }}</template>
    </div>
  </div>
</template>

<script setup>
import { computed, ref, watch } from 'vue'
import LocalCatalog from './LocalCatalog.vue'
import { api } from '../api'
import { useSavedKey } from '../utils/browserKeys'

const props = defineProps({
  cloud: Boolean, local: Boolean, testId: String,
  savedProfile: Object, remembering: Boolean,
  endpoint: String, model: String, envName: String, auth: String, temporaryKey: String,
  repository: String, revision: String, modelId: String,
})
const emit = defineEmits(['consumed'])
const busy = ref(false)
const result = ref(null)
const canCheck = computed(() => props.cloud
  ? Boolean(props.modelId || props.repository?.trim()) : Boolean(props.endpoint?.trim()))
const authLabel = computed(() => props.temporaryKey
  ? (props.remembering ? '已输入的密钥' : '临时密钥') : props.envName?.trim() ? '指定的密钥环境变量' : props.savedProfile ? '已保存的密钥' : '免认证方式')
let generation = 0
let clearing = false
function invalidate() {
  generation++
  result.value = null
  busy.value = false
}
watch(() => [props.endpoint, props.auth, props.model, props.envName, props.repository, props.revision,
  props.modelId, props.savedProfile?.savedKeyId], invalidate, { flush: 'sync' })
watch(() => props.temporaryKey, key => {
  if (!clearing || key) invalidate()
  clearing = false
}, { flush: 'sync' })

async function probe() {
  if (busy.value || !canCheck.value) return
  const body = props.cloud
    ? (props.modelId ? { model_id: props.modelId }
      : { repository_input: props.repository.trim(), revision: props.revision?.trim() || 'main' })
    : { endpoint: props.endpoint.trim(), model: props.model?.trim() || '',
        api_auth: props.auth || "bearer", api_key_env: props.envName?.trim() || '', api_key: props.temporaryKey || '' }
  if (props.temporaryKey && !props.remembering) {
    clearing = true
    emit('consumed')
  }
  const ticket = ++generation
  result.value = null
  busy.value = true
  try {
    if (props.savedProfile && !props.cloud && !props.local) {
      const request = { ...body, model_mode: 'api' }
      await useSavedKey(props.savedProfile, request)
      if (ticket !== generation) return
      body.api_key = request.api_key
    }
    const check = props.cloud ? api.probeCloud : api.probeExternal
    const report = await check(body)
    if (ticket === generation) result.value = report
  } catch (err) {
    if (ticket === generation) result.value = { ok: false, message: err.message }
  } finally {
    clearing = false
    if (ticket === generation) busy.value = false
  }
}
</script>

<style scoped>
.model-connection { margin: 8px 0; min-width: 0; }
.model-connection .inline-row { flex-wrap: wrap; gap: 8px; }
.connection-report { margin: 8px 0 0; overflow-wrap: anywhere; }
</style>
