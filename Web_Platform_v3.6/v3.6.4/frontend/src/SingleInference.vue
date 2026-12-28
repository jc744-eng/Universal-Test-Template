<script setup>
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'

const form = reactive({ endpoint: '', model: '', auth: 'bearer', key: '', prompt: '', max_tokens: 32, temperature: 0 })
const rates = reactive({ input: '', output: '', currency: '' })
const busy = ref(false), approved = ref(false), pricing = ref(false)
const review = ref(null), receipt = ref(null), answer = ref(''), warning = ref('')
const clock = ref(Date.now()), sitePassword = ref(''), needPassword = ref(false)
const storageKey = 'single-receipt-id'
let timer
const remaining = computed(() => Math.max(0, Math.ceil((review.value?.expires || 0) - clock.value / 1000)))
const states = {
  ready: '尚未发送', expired: '确认已过期', blocked: '缺少费用或权限保障', revoked: '确认已撤销',
  claimed: '已核销，发送情况待核实', entered: '已进入传输层', written: '已写出，回执待核实',
  responded: '已收到 HTTP 响应，结果待核实', refused: '发送前拒绝', invalid: '未取得有效回答',
  uncertain: '结果未知，禁止重发', ok: '已取得有效回答'
}
const counters = { non_generation: '非生成请求', transport: '进入传输层', sent: '完整请求写出', peer: 'HTTP 对端确认' }
const show = x => x ?? '未知'
const result = computed(() => receipt.value?.result)
const settings = () => ({ ...form, rates: pricing.value ? { ...rates } : null })

// Deliberately separate from api.js request(): a website 401 must never replay a POST.
async function post(action, body) {
  let password = sitePassword.value
  if (!password && !needPassword.value) {
    try { password = localStorage.getItem('utt_access_token') } catch {}
  }
  const headers = { 'Content-Type': 'application/json' }
  if (password) headers['X-Access-Token'] = password
  const r = await fetch('/api/single/' + action, {
    method: 'POST', headers, body: JSON.stringify(body), redirect: 'error', cache: 'no-store'
  })
  if (r.status === 401) {
    needPassword.value = true
    sitePassword.value = ''
    throw Error('网站口令无效。请重新输入，已提交的请求只能查询。')
  }
  if (!r.ok) throw Error('请求未通过，请检查地址、模型专用密钥和参数。若已提交，只查询原回执。')
  return r.json()
}

async function perform(fn) {
  if (busy.value) return
  busy.value = true
  warning.value = ''
  try { await fn() }
  catch (e) { warning.value = e instanceof TypeError ? '连接中断。若已提交，只查询原回执。' : e.message }
  finally { busy.value = false }
}
function preview() {
  if (review.value || receipt.value) return
  perform(async () => {
    const data = await post('preview', { settings: settings() })
    clock.value = Date.now()
    review.value = data
    approved.value = false
  })
}
function edit() {
  perform(async () => {
    const { id, ticket } = review.value
    if (ticket) {
      const state = await post('cancel', { id, ticket })
      if (!['revoked', 'expired'].includes(state.state)) receipt.value = state
    }
    form.key = ''
    review.value = null
    approved.value = false
  })
}
function send() {
  if (!review.value?.ticket || !approved.value || !remaining.value) return
  perform(async () => {
    const { id, ticket } = review.value
    const body = { id, ticket, settings: settings(), confirmed: true }
    sessionStorage.setItem(storageKey, id)
    receipt.value = { id }
    review.value = null
    approved.value = false
    form.key = ''
    const { answer: text, ...record } = await post('send', body)
    receipt.value = record
    answer.value = text || ''
  })
}
function refresh() {
  perform(async () => { receipt.value = await post('status', { id: receipt.value.id }) })
}
function reset() {
  sessionStorage.removeItem(storageKey)
  answer.value = warning.value = form.prompt = form.key = ''
  receipt.value = null
}
function download() {
  const a = document.createElement('a')
  a.href = URL.createObjectURL(new Blob([JSON.stringify(receipt.value, null, 2)], { type: 'application/json' }))
  a.download = 'single-' + receipt.value.id + '.json'
  a.click()
  setTimeout(() => URL.revokeObjectURL(a.href), 1000)
}
onMounted(() => {
  timer = setInterval(() => { clock.value = Date.now() }, 500)
  const id = sessionStorage.getItem(storageKey)
  if (id) { receipt.value = { id }; refresh() }
})
onUnmounted(() => clearInterval(timer))
</script>

