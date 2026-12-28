<template>
  <section class="directory" aria-label="AUP 真实只读目录">
    <h4>AUP 真实只读目录</h4>
    <p class="small muted">切换的是本站只读档案，不会跟随 AUP 官网登录状态。使用所选档案的服务端凭据。仅核验本次身份、读取目录和费率，不绑定历史账号，不查余额，不启动或排队。</p>
    <div class="tools">
      <label>查询档案
        <select :value="profile" :disabled="disabled" @change="choose($event.target.value)">
          <option value="">请选择 AUP 档案</option>
          <option v-for="[id,p] in choices" :key="id" :value="id">{{ p.name }} · {{ p.alias }}</option>
        </select>
      </label>
      <button class="btn btn-primary btn-sm" :disabled="!profile || pending || disabled" @click="query">
        {{ pending ? '核验中…' : data ? '授权重新查询并重置选择' : '授权本次只读查询' }}
      </button>
      <button v-if="data" class="btn btn-sm" @click="revoke">清除快照</button>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="data">
      <p role="status">本次查询前后身份字段一致，账号未绑定 · {{ data.resources.length }} 项配置 · {{ new Date(data.observed_at).toLocaleString() }}</p>
      <div v-if="data.identity_evidence" class="small muted">
        <p>{{ data.identity_evidence.subject_field_present ? '观察到候选主体字段' : '未观察到候选主体字段' }} ·
          {{ data.identity_evidence.tenant_field_present ? '观察到租户字段' : '未观察到租户字段' }} ·
          {{ data.identity_evidence.issuer_field_present ? '观察到签发方字段' : '未观察到签发方字段' }}</p>
        <p>尚未证实账号标识永久唯一、删除后不复用。此查询不能认领历史任务或开启付费操作。</p>
      </div>
      <p class="small">快照有效 {{ data.preview_ttl_seconds }} 秒。切换档案或重新查询会清空选择。权限、库存、单卡显存及最高扣费未知。满载时申请可能排队并自动启动。</p>
      <div class="scroll">
        <table>
          <thead><tr><th>行</th><th>CPU</th><th>内存</th><th>GPU 数量</th><th>行级候选加速器</th></tr></thead>
          <tbody><tr v-for="(r,i) in data.resources" :key="i">
            <td>{{ i+1 }}</td><td>{{ r.cpu ?? '未知' }}</td><td>{{ r.memory ?? '未知' }}</td>
            <td>{{ r.gpu_count ?? '未知' }}</td><td>{{ r.accelerators.join(' · ') || '无候选键' }}</td>
          </tr></tbody>
        </table>
      </div>
      <DirectoryEvidence :validate="validate" v-if="data.readiness" :index="rowIndex" :data="data" />
      <DirectoryQuote :validate="validate" :checking="checking" :data="data" v-model:index="rowIndex" />
      <div class="tools">
        <button class="btn btn-sm" :disabled="disabled || pending || !snapshot || checking" @click="saveObservation">
          导出第 {{ rowIndex + 1 }} 行目录快照
        </button>
        <span class="small muted">仅含本行要求和候选费率，不含试算选择、实际分配或扣费。</span>
      </div>
      <details>
        <summary>全局费率参考 · 不代表可申请</summary>
        <p>配额开关{{ data.enabled ? '开启' : '关闭' }} · 最低启动余额字段 {{ data.minimum_to_start }} · 预估按运行分钟乘费率，实际结算未核实。</p>
        <div class="tools"><span v-for="(rate,key) in data.rates" :key="key" class="pill">{{ key }} · {{ rate }}</span></div>
        <p v-if="data.missing_rates.length">缺少费率 {{ data.missing_rates.join('、') }}</p>
        <p class="small muted">运行编号 {{ data.run_id }}<br>脱敏投影 SHA-256 {{ data.input_sha256 }}</p>
      </details>
    </template>
  </section>
