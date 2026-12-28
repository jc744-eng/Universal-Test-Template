<template>
  <div class="limits" style="grid-column:1 / -1" data-testid="model-limits-panel">
    <div class="limits-header">
      <div class="btn-row">
        <slot v-if="$slots.lookup" name="lookup" />
        <template v-else-if="mode === 'api'">
          <strong>Token 上限</strong>
          <button type="button" class="btn btn-sm" :disabled="busy || !limits?.query"
            @click="read(true, true)" data-testid="model-read-limits">{{ querying ? '查询中…' : '查询服务商' }}</button>
          <button type="button" class="btn btn-sm" :disabled="busy || !endpoint.trim() || !model.trim()"
            @click="read(true)" data-testid="model-local-limits">本地资料库</button>
          <button type="button" class="btn btn-sm" @click="focusContext">手动填写</button>
        </template>
        <button v-else-if="mode === 'local'" type="button" class="btn btn-sm" :disabled="busy || !endpoint.trim() || !model.trim()" @click="read(true)" data-testid="model-read-limits">
          {{ busy ? '读取中…' : '读取 Ollama 总 Token' }}
        </button>
        <button v-else type="button" class="btn btn-sm" :disabled="busy" @click="read(true)" data-testid="model-read-limits">
          {{ busy ? '读取中…' : '刷新云端模型总 Token' }}
        </button>
        <span v-if="!$slots.lookup" class="small muted">
          <template v-if="mode === 'local'">点击只读本机 Ollama 的标称总上下文（不自动探测）。其他服务可直接手填总上下文。</template>
          <template v-else-if="mode === 'aup'">直接读取已加载云端模型 config.json 实测总上下文，不发起额外推理。</template>
          <template v-else-if="limits?.query">仅点击「查询服务商」时联网，{{ queryHint }}。只读模型目录，不发起推理。查不到时回退到本地资料库。</template>
          <template v-else>按接口和模型 ID 自动匹配本地资料。无法查询时可手动填写总上下文。</template>
        </span>
      </div>
      <div v-if="effectiveContextLimit" class="limits-badges" data-testid="model-official-limits">
        <el-tag type="success" effect="light" size="small">{{ limits?.input_budget ? '输入上限（保守预算）' : '总上下文' }} {{ Number(effectiveContextLimit).toLocaleString() }} Token</el-tag>
        <el-tag v-if="effectiveOutputLimit" type="info" effect="light" size="small">{{ mode==='aup' ? '工作台单次输出上限' : '独立输出上限' }} {{ Number(effectiveOutputLimit).toLocaleString() }} Token</el-tag>
        <span class="small muted">
          <template v-if="mode === 'api' && limits?.method === 'local'">本地资料库 · </template>
          <a v-if="limits?.reference?.startsWith('https://')" :href="limits.reference" target="_blank" rel="noopener noreferrer">{{ limits.source }}</a>
          <template v-else>{{ effectiveSource }}</template>
        </span>
        <button v-if="(mode !== 'aup' || $slots.lookup) && effectiveContextLimit && windowSize !== effectiveContextLimit" type="button" class="btn btn-sm" @click="useModelLimit">
          使用上下文上限
        </button>
      </div>
    </div>

    <div v-if="message" class="small muted" role="status">{{ message }}</div>
    <div v-if="mode === 'api' && limits?.suggestions?.length" class="btn-row">
      <span class="small muted">请选择完整模型 ID</span>
      <button v-for="name in limits.suggestions" :key="name" class="btn btn-sm" type="button"
        @click="emit('choose-model', name)">{{ name }}</button>
    </div>
    <div v-if="mode === 'api' && Number(windowSize) > 0 && windowSize !== derivedWindow" class="small muted">
      当前使用手填或档案中的上下文 {{ Number(windowSize).toLocaleString() }} Token。
    </div>

    <div v-if="showBudget && Number(output) > 0" class="budget-meter" data-testid="token-budget-meter" aria-live="polite">
      <div class="budget-meter-head small">
        <span>
          <strong>Token 预算分配：</strong>
          <template v-if="preview?.estimated_tokens">
            预估输入 <b>{{ Number(preview.estimated_tokens).toLocaleString() }}</b> + 最大输出 <b>{{ Number(output).toLocaleString() }}</b> = <b>{{ (Number(preview.estimated_tokens) + Number(output)).toLocaleString() }}</b> / 总上下文 <b>{{ Number(effectiveWindow).toLocaleString() }}</b> Token
            （剩余 <b>{{ Math.max(0, Number(effectiveWindow) - Number(preview.estimated_tokens) - Number(output)).toLocaleString() }}</b> Token）
          </template>
          <template v-else>
            总上下文 <b>{{ Number(effectiveWindow).toLocaleString() }}</b> − 最大输出 <b>{{ Number(output).toLocaleString() }}</b> = 可用输入 <b>{{ Math.max(0, Number(effectiveWindow) - Number(output)).toLocaleString() }}</b> Token（含系统提示、源码与模板）
          </template>
        </span>
        <span class="budget-pct" :class="budgetStatusClass">{{ budgetPercent }}%</span>
      </div>
      <el-progress :percentage="Math.min(100, budgetPercent)" :status="budgetProgressStatus" :stroke-width="8" :show-text="false" />
    </div>

    <div v-if="showBudget && preview?.estimated_tokens" class="small">
      预览估算输入 {{ preview.estimated_tokens }} Token，本次最多可安全输出约 <b>{{ available }}</b> Token。
      <button v-if="available > 0 && Number(output) > available" type="button" class="btn btn-sm" style="margin-left:6px" @click="emit('apply-output', available)" data-testid="btn-apply-safe-output">
        一键设为安全上限 {{ available }}
      </button>
    </div>

    <div v-if="issue" role="alert" class="limit-alert limit-error small" data-testid="token-limit-error">
      <strong>参数超限：</strong>{{ issue }}
      <button v-if="suggestedOutput && suggestedOutput !== Number(output)" type="button" class="btn btn-sm" style="margin-left:8px" @click="emit('apply-output', suggestedOutput)" data-testid="btn-fix-output">
        一键调整 max_tokens 为 {{ suggestedOutput }}
      </button>
    </div>

    <div v-if="paramWarnings.length" class="limit-alert limit-warn small" data-testid="token-param-hints">
      <strong>防截断与填参提示：</strong>
      <ul class="hint-list">
        <li v-for="(w, i) in paramWarnings" :key="i">{{ w }}</li>
      </ul>
    </div>

    <div class="small muted"><template v-if="mode === 'api'">上限指单次请求可用的 Token，订阅剩余额度请在服务商处查看。</template>提示词字符上限单独设置。字符数和 Token 数没有固定换算关系。</div>
  </div>
