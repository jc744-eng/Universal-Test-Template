<template>
  <div class="job-layout" :class="{split:currentJob}">
    <div class="card queue">
      <div class="card-header">
        <h3 class="card-title">任务队列 <small>{{ matching.length }}</small></h3>
        <div class="inline-row">
          <select class="select" v-model="scope" style="width:160px">
            <option value="project">当前实验空间</option>
            <option value="all">全部任务</option>
          </select>
          <button class="btn btn-sm" @click="refresh">刷新</button>
          <button v-if="scope === 'all'" class="btn btn-sm" :disabled="clearing" @click="clearFinished">清理全部空间已结束任务</button>
        </div>
      </div>
      <div v-if="visibleJobs.length" class="task-filters">
        <input class="input" v-model="search" placeholder="搜索实验编号、名称或任务" aria-label="搜索任务" />
        <select class="select" v-model="stateFilter" aria-label="筛选任务状态">
          <option value="">所有状态</option>
          <option value="active">进行中</option><option value="succeeded">已完成</option>
          <option value="issue">需要查看</option><option value="cancelled">已取消</option>
        </select>
      </div>
      <div v-if="!matching.length" class="empty">{{ visibleJobs.length ? '没有符合条件的任务。' : '当前没有任务记录。' }}</div>
      <div class="table-wrap task-list" v-else>
        <table class="data-table">
          <thead><tr><th>任务</th><th>状态</th><th>阶段</th><th>创建 / 结束</th><th>操作</th></tr></thead>
          <tbody>
            <tr v-for="j in matching" :key="j.id" class="clickable" :class="{ selected: selectedId === j.id }" @click="selectJob(j.id)">
              <td class="task-name" :title="j.title+' · '+j.id"><strong>{{ jobName(j) }}</strong>
                <div class="muted small">{{ taskSubtitle(j) }}</div></td>
              <td>
                <span class="pill" :class="statusClass(j.status)">{{ statusLabel(j.status) }}</span>
                <div v-if="j.error" class="muted small failure-reason" :title="j.error">{{ j.error }}</div>
                <div v-if="j.error_kind" class="muted small">{{ kindLabel(j.error_kind) }}</div>
              </td>
              <td>
                {{ j.stage || '—' }}
                <div v-if="(j.stage_timings || []).length" class="muted small">
                  已完成 {{ j.stage_timings.length }} 个阶段 · 累计 {{ fmtSeconds(totalStageSeconds(j.stage_timings)) }}
                </div>
              </td>
              <td class="small" :title="[j.created_at,j.finished_at].filter(Boolean).join(' → ')">{{ shortTime(j.created_at) }}<div class="muted">{{ shortTime(j.finished_at) }}</div></td>
              <td @click.stop>
                <div class="btn-row">
                  <button class="btn btn-sm" @click="selectJob(j.id)">日志</button>
                  <button v-if="['queued','running','cancelling'].includes(j.status)" class="btn btn-sm btn-danger"
                    :disabled="j.status === 'cancelling' || cancelBusy === j.id" @click="cancel(j.id)">
                    {{ (j.status === 'cancelling' || cancelBusy === j.id) ? '取消请求中…' : '取消' }}
                  </button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <div v-if="currentJob" class="card task-detail">
      <div class="card-header">
        <div>
          <h3 class="card-title" :title="currentJob.title">{{ jobName(currentJob) }}</h3>
          <div class="muted small task-id">{{ taskSubtitle(currentJob) }} · {{ currentJob.id }}</div>
          <div class="muted small">
            <span class="pill" :class="statusClass(currentJob.status)">{{ statusLabel(currentJob.status) }}</span>
            <span style="margin-left:8px">阶段：{{ currentJob.stage || '—' }}</span>
            <span v-if="currentJob.error_kind" class="pill pill-danger" style="margin-left:8px">{{ kindLabel(currentJob.error_kind) }}</span>
          </div>
        </div>
        <div class="btn-row">
          <button v-if="['queued','running','cancelling'].includes(currentJob.status)" class="btn btn-sm btn-danger"
            :disabled="currentJob.status === 'cancelling' || cancelBusy === currentJob.id" @click="cancel(currentJob.id)">
            {{ (currentJob.status === 'cancelling' || cancelBusy === currentJob.id) ? '取消请求中…' : '取消任务' }}
          </button>
          <button type="button" class="btn btn-sm" @click="resetSelection()">收起日志</button>
          <button v-if="linkedExperiment && linkedDirectory" class="btn btn-sm btn-primary open-result" :title="linkedExperiment"
            @click="$emit('open-experiment', linkedExperiment, linkedDirectory, linkedAttempt)">
            {{ currentJob.result?.experiment ? '查看实验' : '查看关联实验' }} {{ linkedExperiment }}
          </button>
        </div>
      </div>
      <p v-if="linkedExperiment && !linkedDirectory" class="muted small">任务记录缺少明确的实验空间，请在实验列表中核对来源。</p>
      <div v-if="currentJob.error" class="alert" :class="currentJob.status === 'needs_attention' ? 'alert-danger' : 'alert-danger'">
        <strong>{{ attentionRequired(currentJob) ? '待人工处理 / 错误' : (currentJob.status === 'timed_out' ? '超时原因' : (currentJob.status === 'cancelled' ? '取消结果' : '失败原因')) }}：</strong>{{ currentJob.error }}
        <div v-if="currentJob.recovery_hint" class="small" style="margin-top:4px">恢复建议：{{ currentJob.recovery_hint }}</div>
          <div v-else-if="currentJob.recoverable" class="small" style="margin-top:4px">可恢复：可查看实验目录中的原始回复并离线恢复。</div>
        <div v-if="currentJob.status === 'timed_out'" class="small" style="margin-top:4px">
          任务超过设定执行时限，已发送取消信号并清理本次任务的子进程树；不会自动重新调用模型，请确认原因后重跑。
        </div>
      </div>
      <div v-if="attentionRequired(currentJob)" class="alert alert-danger" data-aup="job-attention" role="alert" style="margin-bottom:10px">
        <strong>⚠ 待人工处理（AUP 云端服务器关闭未确认）：</strong>
        {{ attentionInfo(currentJob).message || 'AUP 云端 GPU 服务器停止失败/关闭未确认，存在持续计费风险；本次任务不视为成功，请立即人工核对服务器状态并确认关机（平台不会自动重启，也不会自动重试）。' }}
        <div class="small" style="margin-top:6px">
          计费风险：{{ attentionInfo(currentJob).billing_risk ? '服务器可能仍在运行并持续产生费用，需立即核实/人工处理' : '需人工核实服务器状态' }}
          · 关机确认：{{ attentionInfo(currentJob).stop_confirmed === true ? '已确认' : '未确认' }}
          <span v-if="attentionInfo(currentJob).stop_attempts !== null && attentionInfo(currentJob).stop_attempts !== undefined"> · 停止尝试 {{ attentionInfo(currentJob).stop_attempts }} 次</span>
          <span v-if="attentionInfo(currentJob).reasons?.length"> · 原因：{{ attentionInfo(currentJob).reasons.join('；') }}</span>
        </div>
        <div v-if="attentionInfo(currentJob).last_stop_error" class="small" style="margin-top:4px">最近一次停止错误：{{ attentionInfo(currentJob).last_stop_error }}</div>
        <div class="small" style="margin-top:4px">处理建议：{{ attentionInfo(currentJob).recovery_hint || '前往“AUP 记录”执行只读恢复检查，确认服务器状态；若仍在运行请人工关机并核实积分消耗。' }}</div>
      </div>
      <div v-if="attentionCleared(currentJob)" class="alert alert-success small" data-aup="job-attention-cleared" style="margin-bottom:10px">
        关机已确认：{{ attentionInfo(currentJob).message || '重新检查后已确认服务器停止。' }}
      </div>
        <div v-if="currentJob.result?.review_required" class="alert alert-warning" data-testid="job-review-required">
          已生成草稿，尚未执行。请打开实验，核对原用例和断言后手动执行。无需再请求模型。
        </div>
        <div v-if="currentJob.aup" class="card" style="box-shadow:none;margin-bottom:10px" data-aup="job-progress">
        <div class="card-header">
          <h3 class="card-title">AUP 云端 GPU 任务进度</h3>
          <div class="inline-row">
            <span class="pill" :class="currentJob.aup.mode === 'mock' ? 'pill-warning' : 'pill-primary'">
              {{ currentJob.aup.mode === 'mock' ? '本地 Mock 模拟' : (currentJob.aup.mode === 'live' ? '真实云端 live' : (currentJob.aup.mode || '未启用')) }}
            </span>
            <span class="pill" :class="currentJob.aup.aup_state === 'COMPLETED' ? 'pill-success' : (['CANCELLED'].includes(currentJob.aup.aup_state) ? 'pill-warning' : 'pill-primary')">
              {{ currentJob.aup.aup_state || currentJob.aup.status || '准备中' }}
            </span>
          </div>
        </div>
        <div v-if="currentJob.aup.forbidden" class="muted small">{{ currentJob.aup.message }}</div>
        <template v-else>
          <div class="kv-grid">
            <div class="kv-item"><span class="muted">云端任务 ID</span><strong class="mono small">{{ currentJob.aup.aup_job_id || '未获取（尚未创建/等待云端返回）' }}</strong></div>
            <div class="kv-item"><span class="muted">当前阶段</span><strong>{{ currentJob.aup.stage || currentJob.stage || '—' }}</strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.stats"><span class="muted">完成 / 总数</span><strong class="num">{{ currentJob.aup.summary.stats.ok }} / {{ currentJob.aup.summary.stats.total }}（错误 {{ currentJob.aup.summary.stats.error ?? '未获取' }}）</strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.stats"><span class="muted">输入 / 输出 Token</span><strong class="num">{{ currentJob.aup.summary.stats.input_tokens ?? '未获取' }} / {{ currentJob.aup.summary.stats.output_tokens ?? '未获取' }}</strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.stats"><span class="muted">平均速度 / 峰值显存</span><strong class="num">{{ currentJob.aup.summary.stats.average_tokens_per_second ?? '未获取' }} tok/s / {{ currentJob.aup.summary.stats.peak_vram_allocated_gib ?? '未获取' }} GiB</strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.shutdown"><span class="muted">安全关机确认</span><strong>{{ currentJob.aup.summary.shutdown.text || '未获取' }} · 自动重启：关闭</strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.batch_mode || currentJob.aup.batch_mode"><span class="muted">批量模式 / 请求</span><strong>{{ (currentJob.aup.batch_mode || currentJob.aup.summary?.batch_mode) === 'merged' ? '合并单请求' : '按目标独立请求' }} · {{ currentJob.aup.request_count ?? currentJob.aup.summary?.request_count ?? '未获取' }} 条<span v-if="hasCanonicalJobStatus(currentJob) ? canonicalJobWarning(currentJob) : (currentJob.aup.summary?.partial_failure || currentJob.aup.partial_failure)" class="pill pill-warning" style="margin-left:6px">{{ hasCanonicalJobStatus(currentJob) ? canonicalJobWarningTitle(currentJob) : '部分失败' }}</span></strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.total_requests !== undefined || currentJob.aup.summary?.accepted_request_count !== undefined"><span class="muted">云端推理成功 / 失败（仅推理）</span><strong class="num">{{ currentJob.aup.summary.accepted_request_count ?? '未获取' }} / {{ currentJob.aup.summary.failed_request_count ?? '未获取' }}（冲突 {{ currentJob.aup.summary.conflict_count ?? '未记录' }}）</strong></div>
            <div class="kv-item" v-if="currentJob.result?.aup_status?.generation"><span class="muted">测试文件接受 / 失败 / 冲突</span><strong class="num">{{ aupCountText(currentJob.result.aup_status.generation.accepted_request_count) }} / {{ aupCountText(currentJob.result.aup_status.generation.failed_request_count) }} / {{ aupCountText(currentJob.result.aup_status.generation.conflict_count) }}</strong></div>
            <div class="kv-item" v-if="currentJob.result?.aup_status?.generation"><span class="muted">测试文件落盘 / 文件保留</span><strong class="small">{{ aupCountText(currentJob.result.aup_status.generation.materialized_file_count) }} 个 · {{ currentJob.result.aup_status.files_preserved?.text || currentJob.result.aup_status.generation.files_preserved_text }}</strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.quota"><span class="muted">余额变化（观测）</span><strong>前 {{ currentJob.aup.summary.quota.before ?? '未获取' }} → 后 {{ currentJob.aup.summary.quota.after ?? '未获取' }} · 观测扣减 {{ currentJob.aup.summary.quota.observed_debit ?? '未获取' }}</strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.quota"><span class="muted">已核实结算</span><strong>{{ currentJob.aup.summary.quota.verified_settlement || '未核实（需账单/人工确认）' }}</strong></div>
            <div class="kv-item" v-if="currentJob.aup.summary?.error?.code"><span class="muted">云端错误</span><strong class="small">{{ currentJob.aup.summary.error.code }}：{{ currentJob.aup.summary.error.message }}</strong></div>
          </div>
          <div v-if="currentJob.aup.summary?.shutdown?.stop_alert || currentJob.aup.aup_state === 'STOP_FAILED'" class="alert alert-danger small" style="margin-top:8px" data-aup="shutdown-stop-alert">
            关闭服务器失败/未确认：请立即到“AUP 记录”执行只读恢复检查并确认服务器状态，必要时人工关机；平台不会自动重启。
          </div>
          <div v-if="hasCanonicalJobStatus(currentJob) ? canonicalJobWarning(currentJob) : (currentJob.aup.summary?.partial_failure || currentJob.aup.partial_failure)" class="alert alert-warning small" style="margin-top:8px" data-aup="partial-failure">
            <template v-if="currentJob.result?.aup_status?.generation">
              <strong>{{ canonicalJobWarningTitle(currentJob) }}：</strong>请求 {{ aupCountText(currentJob.result.aup_status.generation.request_count) }} 条 · 云端推理成功 {{ aupCountText(currentJob.result.aup_status.generation.cloud_inference_ok_count) }} / 失败 {{ aupCountText(currentJob.result.aup_status.generation.cloud_inference_failed_count) }}（仅推理；未核实/缺失不冒充失败）· 测试文件接受 {{ aupCountText(currentJob.result.aup_status.generation.accepted_request_count) }} 条 / 失败 {{ aupCountText(currentJob.result.aup_status.generation.failed_request_count) }} 条 / 冲突 {{ aupCountText(currentJob.result.aup_status.generation.conflict_count) }} 个；{{ currentJob.result.aup_status.files_preserved?.text || currentJob.result.aup_status.generation.files_preserved_text }}。失败请求不会伪造为成功。
              <div>云端记录：{{ aupStatusText(currentJob.result.aup_status.generation.cloud_state) }} · 数据质量 {{ currentJob.result.aup_status.generation.cloud_data_quality || '未记录' }} · 缺失记录 {{ aupCountText(currentJob.result.aup_status.generation.cloud_missing_record_count) }} / 缺失状态 {{ aupCountText(currentJob.result.aup_status.generation.cloud_missing_status_count) }} / 未知 {{ aupCountText(currentJob.result.aup_status.generation.cloud_unknown_count) }}</div>
              <div>测试文件完整性：{{ aupStatusText(currentJob.result.aup_status.generation.materialization_integrity_state) }} · 缺失生成稿 {{ (currentJob.result.aup_status.generation.missing_generated_files || []).join('、') || '无' }} · 缺失核验稿 {{ (currentJob.result.aup_status.generation.missing_reviewed_files || []).join('、') || '无' }} · 人工修改核验稿（保护不覆盖）{{ (currentJob.result.aup_status.generation.reviewed_modified_files || []).join('、') || '无' }}<span v-if="currentJob.result.aup_status.generation.materialization_recovery_hint"> · 恢复提示：{{ currentJob.result.aup_status.generation.materialization_recovery_hint }}</span></div>
            </template>
            <template v-else>
              <strong>部分云端推理失败：</strong>{{ currentJob.aup.summary?.failed_request_count ?? '未记录（未知）' }} 条请求未成功；已返回的请求结果仍保存，测试文件接受/落盘与本地测试结果请查看实验详情；失败请求不会伪造为成功。
            </template>
          </div>
          <div v-if="currentJob.result?.aup_status" class="small" style="margin-top:8px" data-aup="job-canonical-status">
            <strong>统一阶段状态（v3.5.0，schema {{ currentJob.result.aup_status.schema_version || '3.5.0' }}）：</strong>
            <span class="pill" :class="canonicalJobTone(currentJob)">{{ currentJob.result.aup_status.generation?.state_label || currentJob.result.aup_status.generation?.state || '未记录' }}</span>
            <div v-if="currentJob.result.aup_status.outcome" style="margin-top:2px" data-aup="job-outcome-state">
              <strong>最终结果：</strong>{{ currentJob.result.aup_status.outcome.label || currentJob.result.aup_status.outcome.state || '未记录' }}
              <span class="muted">（state: {{ currentJob.result.aup_status.outcome.state || '未记录' }} · 测试执行：{{ aupStatusText(currentJob.result.aup_status.stages?.test_execution?.status) }}{{ currentJob.result.aup_status.stages?.test_execution?.data_quality ? ' / ' + currentJob.result.aup_status.stages.test_execution.data_quality : '' }}）</span>
            </div>
            <div v-if="currentJob.result.aup_status.generation" class="muted" data-aup="job-cloud-quality">
              云端记录：{{ aupStatusText(currentJob.result.aup_status.generation.cloud_state) }} · 数据质量 {{ currentJob.result.aup_status.generation.cloud_data_quality || '未记录' }} · 声明 {{ aupCountText(currentJob.result.aup_status.generation.cloud_declared_count) }} / 记录 {{ aupCountText(currentJob.result.aup_status.generation.cloud_recorded_count) }} · 成功 {{ aupCountText(currentJob.result.aup_status.generation.cloud_ok_count) }} / 失败 {{ aupCountText(currentJob.result.aup_status.generation.cloud_failed_count) }} / 待处理 {{ aupCountText(currentJob.result.aup_status.generation.cloud_pending_count) }} / 未知 {{ aupCountText(currentJob.result.aup_status.generation.cloud_unknown_count) }} / 缺失状态 {{ aupCountText(currentJob.result.aup_status.generation.cloud_missing_status_count) }} / 缺失记录 {{ aupCountText(currentJob.result.aup_status.generation.cloud_missing_record_count) }} · 矛盾字段 {{ (currentJob.result.aup_status.generation.contradiction_fields || []).join('、') || '无' }}
            </div>
            <div v-if="currentJob.result.aup_status.generation" class="muted" data-aup="job-materialization-integrity">
              测试文件完整性：{{ aupStatusText(currentJob.result.aup_status.generation.materialization_integrity_state) }} · 可用生成稿 {{ aupCountText(currentJob.result.aup_status.generation.available_generated_file_count) }} 个 · 本次写入 {{ aupCountText(currentJob.result.aup_status.generation.written_file_count) }} 个 · 缺失生成稿 {{ (currentJob.result.aup_status.generation.missing_generated_files || []).join('、') || '无' }} · 缺失核验稿 {{ (currentJob.result.aup_status.generation.missing_reviewed_files || []).join('、') || '无' }} · 人工修改核验稿（保护不覆盖）{{ (currentJob.result.aup_status.generation.reviewed_modified_files || []).join('、') || '无' }}<span v-if="currentJob.result.aup_status.generation.materialization_recovery_hint"> · 恢复提示：{{ currentJob.result.aup_status.generation.materialization_recovery_hint }}</span>
            </div>
            <div class="muted">云端推理成功 ≠ 测试文件接受 ≠ 文件落盘 ≠ 本地测试通过；未进入阶段显示未执行/未评估/未记录。</div>
            <div v-if="(currentJob.result.aup_stage_rows || []).length" style="margin-top:4px">
              <span v-for="row in currentJob.result.aup_stage_rows" :key="row.key" class="pill pill-muted" style="margin:2px 4px 2px 0" :data-stage="row.key">{{ row.label }}：{{ aupStatusText(row.status) }}</span>
            </div>
            <div v-if="(currentJob.result.aup_status.requests || []).some(r => r.failure_stage || r.reason)" style="margin-top:4px">
              <div v-for="r in currentJob.result.aup_status.requests.filter(r => r.failure_stage || r.reason)" :key="r.request_id" class="small">
                请求 {{ r.request_id }} · 目标 {{ r.target || '—' }} · 允许输出 {{ r.expected_path || '—' }} · 失败阶段：{{ r.failure_stage || '未记录' }} · 原因：{{ r.reason || '未记录' }}<span v-if="r.recovery_hint"> · 恢复提示：{{ r.recovery_hint }}</span>
              </div>
            </div>
          </div>
          <div v-if="(currentJob.aup.events || []).length" class="small muted" style="margin-top:6px">
            最近事件：{{ currentJob.aup.events.slice(-3).map(e => `${e.t || ''} ${e.event || ''}`).join(' → ') }}
          </div>
          <div class="small muted" style="margin-top:4px">余额变化和实际结算可能不同。关闭浏览器不会停机。手动开启的会话请回「模型管理 → AUP 云端」停机并核账。</div>
        </template>
      </div>
      <div v-if="(currentJob.stage_timings || []).length" class="stage-timings" style="margin-bottom:10px">
        <span class="muted small">阶段耗时：</span>
        <span v-for="(st, i) in currentJob.stage_timings" :key="i" class="stage-step">
          <b>{{ i + 1 }}</b>
          {{ st.stage }} · {{ fmtSeconds(st.duration_seconds) }}
        </span>
      </div>
      <div class="muted small" style="margin-bottom:6px">
        <span v-if="currentJob.timeout_seconds">执行时限 {{ currentJob.timeout_seconds }}s · </span>
        状态：{{ statusLabel(currentJob.status) }}。取消会向模型请求、测试、覆盖率、变异、缺陷注入循环传递取消信号并终止子进程树。
        <span v-if="streamConnected === false">（SSE 未连接，可点击刷新查看日志）</span>
      </div>
      <div class="log-toolbar">
        <input class="input" v-model="logSearch" placeholder="搜索日志关键字（阶段/错误/路径）…" aria-label="搜索日志" />
        <select class="select" v-model="logLevel" aria-label="日志级别筛选">
          <option value="">全部级别</option>
          <option value="error">仅错误 / 失败</option>
          <option value="warn">警告与错误</option>
          <option value="info">普通信息</option>
        </select>
        <span class="muted small">显示 {{ displayLogs.length }} / {{ allLogs.length }} 行</span>
        <button v-if="logSearch || logLevel" class="btn btn-sm" @click="clearLogFilters">清除筛选</button>
      </div>
      <div class="terminal" ref="logBox">
        <div v-if="!allLogs.length" class="muted">暂无日志。</div>
        <div v-else-if="!displayLogs.length" class="muted">没有符合当前搜索/级别筛选条件的日志。</div>
        <div v-for="(entry, idx) in displayLogs" :key="idx" class="terminal-line" :class="logLevelClass(entry.msg)">
          <span class="terminal-ts">{{ entry.t }}</span><span>{{ entry.msg }}</span>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '../api'
