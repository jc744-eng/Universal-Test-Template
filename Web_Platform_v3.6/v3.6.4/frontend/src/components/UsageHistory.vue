<template>
  <section class="history-view" aria-labelledby="usage-title">
    <div class="card access">
      <div class="headline">
        <div>
          <h2 id="usage-title">当前凭据的近期用量</h2>
          <p>仅查看本人会话统计。查询不会启动算力，也不会写入实验或费用账本。</p>
        </div>
        <span class="badge" :class="{sample: demo}">{{ demo ? '离线示例 · 合成数据' : '只读' }}</span>
      </div>
      <div v-if="pairing" class="pair">
        <template v-if="!grant && enrollment && !manual">
          <h3>用本机查看口令解锁</h3>
          <p>仅授权当前标签页查看本人用量。解锁不会查询平台，请勿输入云端密钥。</p>
          <div class="tools">
            <label>本机查看口令
              <input ref="passwordInput" type="password" maxlength="128" autocomplete="off"
                :disabled="connecting" @keydown.enter.prevent="unlock" placeholder="输入本机独立查看口令" />
            </label>
            <button class="btn btn-primary" :disabled="connecting" @click="unlock">{{ connecting ? '正在验证…' : '解锁个人用量' }}</button>
            <button class="btn" :disabled="connecting" @click="manual = true; disconnect()">改用临时配对</button>
          </div>
        </template>
        <template v-else-if="!grant">
          <p v-if="!enrollment">首次设置可在专用终端输入 s，核验本人凭据并设置独立查看口令。刷新后即可在网页解锁。</p>
          <button v-else class="btn" @click="manual = false; disconnect()">返回口令解锁</button>
          <p>仅限本人专用电脑。在启动网站的终端输入 p，选择本人档案并核对配对码。不要在网页输入平台密钥。</p>
          <div class="tools">
            <button class="btn" :disabled="connecting" @click="startPair">{{ code ? '重新生成配对码' : '生成配对码' }}</button>
            <code v-if="code">{{ code }}</code>
            <button v-if="code" class="btn" :disabled="connecting" @click="confirmPair">检查授权</button>
          </div>
        </template>
        <div v-else class="tools">
          <span>{{ unlocked ? "已授权" : "已配对" }}{{ !result && !busy ? (queried ? '，记录已清除' : '，尚未查询') : '' }} · {{ grant.name }} · 最长 5 分钟，离开时清屏并尝试解除，必要时在终端输入 r 撤销</span>
          <button class="btn" @click="disconnect()">{{ unlocked ? "锁定并清屏" : "解除配对" }}</button>
        </div>
      </div>
      <div class="tools">
        <label>数据来源
          <select :disabled="connecting" v-model="source" @change="clear">
            <option value="">请选择数据来源</option>
            <option v-if="grant" :value="grant.profile">个人档案 · {{ grant.name }}</option>
            <option value="example">离线示例 · 合成数据</option>
          </select>
        </label>
        <button class="btn btn-primary" :disabled="!source || busy" @click="query">
          {{ busy ? '正在查询…' : demo ? '查看离线示例' : '授权本次查询' }}
        </button>
        <button v-if="result || busy" class="btn" @click="clear">清除显示</button>
      </div>
      <p v-if="!grant && !checking && !pairing" class="notice">个人用量尚未开放。当前可查看离线示例，不会访问云端。个人配对需在专用本机终端启动 python -m backend.personal_view。</p>
      <p v-if="error" role="alert" class="alert alert-error">{{ error }}</p>
    </div>
    <template v-if="result">
      <div class="summary">
        <div class="card metric"><span>平台汇总时长</span><strong>{{ result.total_minutes ?? '未知' }} <small>分钟</small></strong></div>
        <div class="card metric"><span>平台汇总会话</span><strong>{{ result.total_sessions ?? '未知' }} <small>次</small></strong></div>
        <div class="card metric"><span>本次返回明细</span><strong>{{ result.sessions.length }} <small>条</small></strong></div>
      </div>
      <div class="card records">
        <div class="headline">
          <h3>{{ demo ? '近期会话 · 离线示例' : '近期会话' }}</h3>
          <span class="muted small">{{ demo ? '示例加载时间' : '查询时间' }} {{ result.observed_at }}</span>
        </div>
        <p v-if="!demo" class="small">本页仅列近期用量。缺少唯一计费编号或当时费率时，请勿用当前报价回填。可在「成本分析」导入脱敏快照，查看推算覆盖率和未分摊记录。</p>
        <p>统计范围未提供。汇总与近期列表的时间范围或状态口径可能不同，明细按返回顺序展示。</p>
        <div v-if="result.sessions.length" class="scroll" tabindex="0">
          <table>
            <thead><tr><th>资源 / 加速器</th><th>开始 / 结束时间</th><th>统计分钟</th><th>会话状态</th><th>时长核对</th><th>历史预估积分</th><th>实际扣费</th><th>结清</th></tr></thead>
            <tbody><tr v-for="(row,i) in result.sessions" :key="i">
              <td><b>{{ row.resource || '资源未知' }}</b>
                <div>{{ row.accelerator || row.accelerator_type || '加速器未知' }}</div>
                <small v-if="row.accelerator && row.accelerator_type && row.accelerator !== row.accelerator_type">{{ row.accelerator_type }}</small>
              </td>
              <td class="times">{{ row.start ?? '未知' }}<br>{{ row.end ?? '未提供' }}</td>
              <td class="num">{{ row.minutes ?? '未知' }}</td>
              <td>{{ row.status ?? '未知' }}</td>
              <td class="duration">
                <span :class="['check', checkTone(row.duration_check)]">{{ describe(row.duration_check) }}</span>
                <div v-if="row.duration_check?.reference_minutes != null">
                  {{ row.duration_check.code === 'wall_only' ? '表面时间差' : '起止时间差' }} {{ row.duration_check.reference_minutes }} 整分钟
                </div>
              </td>
              <td>{{ row.estimated ?? '依据不足' }}</td>
              <td>{{ (row.charge_evidence === 'unverified' ? null : row.charged) ?? '未取得可核验扣费记录' }}</td>
              <td>{{ row.charge_evidence !== 'unverified' && row.settled === true ? '已结清' : '未核实' }}</td>
            </tr></tbody>
          </table>
        </div>
        <p v-else class="empty">平台未返回近期明细。</p>
        <div class="notice">
          <p><b>时长核对</b>　仅对已完成且时区明确的会话，用起止时间差向下取整后对照统计分钟。未注明时区时，表面时间差仅供参考。平台原值保留，差异不能证明统计有误。</p>
          <p><b>费用依据</b>　会话跨度不能证明 GPU 计算时长或计费时长。缺少当时费率与计费规则时不估算。未取得逐笔扣费凭证时，不能认定免费。会话结束也不能证明停费或结清。</p>
        </div>
      </div>
    </template>
    <div v-else-if="!busy && !error" class="card empty">
      <UiIcon name="history" />
      <h3>{{ grant && source === grant.profile ? "下一步，点击「授权本次查询」" : "尚未查询用量" }}</h3>
      <p>{{ grant && source === grant.profile ? "5 分钟是授权有效期。点击后才会读取本人的近期会话。" : "选择数据来源后主动查询。切换来源或离开页面时，记录会清除。" }}</p>
    </div>
  </section>