</template>
<script setup>
import { computed, ref, watch, onBeforeUnmount } from 'vue'
import { api } from '../api'
import { useSavedKey } from '../utils/browserKeys'
import { aupMaxOutput } from '../utils/aupProfiles'

const props = defineProps({
  mode: String,
  savedProfile: Object, remembering: Boolean,
  endpoint: { type: String, default: '' },
  model: { type: String, default: '' },
  protocol: String, auth: String, envName: String, temporaryKey: String, contextId: String,
  output: [Number, String],
  chars: [Number, String],
  preview: Object,
  disableThinking: { type: Boolean, default: undefined },
  temperature: { type: [Number, String], default: undefined },
  sessionContextLimit: { type: [Number, String], default: null },
  sessionDevice: { type: String, default: '' },
  aupRef: String,
  aupSource: String,
})
const emit = defineEmits(['apply-output', 'consumed', 'choose-model'])
const windowSize = defineModel('windowSize')
const limits = ref(null)
const busy = ref(false)
const querying = ref(false)
const queryHint = computed(() => {
  const host = limits.value?.provider || ''
  if (limits.value?.query === 'public') return '匿名查询 ' + host + '，不发送密钥'
  if (props.temporaryKey) return '向 ' + host + (props.remembering ? ' 发送输入的密钥' : ' 发送临时密钥，查询后清空')
  if (props.envName) return '使用 ' + props.envName + ' 向 ' + host + ' 认证'
  if (props.savedProfile) return '使用已保存密钥向 ' + host + ' 认证'
  return '匿名查询 ' + host
})
function focusContext() {
  const input = document.getElementById(props.contextId)
  input?.focus()
  input?.select()
}
const message = ref('')
let revision = 0
let timer
// The limit belongs to this model even when the user initiated the lookup.
// A typed value or a newly applied profile owns its own context setting.
let derivedWindow = null
let windowRevision = 0
function forgetWindowSource() {
  windowRevision++
  derivedWindow = null
}
function windowForNextModel() {
  return windowSize.value === derivedWindow ? null : windowSize.value
}
function useModelLimit() {
  const ctx = effectiveContextLimit.value
  if (!ctx) return
  derivedWindow = ctx
  windowSize.value = derivedWindow
}
watch(windowSize, value => {
  if (value !== derivedWindow) forgetWindowSource()
}, { flush: 'sync' })
// Never probe a local service while editing or restoring a profile.
watch(() => [props.mode, props.endpoint, props.model, props.protocol, props.aupRef], () => {
  revision++
  clearTimeout(timer)
  if (derivedWindow != null && windowSize.value === derivedWindow) windowSize.value = null
  forgetWindowSource()
  busy.value = false
  querying.value = false
  limits.value = null
  message.value = ''
  if (props.mode === 'aup') return
  if (!props.endpoint?.trim() || !props.model?.trim()) return
  if (props.mode === 'api') {
    busy.value = true
    timer = setTimeout(read, 300)
  }
}, { immediate: true, flush: 'sync' })
onBeforeUnmount(() => { revision++; clearTimeout(timer) })

