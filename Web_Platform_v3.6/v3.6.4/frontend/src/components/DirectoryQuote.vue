<template>
  <DeploymentPlan @change="deployment=$event" />
  <div class="quote">
    <b>选择算力与模型 · 仅预览</b>
    <div class="fields">
      <label>目录行<select v-model="index" @change="selected=''">
        <option v-for="(item,i) in data.resources" :key="i" :value="i">{{ i+1 }} · {{ item.cpu ?? '?' }} CPU · {{ item.memory ?? '?' }} · {{ item.gpu_count ?? '?' }} GPU</option>
      </select></label>
      <label>配置<select v-model="selected">
        <option value="">Auto</option>
        <option v-for="key in row?.accelerators" :key="key" :value="key">{{ key }}</option>
      </select></label>
      <label>申请分钟<input v-model="minutes" inputmode="numeric" placeholder="填写分钟数"></label>
      <label>计划模型 ID<input v-model.trim="model" maxlength="160" autocomplete="off" placeholder="输入模型标识，勿填密钥"></label>
      <button class="btn btn-primary btn-sm" :disabled="checking || !valid" @click="preview">核对配置</button>
      <button class="btn btn-sm" :disabled="checking" v-if="draft" @click="save">保存试算草稿</button>
    </div>
    <p>预计消耗积分 · <strong>{{ quote }}</strong></p>
    <p class="small">CPU、内存和 GPU 数量为目录要求，不能自行加配。显存、库存与实际分配未知。核对仅访问本站，不会申请算力或加载模型。</p>
    <p v-if="needsReview" role="status" class="review-note">配置已变更，请重新核对完整配置。</p>
    <p v-if="draft" class="small muted">草稿只保存当前试算条件，不含模型或核对结果，不能用于授权申请。</p>
    <section v-if="verified" aria-label="只读配置预览">
      <b>第 {{ verified.selection.row }} 行 · {{ verified.selection.model }}（未验证）</b>
      <p>目录要求　{{ verified.requirements.cpu ?? '未知' }} CPU · {{ verified.requirements.memory ?? '内存未知' }} · {{ verified.requirements.gpu_count ?? '未知' }} GPU</p>
      <p>计划选择　{{ verified.selection.accelerator ?? 'Auto' }} · {{ verified.selection.minutes }} 分钟</p>
      <p>目录参考候选　{{ verified.candidates.join('、') || '无候选依据' }}　预计积分 {{ verified.estimated_credits ? [...new Set(verified.estimated_credits)].join('–') : '未知' }}</p>
      <div v-if="verified.environment" class="conditions">
        <b>资源申请条件 · 真实执行关闭</b>
        <p>目录筛选结果　{{ states[verified.environment.plan.fit] }}。仅针对填写的下限，不能据此确定可部署。</p>
        <p v-for="(state,k) in verified.environment.plan.checks" :key="k">{{ filters[k] }}　{{ states[state] }}</p>
        <p v-if="verified.environment.plan.missing_metadata.length">模型计划待补　{{ verified.environment.plan.missing_metadata.map(k=>fields[k]).join('、') }}</p>
        <p v-if="verified.environment.plan.pricing_issues.length">目录试算限制　{{ verified.environment.plan.pricing_issues.map(k=>issues[k]).join('、') }}</p>
        <p v-if="verified.environment.plan.route_checks.length">当前来源待核实　{{ verified.environment.plan.route_checks.map(k=>gates[k]).join('、') }}</p>
        <p v-else>请先选择模型来源，再核实所需权限。</p>
        <button class="btn btn-sm" :disabled="checking" @click="exportPlan">导出环境计划</button>
        <p>仅导出计划，模型 ID、修订和框架以摘要记录。此文件不能用于提交或证明实验已执行。</p>
      </div>
      <small>未提交。试算只针对所选算力，不包含已有服务的调用费。仅复核本地快照，不代表实时价格、可用权限或最高扣费。</small>
    </section>
    <small>按本次目录行的配置费率 × 申请分钟数。Auto 仅列候选范围。缺少单卡依据、适用费率或计费开关关闭时无法推算。此处不提交申请，范围上端不保证最高扣费。</small>
  </div>
  <ResourcePreflight v-if="verified?.environment" :key="verified.environment.sha256"
    :environment="verified.environment" :selection="{...verified.selection, deployment}"
    :validate="validate" :checking="checking" :gates="gates" />