<template>
  <main class="single">
    <header><a href="./">← 返回工作台</a><span>独立验证 · 不读取项目</span></header>
    <h1>单次推理验证</h1>
    <p>仅向已有服务发送一条短输入。当前只开放隔离回环验收，真实服务仅做本地预检。</p>
    <p v-if="warning" role="alert">{{ warning }}</p>
    <label v-if="needPassword">网站访问口令<input v-model="sitePassword" type="password" autocomplete="off"></label>
    <section v-if="receipt" aria-live="polite">
      <small>验证回执 · {{ receipt.id }}</small>
      <h2 data-testid="state">{{ states[receipt.state] || '状态未知，只查询原回执' }}</h2>
      <p v-if="receipt.simulated">隔离模拟 · 不计入真实成果</p>
      <div class="counts">
        <div v-for="(label, key) in counters" :key="key">{{ label }}<b>{{ show(receipt.counts?.[key]) }}</b></div>
      </div>
      <p>HTTP {{ show(receipt.http_status) }} · 写出只证明本机完成写入，HTTP 回执不能证明生成或结算。</p>
      <pre v-if="answer" data-testid="answer">{{ answer }}</pre>
      <p v-else-if="receipt.success">回答正文仅在首次返回时展示。</p>
      <p v-if="result?.charge_uncertain">回答无效，费用仍不确定。以下仅列可核对的计量信息。</p>
      <p data-testid="usage">输入 {{ show(result?.tokens.prompt_tokens) }} · 输出 {{ show(result?.tokens.completion_tokens) }} · 总计 {{ show(result?.tokens.total_tokens) }} tokens</p>
      <p data-testid="cost">服务报告金额 {{ show(result?.cost.actual) }}（币种 {{ show(result?.cost.currency) }}） · 按用户单价估算 {{ show(result?.cost.estimate) }}（币种 {{ show(receipt.rates?.currency) }}）</p>
      <p>结算未核实。未知不代表免费，不得自动重发。</p>
      <details v-if="receipt.counts"><summary>脱敏证据与参数</summary><pre>{{ JSON.stringify(receipt, null, 2) }}</pre></details>
      <footer>
        <button class="btn btn-primary" :disabled="busy" @click="refresh">只查状态</button>
        <button v-if="receipt.counts" class="btn" @click="download">导出脱敏回执</button>
        <button v-if="['ok','expired','revoked','refused','invalid','blocked'].includes(receipt.state)" class="btn" :disabled="busy" @click="reset">开始另一项验证</button>
      </footer>
    </section>
    <section v-else-if="review">
      <small>02 / 核对最终请求</small>
      <h2>{{ form.model }}</h2>
      <p>目标 {{ form.endpoint }}</p>
      <p>Chat Completions · {{ form.auth }} · 本人临时模型专用密钥 · 可核修订未知</p>
      <p>输出上限 {{ form.max_tokens }} tokens · 温度 {{ form.temperature }} · 非流式 · 重试 0 次</p>
      <p>最终输入（单条 user 消息）</p>
      <pre>{{ form.prompt }}</pre>
      <p v-if="pricing">每百万 tokens 估算单价 {{ rates.input }} / {{ rates.output }} {{ rates.currency }}，不构成费用上限。</p>
      <p v-if="review.ticket">费用依据为隔离回环模拟，无真实扣费。确认有效至 {{ new Date(review.expires * 1000).toLocaleString() }}，剩余 {{ remaining }} 秒。</p>
      <p v-else role="alert">费用上限及授权依据未知，禁止发送。非生成与生成请求均为 0。</p>
      <label v-if="review.ticket" class="inline"><input type="checkbox" v-model="approved" :disabled="busy">我确认密钥归属此目标，授权上述输入只发送一次</label>
      <footer>
        <button class="btn" :disabled="busy" @click="edit">返回修改并撤销确认</button>
        <button v-if="review.ticket" class="btn btn-primary" :disabled="busy || !approved || !remaining" @click="send">确认发送一次</button>
      </footer>
    </section>
    <section v-else>
      <small>01 / 配置已有服务</small>
      <fieldset :disabled="busy">
        <label>完整服务地址<input v-model="form.endpoint" @input="form.key = ''" autocomplete="off" placeholder="https://…/chat/completions"></label>
        <div class="grid">
          <label>模型 ID<input v-model="form.model" autocomplete="off"></label>
          <label>认证方式<select v-model="form.auth" @change="form.key = ''"><option value="bearer">Bearer</option><option value="x-api-key">X-API-Key</option><option value="api-key">api-key</option></select></label>
        </div>
        <label>临时模型专用密钥<input v-model="form.key" type="password" autocomplete="new-password"></label>
        <label>短输入 · 最多 512 字符<textarea rows="3" maxlength="512" v-model="form.prompt" placeholder="请勿填写项目内容、凭据或个人信息"></textarea></label>
        <div class="grid">
          <label>输出上限（1–256 tokens）<input type="number" v-model.number="form.max_tokens" min="1" max="256"></label>
          <label>温度（0–2）<input type="number" step="0.1" min="0" max="2" v-model.number="form.temperature"></label>
        </div>
        <label class="inline"><input type="checkbox" v-model="pricing">按用户提供的每百万 tokens 单价估算（可选）</label>
        <div class="grid" v-if="pricing">
          <label>输入单价<input type="number" v-model.number="rates.input" min="0"></label>
          <label>输出单价<input type="number" v-model.number="rates.output" min="0"></label>
          <label>三位大写币种<input maxlength="3" v-model="rates.currency"></label>
        </div>
      </fieldset>
      <footer><button class="btn btn-primary" :disabled="busy" @click="preview">本地预检并核对</button><span>不连接模型服务</span></footer>
    </section>
  </main>