const aupPropLimit = computed(() => {
  const v = Number(props.sessionContextLimit)
  return props.mode === 'aup' && Number.isSafeInteger(v) && v > 0 ? v : null
})
const effectiveContextLimit = computed(() => limits.value?.context_limit || aupPropLimit.value || null)
const effectiveOutputLimit = computed(() => {
  if (limits.value?.output_limit) return limits.value.output_limit
  if (props.mode === 'aup') return aupPropLimit.value ? Math.min(Math.max(1, aupPropLimit.value - 1), aupMaxOutput) : aupMaxOutput
  return null
})
const effectiveSource = computed(() => {
  if (limits.value?.source) return limits.value.source
  if (props.aupSource) return props.aupSource
  if (aupPropLimit.value) {
    return 'AUP 云端已加载模型 config.json 实测' + (props.sessionDevice ? `（${props.sessionDevice}）` : '')
  }
  return ''
})
const effectiveWindow = computed(() => {
  const typed = Number(windowSize.value)
  if (windowSize.value != null && windowSize.value !== '') return Number.isSafeInteger(typed) && typed >= 2 ? typed : null
  return effectiveContextLimit.value
})
// A local model's advertised maximum can reject impossible requests, but does not
// tell us how much context Ollama will allocate when the user leaves it blank.
const showBudget = computed(() => props.mode === 'local' ? Boolean(windowSize.value || limits.value?.context_limit) : Boolean(effectiveWindow.value))
const available = computed(() => {
  if (!effectiveWindow.value) return 0
  return Math.max(0, Math.min(effectiveOutputLimit.value ?? Infinity,
    effectiveWindow.value - (props.preview?.estimated_tokens || 1)))
})
const budgetPercent = computed(() => {
  if (!effectiveWindow.value || !Number(props.output)) return 0
  const used = (Number(props.preview?.estimated_tokens) || 0) + Number(props.output)
  return Math.round((used / effectiveWindow.value) * 100)
})
const budgetProgressStatus = computed(() => {
  if (issue.value || budgetPercent.value > 95) return 'exception'
  if (budgetPercent.value >= 75) return 'warning'
  return 'success'
})
const budgetStatusClass = computed(() => {
  if (issue.value || budgetPercent.value > 95) return 'pct-danger'
  if (budgetPercent.value >= 75) return 'pct-warn'
  return 'pct-ok'
})
const suggestedOutput = computed(() => {
  if (!issue.value) return null
  if (effectiveWindow.value && props.preview?.estimated_tokens && Number(props.output) > available.value) {
    return available.value || null
  }
  const capped = Math.min(Number(props.output), effectiveOutputLimit.value ?? Infinity)
  if (effectiveWindow.value && capped >= effectiveWindow.value) {
    return Math.floor(effectiveWindow.value / 2) || null
  }
  return capped < Number(props.output) ? capped : null
})
const issue = computed(() => {
  if (!Number.isSafeInteger(props.output) || props.output < 1) return '最大输出须为正整数。'
  if (!Number.isSafeInteger(props.chars) || props.chars < 1) return '提示词字符上限须为正整数。'
  if (windowSize.value != null && windowSize.value !== '' && (!Number.isSafeInteger(windowSize.value) || windowSize.value < 2))
    return '上下文须为至少 2 Token 的整数。'
  if (effectiveContextLimit.value && windowSize.value > effectiveContextLimit.value)
    return '总上下文超过模型上限 ' + effectiveContextLimit.value + ' Token。'
  if (effectiveOutputLimit.value && props.output > effectiveOutputLimit.value)
    return (props.mode==='aup' ? '最大输出超过工作台单次输出上限 ' : '最大输出超过模型输出上限 ') + effectiveOutputLimit.value + ' Token。'
  if (effectiveWindow.value && props.output >= effectiveWindow.value) return '请给输入留出空间（max_tokens 必须小于总上下文）。'
  if (props.preview?.chars > props.chars) return '实际提示词超过字符上限。'
  if (props.preview?.estimated_tokens && effectiveWindow.value && props.output > available.value)
    return '预览输入和最大输出超过上下文，请缩短提示词或将输出调至 ' + available.value + ' Token 以内。'
  return ''
})
const paramWarnings = computed(() => {
  const list = []
  const out = Number(props.output)
  if (Number.isFinite(out) && out > 0 && out < 1024) {
    list.push(`当前最大输出仅 ${out} Token，生成多条测试函数时容易中途截断，建议调至 1024–4096 Token。`)
  }
  if (props.mode !== 'aup' && props.disableThinking === false && Number.isFinite(out) && out > 0 && out <= 2048) {
    list.push(`未开启「请求关闭思考」且 max_tokens=${out}≤2048：推理/思考模型的思考链可能耗尽大部分输出额度导致代码截断；建议勾选「请求关闭思考」或将 max_tokens 调至 ≥4096。`)
  }
  const t = Number(props.temperature)
  if (props.temperature !== undefined && props.temperature !== '' && Number.isFinite(t) && t >= 0.6) {
    list.push(`当前采样温度 temperature=${t} 偏高：小参数模型（≤7B）在较高温度下易出现预期断言幻觉；基线测试建议 0.0–0.2，实践三单变量对比时再调高。`)
  }
  if (!issue.value && effectiveWindow.value && Number.isFinite(out) && out > 0 && !props.preview?.estimated_tokens && (out / effectiveWindow.value) > 0.75) {
    list.push(`最大输出已占总上下文的 ${Math.round((out / effectiveWindow.value) * 100)}%，留给系统提示与源码的空间偏紧，建议先点「生成提示词预览」核对输入 Token。`)
  }
  return list
})
// A save must still refer to this exact lookup after asynchronous validation.
function checkedRevision(form) {
  if (busy.value || issue.value || props.mode !== form.model_mode) return null
  if (props.mode === 'aup') return revision
  if (props.endpoint !== form.endpoint || props.model !== form.model) return null
  return revision
}
defineExpose({ issue, busy, checkedRevision, forgetWindowSource, windowForNextModel })
async function read(explicit = false, live = false) {
  clearTimeout(timer)
  const id = ++revision
  const initialWindow = windowSize.value
  const initialRevision = windowRevision
  const autoFilled = derivedWindow != null && initialWindow === derivedWindow
  const body = { model_mode: props.mode, endpoint: props.endpoint, model: props.model }
  if (props.mode === 'api') {
    body.api_protocol = props.protocol || 'chat-completions'
    body.query_provider = live
    body.local_only = explicit && !live
    if (live && limits.value?.query !== 'public') {
      body.api_auth = props.auth || 'bearer'
      body.api_key_env = props.envName || ''
      body.api_key = props.temporaryKey || ''
      if (body.api_key) emit('consumed')
    }
  }
  busy.value = true
  querying.value = live
  message.value = ''
  try {
    if (props.savedProfile && body.query_provider && body.api_auth) {
      await useSavedKey(props.savedProfile, body)
      if (id !== revision) return
    }
    const result = await api.modelLimits(body)
    if (id !== revision) return
    limits.value = result
    message.value = result.message || ''
    if (!result?.context_limit) {
      if (props.mode === 'api') {
        if (autoFilled && initialRevision === windowRevision) windowSize.value = null
        message.value += result.suggestions?.length ? '未匹配完整的模型 ID。' : '本地暂无匹配资料，可手动填写总上下文。'
      } else message.value = (result?.error || '暂无可核实的上限。') + (props.mode === 'aup' ? '' : ' 请按模型资料核对手填总上下文参数。')
    } else if (props.mode === 'api' && initialRevision === windowRevision && windowSize.value === initialWindow &&
               (autoFilled || initialWindow == null || (explicit && initialWindow === ''))) {
      useModelLimit()
    }
  } catch (e) {
    if (id === revision) message.value = e.message + ' 暂无法核实上限，请按模型资料核对手填参数。'
  } finally {
    if (id === revision) busy.value = querying.value = false
  }
}
</script>
<style scoped>
.limits { display:grid; min-width:0; overflow-wrap:anywhere; gap:8px; padding:12px 14px; background:#f8fafc; border:1px solid var(--el-border-color,#e2e8f0); border-radius:10px }
.limits-header .btn-row { flex-wrap:wrap }
.limits-header { display:grid; gap:6px }
.limits-badges { display:flex; flex-wrap:wrap; align-items:center; gap:8px }
.budget-meter { display:grid; gap:5px; padding:8px 10px; background:#fff; border:1px solid #e2e8f0; border-radius:8px }
.budget-meter-head { display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap }
.budget-pct { font-weight:700; font-variant-numeric:tabular-nums }
.pct-ok { color:#047857 }
.pct-warn { color:#b45309 }
.pct-danger { color:#b91c1c }
.limit-alert { padding:8px 11px; border-radius:8px; line-height:1.55 }
.limit-error { background:#fef2f2; border:1px solid #fecaca; color:#b91c1c }
.limit-warn { background:#fffbeb; border:1px solid #fde68a; color:#92400e }
.hint-list { margin:4px 0 0 18px; padding:0 }
</style>
