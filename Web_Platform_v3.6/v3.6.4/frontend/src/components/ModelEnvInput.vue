<template>
  <div class="env-input">
    <div class="env-controls">
      <input :id="id" class="input" :class="{ 'credential-env': !endpoint }"
        v-model.trim="value" :placeholder="placeholder" autocomplete="off" />
      <el-select class="env-select" :data-testid="id + '-picker'" model-value="" filterable
        :aria-label="endpoint ? '选择接口地址环境变量' : '选择密钥环境变量'"
        :loading="loading" placeholder="环境变量" no-match-text="没有匹配的变量"
        :no-data-text="failure || '未检测到相关变量，可手动填写'"
        :fit-input-width="false" @visible-change="loadNames" @change="selectName">
        <el-option v-for="name in names" :key="name" :value="name" :label="name" />
      </el-select>
    </div>
    <div v-if="failure" class="field-hint env-error" role="alert">{{ failure }}</div>
    <div v-else-if="resolving" class="field-hint" role="status">正在读取接口地址…</div>
    <div v-else-if="selected && selected.endpoint === value" class="field-hint" role="status">
      已从 {{ selected.name }} 填入地址<span v-if="selected.added">，已补全 {{ selected.added }}</span>。请核对后使用。
    </div>
  </div>
</template>

<script setup>
import { onBeforeUnmount, ref, watch } from 'vue'
import { api } from '../api'

const props = defineProps({ id: String, placeholder: String, endpoint: Boolean, protocol: String })
const value = defineModel({ default: '' })
const names = ref([])
const loading = ref(false)
const failure = ref('')
const selected = ref(null)
const resolving = ref(false)
let revision = 0
function invalidate() {
  revision++
  failure.value = ''
  resolving.value = false
  selected.value = null
}
watch(value, current => {
  if (selected.value?.endpoint !== current) invalidate()
}, { flush: 'sync' })
watch(() => props.protocol, invalidate, { flush: 'sync' })
onBeforeUnmount(invalidate)

async function loadNames(open) {
  if (!open || loading.value) return
  loading.value = true
  failure.value = ''
  names.value = []
  try {
    const found = await api.modelEnvironment()
    names.value = props.endpoint ? found.endpoints : found.keys
  } catch {
    failure.value = '无法读取本机变量列表，可手动填写。'
  } finally {
    loading.value = false
  }
}

async function selectName(name) {
  if (!props.endpoint) {
    value.value = name
    return
  }
  const ticket = ++revision
  resolving.value = true
  failure.value = ''
  try {
    const result = await api.modelEnvironment({ name, protocol: props.protocol || 'chat' })
    if (ticket !== revision) return
    selected.value = { ...result, name }
    value.value = result.endpoint
  } catch (e) {
    if (ticket === revision) failure.value = (e.message || '未能读取该地址。') + (value.value ? '原地址未改变。' : '')
  } finally {
    if (ticket === revision) resolving.value = false
  }
}
</script>

<style scoped>
.env-input { min-width: 0; flex: 1; }
.env-controls { display: flex; align-items: stretch; gap: 6px; }
.env-controls .input { min-width: 0; flex: 1; }
.env-select { flex: 0 0 108px; width: 108px; }
.env-select :deep(.el-select__wrapper) { min-height: 36px; border-radius: 7px; }
.env-select :deep(.el-select__placeholder) { color: var(--primary); font-size: 13px; }
.env-error { color: var(--danger); }
.field-hint { margin-top: 5px; overflow-wrap: anywhere; }
</style>
