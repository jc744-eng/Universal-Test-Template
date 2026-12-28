<template>
  <details class="deployment">
    <summary>模型部署方案与硬件筛选（可选）</summary>
    <p>这里只记录计划。不要填写密钥、下载地址、私有路径或账号。精度和量化标签将原样导出。</p>
    <div class="grid">
      <label>模型来源
        <select v-model="form.source">
          <option v-for="(mode,key) in modes" :key="key" :value="key">{{ mode.name }}</option>
        </select>
      </label>
      <label v-for="(label,k) in labels" :key="k">{{ label }}
        <input v-model.trim="form[k]" maxlength="96" placeholder="未知可留空" autocomplete="off">
      </label>
    </div>
    <p>{{ modes[form.source].guide }}</p>
    <div class="grid">
      <label v-for="(label,k) in filters" :key="k">{{ label }}
        <input v-model="form[k]" maxlength="10" inputmode="numeric" placeholder="不限" autocomplete="off">
      </label>
    </div>
    <p v-if="!valid" role="alert">筛选值请填正整数或留空。模型信息请勿填写网址或控制字符。</p>
    <p>只对照所选目录行，不调整云端规格。单卡显存无法从系统内存推算。</p>
  </details>
</template>
<script setup>
import { reactive, computed, watch } from 'vue'
const emit = defineEmits(['change'])
const modes = {
  unspecified: {name:'尚未选择',guide:'选择来源后可查看准备步骤。'},
  existing_service: {name:'已有推理服务',guide:'核对服务归属、协议和可用模型版本。复用服务前确认数据外发与费用，不重复申请算力。'},
  registry: {name:'模型仓库',guide:'核对许可与访问权限，固定模型修订和权重摘要，检查磁盘及显存。下载、加载和验证须另行授权。'},
  artifact: {name:'已有模型文件',guide:'核对文件归属、摘要和格式，检查挂载权限与框架兼容性。未经授权不挂载、不加载。'}
}
const labels = { revision:'模型修订', framework:'推理框架及版本', precision:'精度', quantization:'量化方式' }
const filters = { min_cpu:'最低 CPU 核数', min_cards:'最低 GPU 卡数', min_vram_mib:'最低单卡显存（MiB）' }
const form = reactive({source:'unspecified'})
const valid = computed(() => Object.keys(filters).every(k => !form[k] ||
  (/^[1-9]\d*$/.test(form[k]) && Number(form[k]) < 2**31)) &&
  Object.keys(labels).every(k => !form[k] || !/:\/\/|[\p{C}]/u.test(form[k])))
watch(form, () => {
  const result = {source:form.source}
  for (const k of Object.keys(labels)) result[k] = form[k] || null
  for (const k of Object.keys(filters)) result[k] = form[k] ? Number(form[k]) : null
  emit('change',valid.value ? result : false)
}, {flush:'sync'})
</script>
<style scoped>
.deployment{border:1px solid #dce4ef;border-radius:12px;padding:14px;margin-top:16px}
summary{cursor:pointer;font-weight:600}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,180px),1fr));gap:12px}
label{display:grid;gap:6px;font-size:13px;min-width:0}
input,select{min-width:0;width:100%}
p{font-size:13px;color:#536682;line-height:1.6}
[role=alert]{color:#96340f}
</style>
