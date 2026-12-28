<template>
  <section class="card compute" aria-label="算力选择与报价">
    <div class="card-header"><h3 class="card-title">算力选择与报价</h3>
      <span class="pill pill-warning">离线模拟 · 不扣费</span>
    </div>
    <div class="card-body">
      <p class="muted small">仅使用合成账号和示例价格，与上方真实连接档案隔离。不会启动真实实例或执行推理。</p>
      <form class="filters" @submit.prevent="search">
        <fieldset :disabled="busy">
          <label>模拟平台<select class="select" v-model="platform" required>
            <option value="" disabled>选择协议</option>
            <option v-for="(p,k) in platforms" :key="k" :value="k">{{ p.label }}</option>
          </select></label>
          <label>GPU 型号<input class="input" v-model.trim="demand.gpu" placeholder="不限" /></label>
          <label>最低 vCPU 核数<input class="input" type="number" required min="1" v-model.number="demand.vcpu" /></label>
          <label>GPU 卡数<input class="input" type="number" required min="1" v-model.number="demand.cards" /></label>
          <label>每卡最低显存（标称 GiB）<input class="input" type="number" required min="1" v-model.number="gib" /></label>
          <label>运行时限（分钟）<input class="input" type="number" required min="1" v-model.number="demand.minutes" /></label>
          <button class="btn btn-primary" :disabled="!platform">筛选规格</button>
        </fieldset>
      </form>
      <p class="small muted" v-if="protocol">
        可申请字段为 {{ fields('request') }}。{{ fields('filter') }}只用于筛选。可用显存以分配回执为准。
      </p>
      <div v-if="catalog">
        <p class="small">模拟账号 {{ catalog.subject }} · {{ matches }} 个可选规格</p>
        <p v-if="!matches" role="status" class="alert alert-warning">没有匹配规格，请调整需求。不会自动降低配置。</p>
        <div class="offers">
          <button v-for="o in catalog.offers" :key="o.id" class="offer" :disabled="busy || !!o.reasons.length"
                  :aria-pressed="selected===o.id" @click="selected=o.id">
            <strong>{{ o.id }}</strong> · {{ o.gpu }} × {{ o.cards }}
            <span>{{ o.vcpu ?? '未知' }} vCPU · 每卡 {{ memory(o.per_card_mib) }}</span>
            <small>{{ o.reasons.join(' · ') || (selected===o.id?'已选择':'选择此规格') }}</small>
          </button>
        </div>
        <form v-if="selected" @submit.prevent="quote">
          <fieldset :disabled="busy">
            <label>单次预算上限（{{ protocol.unit }}）<input class="input" v-model.trim="limit" required inputmode="decimal" placeholder="填写预算" /></label>
            <button class="btn btn-primary">计算费用上限</button>
          </fieldset>
        </form>
      </div>
      <article v-if="plan" class="calculation">
        <div class="summary"><strong>费用上限 {{ plan.cost.upper }} {{ plan.terms.unit }}</strong>
          <span>报价有效至 {{ new Date(plan.expires*1000).toLocaleTimeString('zh-CN') }}</span></div>
        <p>运行 {{ plan.demand.minutes*60 }} 秒 + 启动 {{ plan.terms.startup }} 秒 + 加载 {{ plan.terms.load }} 秒 + 释放 {{ plan.terms.release }} 秒。
          起计 {{ plan.terms.minimum }} 秒，每 {{ plan.terms.period }} 秒向上取整。</p>
        <p>{{ plan.cost.periods }} 个周期 × {{ plan.terms.rate }} × {{ plan.cost.factor }} {{ plan.terms.basis==='card'?'张卡':'份套餐' }}
          = {{ plan.cost.compute }}，另计存储 {{ plan.terms.storage }}、流量 {{ plan.terms.traffic }}。</p>
        <p>余额 {{ plan.terms.balance }} · 预算 {{ plan.budget.limit }} · 费率版本 {{ plan.terms.version }}</p>
        <details><summary>查看模拟申请字段</summary><pre>{{ JSON.stringify(plan.request,null,2) }}</pre></details>
        <button class="btn btn-primary" :disabled="busy || consumed" @click="confirm">确认模拟分配并释放</button>
      </article>
      <div v-if="receipt" class="alert alert-success" role="status">
        模拟实例已核对并释放 · {{ receipt.actual.gpu }} × {{ receipt.actual.cards }} · {{ receipt.actual.vcpu }} vCPU ·
        每卡标称 {{ memory(receipt.actual.per_card_mib) }} · 可用显存 {{ memory(receipt.actual.free_mib) }}
        <div class="small">实例 {{ receipt.instance }} <span v-if="receipt.operation"> · 操作 {{ receipt.operation }}</span></div>
      </div>
      <p v-if="error" class="alert alert-error" role="alert">{{ error }}</p>
    </div>
  </section>