</template>

<script setup>
import { computed, onMounted, onBeforeUnmount, ref } from 'vue'
import UiIcon from './UiIcon.vue'
import { api } from '../api'
import { exampleUsage } from '../utils/usageExample'
const durationLabels = new Map([
  ['match', '整分钟相符'], ['different', '与统计分钟不同'], ['reversed', '结束早于开始'],
  ['completed_missing_end', '已完成，缺结束时间'], ['missing_start', '缺开始时间'],
  ['missing_end', '缺结束时间'], ['missing_minutes', '缺统计分钟'],
  ['status_unconfirmed', '未确认完成'], ['unknown_zone', '时区不明'],
  ['wall_only', '时区不明'], ['unsupported_format', '时间精度或格式不适用']
])
function checkTone(check) {
  if (check?.code === 'match') return 'matched'
  if (['different','reversed','completed_missing_end'].includes(check?.code)) return 'review'
  return 'uncertain'
}
function describe(check) {
  const label = durationLabels.get(check?.code)
  if (!label) return '无法核对'
  return checkTone(check) === 'uncertain' ? '无法核对 · ' + label : label
}
const source = ref('')
const grant = ref(null)
const checking = ref(true)
const result = ref(null)
const busy = ref(false)
const error = ref('')
const demo = computed(() => source.value === 'example')
let generation = 0, controller, timer
function wipe() { if (passwordInput.value) passwordInput.value.value = '' }
function clear() {
  wipe()
  generation++
  controller?.abort()
  clearTimeout(timer)
  result.value = null
  busy.value = false
  error.value = ''
}
const pairing = ref(false), connecting = ref(false), code = ref('')
const queried = ref(false)
const enrollment = ref(''), manual = ref(false), unlocked = ref(false), passwordInput = ref(null)
let session = '', watchdog, epoch = 0
function disconnect(message = '') {
  const previous = session
  epoch++
  clearTimeout(watchdog)
  clear()
  session = ''
  code.value = ''
  unlocked.value = false
  queried.value = false
  grant.value = null
  source.value = ''
  connecting.value = false
  error.value = message
  if (previous) {
    const changed = epoch
    api.unpair(previous).catch(() => {
      if (changed === epoch && !session && !source.value) {
        error.value = '本页已清屏，未能确认服务端已解除配对。请在启动网站的终端输入 r 撤销。'
      }
    })
  }
}
async function unlock() {
  if (connecting.value || !passwordInput.value?.value) return
  const password = passwordInput.value.value
  disconnect()
  const active = epoch
  connecting.value = true
  try {
    const key = hex(crypto.getRandomValues(new Uint8Array(32)))
    session = key
    await api.unlockUsage(key, enrollment.value, password)
    if (active !== epoch) { api.unpair(key).catch(() => {}); return }
    const current = await api.usageGrant(key, AbortSignal.timeout(4000))
    if (active !== epoch) return
    if (!current?.grant_version || document.hidden) throw Error()
    clear()
    unlocked.value = true
    grant.value = current
    source.value = current.profile
    monitor(active)
  } catch {
    if (active === epoch) {
      const issued = session
      session = ''
      disconnect('解锁失败。请核对查看口令，连续失败请等一分钟。更换绑定后请刷新。')
      if (issued) api.unpair(issued).catch(() => {})
    }
  } finally {
    if (active === epoch) connecting.value = false
  }
}
function leave() {
  if (session) disconnect()
  else clear()
}
function hide() {
  if (document.hidden) wipe()
  // Switching to the console while copying a fresh challenge must not destroy it.
  if (document.hidden && (grant.value || connecting.value || busy.value || result.value)) leave()
}
function hex(bytes) {
  return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('')
}
async function startPair() {
  disconnect()
  const active = epoch
  connecting.value = true
  try {
    session = hex(crypto.getRandomValues(new Uint8Array(32)))
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(session))
    if (epoch === active) code.value = hex(new Uint8Array(hash)).slice(0, 32)
  } catch {
    if (epoch === active) disconnect('无法生成配对码，请使用本机安全浏览器。')
  } finally {
    if (epoch === active) connecting.value = false
  }
}
function monitor(active) {
  watchdog = setTimeout(async () => {
    try {
      const current = await api.usageGrant(session, AbortSignal.timeout(2000))
      if (active !== epoch) return
      if (!current || current.grant_version !== grant.value?.grant_version ||
          current.profile !== grant.value.profile || current.revision !== grant.value.revision) throw Error()
      monitor(active)
    } catch {
      if (active === epoch) disconnect('本机授权已失效或无法核实，记录已清除。')
    }
  }, 1500)
}
async function confirmPair() {
  const active = epoch
  connecting.value = true
  error.value = ''
  try {
    const current = await api.usageGrant(session, AbortSignal.timeout(4000))
    if (epoch !== active) return
    if (!current?.grant_version) throw Error()
    clear()
    grant.value = current
    source.value = current.profile
    code.value = ''
    monitor(active)
  } catch {
    if (epoch === active) error.value = '尚未配对，请在本机终端完成授权再检查。'
  } finally {
    if (epoch === active) connecting.value = false
  }
}
onMounted(async () => {
  window.addEventListener('pagehide', leave)
  document.addEventListener('visibilitychange', hide)
  try {
    grant.value = await api.usageGrant()
    if (!grant.value) {
      const status = await api.usagePairing()
      pairing.value = status.enabled === true
      enrollment.value = status.enrollment || ''
    }
  }
  catch { grant.value = null }
  finally { checking.value = false }
})
onBeforeUnmount(() => {
  leave()
  window.removeEventListener('pagehide', leave)
  document.removeEventListener('visibilitychange', hide)
})
async function query() {
  if (busy.value || !source.value) return
  clear()
  if (demo.value) { result.value = exampleUsage(); return }
  if (!grant.value || source.value !== grant.value.profile) return
  const id = generation
  const chosen = source.value
  const revision = grant.value.revision
  const version = grant.value.grant_version
  const start = performance.now()
  busy.value = true
  controller = new AbortController()
  try {
    if (typeof version !== 'string' || !version.trim()) throw Error()
    const value = await api.usageHistory(chosen, revision, version, controller.signal, session)
    if (id !== generation) return
    if (value.grant_version !== version) throw Error()
    const current = await api.usageGrant(session, controller.signal)
    if (id !== generation || chosen !== source.value) return
    const ttl = value.valid_seconds * 1000 - (performance.now() - start)
    if (current?.profile !== chosen || current.revision !== revision ||
        current.grant_version !== version || !Number.isFinite(ttl) || ttl <= 0) throw Error()
    queried.value = true
    result.value = value
    timer = setTimeout(clear, ttl)
  } catch {
    if (id === generation) {
      if (session) return disconnect('授权或用量无法核实，记录已清除。请重新配对。')
      source.value = ''
      grant.value = null
      error.value = '未能核实本次用量。旧记录已清除，请核实权限后重新进入页面。'
    }
  } finally {
    if (id === generation) busy.value = false
  }
}
</script>