import { jobWorkspace, workspaceKey } from '../utils/workspace'
import { runLabel } from '../utils/experimentLabels'
import { classifyLog } from '../utils/jobLogs'

const props = defineProps({
  jobs: { type: Array, default: () => [] },
  projectJobs: { type: Array, default: () => [] },
  projectLabel: { type: String, default: '' },
  initialJobId: { type: String, default: '' },
  runsDir: String,
  experiments: { type:Array, default:()=>[] },
})
const emit = defineEmits(['refresh', 'open-experiment', 'toast'])

const scope = ref('project')
const selectedId = ref(props.initialJobId || '')
const currentJob = ref(null)
const linkedDirectory = computed(() => jobWorkspace(currentJob.value))
const linkedExperiment = computed(() => currentJob.value?.result?.experiment || currentJob.value?.meta?.experiment)
const linkedAttempt = computed(() => {
  const job=currentJob.value
  if (job?.result?.experiment && typeof job.result.attempt==='string' && job.result.attempt)
    return job.result.attempt
  return job?.kind==='contribution' ? job.result?.attempt || job.meta?.attempt || '' : ''
})
const liveLogs = ref([])
const streamConnected = ref(null)
const logBox = ref(null)
const logSearch = ref('')
const logLevel = ref('')
const cancelBusy = ref('')
const clearing = ref(false)
let selection = 0
let source = null
let pollTimer = null