</template>

<script setup>
import { ref, reactive, computed, watch, onMounted } from 'vue'
import { api } from '../api'
const platform=ref(''), platforms=ref({}), gib=ref(16), limit=ref(''), selected=ref('')
const demand=reactive({gpu:'',vcpu:4,cards:1,minutes:20})
const catalog=ref(null), plan=ref(null), receipt=ref(null), error=ref(''), busy=ref(false), consumed=ref(false)
const protocol=computed(()=>platforms.value[platform.value])
const matches=computed(()=>catalog.value?.offers.filter(o=>!o.reasons.length).length || 0)
const labels={vcpu:'vCPU',gpu:'GPU 型号',cards:'卡数',per_card_mib:'每卡显存',minutes:'运行时限'}
const fields=kind=>Object.entries(protocol.value.fields).filter(([,v])=>v===kind).map(([k])=>labels[k]).join('、')
const memory=n=>n==null?'未知':(n/1024)+' GiB'
let generation=0
function reset() {
  generation++
  plan.value=receipt.value=null
  error.value=''
  consumed.value=false
}
watch([platform,gib,demand],()=>{reset(); catalog.value=null; selected.value=''}, {flush:'sync'})
watch(platform,()=>{limit.value=''})
watch([selected,limit],reset,{flush:'sync'})
const inputs=()=>({platform:platform.value,demand:{...demand,min_mib:gib.value*1024}})
async function request(body,target) {
  if(busy.value) return
  busy.value=true
  const version=generation
  try {
    const result=await api.simulateCompute(body)
    if(version===generation) target.value=result
  } catch(e) {
    if(version===generation) error.value=e.message
  } finally { busy.value=false }
}
function search() {
  selected.value=''
  catalog.value=null
  reset()
  return request(inputs(),catalog)
}
function quote() {
  reset()
  return request({...inputs(),selection:selected.value,budget:{id:'preview',unit:protocol.value.unit,
    limit:limit.value,expires:catalog.value.expires}},plan)
}
function confirm() {
  if(consumed.value || busy.value) return
  consumed.value=true
  return request({ticket:plan.value.ticket},receipt)
}
onMounted(async()=>{
  try { platforms.value=(await api.computePlatforms()).platforms }
  catch(e) {error.value=e.message}
})
</script>

<style scoped>
.compute fieldset,.offers {display:grid;grid-template-columns:repeat(auto-fit,minmax(min(165px,100%),1fr));gap:12px;margin:14px 0;border:0;padding:0;align-items:end}
.compute {container-type:inline-size}
.compute .filters fieldset {grid-template-columns:1.75fr 1fr 1fr .8fr 1.4fr 1fr auto}
@container (max-width:1060px) {
  .compute .filters fieldset {grid-template-columns:repeat(3,minmax(0,1fr))}
}
@container (max-width:700px) {
  .compute .filters fieldset {grid-template-columns:repeat(2,minmax(0,1fr))}
  .filters label:first-child,.filters button {grid-column:1/-1}
}
@container (max-width:420px) {
  .compute .filters fieldset {grid-template-columns:1fr}
}
.compute label,.offer span,.offer small {display:block;font-size:13px}
.compute input,.compute select {width:100%;margin-top:6px;min-width:0}
.offer {text-align:left;background:white;color:inherit;border:1px solid var(--border,#dce3f1);border-radius:10px;padding:14px;line-height:1.8;cursor:pointer;overflow-wrap:anywhere}
.offer:disabled {background:#f4f6fb;color:#596680;cursor:default}
.offer[aria-pressed=true] {border-color:#4055cf;background:#eef2ff;color:#273ba8}
.calculation {background:#f3f6ff;border-radius:10px;font-size:13px;padding:16px;line-height:1.75;margin-bottom:14px}
.calculation pre {white-space:pre-wrap;overflow-wrap:anywhere}
.summary {display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px}
.summary strong {font-size:18px;color:#3043b6}
.calculation button {margin-top:10px}
</style>
