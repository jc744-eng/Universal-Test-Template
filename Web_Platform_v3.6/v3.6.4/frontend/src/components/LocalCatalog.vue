<template>
  <div class="catalog">
    <label :for="prefix + '-catalog'">目录协议（仅用于查询）</label>
    <div class="inline-row">
      <select class="select" :id="prefix + '-catalog'" v-model="protocol">
        <option value="">手动填写模型 ID</option>
        <option value="ollama">Ollama 原生目录</option>
        <option value="chat-completions">Chat Completions 兼容目录</option>
      </select>
      <button type="button" class="btn btn-sm" :id="prefix + '-discover'"
              :disabled="busy || !protocol || !endpoint?.trim()" @click="lookup">
        {{ busy ? '查询中…' : '查询目录' }}
      </button>
    </div>
    <small class="muted">匿名只读，不验证推理。本机服务可能转发请求，请先确认费用。</small>
    <div v-if="message" role="status" class="small">{{ message }}</div>
    <select v-if="models.length && !readonly" class="select" aria-label="从目录选择模型"
            :id="prefix + '-installed'" :value="selected ? model : ''"
            @change="choose($event.target.value)">
      <option value="">可选择模型或继续手填</option>
      <option v-for="item in models" :key="item.name" :value="item.name">{{ item.name }} · {{ state(item) }}</option>
    </select>
  </div>
</template>
<script setup>
import { computed, ref, watch } from 'vue'
import { api } from '../api'
const props = defineProps({ prefix: String, endpoint: String, model: String, readonly: Boolean })
const emit = defineEmits(['choose'])
const protocol = ref('')
const busy = ref(false)
const models = ref([])
const message = ref('')
const selected = computed(() => models.value.find(item => item.name === props.model))
const state = item => item.running == null ? '运行状态未知' : item.running ? '运行中' : '未运行'
let revision = 0
function reset() {
  revision++
  busy.value = false
  models.value = []
  message.value = ''
}
// A card's status belongs to one ID. An editable directory remains useful while typing.
watch([() => props.endpoint, protocol, () => props.readonly ? props.model : null],
      reset, { flush: 'sync' })
function choose(name) {
  if (models.value.some(item => item.name === name)) emit('choose', name)
}
async function lookup() {
  reset()
  const ticket = revision
  busy.value = true
  try {
    const res = await api.localModels(props.endpoint.trim(), protocol.value)
    if (ticket !== revision) return
    if (!res.available) throw new Error(res.error)
    models.value = res.models
    message.value = props.readonly
      ? (selected.value ? '目录包含此 ID · ' + state(selected.value) : '目录未列出此 ID。')
      : (res.models.length ? '目录返回 ' + res.models.length + ' 个模型。' : '目录为空，可手填模型 ID。')
  } catch (e) {
    if (ticket === revision) message.value = e.message
  } finally {
    if (ticket === revision) busy.value = false
  }
}
</script>
<style scoped>
.catalog { display:grid; gap:6px; margin-top:8px; min-width:0 }
.catalog select { min-width:0; max-width:100% }
</style>