const visibleJobs = computed(() => scope.value === 'project' ? props.projectJobs : props.jobs)
const search=ref('')
const stateFilter=ref('')
const experimentNames=computed(()=>new Map(props.experiments
  .filter(e=> e.organization?.number!=null || e.organization?.title || e.automatic_title || e.variant)
  .map(e=>[e.name,runLabel(e)])))
function jobName(job) {
  const folder=jobWorkspace(job)
  const exp=job.result?.experiment || job.meta?.experiment
  if (folder && workspaceKey(folder)===workspaceKey(props.runsDir) && exp)
    return experimentNames.value.get(exp) || job.title
  return job.title
}
function shortTime(value) {
  return value ? String(value).replace('T',' ').replace(/^\d{4}-/,'').replace(/(\d\d:\d\d:\d\d).*/, '$1') : ''
}
function taskSubtitle(job) {
  const kind=({practice1:'生成基线',practice2:'改进测试',practice3:'调整参数',execute_draft:'执行测试',
    contribution:'计算新增覆盖',aggregate:'汇总实验',revision:'改进测试'})[job.kind] || job.kind || ''
  const n=/^run-(\d+)-/.exec(job.result?.attempt)
  return kind+(n?' · 第 '+Number(n[1])+' 次运行':'')
}
const matching=computed(()=>{
  const key=search.value.trim().toLowerCase()
  return visibleJobs.value.filter(job=>{
    const group=['queued','running','cancelling'].includes(job.status)?'active':
      ['succeeded','cancelled'].includes(job.status)?job.status:'issue'
    return (!stateFilter.value || group===stateFilter.value) && (!key ||
      [job.id,job.title,jobName(job),taskSubtitle(job),job.stage].join(' ').toLowerCase().includes(key))
  })
})
watch(scope,()=>{search.value='';stateFilter.value=''})
const allLogs = computed(() => {
  if (!currentJob.value) return []
  if (selectedId.value === currentJob.value.id) {
    const base = currentJob.value.logs || []
    return liveLogs.value.length ? liveLogs.value : base
  }
  return currentJob.value.logs || []
})
function logLevelClass(msg) {
  const lv = classifyLog(msg)
  return lv === 'error' ? 'log-error' : (lv === 'warn' ? 'log-warn' : '')
}
const displayLogs = computed(() => {
  const q = logSearch.value.trim().toLowerCase()
  return allLogs.value.filter(entry => {
    const lv = classifyLog(entry.msg)
    if (logLevel.value === 'error' && lv !== 'error') return false
    if (logLevel.value === 'warn' && lv === 'info') return false
    if (logLevel.value === 'info' && lv !== 'info') return false
    if (q && !String(entry.msg || '').toLowerCase().includes(q)) return false
    return true
  })
})
function clearLogFilters() {
  logSearch.value = ''
  logLevel.value = ''
}
function totalStageSeconds(timings) {
  return (timings || []).reduce((sum, st) => sum + Number(st.duration_seconds || 0), 0)
}
function fmtSeconds(v) {
  if (v === null || v === undefined) return '—'
  return `${Number(v).toFixed(1)}s`
}