<style scoped>
.pair { background:var(--bg-secondary,#f4f7ff); padding:14px; border-radius:10px; margin-top:16px }
.pair .tools { margin-top:8px; align-items:center }
 .pair input { box-sizing:border-box }
.pair code { overflow-wrap:anywhere; user-select:all }
.history-view { display:grid; gap:18px; min-width:0; grid-template-columns:minmax(0,1fr) }
.history-view .card { padding:22px 24px; margin:0; min-width:0 }
.headline,.tools { display:flex; justify-content:space-between; gap:14px; flex-wrap:wrap; align-items:center }
h2,h3,p { margin:0 }
h2 { font-size:20px }
h3 { font-size:16px }
p { color:var(--text-secondary); font-size:13px; margin-top:9px; line-height:1.7 }
.tools { margin-top:20px; align-items:end; justify-content:flex-start }
.tools label { display:grid; gap:7px; font-size:13px; min-width:0; width:min(320px,100%) }
input,select { width:100%; min-width:0; height:38px; border-radius:9px; padding:0 12px;
  color:var(--text); background:#fff; border:1px solid var(--border-strong) }
.badge { background:#e4f8f2; color:#056957; padding:5px 12px; border-radius:14px; font-size:12px }
.badge.sample { color:#884600; background:#fff1d9 }
.notice { background:var(--surface-subtle); padding:10px 14px; border-radius:9px; margin-top:18px }
.summary { display:grid; gap:14px; grid-template-columns:repeat(3,minmax(0,1fr)) }
.metric { display:grid; gap:10px; font-size:13px; color:var(--text-secondary) }
strong { font-size:26px; color:var(--primary); font-variant-numeric:tabular-nums }
small { font-size:12px; color:var(--text-secondary); font-weight:400 }
.notice p:first-child { margin-top:0 }
.check { display:inline-block; padding:3px 7px; border-radius:6px; font-size:12px; font-weight:600 }
.check.matched { color:#056957; background:#e4f8f2 }
.check.review { color:#8a4208; background:#fff0d8 }
.check.uncertain { color:#455572; background:#edf1f8 }
.duration div { margin-top:4px }
.scroll { overflow:auto; margin-top:18px }
table { width:100%; font-size:13px; text-align:left; border-collapse:collapse; white-space:nowrap }
th,td { padding:14px 10px; border-bottom:1px solid var(--border); line-height:1.7 }
td:first-child { white-space:normal; overflow-wrap:anywhere; min-width:130px }
td div,.times { font-size:12px; color:var(--text-secondary) }
th { background:var(--surface-subtle) }
.history-view .empty { text-align:center; padding:54px 16px }
.empty .ui-icon { width:36px; height:36px; color:var(--primary); margin-bottom:13px }
@media(max-width:690px){.summary{grid-template-columns:1fr}.history-view .card{padding:16px}.metric{display:flex;justify-content:space-between;align-items:center}}
</style>
