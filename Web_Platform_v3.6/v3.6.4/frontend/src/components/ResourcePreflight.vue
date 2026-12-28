<template>
  <div class="preflight" aria-label="资源申请前复核">
    <div class="heading"><b>资源申请前复核</b><span>仅限本地 · 真实执行关闭</span></div>
    <div class="controls">
      <label>本次预算（{{ environment.billing.unit }}）
        <input v-model="limit" inputmode="decimal" placeholder="留空表示未设置" maxlength="43">
      </label>
      <button class="btn btn-primary btn-sm" :disabled="checking || !valid" @click="run(false)">复核申请条件</button>
      <button v-if="result" class="btn btn-sm" :disabled="checking" @click="run(true)">导出复核记录</button>
      <button v-if="result" class="btn btn-sm" :disabled="checking" @click="run(true,true)">下载计划与复核合并文件</button>
    </div>
    <p v-if="!valid" role="alert">请填写非负十进制数，整数最多 30 位，小数最多 12 位。</p>
    <p>只复算当前目录快照。预算不会预占或扣款，价格与库存需另行核实。</p>
    <div v-if="result" class="result">
      <strong>未提交 · {{ routes[result.proposal.route] }}</strong>
      <template v-if="fields">
        <p>拟申请字段（接口映射未核实）</p>
        <dl>
          <dt>目录行</dt><dd>第 {{ result.row }} 行 · 标识摘要 {{ result.proposal.catalog_key_sha256?.slice(0,12) ?? '未知' }}</dd>
          <dt>资源类型</dt><dd>尚未确认目录键与申请字段的对应关系</dd>
          <dt>加速器</dt><dd>{{ fields.gpu_selection ?? 'Auto（未确定）' }}</dd>
          <dt>卡数</dt><dd>{{ fields.gpu_count ?? '未知' }}（目录要求）</dd>
          <dt>时长</dt><dd>{{ fields.runtime_minutes }} 分钟</dd>
        </dl>
        <p>CPU、内存和单卡显存条件不写入申请字段。实际硬件未知。</p>
      </template>
      <p>预算复算　{{ comparisons[result.budget.comparison] }}</p>
      <p>预计区间上端不是强制扣费上限。服务调用、存储、流量等费用尚未核实。</p>
      <p class="current">当前来源待核实　{{ describe(result.checks.current) }}</p>
      <details v-if="result.checks.platform_only.length">
        <summary>新实例能力尚未验证（不属于本次服务接入要求）</summary>
        <p>{{ describe(result.checks.platform_only) }}</p>
        <p v-if="result.checks.directory_only.length">目录参考　{{ describe(result.checks.directory_only) }}</p>
      </details>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { download } from '../costFiles'
const props = defineProps({environment:Object, selection:Object, validate:Function, checking:Boolean, gates:Object})
const limit = ref(''), result = ref(null)
const valid = computed(() => !limit.value || /^(?:0|[1-9][0-9]{0,29})(?:\.[0-9]{1,12})?$/.test(limit.value))
const fields = computed(() => result.value?.proposal.adapter_fields)
const routes = {reuse:'复用已有服务，不申请新算力', undecided:'请先选择模型来源', new_resource:'新算力申请预览'}
const comparisons = {source_unknown:'来源未选，无法核对',not_set:'未设置预算', unknown:'试算依据不足', over:'预计最低消耗已超预算',
  partial:'部分候选可能超预算', within_estimate:'预计消耗在预算内', service_unknown:'服务调用费用未知，不套用算力试算'}
const reasons = {...props.gates, adapter_mapping:'接口字段映射', filter_below:'未满足硬件下限',filter_unknown:'硬件证据不足',
  incomplete_model:'模型信息缺失', incomplete_pricing:'计费依据不足',
  ...Object.fromEntries(Object.entries(comparisons).map(([k,v]) => ['budget_'+k,v]))}
let version = 0
watch([limit, () => props.environment], () => { version++; result.value = null }, {flush:'sync'})
onBeforeUnmount(() => {version++})
function describe(keys) { return keys.map(key => reasons[key] || key).join('、') }
async function run(save, combine=false) {
  if (!valid.value || props.checking) return
  const epoch = version
  const review = {plan_sha256:props.environment.sha256, limit:limit.value || null, unit:props.environment.billing.unit}
  const response = await props.validate(props.selection, review)
  if (epoch !== version) return
  const next = response?.preflight
  if (!next || next.plan_sha256 !== review.plan_sha256 || next.can_apply !== false || next.submitted !== false ||
      next.status !== 'blocked' || (save && result.value?.sha256 !== next.sha256)) {
    result.value = null
    return
  }
  result.value = next
  if (combine) download('planning-review.json', {environment: props.environment, preflight: next})
  else if (save) download('resource-preflight.json', next)
}
</script>
<style scoped>
.preflight{padding:16px;border:1px solid #d6e0f0;border-radius:12px;font-size:13px;line-height:1.6;overflow-wrap:anywhere}
.controls,.heading{display:flex;align-items:end;gap:12px;flex-wrap:wrap}
.heading{justify-content:space-between;margin-bottom:12px}
.heading span,.result strong,[role=alert]{color:#8d4a07}
.controls label{display:grid;gap:5px;max-width:100%}
input{min-width:0;max-width:100%}
.result{border-top:1px solid #d6e0f0;padding-top:12px}
dl{display:grid;grid-template-columns:6em 1fr;gap:6px}
dd{margin:0}
</style>