watch(() => props.initialJobId, (v) => { if (v) selectJob(v) })
watch(visibleJobs, list => {
  if (selectedId.value && !list.some(job => job.id === selectedId.value)) resetSelection()
})
watch(() => props.jobs, () => {
  if (currentJob.value && pollTimer) {
    const fresh = props.jobs.find(j => j.id === currentJob.value.id)
    if (fresh && currentJob.value.status !== fresh.status) selectJob(currentJob.value.id)
  }
})

function statusLabel(s) {
  return ({ queued: '排队中', running: '运行中', cancelling: '取消请求中', cancelled: '已取消', succeeded: '已完成', failed: '失败', timed_out: '执行超时', interrupted: '已中断（服务重启）', needs_attention: '待人工处理' }[s] || s || '未知')
}
function kindLabel(kind) {
  return ({ reply_too_large: '模型回复超过大小上限', truncated: '输出达到 max_tokens 上限', timeout: '任务执行超时', model_timeout: '模型调用超时', cancelled: '用户取消', aup_shutdown_unconfirmed: 'AUP 云端服务器关闭未确认', aup_stop_failed: 'AUP 云端停止失败' }[kind] || kind || '')
}
function statusClass(s) {
  if (s === 'succeeded') return 'pill-success'
  if (['failed', 'interrupted', 'timed_out', 'needs_attention'].includes(s)) return 'pill-danger'
  if (['cancelled', 'cancelling'].includes(s)) return 'pill-warning'
  if (['running', 'queued'].includes(s)) return 'pill-primary'
  return ''
}
function attentionInfo(job) {
  return job?.aup?.attention || job?.attention || job?.result?.aup?.attention || job?.result?._job_outcome?.result?.aup?.attention || {}
}
function aupCountText(value) {
  return value === null || value === undefined ? '未记录（未知）' : String(value)
}
function aupStatusText(status) {
  return ({ ok: '成功', recovered: '严格恢复', failed: '失败', rejected: '拒绝', succeeded: '成功', confirmed: '已确认', unverified: '未核实', not_executed: '未执行', not_evaluated: '未评估', not_recorded: '未记录', incomplete: '数据不完整（未知）', inconsistent: '口径不一致', cancelled: '已取消', pending: '待提交', measured: '已测得', not_measured: '未测得', not_applicable: '不适用', error: '失败', timeout: '超时', partial_success: '部分成功', missing_status: '缺失状态（未知）', unknown: '未知', complete: '完整', invalid: '无效' }[status] || status || '未记录')
}
function canonicalJobStatus(job) {
  const st = job?.result?.aup_status
  return (st && typeof st === 'object' && st.generation && typeof st.generation === 'object') ? st : null
}
function hasCanonicalJobStatus(job) { return Boolean(canonicalJobStatus(job)) }
function canonicalJobTone(job) {
  const st = canonicalJobStatus(job) || {}
  const state = st.outcome?.state || st.generation?.state
  if (state === 'all_success') return 'pill-success'
  if (state === 'generation_succeeded_tests_not_executed') return 'pill-primary'
  if (['all_failed', 'infrastructure_failure', 'test_failed', 'needs_attention', 'inconsistent'].includes(state)) return 'pill-danger'
  if (['partial_success', 'generation_succeeded_tests_unverified', 'cancelled', 'timeout', 'incomplete', 'unknown', 'not_materialized'].includes(state)) return 'pill-warning'
  return 'pill-muted'
}
function canonicalJobWarning(job) {
  const g = canonicalJobStatus(job)?.generation || {}
  return Boolean(
    g.partial_failure === true
    || g.data_completeness === 'incomplete'
    || ['incomplete', 'inconsistent'].includes(g.state)
    || (Array.isArray(g.contradiction_fields) && g.contradiction_fields.length > 0)
    || ['incomplete', 'failed'].includes(g.materialization_integrity_state)
    || (g.cloud_data_quality && !['complete', 'not_recorded'].includes(g.cloud_data_quality))
  )
}
function canonicalJobWarningTitle(job) {
  const g = canonicalJobStatus(job)?.generation || {}
  if (g.state === 'inconsistent' || (Array.isArray(g.contradiction_fields) && g.contradiction_fields.length)) return '统计口径矛盾（不一致，未核实为成功）'
  if (['incomplete', 'failed'].includes(g.materialization_integrity_state)) return '测试文件落盘不完整（未完成恢复，不宣称完整成功）'
  if (g.partial_failure === true) return '部分请求失败'
  if (g.data_completeness === 'incomplete' || g.state === 'incomplete') return '数据不完整（未知/未核实）'
  return '状态待核实'
}
function attentionRequired(job) {
  const info = attentionInfo(job)
  return job?.status === 'needs_attention' || job?.aup?.needs_attention === true || info.required === true || info.needs_attention === true
}
function attentionCleared(job) {
  const info = attentionInfo(job)
  return job?.aup?.needs_attention === false && info.required === false && !!info.message && job?.status !== 'needs_attention'
}

