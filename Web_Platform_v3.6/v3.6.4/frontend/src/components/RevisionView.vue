<template>
  <div class="practice-page page-2">
    <header class="practice-heading">
      <div><h1>改进测试</h1><p>选一次已经跑过的实验，让模型修正失败的测试，或补测遗漏的场景。</p></div>
      <PracticeArt :step="2" />
    </header>
    <div class="step-strip experiment-nav three-steps" role="navigation" aria-label="改进测试步骤">
      <button class="step-chip" type="button" @click="jump('source')"><span class="step-num">1</span><span>选择来源</span>
        <span class="step-state">{{ runNumber(selectedExperiment?.organization?.number) || (selected?'已选择':'待选择') }}</span></button>
      <button class="step-chip" type="button" @click="jump('goal')"><span class="step-num">2</span><span>改进目标</span>
        <span class="step-state">{{ feedback?.repair_mode?'先修复':feedback?'补写测试':'' }}</span></button>
      <button class="step-chip" type="button" @click="jump('submit')"><span class="step-num">3</span><span>预检与提交</span>
        <span class="step-state">{{ quote?.ok?'预检通过':'待预检' }}</span></button>
    </div>
    <div class="card exp-section" tabindex="-1" ref="sourceArea" data-jump="source">
      <div class="card-header">
        <h3 class="card-title">选择要改进的实验</h3>
        <button class="btn btn-sm" :disabled="!selected || submitting || checking || paging" @click="loadFeedback">重新读取结果</button>
      </div>
      <div class="form-grid">
        <div class="field" style="grid-column: span 2">
          <label>从哪次实验开始改进</label>
          <select class="select" aria-label="源实验" v-model="selected" @change="loadFeedback">
            <option value="">请选择已执行实验…</option>
            <option v-for="e in executedExperiments" :key="e.name" :value="e.name">
              {{ pickerLabel(e) }}{{ e.failure_stage ? ' · 失败' : '' }}
            </option>
          </select>
          <span class="field-hint">沿用上次的模型和接口。生成参数可在「预检与提交」中调整。</span>
          <span v-if="selectedExperiment?.model_mode === 'api'" class="field-hint" data-testid="revision-format-policy">
            {{ selectedExperiment.retry_invalid_reply === false
              ? '继承源实验的设置。遇到回复格式错误时，不额外请求模型修正。'
              : '沿用源实验的回复格式处理方式。遇到格式错误时，可能额外请求模型修正一次并产生费用。' }}
          </span>
        </div>
        <div v-if="feedback" class="scan-summary" style="grid-column:1/-1;margin-top:0">
          <div v-if="feedback.read_only_reason" role="alert" class="alert alert-warning"
            data-testid="revision-read-only">{{ feedback.read_only_reason }}</div>
          <p v-else-if="pageIssue" class="alert alert-warning" role="alert">{{ pageIssue }}</p>
          <details :key="feedback.experiment + '/' + feedback.attempt" class="plan" data-testid="feedback-evidence">
            <summary><strong>{{ paging ? '正在读取测试结果…' : pageIssue ? '请先调整本轮要补测的内容' : feedbackPlan(feedback, form) }}</strong>
              <span class="fold-action"><span class="when-closed">查看要改的内容</span><span class="when-open">收起</span></span>
            </summary>
            <p v-if="feedback.repair_mode">模型会看到报错，只能修改出现失败的测试文件。这次不会补测新场景。</p>
            <p v-else-if="!feedback.read_only_reason">把下面选中的内容交给模型补写测试。变异测试会故意改几处代码，看看测试能否发现变化。</p>
            <div class="kv-grid">
              <div class="kv-item"><span class="muted">参考实验</span><strong :title="feedback.experiment + ' / ' + feedback.attempt">{{ runNumber(selectedExperiment?.organization?.number) || '所选实验' }} · {{ feedbackRound }}</strong></div>
              <div class="kv-item"><span class="muted">未覆盖的行或分支</span><strong class="num">{{ feedback.coverage_available ? feedback.coverage_gap_count : '缺少覆盖明细' }}</strong></div>
              <div class="kv-item" data-testid="feedback-mutation">
                <span class="muted">{{ feedback.mutation_available ? '报告中的变异缺口' : '变异测试' }}</span>
                <strong>{{ feedbackMutationText(feedback, selectedExperiment) }}</strong>
              </div>
              <div v-if="feedback.mutation_report" class="kv-item"><span class="muted">已覆盖，未检出</span><strong class="num">{{ feedback.mutation_report.survived }}</strong></div>
              <div v-if="feedback.mutation_report" class="kv-item"><span class="muted">未覆盖的变异</span><strong class="num">{{ feedback.mutation_report.no_coverage }}</strong></div>
            </div>
            <template v-if="!feedback.repair_mode && !feedback.read_only_reason && !pageIssue">
              <p class="muted small">每类最多展示 120 条。优先选择已覆盖却未检出的变异。换批次后请重新预检。</p>
              <EvidenceBatch kind="coverage" :feedback="feedback" :limit="form.evidence_page_size"
                :busy="paging || checking || submitting" @move="moveEvidence($event, feedback.mutation_start)" />
              <EvidenceBatch kind="mutation" :feedback="feedback" :limit="form.mutation_page_size"
                :busy="paging || checking || submitting" @move="moveEvidence(feedback.coverage_start, $event)" />
            </template>
            <div v-if="feedback.scores_by_tool && Object.keys(feedback.scores_by_tool).length" class="tool-status" style="margin-top:10px">
              <div v-for="(item, tool) in feedback.scores_by_tool" :key="tool" class="small">
                <strong>{{ tool }} · 变异率 {{ mutationReadout(item).value }}</strong>
                <div class="muted">{{ mutationReadout(item).note }}</div>
              </div>
            </div>
          </details>
          <div v-if="!feedback.read_only_reason && !feedback.repair_mode && !feedback.coverage_gap_count && !feedback.mutation_gap_count"
            class="alert alert-warning" style="margin-top:10px">
            <template v-if="feedback.mutation_report?.total">这次没有可定位的变异明细。请让变异工具输出逐项结果，并检查这些文件是否在测试范围内。</template>
            <template v-else>没有可直接补测的明细。请先查看上次的覆盖率和变异报告。</template>
          </div>
          <div v-if="(feedback.warnings || []).length" class="alert alert-warning" style="margin-top:10px">
            <ul class="plain-list"><li v-for="(w, i) in feedback.warnings" :key="i">{{ w }}</li></ul>
          </div>
        </div>
      </div>
    </div>
    <div class="card exp-section" tabindex="-1" ref="goalArea" data-jump="goal">
      <div class="card-header"><h3 class="card-title">改进目标与范围</h3></div>
      <div class="form-grid">
        <ExperimentFields v-if="selectedExperiment?.organization && env.server_mode === false" :key="selected"
                          ref="identityFields" v-model="identity" :groups="groupOptions" style="grid-column:1 / -1" />
        <div class="field">
          <label>改进标签（可选）</label>
          <input class="input" v-model="form.revision_variant" placeholder="例如 P2-Rev1" />
        </div>
        <div class="field">
          <label>希望模型怎么改</label>
          <input class="input" v-model="form.revision_goal" placeholder="例如，补测人数为零和超出容量的情况" />
        </div>
        <div v-if="!selectedIsAup" class="field">
          <label>临时密钥（可选）</label>
          <input class="input" type="password" v-model="form.api_key" autocomplete="off" />
          <span class="field-hint">仅本次使用，优先于环境变量，不保存。预检只在工作台后端检查配置，不验证密钥是否有效。</span>
        </div>
        <div class="field">
          <label>缺陷注入条数（留空继承源实验）</label>
          <input class="input" type="number" v-model="form.defect_limit" placeholder="继承源实验配置" />
        </div>
        <div class="field">
          <label for="rev-mut-size">每批补测的变异数</label>
          <input id="rev-mut-size" class="input" type="number" min="0" step="1" v-model="form.mutation_page_size"
            :disabled="paging || submitting || feedback?.repair_mode" placeholder="留空选全部，0 跳过本类" />
        </div>
        <div class="field">
          <label for="rev-cov-size">每批补测的覆盖缺口数</label>
          <input id="rev-cov-size" class="input" type="number" min="0" step="1" v-model="form.evidence_page_size"
            :disabled="paging || submitting || feedback?.repair_mode" placeholder="留空选全部，0 跳过本类" />
        </div>
        <div class="field">
          <label>执行方式</label>
          <label class="checkbox-row">
            <input type="checkbox" v-model="form.draft_only" />
            <span>只生成草稿，确认后再运行</span>
          </label>
          <div class="field-hint">发现旧测试遗漏或检查条件可疑时，会先保留草稿。</div>
        </div>
      </div>

    </div>
    <div class="card exp-section" tabindex="-1" ref="submitArea" data-jump="submit">
      <div class="card-header"><h3 class="card-title">预检与提交</h3></div>
      <div v-if="selected && feedback" class="alert alert-info small" style="margin-top:12px" data-testid="revision-token-summary">
        <strong>本轮 Token 预算与防截断核对：</strong>
        总上下文 <b>{{ effectiveRevWindow ? Number(effectiveRevWindow).toLocaleString() + ' Token' : '沿用父实验/模型默认' }}</b>
        · 最大输出 <b>{{ effectiveRevMaxTokens ? Number(effectiveRevMaxTokens).toLocaleString() + ' Token' : '沿用父实验' }}</b>
        <template v-if="revEstimatedInput"> · 本轮反馈提示词约 <b>{{ revEstimatedInput.toLocaleString() }}</b> Token</template>
        <div data-testid="revision-chars" style="margin-top:5px">
          提示词字符上限 <b>{{ effectiveChars ? effectiveChars.toLocaleString('zh-CN') + ' 字符' : '沿用源实验' }}</b>
          · {{ form.max_prompt_chars !== '' ? '本轮手动设置' : charDefault.source }}
        </div>
        <div v-if="canTune" data-testid="revision-generation" style="margin-top:5px">
          采样温度 <b>{{ effectiveTemp ?? '继承' }}</b> · {{ effectiveStream ? '流式响应' : '非流式响应' }}
          · {{ charDefault.source }}
          <span v-if="hasManual"> · 本轮手动设置优先</span>
        </div>
        <div v-if="(canTune || selectedIsAttendedAup) && quote?.budget" class="field-hint" data-testid="revision-check">
          {{ quote.ok ? '预检通过' : '预检未通过' }} · 实际 {{ quote.budget.chars.toLocaleString() }} 字符 · 预计输入 {{ quote.budget.estimated_tokens.toLocaleString() }} Token
          <span v-if="quote.evidence_selection && !quote.evidence_selection.repair_mode">
            · 本轮覆盖缺口 {{ quote.evidence_selection.coverage_count }} 条 · 变异缺口 {{ quote.evidence_selection.mutation_count }} 条
          </span>
        </div>
        <div v-if="revTokenWarning" style="color:#b45309;margin-top:4px">⚠ {{ revTokenWarning }}</div>
      </div>
      <details style="margin-top:10px" v-if="selected" data-testid="revision-budget">
        <summary>本轮模型预算与生成参数</summary>
        <div class="form-grid" style="margin-top:8px">
          <label>总上下文（Token）<input class="input" type="number" min="2" :placeholder="String(defaults.context_window ?? '继承')" v-model.number="form.context_window" /></label>
          <label>最大输出（Token）<input class="input" type="number" min="1" :placeholder="String(defaults.max_tokens ?? '继承')" v-model.number="form.max_tokens" /></label>
          <label>提示词字符上限<input id="revision-chars" class="input" type="number" min="1"
            :placeholder="String(charDefault.limit || '继承')" v-model.number="form.max_prompt_chars" />
            <span class="field-hint">清空后恢复默认值，仅本轮生效。</span></label>
          <label v-if="canTune">采样温度（0–2）<input id="revision-temp" class="input" type="number" min="0" max="2" step="0.1"
            :placeholder="String(defaults.temperature ?? '继承')" v-model.number="form.temperature" /></label>
          <label v-if="canTune">响应方式
            <select id="revision-stream" class="select" v-model="form.stream">
              <option value="">默认 · {{ defaults.stream ? '流式响应' : '非流式响应' }}</option>
              <option :value="false">非流式响应</option>
              <option :value="true" :disabled="!!streamBlock">流式响应</option>
            </select><span v-if="streamBlock" class="field-hint">{{ streamBlock }}</span>
          </label>
          <button type="button" class="btn btn-sm" v-if="hasManual" @click="resetGeneration">恢复默认参数</button>
        </div>
      </details>
      <section v-if="selectedIsAttendedAup" class="alert" :class="sessionIssue ? 'alert-warning' : 'alert-success'" style="margin-top:14px" data-aup="revision-attended-cloud">
        <div class="inline-row" style="justify-content:space-between;flex-wrap:wrap">
          <strong>来源实验的 AUP 云端模型 · {{ selectedExperiment?.model }}</strong>
          <button class="btn btn-sm" type="button" @click="refreshAttendedSession">刷新云端会话</button>
        </div>
        <p v-if="!sessionIssue" class="small" style="margin-top:6px">
          云端模型已就绪 · {{ attendedSession.device }} · 当前剩余显存 {{ formatBytes(attendedSession.vram_free) }} · 已加载 {{ attendedSession.load_count || 1 }} 次。请预检本轮配置。
        </p>
        <p v-else class="small" style="margin-top:6px;color:#9f1239">
          {{ sessionIssue }}请先在「模型管理 → AUP 云端」加载同一版本和精度后再刷新。
        </p>
      </section>
      <section v-else-if="selectedIsAup" class="alert alert-info" style="margin-top:14px" data-aup="revision-cloud">
        <strong>本轮使用 {{ selectedExperiment?.model }} · AUP 云端</strong>
        <p class="small">仅发送改进所需的源码、上轮测试和反馈。生成草稿也需推理。本轮独立计费，完成后自动关机，不会自动开始下一轮。</p>
        <div class="inline-row">
          <label>运行分钟 <input class="input" style="width:80px" type="number" min="1" max="240" placeholder="继承" v-model.number="form.aup_runtime_minutes" /></label>
          <label>积分上限 <input class="input" style="width:80px" type="number" min="1" step="1" placeholder="继承" v-model.number="form.aup_max_credits" /></label>
          <button class="btn" :disabled="!previewReady || checking || submitting" @click="checkCloud" data-testid="revision-preflight">{{ checking ? '预检中…' : '预检本轮费用' }}</button>
        </div>
        <CloudBudgetSummary :report="quote" />
        <div v-if="canConfirm" style="margin-top:10px">
          <div>{{ quote.mock ? '本地模拟' : '真实云端' }} · {{ quote.model }} · {{ quote.runtime_minutes }} 分钟 · 预计 {{ quote.estimated_cost ?? '未知' }} 积分 · 上限 {{ quote.max_credits }} 积分</div>
          <label class="checkbox-row"><input type="checkbox" v-model="confirmed" data-testid="revision-confirm" />我已确认本轮费用和云端启动风险</label>
        </div>
      </section>
      <div v-if="workspaceIssue" role="alert" class="alert alert-warning">{{ workspaceIssue }}</div>
      <div v-if="generationError" role="alert" class="alert alert-warning">{{ generationError }}</div>
      <div v-if="errors.length" class="alert alert-danger" style="margin-top:12px">
        <strong>无法提交：</strong>
        <ul class="plain-list"><li v-for="(e, i) in errors" :key="i">{{ e }}</li></ul>
      </div>
      <div class="btn-row" style="margin-top:12px">
        <span v-if="!selectedIsAup" class="field-hint">提交即确认推理并发送相关源码和反馈。生成草稿也需推理，本机服务可能加载模型、转发或计费。</span>
        <button v-if="canTune || selectedIsAttendedAup" class="btn" data-testid="revision-preflight" :disabled="!previewReady || !!generationError || !!sessionIssue || submitting || checking" @click="checkRevision">{{ checking ? '预检中…' : '预检改进配置' }}</button>
        <button class="btn btn-primary" :disabled="!previewReady || !!generationError || submitting || checking || !!sessionIssue || (selectedIsLegacyAup && !(canConfirm && confirmed))" @click="submit">
          {{ submitting ? '提交中…' : (form.draft_only ? '生成草稿' : '生成并运行测试') }}
        </button>
      </div>
    </div>

    <details class="card how">
      <summary>上一次的结果会被改掉吗？</summary>
      <p>不会。每次改进都会单独保存，你可以随时回到原来的实验。模型回复、生成的测试、你的修改和实际运行的文件也分别保存。</p>
    </details>
  </div>
