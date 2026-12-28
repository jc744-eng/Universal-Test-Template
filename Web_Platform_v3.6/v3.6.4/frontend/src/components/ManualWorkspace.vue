<template>
  <section class="manual" aria-label="已有工作区">
    <header class="card intro">
      <div>
        <div class="tag">本人手动启停 · 不接管服务器</div>
        <h2>接入已有工作区</h2>
        <a href="./workspace.html">在本人工作区运行一次网页推理 →</a>
        <p>只操作你指定的现有环境。网页不会申请算力、唤醒实例或代你关机。</p>
      </div>
      <span class="badge">{{ options.read_enabled ? '按次授权只读' : '仅本机准备' }}</span>
    </header>
    <div v-if="options.offline" class="tag">离线模拟 · 仅用于验证软件，未连接本人云端环境。</div>
    <div v-if="options.interrupted" class="warning" role="alert">
      有工作未完成交接，远端状态未知。请立即在官网确认本人资源并停止，保留现场供核对。本站不会恢复或重试。
    </div>
    <div class="columns">
      <form class="card setup" autocomplete="off" @submit.prevent="submit">
        <fieldset :disabled="busy || !!ticket || state === 'done'">
          <legend>1　确认本人已有环境</legend>
          <div class="pair">
            <label>连接档案
              <select v-model="form.profile" required>
                <option value="" disabled>请选择本人的档案</option>
                <option v-for="(p,key) in options.profiles" :key="key" :value="key">{{ p.name }} · {{ p.tenant }}</option>
              </select>
            </label>
            <label>官网站点根地址<input v-model.trim="form.site" type="url" required placeholder="https://…"></label>
            <label>本人用户名<input v-model.trim="form.owner" required placeholder="与站点返回的用户名一致"></label>
            <label>服务器类型
              <select v-model="form.target" required><option value="" disabled>明确指定目标</option>
                <option value="default">本人默认服务器</option><option value="named">本人命名服务器</option>
              </select>
            </label>
            <label v-if="form.target==='named'">服务器名称<input v-model.trim="form.server" required></label>
          </div>
          <p v-if="loaded && !Object.keys(options.profiles).length">请先在云端模型管理中建立本人档案。请勿在此填写任何密钥。</p>
          <h3>2　为手动关机留出时间</h3>
          <p>以下均为北京时间（UTC+8）。总预算从最早可能计费时开始，含等候、失败和停机延迟。</p>
          <div class="pair">
            <label v-for="(name,key) in times" :key="key">{{ name }}<input v-model="form[key]" type="datetime-local" required></label>
            <label>会话总预算<input v-model.trim="form.budget" inputmode="decimal" required placeholder="正数"></label>
            <label>计费单位代码<input v-model.trim="form.unit" required placeholder="请按平台填写"></label>
          </div>
          <h3>3　限定操作范围</h3>
          <label>本次最多执行
            <select v-model="form.level">
              <option value="read">只读核验</option>
              <option value="probe">小文件及专用内核验证</option>
              <option value="predict">验证后加载指定模型并推理一次</option>
            </select>
          </label>
          <label v-if="form.level==='predict'">已核对许可的模型清单（JSON）
            <textarea v-model.trim="form.manifest" rows="5" required spellcheck="false" placeholder="粘贴经授权的模型清单，勿含凭据或项目代码"></textarea>
            <small>需指定公开仓库、固定修订、许可、来源、文件摘要和容量。只读缓存不会自动切换为下载。</small>
          </label>
          <label class="agree"><input type="checkbox" v-model="form.handoff" required>我本人负责官网启停，已约定异常联系方式和停工时间。</label>
        </fieldset>
        <template v-if="action">
          <p v-if="action==='predict'">此次将按清单使用缓存或从公开仓库下载，文件保留在专用目录。只使用已装依赖。</p>
          <label class="agree grant"><input type="checkbox" v-model="consent" :disabled="busy" required>{{ grants[action] }}</label>
        </template>
        <div class="actions">
          <button class="primary" v-if="state==='form' || action" :disabled="busy || (!!action && !consent)">
            {{ busy ? '正在核验…' : (labels[action] || '在本机检查方案') }}
          </button>
          <button type="button" v-if="ticket" @click="stop">停止后续工作并交还</button>
          <button type="button" v-if="!busy && !ticket && state!=='form'" @click="reset">重新准备</button>
        </div>
      </form>
      <aside class="card progress" aria-live="polite">
        <h3>本次交接</h3>
        <ol><li v-for="(step,i) in steps" :key="step" :class="{passed:i < passed}">
          <span>{{ i < passed ? '✓' : i+1 }}</span>{{ step }}
        </li></ol>
        <div v-if="error" class="warning" role="alert">{{ error }}</div>
        <div v-if="report">
          <p>预留关机 {{ report.stop_margin_seconds / 60 }} 分钟</p>
          <p v-if="report.model_bytes">清单大小 {{ report.model_bytes.toLocaleString() }} 字节</p>
          <p>范围摘要 <code>{{ report.scope.slice(0,16) }}</code></p>
          <p v-if="ticket">距离停工还有 {{ left }} 秒</p>
          <button type="button" @click="save">导出脱敏检查记录</button>
        </div>
        <p v-if="!options.read_enabled">当前未启用现场只读。可在本机检查方案，请勿为验证临时开机。</p>
        <p v-else-if="!options.execution_enabled">当前未开放工作区执行。</p>
        <p v-if="state==='observed'" class="tag">只读核对已完成，未授权执行。请按约定回官网关机。</p>
        <p v-if="state==='done'" class="tag">本次范围已完成，请立即回官网关机。</p>
        <p v-if="ticket && !action">本次授权范围已到，停止后续工作并交还。</p>
        <div class="warning"><strong>请在官网确认服务器已停止</strong><br>
          关闭网页或结束内核都不能保证停止计费。失联时请立即在官网核对，勿重复申请。已发送的工作可能继续运行。</div>
        <p>本次不发送项目。未采集余额差额，实际扣费和最终结算均未核实。本站倒计时无法强制封顶。</p>
      </aside>
    </div>
  </section>