</template>
<script setup>
import { catalogSnapshot } from '../catalogSnapshot'
import DirectoryEvidence from './DirectoryEvidence.vue'
import DirectoryQuote from './DirectoryQuote.vue'
import { download } from '../costFiles'
import { computed, ref, watch, onBeforeUnmount, onMounted } from 'vue'
import { api } from '../api'
const props = defineProps({ profiles: Object, revision: String, disabled: Boolean })
const choices = computed(() => Object.entries(props.profiles).filter(([,p]) => p.platform === 'aup'))
const rowIndex = ref(0)
const profile = ref('')
const pending = ref(false)
const data = ref(null)
const error = ref('')
const adapter = {source:'aup_directory', unit:'credit/min'}
const snapshot = computed(() => catalogSnapshot(data.value, rowIndex.value, adapter))
const generation = ref(0)
let expiry, deadline = 0
const checking = ref(false)
function requestFor(action, selection) {
  const {run_id,input_sha256} = data.value
  return {profile:profile.value, revision:props.revision, run_id, input_sha256, action,
    ...(selection ? {selection} : {})}
}
function clear(message = '') {
  generation.value++
  clearTimeout(expiry)
  rowIndex.value = 0
  data.value = null
  pending.value = checking.value = false
  error.value = message
}
function revoke() {
  if (data.value) api.directoryPreview(requestFor('revoke')).catch(() => {})
  clear()
}
function choose(id) {
  revoke()
  profile.value = id in props.profiles ? id : ''
}
defineExpose({choose})
watch(() => [props.revision, props.disabled], () => clear(), {flush:'sync'})
function recheck() {
  if (data.value && !checking.value && !pending.value) validate()
}
onMounted(() => window.addEventListener('focus', recheck))
onBeforeUnmount(() => {
  window.removeEventListener('focus', recheck)
  clear()
})
function expire() { clear('目录已过期，请重新授权查询。') }
async function validate(selection, review) {
  if (!data.value || props.disabled || checking.value) return null
  if (Date.now() >= deadline) { expire(); return null }
  const ticket = generation.value
  checking.value = true
  try {
    const request = requestFor(selection ? 'preview' : 'check', selection)
    if (review) Object.assign(request, {action:'preflight', review})
    const result = await api.directoryPreview(request)
    if (ticket !== generation.value) return null
    if (Date.now() >= deadline || result.can_apply !== false ||
        result.run_id !== request.run_id || result.input_sha256 !== request.input_sha256) {
      expire()
      return null
    }
    return result
  } catch {
    if (ticket === generation.value) clear('本地复核失败，已清除旧配置。请刷新档案并重新授权查询。')
    return null
  } finally {
    if (ticket === generation.value) checking.value = false
  }
}
async function saveObservation() {
  const saved = snapshot.value
  if (saved && await validate() && saved === snapshot.value)
    download(`catalog-${saved.run_id}-${saved.row}.json`, saved)
}
async function query() {
  if (!profile.value || pending.value || props.disabled) return
  const previous = data.value?.input_sha256
  clear()
  const ticket = generation.value
  pending.value = true
  try {
    const result = await api.readDirectory(profile.value, props.revision)
    if (ticket !== generation.value) return
    const ttl = result.preview_ttl_seconds
    if (!Number.isSafeInteger(ttl) || ttl <= 0 || !catalogSnapshot(result,0,adapter))
      throw new Error('目录格式无效，请重新查询。')
    data.value = result
    deadline = Date.now() + ttl * 1000
    expiry = setTimeout(expire, ttl * 1000)
    if (previous && previous !== result.input_sha256)
      error.value = '目录或费率等信息已变化，旧试算已作废，请重新选择。'
  } catch (e) {
    if (ticket === generation.value) error.value = e.message
  } finally {
    if (ticket === generation.value) pending.value = false
  }
}
</script>
<style scoped>
.directory { border-top:1px solid #dce4ef; margin-top:18px; padding-top:14px; overflow-wrap:anywhere }
h4 { margin:0 }
.tools { display:flex; flex-wrap:wrap; gap:10px; align-items:end }
label { display:grid; gap:4px; max-width:100% }
select { min-width:0; max-width:100% }
.scroll { overflow:auto; max-height:320px }
table { border-collapse:collapse; width:100%; font-size:13px }
th,td { text-align:left; padding:8px 12px; border-bottom:1px solid #dce4ef }
th { background:#f3f6fc; position:sticky; top:0 }
details { margin-top:14px }
summary { cursor:pointer }
</style>
