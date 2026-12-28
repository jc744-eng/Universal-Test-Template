<template>
  <details class="review-files" @toggle="toggle">
    <summary>在浏览器核对已下载的计划与复核记录</summary>
    <p>选择本阶段导出的合并文件（最多 2 MiB）。仅在本页校验，不上传、不恢复档案、不申请资源。</p>
    <label>合并文件 <input ref="picker" type="file" accept=".json" @change="inspect"></label>
    <button class="btn btn-sm" @click="reset">清除核对结果</button>
    <p v-if="message" role="status">{{ message }}</p>
    <p>此处只核对摘要、文件关联和适用的预算试算，不能证明文件来自真实平台、报价有效或已获授权。</p>
  </details>
</template>
<script setup>
import {ref, onBeforeUnmount} from 'vue'
import {verifyPlanningFile} from '../planningReview'
const picker=ref(null), message=ref('')
const routes={reuse:'复用已有服务',new_resource:'新算力预览',undecided:'未选来源'}
let serial=0
function reset() {
  serial++
  message.value=''
  if (picker.value) picker.value.value=''
}
function toggle(event) { if (!event.target.open) reset() }
onBeforeUnmount(reset)
async function inspect(event) {
  const current=++serial, file=event.target.files[0]
  message.value=''
  if (!file) return
  try {
    const data=await verifyPlanningFile(file)
    if (current===serial) message.value='内容核对一致 · '+(data.simulated?'模拟样本':'目录计划')+
      ' · 第 '+data.row+' 行 · '+routes[data.route]+' · 未提交'
  } catch {
    if (current===serial) message.value='无法核对。请检查文件大小、原始导出格式、摘要、计划关联及预算依据。'
  }
}
</script>
<style scoped>
.review-files{margin:14px 18px;padding:12px;border:1px solid #dce4ef;border-radius:12px;color:#435477;font-size:13px}
summary{cursor:pointer;font-weight:600}
input{max-width:100%;margin:6px 0}
[role=status]{font-weight:600}
</style>