</template>

<script setup>
import { ref, computed, reactive, onMounted, onBeforeUnmount, watch } from 'vue'
const options = ref({ profiles: {} }), loaded = ref(false), error = ref(''), busy = ref(false)
const ticket = ref(''), state = ref('form'), consent = ref(false), report = ref(null), left = ref(0)
const form = reactive({profile:'', site:'', owner:'', server:'', target:'', begin:'', cutoff:'', end:'',
  budget:'', unit:'', level:'read', manifest:'', handoff:false})
const times = {begin:'最早计费时间', cutoff:'开发方停止派发', end:'最迟完成关机'}
const grants = {
  read:'已在官网确认就绪，仅授权本次核对本人身份、指定实例和工作区权限。',
  probe:'授权在随机独立目录读写测试文件、新建专用内核、执行一次回读及结束该内核。目录将保留。',
  predict:'已核对清单和许可，授权按指定来源准备模型并加载，使用随机短文本生成一个词元。'
}
const labels = {read:'核对本人工作区', probe:'验证专用内核', predict:'执行一次最小推理'}
const steps = ['本机方案检查','工作区与权限核对','文件与内核往返','无项目最小推理']
const messages = {
  kernel_occupied:'无法确认专用内核空闲且仅由本次使用。已停止后续操作，请在官网人工核对。',
  profile:'连接档案或凭据已变化。', site:'站点与后端档案不一致。', owner:'本人身份不符。',
  tenant:'缺少一致的租户依据。', target:'未找到指定的本人服务器。', not_ready:'目标未就绪或有未决操作。',
  generation:'无法核实唯一实例和不会唤醒的专属路径。', route:'平台返回的实际路径不符。',
  unproven_limit:'无法确认完整会话费用上限或强制时限。', budget:'请填写有效会话预算。',
  permission:'权限声明不足或身份不可比。', capacity:'模型容量依据不足。', manifest:'模型清单缺失或不可验证。',
  invalid_plan:'请核对站点、账号、目标和清单格式。', window:'请核对最早计费、停止派发和最后关机时间。',
  expired:'会话已过期或任务中断。', changed:'实例或账号发生变化。', previous:'上次工作仍需人工核对。',
  busy:'已有核验会话。', used:'该实例已执行过探测。', execution_closed:'执行未开放。'
}
const action = computed(() => {
  if (state.value==='local' && options.value.read_enabled) return 'read'
  if (options.value.execution_enabled && !options.value.interrupted) {
    if (state.value==='probe' && form.level!=='read') return 'probe'
    if (state.value==='predict' && form.level==='predict') return 'predict'
  }
  return ''
})
const passed = computed(() => {
  const has = name => report.value?.events?.some(e => e.event===name)
  return has('prediction_verified') ? 4 : has('probe_verified') ? 3 : has('declarations_checked') ? 2 : report.value ? 1 : 0
})
function plan() {
  const result = {...form, revision:options.value.revision, tenant:options.value.profiles[form.profile]?.tenant,
    server:form.target==='default'?'':form.server, model:form.level==='predict'?form.manifest:null}
  delete result.manifest
  for (const key of Object.keys(times)) result[key] = Date.parse(form[key]+'+08:00')/1000
  return result
}
async function call(body) {
  const headers = {'Content-Type':'application/json'}
  const auth = localStorage.getItem('utt_access_token')
  if (auth) headers['X-Access-Token'] = auth
  const res = await fetch('/api/manual-workspace',{method:'POST', headers, body:JSON.stringify(body),
    cache:'no-store',redirect:'error',keepalive:body.action==='cancel'})
  const result = await res.json()
  if (!res.ok) throw new Error(messages[result.detail] || '核验中断，请在官网确认状态。')
  return result
}
let generation=0, timer
function reset() {
  generation++
  state.value='form'; busy.value=false; report.value=null; consent.value=false; error.value=''
}
watch(form, () => {if (!ticket.value && !busy.value) reset()})
function stop() {
  const old=ticket.value
  generation++; ticket.value=''; consent.value=false; busy.value=false; state.value='stopped'
  const stopped=generation
  if (old) call({action:'cancel', ticket:old}).catch(()=>{
    // The backend may already have revoked the ticket on a kernel conflict.
    if (generation===stopped && !error.value) error.value='未收到停工确认，请立即核对官网。'
  })
}
async function submit() {
  const current=generation, step=action.value
  if (busy.value || (!step && state.value!=='form')) return
  busy.value=true; error.value=''
  try {
    const data=await call(step ? {action:step, plan:plan(), consent:consent.value,
      scope:report.value.scope, ticket:ticket.value} : {action:'plan',plan:plan()})
    const {ticket:key,...safe}=data
    if (current!==generation) {
      if (key) call({action:'cancel',ticket:key}).catch(()=>{})
      return
    }
    ticket.value=key || ''; report.value=safe; state.value=data.state; tick()
  } catch(e) {
    if (current===generation) {if (ticket.value) stop(); error.value=e.message}
  } finally { if (current===generation) {busy.value=false; consent.value=false} }
}
function tick() {
  if (!ticket.value) return
  left.value=Math.max(0,Math.floor(plan().cutoff-Date.now()/1000))
  if (!left.value) stop()
}
function save() {
  const href=URL.createObjectURL(new Blob([JSON.stringify(report.value,null,2)],{type:'application/json'}))
  const a=document.createElement('a'); a.href=href; a.download='manual-workspace.json'; a.click()
  setTimeout(()=>URL.revokeObjectURL(href), 1000)
}
function leave(){ if (ticket.value || busy.value) stop() }
onMounted(async()=>{
  window.addEventListener('pagehide',leave)
  let i=0
  timer=setInterval(()=>{
    tick()
    if (++i%5===0 && ticket.value) {
      const key=ticket.value
      call({action:'heartbeat',ticket:key}).catch(()=>{if (ticket.value===key) stop()})
    }
  },1000)
  try {options.value=await call({action:'options'});loaded.value=true} catch(e){error.value=e.message}
})
onBeforeUnmount(()=>{clearInterval(timer);window.removeEventListener('pagehide',leave);leave()})
</script>

