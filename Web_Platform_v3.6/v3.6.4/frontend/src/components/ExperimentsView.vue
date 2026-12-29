<template>
  <div>
    <div v-if="!detail" class="card experiment-list">
      <div class="card-header">
        <div class="btn-row" style="justify-content:space-between;width:100%">
          <h3 class="card-title">实验列表 <span class="muted small">{{ filtered.length }} / {{ experiments.length }}</span></h3>
          <div class="btn-row">
            <label class="checkbox-row display-choice"><input v-model="fullMetrics" type="checkbox" />完整指标</label>
            <button v-if="selectedRows.length>1" type="button" class="btn btn-sm btn-primary" data-testid="compare-checked"
              @click="$emit('go-compare', comparisonOrder(selectedRows))">对比选中实验（{{ selectedRows.length }}）</button>
            <button v-if="selectedRows.length" class="btn" @click="edit(selectedRows, true)">批量分组</button>
            <button v-if="selectedRows.length" class="btn btn-sm" @click="checked = []">取消选择 ({{ selectedRows.length }})</button>
            <button class="btn btn-primary" @click="$emit('new-experiment')">＋ 新建实验</button>
          </div>
        </div>
      </div>
      <div style="margin-bottom:12px">
        <div class="filter-row run-filters">
          <input class="input" v-model="search" placeholder="编号、名称、模型、备注…" style="width:200px" aria-label="搜索实验" />
          <select v-if="groupOptions.length" class="select" style="width:145px" v-model="groupFilter" aria-label="按实验分组筛选">
            <option :value="null">全部分组</option>
            <option v-for="g in groupOptions" :value="g" :key="g">{{ g }}</option>
            <option value="">未分组</option>
          </select>
          <select class="select" v-model="roleFilter" style="width:130px" aria-label="按角色筛选">
            <option value="">全部角色</option>
            <option value="baseline">原始基线</option>
            <option value="revision">改进实验</option>
            <option value="comparison">对比实验</option>
            <option value="sample">重复采样</option>
          </select>
          <select class="select" v-model="statusFilter" style="width:130px" aria-label="按状态筛选">
            <option value="">全部状态</option>
            <optgroup label="测试结果">
              <option value="tests:failed">有失败或错误</option>
              <option value="tests:skipped">有测试跳过</option>
              <option value="tests:passed">测试全部通过</option>
              <option value="tests:review">结果待复查</option>
            </optgroup>
            <optgroup label="变异测试">
              <option value="mutation:measured">已测得变异率</option>
              <option value="mutation:skipped">变异已跳过</option>
            </optgroup>
            <optgroup label="任务进度">
            <option value="finished">任务已完成</option>
            <option value="needs_attention">待人工处理</option>
            <option value="failed">任务失败</option>
            <option value="cancelled">已取消</option>
            <option value="interrupted">已中断</option>
            <option value="generated">已生成草稿</option>
            <option value="created">已创建</option>
            </optgroup>
          </select>
          <button class="btn btn-sm expand-filters" :aria-expanded="extraFilters" @click="extraFilters = !extraFilters">
            {{ extraFilters ? '收起筛选' : '更多筛选' }}{{ !extraFilters && (frameworkFilter || modelFilter) ? ' · 已选' : '' }}
          </button>
          <select v-if="extraFilters" class="select" v-model="modelFilter" style="width:150px" aria-label="按模型筛选">
            <option value="">全部模型</option>
            <option v-for="m in modelOptions" :key="m" :value="m">{{ m }}</option>
          </select>
          <select v-if="extraFilters" class="select" v-model="frameworkFilter" style="width:150px" aria-label="按框架筛选">
            <option value="">全部框架</option>
            <option v-for="f in frameworkOptions" :key="f" :value="f">{{ f }}</option>
          </select>
          <button v-if="hasActiveFilters" class="btn btn-sm" @click="clearFilters">清除筛选</button>
        </div>
      </div>
      <div v-if="!filtered.length" class="empty">当前空间还没有实验，或没有符合条件的实验。</div>
      <section v-for="block in blocks" :key="block.name" class="experiment-block">
        <div class="block-heading" v-if="organizable">
          <input type="checkbox" :aria-label="'选择本组实验 ' + (block.name || '未分组')"
                 :checked="block.items.every(row => checked.includes(row.name))"
                 :indeterminate="block.items.some(row => checked.includes(row.name)) && !block.items.every(row => checked.includes(row.name))"
                 @change="checkBlock(block.items, $event.target.checked)" />
          <button class="block-switch" :aria-expanded="!isClosed(block.name)"
                  :aria-label="(isClosed(block.name) ? '展开' : '折叠') + (block.name || '未分组')" @click="toggleBlock(block.name)">
            <span aria-hidden="true">{{ isClosed(block.name) ? '▸' : '▾' }}</span>
            <strong>{{ block.name || '未分组' }}</strong>
            <span class="block-count">{{ block.items.length }}</span>
          </button>
          <button v-if="block.items.length > 1" class="btn btn-sm" @click="compareBlock(block)"
            :title="'在实验对比中选择这 ' + block.items.length + ' 条记录'">{{ hasPartialFilters ? '对比筛选结果' : '对比本组' }}</button>
        </div>
      <div v-if="!isClosed(block.name)" class="table-wrap experiment-table" :class="{'is-compact': !fullMetrics}"
           tabindex="0" :aria-label="fullMetrics ? '实验清单，详细结果' : '实验清单'">
        <table class="data-table">
          <thead>
            <tr>
              <th class="identity-head">实验名称</th><th>角色</th><th>{{ fullMetrics ? '模型与框架' : '模型' }}</th><th>状态</th>
              <th>{{ fullMetrics ? '执行用例' : '通过 / 总数' }}</th><th>{{ fullMetrics ? '覆盖率' : '覆盖率 / 变异率' }}</th>
              <template v-if="fullMetrics"><th>变异测试</th><th>缺陷检出</th></template><th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="e in block.items" :key="e.name" class="clickable" tabindex="0" @keydown.enter.self="openDetail(e.name)" @click="openDetail(e.name)">
              <td class="identity-cell">
                <div class="identity-row">
                  <input v-if="e.organization" type="checkbox" v-model="checked" :value="e.name" @click.stop
                         :aria-label="'选择实验 ' + runNumber(e.organization.number)" />
                  <span v-if="e.organization" class="short-id">{{ runNumber(e.organization.number) }}</span>
                  <div class="title-stack">
                    <div class="name-line">
                      <strong class="row-name" :title="runTitle(e)">{{ listTitle(e) }}</strong>
                      <button v-if="e.organization" type="button" class="edit-label"
                              :aria-label="'编辑实验 ' + runNumber(e.organization.number)" title="编辑名称、分组和备注"
                              @click.stop="edit([e])"><EditPen aria-hidden="true" /></button>
                    </div>
                    <div v-if="e.organization?.note" class="small muted row-note" :title="e.organization.note">{{ e.organization.note }}</div>
                    <div v-else-if="!e.organization" class="muted small mono">{{ e.name }}</div>
                    <div v-if="e.saved_review_label" class="small row-note review-label" data-testid="saved-review"
                      :title="'保存时的结果 · ' + e.saved_review_label">{{ savedExplanation(e.saved_review_label) }}</div>
                  </div>
                </div>
                <time v-if="fullMetrics" class="small muted created-time" :title="e.created_at ? '创建时间 ' + e.created_at : '创建时间未记录'">{{ String(e.created_at || '—').replace(/^(\d{4}-\d\d-\d\d)T(?=\d\d:)/, '$1 ') }}</time>
              </td>
              <td class="role-cell"><span class="pill" :class="roleClass(e.role_category)">{{ e.role_label }}</span>
                <button v-if="e.organization?.source_number" class="source-link" @click.stop="openDetail(e.organization.source_name)">
                  来源 {{ runNumber(e.organization.source_number) }}
                </button>
              </td>
              <td class="model-cell" :title="e.model"><span>{{ e.model || '—' }}</span>
                <div class="muted small" :title="fullMetrics ? e.model_mode : e.framework || e.model_mode">{{ fullMetrics ? e.model_mode : e.framework || e.model_mode }}</div>
                <div v-if="listedTemperature(e)" class="muted small">{{ listedTemperature(e) }}</div>
                <div class="full-framework small" v-if="fullMetrics">{{ e.framework || '—' }}</div>
              </td>
              <td class="result-state">
                <RunStatus :compact="!fullMetrics" v-if="e.status !== 'needs_attention' || !e.aup_needs_attention" :run="e" :tone="statusClass(e.status)" :label="e.status_label || e.status" />
                <span v-if="e.test_version === 'reviewed'" class="pill pill-warning">{{ executedLabel(e) }}</span>
                <span v-if="reviewDrafts.has(draftKey(e.name))" class="pill pill-warning">核验稿未保存</span>
                <span v-if="e.aup_needs_attention" class="pill pill-danger" data-aup="list-attention" style="margin-left:4px">待人工处理</span>
                <span v-if="e.aup_partial_failure" class="pill pill-warning" data-aup="list-partial-failure" style="margin-left:4px">{{ e.aup_generation_state === 'all_failed' ? '全部请求未生成可用测试' : '部分请求失败' }}</span>
                <span v-if="['incomplete', 'failed'].includes(e.aup_integrity_state)" class="pill pill-warning" data-aup="list-materialization-incomplete" style="margin-left:4px">测试文件不完整</span>
                <span v-if="e.aup_cloud_data_quality && !['complete', 'not_recorded'].includes(e.aup_cloud_data_quality)" class="pill pill-warning" data-aup="list-cloud-unverified" style="margin-left:4px">云端记录未核实</span>
                <div v-if="e.aup_needs_attention" class="small" style="color:#b91c1c;max-width:220px" data-aup="list-attention-message">{{ e.aup_attention?.message || 'AUP 云端服务器关闭未确认，需人工处理' }}</div>
                <div v-if="e.failure_reason" class="muted small" style="max-width:180px;overflow:hidden;text-overflow:ellipsis">{{ e.failure_reason }}</div>
                <div v-if="e.recovery_unavailable_reason" class="small" style="color:#92400e;max-width:240px;overflow-wrap:anywhere">{{ e.recovery_unavailable_reason }}</div>
              </td>
              <td v-if="!fullMetrics" class="num score-cell" data-label="通过 / 总数">
                <template v-if="e.metrics?.test_counts">
                  {{ e.metrics.test_counts.passed ?? '—' }} / {{ e.metrics.test_counts.total ?? '—' }}
                  <div class="small muted" :title="scopeLabel(e)">
                    {{ e.test_scope === 'all' && generatedCases(e) != null ? '其中生成 '+generatedCases(e)+' 条' : scopeLabel(e) }}
                  </div>
                  <div class="small muted" v-if="stateSuffix(e.metric_states?.tests)">{{ stateSuffix(e.metric_states?.tests) }}</div>
                </template>
                <span v-else>{{ stateLabel(e.metric_states?.tests) }}</span>
              </td>
              <td v-else class="num case-counts" data-label="执行用例">
                <strong>{{ metricText(e.metrics?.use_cases, e.metric_states?.tests) }}</strong>
                <span v-if="e.metrics?.test_counts?.pass_rate != null"> · 通过率 {{ e.metrics.test_counts.pass_rate }}%</span>
                <div class="small muted scope-summary" v-if="e.attempt">
                  <span>{{ scopeLabel(e) }}</span>
                  <span v-if="e.test_scope !== 'generated_only'">{{ generatedCases(e) != null ? '其中生成 '+generatedCases(e)+' 条' : '生成数未核实' }}</span>
                </div>
                <div v-if="e.metrics?.test_counts" class="muted small counts-grid">
                  <span>通过 {{ e.metrics.test_counts.passed ?? '—' }}</span>
                  <span>失败 {{ e.metrics.test_counts.failed ?? '—' }}</span>
                  <span>错误 {{ e.metrics.test_counts.errors ?? '—' }}</span>
                  <span>跳过 {{ e.metrics.test_counts.skipped ?? '—' }}</span>
                </div>
              </td>
              <td class="num score-cell" data-label="覆盖率">
                <span :title="coverageLabel(e.metrics)">{{ coverageText(e.metrics, e.metric_states?.line_coverage) }}</span>
                <div v-if="e.metrics?.line_total && (fullMetrics || e.metrics?.coverage_unit !== 'line')" class="muted small">{{ coverageLabel(e.metrics) }}</div>
                <div v-if="!fullMetrics && e.attempt" class="small muted mutation-brief" :title="listMutationNote(e)">{{ mutationBrief(e) }}</div>
              </td>
              <td v-if="fullMetrics" class="mutation-cell" data-label="变异测试">
                <template v-if="(e.mutation_tools || []).length">
                  <div v-for="t in e.mutation_tools" :key="t.tool" class="small">
                    {{ t.tool }}: <strong>{{ pct(t.effective_rate) }}</strong>
                    <div :class="t.timeout || t.undetermined ? 'text-warning' : 'muted'">{{ mutationBasis(t) }}</div>
                  </div>
                  <div v-if="stateSuffix(e.metric_states?.mutation)" class="muted small">{{ stateLabel(e.metric_states?.mutation) }}</div>
                </template>
                <span v-else class="muted" :title="mutationText(e)">{{ mutationReason(e) === '没有设置变异测试命令' && e.attempt ? '未执行（未设命令）' : mutationText(e) }}</span>
              </td>
              <td v-if="fullMetrics" class="num defect-cell" data-label="缺陷检出">{{ pct(e.metrics?.defect_rate) }}</td>
              <td @click.stop>
                <div class="btn-row">
                  <button class="btn btn-sm" @click="openDetail(e.name)">查看</button>
                  <button class="btn btn-sm" :disabled="!e.attempt" @click="$emit('jump-repair', e.name)">改进</button>
                  <button class="btn btn-sm" @click="$emit('go-compare', [e.name])">对比</button>
                  <button class="btn btn-sm btn-danger" :disabled="busy" @click="removeExperiment(e.name)">删除</button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      </section>
    </div>

    <template v-else>
      <div class="card report-card" :key="detail.name">
        <header data-testid="report-summary" class="report-summary">
          <div class="report-actions">
            <button class="btn btn-sm" @click="clearDetail">← 返回列表</button>
            <div class="btn-row">
              <button v-if="currentRecord?.organization" class="btn btn-sm" @click="edit([currentRecord])">编辑</button>
              <button class="btn btn-sm" @click="compareReport" data-testid="report-compare">{{ reportPair ? (reportPair.sameExperiment ? '对比这两次运行' : '对比这两次实验') : '实验对比' }}</button>
              <button class="btn btn-sm" :disabled="!canRevise"
                      @click="$emit('jump-repair', detail.name)">实践 2 改进</button>
              <button class="btn btn-sm btn-primary" :aria-expanded="detailMenu === 'export'"
                      @click="toggleMenu('export')">导出</button>
              <button class="btn btn-sm" :aria-expanded="detailMenu === 'more'" @click="toggleMenu('more')">更多</button>
            </div>
          </div>
          <div v-if="detailMenu === 'more'" class="btn-row report-tools">
            <button class="btn btn-sm" @click="reloadDetail">刷新详情</button>
            <button class="btn btn-sm btn-primary" @click="$emit('new-experiment')">＋ 新建实验</button>
            <button class="btn btn-sm btn-danger" :disabled="busy" @click="removeExperiment(detail.name)">删除实验</button>
          </div>
          <div v-if="detailMenu === 'export'" class="report-tools">
            <div class="btn-row">
            <a class="btn btn-sm" data-testid="export-summary" :href="api.exportRunUrl(detail.name, runsDir, 'summary', selectedAttempt)" download>导出指标摘要</a>
            <a class="btn btn-sm" :href="api.exportRunUrl(detail.name, runsDir, 'markdown', selectedAttempt)" target="_blank">导出 Markdown</a>
            <a class="btn btn-sm" :href="api.exportRunUrl(detail.name, runsDir, 'csv', selectedAttempt)" target="_blank">导出 CSV</a>
            <a class="btn btn-sm" :href="api.exportRunUrl(detail.name, runsDir, 'json', selectedAttempt)" target="_blank">导出 JSON</a>
            <a v-if="detail.model_calls?.calls?.some(c => c.api_evidence)" class="btn btn-sm"
               data-testid="export-api-evidence" :href="api.evidenceUrl(detail.name, runsDir)" download>导出脱敏调用证据</a>
            <a v-if="detail.has_archive" class="btn btn-sm" :href="api.downloadZipUrl(detail.name, runsDir, selectedAttempt)" target="_blank">下载归档 ZIP</a>
            </div>
            <p class="muted small">指标摘要适合分享。完整报告和归档可能含源码、路径和日志，请先检查。</p>
          </div>
          <div class="report-identity">
            <span v-if="currentRecord?.organization" class="short-id">{{ runNumber(currentRecord.organization.number) }}</span>
            <h2>{{ runTitle(currentRecord) || detail.run_json?.variant || detail.name }}</h2>
            <button v-if="pendingReviews" class="btn btn-sm" @click="tab='tests'; testView='reviewed'">核验稿未保存 · {{pendingReviews}} 个文件</button>
            <span class="pill" :class="roleClass(detail.role?.category)" style="margin-left:8px">{{ detail.role?.label }}</span>
            <RunStatus :run="detail" :tone="statusClass(detail.status)" :label="detail.status_label" style="margin-left:6px" />
            <span v-if="detail.execution_summary?.test_version" class="pill" :class="detail.execution_summary.test_version === 'original' ? 'pill-muted' : 'pill-warning'" style="margin-left:6px">
              执行{{ executedLabel(detail) }}
            </span>
            <span v-if="aupNeedsAttention(detail)" class="pill pill-danger" data-aup="experiment-attention-pill" style="margin-left:6px">待人工处理：AUP 关机未确认</span>
            <span v-if="detail.run_json?.offline_recovery || detail.run_json?.reply_source === '已保存批次测试'" class="pill pill-warning source-badge">离线回放 · 未重新生成</span>
            <span v-else-if="detail.aup?.mode === 'mock' || detail.run_json?.model_mode === 'mock'" class="pill pill-warning source-badge">模拟运行</span>
            <span v-else-if="!detail.model_calls?.calls?.some(c => c.status === 'ok')" class="pill source-badge">生成来源待核实</span>
          </div>
          <div class="report-facts">
            <strong v-if="groupName(currentRecord)">{{ groupName(currentRecord) }}</strong>
            <button v-if="currentRecord?.organization?.source_number" class="source-link"
                    :title="sourceLabel" @click="openDetail(currentRecord.organization.source_name)">
              来源 {{ runNumber(currentRecord.organization.source_number) }}
            </button>
            <span v-else-if="detail.baseline?.experiment">来源 {{ detail.baseline.experiment }}</span>
            <span>{{ detail.run_json?.model || '模型未记录' }}</span>
            <span>配置温度 {{ detail.run_json?.temperature ?? '未记录' }}</span>
            <span v-if="detail.run_json?.max_tokens != null" class="report-output">输出上限 {{ detail.run_json.max_tokens }}</span>
            <span v-if="detail.run_json?.target_selection?.value" class="report-target" :title="String(detail.run_json.target_selection.value)">{{ detail.run_json.target_selection.value }}</span>
          </div>
          <details v-if="currentRecord?.organization?.note" class="report-note">
            <summary>备注 · {{ currentRecord.organization.note.split('\n')[0].slice(0, 38) }}</summary>
            <p>{{ currentRecord.organization.note }}</p>
          </details>
        </header>

        <div v-if="detail.recovery?.unavailable_reason" class="alert alert-warning small" role="status">
          {{ detail.recovery.unavailable_reason }}
        </div>
        <div v-if="detail.recovery?.batch_replies?.length && tab !== 'actions'" class="alert alert-warning small">
          <span v-if="detail.recovery.batch_replies.some(item => item.truncated)">输出达到长度上限，部分内容可能不完整。</span>
          已保存独立请求回复，可离线检查可用片段。
          <button class="btn btn-sm" @click="tab = 'actions'">查看离线恢复</button>
        </div>
        <RenameReplyPanel v-if="detail.recovery?.can_rename" :key="detail.name"
          :name="detail.name" :runsDir="runsDir" @saved="openOfflineDraft" />
        <div v-if="detail.run_json?.offline_recovery" class="alert alert-info small">
          <details v-if="detail.run_json.file_renames" style="overflow-wrap:anywhere">
            <summary>查看文件名调整与来源</summary>
            <div>来源实验 {{ detail.run_json.recovery_parent }} · {{ detail.run_json.rename_reason }}</div>
            <div v-for="(name, old) in detail.run_json.file_renames" :key="old" class="mono">{{ old }} → {{ name }}</div>
            <div>原始回复 SHA-256 {{ detail.run_json.original_reply_sha256 }}</div>
          </details>
          这是独立的本地恢复稿，保留原实验失败记录。<span v-if="!detail.attempts?.length">请核对代码后在「操作与恢复」中手动执行测试。</span>
        </div>
        <div v-if="detail.attempts?.length > 1" class="inline-row" style="margin-bottom:10px">
          <label class="muted small">执行记录：</label>
          <select class="select" aria-label="执行记录" v-model="selectedAttempt" @change="loadAttempt" style="width:auto;max-width:100%">
            <option v-for="a in detail.attempts" :key="a" :value="a">{{ a }}{{ a === detail.attempt ? '（当前查看）' : '' }}</option>
          </select>
          <span v-if="olderAttempt" class="small muted">当前查看历史批次。实践 2 只使用最新执行记录。</span>
        </div>

        <div v-if="aupNeedsAttention(detail)" class="alert alert-danger" data-aup="experiment-attention" role="alert" style="margin-bottom:10px">
          <strong>⚠ 待人工处理：AUP 云端服务器关闭未确认</strong>
          <div style="margin-top:4px">{{ aupAttention(detail).message || 'AUP 云端 GPU 服务器停止失败或关闭未确认，存在持续计费风险；本地测试/报告已完成不能覆盖关机失败。' }}</div>
          <div class="small" style="margin-top:6px">
            计费风险：{{ aupAttention(detail).billing_risk ? '服务器可能仍在运行并持续产生费用，需立即核实/人工处理' : '需人工核实服务器状态' }}
            · 关机确认：{{ aupAttention(detail).stop_confirmed === true ? '已确认' : '未确认' }}
            <span v-if="aupAttention(detail).stop_attempts !== null && aupAttention(detail).stop_attempts !== undefined"> · 停止尝试 {{ aupAttention(detail).stop_attempts }} 次</span>
            <span v-if="aupAttention(detail).reasons?.length"> · 原因：{{ aupAttention(detail).reasons.join('；') }}</span>
          </div>
          <div v-if="aupAttention(detail).last_stop_error" class="small" style="margin-top:4px">最近一次停止错误：{{ aupAttention(detail).last_stop_error }}</div>
          <div class="small" style="margin-top:4px">处理建议：{{ aupAttention(detail).recovery_hint || '前往“AUP 记录/恢复”执行只读恢复检查并核实服务器状态；必要时人工关机并核对积分消耗。未核实所有权前平台不会直接重发停止。' }}</div>
          <div v-if="!detail.recovery?.no_local_execution" class="small" style="margin-top:4px">已生成测试、执行报告与归档仍保留可用；但本次云端任务不计为成功。</div>
        </div>
        <div v-if="!detail.recovery?.can_rename && (detail.status === 'failed' || detail.status === 'cancelled' || detail.status === 'interrupted' || detail.recovery?.failure_reason)"
          class="alert alert-danger">
          <strong>{{ detail.status_label }}：</strong>{{ detail.recovery?.failure_stage || '执行' }} —
          {{ detail.recovery?.failure_reason || '无详细原因' }}
          <div v-if="detail.recovery?.latest_model_error" class="small" style="margin-top:6px">
            最近模型错误：<strong>{{ detail.recovery.latest_model_error.error_kind }}</strong>
            （{{ detail.recovery.latest_model_error.recovery_status }}）—
            {{ detail.recovery.latest_model_error.error_message }}
            <div v-if="detail.recovery.latest_model_error.recovery_hint" class="muted">
              恢复建议：{{ detail.recovery.latest_model_error.recovery_hint }}
            </div>
          </div>
          <div class="btn-row" style="margin-top:8px">
            <button v-if="detail.recovery?.can_resume_reply" class="btn btn-sm btn-primary" :disabled="busy"
              @click="resumeReply(false)">从已保存原始回复离线恢复解析</button>
            <button v-if="detail.recovery?.can_resume_reply" class="btn btn-sm" :disabled="busy"
              @click="resumeReply(true)">离线恢复并执行测试</button>
            <button v-if="detail.recovery?.can_execute" class="btn btn-sm btn-primary" :disabled="busy"
              @click="execute('original')">执行测试与终评（原稿）</button>
          </div>
        </div>
        <div v-if="detail.recovery?.can_resume_reply && !(detail.status === 'failed' || detail.status === 'cancelled')"
          class="alert alert-warning">
          检测到已保存的原始回复但尚未解析出测试，可离线恢复而不重新调用模型。
          <button class="btn btn-sm" style="margin-left:8px" @click="resumeReply(true)">离线恢复并执行</button>
        </div>

        <div v-if="detail.recovery?.can_rename" class="alert alert-info small">模型已返回测试，目标文件重名。本次未执行本地测试、覆盖率或变异。</div>
        <div v-else-if="detail.recovery?.no_local_execution" class="alert alert-info small" data-testid="no-local-test">
          <strong>本地测试未执行。</strong>
          <span v-if="detail.recovery.deadline_before_generation">云端剩余时间不足，未开始生成，也没有可供离线恢复的回复。{{ aupNeedsAttention(detail) ? '请先核实关机状态和账单。' : '请降低最大输出或延长运行时间后重新预检。' }}</span>
          <span v-else>没有生成可执行测试文件，因此没有本地执行摘要。</span>
        </div>
        <div v-else-if="unexecutedDraft" class="alert alert-info small" data-testid="unexecuted-draft">
          测试草稿已生成，尚未执行。请先审阅「测试代码与人工核验」，再到「操作与恢复」执行所选版本。
        </div>
        <div v-else-if="summaryReadIssue(detail)" class="alert alert-danger summary-read-alert" style="margin-top:10px">
          <strong>执行摘要读取异常：</strong>{{ summaryReadIssue(detail) }}
          <div class="small" style="margin-top:4px">当前指标未采用旧评分卡缓存。请核对执行记录、execution_summary.json 和原始报告。</div>
        </div>
        <div v-else-if="metricAnomalyIssue(detail)" class="alert alert-warning metric-anomaly-alert" style="margin-top:10px">
          <strong>指标完整性异常：</strong>{{ metricAnomalyIssue(detail) }}
          <div class="small" style="margin-top:4px">异常/冲突报告不产生确定计数或满分；仅保留其他独立可信报告的计数并标注整体部分结果。</div>
        </div>

        <div v-if="cloudIssue" role="alert" class="alert alert-warning">
          {{ cloudIssue }} <button type="button" class="btn btn-sm" @click="showCloudRecord">查看云端记录</button>
        </div>
        <div class="tabs" style="margin-top:14px">
          <button v-for="t in tabs" :key="t.key" class="tab-btn" :class="{ active: tab === t.key }" @click="tab = t.key">
            {{ t.label }}
          </button>
        </div>

        <!-- 概览 -->
        <div v-if="tab === 'overview'">
          <div v-if="!unexecutedDraft" class="report-results" data-testid="key-metrics" aria-label="本次测试结果">
            <div class="kpi-card">
              <div class="kpi-label">用例数</div>
              <div class="kpi-value num">{{ metricText(detail.scorecard?.use_cases, detail.metric_states?.tests) }}</div>
              <div class="kpi-sub" data-testid="generated-cases">{{ generatedDetail }}</div>
              <div v-if="detail.test_scope === 'generated_only'" class="kpi-sub" data-testid="generated-only-scope">仅执行生成的测试</div>
            </div>
            <div class="kpi-card" :class="{ issue: testProblems }">
              <div class="kpi-label">通过 / 总数</div>
              <div class="kpi-value num">{{ detail.test_counts ? (detail.test_counts.passed ?? '—') + ' / ' + (detail.test_counts.total ?? '—') : stateLabel(detail.metric_states?.tests) }}
                <span v-if="detail.test_counts?.pass_rate != null" class="rate">{{ detail.test_counts.pass_rate }}%</span>
                <span v-if="detail.test_counts && stateSuffix(detail.metric_states?.tests)" class="rate">{{ stateSuffix(detail.metric_states?.tests) }}</span>
              </div>
              <div class="kpi-sub">{{ testBreakdown }}</div>
            </div>
            <div v-for="axis in ['line','branch']" :key="axis" class="kpi-card">
              <div class="kpi-label">{{ axis === 'line' ? coverageLabel(detail.scorecard) : '分支覆盖率' }}</div>
              <div class="kpi-value num">{{ mainCoverage(axis) }}</div>
              <div class="kpi-sub">{{ coverageDetail(axis) }}</div>
              <div v-if="mainCoverage(axis).endsWith('%')" aria-hidden="true" class="metric-track"><i :style="{width:mainCoverage(axis)}"></i></div>
            </div>
            <div class="kpi-card" data-testid="main-mutation" :class="{ paused: mutationSkip, inactive: !primaryTools.length && !mutationSkip }">
              <div class="kpi-label" title="有效杀死率按工具分别计算，分母只包含已检出和存活的变异。">变异率<span class="kpi-method">（有效杀死率）</span></div>
              <template v-if="primaryTools.length">
                <div v-for="t in primaryTools" :key="t.tool" class="tool-rate">
                  <div class="kpi-value num">{{ t.display.value }} <span class="rate">{{ t.tool }}</span></div>
                  <div class="kpi-sub">{{ t.display.note }}{{ stateSuffix(detail.metric_states?.mutation) }}</div>
                </div>
              </template>
              <template v-else>
                <div class="kpi-value num">{{ mutationSkip ? '已跳过' : missingMetric('mutation') }}</div>
                <div class="kpi-sub">{{ mutationSkip || metricNote('mutation') }}</div>
                <button v-if="mutationSkip && (testProblems || baselineIssue)" type="button" data-testid="mutation-log" class="result-link"
                  @click="openFailedStage">查看失败原因 <span aria-hidden="true">→</span></button>
              </template>
            </div>
            <div class="kpi-card" :class="{ inactive: !primaryDefect.value.endsWith('%') }" data-testid="main-defect">
              <div class="kpi-label">缺陷检出率</div>
              <div class="kpi-value num">{{ primaryDefect.value }}</div>
              <div class="kpi-sub">{{ primaryDefect.note }}</div>
            </div>
          </div>
          <RoundReview :key="detail.attempt || 'new'" :report="detail.round_review"
            :can-repeat="!!detail.recheck && !!detail.recovery?.can_execute" :busy="busy || !!pendingReviews"
            :against="compareSource" @compare="compareReport"
            :executed="detail.executed_tests" :tools="primaryTools" @repeat="recheckSelected" @inspect="inspectRound" />
          <details v-if="detail.revision_unchanged === true && !detail.round_review?.reference_attempt" class="report-fold" data-testid="unchanged-revision">
            <summary>模型给出的测试和上次运行的一样</summary>
            <p>可以给出一个新场景，或切到人工修改稿自行修改。{{ detail.execution_summary?.test_version === 'reviewed' ? '本次运行的是人工修改稿。' : '' }}</p>
          </details>
          <div v-if="!detail.attempt && detail.draft_review?.total" class="alert alert-warning" data-testid="draft-review">
            <strong v-if="detail.draft_review.hold_auto">测试有改动，已保留草稿，等你确认后再运行。</strong>
            <TestFindings :quality="detail.draft_review" title="生成稿" />
            <button class="btn btn-sm" @click="tab = 'tests'">核对测试代码</button>
          </div>
          <div v-if="detail.scorecard?.partial_coverage_report" class="alert alert-warning" role="status" data-testid="partial-coverage">
            <strong>覆盖率命令退出码为 1。</strong>
            本次仍生成了报告，原始计数为
            <span v-if="detail.scorecard.partial_coverage_report.line_total">{{ coverageLabel(detail.scorecard) }} {{ detail.scorecard.partial_coverage_report.line_covered }}/{{ detail.scorecard.partial_coverage_report.line_total }}</span>
            <span v-if="detail.scorecard.partial_coverage_report.branch_total"> 分支 {{ detail.scorecard.partial_coverage_report.branch_covered }}/{{ detail.scorecard.partial_coverage_report.branch_total }}</span>。
            仅供排查，未计入评分和实验对比。请在「执行阶段与日志」核对失败原因。
          </div>
          <details v-if="localAttempt || detail.coverage_contribution" class="report-fold" data-testid="contribution-fold">
            <summary>新增覆盖 <span v-if="!detail.coverage_contribution" class="muted small">按需计算</span></summary>
          <CoverageContribution
            :report="detail.coverage_contribution"
            :unit="detail.scorecard?.coverage_unit" :available="canMeasure"
            :busy="measuring" @measure="measureContribution" />
          </details>
          <p class="audit-warning" role="alert" v-if="auditWarning">{{ auditWarning }}</p>
          <p v-if="detail.feedback?.project_coverage_risk" class="audit-warning" role="status" data-testid="project-coverage-risk">
            这份项目覆盖统计含{{ [detail.feedback.project_coverage_risk.instrumentation && '平台插件', detail.feedback.project_coverage_risk.tests && '测试文件'].filter(Boolean).join('和') }}，请勿直接用作源码覆盖收益。原始记录已保留。
          </p>
          <details v-if="detail.config?.inheritance || detail.config?.baseline_diff" class="report-fold">
            <summary>配置与基线的差异 <span class="muted small">{{ changeSummary }}</span></summary>
          <div v-if="detail.config?.inheritance" class="card" style="margin-top:16px;box-shadow:none">
            <div class="card-header"><h4 class="card-title">实践 3 继承审计</h4></div>
            <div class="muted small">
              继承自 <strong>{{ detail.config.inheritance.inherited_from?.experiment }}</strong>
              · 严格模式：{{ detail.config.inheritance.strict_single_variable ? '是' : '否（自由对比）' }}
              · 主变量变更：{{ (detail.config.inheritance.single_variable_audit?.changed_primary_labels || []).join('、') || '无' }}
              <span v-if="(detail.config.inheritance.single_variable_audit?.changed_run_control_labels || []).length">
                · 运行控制参数变更：{{ detail.config.inheritance.single_variable_audit.changed_run_control_labels.join('、') }}
              </span>
            </div>
            <div v-if="(detail.config.inheritance.single_variable_audit?.warnings || []).length" class="muted small" style="margin-top:4px">
              提示：{{ detail.config.inheritance.single_variable_audit.warnings.join('；') }}
            </div>
            <div v-if="(detail.config.inheritance.single_variable_audit?.violations || []).length" class="alert alert-warning small" style="margin-top:8px">
              {{ detail.config.inheritance.single_variable_audit.violations.join('；') }}
            </div>
            <div class="table-wrap" style="margin-top:10px">
              <table class="data-table">
                <thead><tr><th>字段</th><th>来源</th><th>当前生效值</th></tr></thead>
                <tbody>
                  <tr v-for="(row, key) in (detail.config.inheritance.provenance || {})" :key="key">
                    <td class="mono small">{{ key }}</td>
                    <td><span class="pill">{{ row.source }}</span></td>
                    <td class="mono small">{{ displayValue(row.value) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <div v-if="detail.config?.baseline_diff" class="card" style="margin-top:16px;box-shadow:none">
            <div class="card-header"><h4 class="card-title">相对基线配置差异</h4></div>
            <div class="muted small">基线：{{ detail.baseline?.experiment || '—' }} · 主变量变更：
              {{ (detail.config.baseline_diff.changed_primary_labels || []).join('、') || '无' }}
              <span v-if="(detail.config.baseline_diff.changed_run_control_labels || []).length">
                · 运行控制参数变更：{{ detail.config.baseline_diff.changed_run_control_labels.join('、') }}
              </span>
            </div>
            <div v-if="(detail.config.baseline_diff.warnings || []).length" class="muted small" style="margin-top:4px">
              {{ detail.config.baseline_diff.warnings.join('；') }}
            </div>
            <div class="table-wrap" style="margin-top:8px">
              <table class="data-table">
                <thead><tr><th>字段</th><th>基线值</th><th>当前值</th><th>类型</th></tr></thead>
                <tbody>
                  <tr v-for="row in detail.config.baseline_diff.rows" :key="row.key">
                    <td><strong>{{ row.label }}</strong> <span class="muted mono small">{{ row.key }}</span></td>
                    <td class="mono small">{{ row.before_text }}</td>
                    <td class="mono small">{{ row.after_text }}</td>
                    <td><span class="pill">{{ categoryLabel(row.category, row.derived) }}</span></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
          </details>
          <details class="report-fold">
            <summary>更多指标与用量</summary>
            <div v-if="!unexecutedDraft" class="count-details">
              <strong>用例明细</strong>
              <div class="kpi-sub">{{ scopeLabel(detail) }} · 报告去重 · 生成文件 {{ generatedCases(detail) ?? '未核实' }}</div>
                <div v-if="generatedCases(detail) != null" class="kpi-sub">
                其中生成文件通过 {{ detail.test_count_audit.generated_case_counts.passed }}
                · 失败 {{ detail.test_count_audit.generated_case_counts.failed }}
                · 错误 {{ detail.test_count_audit.generated_case_counts.errors }}
                · 跳过 {{ detail.test_count_audit.generated_case_counts.skipped }}
              </div>
              <div v-if="addedCases(detail) != null" class="kpi-sub">相对原项目报告新增 {{ addedCases(detail) }} 条</div>
              <div v-if="detail.scorecard?.use_cases != null && stateSuffix(detail.metric_states?.tests)" class="kpi-sub">{{ stateLabel(detail.metric_states?.tests) }}</div>
              <div v-for="r in detail.stages?.find(s => s.key === 'test')?.subtest_reports || []"
                   :key="r.xml_sha256" class="kpi-sub">按主用例计数，另有 {{ r.passed_subtests }} 个子测试通过</div>
            </div>
            <div class="grid-4">
            <div class="kpi-card"><div class="kpi-label">静态断言数</div><div class="kpi-value num">{{ detail.static_tests?.static_assertions ?? '未测得' }}</div>
              <div v-if="detail.static_tests?.static_test_blocks" class="kpi-sub">执行稿 {{ detail.static_tests.static_test_blocks }} 个静态测试块 · 每块 {{ detail.static_tests.static_assertions_per_block }} 个断言</div>
              <div class="kpi-sub">按源码估算，循环和参数化不展开</div></div>
            <div class="kpi-card"><div class="kpi-label">请求 Token 总量</div><div class="kpi-value num">{{ detail.usage?.total_tokens ?? '未记录' }}</div>
              <div class="kpi-sub">成本口径：{{ costKnowledgeText(detail.model_calls?.calls?.[0]) }}</div></div>
          </div>
          <div class="grid-4" style="margin-top:12px">
            <div class="kpi-card"><div class="kpi-label">执行耗时</div><div class="kpi-value num">{{ fmtSeconds(detail.execution_summary?.wall_seconds) }}</div>
              <div class="kpi-sub">阶段耗时：{{ (detail.stages || []).map(s => `${s.title} ${fmtSeconds(s.wall_seconds)}`).join(' · ') || '无' }}</div></div>
            <div class="kpi-card" data-testid="call-counts">
              <div class="kpi-label">模型调用{{ callStats.warning ? '（可读）' : detail.model_calls?.total_count !== detail.model_calls?.count ? '（留存）' : '' }}</div>
              <div class="kpi-value num">{{ callStats.count }}</div>
              <div class="kpi-sub">失败调用 {{ callStats.failed }} 次</div>
              <div v-if="callStats.warning" class="kpi-sub" role="status">{{ callStats.warning }}</div>
              <div v-if="lifetimeCalls" class="kpi-sub">{{ lifetimeCalls }}</div>
            </div>
            <div class="kpi-card"><div class="kpi-label">覆盖率缺口 / 变异缺口</div>
              <div class="kpi-value num">{{ detail.scorecard?.coverage_gaps ?? '未测得' }} / {{ mutationGap }}</div>
              <div class="kpi-sub">{{ mutationSkip ? `变异测试已跳过（${mutationSkip}）` : '变异缺口统计存活或未被覆盖的变异体' }}</div></div>
            <div class="kpi-card"><div class="kpi-label">证据状态</div>
              <div class="kpi-value num" style="font-size:16px">{{ detail.scorecard?.evidence_status === 'not_executed' ? '未执行' : detail.scorecard?.evidence_status || '未记录' }}</div>
              <div class="kpi-sub">{{ evidenceReasons || '无部分证据原因' }}</div></div>
          </div>
          </details>
          <details class="report-fold">
            <summary>运行配置与路径</summary>
            <div class="report-path">配置组 {{ detail.run_json?.variant || '未记录' }} · {{ detail.run_json?.created_at || '时间未记录' }}</div>
            <div class="report-path mono">{{ detail.path }}</div>
          <div class="card" style="margin-top:16px;box-shadow:none">
            <div class="card-header"><h4 class="card-title">模型与运行配置</h4></div>
            <div class="kv-grid">
              <div class="kv-item"><span class="muted">模型</span><strong>{{ detail.run_json?.model }}（{{ detail.run_json?.model_mode || 'api' }}）</strong></div>
              <div class="kv-item"><span class="muted">接口</span><strong class="mono small">{{ detail.run_json?.endpoint || '—' }}</strong></div>
              <div class="kv-item"><span class="muted">密钥环境变量名</span><strong>{{ detail.run_json?.api_key_env || '（未配置）' }}</strong></div>
              <div class="kv-item"><span class="muted">框架 / 测试目录</span><strong>{{ detail.run_json?.framework }} / {{ (detail.run_json?.test_dir || []).join ? (detail.run_json.test_dir || []).join(',') : detail.run_json?.test_dir }}</strong></div>
              <div class="kv-item"><span class="muted">范围模式</span><strong>{{ detail.run_json?.scope_mode }} · {{ (detail.run_json?.focus_files || []).length }} 个目标文件</strong></div>
              <div class="kv-item"><span class="muted">defect_limit / seed</span><strong>{{ detail.run_json?.defect_limit ?? '未记录' }} / {{ detail.run_json?.defect_seed ?? '未记录' }}</strong></div>
              <div class="kv-item"><span class="muted">max_tokens / max_prompt_chars</span><strong>{{ detail.run_json?.max_tokens ?? '未记录' }} / {{ detail.run_json?.max_prompt_chars ?? '未记录' }}</strong></div>
              <div class="kv-item"><span class="muted">重试 / 模糊重试</span><strong>{{ detail.run_json?.model_retries ?? '未记录' }} / {{ detail.run_json?.retry_ambiguous ? '开启' : '关闭' }}</strong></div>
            </div>
            <details class="advanced" style="margin-top:10px">
              <summary>完整规范化配置 JSON</summary>
              <pre class="code-viewer">{{ JSON.stringify(detail.config?.normalized || {}, null, 2) }}</pre>
            </details>
          </div>
          </details>
          <details v-if="detail.aup || detail.aup_status" ref="cloudRecord" class="report-fold">
            <summary>AUP 云端记录 <span class="pill" :class="aupHeadlineTone(detail)">{{ aupHeadlineText(detail) }}</span></summary>
        <div v-if="detail.aup" class="card" style="margin-top:14px;box-shadow:none" data-aup="experiment-details">
          <div class="card-header">
            <h3 class="card-title">{{ detail.aup.mode === 'attended_session' ? 'AUP 云端推理与核账' : 'AUP 云端 GPU 推理详情' }}</h3>
            <div class="btn-row">
              <span v-if="aupNeedsAttention(detail)" class="pill pill-danger" data-aup="detail-attention-pill">待人工处理</span>
              <span class="pill" :class="aupHeadlineTone(detail)" data-aup="detail-headline-pill">
                {{ aupHeadlineText(detail) }}
              </span>
            </div>
          </div>
          <div v-if="detail.aup.mode === 'mock'" class="alert alert-warning small">
            本地 Mock 模拟结果：来自 127.0.0.1 Mock 服务，不消耗真实积分，不代表真实云端 GPU 验证。
          </div>
          <div v-if="detail.aup.shutdown?.stop_alert || detail.aup.state === 'STOP_FAILED' || aupNeedsAttention(detail)" class="alert alert-danger small" data-aup="shutdown-stop-alert">
            <strong>关闭服务器失败/未确认：</strong>请立即在“AUP 记录/恢复”执行只读恢复检查并确认服务器状态，必要时人工关机；平台不会自动重启。
          </div>
          <div v-if="detail.aup.mode === 'attended_session'" class="small muted" style="margin-top:4px">
            本次推理使用已加载的云端模型，测试在本机执行。积分按开机场次记录，同一场的多个实验共用一笔账。
            <span v-if="detail.aup_status?.generation?.cloud_record_source === 'model_calls_verified_against_batch'">已按请求编号、提示词和回复指纹核对历史调用与批次记录。</span>
          </div>
          <div v-else-if="detail.aup_status?.generation" class="small muted" data-aup="legacy-raw-note" style="margin-top:4px">
            下方“原始云端记录”为旧版原始字段（仅原始记录展示，不代表最终结论；统一结论以上方待核实提示与“统一阶段状态”为准，不以旧字段成功/失败覆盖）。
          </div>
          <div v-if="detail.aup.mode !== 'attended_session' && (detail.aup.state || detail.aup.status)" class="small muted" data-aup="legacy-raw-state" style="margin-top:2px">
            原始云端记录状态（旧版原始字段，仅原始记录展示，不代表最终结论）：{{ detail.aup.state || detail.aup.status }}
          </div>
          <div v-if="detail.aup_status?.generation ? canonicalStatusWarning(detail.aup_status) : detail.aup.partial_failure" class="alert alert-warning small" data-aup="partial-failure">
            <template v-if="detail.aup_status?.generation">
              <strong>{{ canonicalWarningTitle(detail.aup_status) }}：</strong>请求 {{ aupCountText(detail.aup_status.generation.request_count) }} 条 · 云端推理成功 {{ aupCountText(detail.aup_status.generation.cloud_inference_ok_count) }} / 失败 {{ aupCountText(detail.aup_status.generation.cloud_inference_failed_count) }}（仅推理；未核实/缺失不冒充失败）· 测试文件接受 {{ aupCountText(detail.aup_status.generation.accepted_request_count) }} 条 / 失败 {{ aupCountText(detail.aup_status.generation.failed_request_count) }} 条 / 冲突 {{ aupCountText(detail.aup_status.generation.conflict_count) }} 个；{{ detail.aup_status.files_preserved?.text || detail.aup_status.generation.files_preserved_text }}。失败请求不会伪造为成功。
              <div>云端记录：{{ aupStatusText(detail.aup_status.generation.cloud_state) }} · 数据质量 {{ detail.aup_status.generation.cloud_data_quality || '未记录' }} · 缺失记录 {{ aupCountText(detail.aup_status.generation.cloud_missing_record_count) }} / 缺失状态 {{ aupCountText(detail.aup_status.generation.cloud_missing_status_count) }} / 未知 {{ aupCountText(detail.aup_status.generation.cloud_unknown_count) }} / 重复 {{ aupCountText(detail.aup_status.generation.cloud_duplicate_count) }} / 多余记录 {{ aupCountText(detail.aup_status.generation.cloud_excess_record_count) }}</div>
              <div>测试文件完整性：{{ aupStatusText(detail.aup_status.generation.materialization_integrity_state) }} · 可用生成稿 {{ aupCountText(detail.aup_status.generation.available_generated_file_count) }} 个 · 生成稿完整 {{ completenessText(detail.aup_status.generation.generated_files_complete) }} · 核验稿完整 {{ completenessText(detail.aup_status.generation.reviewed_tests_complete) }} · 缺失生成稿 {{ (detail.aup_status.generation.missing_generated_files || []).join('、') || '无' }} · 缺失核验稿 {{ (detail.aup_status.generation.missing_reviewed_files || []).join('、') || '无' }} · 人工修改核验稿（保护不覆盖）{{ (detail.aup_status.generation.reviewed_modified_files || []).join('、') || '无' }}</div>
              <div v-if="detail.aup_status.generation.materialization_recovery_hint">恢复提示：{{ detail.aup_status.generation.materialization_recovery_hint }}</div>
              <div v-if="detail.aup_status.generation.data_completeness === 'incomplete'">数据完整性：incomplete（未核实/未知） · 缺失字段：{{ (detail.aup_status.generation.missing_fields || []).join('、') || '无' }} · 非法字段：{{ (detail.aup_status.generation.invalid_fields || []).join('、') || '无' }} · 矛盾字段：{{ (detail.aup_status.generation.contradiction_fields || detail.aup_status.generation.inconsistent_fields || []).join('、') || '无' }}</div>
            </template>
            <template v-else>
              <strong>部分请求失败：</strong>共 {{ detail.aup.request_count ?? '未获取' }} 条独立请求，云端推理成功 {{ detail.aup.accepted_request_count ?? '未获取' }} 条，失败 {{ detail.aup.failed_request_count ?? '未获取' }} 条；<template v-if="detail.aup.files_preserved_claim ?? (detail.aup_batch?.accepted_files || []).length">已接受请求的测试文件已落盘。</template><template v-else>未生成/未落盘任何可接受测试文件（无成功文件可保留）。</template>失败请求不会伪造为成功。
            </template>
          </div>
          <div v-if="detail.aup.mode === 'attended_session'" class="kv-grid session-facts" data-aup="attended-summary">
            <div class="kv-item"><span class="muted">云端模型 / 提交版本</span><strong>{{ detail.aup.model || detail.run_json?.model || '未获取' }}</strong><code>{{ detail.aup.commit || '未获取' }}</code></div>
            <div class="kv-item"><span class="muted">实测 GPU / 推理精度</span><strong>{{ detail.aup.device || '未获取' }} · {{ detail.aup.dtype || '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">输入 / 输出 Token</span><strong>{{ detail.usage?.prompt_tokens ?? '未获取' }} / {{ detail.usage?.completion_tokens ?? '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">模型上下文上限 / 本次窗口</span><strong>{{ detail.aup.context_limit ?? '未获取' }} / {{ detail.run_json?.context_window ?? '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">云端推理成功 / 请求总数</span><strong>{{ detail.aup.cloud_inference_ok_count ?? '未获取' }} / {{ detail.aup.request_count ?? '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">生成文件数</span><strong>{{ detail.aup.materialized_file_count ?? '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">整场预估 / 余额变化</span><strong>{{ detail.run_json?.cloud_billing?.estimate ?? '未获取' }} / {{ aupBalanceChange(detail.aup.quota?.observed_debit) }}</strong></div>
            <div class="kv-item"><span class="muted">整场实扣</span><strong>{{ detail.aup.quota?.verified_settlement || '未核实，请以官网账单为准' }}</strong></div>
            <div class="kv-item"><span class="muted">手动停机</span><strong class="pill" :class="detail.aup.shutdown?.stop_confirmed ? 'pill-success' : 'pill-warning'">{{ detail.aup.shutdown?.text || '请核实官网状态' }}</strong>
              <span v-if="detail.aup.shutdown?.confirmed_at" class="small">{{ String(detail.aup.shutdown.confirmed_at).replace('T',' ') }}</span>
            </div>
          </div>
          <div v-else class="kv-grid">
            <div class="kv-item"><span class="muted">云端任务 ID（AUP job id）</span><strong class="mono small">{{ detail.aup.aup_job_id || '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">平台任务 ID</span><strong class="mono small">{{ detail.aup.platform_job_id || '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">模型 / revision</span><strong class="small">{{ detail.config?.normalized?.aup_model_name || detail.run_json?.model || '未获取' }}<br />{{ detail.config?.normalized?.aup_model_revision || '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">GPU（预期 / 云端返回）</span><strong>{{ detail.run_json?.aup_gpu_selection || '未获取' }} × {{ detail.run_json?.aup_gpu_count ?? '未获取' }} / {{ detail.aup.environment?.gpu_device || detail.aup.device || '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">推理精度</span><strong>{{ detail.aup.dtype || detail.run_json?.aup_dtype || '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">缓存命中 / 模式</span><strong>{{ (detail.aup.attempts || [])[0]?.cache_mode || '未获取' }}（复用条目 {{ detail.aup.reuse?.count ?? detail.aup.reuse?.reused_count ?? 0 }}）</strong></div>
            <div class="kv-item"><span class="muted">完成 / 总数</span><strong class="num">{{ detail.aup.stats?.ok ?? '未获取' }} / {{ detail.aup.stats?.total ?? detail.aup.request_count ?? '未获取' }}（错误 {{ detail.aup.stats?.error ?? '未获取' }} · 待处理 {{ detail.aup.stats?.pending ?? '未获取' }}）</strong></div>
            <div class="kv-item"><span class="muted">输入 / 输出 Token</span><strong class="num">{{ detail.aup.stats?.input_tokens ?? '未获取' }} / {{ detail.aup.stats?.output_tokens ?? '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">平均输出速度</span><strong class="num">{{ detail.aup.stats?.average_tokens_per_second ?? '未获取' }} tok/s</strong></div>
            <div class="kv-item"><span class="muted">模型加载耗时</span><strong class="num" data-aup="model-load-seconds" :data-timing-state="aupModelLoadState(detail)" :data-timing-source="aupModelLoadSource(detail)">{{ aupModelLoadDisplay(detail) }}</strong></div>
            <div class="kv-item"><span class="muted">峰值显存</span><strong class="num">{{ detail.aup.stats?.peak_vram_allocated_gib ?? '未获取' }}{{ detail.aup.stats?.peak_vram_allocated_gib !== null && detail.aup.stats?.peak_vram_allocated_gib !== undefined ? ' GiB' : '' }}</strong></div>
            <div class="kv-item"><span class="muted">云端运行时间（运行配置）</span><strong>{{ detail.config?.normalized?.aup_runtime_minutes ?? '未获取' }} 分钟 · 任务超时 {{ detail.config?.normalized?.aup_task_timeout_seconds ?? '默认' }} 秒</strong></div>
            <div class="kv-item"><span class="muted">预算占用 / 积分上限</span><strong>上限 {{ detail.aup.budget?.max_credits ?? '未获取' }} · 预计上界 {{ detail.aup.budget?.estimated_upper_bound ?? '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">余额变化（任务前后观测）</span><strong>前 {{ detail.aup.quota?.before ?? '未获取' }} → 后 {{ detail.aup.quota?.after ?? '未获取' }} · 观测扣减 {{ detail.aup.quota?.observed_debit ?? '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">已核实结算（账单/人工）</span><strong>{{ detail.aup.quota?.verified_settlement || '未核实' }}</strong></div>
            <div class="kv-item"><span class="muted">自动关机 / 自动重启</span><strong>{{ detail.aup.shutdown?.auto_shutdown === false ? '已关闭（异常）' : '自动关机开启' }} · {{ detail.aup.shutdown?.auto_restart ? '自动重启开启（异常）' : '自动重启关闭' }}</strong></div>
            <div class="kv-item"><span class="muted">关机确认</span><strong>{{ detail.aup.shutdown?.text || '未获取' }}{{ detail.aup.shutdown?.confirmed_at ? ' · ' + detail.aup.shutdown.confirmed_at : '' }}</strong></div>
            <div class="kv-item" v-if="detail.aup.batch_mode || detail.aup.summary?.batch_mode"><span class="muted">批量模式 / 请求数量</span><strong>{{ (detail.aup.batch_mode || detail.aup.summary?.batch_mode) === 'merged' ? '合并单请求' : '按目标独立请求' }} · {{ detail.aup.request_count ?? detail.aup.summary?.request_count ?? '未获取' }} 条（成功 {{ detail.aup.accepted_request_count ?? detail.aup.summary?.accepted_request_count ?? '未获取' }} / 失败 {{ detail.aup.failed_request_count ?? detail.aup.summary?.failed_request_count ?? '未获取' }}）</strong></div>
            <div class="kv-item" v-if="detail.aup.attention"><span class="muted">任务级待处理（关机失败优先于本地成功）</span><strong class="small" :style="aupNeedsAttention(detail) ? 'color:#b91c1c' : ''">{{ aupNeedsAttention(detail) ? ('需要人工处理：' + (aupAttention(detail).message || '关机未确认')) : (aupAttention(detail).message || '无') }}</strong></div>
            <div class="kv-item"><span class="muted">错误</span><strong class="small">{{ detail.aup.error?.code ? (detail.aup.error.code + '：' + (detail.aup.error.message || '')) : '无' }}</strong></div>
            <div class="kv-item"><span class="muted">恢复建议</span><strong class="small">{{ detail.aup.recovery?.hint || '—' }}</strong></div>
          </div>
          <div v-if="detail.aup.mode !== 'attended_session'" class="small muted" style="margin-top:6px">
            预计费用 ≠ 预算占用 ≠ 余额变化 ≠ 已核实结算；缺失的云端指标统一显示“未获取”，不会伪造数字。云端仅做推理，测试执行/覆盖率/变异/缺陷注入均在本地完成。
          </div>
          <div v-if="detail.aup.mode !== 'attended_session'" class="table-wrap" style="margin-top:10px" data-aup="timing-breakdown">
            <table class="data-table">
              <thead><tr><th>耗时项（分项记录，不互相替代）</th><th>值</th><th>状态</th><th>来源</th><th>说明</th></tr></thead>
              <tbody>
                <tr v-for="row in aupTimingRows(detail)" :key="row.key" :data-timing-key="row.key" :data-timing-state="row.state">
                  <td>{{ row.label }}</td>
                  <td class="num" :data-timing-value="row.display">{{ row.display }}</td>
                  <td>{{ row.state }}</td>
                  <td class="mono small">{{ row.source || '—' }}</td>
                  <td class="small">{{ row.note || '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="detail.aup.mode === 'attended_session' && detail.aup.request_results?.length" class="table-wrap" style="margin-top:10px" data-aup="request-results">
            <table class="data-table">
              <thead><tr><th>请求编号</th><th>云端回复</th><th>输入 Token</th><th>输出 Token</th><th>回复 SHA-256</th></tr></thead>
              <tbody><tr v-for="r in detail.aup.request_results" :key="r.request_id || r.id" :data-request-id="r.request_id || r.id">
                <td>{{ r.request_id || r.id }}</td>
                <td>{{ r.status === 'ok' ? '已收到' : (r.error_kind || '未确认') }}</td>
                <td>{{ r.usage?.prompt_tokens ?? '未获取' }}</td><td>{{ r.usage?.completion_tokens ?? '未获取' }}</td>
                <td class="mono small" :title="r.raw_reply_sha256">{{ r.raw_reply_sha256?.slice(0,12) || '未获取' }}</td>
              </tr></tbody>
            </table>
          </div>
          <div v-else-if="(detail.aup.request_results || []).length" class="table-wrap" style="margin-top:10px" data-aup="request-results">
            <table class="data-table">
              <thead><tr><th>请求 ID</th><th>目标源码</th><th>状态</th><th>复用</th><th>prompt / output SHA-256</th><th>输入/输出 Token</th><th>速度 tok/s</th><th>finish</th><th>错误</th></tr></thead>
              <tbody>
                <tr v-for="r in detail.aup.request_results" :key="r.id" :data-request-id="r.id">
                  <td class="mono small">{{ r.id }}<div class="muted">#{{ r.request_index ?? '—' }}</div></td>
                  <td class="mono small">{{ r.target || (r.targets || []).join(', ') || '—' }}</td>
                  <td><span class="pill" :class="r.status === 'ok' ? 'pill-success' : 'pill-danger'">{{ r.status === 'ok' ? '完成' : (r.status === 'partial_conflict' ? '部分冲突' : (r.status === 'conflict' ? '冲突已跳过' : (r.status === 'cancelled' ? '已取消' : '失败/未完成'))) }}</span></td>
                  <td>{{ r.reused === true ? '复用' : '新推理' }}</td>
                  <td class="mono small">{{ r.prompt_sha256 ? r.prompt_sha256.slice(0, 12) : '—' }} / {{ r.output_sha256 ? r.output_sha256.slice(0, 12) : '—' }}</td>
                  <td class="num">{{ r.input_tokens ?? '未获取' }} / {{ r.output_tokens ?? '未获取' }}</td>
                  <td class="num">{{ r.tokens_per_second ?? '未获取' }}</td>
                  <td>{{ r.finish ?? '未获取' }}</td>
                  <td class="small">{{ r.error ? ((r.error_kind ? r.error_kind + '：' : '') + r.error) : '—' }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <div v-if="detail.aup_batch || detail.aup_batch_requests" class="small" style="margin-top:10px" data-aup="batch-results">
            <strong>批量请求明细：</strong>
            <span v-if="detail.aup_batch">
              模式 {{ detail.aup_batch.batch_mode || detail.aup.batch_mode || '未记录' }} · 请求 {{ detail.aup_batch.request_count ?? '未获取' }} 条 ·
              成功 {{ detail.aup_batch.accepted_request_count ?? '未获取' }} · 失败 {{ detail.aup_batch.failed_request_count ?? '未获取' }} · 冲突 {{ detail.aup_batch.conflict_count ?? 0 }}
              <span v-if="detail.aup_status?.generation?.state === 'all_failed'" class="pill pill-danger">全部失败</span>
              <span v-else-if="detail.aup_batch.partial_failure" class="pill pill-warning">部分失败</span>
            </span>
            <span v-else-if="detail.aup_batch_requests">计划 {{ (detail.aup_batch_requests.requests || []).length }} 条独立请求</span>
            <div v-if="detail.aup_batch?.conflicts?.length" style="margin-top:4px">
              <div v-for="(c, i) in detail.aup_batch.conflicts" :key="i" class="small" style="color:#b45309">
                冲突：请求 {{ c.request_id || c.requestId || '—' }} · 目标 {{ c.target || '—' }} · {{ c.file || c.path || '—' }} · {{ c.reason || c.message || '' }}（已保留先到文件，不覆盖）
              </div>
            </div>
            <div v-if="(detail.aup_batch_requests?.requests || []).length" style="margin-top:4px">
              <div v-for="(req, i) in detail.aup_batch_requests.requests" :key="i" class="small mono">
                {{ req.request_id }} · 目标 {{ req.target || (req.targets || []).join(', ') }} · 独立提示词
              </div>
            </div>
          </div>
          <div v-if="detail.aup_status" class="small" style="margin-top:10px" data-aup="canonical-status">
            <div>
              <strong>统一阶段状态（v3.5.0，schema {{ detail.aup_status.schema_version || '3.5.0' }}）：</strong>
              <span class="pill" :class="canonicalStatusTone(detail.aup_status)">
                {{ detail.aup_status.generation?.state_label || detail.aup_status.generation?.state || '未记录' }}
              </span>
              <span style="margin-left:6px">{{ detail.aup_status.files_preserved?.text || detail.aup_status.generation?.files_preserved_text || '未生成/未落盘任何可接受测试文件' }}</span>
            </div>
            <div v-if="detail.aup_status.generation" class="muted" style="margin-top:2px" data-aup="canonical-counts">
              请求总数 {{ aupCountText(detail.aup_status.generation.request_count) }} · 云端推理成功 {{ aupCountText(detail.aup_status.generation.cloud_inference_ok_count) }} / 失败 {{ aupCountText(detail.aup_status.generation.cloud_inference_failed_count) }} · 测试文件接受 {{ aupCountText(detail.aup_status.generation.accepted_request_count) }} / 失败 {{ aupCountText(detail.aup_status.generation.failed_request_count) }} / 冲突 {{ aupCountText(detail.aup_status.generation.conflict_count) }} · 已落盘 {{ aupCountText(detail.aup_status.generation.materialized_file_count) }}
            </div>
            <div v-if="detail.aup_status.outcome" style="margin-top:2px" data-aup="outcome-state">
              <strong>最终结果：</strong>
              <span class="pill" :class="outcomeTone(detail.aup_status.outcome.state)">{{ detail.aup_status.outcome.label || aupOutcomeText(detail.aup_status.outcome.state) }}</span>
              <span class="muted" style="margin-left:6px">state: {{ detail.aup_status.outcome.state || '未记录' }} · 测试执行：{{ aupStatusText(detail.aup_status.stages?.test_execution?.status) }}{{ detail.aup_status.stages?.test_execution?.data_quality ? '（数据质量 ' + detail.aup_status.stages.test_execution.data_quality + '）' : '' }}</span>
            </div>
            <div class="muted" style="margin-top:2px">云端推理成功 ≠ 测试文件接受 ≠ 文件落盘 ≠ 本地测试通过；未进入阶段显示未执行/未评估/未记录。</div>
            <div v-if="detail.aup_status.generation" class="muted" style="margin-top:2px" data-aup="cloud-quality">
              云端请求记录：{{ aupStatusText(detail.aup_status.generation.cloud_state) }} · 数据质量 {{ detail.aup_status.generation.cloud_data_quality || '未记录' }} · 完整 {{ completenessText(detail.aup_status.generation.cloud_complete) }} · 声明 {{ aupCountText(detail.aup_status.generation.cloud_declared_count) }} 条 / 实际记录 {{ aupCountText(detail.aup_status.generation.cloud_recorded_count) }} 条 · 成功 {{ aupCountText(detail.aup_status.generation.cloud_ok_count) }} / 失败 {{ aupCountText(detail.aup_status.generation.cloud_failed_count) }} / 取消 {{ aupCountText(detail.aup_status.generation.cloud_cancelled_count) }} / 超时 {{ aupCountText(detail.aup_status.generation.cloud_timeout_count) }} / 待处理 {{ aupCountText(detail.aup_status.generation.cloud_pending_count) }} / 未知 {{ aupCountText(detail.aup_status.generation.cloud_unknown_count) }} / 缺失状态 {{ aupCountText(detail.aup_status.generation.cloud_missing_status_count) }} / 缺失记录 {{ aupCountText(detail.aup_status.generation.cloud_missing_record_count) }} / 重复 {{ aupCountText(detail.aup_status.generation.cloud_duplicate_count) }} / 多余 {{ aupCountText(detail.aup_status.generation.cloud_excess_record_count) }} / 缺 ID {{ aupCountText(detail.aup_status.generation.cloud_missing_id_count) }}
            </div>
            <div v-if="detail.aup_status.generation" class="muted" style="margin-top:2px" data-aup="materialization-integrity">
              测试文件完整性：{{ aupStatusText(detail.aup_status.generation.materialization_integrity_state) }} · 生成稿完整 {{ completenessText(detail.aup_status.generation.generated_files_complete) }} · 核验稿完整 {{ completenessText(detail.aup_status.generation.reviewed_tests_complete) }} · 可用生成稿 {{ aupCountText(detail.aup_status.generation.available_generated_file_count) }} 个 · 本次写入 {{ aupCountText(detail.aup_status.generation.written_file_count) }} 个 · 缺失生成稿 {{ (detail.aup_status.generation.missing_generated_files || []).join('、') || '无' }} · 缺失核验稿 {{ (detail.aup_status.generation.missing_reviewed_files || []).join('、') || '无' }} · 人工修改核验稿（保护不覆盖）{{ (detail.aup_status.generation.reviewed_modified_files || []).join('、') || '无' }}<span v-if="detail.aup_status.generation.materialization_recovery_hint"> · 恢复提示：{{ detail.aup_status.generation.materialization_recovery_hint }}</span><span v-if="detail.recovery?.execution_blocked" style="color:#b91c1c"> · 本地测试执行已阻止：{{ detail.recovery.execution_block_reason || '测试文件材料化不完整' }}</span>
            </div>
            <div v-if="detail.aup_status.generation?.data_completeness === 'incomplete'" class="muted" style="margin-top:2px" data-aup="data-incomplete">
              数据完整性：incomplete（未核实/未知） · 缺失字段：{{ (detail.aup_status.generation.missing_fields || []).join('、') || '无' }} · 非法字段：{{ (detail.aup_status.generation.invalid_fields || []).join('、') || '无' }} · 矛盾字段：{{ (detail.aup_status.generation.contradiction_fields || detail.aup_status.generation.inconsistent_fields || []).join('、') || '无' }}
            </div>
            <div class="table-wrap" style="margin-top:6px">
              <table class="data-table">
                <thead><tr><th>阶段</th><th>状态</th><th>说明</th></tr></thead>
                <tbody>
                  <tr v-for="row in (detail.aup_stage_rows || [])" :key="row.key" :data-stage="row.key">
                    <td>{{ row.label }}</td>
                    <td><span class="pill" :class="['failed'].includes(row.status) ? 'pill-danger' : (['ok', 'succeeded', 'confirmed', 'measured'].includes(row.status) ? 'pill-success' : 'pill-muted')">{{ aupStatusText(row.status) }}</span></td>
                    <td>{{ row.detail }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="(detail.aup_status.requests || []).length" class="table-wrap" style="margin-top:6px">
              <table class="data-table">
                <thead><tr><th>请求 ID</th><th>目标源码</th><th>允许输出路径</th><th>云端推理</th><th>格式解析</th><th>目标/路径校验</th><th>冲突检查</th><th>测试文件落盘</th><th>最终处理</th><th>失败阶段 / 原因 / 恢复提示</th></tr></thead>
                <tbody>
                  <tr v-for="r in detail.aup_status.requests" :key="r.request_id" :data-request-id="r.request_id">
                    <td class="mono small">{{ r.request_id }}<div class="muted">解析: {{ r.format_parse?.mode || '未记录' }}{{ r.format_parse?.recovered ? '（严格恢复）' : '' }}</div></td>
                    <td class="mono small">{{ r.target || '—' }}</td>
                    <td class="mono small">{{ r.expected_path || '—' }}<div v-if="(r.declared_paths || []).length" class="muted">模型声明: {{ r.declared_paths.join(', ') }}</div></td>
                    <td>{{ aupStatusText(r.cloud_inference?.status) }}</td>
                    <td>{{ aupStatusText(r.format_parse?.status) }}</td>
                    <td>{{ aupStatusText(r.target_path_validation?.status) }}</td>
                    <td>{{ aupStatusText(r.conflict_check?.status) }}</td>
                    <td>{{ aupStatusText(r.materialization?.status) }}<div v-if="(r.accepted_files || []).length" class="mono muted">{{ r.accepted_files.join(', ') }}</div><div v-if="(r.materialization?.missing_generated_files || []).length" class="muted">缺失生成稿：{{ r.materialization.missing_generated_files.join('、') }}</div><div v-if="(r.materialization?.missing_reviewed_files || []).length" class="muted">缺失核验稿：{{ r.materialization.missing_reviewed_files.join('、') }}</div><div v-if="(r.materialization?.reviewed_modified_files || []).length" class="muted">人工修改核验稿（不覆盖）：{{ r.materialization.reviewed_modified_files.join('、') }}</div><div v-if="r.materialization?.recovery_hint" class="muted">恢复提示：{{ r.materialization.recovery_hint }}</div></td>
                    <td>{{ aupFinalText(r.final_state) }}</td>
                    <td class="small">
                      <div v-if="r.failure_stage"><strong>{{ r.failure_stage }}</strong></div>
                      <div v-if="r.reason">{{ r.reason }}</div>
                      <div v-if="r.recovery_hint" class="muted">恢复提示：{{ r.recovery_hint }}</div>
                      <span v-if="!r.failure_stage && !r.reason" class="muted">—</span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div v-if="(detail.aup_status.requests || []).some(r => r.failure_stage || r.reason || (r.conflicts || []).length)" style="margin-top:6px" data-aup="failed-requests">
              <div v-for="r in (detail.aup_status.requests || []).filter(r => r.failure_stage || r.reason || (r.conflicts || []).length)" :key="r.request_id" class="alert alert-warning small" style="margin-top:4px" :data-failed-request-id="r.request_id">
                <strong>请求 {{ r.request_id }} · 目标 {{ r.target || '—' }} · 平台允许输出 {{ r.expected_path || '—' }} · 失败阶段：{{ r.failure_stage || '未记录' }}</strong>
                <div v-if="r.declared_paths?.length">模型声明路径：{{ r.declared_paths.join('、') }}（不信任模型自行声明路径作为最终落盘路径）</div>
                <div v-if="r.reason">原因：{{ r.reason }}</div>
                <div v-if="r.recovery_hint">恢复提示：{{ r.recovery_hint }}</div>
                <div v-for="(c, ci) in (r.conflicts || [])" :key="ci">冲突：{{ c.kind || 'conflict' }} · {{ c.path || c.file || '—' }} · {{ c.reason || '' }}<span v-if="c.winner_request_id">（先到/已有请求 {{ c.winner_request_id }}，不覆盖）</span></div>
              </div>
            </div>
          </div>
          <details v-if="(detail.aup.events || []).length" class="advanced" style="margin-top:10px">
            <summary>AUP 云端阶段事件（最近 {{ detail.aup.events.length }} 条）</summary>
            <pre class="code-viewer">{{ detail.aup.events.map(e => `${e.t || ''} ${e.type || ''} ${e.event || ''} ${e.job_id || ''}`).join('\n') }}</pre>
          </details>
        </div>

        <div v-else-if="detail.aup_status" class="card" style="margin-top:14px;box-shadow:none" data-aup="experiment-details">
          <div class="card-header">
            <h3 class="card-title">AUP 统一阶段状态（v3.5.0，schema {{ detail.aup_status.schema_version || '3.5.0' }}；无旧版 aup_execution.json 原始摘要）</h3>
            <div class="btn-row">
              <span class="pill" :class="canonicalStatusTone(detail.aup_status)" data-aup="detail-headline-pill">{{ aupHeadlineText(detail) }}</span>
            </div>
          </div>
          <div v-if="canonicalStatusWarning(detail.aup_status)" class="alert alert-warning small" data-aup="partial-failure">
            <strong>{{ canonicalWarningTitle(detail.aup_status) }}：</strong>请求 {{ aupCountText(detail.aup_status.generation?.request_count) }} 条 · 云端推理成功 {{ aupCountText(detail.aup_status.generation?.cloud_inference_ok_count) }} / 失败 {{ aupCountText(detail.aup_status.generation?.cloud_inference_failed_count) }}（仅推理；未核实/缺失不冒充失败）· 测试文件接受 {{ aupCountText(detail.aup_status.generation?.accepted_request_count) }} 条 / 失败 {{ aupCountText(detail.aup_status.generation?.failed_request_count) }} 条 / 冲突 {{ aupCountText(detail.aup_status.generation?.conflict_count) }} 个；{{ detail.aup_status.files_preserved?.text || detail.aup_status.generation?.files_preserved_text }}。失败请求不会伪造为成功。
            <div>云端记录：{{ aupStatusText(detail.aup_status.generation?.cloud_state) }} · 数据质量 {{ detail.aup_status.generation?.cloud_data_quality || '未记录' }} · 缺失记录 {{ aupCountText(detail.aup_status.generation?.cloud_missing_record_count) }} / 缺失状态 {{ aupCountText(detail.aup_status.generation?.cloud_missing_status_count) }} / 未知 {{ aupCountText(detail.aup_status.generation?.cloud_unknown_count) }}</div>
            <div>测试文件完整性：{{ aupStatusText(detail.aup_status.generation?.materialization_integrity_state) }} · 缺失生成稿 {{ (detail.aup_status.generation?.missing_generated_files || []).join('、') || '无' }} · 缺失核验稿 {{ (detail.aup_status.generation?.missing_reviewed_files || []).join('、') || '无' }} · 人工修改核验稿（保护不覆盖）{{ (detail.aup_status.generation?.reviewed_modified_files || []).join('、') || '无' }}<span v-if="detail.aup_status.generation?.materialization_recovery_hint"> · 恢复提示：{{ detail.aup_status.generation.materialization_recovery_hint }}</span></div>
          </div>
          <div v-if="detail.recovery?.execution_blocked" class="alert alert-warning small" data-aup="execution-blocked">
            <strong>本地测试执行已阻止：</strong>{{ detail.recovery.execution_block_reason || '测试文件材料化不完整' }}（恢复前不会执行本地测试，也不会宣称为成功）
          </div>
          <div class="small" data-aup="canonical-status">
            <div>
              <span class="pill" :class="canonicalStatusTone(detail.aup_status)">
                {{ detail.aup_status.generation?.state_label || detail.aup_status.generation?.state || '未记录' }}
              </span>
              <span style="margin-left:6px">{{ detail.aup_status.files_preserved?.text || detail.aup_status.generation?.files_preserved_text || '未生成/未落盘任何可接受测试文件' }}</span>
            </div>
            <div v-if="detail.aup_status.outcome" style="margin-top:2px" data-aup="outcome-state">
              <strong>最终结果：</strong>
              <span class="pill" :class="outcomeTone(detail.aup_status.outcome.state)">{{ detail.aup_status.outcome.label || aupOutcomeText(detail.aup_status.outcome.state) }}</span>
              <span class="muted" style="margin-left:6px">state: {{ detail.aup_status.outcome.state || '未记录' }} · 测试执行：{{ aupStatusText(detail.aup_status.stages?.test_execution?.status) }}{{ detail.aup_status.stages?.test_execution?.data_quality ? '（数据质量 ' + detail.aup_status.stages.test_execution.data_quality + '）' : '' }}</span>
            </div>
            <div class="muted" style="margin-top:2px" data-aup="canonical-counts">
              请求总数 {{ aupCountText(detail.aup_status.generation?.request_count) }} · 云端推理成功 {{ aupCountText(detail.aup_status.generation?.cloud_inference_ok_count) }} / 失败 {{ aupCountText(detail.aup_status.generation?.cloud_inference_failed_count) }} · 测试文件接受 {{ aupCountText(detail.aup_status.generation?.accepted_request_count) }} / 失败 {{ aupCountText(detail.aup_status.generation?.failed_request_count) }} / 冲突 {{ aupCountText(detail.aup_status.generation?.conflict_count) }} · 已落盘 {{ aupCountText(detail.aup_status.generation?.materialized_file_count) }}
            </div>
            <div class="muted" style="margin-top:2px" data-aup="cloud-quality">
              云端请求记录：{{ aupStatusText(detail.aup_status.generation?.cloud_state) }} · 数据质量 {{ detail.aup_status.generation?.cloud_data_quality || '未记录' }} · 完整 {{ completenessText(detail.aup_status.generation?.cloud_complete) }} · 声明 {{ aupCountText(detail.aup_status.generation?.cloud_declared_count) }} 条 / 实际记录 {{ aupCountText(detail.aup_status.generation?.cloud_recorded_count) }} 条 · 成功 {{ aupCountText(detail.aup_status.generation?.cloud_ok_count) }} / 失败 {{ aupCountText(detail.aup_status.generation?.cloud_failed_count) }} / 取消 {{ aupCountText(detail.aup_status.generation?.cloud_cancelled_count) }} / 超时 {{ aupCountText(detail.aup_status.generation?.cloud_timeout_count) }} / 待处理 {{ aupCountText(detail.aup_status.generation?.cloud_pending_count) }} / 未知 {{ aupCountText(detail.aup_status.generation?.cloud_unknown_count) }} / 缺失状态 {{ aupCountText(detail.aup_status.generation?.cloud_missing_status_count) }} / 缺失记录 {{ aupCountText(detail.aup_status.generation?.cloud_missing_record_count) }} / 重复 {{ aupCountText(detail.aup_status.generation?.cloud_duplicate_count) }} / 多余 {{ aupCountText(detail.aup_status.generation?.cloud_excess_record_count) }}
            </div>
            <div class="muted" style="margin-top:2px" data-aup="materialization-integrity">
              测试文件完整性：{{ aupStatusText(detail.aup_status.generation?.materialization_integrity_state) }} · 生成稿完整 {{ completenessText(detail.aup_status.generation?.generated_files_complete) }} · 核验稿完整 {{ completenessText(detail.aup_status.generation?.reviewed_tests_complete) }} · 可用生成稿 {{ aupCountText(detail.aup_status.generation?.available_generated_file_count) }} 个 · 本次写入 {{ aupCountText(detail.aup_status.generation?.written_file_count) }} 个 · 缺失生成稿 {{ (detail.aup_status.generation?.missing_generated_files || []).join('、') || '无' }} · 缺失核验稿 {{ (detail.aup_status.generation?.missing_reviewed_files || []).join('、') || '无' }} · 人工修改核验稿（保护不覆盖）{{ (detail.aup_status.generation?.reviewed_modified_files || []).join('、') || '无' }}<span v-if="detail.aup_status.generation?.materialization_recovery_hint"> · 恢复提示：{{ detail.aup_status.generation.materialization_recovery_hint }}</span>
            </div>
            <div v-if="detail.aup_status.generation?.data_completeness === 'incomplete'" class="muted" style="margin-top:2px" data-aup="data-incomplete">
              数据完整性：incomplete（未核实/未知） · 缺失字段：{{ (detail.aup_status.generation.missing_fields || []).join('、') || '无' }} · 非法字段：{{ (detail.aup_status.generation.invalid_fields || []).join('、') || '无' }} · 矛盾字段：{{ (detail.aup_status.generation.contradiction_fields || detail.aup_status.generation.inconsistent_fields || []).join('、') || '无' }}
            </div>
            <div class="muted" style="margin-top:2px">云端推理成功 ≠ 测试文件接受 ≠ 文件落盘 ≠ 本地测试通过；未进入阶段显示未执行/未评估/未记录。</div>
            <div v-if="(detail.aup_status.requests || []).some(r => r.failure_stage || r.reason || (r.conflicts || []).length || (r.materialization?.missing_generated_files || []).length || (r.materialization?.missing_reviewed_files || []).length)" style="margin-top:6px" data-aup="failed-requests">
              <div v-for="r in detail.aup_status.requests.filter(r => r.failure_stage || r.reason || (r.conflicts || []).length || (r.materialization?.missing_generated_files || []).length || (r.materialization?.missing_reviewed_files || []).length)" :key="r.request_id" class="alert alert-warning small" style="margin-top:4px" :data-failed-request-id="r.request_id">
                <strong>请求 {{ r.request_id }} · 目标 {{ r.target || '—' }} · 平台允许输出 {{ r.expected_path || '—' }} · 最终处理：{{ aupFinalText(r.final_state) }} · 失败阶段：{{ r.failure_stage || '未记录' }}</strong>
                <div v-if="r.declared_paths?.length">模型声明路径：{{ r.declared_paths.join('、') }}（不信任模型自行声明路径作为最终落盘路径）</div>
                <div v-if="r.reason">原因：{{ r.reason }}</div>
                <div v-if="(r.materialization?.missing_generated_files || []).length">缺失生成稿：{{ r.materialization.missing_generated_files.join('、') }}</div>
                <div v-if="(r.materialization?.missing_reviewed_files || []).length">缺失核验稿：{{ r.materialization.missing_reviewed_files.join('、') }}</div>
                <div v-if="(r.materialization?.reviewed_modified_files || []).length">人工修改核验稿（保护不覆盖）：{{ r.materialization.reviewed_modified_files.join('、') }}</div>
                <div v-if="r.recovery_hint">恢复提示：{{ r.recovery_hint }}</div>
                <div v-for="(c, ci) in (r.conflicts || [])" :key="ci">冲突：{{ c.kind || 'conflict' }} · {{ c.path || c.file || '—' }} · {{ c.reason || '' }}<span v-if="c.winner_request_id">（先到/已有请求 {{ c.winner_request_id }}，不覆盖）</span></div>
              </div>
            </div>
          </div>
        </div>
          </details>
          <details v-if="detail.scorecard" class="report-fold">
            <summary>指标口径与证据</summary>
          <div v-if="detail.scorecard" class="card" style="margin-top:16px;box-shadow:none">
            <div class="card-header"><h4 class="card-title">指标口径与状态说明</h4></div>
            <div class="tool-status">
              <span v-for="(st, key) in detail.metric_states || {}" :key="key" class="pill" :class="metricStateClass(st)">
                {{ metricStateTitle(key) }}：{{ key === 'mutation' && mutationSkip ? '已跳过' : stateLabel(st) }}
              </span>
            </div>
            <div v-if="metricDetailRows.length" class="muted small" style="margin-top:8px">
              <div v-for="row in metricDetailRows" :key="row.key">
                <strong>{{ row.title }}</strong>：{{ row.state }} · 来源 {{ row.source || '未记录' }} · 阶段 {{ row.stage || '—' }}
                <span v-if="row.reason"> · 原因 {{ row.reason }}</span>
                <span v-if="row.cacheUsed"> · 使用缓存</span>
              </div>
            </div>
            <div class="muted small" style="margin-top:8px">
              缺失指标显示“未测得/已跳过/未执行/不适用/解析失败”，不显示为 0；多模块与多份报告按用例身份/报告去重聚合，原始报告链接见“覆盖率 / 变异 / 报告”页。
            </div>
          </div>
          </details>
        </div>

        <!-- 测试代码 -->
        <div v-if="tab === 'tests'">
          <TestFindings :quality="detail.draft_review" title="当前生成稿" />
          <TestFindings :quality="detail.edited_review" title="已保存的人工修改稿" />
          <div v-if="detail.reviewed_tests_missing" class="alert alert-warning small" style="margin-bottom:8px" data-aup="reviewed-copy-missing">
            <strong>核验稿副本缺失（未完成恢复/幂等复用）：</strong>{{ detail.reviewed_tests_recovery_hint || 'reviewed_tests/ 缺失或为空；当前展示的是生成稿副本，请检查并恢复核验稿。' }}
            <div v-if="(detail.missing_reviewed_files || detail.aup_status?.generation?.missing_reviewed_files || []).length">缺失核验稿：{{ (detail.missing_reviewed_files || detail.aup_status?.generation?.missing_reviewed_files || []).join('、') }}（已保留其他可用文件，不会自动重建或覆盖人工核验稿）</div>
            <div v-if="detail.recovery?.execution_blocked">本地测试执行已阻止：{{ detail.recovery.execution_block_reason || '测试文件材料化不完整' }}</div>
          </div>
          <div class="tabs">
            <button class="tab-btn" :class="{ active: testView === 'generated' }" @click="testView = 'generated'">{{ detail.run_json?.offline_recovery ? '恢复稿（只读）' : '模型原稿（只读）' }}</button>
            <button class="tab-btn" :class="{ active: testView === 'reviewed' }" @click="testView = 'reviewed'">
              人工修改稿 <span v-if="detail.has_reviewed_diff" class="pill pill-warning">有修改</span>
            </button>
            <button class="tab-btn" :class="{ active: testView === 'executed' }" @click="testView = 'executed'">实际执行稿</button>
          </div>
          <div class="split-2">
            <div class="file-list" style="max-height:420px">
              <button type="button" v-for="f in currentTests" :key="f.path" class="file-row file-choice"
                :class="{ active: testFile === f.path }" :aria-pressed="testFile === f.path" @click="testFile=f.path">
                <span class="mono">{{ f.path }}</span>
                <span v-if="testView==='reviewed' && drafts?.has(f.path)" class="pill pill-warning">未保存</span>
                <span v-if="detail.executed_versions?.[f.path]" class="pill pill-primary">{{ detail.executed_versions[f.path] }}</span>
              </button>
              <div v-if="!currentTests.length" class="empty small">
                {{ testView === 'executed' ? '尚未执行测试，没有实际执行稿。' : '没有测试文件。' }}
              </div>
            </div>
            <div style="min-width:0">
              <div v-if="testView === 'reviewed'" class="btn-row" style="margin-bottom:8px">
                <span class="muted small">切换页面会保留修改，刷新或关闭标签页前请保存。原稿和已执行稿保持不变。</span>
                <button v-if="pendingReviews" class="btn btn-sm" :disabled="savingTests" @click="discardReviews">放弃未保存的修改</button>
                <button class="btn btn-sm btn-primary" :disabled="!currentTests.length || savingTests || !!reviewConflict" @click="saveReviewed">
                  {{ savingTests ? '保存中…' : '保存核验稿' }}
                </button>
              </div>
              <div v-else class="muted small" style="margin-bottom:8px">
                {{ testView === 'generated' ? '模型原稿（generated_tests）只读；如需修改请切到人工修改稿。' : '本轮实际执行的文件快照（executed_tests）只读。' }}
              </div>
              <div v-if="reviewConflict && testView==='reviewed'" role="alert" class="alert alert-warning">
                磁盘上的核验稿已更新。请先复制你的修改，再放弃旧草稿并核对新版本。
                <details v-for="[name, edit] of drafts" :key="name"><summary>{{name}} 的未保存内容</summary><pre class="code-viewer">{{edit.content}}</pre></details>
              </div>
              <div v-if="previewOnly" role="status" class="alert alert-warning">文件过长或编码无法完整读取，仅展示预览。为保留原文件，此处禁止编辑预览内容。</div>
              <textarea v-if="testView === 'reviewed'" class="textarea mono" style="min-height:400px"
                :aria-label="'编辑核验稿 '+testFile" v-model="reviewContent" :readonly="!!reviewConflict" :disabled="!testFile || savingTests || previewOnly"></textarea>
              <div v-else-if="highlighted" class="source-focus">
                <div class="muted small">已定位到第 {{ codeTarget.line }} 行</div>
                <pre class="code-viewer">{{ highlighted.before }}<mark ref="sourceMark" tabindex="-1" data-testid="finding-line">{{ highlighted.line }}</mark>{{ highlighted.after }}</pre>
              </div>
              <pre v-else class="code-viewer">{{ currentTestContent }}</pre>
            </div>
          </div>
        </div>

        <!-- 执行阶段与日志 -->
        <div v-if="tab === 'execution'">
          <div class="grid-4">
            <div v-for="s in detail.stages || []" :key="s.key" class="kpi-card">
              <div class="kpi-label">{{ s.title }}</div>
              <div class="kpi-value" style="font-size:16px">{{ s.diagnosis || s.status }}</div>
              <div v-if="s.key === 'mutation' && mutationSkip" class="kpi-sub">{{ mutationSkip }}</div>
              <div v-else class="kpi-sub">退出码 {{ s.exit_code ?? '—' }} · {{ fmtSeconds(s.wall_seconds) }}</div>
              <div class="kpi-sub" v-for="r in s.subtest_reports" :key="r.xml_sha256">
                JUnit 汇总 {{ r.declared_tests }}，已核对 {{ r.parent_tests }} 个主用例和 {{ r.passed_subtests }} 个通过的子测试。
              </div>
              <div v-if="s.detail && !(s.key === 'mutation' && mutationSkip)" class="small muted" style="margin-top:4px">{{ s.detail }}</div>
            </div>
          </div>
          <div v-if="!(detail.stages || []).length" class="alert alert-warning">尚未执行：没有阶段记录。可在“操作”页执行原始稿件或核验稿。</div>
          <div class="tabs" style="margin-top:14px">
            <button v-for="k in logKeys" :key="k" class="tab-btn" :class="{ active: logKey === k }" @click="logKey = k">
              {{ phaseLabel(k) }}日志
            </button>
          </div>
          <pre class="code-viewer" tabindex="-1" ref="selectedLog" data-testid="selected-log" style="max-height:420px">{{ detail.logs?.[logKey] || '该阶段没有日志（可能未执行或已跳过）。' }}</pre>
          <details class="advanced">
            <summary>提示词快照（{{ promptChars(detail.prompt_preview) }} 字符）</summary>
            <pre class="code-viewer">{{ detail.prompt_preview || '无' }}</pre>
          </details>
          <details class="advanced">
            <summary>需求正文</summary>
            <pre class="code-viewer" style="white-space:pre-wrap">{{ detail.requirements_text || '无' }}</pre>
          </details>
        </div>

        <!-- 质量证据与报告 -->
        <div v-if="tab === 'quality'">
          <div v-if="(detail.mutation_tools || []).length" class="card" style="box-shadow:none">
            <div class="card-header"><h4 class="card-title">变异测试（按工具分别展示）</h4></div>
            <div class="table-wrap">
              <table class="data-table">
                <thead><tr><th>工具</th><th>有效杀死率</th><th>有效分母</th><th>杀死</th><th>存活</th><th>未覆盖</th><th>超时</th><th>可疑</th><th>跳过</th><th>其他状态</th><th>其他未判定</th><th>总数</th></tr></thead>
                <tbody>
                  <tr v-for="t in detail.mutation_tools" :key="t.tool" :data-mutation-tool="t.tool">
                    <td><strong>{{ t.tool }}</strong></td>
                    <td class="num" data-mutation-field="effective_rate"><strong>{{ pct(t.effective_rate) }}</strong></td>
                    <td class="num" data-mutation-field="effective_denominator">{{ t.effective_denominator ?? '—' }}</td>
                    <td class="num" data-mutation-field="killed">{{ t.killed ?? '—' }}</td>
                    <td class="num" data-mutation-field="survived">{{ t.survived ?? '—' }}</td>
                    <td class="num" data-mutation-field="no_coverage">{{ t.no_coverage ?? '—' }}</td>
                    <td class="num" data-mutation-field="timeout">{{ t.timeout ?? '—' }}</td>
                    <td class="num" data-mutation-field="suspicious">{{ t.suspicious ?? '—' }}</td>
                    <td class="num" data-mutation-field="skipped">{{ t.skipped ?? '—' }}</td>
                    <td class="small" data-mutation-field="other_statuses" :title="JSON.stringify(t.raw_statuses || {})">{{ mutationOtherText(t) }}</td>
                    <td class="num" data-mutation-field="undetermined">{{ t.undetermined ?? '—' }}</td>
                    <td class="num" data-mutation-field="total">{{ t.total ?? '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <div class="muted small" style="margin-top:8px">
              有效杀死率 = 杀死数 ÷（杀死数 + 存活数）。未覆盖、超时和其他未判定项不计入分母。可疑和跳过已包含在其他未判定中。没有有效分母时显示“—”。
            </div>
          </div>
          <div v-else class="alert alert-warning">
            变异测试状态：{{ mutationText(detail) }}
            {{ !mutationSkip && detail.run_json?.framework ? `（当前框架 ${detail.run_json.framework} 对应工具见能力矩阵）` : '' }}
          </div>
          <div v-if="(detail.native_reports || []).length" class="card" style="box-shadow:none">
            <div class="card-header"><h4 class="card-title">原生报告与执行汇总</h4></div>
            <div class="btn-row">
              <a v-for="r in detail.native_reports" :key="r.path" class="btn btn-sm"
                :href="api.artifactUrl(detail.name, r.path, runsDir)" target="_blank">{{ r.label }}</a>
            </div>
          </div>
          <div class="card" style="box-shadow:none" v-if="detail.quality_markdown">
            <div class="small" data-testid="metric-basis" v-if="detail.static_tests?.static_assertions != null || detail.scorecard?.line_total">
              <p v-if="detail.scorecard?.line_total">覆盖范围为{{ coverageScope(detail.scorecard) }}。项目覆盖贡献按项目源码另行核算，分母可能不同。</p>
              <p v-if="detail.static_tests?.static_test_blocks">执行稿有 {{ detail.static_tests.static_assertions }} 个静态断言，按 {{ detail.static_tests.static_test_blocks }} 个静态测试块估算，每块 {{ detail.static_tests.static_assertions_per_block }} 个断言。参数化展开后，运行条目可能更多。</p>
              <p v-if="detail.quality_markdown.includes('断言数／每用例')">历史报告的“每用例”用静态断言数除以全部执行用例数，分母可能包含原项目测试，无法反映实际执行的断言次数。</p>
            </div>
            <div class="markdown-body" v-html="renderMarkdown(detail.quality_markdown)"></div>
          </div>
          <details class="report-fold" v-if="!reportPair && detail.comparison_markdown">
            <summary>历史对比报告</summary>
            <div class="markdown-body" v-html="renderMarkdown(detail.comparison_markdown)"></div>
          </details>
          <div class="card" style="box-shadow:none" v-if="detail.defect_markdown">
            <div class="card-header"><h4 class="card-title">缺陷注入</h4></div>
            <div class="markdown-body" v-html="renderMarkdown(detail.defect_markdown)"></div>
          </div>
        </div>

        <!-- 模型调用记录 -->
        <div v-if="tab === 'modelcalls'">
          <div v-if="callStats.warning" class="alert alert-warning small" role="status">{{ callStats.warning }}</div>
          <div class="kv-grid" style="margin-bottom:12px">
            <div class="kv-item"><span class="muted">{{ callStats.warning ? '可读调用记录' : '留存调用记录' }}</span><strong class="num">{{ callStats.count }} 次，失败 {{ callStats.failed }} 次</strong></div>
            <div class="kv-item"><span class="muted">请求 Token（prompt / completion / total）</span>
              <strong class="num">{{ detail.usage?.prompt_tokens ?? '—' }} / {{ detail.usage?.completion_tokens ?? '—' }} / {{ detail.usage?.total_tokens ?? '—' }}</strong></div>
            <div class="kv-item"><span class="muted">推理 Token / 缓存命中 Token</span>
              <strong class="num">{{ detail.usage?.reasoning_tokens ?? '—' }} / {{ detail.usage?.cached_tokens ?? '—' }}</strong></div>
            <div class="kv-item"><span class="muted">成本口径</span><strong>{{ detail.usage?.cost?.knowledge || costKnowledgeText(detail.model_calls?.calls?.[0]) }}</strong></div>
          </div>
          <div v-if="lifetimeCalls" class="small muted">{{ lifetimeCalls }}</div>
          <div v-if="detail.model_calls?.count > detail.model_calls?.calls?.length" class="small muted" data-testid="call-window">
            以下仅展示最近 {{ detail.model_calls.calls.length }} 条，共{{ callStats.warning ? '可读' : '留存' }} {{ detail.model_calls.count }} 条。
          </div>
          <div v-if="!callStats.warning && !(detail.model_calls?.calls || []).length" class="empty">暂无模型调用记录（例如外部模型回复回放或尚未调用模型）。</div>
          <div v-for="c in detail.model_calls?.calls || []" :key="c.call_id" class="call-card" :class="{ bad: c.status !== 'ok' }">
            <div class="list-row">
              <div>
                <strong>{{ c.phase }}</strong> <span class="pill" :class="c.status === 'ok' ? 'pill-success' : 'pill-danger'">{{ c.status }}</span>
                <span v-if="c.error_kind" class="pill pill-danger">{{ c.error_kind }}</span>
                <span v-if="c.ambiguous" class="pill pill-warning">结果不明确 / 不自动重发</span>
                <span class="muted small" style="margin-left:8px">{{ c.started_at }} · 耗时 {{ c.duration_seconds ?? '—' }}s</span>
              </div>
              <div class="muted small">尝试 {{ c.attempt_no }}/{{ c.total_attempts }} · 恢复状态 {{ c.recovery_status || '—' }}</div>
            </div>
            <div class="small" style="margin-top:4px">
              请求模型 <strong>{{ c.requested_model || '未知' }}</strong> → 返回模型 <strong>{{ c.response_model || '未记录' }}</strong>
              {{ c.requested_model && c.response_model && c.requested_model !== c.response_model ? '（名称不同，请核对模型别名）' : '' }}
              · 端点主机 {{ c.endpoint_host || '—' }} · 提示词 {{ c.prompt_chars }} 字符 ≈ {{ c.estimated_prompt_tokens }} tokens
              · finish_reason {{ c.finish_reason ?? '—' }}
            </div>
            <div v-if="c.api_evidence" class="small" data-testid="api-evidence">
              <strong v-if="c.api_evidence.evidence_conflict" role="alert">调用证据不一致（{{ c.api_evidence.conflict_fields.map(key => ({amount:'报告金额',currency:'币种',tokens:'用量',rates:'单价',call_id:'调用编号',request:'请求',endpoint:'服务地址',requested_model:'请求模型',response_model:'返回模型',auth:'认证方式',protocol:'协议',configured_temperature:'配置温度',configured_max_tokens:'配置输出上限',configured_stream:'配置流式选项'})[key] || key).join('、') }}）。已隐藏无法核实的值，请核对原始记录。</strong>
              <strong v-else>{{ c.api_evidence.protocol }} · 参数核对</strong>
              <p v-if="c.api_evidence.model_mode === 'api'">服务地址摘要（SHA-256）{{ c.api_evidence.endpoint_sha256?.slice(0, 12) || '未知' }} · 服务地址无法证明实际硬件或模型修订。</p>
              <table style="width:100%;text-align:left">
                <thead><tr><th>参数</th><th>用户配置</th><th>请求值</th><th>服务端确认</th><th>状态</th></tr></thead>
                <tbody><tr v-for="(row, key) in c.api_evidence.parameters" :key="key">
                  <td>{{ key }}</td><td>{{ row.configured ?? '未知' }}</td><td>{{ row.requested ?? '未记录' }}</td>
                  <td>{{ row.confirmed ?? '未知' }}</td><td>{{ ({unknown:'未知',confirmed:'一致',different:'不一致',unsupported:'不支持'})[row.state] || '未知' }}</td>
                </tr></tbody>
              </table>
              <p>服务端扣费记录 {{ c.api_evidence.cost.actual ?? '未知' }} {{ c.api_evidence.cost.currency || '' }}
                · 按填报单价估算 {{ c.api_evidence.cost.estimate ?? '未知' }} {{ c.api_evidence.cost.rates_per_million?.currency || '' }}
                <span v-if="c.api_evidence.charge_uncertain && !c.api_evidence.evidence_conflict"> · 操作未完成，可能已计费。用量仅含已收到的部分，请核对账单。</span>
              </p>
            </div>
            <div v-if="c.usage" class="small muted">
              本次用量：prompt {{ c.usage.prompt_tokens ?? '—' }} / completion {{ c.usage.completion_tokens ?? '—' }}
              / total {{ c.usage.total_tokens ?? '—' }} · reasoning {{ c.usage.reasoning_tokens ?? '—' }} · cached {{ c.usage.cached_tokens ?? '—' }}
              · 成本：{{ c.usage.cost?.knowledge || 'unknown' }}{{ c.usage.cost?.amount !== undefined ? ` ${c.usage.cost.amount}` : '' }}
            </div>
            <div v-if="c.error_message" class="alert alert-danger small" style="margin-top:6px">
              {{ c.error_message }}<div v-if="c.recovery_hint">恢复建议：{{ c.recovery_hint }}</div>
            </div>
            <details class="advanced">
              <summary>请求参数与尝试明细</summary>
              <pre class="code-viewer">{{ JSON.stringify({ params: c.params, budget: c.budget, attempts: c.attempts, raw_reply_path: c.raw_reply_path, response_saved: c.response_saved }, null, 2) }}</pre>
            </details>
          </div>
        </div>

        <!-- 操作 -->
        <div v-if="tab === 'actions'">
          <TestFindings :quality="detail.draft_review" title="当前生成稿" />
          <TestFindings :quality="detail.edited_review" title="已保存的人工修改稿" />
          <OfflineReplyPanel v-if="detail.recovery?.batch_replies?.length" :key="detail.name"
            :name="detail.name" :runsDir="runsDir" :items="detail.recovery.batch_replies"
            @saved="openOfflineDraft" />
          <div class="grid-2 action-panels">
            <div class="card" style="box-shadow:none">
              <div class="card-header"><h4 class="card-title">执行测试与终评</h4></div>
              <div class="form-grid">
                <div class="field"><label for="run-defect-limit">缺陷注入条数（留空沿用本实验配置）</label><input id="run-defect-limit" class="input" type="number" min="0" step="1" v-model="actionForm.defect_limit" /></div>
                <div class="field"><label for="run-defect-seed">缺陷注入种子（留空沿用本实验配置）</label><input id="run-defect-seed" class="input" type="number" step="1" v-model="actionForm.defect_seed" /></div>
              </div>
              <div class="btn-row">
                <button class="btn btn-primary" :disabled="busy || !detail.recovery?.can_execute || !detail.test_snapshots?.original" @click="execute('original')">{{ detail.run_json?.offline_recovery ? '执行离线恢复稿' : '执行模型原稿 original' }}</button>
                <button class="btn" :disabled="busy || !detail.recovery?.can_execute || !!pendingReviews || !detail.test_snapshots?.reviewed || !detail.has_reviewed_diff" @click="execute('reviewed')">执行人工修改稿 reviewed</button>
                <span v-if="pendingReviews" class="muted small">请先保存人工修改稿，再执行。</span>
                <span v-else-if="detail.has_reviewed_diff === false" class="muted small">当前核验稿与模型原稿相同。复跑请执行原稿。</span>
                <span v-else-if="detail.recovery?.can_execute && !detail.test_snapshots?.reviewed" class="muted small">无法核对测试清单，请刷新详情并检查文件。</span>
              </div>
              <div class="muted small" style="margin-top:8px">每次执行单独保存结果，保留原稿、修改稿和实际执行的代码。</div>
            </div>

            <div v-if="detail.recovery?.can_resume_reply" class="card" style="box-shadow:none">
              <div class="card-header"><h4 class="card-title">离线恢复（不重新调用模型）</h4></div>
              <div class="muted small" style="margin-bottom:8px">
                当模型已返回原始回复但解析/网络失败时，可从 <span class="mono">model_reply.txt</span> 重新解析；如已保存回复则不会再次请求模型。
              </div>
              <div class="btn-row">
                <button class="btn" :disabled="busy" @click="resumeReply(false)">离线恢复解析</button>
                <button class="btn btn-primary" :disabled="busy" @click="resumeReply(true)">离线恢复并执行</button>
              </div>
            </div>

            <div v-if="!detail.run_json?.offline_recovery" class="card" style="box-shadow:none">
              <div class="card-header"><h4 class="card-title">重复采样</h4></div>
              <div class="form-grid">
                <div class="field"><label for="sample-count">采样次数</label><input id="sample-count" class="input" type="number" min="1" max="100" step="1" v-model.number="actionForm.times" /></div>
                <div class="field"><label for="sample-variant">配置组标签（可选）</label><input id="sample-variant" class="input" v-model="actionForm.sample_variant" /></div>
                <div class="field"><label for="sample-baseline">对比基准实验（可选）</label><input id="sample-baseline" placeholder="留空使用源实验" class="input" v-model="actionForm.baseline" /></div>
                <div class="field"><label for="sample-defect-limit">缺陷注入条数</label><input id="sample-defect-limit" class="input" type="number" min="0" step="1" v-model.number="actionForm.sample_defect_limit" /></div>
              </div>
              <button class="btn" :disabled="busy || !detail.recovery?.has_saved_reply" @click="sample">提交重复采样任务</button>
              <div class="field-hint sample-cost">提交后会多次调用模型，可能产生费用。本机服务也可能加载模型或转发源码。</div>
              <div class="muted small" style="margin-top:6px">如果需要认证，请先设置原配置指定的密钥环境变量。</div>
            </div>

            <div class="card" style="box-shadow:none">
              <div class="card-header"><h4 class="card-title">其它操作</h4></div>
              <div class="btn-row">
                <button class="btn" @click="compareReport">打开实验对比</button>
                <button class="btn" :disabled="!canRevise" @click="$emit('jump-repair', detail.name)">实践 2 改进测试</button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </template>
    <el-dialog v-model="editorOpen" :title="batchEdit ? '批量分组 · ' + editing.length + ' 条实验' : '编辑实验 ' + runNumber(editing[0]?.organization?.number)"
               width="min(580px, 94vw)" append-to-body destroy-on-close :close-on-click-modal="false"
               :close-on-press-escape="!savingIdentity" :show-close="!savingIdentity">
      <form @submit.prevent="saveIdentity">
        <ExperimentFields ref="identityFields" v-model="identity" :groups="groupOptions" edit :group-only="batchEdit"
                          :placeholder="editing[0]?.automatic_title || '留空自动命名'" />
        <p v-if="batchEdit" class="small muted">保留每条实验的名称、角色和备注。</p>
        <div v-if="editError" role="alert" class="alert alert-danger">{{ editError }}</div>
        <div class="btn-row edit-actions">
          <button type="button" class="btn" :disabled="savingIdentity" @click="editorOpen = false">取消</button>
          <button type="submit" class="btn btn-primary" :disabled="savingIdentity || !!identityFields?.groupError">{{ savingIdentity ? '保存中…' : '保存' }}</button>
        </div>
      </form>
    </el-dialog>
  </div>
</template>

<script setup>
import { EditPen } from '@element-plus/icons-vue'
import ExperimentFields from './ExperimentFields.vue'
import { comparisonOrder, executedLabel, groupName, groupNames, matchesRun, runLabel, runNumber, runTitle, useGroupContext } from '../utils/experimentLabels'
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { api } from '../api'
import { comparisonLink, experimentActions, matchesOutcome, promptChars } from '../utils/roundReview'
import { mutationBasis, mutationReadout, mutationBrief, defectReadout, resultRate, mutationReason, mutationSkipReason } from '../utils/mutation'
import { addedCases, generatedCases, scopeLabel } from '../utils/caseCounts'
import CoverageContribution from './CoverageContribution.vue'
import RoundReview from './RoundReview.vue'
import RunStatus from './RunStatus.vue'
import TestFindings from './TestFindings.vue'
import OfflineReplyPanel from './OfflineReplyPanel.vue'
import RenameReplyPanel from './RenameReplyPanel.vue'
import { renderMarkdown } from '../markdown'

const props = defineProps({
  runsDir: { type: String, default: '' },
  experiments: { type: Array, default: () => [] },
  env: { type: Object, default: () => ({}) },
  openName: { type: String, default: '' },
  openAttempt: { type: String, default: '' },
  refreshKey: { type: Number, default: 0 },
  afterDelete: Function,
  reviewDrafts: { type: Map, default: () => reactive(new Map()) },
})
const emit = defineEmits(['refresh', 'organized', 'job-started', 'jump-repair', 'go-compare', 'toast', 'opened', 'new-experiment'])

const search = ref('')
const fullMetrics = ref(false)
const extraFilters = ref(false)
const preferredGroup = useGroupContext()
const groupFilter = ref(null)
const groupOptions = computed(() => groupNames(props.experiments))
const organizable = computed(() => props.experiments.some(e => !!e.organization))
const closed = reactive(new Set())
const checked = ref([])
const editorOpen = ref(false)
const batchEdit = ref(false)
const identityFields = ref(null)
const editing = ref([])
const identity = ref({})
const editError = ref('')
const savingIdentity = ref(false)
const currentRecord = computed(() => props.experiments.find(e => e.name === detail.value?.name))

function edit(rows, batch = false) {
  if (!rows.length || !rows[0]?.organization || savingIdentity.value) return
  const {group, title, note} = rows[0].organization
  identity.value = batch ? {group: null} : {group, title, note}
  editing.value = [...rows]
  batchEdit.value = batch
  editError.value = ''
  editorOpen.value = true
}
async function saveIdentity() {
  if (!editorOpen.value || savingIdentity.value || !editing.value.length) return
  if (identityFields.value?.groupError || identity.value.group == null) return
  const directory = props.runsDir
  const items = editing.value.map(e => ({name:e.name, version:e.organization.version}))
  const changes = {...identity.value}
  savingIdentity.value = true
  try {
    const saved = await api.organizeRuns({runs_dir:directory, items, changes})
    if (directory !== props.runsDir) return
    emit('organized', { directory, items, saved })
    editorOpen.value = false
    checked.value = []
    clearFilters()
    preferredGroup.value = saved?.changes?.group ?? (changes.group.trim() === '未分组' ? '' : changes.group.trim())
    closed.delete(preferredGroup.value)
    emit('refresh')
    emit('toast', { type:'success', msg:batchEdit.value ? '已更新 ' + items.length + ' 条实验的分组' : '已保存实验信息' })
  } catch (error) {
    if (directory === props.runsDir) editError.value = error.message
  } finally { savingIdentity.value = false }
}
function isClosed(name) { return closed.has(name) }
function toggleBlock(name) {
  if (isClosed(name)) closed.delete(name)
  else closed.add(name)
}
function checkBlock(items, select) {
  const names = new Set(checked.value)
  for (const item of items) {
    if (select && item.organization) names.add(item.name)
    else names.delete(item.name)
  }
  checked.value = [...names]
}
function compareBlock(block) {
  preferredGroup.value = block.name
  emit('go-compare', comparisonOrder(block.items))
}
const roleFilter = ref('')
const statusFilter = ref('')
const modelFilter = ref('')
const frameworkFilter = ref('')
const detail = ref(null)
// Separate the configured temperature from the generated name. Never rewrite a user's title.
function listedTemperature(e) {
  if (!e.automatic_title) return ''
  return / · (温度 [0-9eE+.\-]+)$/.exec(e.automatic_title)?.[1] || ''
}
function listTitle(e) {
  const label=runTitle(e), temp=listedTemperature(e)
  return temp && !e.organization?.title && label===e.automatic_title
    ? label.slice(0,-(temp.length+3)) || label : label
}
function savedExplanation(text) {
  return ({
    '执行稿需核对':'测试内容有疑点', '执行稿待核对':'测试内容有疑点',
    '改稿后指标持平':'改了测试，通过数和覆盖率没变', '测试与指标相同':'测试和覆盖情况没变',
    '同稿结果变化':'相同测试的结果变了', '原用例未匹配':'有测试未找到', '旧失败仍存在':'有测试仍未通过',
    '原通过转失败':'原来通过的测试失败了', '原用例转跳过':'有测试改为跳过',
    '覆盖缺口位置变动':'漏测位置变了'
  })[text] || text
}
const reportPair = computed(() => comparisonLink(detail.value, props.runsDir))
const compareSource = computed(() => {
  const pair = reportPair.value
  if (!pair) return ''
  if (pair.sameExperiment) return '与上次运行对比'
  const source = props.experiments.find(row => row.name === pair.names[0])
  const label = runNumber(source?.organization?.number)
  if (label) return '与 ' + label + ' 对比'
  return pair.report.reference_kind === 'baseline' ? '与基线对比' : '与来源实验对比'
})
function compareReport() {
  const pair = reportPair.value
  if (pair) emit('go-compare', pair.names, pair)
  else emit('go-compare', [detail.value.name])
}
const unexecutedDraft = computed(() => detail.value?.status === 'generated' && !detail.value.attempt &&
  !detail.value.attempts?.length && detail.value.execution_summary_status === 'missing')
const olderAttempt = computed(() => !!currentRecord.value?.attempt && currentRecord.value.attempt !== detail.value?.attempt)
const canRevise = computed(() => !!detail.value?.attempt && !olderAttempt.value &&
  !detail.value.run_json?.offline_recovery && detail.value.recovery?.can_execute)
const measuring = ref(false)
const localAttempt = computed(() => props.env.server_mode === false && !!detail.value?.attempt &&
  detail.value.execution_summary_status === 'valid' && detail.value.runs_dir === props.runsDir)
const canMeasure = computed(() => localAttempt.value &&
  !!detail.value.execution_summary?.artifacts?.some(path => /^coverage[\\/]/.test(path)))
const detailMenu = ref('')
const cloudRecord = ref(null)
const sourceLabel = computed(() => runLabel(props.experiments.find(e => e.name === currentRecord.value?.organization?.source_name)))
const auditData = computed(() => detail.value?.config?.inheritance?.single_variable_audit || detail.value?.config?.baseline_diff)
const changeSummary = computed(() => {
  const audit = auditData.value
  const keys = audit?.changed_primary || []
  const labels = audit?.changed_primary_labels || []
  const names = {
    temperature:'采样温度', aup_temperature:'云端采样温度', max_tokens:'输出上限',
    max_prompt_chars:'提示词字符上限', guidance:'额外指导', context_depth:'上下文深度',
  }
  if (!keys.length) return labels.length ? labels.slice(0, 2).join('、') : ''
  const rows = detail.value?.config?.baseline_diff?.rows || []
  const summary = keys.slice(0, 2).map((key, i) => {
    const label = names[key] || labels[i] || key
    const row = rows.find(item => item.key === key)
    return row && !row.baseline_unknown && Number.isFinite(row.before) && Number.isFinite(row.after)
      ? label + ' ' + row.before + ' → ' + row.after : label
  })
  return summary.join('、') + (keys.length > 2 ? ' 等 ' + keys.length + ' 项' : '')
})
const auditWarning = computed(() => {
  const audit = auditData.value
  if (audit?.violations?.length) return audit.violations[0]
  return audit?.warnings?.[0] || ''
})
const cloudIssue = computed(() => {
  const record = detail.value
  if (!record || !(record.aup || record.aup_status)) return ''
  if (record.aup?.shutdown?.stop_alert || record.aup?.state === 'STOP_FAILED') return '关机未确认，请立即核实服务器状态和费用。'
  if (record.recovery?.execution_blocked) return record.recovery.execution_block_reason || '测试文件不完整，暂时无法执行。'
  if (record.aup_status && canonicalStatusWarning(record.aup_status)) return canonicalWarningTitle(record.aup_status)
  if (record.aup?.partial_failure) return '部分请求失败，请核对可用测试。'
  if (['all_failed','partial_success','failed','timeout','cancelled'].includes(record.aup_status?.outcome?.state)) return aupHeadlineText(record)
  return ''
})
function toggleMenu(menu) {
  detailMenu.value = detailMenu.value === menu ? '' : menu
}
async function showCloudRecord() {
  tab.value = 'overview'
  await nextTick()
  if (!cloudRecord.value) return
  cloudRecord.value.open = true
  cloudRecord.value.scrollIntoView({ block: 'start' })
}
const callStats = computed(() => {
  const log = detail.value?.model_calls
  const incomplete = !log || log.complete === false
  const unknown = incomplete && !log?.count
  return {
    count: unknown ? '—' : log.count ?? '—',
    failed: unknown ? '—' : log.failed_count ?? '—',
    warning: incomplete ? '统计不完整。' + (log?.warning || '无法确认累计调用次数。') : (log.warning || ''),
  }
})
const lifetimeCalls = computed(() => {
  const log = detail.value?.model_calls
  if (!log || callStats.value.warning || log.total_count === log.count) return ''
  if (log.total_count == null) return '早期记录可能已裁剪，累计次数未知。'
  return `累计调用 ${log.total_count} 次，失败 ${log.total_failed_count ?? '—'} 次。`
})
const tab = ref('overview')
const testView = ref('generated')
const testFile = ref('')
const draftKey = name => JSON.stringify([props.runsDir,name])
const reviewKey = computed(() => draftKey(detail.value?.name))
const drafts = computed(() => props.reviewDrafts.get(reviewKey.value))
const pendingReviews = computed(() => drafts.value?.size || 0)
const reviewSource = path => detail.value?.reviewed_tests?.find(f => f.path===path)
const reviewConflict = computed(() => {
  if (!drafts.value) return false
  for (const [path, edit] of drafts.value) {
    const file = reviewSource(path)
    if (!file || file.preview_only || file.content_sha256 !== edit.base) return true
  }
  return false
})
const reviewContent = computed({
  get: () => drafts.value?.get(testFile.value)?.content ?? reviewSource(testFile.value)?.content ?? '',
  set(content) {
    const path = testFile.value
    const file = reviewSource(path)
    if (!file || file.preview_only || savingTests.value || reviewConflict.value) return
    if (content === file.content) {
      drafts.value?.delete(path)
      if (!drafts.value?.size) props.reviewDrafts.delete(reviewKey.value)
      return
    }
    if (!drafts.value) props.reviewDrafts.set(reviewKey.value, new Map())
    drafts.value.set(path, {content,base:file.content_sha256})
  },
})
function discardReviews() {
  if (window.confirm('放弃本实验所有未保存的核验稿修改？已经保存的文件不会改变。')) {
    props.reviewDrafts.delete(reviewKey.value)
  }
}
const savingTests = ref(false)
const logKey = ref('test')
const selectedLog = ref(null)
const testProblems = computed(() => {
  const c=detail.value?.test_counts
  return c?.failed>0 || c?.errors>0
})
const generatedDetail = computed(() => {
  const count=generatedCases(detail.value)
  const passed=detail.value?.test_count_audit?.generated_case_counts?.passed
  if (count==null) return scopeLabel(detail.value)+' · 生成数未知'
  return '其中生成 '+count+' 条'+(Number.isInteger(passed) && count!==passed ? ' · 通过 '+passed+' 条' : '')
})
const testBreakdown = computed(() => {
  const c=detail.value?.test_counts
  if (!c) return testStateReason(detail.value)
  const counts=[['failed','失败'],['errors','错误'],['skipped','跳过']]
  const parts=counts.filter(([key])=>c[key] !== 0).map(([key,label])=>label+' '+(c[key] ?? '未知'))
  return parts.join(' · ') || (c.total>0 && c.passed===c.total && detail.value?.metric_states?.tests==='measured' ? '全部通过' : '查看执行日志')
})
const baselineIssue = computed(() => {
  const s=detail.value?.stages?.find(s => s.key==='baseline')
  return (s?.exit_code!=null && s.exit_code!==0) || !!(s?.diagnosis && !s.diagnosis.startsWith('通过'))
})
async function openFailedStage() {
  tab.value='execution'
  logKey.value=baselineIssue.value?'baseline':'test'
  await nextTick()
  selectedLog.value?.focus({preventScroll:true})
  selectedLog.value?.scrollIntoView({block:'center'})
}
const selectedAttempt = ref('')
const busy = ref(false)
const actionForm = reactive(experimentActions())

const tabs = [
  { key: 'overview', label: '结果概览' },
  { key: 'tests', label: '测试代码与人工核验' },
  { key: 'execution', label: '执行阶段与日志' },
  { key: 'quality', label: '覆盖率 / 变异 / 报告' },
  { key: 'modelcalls', label: '模型调用与用量' },
  { key: 'actions', label: '操作与恢复' },
]

const modelOptions = computed(() => Array.from(new Set((props.experiments || []).map(e => e.model).filter(Boolean))).sort())
const frameworkOptions = computed(() => Array.from(new Set((props.experiments || []).map(e => e.framework).filter(Boolean))).sort())
const hasPartialFilters = computed(() => Boolean(search.value.trim() || roleFilter.value || statusFilter.value || modelFilter.value || frameworkFilter.value))
const hasActiveFilters = computed(() => groupFilter.value !== null || hasPartialFilters.value)
function clearFilters() {
  groupFilter.value = null
  search.value = ''
  roleFilter.value = ''
  statusFilter.value = ''
  modelFilter.value = ''
  frameworkFilter.value = ''
}
const filtered = computed(() => {
  const q = search.value.trim().toLowerCase()
  return (props.experiments || []).filter(e => {
    if (groupFilter.value !== null && groupName(e) !== groupFilter.value) return false
    if (roleFilter.value && e.role_category !== roleFilter.value) return false
    if (statusFilter.value.includes(':')) {
      if (!matchesOutcome(e,statusFilter.value)) return false
    } else if (statusFilter.value === 'needs_attention' ? !aupNeedsAttention(e) : statusFilter.value && e.status !== statusFilter.value) return false
    if (modelFilter.value && e.model !== modelFilter.value) return false
    if (frameworkFilter.value && e.framework !== frameworkFilter.value) return false
    return matchesRun(e, q)
  })
})

const blocks = computed(() => {
  const groups = new Map()
  for (const row of filtered.value) {
    const group = groupName(row)
    if (!groups.has(group)) groups.set(group, [])
    groups.get(group).push(row)
  }
  return [...groups].map(([name, items]) => ({name, items:items.sort((a,b) =>
    (a.organization?.number || 0) - (b.organization?.number || 0))}))
    .sort((a, b) => Number(!a.name) - Number(!b.name) || a.name.localeCompare(b.name, 'zh-CN', { numeric:true }))
})
const selectedRows = computed(() => filtered.value.filter(e => checked.value.includes(e.name) && e.organization))
watch(groupFilter, group => { preferredGroup.value = group }, {flush:'sync'})
watch([groupFilter, search, roleFilter, statusFilter, modelFilter, frameworkFilter], () => {
  checked.value = []
  closed.clear()
})
watch(groupOptions, groups => {
  if (groupFilter.value && !groups.includes(groupFilter.value)) groupFilter.value = null
})

const currentTests = computed(() => {
  if (!detail.value) return []
  if (testView.value === 'generated') return detail.value.generated_tests || []
  if (testView.value === 'reviewed') return detail.value.reviewed_tests || []
  return detail.value.executed_tests || []
})
const previewOnly = computed(() => !!currentTests.value.find(x => x.path === testFile.value)?.preview_only)
const currentTestContent = computed(() => {
  const f = currentTests.value.find(x => x.path === testFile.value) || currentTests.value[0]
  return f ? f.content : '暂无可查看内容。'
})
const codeTarget = ref(null)
const sourceMark = ref(null)
const highlighted = computed(() => {
  const t=codeTarget.value
  if (!t || t.attempt !== detail.value?.attempt || testView.value !== 'executed' || testFile.value !== t.path) return null
  const lines=currentTestContent.value.split(/\r\n?|\n/)
  if (!lines[t.line-1]?.trim()) return null
  return { before:lines.slice(0,t.line-1).join('\n') + (t.line > 1 ? '\n' : ''),
    line:lines[t.line-1], after:lines.length > t.line ? '\n'+lines.slice(t.line).join('\n') : '' }
})
async function inspectRound(location) {
  const run=detail.value
  const available=run?.executed_tests || []
  const match=location && available.find(f => f.path===location.path)
  codeTarget.value=match ? {...location, attempt:run.attempt} : null
  testView.value=run?.attempt ? 'executed' : 'generated'
  testFile.value=match?.path || (run?.attempt ? available : run?.generated_tests)?.[0]?.path || ''
  tab.value='tests'
  await nextTick()
  if (detail.value===run && sourceMark.value) {
    sourceMark.value.focus({preventScroll:true})
    sourceMark.value.scrollIntoView({block:'center',inline:'nearest'})
  }
}
const logKeys = computed(() => {
  const logs = detail.value?.logs || {}
  const keys = Object.keys(logs)
  return keys.length ? keys : ['test']
})

function pct(v) { return v === null || v === undefined || v === '' ? '—' : `${Number(v).toFixed(1)}%` }
function ratioValue(v) {
  if (v === null || v === undefined || v === '') return null
  if (typeof v === 'number') return Number.isFinite(v) ? v : null
  const n = Number(v)
  if (Number.isFinite(n)) return n
  // 模板口径字符串形如 "75.0%（3/4）"；提取前导百分比数值，绝不默认 0。
  const match = String(v).match(/[-+]?\d+(?:\.\d+)?/)
  if (!match) return null
  const parsed = Number(match[0])
  return Number.isFinite(parsed) ? parsed : null
}
function stateSuffix(state) {
  return state && !['measured', 'zero'].includes(state) ? `（${stateLabel(state)}）` : ''
}
function metricText(v, state) {
  if (v !== null && v !== undefined) return `${v}${stateSuffix(state)}`
  return state ? stateLabel(state) : '未测得'
}
function coverageScope(card) {
  if (card?.coverage_scope === 'focus_files') return '目标文件'
  if (card?.coverage_scope === 'report_totals') return '原生报告汇总'
  return '范围待核实'
}
function coverageLabel(m) {
  return ({statement:'语句覆盖率', line:'行覆盖率', mixed:'覆盖率（混合口径）'})[m?.coverage_unit] || '覆盖率'
}
function coverageText(m, state) {
  if (!m) return state ? stateLabel(state) : '未测得'
  if (m.line_total) {
    const ratio = ratioValue(m.line_ratio)
    return `${m.line_covered ?? '—'}/${m.line_total} (${ratio === null ? '—' : ratio.toFixed(1)}%)${stateSuffix(state)}`
  }
  return state && !['measured', 'zero'].includes(state) ? stateLabel(state) : '未测得'
}
function branchText(m, state) {
  if (!m) return state ? stateLabel(state) : '未测得'
  if (m.branch_total) {
    const ratio = ratioValue(m.branch_ratio)
    return `${m.branch_covered ?? '—'}/${m.branch_total} (${ratio === null ? '—' : ratio.toFixed(1)}%)${stateSuffix(state)}`
  }
  if (state === 'not_applicable' || state === 'disabled') return stateLabel(state)
  return state && !['measured', 'zero'].includes(state) ? stateLabel(state) : '不适用/未测得'
}
function fmtSeconds(v) { return v === null || v === undefined ? '—' : `${Number(v).toFixed(1)}s` }
function isValidTimingSeconds(v) { return typeof v === 'number' && Number.isFinite(v) && v >= 0 }
function aupMeasureText(measure, noRecord = false) {
  if (!measure || typeof measure !== 'object') return noRecord ? '未获取（无 AUP 记录）' : '未获取（未记录）'
  if (isValidTimingSeconds(measure.value)) return `${String(measure.value)} s`
  if (measure.state === 'invalid') return '未获取（记录无效）'
  if (measure.state === 'missing') return '未获取（未记录）'
  return '未获取'
}
function aupBalanceChange(value) {
  if (!Number.isSafeInteger(value)) return '未核实'
  if (value === 0) return '暂未变化'
  return (value > 0 ? '净减 ' : '净增 ') + Math.abs(value) + ' 积分'
}
function aupModelLoadState(detail) {
  const m = detail?.aup?.timing?.model_load_seconds
  if (m && typeof m === 'object') return m.state || 'missing'
  return detail?.aup ? 'missing' : 'no_record'
}
function aupModelLoadSource(detail) {
  const m = detail?.aup?.timing?.model_load_seconds
  return m && typeof m === 'object' ? (m.source || '') : ''
}
function aupModelLoadDisplay(detail) {
  const timing = detail?.aup?.timing
  const measure = timing?.model_load_seconds
  if (!measure || typeof measure !== 'object') {
    const attempts = detail?.aup?.attempts || []
    if (attempts.length && attempts.every(a => isValidTimingSeconds(a?.load_seconds))) {
      if (attempts.length === 1) return `${String(attempts[0].load_seconds)} s`
      return attempts.map(a => `${a.attempt_id || 'attempt'}: ${String(a.load_seconds)} s`).join('；')
    }
    return detail?.aup ? '未获取（未记录）' : '未获取'
  }
  if (isValidTimingSeconds(measure.value)) return `${String(measure.value)} s`
  const rows = Array.isArray(measure.by_attempt) ? measure.by_attempt : []
  if (rows.length > 1) {
    return rows.map(r => `${r.attempt_id || 'attempt'}: ${aupMeasureText(r)}`).join('；')
  }
  return aupMeasureText(measure)
}
function aupTimingRows(detail) {
  const timing = detail?.aup?.timing
  const hasAup = Boolean(detail?.aup)
  const defs = [
    ['server_start_seconds', '云端服务器启动'],
    ['environment_setup_seconds', '云端环境准备'],
    ['model_download_seconds', '模型下载'],
    ['model_load_seconds', '模型加载'],
    ['single_inference_seconds', '单次推理'],
    ['inference_seconds_total', '批量推理总耗时'],
    ['file_transfer_seconds', '文件传输'],
    ['shutdown_seconds', '自动关机'],
    ['task_elapsed_seconds', '整个任务总耗时'],
  ]
  return defs.map(([key, label]) => {
    const m = timing && timing[key] && typeof timing[key] === 'object' ? timing[key] : null
    let display = key === 'model_load_seconds' ? aupModelLoadDisplay(detail) : aupMeasureText(m, !timing)
    let state = m ? (m.state || 'missing') : (hasAup ? 'missing' : 'no_record')
    let note = m?.reason || ''
    if (m?.conflict) {
      const vals = (m.conflicting_values || []).map(v => `${String(v)} s`).join('、')
      note = `${note ? note + '；' : ''}来源冲突：${vals}（按优先级取值，原始冲突已保留）`
    }
    if (key === 'model_load_seconds' && m && !isValidTimingSeconds(m.value) && Array.isArray(m.by_attempt) && m.by_attempt.length > 1) {
      note = `${note ? note + '；' : ''}多个 attempt 分别记录，不合并为单一数值`
    }
    return { key, label, display, state, source: m?.source || '', note }
  })
}
function missingMetric(key) {
  const state = detail.value?.metric_states?.[key]
  return state && !['measured','zero'].includes(state) ? stateLabel(state) : '未测得'
}
function canDisplay(key) {
  const state=detail.value?.metric_states?.[key]
  return !state || ['measured','zero','partial'].includes(state)
}
const primaryTools = computed(() => canDisplay('mutation') ?
  (detail.value?.mutation_tools || []).map(t => ({...t,display:mutationReadout(t)})) : [])
const primaryDefect = computed(() => {
  const key='defect_injection'
  const data=detail.value?.scorecard?.defect
  if (!canDisplay(key) || !data) return {value:missingMetric(key), note:metricNote(key)}
  const {value,note}=defectReadout(data)
  return {value,note:(note || metricNote(key)) + stateSuffix(detail.value.metric_states?.[key])}
})
function metricNote(key) {
  const run=detail.value
  const state=run?.metric_states?.[key]
  if (key==='defect_injection' && run?.execution_summary?.settings?.defect_limit===0 && ['disabled','not_executed'].includes(state))
    return '缺陷注入数设为 0'
  if (key==='mutation' && mutationReason(run)) return mutationReason(run)
  if (state === 'disabled') return '可在实验设置中启用'
  if (state === 'not_applicable') return '本次不适用'
  if (state === 'not_executed') return '原因见执行阶段与日志'
  if (state === 'not_measured' || !state) return '没有可用的报告'
  return run?.metric_details?.[key]?.reason || stateLabel(state)
}
function mainCoverage(axis) {
  const card=detail.value?.scorecard
  const ratio=ratioValue(card?.[axis+'_ratio'])
  const key=axis+'_coverage'
  if (!canDisplay(key)) return missingMetric(key)
  return (card?.[axis+'_total'] && resultRate(ratio)) || missingMetric(key)
}
function coverageDetail(axis) {
  const card=detail.value?.scorecard
  const key=axis+'_coverage'
  const total=card?.[axis+'_total']
  if (!total || !canDisplay(key)) return metricNote(key)
  return (card[axis+'_covered'] ?? '—')+' / '+total+' · '+coverageScope(card)+stateSuffix(detail.value.metric_states?.[key])
}
function stateLabel(s) {
  return ({
    skipped: '已跳过', measured: '已测得', zero: '结果为零', not_measured: '未测得', not_executed: '未执行',
    execution_failed: '执行失败', not_applicable: '不适用', disabled: '已关闭',
    cancelled: '已取消', interrupted: '已中断',
    partial: '部分测得', inconsistent: '口径不一致', parse_error: '解析失败',
    stale: '缓存过期/重算异常', unknown: '状态未知',
  }[s] || (s ? s : '未记录'))
}
function listMutationNote(run) {
  if (!run.mutation_tools?.length) return mutationText(run)
  return run.mutation_tools.map(tool => {
    const {value,note}=mutationReadout(tool)
    return [tool.tool, value, note].filter(Boolean).join(' · ')
  }).join('\n')
}
function mutationText(run) {
  const reason = mutationSkipReason(run)
  if (reason) return `已跳过（${reason}）`
  const status=stateLabel(run.metric_states?.mutation)
  const hint=mutationReason(run)
  return hint && run.attempt ? status+'（'+hint+'）' : status
}
const mutationSkip = computed(() => mutationSkipReason(detail.value))
const mutationGap = computed(() => {
  if (mutationSkip.value) return '已跳过'
  const run = detail.value
  const state = run?.metric_states?.mutation
  if (['not_executed', 'execution_failed', 'disabled', 'not_applicable', 'cancelled', 'interrupted', 'parse_error'].includes(state)) {
    return stateLabel(state)
  }
  return run?.scorecard?.mutation_gaps ?? '未测得'
})
const evidenceReasons = computed(() => {
  const run = detail.value
  return (run?.scorecard?.partial_reasons || []).map(reason => {
    if (!mutationSkip.value) return reason
    if (reason === run.metric_details?.mutation?.reason || reason === '变异测试已跳过') {
      return '变异测试' + mutationText(run)
    }
    const counts = run.test_counts
    if (counts && reason === `${counts.total - counts.passed} 条用例未通过` && counts.skipped > 0) {
      return `失败 ${counts.failed} 条，错误 ${counts.errors} 条，跳过 ${counts.skipped} 条`
    }
    return reason
  }).join('；')
})
function summaryReadIssue(detail) {
  const meta = detail?.execution_summary_read
  if (meta?.status === 'missing' && detail?.recovery?.no_local_execution) return ''
  if (meta && meta.status && meta.status !== 'valid') {
    return `${meta.status}：${meta.reason || '执行摘要不可读取'}`
  }
  const info = detail?.metric_details?.tests
  const provenance = String(info?.cache_provenance || detail?.cache_provenance || '')
  if (provenance.startsWith('execution_summary_') || provenance === 'legacy_cache_untrusted') {
    return info?.reason || '执行摘要指标不可信，旧评分卡缓存已隔离'
  }
  return ''
}
function metricAnomalyIssue(detail) {
  const state = detail?.metric_states?.tests
  if (!['inconsistent', 'parse_error', 'partial'].includes(state)) return ''
  const reason = detail?.metric_details?.tests?.reason || detail?.test_count_audit?.unparsed_reports?.[0]?.reason || ''
  return `${stateLabel(state)}${reason ? '：' + reason : ''}`
}
function sourceDisplay(source) {
  if (source === 'legacy_scorecard_cache') return 'legacy_scorecard_cache（旧格式评分卡缓存）'
  if (source === 'execution_summary.read') return 'execution_summary.read（执行摘要读取状态）'
  return source || '未记录'
}
function testStateReason(detail) {
  const info = detail?.metric_details?.tests
  if (info?.reason) return info.reason
  const audit = detail?.test_count_audit
  if (audit?.unparsed_reports?.length) return audit.unparsed_reports[0].reason || '报告解析失败'
  return stateLabel(detail?.metric_states?.tests)
}
const metricDetailRows = computed(() => {
  const details = detail.value?.metric_details || {}
  const order = ['tests', 'line_coverage', 'branch_coverage', 'mutation', 'defect_injection']
  return order.filter(k => details[k]).map(k => ({
    key: k,
    title: metricStateTitle(k),
    state: k === 'mutation' && mutationSkip.value ? '已跳过' : stateLabel(details[k].state),
    source: sourceDisplay(details[k].source || ''),
    stage: details[k].stage || '',
    reason: k === 'mutation' && mutationSkip.value ? mutationSkip.value : details[k].reason || '',
    cacheUsed: Boolean(details[k].cache_used),
  }))
})
function metricStateClass(st) {
  if (st === 'measured' || st === 'zero') return 'pill-success'
  if (st === 'execution_failed' || st === 'parse_error' || st === 'inconsistent') return 'pill-danger'
  if (st === 'not_measured' || st === 'not_executed' || st === 'partial' || st === 'stale') return 'pill-warning'
  return 'pill-muted'
}
function metricStateTitle(key) {
  return ({ tests: '测试', line_coverage: coverageLabel(detail.value?.scorecard), branch_coverage: '分支覆盖', mutation: '变异', defect_injection: '缺陷注入' }[key] || key)
}
function statusClass(s) {
  if (['finished', 'succeeded'].includes(s)) return 'pill-success'
  if (['failed', 'interrupted', 'timed_out', 'needs_attention'].includes(s)) return 'pill-danger'
  if (['cancelled'].includes(s)) return 'pill-warning'
  if (['generated', 'created'].includes(s)) return 'pill-primary'
  return ''
}
function aupAttention(detail) {
  return detail?.aup_attention || detail?.aup?.attention || detail?.attention || {}
}
function aupCountText(value) {
  return value === null || value === undefined ? '未记录（未知）' : String(value)
}
function completenessText(value) {
  return value === true ? '是' : (value === false ? '否' : '未记录')
}
function hasCanonicalStatus(detailOrStatus) {
  const st = detailOrStatus?.generation !== undefined ? detailOrStatus : detailOrStatus?.aup_status
  return Boolean(st && typeof st === 'object' && st.generation && typeof st.generation === 'object')
}
function canonicalStatusTone(st) {
  const o = st?.outcome || {}
  const g = st?.generation || {}
  const state = o.state || g.state
  if (state === 'all_success') return 'pill-success'
  if (['generation_succeeded_tests_not_executed'].includes(state)) return 'pill-primary'
  if (['all_failed', 'infrastructure_failure', 'test_failed', 'needs_attention', 'inconsistent'].includes(state)) return 'pill-danger'
  if (['partial_success', 'generation_succeeded_tests_unverified', 'cancelled', 'timeout', 'incomplete', 'unknown', 'not_materialized', 'not_evaluated', 'not_recorded'].includes(state)) return 'pill-warning'
  return 'pill-muted'
}
function outcomeTone(state) {
  return canonicalStatusTone({ outcome: { state } })
}
function canonicalStatusWarning(st) {
  const g = st?.generation || {}
  return Boolean(
    g.partial_failure === true
    || g.data_completeness === 'incomplete'
    || ['incomplete', 'inconsistent'].includes(g.state)
    || (Array.isArray(g.contradiction_fields) && g.contradiction_fields.length > 0)
    || ['incomplete', 'failed'].includes(g.materialization_integrity_state)
    || (g.cloud_data_quality && !['complete', 'not_recorded'].includes(g.cloud_data_quality))
  )
}
function canonicalWarningTitle(st) {
  const g = st?.generation || {}
  if (g.state === 'inconsistent' || (Array.isArray(g.contradiction_fields) && g.contradiction_fields.length)) return '统计口径矛盾（不一致，未核实为成功）'
  if (['incomplete', 'failed'].includes(g.materialization_integrity_state)) return '测试文件落盘不完整（未完成恢复，不宣称完整成功）'
  if (g.state === 'all_failed') return '全部请求未生成可用测试'
  if (g.partial_failure === true) return '部分请求失败'
  if (g.data_completeness === 'incomplete' || g.state === 'incomplete') return '数据不完整（未知/未核实）'
  return '状态待核实'
}
function aupHeadlineTone(detail) {
  if (hasCanonicalStatus(detail)) return canonicalStatusTone(detail.aup_status)
  return detail?.aup?.ok ? 'pill-success' : (detail?.aup?.state === 'CANCELLED' ? 'pill-warning' : 'pill-danger')
}
function aupHeadlineText(detail) {
  if (hasCanonicalStatus(detail)) {
    return detail.aup_status.outcome?.label || detail.aup_status.outcome?.state
      || detail.aup_status.generation?.state_label || detail.aup_status.generation?.state || '未记录'
  }
  return detail?.aup?.state || detail?.aup?.status || '未获取'
}
function aupStatusText(status) {
  return ({ ok: '成功', recovered: '严格恢复', failed: '失败', rejected: '拒绝', succeeded: '成功', confirmed: '已确认', unverified: '未核实', not_executed: '未执行', not_evaluated: '未评估', not_recorded: '未记录', incomplete: '数据不完整（未知）', inconsistent: '口径不一致', cancelled: '已取消', pending: '待提交', measured: '已测得', not_measured: '未测得', not_applicable: '不适用', error: '失败', timeout: '超时', partial_success: '部分成功', missing_status: '缺失状态（未知）', unknown: '未知', complete: '完整', invalid: '无效', partial: '部分', failed_validation: '校验失败', missing: '缺失' }[status] || status || '未记录')
}
function aupFinalText(status) {
  return ({ accepted: '已接受', parse_failed: '格式解析失败', validation_failed: '目标/路径校验失败', conflict: '冲突拒绝（未覆盖）', materialization_failed: '落盘失败', cloud_failed: '云端推理失败', cloud_timeout: '云端超时', cloud_pending: '云端待处理（未核实）', cloud_status_missing: '云端状态缺失（未知）', cloud_unknown: '云端状态未知', cancelled: '已取消', empty_response: '空回复', not_evaluated: '未评估', not_recorded: '未记录', pending_materialization: '待落盘', not_accepted: '未接受', materialization_incomplete: '测试文件不完整（部分缺失）', reviewed_tests_missing: '核验稿缺失（不自动重建）' }[status] || status || '未评估')
}
function aupOutcomeText(status) {
  return ({ all_success: '全部成功', partial_success: '部分成功', all_failed: '全部失败', cancelled: '已取消', timeout: '执行超时', infrastructure_failure: '云端/基础设施失败', needs_attention: '待人工处理', test_failed: '本地测试失败', generation_succeeded_tests_not_executed: '测试文件已生成，本地测试未执行', generation_succeeded_tests_unverified: '测试文件已生成，本地测试结果未核实', generation_succeeded: '测试文件已生成', incomplete: '数据不完整（未知）', inconsistent: '统计口径不一致', unknown: '未知', not_evaluated: '未评估', not_recorded: '未记录' }[status] || status || '未记录')
}
function aupNeedsAttention(detail) {
  const info = aupAttention(detail)
  return detail?.aup_needs_attention === true || detail?.aup?.needs_attention === true || info.required === true || info.needs_attention === true
}
function roleClass(c) {
  return ({ baseline: 'pill-primary', revision: 'pill-success', comparison: 'pill-warning', sample: 'pill-muted' }[c] || '')
}
function mutationOtherText(t) {
  if (!t) return '—'
  const parts = []
  if (Number(t.segfault)) parts.push(`segfault:${t.segfault}`)
  if (Number(t.caught_by_type_check)) parts.push(`caught_by_type_check:${t.caught_by_type_check}`)
  if (Number(t.check_was_interrupted_by_user)) parts.push(`interrupted:${t.check_was_interrupted_by_user}`)
  if (Number(t.not_checked)) parts.push(`not_checked:${t.not_checked}`)
  for (const [k, v] of Object.entries(t.other_statuses || {})) {
    if (Number(v)) parts.push(k === 'IGNORED' ? `工具忽略 ${v}` : `${k}:${v}`)
  }
  return parts.join('、') || '—'
}
function phaseLabel(k) { return ({ baseline: '原项目基线', test: '生成后测试', coverage: '覆盖率', mutation: '变异测试' }[k] || k) }
function categoryLabel(category, derived) {
  return ({ primary: '主变量', run_control: '运行控制参数', derived: '派生', metadata: '元数据' }[category]
    || (derived ? '派生' : '主变量'))
}
function displayValue(v) {
  if (v === null || v === undefined) return 'null'
  if (Array.isArray(v)) return v.join(', ') || '[]'
  const s = String(v)
  return s.length > 90 ? s.slice(0, 87) + '…' : s
}
function costKnowledgeText(call) {
  const k = call?.usage?.cost?.knowledge
  if (!k) return '未知（未记录）'
  return ({ unknown: '未知（服务未返回价格/计费信息）', list_price_only: '仅按标价估算，非实际收费', reported: '服务返回的计费信息' }[k] || k)
}

let detailRequestToken = 0

function clearDetail() {
  detailRequestToken += 1
  detail.value = null
  selectedAttempt.value = ''
}

function applyDetail(d) {
  detail.value = d
  selectedAttempt.value = d.attempt || ''
  logKey.value = (d.logs && d.logs.test) ? 'test' : (Object.keys(d.logs || {})[0] || 'test')
  testView.value = 'generated'
  codeTarget.value = null
  testFile.value = d.generated_tests?.[0]?.path || ''
  Object.assign(actionForm, experimentActions(d.run_json))
}

async function openDetail(name, attempt = '') {
  detailMenu.value = ''
  const token = ++detailRequestToken
  // 切换实验/重跑刷新时先清空旧详情，避免慢响应或失败把上一个任务的指标留在界面。
  detail.value = null
  selectedAttempt.value = ''
  try {
    const d = await api.getRunDetail(name, props.runsDir, attempt)
    if (token !== detailRequestToken) return
    applyDetail(d)
    tab.value = 'overview'
    preferredGroup.value = groupName(currentRecord.value)
  } catch (e) {
    if (token !== detailRequestToken) return
    emit('toast', { type: 'error', msg: e.message })
  }
}

// A job can finish while its report is being read. Refresh in place so
// background updates never reset the selected test, draft or action form.
watch(() => props.refreshKey, async (_, __, onCleanup) => {
  const current = detail.value
  if (!current) return
  const token = detailRequestToken
  const directory = props.runsDir
  const attempt = selectedAttempt.value || ''
  let expired = false
  onCleanup(() => { expired = true })
  const stillOpen = () => !expired && token === detailRequestToken &&
    directory === props.runsDir && detail.value === current && selectedAttempt.value === attempt
  try {
    const fresh = await api.getRunDetail(current.name, directory, attempt)
    if (!stillOpen()) return
    detail.value = fresh
    selectedAttempt.value = fresh.attempt || ''
    if (!currentTests.value.some(f => f.path === testFile.value)) {
      testFile.value = currentTests.value[0]?.path || ''
    }
  } catch (e) {
    if (stillOpen()) emit('toast', { type: 'error', msg: '报告刷新失败，仍显示上次结果。' + e.message })
  }
})

async function reloadDetail() {
  if (!detail.value) return
  const name = detail.value.name
  const previous = { tab: tab.value, view: testView.value, path: testFile.value }
  await openDetail(name, selectedAttempt.value || '')
  if (detail.value?.name !== name) return
  tab.value = previous.tab
  testView.value = previous.view
  if (currentTests.value.some(f => f.path === previous.path)) testFile.value = previous.path
}

async function loadAttempt() {
  if (!detail.value || !selectedAttempt.value) return
  await openDetail(detail.value.name, selectedAttempt.value)
}

watch(testView, () => {
  const list = currentTests.value
  if (!list.some(f => f.path === testFile.value)) testFile.value = list[0]?.path || ''
})

async function saveReviewed() {
  if (!detail.value || savingTests.value || reviewConflict.value) return
  savingTests.value = true
  try {
    const source = detail.value
    const key = reviewKey.value
    const submitted = new Map(drafts.value)
    const files = (source.reviewed_tests || []).flatMap(f => {
      if (f.preview_only) return []
      const edit = submitted.get(f.path)
      if (!edit && f.content_sha256!=='absent') return []
      return [{path:f.path,content:edit?.content ?? f.content,expected_sha256:f.content_sha256}]
    })
    if (!files.length) {
      emit('toast', { type: 'info', msg: '没有待保存的修改。' })
      return
    }
    await api.saveReviewedTests(source.name, { runs_dir: props.runsDir, files })
    const remaining = props.reviewDrafts.get(key)
    for (const [path, edit] of submitted) {
      if (remaining?.get(path) === edit) remaining.delete(path)
    }
    if (!remaining?.size) props.reviewDrafts.delete(key)
    if (detail.value !== source) return
    emit('toast', { type: 'success', msg: '核验稿已保存（模型原稿未被修改）。' })
    await reloadDetail()
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally { savingTests.value = false }
}

function defectCount(value) {
  const count = Number(value)
  if (value === '' || value == null || !Number.isSafeInteger(count) || count < 0) {
    throw new Error('缺陷注入条数须为非负整数，0 表示关闭。')
  }
  return count
}

function actionPayload(extra = {}) {
  const payload = { runs_dir: props.runsDir, ...extra }
  if (actionForm.defect_limit !== '' && actionForm.defect_limit !== null) payload.defect_limit = defectCount(actionForm.defect_limit)
  if (actionForm.defect_seed !== '' && actionForm.defect_seed !== null) payload.defect_seed = Number(actionForm.defect_seed)
  return payload
}

async function execute(version) {
  const snapshot = detail.value?.test_snapshots?.[version]
  if (!snapshot || busy.value || (version === 'reviewed' && (pendingReviews.value || !detail.value.has_reviewed_diff))) return
  const quality = version === 'reviewed' ? detail.value.edited_review : detail.value.draft_review
  if (quality?.hold_auto && !window.confirm('本稿有 ' + quality.total + ' 处需要核对。请先确认原用例、输入和断言仍符合需求。确认信任这份测试并在本机执行？')) return
  busy.value = true
  try {
    const job = await api.executeDraft(detail.value.name, actionPayload({ test_version: version, expected_test_snapshot: snapshot }))
    emit('toast', { type: 'success', msg: job.deduplicated ? '已有相同执行任务在运行。' : `执行任务已提交：${job.title}` })
    emit('job-started', job)
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally { busy.value = false }
}

async function recheckSelected() {
  const source = detail.value
  const binding = source?.recheck
  const snapshot = source?.test_snapshots?.[binding?.version]
  if (busy.value || pendingReviews.value || !binding || !snapshot || !source.recovery?.can_execute) return
  if (!window.confirm('复测所选记录 ' + binding.attempt + '？\n\n将在本机重新运行可信项目、已保存的测试及配置的覆盖与变异命令，可能使用项目依赖和工具缓存。本次不请求模型，不做额外缺陷注入。原记录会保留。')) return
  busy.value = true
  try {
    const job = await api.executeDraft(source.name, {
      runs_dir: props.runsDir, test_version: binding.version, expected_test_snapshot: snapshot,
      recheck_of: binding, defect_limit: 0,
    })
    emit('toast', { type: 'success', msg: job.deduplicated ? '已有相同复测任务在运行。' : '已提交同稿复测。' })
    emit('job-started', job)
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally { busy.value = false }
}

async function measureContribution() {
  if (!canMeasure.value || measuring.value || busy.value) return
  const source = detail.value
  const request = detailRequestToken
  if (!window.confirm('核算所选执行记录 ' + source.attempt + ' 的覆盖贡献？\n\n将额外在本机执行原项目测试、仅生成文件中的测试，必要时还会运行合并套件。会占用本机时间和资源，不调用模型。JS 和 TS 项目可能复用已安装的 node_modules 并写入工具缓存。请确认信任项目及该批次的执行稿。')) return
  measuring.value = true
  try {
    const job = await api.measureContribution(source.name, {
      runs_dir: props.runsDir, attempt: source.attempt, confirmed: true,
    })
    if (request !== detailRequestToken) return
    emit('toast', { type: 'success', msg: job.deduplicated ? '已有相同核算任务在运行。' : '已提交覆盖贡献核算。' })
    emit('job-started', job)
  } catch (e) {
    if (request === detailRequestToken) emit('toast', { type: 'error', msg: e.message })
  } finally { measuring.value = false }
}

async function openOfflineDraft(name) {
  emit('refresh')
  await openDetail(name)
  if (detail.value?.name === name) {
    tab.value = 'tests'
    testView.value = 'reviewed'
    emit('toast', { type: 'success', msg: '已另存离线草稿，原实验保持不变。' })
  }
}

async function resumeReply(exec) {
  if (!detail.value) return
  busy.value = true
  try {
    const job = await api.resumeReply(detail.value.name, actionPayload({ execute: exec, test_version: 'original' }))
    emit('toast', { type: 'success', msg: job.deduplicated ? '已有相同恢复任务在运行。' : `离线恢复任务已提交：${job.title}` })
    emit('job-started', job)
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally { busy.value = false }
}

async function sample() {
  if (!detail.value || busy.value) return
  busy.value = true
  try {
    const times = Number(actionForm.times)
    if (!Number.isSafeInteger(times) || times < 1 || times > 100) throw new Error('采样次数须在 1–100 之间，且为整数。')
    const payload = {
      runs_dir: props.runsDir, times,
      variant: actionForm.sample_variant, baseline: actionForm.baseline,
      defect_limit: defectCount(actionForm.sample_defect_limit),
    }
    const job = await api.sampleRun(detail.value.name, payload)
    emit('toast', { type: 'success', msg: job.deduplicated ? '已有相同采样任务在运行。' : `采样任务已提交：${job.title}` })
    emit('job-started', job)
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally { busy.value = false }
}

async function removeExperiment(name) {
  const directory = props.runsDir
  if (!name || !directory || busy.value) return
  if (detail.value && (detail.value.name !== name || detail.value.runs_dir !== directory)) return
  if (!detail.value && !props.experiments.some(e => e.name === name)) return
  const request = detailRequestToken
  const space = props.env.preset_runs_dirs?.find(p => p.path === directory)
  const message = [
    '确认删除实验 ' + name + ' 及其目录内的子实验？',
    '实验空间为 ' + (space?.title || space?.label || directory),
    '对应账本记录将被移除，旧聚合报告失效。此操作不可撤销。'
  ].join('\n')
  if (!window.confirm(message)) return
  const finish = props.afterDelete
  let notice
  busy.value = true
  try {
    const result = await api.deleteRun(name, directory)
    notice = result?.warning
      ? { type: 'warning', msg: result.warning }
      : { type: 'success', msg: '实验已删除，请重新聚合。' }
    if (request === detailRequestToken) clearDetail()
  } catch (e) {
    notice = { type: 'error', msg: e.message }
  } finally {
    busy.value = false
    if (finish) finish(directory, notice)
    else {
      emit('toast', notice)
      emit('refresh')
    }
  }
}

watch(() => props.runsDir, () => {
  editorOpen.value = false
  editing.value = []
  checked.value = []
  closed.clear()
  clearFilters()
  detailRequestToken += 1
  detail.value = null
  selectedAttempt.value = ''
})
watch(() => props.openName, async (name) => {
  if (!name) return
  await openDetail(name, props.openAttempt)
  emit('opened')
}, { immediate: true })

defineExpose({ openDetail, clearDetail })
</script>
<style scoped>
.action-panels>.card {min-width:0; margin-bottom:0}
.action-panels .sample-cost {margin-top:10px}
.action-panels .btn-row .muted {flex-basis:100%}
.action-panels .form-grid>.field {margin:0;min-width:0}
.action-panels .form-grid {margin-bottom:16px}
.action-panels .form-grid>.field>label {flex-grow:1}
.action-panels>.card:last-child {grid-column:1/-1}
@media (max-width:1160px){.action-panels{grid-template-columns:minmax(0,1fr)}}

.report-card,.report-summary,.report-results>*{min-width:0;overflow-wrap:anywhere}
.report-summary{margin-bottom:14px}
.report-actions,.report-facts,.report-identity{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.report-actions{justify-content:space-between}
.report-identity{margin:18px 0 8px}
.report-identity h2{margin:0;line-height:1.4;font-size:19px;color:var(--text,#172345);min-width:0}
.report-identity .short-id{font-size:14px;background:#edf0ff;border-radius:7px;padding:4px 8px}
.report-facts{color:var(--muted,#53617a);font-size:13px;gap:5px 16px}
.report-target{overflow:hidden;max-width:32ch;text-overflow:ellipsis;white-space:nowrap}
.report-facts .source-link{font-size:13px}
.report-tools,.report-note{padding:10px 14px;background:#f6f8fe;border-radius:10px;margin-top:10px}
.report-note summary{cursor:pointer}
.report-note p{white-space:pre-wrap}
.report-results{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;margin:18px 0;background:#dfe6f0;border-radius:13px;border:1px solid #dfe6f0;overflow:hidden}
.report-results>.kpi-card{display:flex;flex-direction:column;align-items:flex-start;background:#fff;box-shadow:none;border:none;border-radius:0;position:relative}
.report-results>.kpi-card.issue .kpi-sub{color:#a22c20}
.report-results>.kpi-card.paused{background:#fff9ee}
.report-results .paused .kpi-value,.report-results .paused .kpi-sub{color:#954a0c}
.report-results .inactive .kpi-value{color:#5b6c84;font-weight:550}
.report-results .kpi-method{font-weight:400;font-size:12px;color:#5b6c84}
.report-results .result-link{border:none;background:none;padding:2px 0;margin-top:5px;cursor:pointer;font:inherit;font-size:13px;color:#2857c5;font-weight:550}
.report-results .result-link:hover{text-decoration:underline}
.report-results .metric-track{height:4px;width:100%;border-radius:4px;background:#e4eaf6;overflow:hidden;margin-top:10px}
.report-results .metric-track i{display:block;height:100%;background:#5979ea;border-radius:inherit}
.report-results .kpi-card:nth-child(4) .metric-track i{background:#0b9c93}
.report-card .tabs{gap:12px;row-gap:4px}
.report-card .tabs .tab-btn{font-size:14px}
.report-card .report-output{color:#62728c}
@media(max-width:790px){.report-card .tabs{gap:0}.report-card .tabs .tab-btn{font-size:13px}.report-card .report-output{display:none}}
.report-results .kpi-label{font-size:13px;color:var(--text-secondary,#465779)}
.report-results .kpi-sub{line-height:1.5;overflow-wrap:anywhere;color:#526683;font-size:13px;margin-top:5px}
.report-results .rate{font-size:14px;font-weight:550;white-space:normal;margin-inline-start:3px}
.report-results .tool-rate + .tool-rate{margin-top:8px}
.count-details{margin-bottom:16px}
.source-focus mark{color:#522403;background:#ffe4a0;outline:2px solid #faaf20;outline-offset:1px}
@media(min-width:1360px){.report-results{grid-template-columns:repeat(6,minmax(0,1fr))}}
.report-results .kpi-card{padding:18px 16px}
.report-results .kpi-value{font-size:23px;margin:8px 0 0;display:flex;gap:0 4px;flex-wrap:wrap;align-items:baseline;line-height:1.3;letter-spacing:-.35px;font-variant-numeric:tabular-nums}
.report-results .paused .kpi-value,.report-results .inactive .kpi-value{font-size:21px}
@media(min-width:1360px) and (max-width:1470px){.report-results .kpi-card{padding:16px 12px}.report-results .kpi-sub{font-size:12px}.report-results .kpi-value{font-size:21px}}
.report-fold{border-top:1px solid var(--line,#e1e7f4);padding:0 3px}
.report-fold>summary{cursor:pointer;font-size:14px;line-height:1.65;font-weight:600;color:var(--text,#172345);padding:14px 0}
.report-fold>summary span{margin-left:10px;font-weight:400}
.report-fold[open]{padding-bottom:14px}
.report-fold>summary:hover,.report-fold[open]>summary{color:var(--primary,#4253d8)}
.report-fold>.card{margin:6px 0!important}
.report-path{font-size:12px;color:var(--muted,#53617a);margin-bottom:6px;overflow-wrap:anywhere}
.audit-warning{color:#92400e;font-size:13px}
@media(max-width:1100px){.report-results{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:600px){
  .report-actions .btn-row{gap:5px}
  .report-actions .btn-sm{padding:5px 8px}
  .report-results{gap:1px}
  .report-results .kpi-card{padding:10px}
  .report-results .kpi-value,.report-results .paused .kpi-value,.report-results .inactive .kpi-value{font-size:18px;line-height:1.4}
  .report-results .kpi-label{font-size:12px}
  .report-results .kpi-method{font-size:11px}
  .report-identity{margin:10px 0 5px}
  .report-identity h2{font-size:16px}
  .report-summary{margin-bottom:8px}
  .report-facts{gap:3px 9px}
  .report-card .tabs .tab-btn{min-height:34px;font-size:13px;padding:6px 8px}
  .report-card .report-results{margin:9px 0}
  .report-results .rate{font-size:12px;margin:0 0 0 2px}
  .report-results .kpi-sub{font-size:12px;margin-top:2px}
  .report-fold>summary .muted{display:block;margin-left:15px}
  .report-facts{font-size:12px}
  .report-card :is(.tabs,.btn-row){max-width:100%}
  .report-card .select{max-width:100%}
}
.experiment-block{margin:14px 0 0;min-width:0}
.block-heading,.block-switch,.identity-row{display:flex;align-items:center;gap:8px}
.block-heading{justify-content:space-between;gap:12px;padding:8px 12px;border:1px solid var(--line,#dee5f5);border-radius:10px;background:#f4f7ff}
.block-switch,.edit-label,.source-link{background:none;border:0;color:var(--primary,#4253d8);cursor:pointer;font:inherit;padding:3px 0}
.block-switch{flex:1;min-width:0;text-align:left;color:var(--text,#192951);overflow-wrap:anywhere}
.block-heading .btn{flex:none}
.block-count,.short-id{font-size:12px;font-variant-numeric:tabular-nums;font-weight:650;color:#3f4ebe}
.block-count{background:#e5ebff;border-radius:12px;padding:1px 8px}
.short-id{letter-spacing:.035em}
.identity-head,.identity-cell{min-width:192px;max-width:272px}
.name-label,.name-line{display:flex;align-items:center;gap:8px}
.identity-row input{flex:none;width:14px;height:14px;margin:0;cursor:pointer;accent-color:var(--primary,#4253d8)}
.identity-row .short-id{flex:none;padding:1px 5px;border-radius:5px;line-height:19px;background:#eff3fc;color:#526487;font-size:12px;font-weight:600;letter-spacing:0}
.title-stack{min-width:0;flex:1}
.name-line{gap:3px;min-height:26px}
.row-name{display:block;min-width:0;color:var(--text,#172345);line-height:1.5;white-space:normal;overflow-wrap:anywhere}
.edit-label{display:inline-grid;place-items:center;flex:0 0 26px;width:26px;height:26px;padding:0;color:#687a9b;border-radius:6px}
.edit-label svg{width:15px;height:15px;fill:currentColor}
.edit-label:hover,.edit-label:focus-visible{background:#e6edff;color:var(--primary,#4253d8)}
.edit-label:focus-visible{outline:2px solid currentColor;outline-offset:1px}
.source-link{font-size:12px}
.source-link:hover{text-decoration:underline}
.source-link{display:block;white-space:nowrap}
.row-note{max-width:210px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.edit-actions{justify-content:flex-end;margin-top:20px}
.experiment-table{margin-top:6px}
@media(max-width:720px){.experiment-table tr :is(td,th):last-child{position:static!important}.block-heading{padding:6px 8px}}
.kv-grid.session-facts {display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;background:var(--border);border:1px solid var(--border);border-radius:12px;overflow:hidden;margin-top:12px}
.session-facts .kv-item {min-width:0;background:#fafbff;padding:12px 14px;display:flex;flex-direction:column;align-items:flex-start;gap:4px;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.session-facts .kv-item code {font-size:11px;line-height:1.5;color:#52638a;max-width:100%}
@media(max-width:1040px){.kv-grid.session-facts{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:640px){.kv-grid.session-facts{grid-template-columns:1fr}}
.experiment-table td:last-child .btn-row { display:grid; grid-template-columns:repeat(2,auto); gap:5px; }
.experiment-table td:last-child button { white-space:nowrap; margin:0; }
.display-choice{margin-right:6px;color:var(--muted,#53617a);font-size:13px}
.run-filters .input{flex:1 1 184px;min-width:0}
.run-filters .select{flex:1 1 106px;min-width:0;max-width:194px}
.run-filters button{min-height:36px}
.experiment-table.is-compact{container-type:inline-size}
.is-compact table.data-table{table-layout:fixed;min-width:0}
.is-compact .data-table :is(td,th){min-width:0;padding:10px 8px;overflow-wrap:anywhere;white-space:normal}
.is-compact .data-table th:first-child{width:25%}
.is-compact .data-table th:nth-child(2){width:110px}
.is-compact .data-table th:nth-child(4){width:99px}
.is-compact .data-table th:nth-child(5){width:106px}
.is-compact .data-table th:nth-child(6){width:clamp(134px,14%,183px)}
.experiment-table .result-state :deep(.pill),.experiment-table .role-cell .pill{max-width:100%;white-space:normal;overflow-wrap:anywhere;line-height:1.45}
.is-compact .score-cell .muted{margin-top:4px;line-height:1.5}
.is-compact .data-table .result-state,.is-compact .data-table .score-cell{font-variant-numeric:tabular-nums}
.is-compact .row-name{text-wrap:balance}
.is-compact .model-cell .muted{line-height:1.45}
.is-compact .data-table .model-cell>span {font-weight:500}
.is-compact .data-table td.model-cell{padding-block:7px}
.is-compact .result-state :deep(.run-state){row-gap:4px}
.is-compact .mutation-brief{white-space:normal}
.is-compact .result-state :deep(.pill){padding-inline:7px}
.is-compact .data-table :is(td,th):last-child{position:static;box-shadow:none;width:116px}
.is-compact .data-table td:last-child .btn-row{justify-content:start}
.is-compact .data-table td:last-child button{padding:4px 9px}
.is-compact .model-cell>span,.is-compact .model-cell>.muted,.is-compact .row-note{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%}
.is-compact .row-name{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.experiment-block{container-type:inline-size}
.block-heading input[type="checkbox"]{flex:none;width:14px;height:14px;accent-color:var(--primary,#4253d8);margin:0;cursor:pointer}
.counts-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1px 6px;margin-top:3px}
.experiment-table:not(.is-compact) .data-table{width:100%;min-width:0;table-layout:fixed}
.experiment-table:not(.is-compact) :is(th,td) {
  min-width:0;
  padding:10px 6px;
  overflow-wrap:anywhere;
  font-variant-numeric:tabular-nums;
}
.experiment-table:not(.is-compact) th:first-child{width:18%}
.experiment-table:not(.is-compact) th:nth-child(2){width:94px}
.experiment-table:not(.is-compact) th:nth-child(3){width:10%}
.experiment-table:not(.is-compact) th:nth-child(4){width:114px}
.experiment-table:not(.is-compact) th:nth-child(6){width:9%}
.experiment-table:not(.is-compact) th:nth-child(7){width:11%}
.experiment-table:not(.is-compact) th:nth-child(8){width:6.6%}
.experiment-table:not(.is-compact) th:last-child{width:106px}
.experiment-table:not(.is-compact) .btn.btn-sm{padding-inline:6px}
.experiment-table:not(.is-compact) .result-state :deep(.pill),
.experiment-table:not(.is-compact) .role-cell .pill{padding-inline:6px;text-wrap:balance}
.experiment-table:not(.is-compact) .result-state :deep(.run-state){align-items:flex-start;row-gap:4px}
.experiment-table:not(.is-compact) .score-cell span{font-weight:600}
.experiment-table:not(.is-compact) .row-name{text-wrap:balance}
.experiment-table:not(.is-compact) .row-note{overflow-wrap:anywhere;white-space:normal}
.created-time{display:block;line-height:1.6;margin-top:5px}
.identity-cell:has(input) .created-time{margin-left:22px}
.scope-summary{display:flex;flex-wrap:wrap;gap:0 9px}
.experiment-table:not(.is-compact) :is(.mutation-cell,.row-note){text-wrap:balance}
.full-framework{color:var(--text-muted);line-height:1.5}
@container (min-width:1160px){
  .experiment-table:not(.is-compact) :is(th,td){padding:11px 9px}
  .experiment-table:not(.is-compact) th:nth-child(2){width:104px}
  .experiment-table:not(.is-compact) th:nth-child(4){width:126px}
  .experiment-table:not(.is-compact) th:last-child{width:117px}
}
@container (min-width:1340px){
  .experiment-table:not(.is-compact) th:nth-child(3){width:12%}
  .experiment-table:not(.is-compact) th:nth-child(7){width:12%}
}
/* Split desktop windows: retain all results and actions together without fixed columns covering status labels. */
@container (max-width:1007px){
  .experiment-table:not(.is-compact) .data-table,
  .experiment-table:not(.is-compact) tbody{display:block}
  .experiment-table:not(.is-compact) thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
  .experiment-table:not(.is-compact) thead th{white-space:nowrap}
  .experiment-table:not(.is-compact) tbody tr{
    display:grid;
    grid-template-columns:minmax(0,1.48fr) minmax(104px,.92fr) minmax(0,1.1fr) minmax(114px,1fr) 100px;
    grid-template-areas:"name role model status actions" "cases coverage mutation defects actions";
    gap:10px 14px;
    padding:14px 12px;
    border-bottom:1px solid var(--border);
    align-items:start;
  }
  .experiment-table:not(.is-compact) tbody tr:last-child{border-bottom:0}
  .experiment-table:not(.is-compact) .data-table tbody td{display:block;min-width:0;max-width:none;padding:0;border:0}
  .experiment-table:not(.is-compact) .identity-cell{grid-area:name}
  .experiment-table:not(.is-compact) .role-cell{grid-area:role}
  .experiment-table:not(.is-compact) .model-cell{grid-area:model}
  .experiment-table:not(.is-compact) .result-state{grid-area:status}
  .experiment-table:not(.is-compact) .case-counts{grid-area:cases}
  .experiment-table:not(.is-compact) .score-cell{grid-area:coverage}
  .experiment-table:not(.is-compact) .mutation-cell{grid-area:mutation}
  .experiment-table:not(.is-compact) .defect-cell{grid-area:defects}
  .experiment-table:not(.is-compact) tbody td:last-child{grid-area:actions;align-self:center}
  .experiment-table:not(.is-compact) tbody [data-label]::before{
    content:attr(data-label);display:block;margin-bottom:3px;
    padding-top:7px;border-top:1px solid var(--border);font-size:12px;color:var(--text-muted)
  }
}
@container (max-width:759px){
  .experiment-table:not(.is-compact) tbody tr{
    grid-template-columns:minmax(0,1.48fr) minmax(95px,.92fr) minmax(0,1.1fr) minmax(105px,1fr);
    grid-template-areas:"name role model status" "cases coverage mutation defects" "actions actions actions actions";
    column-gap:10px;
  }
  .experiment-table:not(.is-compact) .data-table tbody td:last-child .btn-row{display:flex;justify-content:flex-start;gap:6px}
}
@container (max-width:535px){
  .experiment-table:not(.is-compact) tbody tr{
    grid-template-columns:minmax(0,1.3fr) minmax(0,1fr);
    grid-template-areas:"name role" "model status" "cases coverage" "mutation defects" "actions actions";
  }
}
@container (min-width:1000px){
  .is-compact .data-table :is(td,th):last-child{width:215px}
  .is-compact .data-table td:last-child button{padding-inline:8px}
  .is-compact .data-table td:last-child .btn-row{display:flex;flex-wrap:nowrap;gap:6px}
  .is-compact .data-table :is(td,th){padding-left:10px;padding-right:10px}
}
@container (min-width:770px) and (max-width:899px){
  .is-compact .data-table th:nth-child(2){width:100px}
  .is-compact .data-table th:nth-child(4){width:90px}
  .is-compact .data-table th:nth-child(5){width:95px}
  .is-compact .data-table th:nth-child(6){width:123px}
}
@container (max-width: 769px){
  .is-compact .data-table, .is-compact tbody{display:block}
  .is-compact thead{position:absolute;clip-path:inset(50%);width:1px;height:1px;overflow:hidden}
  .is-compact .data-table thead th{white-space:nowrap}
  .is-compact tbody tr{display:grid;grid-template-columns:minmax(0,1fr) minmax(144px,36%);gap:9px 12px;align-items:center;padding:11px 12px;border-bottom:1px solid var(--border,#e1e7f4)}
  .is-compact tbody tr:last-child{border-bottom:none}
  .is-compact .data-table tbody td{display:block;max-width:none;width:auto;min-width:0;padding:0;border:0}
  .is-compact .identity-cell{grid-column:1/2}
  .is-compact tbody td:nth-child(even){justify-self:stretch}
  .is-compact .data-table tbody td.score-cell{text-align:left}
  .is-compact .result-state :deep(.run-state){display:grid;grid-template-columns:max-content minmax(0,1fr);justify-items:start;column-gap:6px}
  .is-compact .model-cell .muted:not(:last-child){display:none}
  .is-compact .score-cell{font-size:12px}
  .is-compact .score-cell::before{content:attr(data-label) ' ';color:var(--muted,#53617a)}
  .is-compact .data-table tbody td:last-child{width:100%;grid-column:1/-1}
  .is-compact .data-table tbody td:last-child .btn-row{display:flex;gap:5px}
  .is-compact .data-table tbody td:last-child .btn{padding:4px 8px}
}
@container (min-width:555px) and (max-width:769px){
  .is-compact tbody tr{
    grid-template-columns:minmax(0,1fr) minmax(124px,23%) minmax(152px,27%);
    grid-template-areas:"name role state" "model passed coverage" "actions actions actions";
    gap:10px 14px;
  }
  .is-compact .data-table tbody td.identity-cell{grid-area:name}
  .is-compact .data-table tbody td.role-cell{grid-area:role}
  .is-compact .data-table tbody td.result-state{grid-area:state}
  .is-compact .data-table tbody td.model-cell{grid-area:model}
  .is-compact .data-table tbody td:nth-child(5){grid-area:passed}
  .is-compact .data-table tbody td:nth-child(6){grid-area:coverage}
  .is-compact .data-table tbody td:last-child{grid-area:actions}
}
@container (max-width:410px){
  .is-compact .identity-cell{grid-column:1/-1}
  .is-compact .model-cell{grid-column:1/-1;grid-row:3}
  .is-compact .data-table tbody td.role-cell{grid-row:2;justify-self:start;display:flex;align-items:center;gap:7px}
  .is-compact tbody td:nth-child(4){grid-row:2;grid-column:2}
  .is-compact .edit-label{width:30px;flex-basis:30px;height:30px}
}
@media(max-width:640px){
  .run-filters .input{flex-basis:100%}
  .run-filters .select,.run-filters .expand-filters{flex:1 1 40%;max-width:none}
}
</style>