</template>

<script setup>
const sourceArea=ref(null),goalArea=ref(null),submitArea=ref(null)
function jump(key) {
  const area={source:sourceArea,goal:goalArea,submit:submitArea}[key]?.value
  area?.focus({preventScroll:true})
  area?.scrollIntoView({block:'start'})
}
function readableError(message) {
  return typeof message === 'string' ? message.replace(/刷新反馈预览/g,'点「重新读取结果」') : message
}
import ExperimentFields from './ExperimentFields.vue'
import { groupName, groupNames, runNumber, pickerLabel, preferGroup, useGroupContext } from '../utils/experimentLabels'
import PracticeArt from './PracticeArt.vue'
import EvidenceBatch from './EvidenceBatch.vue'
import { computed, onDeactivated, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { onPageActive } from '../utils/onPageActive'
import { api } from '../api'
import { workspaceAccessIssue } from '../utils/workspace'
import { feedbackPlan, promptChars } from '../utils/roundReview'
import { feedbackMutationText, mutationReadout } from '../utils/mutation'
import { inheritedSessionIssue } from '../utils/aupProfiles'
import { allPresetProfiles, streamDisabledReason } from '../utils/modelProfiles'
import { chosen } from '../selection'
import CloudBudgetSummary from './CloudBudgetSummary.vue'

const props = defineProps({
  env: { type: Object, default: () => ({}) },
  runsDir: { type: String, default: '' },
  experiments: { type: Array, default: () => [] },
  preselectExp: { type: String, default: '' },
})
const emit = defineEmits(['job-started', 'toast'])

const selected = ref(props.preselectExp || '')
const feedback = ref(null)
const paging = ref(false)
const workspaceIssue = computed(() => workspaceAccessIssue(props.env, props.runsDir))
const previewReady = computed(() => !workspaceIssue.value && !paging.value && !pageIssue.value && feedback.value?.experiment === selected.value &&
  !feedback.value?.read_only_reason && !!feedback.value?.attempt && !!feedback.value?.preview_sha256 &&
  (feedback.value.repair_mode || feedback.value.coverage_gap_count > 0 || feedback.value.mutation_gap_count > 0))
const errors = ref([])
const submitting = ref(false)
const form = reactive({
  temperature: '', stream: '',
  context_window: '', max_tokens: '', max_prompt_chars: '', aup_runtime_minutes: '', aup_max_credits: '',
  revision_variant: '', revision_goal: '', draft_only: false, mutation_page_size: '',
  evidence_page_size: '', defect_limit: '', defect_seed: '', api_timeout: '', api_key: '',
})

const pageIssue = computed(() => {
  const fb = feedback.value
  if (!fb || fb.repair_mode || fb.read_only_reason) return ''
  const { evidence_page_size: cov, mutation_page_size: mut } = form
  if ([cov, mut].some(n => n !== '' && (!Number.isSafeInteger(n) || n < 0))) return '每批条数请填非负整数，留空表示全部。'
  if ((cov === 0 || !fb.coverage_gap_count) && (mut === 0 || !fb.mutation_gap_count)) {
    return fb.coverage_gap_count || fb.mutation_gap_count ? '本轮未选取证据。请至少保留一类有缺口的证据。' : ''
  }
  return ''
})
const preferredGroup = useGroupContext()
const identity = ref({title:'', group:''})
const identityFields = ref(null)
const groupOptions = computed(() => groupNames(props.experiments))
const executedExperiments = computed(() => preferGroup(props.experiments.filter(e => e.attempt), preferredGroup.value))
const effectiveRevWindow = computed(() => {
  if (form.context_window !== '' && Number(form.context_window) > 0) return Number(form.context_window)
  if (defaults.value.context_window) return defaults.value.context_window
  if (feedback.value?.context_window) return Number(feedback.value.context_window)
  if (selectedIsAttendedAup.value && !sessionIssue.value && attendedSession.value?.context_limit) return Number(attendedSession.value.context_limit)
  return Number(feedback.value?.context_window || selectedExperiment.value?.context_window || 0) || null
})
const effectiveRevMaxTokens = computed(() => {
  if (form.max_tokens !== '' && Number(form.max_tokens) > 0) return Number(form.max_tokens)
  if (defaults.value.max_tokens) return defaults.value.max_tokens
  return Number(feedback.value?.max_tokens || selectedExperiment.value?.max_tokens || 0) || null
})
const revEstimatedInput = computed(() => {
  const n = Number(quote.value?.budget?.estimated_tokens || feedback.value?.estimated_tokens || feedback.value?.prompt_tokens || 0)
  if (n > 0) return n
  const chars = Number(feedback.value?.prompt_chars ?? promptChars(feedback.value?.prompt))
  return chars > 0 ? Math.ceil(chars / 3) : 0
})
const revTokenWarning = computed(() => {
  const win = effectiveRevWindow.value
  const out = effectiveRevMaxTokens.value
  const inp = revEstimatedInput.value
  if (win && out && out >= win) return `最大输出（${out}）不能大于等于总上下文（${win}），请调小 max_tokens 或调大总上下文。`
  if (win && out && inp && (inp + out > win)) return `本轮反馈提示词（约 ${inp}）+ 最大输出（${out}）超出总上下文（${win}），建议将 max_tokens 调至 ${Math.max(256, win - inp)} 以内或精简证据页大小。`
  if (out && out < 1024) return `最大输出仅 ${out} Token，修复整份测试文件容易被截断，建议 ≥1024 Token。`
  return ''
})
const feedbackRound = computed(() => {
  const n=/^run-(\d+)-/.exec(feedback.value?.attempt)
  return n ? '第 '+Number(n[1])+' 次运行' : '已执行记录'
})
const selectedExperiment = computed(() => props.experiments.find(e => e.name === selected.value))
watch(() => selectedExperiment.value?.name, name => {
  if (!name) return
  identity.value = {title:'', group:groupName(selectedExperiment.value)}
  preferredGroup.value = identity.value.group
}, {immediate:true, flush:'sync'})
const budgets = ref([])
const activeProfile = ref('')
function protocol(p) {
  if (p.model_mode === 'local') return p.local_protocol || (p.ollama_json ? 'ollama' : 'chat-completions')
  return p.mapped || p.api_mapping ? 'mapped-json' : p.api_protocol || 'chat-completions'
}
function refreshBudgets() {
  activeProfile.value = chosen()
  budgets.value = allPresetProfiles(props.env).map(p => ({
    id: p.id, label: p.label, mode: p.model_mode, endpoint: String(p.endpoint || '').trim(), model: String(p.model || '').trim(),
    protocol: protocol(p), max_prompt_chars: p.max_prompt_chars, max_tokens: p.max_tokens,
    context_window: p.context_window, temperature: p.temperature, noTemperature: p.capabilities?.supports_temperature === false,
    streamBlock: streamDisabledReason(p),
  })).filter(p => p.endpoint && p.model)
}
watch(() => props.env, refreshBudgets, { immediate: true })
const charDefault = computed(() => {
  const source = feedback.value?.prompt_source
  const inherited = { limit: Number(source?.max_prompt_chars) || null, source: '继承源实验' }
  if (!source || !['api', 'local'].includes(source.model_mode)) return inherited
  const matches = budgets.value.filter(p => p.mode === source.model_mode &&
    p.model === source.model?.trim() && p.endpoint === source.endpoint?.trim() && p.protocol === protocol(source))
  const match = matches.find(p => p.id === activeProfile.value) || (matches.length === 1 && matches[0])
  if (match) return { limit: match.max_prompt_chars ?? inherited.limit, source: '跟随模型管理 · ' + match.label,
    synced: match.max_prompt_chars != null, profile: match }
  return { ...inherited, source: matches.length ? '多个档案匹配，沿用源实验' : '未匹配模型档案，沿用源实验' }
})
const effectiveChars = computed(() => form.max_prompt_chars === '' ? charDefault.value.limit : Number(form.max_prompt_chars))
const canTune = computed(() => feedback.value?.revision_parameters === true &&
  ['api','local'].includes(feedback.value.prompt_source?.model_mode))
const streamBlock = computed(() => {
  const src = feedback.value?.prompt_source
  return src ? streamDisabledReason({ ...src, api_mapping: src.mapped, local_protocol: protocol(src) }) || charDefault.value.profile?.streamBlock : ''
})
const defaults = computed(() => {
  if (!canTune.value) return {}
  const p = charDefault.value.profile
  const f = feedback.value
  return { max_tokens: p?.max_tokens ?? f.max_tokens, context_window: p?.context_window ?? f.context_window,
    temperature: p?.temperature ?? f.prompt_source.temperature,
    stream: !streamBlock.value && (p ? true : f.prompt_source.stream ?? true) }
})
const effectiveTemp = computed(() => form.temperature === '' ? defaults.value.temperature : form.temperature)
const effectiveStream = computed(() => form.stream === '' ? defaults.value.stream : form.stream)
const generationKeys = ['max_tokens','context_window','max_prompt_chars','temperature','stream']
const hasManual = computed(() => generationKeys.some(k => form[k] !== ''))
function resetGeneration() { for (const key of generationKeys) form[key] = '' }
const generationError = computed(() => {
  if (!feedback.value || !canTune.value) return ''
  if (effectiveStream.value && streamBlock.value) return streamBlock.value + ' 请恢复默认参数。'
  if (charDefault.value.profile?.noTemperature) return '该档案声明不支持温度参数，请核实协议和模型能力。'
  if (effectiveTemp.value != null && (!Number.isFinite(effectiveTemp.value) || effectiveTemp.value < 0 || effectiveTemp.value > 2)) return '采样温度须在 0 到 2 之间。'
  for (const k of ['max_tokens','context_window','max_prompt_chars']) {
    const v = form[k] !== '' ? form[k] : charDefault.value.profile?.[k]
    if (v != null && (!Number.isSafeInteger(v) || v < 1)) return '请检查本轮预算，字符数和 Token 上限须为正整数。'
  }
  if (effectiveRevWindow.value && effectiveRevMaxTokens.value >= effectiveRevWindow.value) return '最大输出必须小于总上下文。'
  return ''
})
const selectedIsAup = computed(() => selectedExperiment.value?.model_mode === 'aup')
const selectedIsAttendedAup = computed(() => selectedIsAup.value && selectedExperiment.value?.aup_transport === 'attended_session')
const selectedIsLegacyAup = computed(() => selectedIsAup.value && !selectedIsAttendedAup.value)
const attendedSession = ref(null)
const sessionIssue = computed(() => selectedIsAttendedAup.value
  ? inheritedSessionIssue({...selectedExperiment.value, ...feedback.value?.prompt_source}, attendedSession.value) : '')
let sessionRequest = 0
async function refreshAttendedSession() {
  const id = ++sessionRequest
  attendedSession.value = null
  if (selectedIsAttendedAup.value) invalidate()
  try {
    const session = await api.aupAttendedSession()
    if (sessionRequest === id) attendedSession.value = session
  } catch { /* Keep the session unavailable until the next successful refresh. */ }
}
function formatBytes(n) {
  return typeof n === 'number' && Number.isFinite(n) ? (n / (1024 ** 3)).toFixed(2) + ' GiB' : '—'
}
const quote = ref(null)
const confirmed = ref(false)
const canConfirm = computed(() => Boolean(quote.value?.ok && quote.value?.confirm_token))
const checking = ref(false)
let revision = 0
function invalidate() {
  revision++
  quote.value = null
  confirmed.value = false
  errors.value = []
}
watch([selected, form, () => props.runsDir], invalidate, { deep: true, flush: 'sync' })
watch(selected, () => { resetGeneration(); form.api_key = ''; form.aup_runtime_minutes = ''; form.aup_max_credits = '' })
watch(() => canTune.value ? JSON.stringify([charDefault.value, defaults.value]) : '', invalidate, { flush: 'sync' })

let feedbackRequest = 0
watch(() => props.runsDir, () => {
  feedbackRequest++
  paging.value = false
  form.api_key = ''
  selected.value = ''
  feedback.value = null
}, { flush: 'sync' })

async function loadFeedback() {
  paging.value = false
  const id = ++feedbackRequest
  invalidate()
  feedback.value = null
  errors.value = []
  if (!selected.value) return
  try {
    const name = selected.value
    const result = await api.getFeedback(name, props.runsDir)
    if (id !== feedbackRequest || selected.value !== name) return
    if (result.experiment !== name) throw new Error('反馈证据与当前实验不符，请刷新。')
    // Older running workbenches omit prompt_source. Read the same attempt's
    // sanitized settings until that backend is next restarted.
    if (!result.prompt_source && result.attempt && !selectedIsAup.value) {
      try {
        const detail = await api.getRunDetail(name, props.runsDir, result.attempt)
        if (detail.name === name && detail.attempt === result.attempt && detail.run_json) {
          const p = detail.run_json
          result.prompt_source = { model_mode: p.model_mode || selectedExperiment.value?.model_mode,
            model: p.model, endpoint: p.endpoint, api_protocol: p.api_protocol, local_protocol: p.local_protocol,
            mapped: !!p.api_mapping, ollama_json: p.ollama_json, max_prompt_chars: p.max_prompt_chars }
        }
      } catch { /* Missing metadata must not block a manual budget or source inheritance. */ }
      if (id !== feedbackRequest || selected.value !== name) return
    }
    feedback.value = result
  } catch (e) {
    if (id !== feedbackRequest) return
    errors.value = [readableError(e.message)]
    emit('toast', { type: 'error', msg: readableError(e.message) })
  }
}

// Keep the previous page and manual settings until the new page is verified.
async function moveEvidence(coverage = 0, mutation = 0) {
  const old = feedback.value
  if (!old || old.repair_mode || submitting.value) return
  const id = ++feedbackRequest
  const name = selected.value
  paging.value = true
  invalidate()
  try {
    const next = await api.getFeedback(name, props.runsDir, coverage, mutation)
    if (id !== feedbackRequest || selected.value !== name) return
    if (next.experiment !== name || next.attempt !== old.attempt || next.preview_sha256 !== old.preview_sha256) {
      feedback.value = null
      throw new Error('源实验的执行记录已变化，请点「重新读取结果」，再选择批次。')
    }
    if (next.coverage_start !== coverage || next.mutation_start !== mutation) {
      throw new Error('未收到指定批次，请刷新并确认工作台版本。')
    }
    feedback.value = next
  } catch (e) {
    if (id === feedbackRequest) {
      errors.value = [readableError(e.message)]
      emit('toast', { type: 'error', msg: readableError(e.message) })
    }
  } finally {
    if (id === feedbackRequest) paging.value = false
  }
}
watch(() => form.evidence_page_size, () => {
  if (feedback.value?.coverage_start) moveEvidence(0, feedback.value.mutation_start)
})
watch(() => form.mutation_page_size, () => {
  if (feedback.value?.mutation_start) moveEvidence(feedback.value.coverage_start, 0)
})

function revisionPayload() {
  return {
      runs_dir: props.runsDir || undefined,
      source_attempt: feedback.value.attempt,
      preview_sha256: feedback.value.preview_sha256,
      revision_variant: form.revision_variant,
      revision_goal: form.revision_goal,
      draft_only: form.draft_only,
      coverage_start: feedback.value.coverage_start || 0,
      mutation_start: feedback.value.mutation_start || 0,
      mutation_page_size: feedback.value.repair_mode || form.mutation_page_size === '' ? null : Number(form.mutation_page_size),
      evidence_page_size: feedback.value.repair_mode || form.evidence_page_size === '' ? null : Number(form.evidence_page_size),
      defect_limit: form.defect_limit === '' ? null : Number(form.defect_limit),
      defect_seed: form.defect_seed === '' ? null : Number(form.defect_seed),
      context_window: form.context_window === '' ? (canTune.value ? charDefault.value.profile?.context_window ?? null : null) : Number(form.context_window),
      max_tokens: form.max_tokens === '' ? (canTune.value ? charDefault.value.profile?.max_tokens ?? null : null) : Number(form.max_tokens),
      ...(canTune.value ? {temperature: effectiveTemp.value ?? null, stream: effectiveStream.value} : {}),
      max_prompt_chars: form.max_prompt_chars === '' && !charDefault.value.synced ? null : effectiveChars.value,
      api_timeout: form.api_timeout === '' ? null : Number(form.api_timeout),
      api_key: selectedIsAup.value ? '' : form.api_key,
      aup_runtime_minutes: form.aup_runtime_minutes === '' ? null : Number(form.aup_runtime_minutes),
      aup_max_credits: form.aup_max_credits === '' ? null : Number(form.aup_max_credits),
    }
}

async function checkRevision() {
  if (!previewReady.value || checking.value || !(canTune.value || selectedIsAttendedAup.value) || generationError.value || sessionIssue.value) return
  invalidate()
  const id = revision
  checking.value = true
  try {
    const result = await api.revisePreflight(selected.value, revisionPayload())
    if (revision !== id) return
    quote.value = result
    errors.value = result.errors || []
  } catch (e) {
    if (revision === id) errors.value = e.errors?.length ? e.errors.map(readableError) : [readableError(e.message)]
  } finally { checking.value = false }
}
async function checkCloud() {
  if (!previewReady.value || checking.value || !selectedIsAup.value) return
  invalidate()
  const id = revision
  checking.value = true
  errors.value = []
  try {
    const result = await api.revisePreflight(selected.value, revisionPayload())
    if (revision !== id) return
    quote.value = result
    errors.value = result.errors || []
  } catch (e) {
    if (revision === id) errors.value = [readableError(e.message)]
  } finally { checking.value = false }
}

async function submit() {
  if (!previewReady.value || submitting.value || generationError.value || sessionIssue.value) return
  if (identityFields.value?.groupError) {
    errors.value = [identityFields.value.groupError]
    return
  }
  const payload = revisionPayload()
  if (selectedIsLegacyAup.value) {
    if (!canConfirm.value || !confirmed.value) return
    payload.aup_confirm_token = quote.value.confirm_token
    invalidate()
  }
  submitting.value = true
  errors.value = []
  try {
    if (selectedExperiment.value?.organization && props.env.server_mode === false) payload.organization = {...identity.value}
    const pending = api.reviseRun(selected.value, payload)
    form.api_key = ''
    const job = await pending
    emit('toast', { type: 'success', msg: job.deduplicated ? '已有相同实践 2 任务在运行。' : `实践 2 任务已提交：${job.title}` })
    emit('job-started', job)
  } catch (e) {
    errors.value = e.errors?.length ? e.errors.map(readableError) : [readableError(e.message)]
    emit('toast', { type: 'error', msg: readableError(e.message) })
  } finally { submitting.value = false }
}

onDeactivated(() => {
  window.removeEventListener('storage', refreshBudgets)
  form.api_key = ''
  invalidate()
})
onPageActive(() => {
  refreshBudgets()
  window.addEventListener('storage', refreshBudgets)
  refreshAttendedSession()
  if (props.preselectExp) selected.value = props.preselectExp
  if (feedback.value?.experiment === selected.value && (feedback.value.coverage_start || feedback.value.mutation_start)) {
    moveEvidence(feedback.value.coverage_start, feedback.value.mutation_start)
  } else if (selected.value) loadFeedback()
})
onBeforeUnmount(() => window.removeEventListener('storage', refreshBudgets))
</script>
<style scoped>
.plan { font-size:14px; line-height:1.65; overflow-wrap:anywhere; }
.plan summary, .how summary { cursor:pointer; color:var(--text,#172345); }
.fold-action { margin-inline-start:12px; color:var(--el-color-primary-dark-2); white-space:nowrap; font-size:13px; }
.plan[open] .when-closed,.plan:not([open]) .when-open {display:none}
.plan p,.how p{margin:8px 0 4px}
.plan .kv-grid{margin:12px 0}
.plan .kv-item {min-width:0}
.plan [data-testid=feedback-mutation] strong {white-space:normal;overflow-wrap:anywhere;line-height:1.55}
.how{font-size:14px}
</style>