</template>

<style scoped>
.single { max-width: 800px; margin: auto; padding: 32px 18px 72px; color: #172944; line-height: 1.65; overflow-wrap: anywhere }
header, footer, .inline { display: flex; flex-wrap: wrap; align-items: center; gap: 12px }
header { justify-content: space-between; margin-bottom: 24px }
a, small { color: #2758be; font-weight: 650 }
section { padding: clamp(16px,4vw,32px); background: white; border: 1px solid #dbe3ed; border-radius: 18px; margin-top: 22px }
h1,h2,p { margin: 10px 0 }
fieldset { border: 0; padding: 0; margin: 0; min-width: 0 }
label { display: grid; gap: 6px; margin-top: 14px; font-weight: 550; min-width: 0 }
input:not([type=checkbox]),select,textarea { width: 100%; padding: 10px; border: 1px solid #bdcbdc; border-radius: 8px; background: white; font: inherit }
.inline input { width: 17px; height: 17px }
.grid,.counts { display: grid; gap: 14px; grid-template-columns: repeat(auto-fit,minmax(min(100%,210px),1fr)) }
.counts { grid-template-columns: repeat(auto-fit,minmax(130px,1fr)) }
.counts div,pre { padding: 14px; background: #f1f6fd; border-radius: 10px; white-space: pre-wrap; overflow-wrap: anywhere }
b { display: block; font-size: 22px }
footer { margin-top: 22px }
[role=alert] { color: #96381e; background: #fff4e5; padding: 12px }
summary { cursor: pointer }
</style>