</template>
<script setup>
import { computed, ref, watch } from 'vue'
import ResourcePreflight from './ResourcePreflight.vue'
import DeploymentPlan from './DeploymentPlan.vue'
import { download } from '../costFiles'
const props = defineProps({data:Object,validate:Function,checking:Boolean})
const index = defineModel('index', {default:0})
const selected = ref(''), minutes = ref('')
const row = computed(() => props.data.resources[index.value])
import { decimal, scaled } from '../rateMath'
const draft = computed(() => {
  const data = props.data, r = row.value
  if (!data.enabled || r?.gpu_count !== 1 || !r.accelerators.length || !/^[1-9]\d{0,14}$/.test(minutes.value)) return null
  const keys = selected.value ? [selected.value] : r.accelerators
  const rates = Object.fromEntries(keys.map(k => [k, scaled(data.rates[k])]))
  if (keys.some(k => !r.accelerators.includes(k) || rates[k] === null)) return null
  const costs = keys.map(k => rates[k] * BigInt(minutes.value))
  return { text:[...new Set([decimal(costs.reduce((a,b)=>a<b?a:b)),decimal(costs.reduce((a,b)=>a>b?a:b))])].join('–'),
    file:{scope:'目录试算 '+data.run_id+' #'+(index.value+1), sessions:[{
      meter:'minute',unit:'AUP 积分',status:'planned',cards:1,requested:minutes.value,
      selected:selected.value || null,candidates:r.accelerators,
      snapshot:{at:data.observed_at,source:data.input_sha256,basis:'bundle',
        rates:Object.fromEntries(keys.map(k=>[k,decimal(rates[k])]))}
    }]}}
})
const quote = computed(()=> !minutes.value ? '待填写' : draft.value?.text ?? '依据不足或分钟数无效')
const model = ref(''), verified = ref(null)
const deployment = ref(null)
const filters = {min_cpu:'CPU 核数', min_cards:'GPU 卡数', min_vram_mib:'单卡显存'}
const fields = {source:'来源',revision:'模型修订',framework:'推理框架',precision:'精度',quantization:'量化方式'}
const states = {not_requested:'未设下限',unknown:'依据不足',below:'不满足下限',meets_directory:'目录值满足下限'}
const issues = {pricing_disabled:'未开启定价',single_card_unproven:'缺单卡依据',no_candidates:'无候选',rate_incomplete:'费率不全或精度不支持'}
const gates = {stable_owner:'稳定归属',authorization:'申请权限',capacity:'实时库存',enforceable_limit:'强制费用上限',
  queue_cancel:'排队取消',stop_billing:'停机停费',final_invoice:'最终结清',model_access:'模型访问权限',runtime_compatibility:'运行兼容性'}
const valid = computed(() => deployment.value !== false && !/[\p{C}]/u.test(model.value) && /^[1-9]\d{0,14}$/.test(minutes.value) && /^\S+$/.test(model.value))
const needsReview = ref(false)
let version = 0
watch([index, selected, minutes, model, deployment], () => {
  version++
  if (verified.value) needsReview.value = true
  verified.value = null
}, {flush:'sync'})
async function preview() {
  if (!valid.value) return
  const epoch = version
  const result = await props.validate({row:index.value+1, accelerator:selected.value || null,
    minutes:Number(minutes.value), model:model.value, deployment:deployment.value})
  if (epoch === version && result) {
    verified.value = result
    needsReview.value = false
  }
}
async function exportPlan() {
  const saved = verified.value?.environment
  if (saved && await props.validate() && saved === verified.value?.environment)
    download('environment-plan.json', saved)
}
async function save() {
  const epoch = version, file = draft.value?.file
  if (file && await props.validate() && epoch === version) download('quote.json',file)
}
</script>
<style scoped>
.quote{background:#f4f7ff;border-radius:12px;padding:16px;margin:14px 0}
.fields{display:flex;gap:12px;align-items:end;flex-wrap:wrap;margin-top:10px}
label{display:grid;gap:6px;font-size:13px;max-width:100%}
select,input{max-width:100%;min-width:0}
.conditions{background:white;border-radius:8px;padding:12px;margin:12px 0;font-size:13px;line-height:1.6}
.review-note{color:#854d0e;font-size:14px;font-weight:600}
strong{color:#3654d4;font-size:20px}
</style>
