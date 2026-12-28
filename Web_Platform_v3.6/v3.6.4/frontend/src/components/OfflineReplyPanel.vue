<template>
  <section class="card recovery" data-testid="offline-panel">
    <div class="card-header">
      <h4 class="card-title">离线恢复 · 独立请求</h4>
      <span class="pill pill-success">不调用模型，不启动 GPU</span>
    </div>
    <p class="small muted">每次只恢复一条回复，原实验的记录和测试文件保持不变。</p>
    <div class="btn-row">
      <select v-if="items.length > 1" class="select" aria-label="要恢复的请求"
              v-model="selected" :disabled="busy" @change="reset">
        <option v-for="row in items" :key="row.id" :value="row.id">{{ row.id }} · {{ row.target }}</option>
      </select>
      <span v-else class="small mono">{{ selected }} · {{ items[0].target }}</span>
      <button class="btn" :disabled="busy" data-testid="preview-reply" @click="submit(false)">查看原始回复与恢复预览</button>
    </div>
    <div v-if="error" class="alert alert-danger" role="alert">{{ error }}</div>
    <div v-if="preview">
      <div v-if="preview.issue" class="alert alert-warning">{{ preview.issue }}</div>
      <div v-else class="alert" :class="preview.truncated ? 'alert-warning' : 'alert-info'">
        <strong>{{ preview.truncated ? '原始输出已截断。' : '解析完成。' }}</strong>
        <span v-if="preview.test_count != null">可提取 {{ preview.test_count }} 个测试函数。</span>
        <span v-if="preview.discarded">末尾未写完的函数单独保留，不补写缺失部分。</span>
        代码尚未执行，保存前请核对测试内容。
      </div>
      <details v-if="preview.code" open>
        <summary>恢复草稿 · {{ preview.path }}</summary>
        <pre class="code-viewer" data-testid="draft-code">{{ preview.code }}</pre>
      </details>
      <details v-if="preview.discarded">
        <summary>未纳入草稿的片段</summary>
        <pre class="code-viewer">{{ preview.discarded }}</pre>
      </details>
      <details>
        <summary>原始回复 · SHA-256 {{ preview.sha256.slice(0, 12) }}</summary>
        <pre class="code-viewer" data-testid="original-reply">{{ preview.raw }}</pre>
      </details>
      <div class="btn-row">
        <button v-if="preview.code" class="btn" @click="download">下载测试草稿</button>
        <button v-if="preview.can_save" :disabled="busy" class="btn btn-primary"
                data-testid="save-draft" @click="submit(true)">另存为离线草稿（不执行）</button>
        <span v-else-if="preview.code" class="small muted">缺少项目快照，可先下载代码。</span>
      </div>
    </div>
  </section>
</template>

<script setup>
import { ref } from 'vue'
import { api } from '../api'
const props = defineProps({ name: String, runsDir: String, items: Array })
const emit = defineEmits(['saved'])
const busy = ref(false)
const preview = ref(null)
const selected = ref(props.items[0].id)
const error = ref('')
function reset() {
  preview.value = null
  error.value = ''
}
async function submit(save) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    if (!save) reset()
    const result = await api.offlineReply(props.name, {
      runs_dir: props.runsDir, request_id: selected.value,
      ...(save ? {save: true, preview_id: preview.value.preview_id} : {})
    })
    if (save) emit('saved', result.experiment)
    else preview.value = result
  } catch (err) {
    reset()
    error.value = err.message
  } finally {
    busy.value = false
  }
}
function download() {
  const link = document.createElement('a')
  link.href = URL.createObjectURL(new Blob([preview.value.code], {type:'text/plain;charset=utf-8'}))
  link.download = preview.value.path.split('/').pop()
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1500)
}
</script>

<style scoped>
.recovery { box-shadow:none; margin-bottom:16px; min-width:0; overflow-wrap:anywhere }
.recovery .btn-row { margin:12px 0; flex-wrap:wrap }
.recovery select { max-width:100%; width:auto }
.recovery pre { max-height:340px; overflow:auto }
.recovery summary { cursor:pointer; margin:8px 0; font-size:13px }
</style>