function closeStream() {
  if (source) { source.close(); source = null }
}

function resetSelection(keepDetail = false) {
  selection++
  closeStream()
  if (!keepDetail) {
    selectedId.value = ''
    currentJob.value = null
    liveLogs.value = []
  }
  streamConnected.value = null
}

async function fetchJob(id, ticket = selection) {
  if (ticket !== selection || id !== selectedId.value) return
  try {
    const job = await api.getJob(id)
    if (ticket !== selection || id !== selectedId.value || job.id !== id) return
    currentJob.value = job
    if (!liveLogs.value.length || liveLogs.value.length < (job.logs || []).length) liveLogs.value = job.logs || []
  } catch (e) {
    if (ticket === selection) emit('toast', { type: 'error', msg: e.message })
  }
}

function openStream(id) {
  closeStream()
  const ticket = selection
  streamConnected.value = null
  if (typeof EventSource === 'undefined') return
  source = new EventSource(api.streamJobUrl(id))
  source.onopen = () => { if (ticket === selection) streamConnected.value = true }
  source.onerror = () => { if (ticket === selection) streamConnected.value = false }
  source.onmessage = (evt) => {
    if (ticket !== selection) return
    try {
      const msg = JSON.parse(evt.data)
      if (msg.type === 'init') {
        liveLogs.value = msg.data.logs || []
        if (currentJob.value) {
          currentJob.value.status = msg.data.status
          currentJob.value.stage = msg.data.stage
          currentJob.value.error = msg.data.error || ''
        }
      } else if (msg.type === 'log') {
        liveLogs.value = [...liveLogs.value, msg.data]
        nextTick(() => { if (logBox.value) logBox.value.scrollTop = logBox.value.scrollHeight })
      } else if (msg.type === 'stage') {
        if (currentJob.value) currentJob.value.stage = msg.data.stage
      } else if (msg.type === 'status') {
        if (currentJob.value) currentJob.value.status = msg.data.status
      } else if (msg.type === 'done') {
        if (currentJob.value) {
          currentJob.value.status = msg.data.status
          currentJob.value.error = msg.data.error || currentJob.value.error
        }
        closeStream()
        setTimeout(() => fetchJob(id, ticket), 400)
        emit('refresh')
      }
    } catch {
      // ignore malformed event
    }
  }
}

