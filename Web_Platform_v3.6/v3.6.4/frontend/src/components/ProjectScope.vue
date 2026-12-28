<template>
  <div class="scope-box">
    <div class="inline-row scope-top">
      <strong>{{ info?.primary_language || '项目范围' }}</strong>
      <template v-if="info">
        <span class="pill" data-testid="project-scale">{{ info.scale }} · {{ info.effective_loc }} 行有效源码</span>
        <span class="muted small">{{ info.source_files }} 个源文件 · {{ info.functions }} 个函数及方法</span>
      </template>
      <span v-else class="muted small">{{ loading ? '正在分析…' : '' }}</span>
    </div>
    <div v-if="info?.dependency_check" class="small muted" data-testid="dependency-check">
      <span v-if="info.dependency_check.issues?.length" class="alert-warning">
        <span v-for="item in info.dependency_check.issues" :key="JSON.stringify(item)">
          {{ item.name || item.package || item.module || item.dependency }} {{ item.action || item.suggestion || item.message }}
        </span>
      </span>
      <span v-else>{{ info.dependency_check.status === 'no_issue_found' ? '已检查的导入未发现缺失' : info.dependency_check.scope }}</span>
    </div>
    <div class="inline-row scope-controls">
      <label for="scope-kind">测试范围</label>
      <select id="scope-kind" class="select" v-model="kind" @change="clear" data-testid="scope-kind">
        <option value="files">按文件勾选</option>
        <option v-for="opt in kinds" :key="opt.id" :value="opt.id" :disabled="!optionsFor(opt.id).length">{{ opt.label }}</option>
      </select>
      <template v-if="kind !== 'files'">
        <input class="input" v-model.trim="search" placeholder="搜索名称或路径" aria-label="搜索名称或路径" />
        <select class="select" :value="selection?.value || ''" @change="choose($event.target.value)" aria-label="选择测试目标" data-testid="scope-value">
          <option value="">请选择目标…</option>
          <option v-for="opt in filtered" :key="opt.value" :value="opt.value">{{ opt.label }}</option>
        </select>
      </template>
    </div>
    <div v-if="selection" class="small muted scope-tokens">
      <span class="mono">{{ selection.value }}</span>
      <label v-if="['function', 'class'].includes(kind)" class="checkbox-row">
        <input type="checkbox" v-model="dependencies" />附带依赖文件
      </label>
      <label>上下文预算 <input class="input" type="number" min="200" max="100000" v-model.number="budget" /> tokens</label>
    </div>
    <p v-if="error" class="alert alert-warning">{{ error }}</p>
    <slot v-if="kind === 'files'" />
  </div>
</template>
<script setup>
import { ref, computed, onMounted } from 'vue'
import { api } from '../api'

const props = defineProps({ path: { type: String, required: true } })
const selection = defineModel('selection')
const dependencies = defineModel('dependencies')
const budget = defineModel('budget')
const emit = defineEmits(['files', 'mode'])
const info = ref(null)
const targets = ref([])
const kind = ref('files')
const search = ref('')
const error = ref('')
const loading = ref(true)
const kinds = [
  { id: 'function', label: '指定函数或方法' }, { id: 'class', label: '指定类' },
  { id: 'module', label: '指定模块' }, { id: 'directory', label: '指定目录' },
]
function optionsFor(key) {
  return targets.value.filter(t => t.kind === key || (key === 'function' && t.kind === 'method'))
}
const filtered = computed(() => {
  const available = new Map()
  for (const target of optionsFor(kind.value)) {
    const symbol = ['function', 'class'].includes(kind.value) ? target.qualified_name || target.name : ''
    const value = symbol ? target.path + '::' + symbol : target.path || target.name
    const label = symbol ? symbol + ' · ' + target.path : value
    if (value && (value === selection.value?.value || label.toLowerCase().includes(search.value.toLowerCase()))) {
      available.set(value, { label, value, path: target.path })
    }
  }
  return Array.from(available.values())
})
function clear() {
  emit('mode', kind.value)
  search.value = ''
  selection.value = null
  dependencies.value = false
  emit('files', [])
}
function choose(value) {
  const item = filtered.value.find(opt => opt.value === value)
  if (!item) return clear()
  selection.value = { kind: kind.value, value: item.value }
  emit('files', ['function', 'class'].includes(kind.value) ? [item.path] : [])
}
onMounted(async () => {
  try {
    const data = { project_dir: props.path }
    const [summary, result] = await Promise.all([
      api.v35AnalyzeProject({ ...data, include_targets: false }),
      api.v35ProjectTargets({ ...data, limit: 3000 }),
    ])
    info.value = summary
    targets.value = result.targets || []
    if (result.truncated) error.value = '目标数量较多，列表只显示前 3000 个。可切换到按文件勾选。'
  } catch (e) { error.value = e.message }
  finally { loading.value = false }
})
</script>
<style scoped>
.scope-box { margin-top: 14px; padding-top: 14px; border-top: 1px solid var(--border); }
.scope-top { margin-bottom: 6px; }
.scope-controls { margin: 12px 0; }
.scope-controls > #scope-kind { max-width: 180px; }
.scope-controls > .input { max-width: 230px; }
.scope-tokens { display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; overflow-wrap:anywhere; }
.scope-tokens .input { width:90px; }
</style>
