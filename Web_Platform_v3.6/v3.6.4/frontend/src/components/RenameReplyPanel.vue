<template>
  <section class="card rename-reply" aria-label="测试文件重名处理">
    <div class="card-header">
      <h4 class="card-title">保留原文件，重命名生成稿</h4>
      <span class="pill pill-success">离线操作 · 不调用模型</span>
    </div>
    <p class="small">只改冲突文件的名称，其他生成文件一并保留。原实验与项目不会被覆盖。</p>
    <button v-if="!preview" class="btn btn-primary" :disabled="busy" @click="submit(false)">预览重名文件</button>
    <template v-else>
      <div class="small muted">回复含 {{ preview.files.length }} 个文件，{{ Object.keys(names).length }} 个重名。请核对同目录的新文件名。</div>
      <div v-for="(suggestion, original) in preview.suggestions" :key="original" class="rename-row">
        <div class="mono small">{{ original }}</div>
        <label>新文件名
          <input class="input mono" :aria-label="'新文件名 ' + original" v-model="names[original]" :disabled="busy"
            autocomplete="off" maxlength="179" spellcheck="false" />
        </label>
        <button class="btn btn-sm" :disabled="busy" @click="names[original] = basename(suggestion)">使用建议名</button>
      </div>
      <label class="reason">调整原因
        <input class="input" maxlength="200" v-model="reason" :disabled="busy" placeholder="请勿填写凭据" />
      </label>
      <p class="small muted">若代码引用旧模块名，请在另存后核对导入和测试发现范围。确认后只创建草稿，不执行代码。</p>
      <div class="btn-row">
        <button class="btn btn-primary" :disabled="busy || !!invalid" @click="submit(true)">确认重命名并另存草稿</button>
        <button class="btn" :disabled="busy" @click="reset">取消</button>
      </div>
    </template>
    <div v-if="error || invalid" class="alert alert-warning small" role="alert">{{ error || invalid }}</div>
  </section>
</template>

<script setup>
import { computed, ref, onBeforeUnmount, watch } from 'vue'
import { api } from '../api'
const props = defineProps({ name: String, runsDir: String })
const emit = defineEmits(['saved'])
const preview = ref(null)
const names = ref({})
const error = ref('')
const busy = ref(false)
const reason = ref('')
const basename = path => path.split('/').pop()
const destination = path => path.slice(0, path.lastIndexOf('/')+1) + names.value[path]
let version = 0
const invalid = computed(() => {
  if (!preview.value) return ''
  if (!reason.value.trim()) return '请填写调整原因。'
  const used = new Set(preview.value.files.map(p => p.toLowerCase()))
  for (const [src, name] of Object.entries(names.value)) {
    if (!name.trim() || name !== name.trim() || /[\\/:*?"<>|]/.test(name) || name.startsWith('.')) return '请只填写文件名，不要输入目录。'
    const key = destination(src).toLowerCase()
    if (used.has(key)) return '新文件名与已有名称重复，请换一个。'
    used.add(key)
  }
  return ''
})
function reset() {
  version++
  preview.value = null
  error.value = ''
  names.value = {}
  reason.value = '保留原项目测试，生成稿重名后另存'
  busy.value = false
}
watch(() => [props.name, props.runsDir], reset, { immediate: true })
onBeforeUnmount(() => { version++ })
async function submit(save) {
  if (busy.value || (save && (!preview.value || invalid.value))) return
  const request = ++version
  error.value = ''
  busy.value = true
  try {
    const result = await api.renameReply(props.name, { runs_dir: props.runsDir, save, ...(save ? {
      preview_id: preview.value.preview_id, reason: reason.value.trim(),
      renames: Object.fromEntries(Object.keys(names.value).map(p => [p, destination(p)]))
    } : {}) })
    if (version !== request) return
    if (save) emit('saved', result.experiment)
    else {
      names.value = Object.fromEntries(Object.entries(result.suggestions).map(([k,v]) => [k,basename(v)]))
      preview.value = result
    }
  } catch (e) {
    if (version === request) error.value = e.message
  } finally {
    if (version === request) busy.value = false
  }
}
</script>

<style scoped>
.rename-reply { margin: 12px 0; min-width: 0; overflow-wrap: anywhere; box-shadow: none }
.rename-row { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.4fr) auto; gap:12px; align-items:end; margin:12px 0 }
.rename-row div { align-self:center }
.rename-reply input { display:block; width:100%; min-width:0; margin-top:4px }
.rename-reply label { display:block; font-size:13px; min-width:0 }
@media (max-width: 900px) { .rename-row { grid-template-columns:1fr } }
</style>