async function selectJob(id) {
  // Polling can announce completion before the event stream does. Keep focus
  // and logs when refreshing the same job, but never carry them across jobs.
  resetSelection(id === selectedId.value && id === currentJob.value?.id)
  const ticket = selection
  selectedId.value = id
  await fetchJob(id)
  if (ticket !== selection) return
  if (currentJob.value && ['queued', 'running', 'cancelling'].includes(currentJob.value.status)) openStream(id)
  else closeStream()
}

async function cancel(id) {
  if (cancelBusy.value) return
  cancelBusy.value = id
  const ticket = selection
  try {
    const job = await api.cancelJob(id)
    emit('toast', { type: 'success', msg: '已发送取消请求，正在收尾并清理子进程…' })
    if (ticket === selection && id === selectedId.value) currentJob.value = job
    emit('refresh')
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally {
    cancelBusy.value = ''
  }
}

async function clearFinished() {
  if (scope.value !== 'all' || clearing.value ||
      !window.confirm('确认清理全部实验空间中已结束的任务记录和日志？\n此操作不可撤销。实验和报告会保留。')) return
  clearing.value = true
  try {
    const res = await api.clearFinishedJobs()
    emit('toast', { type: 'success', msg: `已清理 ${res.removed} 个已结束任务记录。` })
    emit('refresh')
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally { clearing.value = false }
}

function refresh() { emit('refresh') }

onMounted(() => {
  if (selectedId.value) selectJob(selectedId.value)
  pollTimer = setInterval(async () => {
    if (selectedId.value && currentJob.value && ['queued', 'running', 'cancelling'].includes(currentJob.value.status)) {
      await fetchJob(selectedId.value)
    }
  }, 4000)
})
onBeforeUnmount(() => { resetSelection(); clearInterval(pollTimer) })
</script>