<style scoped>
.manual{max-width:1120px;margin:auto;color:#182c51;display:grid;gap:18px}
.manual .card{padding:24px;border-radius:16px;background:white;border:1px solid #dbe4f2;min-width:0}
.intro,.actions{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.manual h2{margin:6px 0;font-size:22px}.manual h3,legend{font-size:16px;font-weight:700;margin:0 0 14px}
.manual p,small{font-size:13px;line-height:1.65;color:#526784;margin:6px 0}
.tag,.badge{font-size:13px;color:#087459;font-weight:650}.badge{background:#e5f7f1;padding:8px 12px;border-radius:8px}
.columns{display:grid;grid-template-columns:minmax(0,1.8fr) minmax(278px,1fr);gap:18px;align-items:start}
fieldset{padding:0;margin:0;border:none;min-width:0}.setup h3{margin:23px 0 6px}
.pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.manual label{display:grid;gap:6px;font-size:13px;font-weight:550;margin-top:6px;min-width:0}
.manual input:not([type=checkbox]),.manual select,.manual textarea{padding:9px 10px;min-width:0;width:100%;border:1px solid #c9d6eb;border-radius:8px;background:white;color:inherit}
.manual .agree{display:flex;align-items:flex-start;gap:8px;margin:16px 0;font-weight:400;line-height:1.6}
.agree input{margin:4px 0 0}.grant{color:#3345ba}
.manual button{padding:9px 14px;font-weight:600;font-size:13px;border-radius:8px;border:1px solid #d4dff1;background:white;color:inherit;cursor:pointer}
.manual button.primary{background:#424ee9;color:white;border-color:transparent}.manual button:disabled{opacity:.55;cursor:default}
ol{list-style:none;padding:0;display:grid;gap:12px}li{display:flex;gap:10px;align-items:center;font-size:14px;color:#536483}
li span{border-radius:50%;display:grid;place-items:center;width:26px;height:26px;background:#eef3fc}.passed,.passed span{color:#087459}.passed span{background:#e2f8f1}
.warning{background:#fff6e7;color:#804608;font-size:13px;line-height:1.7;padding:14px;border-radius:10px;margin:14px 0}
@media(max-width:900px){.columns{grid-template-columns:1fr}.manual .card{padding:17px}}
@media(max-width:550px){.pair{grid-template-columns:1fr}}
</style>
