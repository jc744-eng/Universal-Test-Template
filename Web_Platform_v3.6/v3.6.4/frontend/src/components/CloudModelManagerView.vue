<template>
  <div data-testid="cloud-model-manager" class="cm-root">
    <el-alert type="primary" :closable="false" show-icon data-testid="cloud-flow-guide" class="cm-flow-alert" style="border:1px solid #bfdbfe;border-radius:10px;margin-bottom:14px">
      <template #title>
        <strong>推荐主流程（普通用户 · 全程平台内操作）</strong>
      </template>
      <div class="small" style="line-height:1.7;margin-top:2px">
        ① 打开登录窗口仅完成本人登录 →
        ② 在本页点击「一键同步余额与可用算力」选 CPU/GPU、查价看<strong>预计剩余显存</strong>并<strong>平台内一键开机</strong> →
        ③ 自动进入工作区后预检显存并加载公开模型 1 次 →
        ④ 直接前往<strong>「实践 1 / 实践 2 / 实践 3」</strong>选 <code>模型来源 = AUP 云端 GPU</code> 测试任意本机项目 →
        ⑤ 全部完成后回本页点击<strong>「卸载内核并一键停机核账」</strong>并一键关联账单进「实验对比」。
      </div>
    </el-alert>
    <WorkspaceDeploy :registered="items" :runs-dir="runsDir" :experiments="experiments"
      @navigate="emit('navigate', $event)" @refresh="emit('refresh')" @toast="emit('toast', $event)" />
    <details class="card legacy-token-drawer" data-testid="legacy-token-panel" :open="cloudOn || hasLegacyCloudProfiles">
      <summary class="legacy-drawer-summary">
        <span>高级 · 服务端 API Token 模式与受管模型注册表</span>
        <el-tag :type="cloudOn ? 'success' : 'info'" size="small" effect="plain" round>{{ cloudOn ? '已启用' : '默认关闭 · 普通用户无需配置' }}</el-tag>
      </summary>
      <div class="legacy-drawer-body">
    <CloudAccounts :loading="refreshing" />
    <ComputePreview />
    <!-- 顶部标题与只读刷新 -->
    <div class="card">
      <div class="card-header cm-wrap">
        <div style="min-width:0">
          <h3 class="card-title">AUP 云端模型管理</h3>
          <div class="muted small" style="margin-top:4px">
            <template v-if="isOfflineSubstitute">离线替代云端执行环境（生产 live 调用链）</template>
            <template v-else>从 Hugging Face 登记公开模型，下载和加载验证前会单独确认费用。</template>
          </div>
        </div>
        <div class="btn-row cm-wrap" style="min-width:0">
          <CloudSwitch :state="overview?.aup_runtime" :blocked="refreshing" @changed="runtimeChanged" />
          <span class="pill" data-testid="cm-last-loaded">只读同步：{{ lastLoadedAt || '未获取' }}</span>
          <button class="btn btn-sm" data-testid="cm-refresh" :disabled="refreshing" @click="refreshAll(false)">
            {{ refreshing ? '刷新中…' : '只读刷新（不启动 GPU）' }}
          </button>
          <button class="btn btn-sm btn-primary" data-testid="cm-add-open" :disabled="!cloudOn || refreshing" @click="openAdd">添加 Hugging Face 模型</button>
        </div>
      </div>
      <div v-if="globalError" class="alert alert-danger" data-testid="cm-global-error">
        <strong>加载失败：</strong>{{ globalError.message }}
        <button class="btn btn-sm" style="margin-left:8px" @click="refreshAll(false)">重试</button>
      </div>
      <div v-if="overview && !cloudOn" class="alert alert-info small" data-testid="cm-disabled">
        身份未核实时仅可查看本地信息。核验后按平台支持范围启用。
        <span v-if="overview.service && !overview.service.token_configured">请先检查连接档案及平台身份核验能力。</span>
      </div>
      <div v-else-if="overview?.service" class="alert alert-info small" data-testid="cm-mode-notice">
        <strong>{{ modeNoticePrefix }}</strong>{{ (overview.safety_notices || []).join(' ') }}
        <span v-if="!overview.service?.configured && overview.service?.message"> · {{ overview.service.message }}</span>
      </div>

      <!-- 顶部资源概览 -->
      <div v-if="cloudOn && overview?.service" class="cm-overview-grid">
        <div class="cm-kpi" data-testid="cm-overview-service">
          <div class="muted small">AUP 云端服务配置</div>
          <div class="cm-kpi-main">{{ serviceStateLabel }}</div>
          <div class="small muted">模式 {{ overview.mode }} · Token {{ overview.service?.token_configured ? '已配置（仅状态）' : '未配置' }} · 元数据源 {{ overview.service?.metadata_configured ? '已配置' : '未配置' }}</div>
          <div class="small muted">连接：{{ overview.server?.connected ? '已连接（只读）' : '未连接/连接失败' }} · 同步 {{ overview.last_sync_time || overview.generated_at }}</div>
        </div>
        <div class="cm-kpi" data-testid="cm-overview-server">
          <div class="muted small">云服务器状态（按需启动）</div>
          <div class="cm-kpi-main">
            <span class="pill" :class="serverPillClass">{{ overview.server?.label || '未知' }}</span>
          </div>
          <div class="small muted">{{ overview.server?.message || '' }}</div>
          <div v-if="overview.server?.running && overview.server?.session_id" class="small mono cm-break">
            当前实例：{{ overview.server.session_id }} · {{ overview.server.operation || '' }}
          </div>
          <div v-if="overview.server?.error" class="small" style="color:#9f1239">错误：{{ overview.server.error }}</div>
        </div>
        <div class="cm-kpi" data-testid="cm-overview-gpu">
          <div class="muted small">GPU 配置 / 显存容量（只读）</div>
          <template v-if="overview.gpu">
            <div class="cm-kpi-main">{{ overview.gpu.gpu_name || overview.gpu.name }} × {{ overview.gpu.count }}</div>
            <div class="small muted">
              显存 {{ overview.gpu.vram_gib ?? '未知' }} GiB<span v-if="overview.gpu.vram_gb">（{{ overview.gpu.vram_gb }} GB）</span>
              · 可用性：{{ overview.gpu.available ? '可用' : ('不可用' + (overview.gpu.reason ? '（' + overview.gpu.reason + '）' : '')) }}
            </div>
            <div class="small muted">环境：PyTorch {{ overview.environment?.pytorch_version || '未知' }} · ROCm {{ overview.environment?.rocm_version || '未知' }} · Transformers {{ overview.environment?.transformers_version || '未获取' }}</div>
          </template>
          <template v-else>
            <div class="cm-kpi-main">未知</div>
            <div class="small muted">尚未获取 GPU 只读信息（不代表可用显存）。</div>
          </template>
        </div>
        <div class="cm-kpi" data-testid="cm-overview-balance">
          <div class="muted small">最近已知余额 / 费率（{{ isLiveMode ? (isOfflineSubstitute ? '离线替代云端只读' : 'AUP 实时只读') : '模拟' }}）</div>
          <div class="cm-kpi-main">{{ overview.balance?.known ? overview.balance.display : '未知' }}</div>
          <div class="small muted">
            最近同步时间：{{ overview.balance?.observed_at || '未获取' }}
            <span v-if="overview.balance?.source"> · 来源 {{ overview.balance.source }}</span>
          </div>
          <div class="small muted">费率：{{ overview.rate?.label || '未知' }}（来源 {{ overview.rate?.source || '未知' }}）· 磁盘剩余 {{ overview.disk?.known ? overview.disk.free_gib + ' GiB' : '未知' }}</div>
        </div>
        <div class="cm-kpi" data-testid="cm-overview-counts">
          <div class="muted small">登记与验证概览</div>
          <div class="cm-kpi-main">模型 {{ overview.counts?.total ?? 0 }} 个</div>
          <div class="small muted">
            已下载/完整 {{ overview.counts?.cached ?? 0 }} · 未下载 {{ overview.counts?.not_downloaded ?? 0 }} ·
            部分/中断 {{ overview.counts?.partial ?? 0 }} · 损坏/缺失 {{ overview.counts?.corrupted ?? 0 }}
          </div>
          <div class="small muted">
            <template v-if="isLiveMode && !isOfflineSubstitute">真实验证通过 {{ overview.counts?.verified_real ?? 0 }} · </template>
            <template v-else-if="isOfflineSubstitute">验证通过 {{ overview.counts?.verified ?? 0 }}（离线替代 {{ overview.counts?.verified_offline_substitute ?? 0 }} / 真实 {{ overview.counts?.verified_real ?? 0 }}）· </template>
            <template v-else>测试环境验证 {{ overview.counts?.verified ?? 0 }} · </template>
            可用于任务 {{ overview.counts?.task_ready ?? 0 }} · 兼容性阻塞 {{ overview.counts?.compatibility_blocked ?? 0 }}
          </div>
        </div>
        <div class="cm-kpi" data-testid="cm-overview-cache">
          <div class="muted small">缓存占用与任务</div>
          <div class="cm-kpi-main">{{ overview.cache?.display || '未知' }}</div>
          <div class="small muted">受管缓存实际占用（{{ isLiveMode ? (isOfflineSubstitute ? '离线替代云端受管缓存' : '真实云端受管缓存') : 'Mock 夹具小型文件' }}）· 根目录标记 {{ overview.cache?.managed_root_label || '未知' }}</div>
          <div class="small muted">
            运行中操作 {{ (overview.active_operations || []).length }} 个 ·
            AUP 测试任务：{{ overview.active_aup_task?.active ? ('运行中 ' + overview.active_aup_task.job_id) : '无' }}
          </div>
          <div class="small muted">默认模型：{{ overview.default_model?.display_name || '未设置' }}</div>
        </div>
      </div>
      <div v-if="overview?.logical_model_weight_note" class="small muted" style="margin-top:8px">{{ overview.logical_model_weight_note }}</div>
    </div>

    <!-- 运行中 / 需处理操作 -->
    <div v-if="displayOps.length" class="card" data-testid="cm-operations-panel">
      <div class="card-header cm-wrap">
        <div>
          <h3 class="card-title">云端操作进度与恢复</h3>
          <div class="muted small">查看下载、验证与删除记录。刷新不会启动 GPU。</div>
        </div>
        <span class="pill" :class="hasActiveOps ? 'pill-primary' : 'pill-muted'">活动 {{ activeOps.length }} · 需处理 {{ attentionOps.length }}</span>
      </div>
      <div v-for="op in displayOps" :key="op.operation_id" class="cm-op-card" :class="'cm-op-' + op.status"
           :data-testid="'cm-op-' + op.operation_id" :data-op-status="op.status">
        <div class="cm-op-head">
          <div style="min-width:0">
            <strong>{{ op.kind_label }}</strong> · {{ op.display_name || op.model_id }}
            <span class="pill" :class="statusPillClass(op.status)" :data-testid="'cm-op-status-' + op.operation_id">{{ op.status_label }}</span>
            <span v-if="op.simulated" class="pill pill-warning">{{ opModePill(op) }}</span>
            <div class="small mono muted cm-break">{{ op.repository_id }} @ {{ op.revision_short }}</div>
          </div>
          <div class="btn-row">
            <button v-if="['pending','running'].includes(op.status)" class="btn btn-sm btn-danger"
                    :data-testid="'cm-op-cancel-' + op.operation_id" @click="cancelOp(op)">取消</button>
            <button v-if="['needs_attention','interrupted'].includes(op.status)" class="btn btn-sm"
                    :data-testid="'cm-op-recover-' + op.operation_id" :disabled="opRecovering === op.operation_id"
                    @click="recoverOp(op)">{{ opRecovering === op.operation_id ? '只读检查中…' : '恢复检查（只读/安全关机）' }}</button>
          </div>
        </div>
        <div class="cm-op-body">
          <div class="small">
            <span class="muted">阶段：</span>{{ op.stage_label }}
            <span v-if="op.kind !== 'delete'"> · 运行参数：{{ op.runtime_minutes }} 分钟 / 预算上限 {{ op.max_credits }} 积分 · 预计最高 {{ op.estimated_max_credits ?? '未知' }} 积分（{{ op.rate_per_minute ?? '未知' }} 积分/分钟 · {{ op.rate_source || '来源未知' }}）</span>
            <span v-if="op.gpu?.name"> · GPU {{ op.gpu.name }} × {{ op.gpu.count || 1 }}</span>
          </div>
          <div v-if="op.kind === 'verify'" class="small muted">
            已用 {{ op.progress.elapsed_seconds ?? '未知' }} 秒 · 剩余 {{ op.progress.available_runtime_seconds ?? '未知' }} 秒
            <span v-if="op.status === 'running'"> · 当前阶段按执行事件更新，无需重复提交</span>
          </div>
          <template v-else-if="op.kind !== 'delete'">
            <div class="cm-progress-line">
              <div class="cm-progress-bar" role="progressbar" :aria-valuenow="op.progress.percent_known ? op.progress.percent : null">
                <div class="cm-progress-fill" :class="{ unknown: !op.progress.percent_known }"
                     :style="{ width: (op.progress.percent_known ? op.progress.percent + '%' : '0%') }"></div>
              </div>
              <span class="small" :data-testid="'cm-op-percent-' + op.operation_id">
                {{ op.progress.percent_known ? ('进度 ' + op.progress.percent_label) : '进度未知（未获取到总字节数）' }}
              </span>
            </div>
            <div class="small muted cm-break">
              当前文件：{{ op.progress.current_file || '未知/无' }} ·
              文件 {{ op.progress.files_completed ?? '未知' }}/{{ op.progress.files_total ?? '未知' }} ·
              字节 {{ op.progress.bytes_label }} ·
              速度 {{ op.progress.speed_label }} · ETA {{ op.progress.eta_label }} ·
              已用 {{ op.progress.elapsed_seconds ?? '未知' }} 秒 · 可用运行时间 {{ op.progress.available_runtime_seconds ?? '未知' }} 秒
              <span v-if="op.progress.resumed_files"> · 续传复用文件 {{ op.progress.resumed_files }}（{{ humanBytes(op.progress.resumed_bytes) }}）</span>
            </div>
          </template>
          <div v-if="op.error_code || op.error_message" class="alert alert-danger small" style="margin-top:6px" :data-testid="'cm-op-error-' + op.operation_id">
            <strong>{{ op.error_code || '失败' }}：</strong>{{ op.error_message }}
          </div>
          <div v-if="op.attention" class="alert alert-warning small" style="margin-top:6px" :data-testid="'cm-op-attention-' + op.operation_id">
            <strong>需人工处理：</strong>{{ op.attention_message }}
            <span v-if="op.needs_recovery">（不会自动重启/续跑/重复扣费；请点击“恢复检查”。）</span>
          </div>
          <div v-if="op.shutdown" class="small" style="margin-top:4px" :data-testid="'cm-op-shutdown-' + op.operation_id">
            <span class="pill" :class="op.shutdown.confirmed ? 'pill-success' : 'pill-danger'">自动关机：{{ op.shutdown.confirmed ? opShutdownLabel(op) : '未确认' }}</span>
            {{ op.shutdown.note }}<span v-if="opBillingText(op)" data-testid="cm-op-billing">{{ opBillingText(op) }}</span>
          </div>
          <div v-if="op.kind === 'verify' && op.result && op.result.verification_state" class="small" style="margin-top:4px" :data-testid="'cm-op-result-' + op.operation_id">
            <span class="pill" :class="verifyPillClass(op.result.verification_state, op.result.simulated)">{{ op.result.verification_state }}（{{ verifyResultLabel(op) }}）</span>
            <span v-if="op.result.metrics && op.result.metrics.load_seconds !== undefined">
              加载 {{ op.result.metrics.load_seconds }}s · 推理 {{ op.result.metrics.inference_seconds }}s ·
              Tokens/s {{ op.result.metrics.tokens_per_second }} · 峰值显存 {{ bytesToGib(op.result.metrics.peak_vram_bytes) }}
            </span>
            <span v-if="op.result.output_preview" class="cm-break"> · 输出预览：{{ op.result.output_preview }}</span>
          </div>
          <div v-if="op.kind === 'download' && op.result && (op.result.files_completed !== undefined || op.result.cache_state)" class="small" style="margin-top:4px" :data-testid="'cm-op-result-' + op.operation_id">
            实际缓存检查：<span class="pill" :class="cachePillClass(op.cache_state_after || op.result.cache_state)">{{ op.cache_state_after || op.result.cache_state || '未知' }}</span>
            <span v-if="op.result.integrity_verified"> · 完整性已校验通过</span>
            <span v-if="op.result.files_completed !== undefined"> · 完成文件 {{ op.result.files_completed }}/{{ op.result.files_total ?? '未知' }}</span>
          </div>
          <div v-if="op.kind === 'delete' && op.result && (op.result.deleted_count !== undefined)" class="small" style="margin-top:4px" :data-testid="'cm-op-result-' + op.operation_id">
            已删除 {{ op.result.deleted_count ?? 0 }} 项，释放 {{ humanBytes(op.result.freed_bytes) }}；
            保留共享 blob：{{ (op.result.preserved_shared_blobs || []).join('、') || '无' }}；实际缓存：{{ op.cache_state_after || '未知' }}
          </div>
          <details class="advanced" style="margin-top:6px">
            <summary>操作详情 / 恢复与安全信息</summary>
            <div class="small cm-break">
              操作 ID：<span class="mono">{{ op.operation_id }}</span> · 创建 {{ op.created_at }} · 开始 {{ op.started_at || '未开始' }} · 结束 {{ op.finished_at || '未结束' }}
              <div v-if="op.server_session">实例归属：session {{ op.server_session.session_id }} · 租约{{ op.server_session.lease_confirmed ? '已确认' : '未确认' }}<span v-if="op.server_session.adopted">（启动响应不确定后只读确认，未重复启动）</span></div>
              <div v-if="op.attention">需处理类型：{{ op.attention.kind }} · {{ op.attention.message }}</div>
              <div>说明：{{ op.note }}</div>
              <pre class="cm-json">{{ pretty(op.result || {}) }}</pre>
            </div>
          </details>
        </div>
      </div>
      <div v-if="opActionMessage" class="alert alert-info small" data-testid="cm-op-action-message">{{ opActionMessage }}</div>
    </div>

    <!-- 模型列表 -->
    <div class="card" data-testid="cm-model-list-card">
      <div class="card-header cm-wrap">
        <div>
          <h3 class="card-title">模型列表</h3>
          <div class="muted small">共 {{ items.length }} 个模型。只有缓存完整并通过加载验证的模型才能用于任务。</div>
        </div>
        <div class="btn-row">
          <button class="btn btn-sm" @click="loadModels" :disabled="modelsLoading">{{ modelsLoading ? '加载中…' : '刷新列表' }}</button>
        </div>
      </div>
      <div v-if="cloudOn || items.length" class="cm-filters">
        <div class="field cm-filter-q">
          <label>搜索（名称 / 仓库 / 架构 / 精度 / 备注）</label>
          <input class="input" v-model="filter.q" data-testid="cm-filter-q" placeholder="例如 Qwen、qwen2、float16" @keyup.enter="loadModels" />
        </div>
        <div class="field">
          <label>缓存状态</label>
          <select class="select" v-model="filter.cache_state" data-testid="cm-filter-cache" @change="loadModels">
            <option value="">全部</option>
            <option v-for="(label, key) in cacheStates" :key="key" :value="key">{{ key }}（{{ label }}）</option>
          </select>
        </div>
        <div class="field">
          <label>兼容性</label>
          <select class="select" v-model="filter.compatibility" data-testid="cm-filter-compat" @change="loadModels">
            <option value="">全部</option>
            <option v-for="(label, key) in compatStates" :key="key" :value="key">{{ key }}（{{ label }}）</option>
          </select>
        </div>
        <div class="field">
          <label>验证状态</label>
          <select class="select" v-model="filter.verified" data-testid="cm-filter-verified" @change="loadModels">
            <option value="">全部</option>
            <option value="true">已验证（有效）</option>
            <option value="false">未验证/失效</option>
          </select>
        </div>
        <div class="field">
          <label>启用</label>
          <select class="select" v-model="filter.enabled" data-testid="cm-filter-enabled" @change="loadModels">
            <option value="">全部</option>
            <option value="true">已启用</option>
            <option value="false">已停用</option>
          </select>
        </div>
        <div class="field">
          <label>排序</label>
          <select class="select" v-model="filter.sort" data-testid="cm-filter-sort" @change="loadModels">
            <option value="updated_at">最近更新</option>
            <option value="created_at">登记时间</option>
            <option value="name">显示名称</option>
            <option value="repository">仓库 ID</option>
            <option value="parameters">参数规模</option>
            <option value="size">逻辑权重大小</option>
            <option value="vram">预计显存</option>
            <option value="cache">缓存状态</option>
            <option value="verification">验证状态</option>
            <option value="last_used">最近使用</option>
          </select>
        </div>
        <div class="field">
          <label>方向</label>
          <select class="select" v-model="filter.order" data-testid="cm-filter-order" @change="loadModels">
            <option value="desc">降序</option>
            <option value="asc">升序</option>
          </select>
        </div>
        <div class="field cm-filter-actions">
          <label>&nbsp;</label>
          <div class="btn-row">
            <button class="btn btn-sm" @click="loadModels" data-testid="cm-filter-apply">应用筛选</button>
            <button class="btn btn-sm" @click="resetFilters">重置</button>
          </div>
        </div>
      </div>

      <div v-if="modelsLoading && !items.length" class="empty">正在读取本地模型注册表…</div>
      <div v-else-if="modelsError" class="alert alert-danger" data-testid="cm-models-error">
        模型列表读取失败：{{ modelsError }}
        <button class="btn btn-sm" style="margin-left:8px" @click="loadModels">重试</button>
      </div>
      <div v-else-if="!items.length" class="empty" data-testid="cm-empty">
        <template v-if="!cloudOn">暂无云端模型登记。启用云端后即可添加模型。</template>
        <template v-else>暂无匹配的模型。可点击“添加 Hugging Face 模型”，填写仓库 ID 或网址。登记不启动 GPU。</template>
      </div>
      <div v-else class="cm-model-grid" data-testid="cm-model-items">
        <div v-for="m in items" :key="m.model_id" class="cm-model-card" :data-testid="'cm-model-' + m.model_id"
             :data-model-id="m.model_id" :data-cache-state="m.cache_state" :data-verification="m.verification_state">
          <div class="cm-model-head">
            <div style="min-width:0">
              <div class="cm-model-title">
                <strong>{{ m.display_name }}</strong>
                <span v-if="m.is_default" class="pill pill-primary">默认模型</span>
                <span v-if="!m.enabled" class="pill pill-muted">已停用</span>
                <span class="pill" :class="cachePillClass(m.cache_state)">缓存：{{ m.cache_state }}（{{ m.cache_label }}）</span>
                <span class="pill" :class="compatPillClass(m.compatibility_state)">兼容性：{{ m.compatibility_label }}</span>
                <span class="pill" :class="verifyPillClass(m.verification_state, m.verification_simulated)">验证：{{ m.verification_label }}</span>
                <span class="pill" :class="m.task_ready ? 'pill-success' : 'pill-muted'" :title="m.task_not_ready_reason">任务可用：{{ m.task_ready ? '是' : '否' }}</span>
                <span v-if="m.verification_state === 'VERIFIED' && m.verification_simulated" class="pill pill-warning">{{ m.verification_offline_substitute ? '离线替代验证（非真实 GPU）' : '模拟验证' }}</span>
              </div>
              <div class="mono small cm-break">{{ m.repository_id }}</div>
            </div>
          </div>
          <div class="cm-kv">
            <div><span class="muted">参数规模：</span>{{ m.parameter_display || '未知' }}（{{ m.architecture || '未知' }} / {{ m.model_type || '未知' }}）</div>
            <div><span class="muted">来源：</span>{{ m.provider }} · {{ m.metadata_source || '未知' }} · {{ m.source_type }}</div>
            <div class="cm-break"><span class="muted">固定 revision：</span><span class="mono">{{ m.resolved_revision }}</span>（输入 {{ m.requested_revision }}）</div>
            <div><span class="muted">精度：</span>{{ m.dtype_label }}（推荐 {{ m.recommended_dtype }}）</div>
            <div><span class="muted">权重格式 / 逻辑大小：</span>{{ m.weight_format }} · {{ m.weight_bytes_display }}（{{ m.weight_bytes_source || '估算来源未知' }}）</div>
            <div><span class="muted">下载文件大小：</span>{{ m.download_transfer_display }}（{{ m.cache_expected_files }} 个文件；显示的逻辑大小为按参数量×精度估算）</div>
            <div><span class="muted">预计显存：</span><strong>{{ m.estimated_vram_display }}</strong>（可用 {{ m.gpu_vram_gib ?? '未知' }} GiB；{{ m.compatibility_state }}）· 输入 {{ m.recommended_context_length }} + 输出 {{ m.max_new_tokens }} / 总上限 {{ m.context_limit ?? '未知' }}<span v-if="m.max_prompt_chars"> · 提示词 {{ m.max_prompt_chars }} 字符</span></div>
            <div><span class="muted">实际缓存占用：</span>{{ m.cache_actual_display }} · 检查时间 {{ m.cache_checked_at || '未获取' }}<span v-if="m.cache_last_error"> · <span style="color:#9f1239">{{ m.cache_last_error }}</span></span></div>
            <div v-if="m.verification_state === 'VERIFIED' && m.verification_metrics">
              <span class="muted">验证性能：</span>加载 {{ m.verification_metrics.load_seconds }}s<span v-if="m.verification_metrics.device_copy_seconds != null">（分词器 {{ m.verification_metrics.tokenizer_seconds }}s，准备权重 {{ m.verification_metrics.weight_open_seconds }}s，转入显存 {{ m.verification_metrics.device_copy_seconds }}s）</span> · 推理 {{ m.verification_metrics.inference_seconds }}s · {{ m.verification_metrics.tokens_per_second }} tokens/s · 峰值显存 {{ bytesToGib(m.verification_metrics.peak_vram_bytes) }}
              · {{ m.verification_timestamp || '时间未知' }} · {{ m.verification_offline_substitute ? '离线替代环境（非真实 GPU）' : (m.verification_simulated ? '模拟环境（非真实 GPU）' : '真实环境') }}
            </div>
            <div><span class="muted">最近使用：</span>{{ m.last_used_time || '未使用' }} · 同步/更新：{{ m.last_sync_time || m.updated_at || '未获取' }} · 创建：{{ m.created_at || '未知' }}</div>
            <div v-if="m.notes"><span class="muted">备注：</span><span class="cm-break">{{ m.notes }}</span></div>
            <div v-if="!m.task_ready && m.task_not_ready_reason"><span class="muted">不可直接用于任务原因：</span>{{ m.task_not_ready_reason }}</div>
          </div>
          <ModelConnection v-if="cloudOn" cloud :model-id="m.model_id" :revision="m.resolved_revision"
            :test-id="'cm-connection-' + m.model_id" />
          <div v-if="cloudOn" class="btn-row cm-model-actions">
            <button class="btn btn-sm" :data-testid="'cm-detail-btn-' + m.model_id" @click="openDetail(m.model_id)">详情/预检</button>
            <button class="btn btn-sm" :data-testid="'cm-cache-check-' + m.model_id" :disabled="detailCacheBusyId === m.model_id" @click="quickCacheCheck(m)">检查缓存</button>
            <button class="btn btn-sm" :data-testid="'cm-download-btn-' + m.model_id" :disabled="downloadDisabled(m)"
                    :title="downloadDisabledReason(m)" @click="openDownload(m)">{{ m.cache_state === 'PARTIAL' ? '重新下载（续传）' : (m.cache_state === 'CACHED' ? '已缓存（无需下载）' : '下载到云端') }}</button>
            <button class="btn btn-sm" :data-testid="'cm-verify-btn-' + m.model_id" :disabled="verifyDisabled(m)"
                    :title="verifyDisabledReason(m)" @click="openVerify(m)">{{ canInspectExisting(m) ? "核验已有云端缓存" : "加载验证" }}</button>
            <button class="btn btn-sm btn-primary" v-if="!m.is_default" :disabled="!m.enabled" :data-testid="'cm-set-default-' + m.model_id"
                    @click="setDefault(m)">设为默认</button>
            <button class="btn btn-sm" :data-testid="'cm-edit-btn-' + m.model_id" @click="openEdit(m)">编辑</button>
            <button class="btn btn-sm btn-danger" :data-testid="'cm-delete-btn-' + m.model_id" :disabled="deleteDisabled(m)"
                    :title="deleteDisabledReason(m)" @click="openDelete(m)">安全删除云端缓存</button>
            <button class="btn btn-sm btn-danger" :data-testid="'cm-remove-btn-' + m.model_id" @click="openRemove(m)">移除本地登记</button>
          </div>
          <div v-if="cloudOn && m.cache_state === 'CACHED'" class="small muted" style="margin-top:4px">云端受管缓存已完整存在：下载按钮已禁用（无需再次启动 GPU/扣费）；请直接进行加载验证。移除本地登记不会删除该缓存。</div>
        </div>
      </div>
    </div>
      </div>
    </details>

    <!-- 添加模型弹窗 -->
    <div v-if="addOpen" class="cm-overlay">
      <div class="cm-modal" role="dialog" aria-modal="true" data-testid="cm-add-modal">
        <div class="cm-modal-head">
          <h3 class="card-title">添加 Hugging Face 云端模型（公开模型）</h3>
          <div class="btn-row">
            <button class="btn btn-sm" type="button" data-testid="cm-add-reset" :disabled="addSaving" @click="resetAdd">重置</button>
            <button class="btn btn-sm" type="button" :disabled="addSaving" @click="closeAdd">关闭</button>
          </div>
        </div>
        <div class="cm-modal-body" :inert="addSaving">
          <div v-if="!cloudOn" class="alert alert-warning small" role="status">
            云端连接已关闭，已保留填写内容。请关闭此窗口并重新启用云端，再继续检查。
          </div>
          <div v-else class="alert alert-info small">
            关闭后可继续填写，刷新网页会清空草稿。登记只读取公开元数据，不下载权重、不启动 GPU。
            <span v-if="isOfflineSubstitute">当前仅使用本地回环替代 HF。</span>
          </div>
          <div class="form-grid">
            <div class="field" style="grid-column: span 2">
              <label>公开仓库 ID 或规范 Hugging Face 页面 URL</label>
              <input class="input" v-model="addForm.repository_input" data-testid="cm-add-repo" placeholder="如 Qwen/Qwen2.5-Coder-7B-Instruct 或 https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct" />
              <span class="field-hint">服务器只允许从受控来源获取；不接受任意 URL 由服务器直接访问，不支持私有/受限（gated）模型。</span>
            </div>
            <div class="field">
              <label>分支 / 标签 / revision（留空默认 main）</label>
              <input class="input mono" v-model="addForm.revision" data-testid="cm-add-revision" placeholder="main 或 v1.0 或 40 位 commit SHA" />
              <span class="field-hint">分支/标签会解析并固定为真实 commit；无法解析会明确报错，不会静默改用变化中的 main。</span>
            </div>
            <div class="field">
              <label>显示名称（可选）</label>
              <input class="input" v-model="addForm.display_name" data-testid="cm-add-display-name" placeholder="留空使用仓库名" />
            </div>
            <div class="field">
              <label>推理精度 dtype</label>
              <select class="select" v-model="addForm.dtype" data-testid="cm-add-dtype">
                <option value="">自动（使用模型元数据推荐精度）</option>
                <option value="float16">float16（FP16）</option>
                <option value="bfloat16">bfloat16（BF16）</option>
                <option value="float32">float32（FP32）</option>
              </select>
            </div>
            <div class="field">
              <label>提示词输入预算（Token）</label>
              <input class="input" type="number" min="256" :max="modelBounds?.context_limit ? modelBounds.context_limit - (addForm.max_new_tokens || 1) : undefined" placeholder="留空按模型配置估算" v-model.number="addForm.context_length" data-testid="cm-add-context" />
            </div>
            <div class="field">
              <label>最大输出（Token）</label>
              <input class="input" type="number" min="1" :max="outputSpace(modelBounds, addForm.context_length)" placeholder="留空按配置预分配" v-model.number="addForm.max_new_tokens" data-testid="cm-add-max-new" />
              <span v-if="addForm.context_length && addForm.max_new_tokens" class="field-hint">输入与输出合计 {{ Number(addForm.context_length) + Number(addForm.max_new_tokens) }} Token。</span>
            </div>
            <div class="field">
              <label>提示词字符上限（可选）</label>
              <input class="input" type="number" min="1" placeholder="留空可在实践中设置" v-model.number="addForm.max_prompt_chars" data-testid="cm-add-chars" />
              <span class="field-hint">字符和 Token 分开检查，模型只声明 Token 容量。</span>
            </div>
            <div style="grid-column:1 / -1" class="small">
              <button class="btn btn-sm" type="button" data-testid="cm-read-limits" :disabled="!cloudOn || addChecking || addSaving || !addForm.repository_input.trim()" @click="runAddCheck(true)">读取模型参数</button>
              <span v-if="!modelBounds" class="muted"> 只读模型资料和云端状态，不启动 GPU。可在读取后自行分配。</span>
              <div v-else class="alert alert-info" style="margin-top:6px" data-testid="cm-model-limits">
                仓库配置 · {{ modelBounds.resolved_revision?.slice(0, 12) }} · 总上下文 {{ modelBounds.context_limit ?? '未知' }} Token · 独立输出上限 {{ modelBounds.output_limit ?? '未声明' }}
                <span v-if="modelBounds.context_limit && addForm.context_length"> · 当前输入下可分配输出 {{ outputSpace(modelBounds, addForm.context_length) }} Token</span>
              </div>
            </div>
            <div class="field">
              <label>用途</label>
              <input class="input" v-model="addForm.purpose" data-testid="cm-add-purpose" placeholder="例如 代码生成/测试生成推理" />
            </div>
            <div class="field" style="grid-column: span 2">
              <label>备注</label>
              <textarea class="textarea" v-model="addForm.notes" data-testid="cm-add-notes" placeholder="可选备注（不填写任何 Token/密钥）"></textarea>
            </div>
          </div>
          <div class="btn-row">
            <label class="checkbox-row"><input type="checkbox" v-model="addForm.allow_auto_download" data-testid="cm-add-auto-download" /><span>允许自动下载（allow_auto_download；仍受后端预算与明确确认保护，默认关闭）</span></label>
            <label class="checkbox-row"><input type="checkbox" v-model="addForm.is_default" data-testid="cm-add-default" /><span>设为默认模型</span></label>
            <label class="checkbox-row"><input type="checkbox" v-model="addForm.enabled" data-testid="cm-add-enabled" /><span>启用</span></label>
          </div>

          <ModelConnection v-if="cloudOn" :key="overview?.aup_runtime?.revision" cloud test-id="cm-connection-add" :repository="addForm.repository_input" :revision="addForm.revision" />
          <div v-if="addBudgetIssue" class="alert alert-danger" role="alert" data-testid="cm-add-error">{{ addBudgetIssue }}</div>
          <div v-else-if="addError" class="alert alert-danger" data-testid="cm-add-error">
            <strong>{{ addError.code || '检查失败' }}：</strong>{{ addError.message }}
            <ul v-if="addError.errors && addError.errors.length > 1" class="plain-list small"><li v-for="(e,i) in addError.errors" :key="i">{{ e }}</li></ul>
          </div>

          <div class="btn-row" style="margin-top:10px">
            <button class="btn" data-testid="cm-add-check-btn" :disabled="!!addBudgetIssue || !cloudOn || addChecking || addSaving || !addForm.repository_input.trim()" @click="runAddCheck(false)">
              {{ addChecking ? '正在获取元数据/预检…' : '检查元数据与兼容性（不保存）' }}
            </button>
            <button class="btn btn-primary" data-testid="cm-add-save-btn" :disabled="!!addBudgetIssue || !cloudOn || addSaving || !addCheck?.can_save || !addCheck.registration_check_id" @click="saveAdd">
              {{ addSaving ? '保存中…' : (addCheck?.would_duplicate ? '重复登记（已存在）' : '保存本地登记') }}
            </button>
            <span class="small muted" v-if="cloudOn && !addCheck">修改参数后请重新检查，再保存。</span>
            <span v-if="addCheck?.registration_check_id" class="small muted" data-testid="cm-save-note">本次预检 {{ addCheck.registration_ttl_seconds / 60 }} 分钟内有效。保存只写入本地，不再访问 Hugging Face 或 AUP。</span>
          </div>

          <div v-if="addCheck" class="cm-check-result" data-testid="cm-add-check-result">
            <div class="alert" :class="addCheck.would_duplicate ? 'alert-danger' : 'alert-success'">
              <strong>{{ addCheck.would_duplicate ? '重复登记：该模型+固定 revision 已存在' : '元数据解析完成（仅干跑预检）' }}</strong>
              <span class="pill pill-warning" style="margin-left:6px">不启动 GPU / 不扣费</span>
              <div class="small" style="margin-top:4px">
                <div class="cm-break">仓库：<span class="mono">{{ addCheck.preview?.record_preview?.repository_id || addCheck.repository_id }}</span> · 输入 {{ addCheck.requested_revision }} → 固定 revision <span class="mono">{{ addCheck.resolved_revision }}</span>（{{ addCheck.resolved_from }}）</div>
                <div>来源 {{ addCheck.metadata_source }} · 架构 {{ addCheck.preview?.architecture }}（{{ addCheck.preview?.model_type }}）· 参数规模 {{ addCheck.preview?.parameter_display }} · 权重格式 {{ addCheck.preview?.weight_format }}</div>
                <div>逻辑权重 {{ addCheck.preview?.weight_bytes_display }} · 需下载的文件 {{ addCheck.preview?.required_files_count }} 个 · 分片 {{ (addCheck.preview?.shards || []).length }} · 缺失分片 {{ (addCheck.preview?.missing_shards || []).join('、') || '无' }}</div>
                <div>选中精度 {{ addCheck.preview?.selected_dtype_label }}（推荐 {{ addCheck.preview?.recommended_dtype }}）· 输入 {{ addCheck.preview?.recommended_context_length }} + 输出 {{ addCheck.preview?.max_new_tokens }} = {{ addCheck.preview?.recommended_context_length + addCheck.preview?.max_new_tokens }} Token · 模型总上限 {{ addCheck.preview?.context_limit ?? '未知' }}</div>
                <div>缓存状态：{{ addCheck.preview?.cache_state }}（{{ addCheck.preview?.cache_label }}）</div>
                <div v-if="addCheck.would_duplicate">已存在模型 ID：<span class="mono">{{ addCheck.existing_model_id }}</span>（同一模型不同 revision 可分别登记；相同模型+固定 revision 禁止重复登记）。</div>
              </div>
            </div>
            <div v-if="addCheck.warnings && addCheck.warnings.length" class="alert alert-warning small">
              <strong>元数据/预检警告：</strong>
              <ul class="plain-list"><li v-for="(w,i) in addCheck.warnings" :key="i">{{ w }}</li></ul>
            </div>
            <div v-if="addCheck.preview?.compatibility" class="cm-compat-box" data-testid="cm-add-compat">
              <div class="cm-compat-head">
                <strong>兼容性与容量预检：</strong>
                <span class="pill" :class="compatPillClass(addCheck.preview.compatibility.status)">{{ addCheck.preview.compatibility.status }} · {{ addCheck.preview.compatibility.label }}</span>
              </div>
              <div class="small" style="margin-top:4px">{{ addCheck.preview.compatibility.detail }}</div>
              <div v-if="addCheck.preview.compatibility.vram" class="kv-grid" style="margin-top:6px">
                <div class="kv-item"><span class="muted">权重（逻辑估算）</span><strong>{{ addCheck.preview.compatibility.vram.components?.weights?.gib }} GiB</strong></div>
                <div class="kv-item"><span class="muted">KV Cache</span><strong>{{ addCheck.preview.compatibility.vram.components?.kv_cache?.gib }} GiB</strong></div>
                <div class="kv-item"><span class="muted">运行开销</span><strong>{{ addCheck.preview.compatibility.vram.components?.overhead?.gib }} GiB</strong></div>
                <div class="kv-item"><span class="muted">安全余量</span><strong>{{ addCheck.preview.compatibility.vram.components?.safety_margin?.gib }} GiB</strong></div>
                <div class="kv-item"><span class="muted">预计总显存</span><strong>{{ addCheck.preview.compatibility.vram.estimated_total_gib }} GiB</strong></div>
                <div class="kv-item"><span class="muted">GPU 可用显存</span><strong>{{ addCheck.preview.compatibility.vram.gpu_available_vram_bytes ? bytesToGib(addCheck.preview.compatibility.vram.gpu_available_vram_bytes) : '未知' }}</strong></div>
                <div class="kv-item"><span class="muted">利用率</span><strong>{{ addCheck.preview.compatibility.vram.utilization_percent ?? '未知' }}%</strong></div>
                <div class="kv-item"><span class="muted">磁盘可用</span><strong>{{ addCheck.preview.compatibility.disk?.free_display || (addCheck.preview.compatibility.disk?.free_bytes != null ? humanBytes(addCheck.preview.compatibility.disk.free_bytes) : '未知') }}</strong></div>
              </div>
              <div class="small muted" style="margin-top:4px">{{ addCheck.preview.compatibility.vram.formula?.notation || 'GiB = 1024³ 字节；GB = 1000³ 字节；估算通过≠已真实验证。' }}</div>
              <ul v-if="(addCheck.preview.compatibility.blocking_issues || []).length" class="plain-list small" style="color:#9f1239">
                <li v-for="(b,i) in addCheck.preview.compatibility.blocking_issues" :key="i">阻塞：{{ typeof b === 'string' ? b : (b.label || b.code || JSON.stringify(b)) }}</li>
              </ul>
              <ul v-if="(addCheck.preview.compatibility.unknown_issues || []).length" class="plain-list small">
                <li v-for="(u,i) in addCheck.preview.compatibility.unknown_issues" :key="i">未知项：{{ typeof u === 'string' ? u : (u.label || u.code || JSON.stringify(u)) }}</li>
              </ul>
              <details class="advanced">
                <summary>切换精度/上下文重新预检（可选）</summary>
                <div class="form-grid">
                  <div class="field"><label>dtype</label>
                    <select class="select" v-model="addForm.dtype"><option value="">自动推荐</option><option value="float16">float16</option><option value="bfloat16">bfloat16</option><option value="float32">float32</option></select></div>
                  <div class="field"><label>context_length</label><input class="input" type="number" v-model.number="addForm.context_length" /></div>
                  <div class="field"><label>max_new_tokens</label><input class="input" type="number" v-model.number="addForm.max_new_tokens" /></div>
                </div>
                <div class="small muted">修改后需重新点击“检查元数据与兼容性”。兼容性阻塞的模型仍可登记（用于查看/记录），但下载与加载验证会被后端拒绝。</div>
              </details>
            </div>
            <details class="advanced">
              <summary>高级详情（元数据 / 解析结果 JSON）</summary>
              <pre class="cm-json">{{ pretty(addCheck.preview?.compatibility || {}) }}</pre>
            </details>
          </div>
        </div>
      </div>
    </div>

    <!-- 编辑弹窗 -->
    <div v-if="editOpen" class="cm-overlay">
      <div class="cm-modal" role="dialog" aria-modal="true" data-testid="cm-edit-modal">
        <div class="cm-modal-head">
          <h3 class="card-title">编辑模型登记（{{ editModel?.display_name }}）</h3>
          <button class="btn btn-sm" @click="editOpen = false">关闭</button>
        </div>
        <div class="cm-modal-body">
          <div class="alert alert-info small">
            不可修改项：来源、仓库 ID、固定 revision、架构、参数规模、缓存 key（防止绕过固定版本与验证绑定）。
            修改精度或兼容性会重新预检并使旧验证失效；修改不会自动下载或启动 GPU。
          </div>
          <div class="form-grid">
            <div class="field"><label>显示名称</label><input class="input" v-model="editForm.display_name" data-testid="cm-edit-display-name" /></div>
            <div class="field"><label>启用</label>
              <select class="select" v-model="editForm.enabled"><option :value="true">启用</option><option :value="false">停用</option></select>
            </div>
            <div class="field"><label>推理精度 dtype</label>
              <select class="select" v-model="editForm.selected_dtype" data-testid="cm-edit-dtype">
                <option value="float16">float16（FP16）</option><option value="bfloat16">bfloat16（BF16）</option><option value="float32">float32（FP32）</option>
              </select>
            </div>
            <div class="field"><label>输入预算</label><input class="input" type="number" min="256" v-model.number="editForm.recommended_context_length" data-testid="cm-edit-context" /></div>
            <div class="field"><label>最大生成 Token</label><input class="input" type="number" min="1" :max="outputSpace(editModel, editForm.recommended_context_length)" v-model.number="editForm.max_new_tokens" data-testid="cm-edit-max-new" /></div>
            <div class="field"><label>提示词字符上限</label><input class="input" type="number" min="1" v-model.number="editForm.max_prompt_chars" data-testid="cm-edit-chars" placeholder="留空可在实践中设置" /></div>
            <div class="small" style="grid-column:1 / -1">配置总上下文 {{ editModel.context_limit ?? '未知' }} Token · 当前输入下可分配输出 {{ outputSpace(editModel, editForm.recommended_context_length) ?? '未知' }} Token</div>
            <div class="field"><label>允许自动下载</label>
              <label class="checkbox-row"><input type="checkbox" v-model="editForm.allow_auto_download" /><span>allow_auto_download</span></label>
            </div>
            <div class="field" style="grid-column: span 2"><label>备注</label><textarea class="textarea" v-model="editForm.notes" data-testid="cm-edit-notes"></textarea></div>
          </div>
          <div v-if="editBudgetIssue" class="alert alert-danger" role="alert" data-testid="cm-edit-error">{{ editBudgetIssue }}</div>
          <div v-else-if="editError" class="alert alert-danger" data-testid="cm-edit-error">{{ editError.code ? editError.code + '：' : '' }}{{ editError.message }}</div>
          <div class="btn-row">
            <button class="btn btn-primary" data-testid="cm-edit-save-btn" :disabled="editSaving || !!editBudgetIssue" @click="saveEdit">{{ editSaving ? '保存中…' : '保存修改' }}</button>
            <button class="btn" @click="editOpen = false">取消</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 移除本地登记弹窗 -->
    <div v-if="removeOpen" class="cm-overlay">
      <div class="cm-modal cm-modal-sm" role="dialog" aria-modal="true" data-testid="cm-remove-modal">
        <div class="cm-modal-head">
          <h3 class="card-title">移除本地登记（{{ removeTarget?.display_name }}）</h3>
          <button class="btn btn-sm" @click="removeOpen = false">关闭</button>
        </div>
        <div class="cm-modal-body">
          <div class="alert alert-warning small">
            <strong>仅移除本地注册表登记：</strong>不会启动 GPU、不会扣费、<strong>不会删除云端受管缓存文件</strong>，
            不影响其他模型与历史任务配置快照（历史任务保留提交时冻结的模型信息）。如需删除缓存文件，请单独使用“安全删除云端缓存”。
          </div>
          <div class="small" style="margin-top:6px">
            仓库：<span class="mono cm-break">{{ removeTarget?.repository_id }}</span><br />
            固定 revision：<span class="mono">{{ removeTarget?.resolved_revision }}</span><br />
            当前缓存状态：{{ removeTarget?.cache_state }}（{{ removeTarget?.cache_label }}；移除登记后云端缓存仍保留，原样保留）
          </div>
          <div v-if="removeTarget?.is_default" class="alert alert-warning small" style="margin-top:8px" data-testid="cm-remove-default-policy">
            <strong>该模型是当前默认模型：</strong>移除时必须明确默认模型处理策略：
            <label class="checkbox-row" style="margin-top:4px"><input type="radio" value="promote_next" v-model="removeStrategy" /><span>promote_next：将下一个已启用模型设为默认</span></label>
            <label class="checkbox-row"><input type="radio" value="clear" v-model="removeStrategy" /><span>clear：暂无默认模型（测试任务回退历史固定 Qwen 基线）</span></label>
          </div>
          <div v-if="removeError" class="alert alert-danger" data-testid="cm-remove-error">{{ removeError.code ? removeError.code + '：' : '' }}{{ removeError.message }}</div>
          <div class="btn-row" style="margin-top:10px">
            <button class="btn btn-danger" data-testid="cm-remove-confirm-btn" :disabled="removeBusy || (removeTarget?.is_default && !removeStrategy)" @click="confirmRemove">
              {{ removeBusy ? '移除中…' : '确认移除本地登记（不删缓存）' }}
            </button>
            <button class="btn" @click="removeOpen = false">取消</button>
          </div>
        </div>
      </div>
    </div>

    <!-- 下载模型弹窗 -->
    <div v-if="dlOpen && dlModel" class="cm-overlay">
      <div class="cm-modal" role="dialog" aria-modal="true" data-testid="cm-download-modal">
        <div class="cm-modal-head">
          <h3 class="card-title">云端下载：{{ dlModel.display_name }}</h3>
          <button class="btn btn-sm" @click="closeDownload">关闭</button>
        </div>
        <div class="cm-modal-body">
          <div class="small cm-break">
            <span class="mono">{{ dlModel.repository_id }}</span> @ <span class="mono">{{ dlModel.resolved_revision }}</span>
            · 精度 {{ dlModel.dtype_label }} · {{ isLiveMode ? '实际传输' : '夹具实际传输' }} {{ dlModel.download_transfer_display }} · 缓存状态 {{ dlModel.cache_state }}（{{ dlModel.cache_label }}）
          </div>
          <div class="alert alert-warning small" style="margin-top:8px">
            <strong>费用与生命周期提示：</strong>下载将由后端检查预算并启动 <strong>1 次</strong>{{ isLiveMode ? (isOfflineSubstitute ? '离线替代云端受控实例（生产 live 调用链）' : '真实 AUP 云端 GPU 实例') : '受控（模拟）云端 GPU 实例' }}（完成后自动关闭、不自动续时、不自动重启）；
            任何可能产生费用的操作都需要明确确认与后端一次性令牌。页面刷新/轮询/重试不会启动服务器。
          </div>
          <div class="form-grid" style="margin-top:8px">
            <div class="field"><label>本次运行时长 runtime_minutes（1..240 分钟，默认 20）</label>
              <input class="input" type="number" min="1" max="240" :disabled="dlPreflighting" v-model.number="dlForm.runtime_minutes" data-testid="cm-download-runtime" @input="invalidateDlPreflight" /></div>
            <div class="field"><label>本次积分上限（必填）</label>
              <input class="input" type="number" min="1" step="1" placeholder="填写本次积分上限" :disabled="dlPreflighting" v-model.number="dlForm.max_credits" data-testid="cm-download-max-credits" @input="invalidateDlPreflight" /></div>
          </div>
          <div class="btn-row">
            <button class="btn" data-testid="cm-download-preflight-btn" :disabled="dlPreflighting || !validBudget(dlForm)" @click="runDownloadPreflight">
              {{ dlPreflighting ? '只读预检中…' : '执行只读费用预检' }}
            </button>
            <span class="small muted">只读预检不启动 GPU、不扣费。</span>
          </div>

          <div v-if="dlError" class="alert alert-danger" data-testid="cm-download-error">
            <strong>{{ dlError.code || '预检失败' }}：</strong>{{ dlError.message }}
            <div v-if="dlError.compatibility" class="small" style="margin-top:4px">兼容性：{{ dlError.compatibility.status }} · {{ dlError.compatibility.label }} — {{ dlError.compatibility.detail }}</div>
          </div>

          <div v-if="dlPreflight" class="cm-cost-box" data-testid="cm-download-preflight">
            <template v-if="dlPreflight.already_cached">
              <div class="alert alert-success small">
                <strong>云端受管缓存已完整存在（CACHED）：</strong>无需重新启动 GPU 或重新下载/扣费；可直接进行加载验证。
              </div>
              <div class="btn-row"><button class="btn btn-primary" data-testid="cm-download-goto-verify" @click="gotoVerifyFromDownload">进行加载验证</button></div>
            </template>
            <template v-else>
              <div class="alert" :class="dlPreflight.ok ? 'alert-success' : 'alert-danger'">
                <strong>只读费用预检：</strong>
                GPU {{ dlPreflight.gpu?.name || dlPreflight.gpu?.gpu_name || '未知' }} × {{ dlPreflight.gpu?.count ?? '未知' }}
                · 费率 {{ dlPreflight.rate_per_minute ?? '未知' }} {{ rateUnitForUi }}（来源 {{ dlPreflight.rate_source || '未知' }}）
                · 运行 {{ dlPreflight.runtime_minutes }} 分钟
                · 预计最高 <strong>{{ dlPreflight.estimated_max_credits }} 积分</strong>
                · 预算上限 {{ dlPreflight.max_credits }} 积分
                · 最坏费用≤预算：{{ dlPreflight.worst_case_within_credits ? '是' : '否' }}
              </div>
              <div class="kv-grid" style="margin-top:6px">
                <div class="kv-item"><span class="muted">账户余额（{{ isLiveMode ? (isOfflineSubstitute ? '离线替代云端只读' : 'AUP 云端只读') : '模拟' }}）</span><strong>{{ dlPreflight.balance_display }}（观测时间 {{ dlPreflight.balance_observed_at || '未获取' }}）</strong></div>
                <div class="kv-item"><span class="muted">余额覆盖预计最高费用</span><strong>{{ dlPreflight.balance_covers_estimate ? '是' : '否/未知' }}</strong></div>
                <div class="kv-item"><span class="muted">兼容性</span><strong>{{ dlPreflight.compatibility?.status }} · {{ dlPreflight.compatibility?.label }}</strong></div>
                <div class="kv-item"><span class="muted">磁盘/显存</span><strong>磁盘可用 {{ humanBytes(dlPreflight.disk_free_bytes) }} · 预计显存 {{ dlPreflight.compatibility?.vram?.estimated_total_gib }} GiB / GPU {{ dlPreflight.compatibility?.vram?.gpu_available_vram_bytes ? bytesToGib(dlPreflight.compatibility.vram.gpu_available_vram_bytes) : '未知' }}</strong></div>
                <div class="kv-item"><span class="muted">云服务器当前</span><strong>{{ dlPreflight.server_running ? '运行中（将拒绝重复启动）' : '未启动（确认后启动 1 次）' }}</strong></div>
                <div class="kv-item"><span class="muted">确认令牌有效期</span><strong>{{ dlPreflight.confirm_expires_at || '未签发' }}（{{ dlPreflight.confirm_ttl_seconds ?? 0 }} 秒，一次性）</strong></div>
              </div>
              <div v-if="(dlPreflight.warnings || []).length" class="alert alert-warning small" style="margin-top:6px">
                <ul class="plain-list"><li v-for="(w,i) in dlPreflight.warnings" :key="i">{{ w }}</li></ul>
              </div>
              <div class="small muted" style="margin-top:4px">{{ dlPreflight.note }}</div>
              <label class="checkbox-row" style="margin-top:8px" data-testid="cm-download-confirm-row">
                <input type="checkbox" v-model="dlConfirmed" data-testid="cm-download-confirm-checkbox" />
                <span><strong>我已核对并确认：</strong>GPU {{ dlPreflight.gpu?.name || '未知' }} × {{ dlPreflight.gpu?.count ?? 1 }}；当前有效费率 {{ dlPreflight.rate_per_minute }} 积分/分钟（{{ dlPreflight.rate_source }}）；
                请求运行 {{ dlPreflight.runtime_minutes }} 分钟；预计最高 {{ dlPreflight.estimated_max_credits }} 积分；预算上限 {{ dlPreflight.max_credits }} 积分；
                  余额 {{ dlPreflight.balance ?? '未知' }}；同意启动 1 次{{ isLiveMode ? (isOfflineSubstitute ? '离线替代受控云端' : '真实 AUP 受控云端') : '受控（模拟）云端' }}实例下载模型，完成后自动关闭，不自动续时/不自动重启。</span>
              </label>
              <div class="btn-row" style="margin-top:8px">
                <button class="btn btn-primary" data-testid="cm-download-start-btn"
                        :disabled="dlStarting || !dlPreflight.confirm_token || !dlConfirmed || !dlPreflight.ok || !dlPreflight.needs_start"
                        @click="startDownload">{{ dlStarting ? '正在提交确认令牌…' : (isLiveMode ? (isOfflineSubstitute ? '确认并开始云端下载（离线替代云端）' : '确认并开始云端下载（真实云端）') : '确认并开始云端下载（模拟）') }}</button>
                <span class="small muted" v-if="!dlConfirmed">需先勾选确认；后端仍会校验一次性令牌、预算、并发与实例归属。</span>
              </div>
            </template>
            <details class="advanced">
              <summary>兼容性与显存分解 / 预检 JSON</summary>
              <div class="small">{{ dlPreflight.compatibility?.detail }}</div>
              <pre class="cm-json">{{ pretty(dlPreflight) }}</pre>
            </details>
          </div>
          <div v-if="dlStartError" class="alert alert-danger" data-testid="cm-download-start-error">
            <strong>{{ dlStartError.code || '提交失败' }}：</strong>{{ dlStartError.message }}
          </div>

          <div v-if="dlOperation" class="cm-op-inline" data-testid="cm-download-progress">
            <div class="small">
              <strong>下载操作：</strong>{{ dlOperation.operation_id }} ·
              <span class="pill" :class="statusPillClass(dlOperation.status)" :data-testid="'cm-download-status'">{{ dlOperation.status_label }}</span>
              <span class="pill" :class="isLiveMode ? (isOfflineSubstitute ? 'pill-warning' : 'pill-primary') : 'pill-warning'">{{ opModePill(dlOperation) }}</span> · {{ dlOperation.stage_label }}
            </div>
            <div class="cm-progress-line">
              <div class="cm-progress-bar" role="progressbar" :aria-valuenow="dlOperation.progress.percent_known ? dlOperation.progress.percent : null">
                <div class="cm-progress-fill" :class="{ unknown: !dlOperation.progress.percent_known }" :style="{ width: dlOperation.progress.percent_known ? dlOperation.progress.percent + '%' : '0%' }"></div>
              </div>
              <span class="small">{{ dlOperation.progress.percent_known ? ('进度 ' + dlOperation.progress.percent_label) : '进度未知（未获取到总字节数）' }}</span>
            </div>
            <div class="small muted cm-break">
              当前文件：{{ dlOperation.progress.current_file || '未知/无' }} ·
              文件 {{ dlOperation.progress.files_completed ?? '未知' }}/{{ dlOperation.progress.files_total ?? '未知' }} ·
              字节 {{ dlOperation.progress.bytes_label }} ·
              速度 {{ dlOperation.progress.speed_label }} · ETA {{ dlOperation.progress.eta_label }} ·
              已用 {{ dlOperation.progress.elapsed_seconds ?? '未知' }} 秒 · 可用运行时间 {{ dlOperation.progress.available_runtime_seconds ?? '未知' }} 秒
            </div>
            <div v-if="dlOperation.error_code || dlOperation.error_message" class="alert alert-danger small" data-testid="cm-download-result-error">
              <strong>{{ dlOperation.error_code || '失败' }}：</strong>{{ dlOperation.error_message }}
            </div>
            <div v-if="dlOperation.shutdown" class="small" style="margin-top:4px" data-testid="cm-download-shutdown">
              <span class="pill" :class="dlOperation.shutdown.confirmed ? 'pill-success' : 'pill-danger'">自动关机：{{ dlOperation.shutdown.confirmed ? opShutdownLabel(dlOperation) : '未确认' }}</span>
              {{ dlOperation.shutdown.note }}<span v-if="opBillingText(dlOperation)" data-testid="cm-download-billing">{{ opBillingText(dlOperation) }}</span>
            </div>
            <div v-if="dlOperation.result && dlOperation.result.cache_state" class="small" style="margin-top:4px">
              实际缓存检查结果：<span class="pill" :class="cachePillClass(dlOperation.result.cache_state)">{{ dlOperation.result.cache_state }}</span>
              <span v-if="dlOperation.result.integrity_verified"> · 完整性校验通过</span>
            </div>
            <div class="btn-row" style="margin-top:6px">
              <button v-if="['pending','running'].includes(dlOperation.status)" class="btn btn-sm btn-danger" data-testid="cm-download-cancel-btn" @click="cancelOp(dlOperation)">取消下载（保留安全缓存）</button>
              <button v-if="['needs_attention','interrupted'].includes(dlOperation.status)" class="btn btn-sm" data-testid="cm-download-recover-btn" @click="recoverOp(dlOperation)">恢复检查（只读）</button>
              <button v-if="dlOperation.status === 'interrupted' || dlOperation.status === 'failed'" class="btn btn-sm" data-testid="cm-download-retry-btn" @click="retryDownloadPreflight">重新预检（续传）</button>
            </div>
            <div v-if="dlOperation.attention" class="alert alert-warning small" style="margin-top:6px">{{ dlOperation.attention_message }}</div>
          </div>
        </div>
      </div>
    </div>

    <!-- 加载验证弹窗 -->
    <div v-if="vfOpen && vfModel" class="cm-overlay">
      <div class="cm-modal" role="dialog" aria-modal="true" data-testid="cm-verify-modal">
        <div class="cm-modal-head">
          <h3 class="card-title">加载与最小推理验证：{{ vfModel.display_name }}</h3>
          <button class="btn btn-sm" @click="closeVerify">关闭</button>
        </div>
        <div class="cm-modal-body">
          <div class="small cm-break">
            <span class="mono">{{ vfModel.repository_id }}</span> @ <span class="mono">{{ vfModel.resolved_revision }}</span>
            · 精度 {{ vfModel.dtype_label }} · 上下文 {{ vfModel.recommended_context_length }} · 缓存 {{ vfModel.cache_state }}（{{ vfModel.cache_label }}）
          </div>
          <div v-if="cmMode === 'mock'" class="alert alert-warning small" style="margin-top:8px">
            <strong>模拟验证环境：</strong>本版本验证由本地 Mock AUP 执行，结果显式标记为“模拟验证（simulated）”，
            <strong>不代表真实 GPU 加载/推理成功</strong>，也不会获得真实云端验证权限。验证会启动 1 次受控（模拟）实例，完成后自动关闭。
          </div>
          <div v-else-if="isOfflineSubstitute" class="alert alert-warning small" style="margin-top:8px" data-testid="cm-verify-env-notice">
            <strong>离线替代验证环境（offline_substitute_cloud）：</strong>通过生产 live 适配器在本地回环替代实例内执行加载与最小推理，
            结果显式标记为“离线替代验证（非真实 GPU）”，<strong>不代表真实 GPU 加载/推理成功</strong>，也不会获得真实云端验证权限。
            验证会启动 1 次离线替代云端受控实例，完成后自动关闭；不访问真实网络/不消耗真实积分。
          </div>
          <div v-else class="alert alert-warning small" style="margin-top:8px" data-testid="cm-verify-env-notice">
            <strong>真实云端验证环境（live_aup_cloud）：</strong>将在真实 AUP 云端 GPU 实例内加载固定 revision 并执行最小推理验证；
            只有真实 GPU 环境验证通过后才标记为真实验证并允许用于云端任务。验证会启动 1 次受控云端实例，完成后自动关闭；会产生 GPU 费用，实际费用以 AUP 结算为准。
          </div>
          <label v-if="canInspectExisting(vfModel)" class="alert alert-warn small">
            <input type="checkbox" data-testid="cm-inspect-existing" v-model="vfForm.inspectExisting" @change="invalidateVfPreflight" :disabled="vfPreflighting || vfStarting" />
            我确认云端已有缓存。开机后先检查文件和哈希，完整才加载。无缓存也会计费，自动关机，不下载。
          </label>
          <div v-else-if="vfModel.cache_state !== 'CACHED'" class="alert alert-danger small" style="margin-top:6px" data-testid="cm-verify-cache-blocked">
            当前缓存状态为 {{ vfModel.cache_state }}（{{ vfModel.cache_label }}）：禁止加载推理，请先检查缓存并重新下载/修复。
          </div>
          <div class="form-grid" style="margin-top:8px">
            <div class="field"><label>本次运行时长 runtime_minutes（1..240 分钟，默认 20）</label>
              <input class="input" type="number" min="1" max="240" :disabled="vfPreflighting" v-model.number="vfForm.runtime_minutes" data-testid="cm-verify-runtime" @input="invalidateVfPreflight" /></div>
            <div class="field"><label>本次积分上限（必填）</label>
              <input class="input" type="number" min="1" step="1" placeholder="填写本次积分上限" :disabled="vfPreflighting" v-model.number="vfForm.max_credits" data-testid="cm-verify-max-credits" @input="invalidateVfPreflight" /></div>
          </div>
          <div class="btn-row">
            <button class="btn" data-testid="cm-verify-preflight-btn" :disabled="vfPreflighting || !validBudget(vfForm) || (vfModel.cache_state !== 'CACHED' && !vfForm.inspectExisting) || vfStarting || !!vfOpId || compatBlocked(vfModel.compatibility_state)"
                    @click="runVerifyPreflight">{{ vfPreflighting ? '只读预检中…' : '执行只读费用预检' }}</button>
            <span class="small muted">只读预检不启动 GPU、不扣费。</span>
          </div>
          <div v-if="vfError" class="alert alert-danger" data-testid="cm-verify-error">
            <strong>{{ vfError.code || '预检失败' }}：</strong>{{ vfError.message }}
          </div>
          <div v-if="vfPreflight" class="cm-cost-box" data-testid="cm-verify-preflight">
            <div class="alert" :class="vfPreflight.ok ? 'alert-success' : 'alert-danger'">
              <strong>只读费用预检（{{ !isLiveMode ? '模拟验证' : (isOfflineSubstitute ? '离线替代验证' : '真实云端验证') }}）：</strong>
              GPU {{ vfPreflight.gpu?.name || vfPreflight.gpu?.gpu_name || '未知' }} × {{ vfPreflight.gpu?.count ?? '未知' }}
              · 费率 {{ vfPreflight.rate_per_minute ?? '未知' }} {{ rateUnitForUi }}（来源 {{ vfPreflight.rate_source || '未知' }}）
              · 运行 {{ vfPreflight.runtime_minutes }} 分钟
              · 预计最高 <strong>{{ vfPreflight.estimated_max_credits }} 积分</strong> · 预算上限 {{ vfPreflight.max_credits }} 积分
              · 最坏费用≤预算：{{ vfPreflight.worst_case_within_credits ? '是' : '否' }}
            </div>
            <div class="kv-grid" style="margin-top:6px">
              <div class="kv-item"><span class="muted">账户余额（{{ isLiveMode ? (isOfflineSubstitute ? '离线替代云端只读' : 'AUP 云端只读') : '模拟' }}）</span><strong>{{ vfPreflight.balance_display }}（观测 {{ vfPreflight.balance_observed_at || '未获取' }}）</strong></div>
              <div class="kv-item"><span class="muted">余额覆盖预计费用</span><strong>{{ vfPreflight.balance_covers_estimate ? '是' : '否/未知' }}</strong></div>
              <div class="kv-item"><span class="muted">兼容性</span><strong>{{ vfPreflight.compatibility?.status }} · {{ vfPreflight.compatibility?.label }}</strong></div>
              <div class="kv-item"><span class="muted">缓存</span><strong>{{ vfPreflight.cache_state }}（{{ vfPreflight.cache_label }}）</strong></div>
              <div class="kv-item"><span class="muted">确认令牌有效期</span><strong>{{ vfPreflight.confirm_expires_at || '未签发' }}（{{ vfPreflight.confirm_ttl_seconds ?? 0 }} 秒，一次性）</strong></div>
            </div>
            <div v-if="(vfPreflight.warnings || []).length" class="alert alert-warning small" style="margin-top:6px">
              <ul class="plain-list"><li v-for="(w,i) in vfPreflight.warnings" :key="i">{{ w }}</li></ul>
            </div>
            <div class="small muted" style="margin-top:4px">{{ vfPreflight.note }}</div>
            <label class="checkbox-row" style="margin-top:8px">
              <input type="checkbox" v-model="vfConfirmed" data-testid="cm-verify-confirm-checkbox" />
              <span><strong>我已核对并确认：</strong>GPU {{ vfPreflight.gpu?.name || '未知' }} × {{ vfPreflight.gpu?.count ?? 1 }}；费率 {{ vfPreflight.rate_per_minute }} 积分/分钟（{{ vfPreflight.rate_source }}）；
                运行 {{ vfPreflight.runtime_minutes }} 分钟；预计最高 {{ vfPreflight.estimated_max_credits }} 积分；预算上限 {{ vfPreflight.max_credits }} 积分；余额 {{ vfPreflight.balance ?? '未知' }}；
                同意启动 1 次{{ isLiveMode ? (isOfflineSubstitute ? '离线替代云端' : '真实 AUP 云端') : '受控（模拟）' }}实例执行加载与最小推理验证（结果标记为{{ verificationModeLabel }}），完成后自动关闭，不自动续时/不自动重启。</span>
            </label>
            <div class="btn-row" style="margin-top:8px">
              <button class="btn btn-primary" data-testid="cm-verify-start-btn"
                      :disabled="vfStarting || !!vfOpId || !vfPreflight.confirm_token || !vfConfirmed || !vfPreflight.ok"
                      @click="startVerify">{{ vfStarting ? '正在提交确认令牌…' : (isLiveMode ? (isOfflineSubstitute ? '确认并开始加载验证（离线替代云端）' : '确认并开始加载验证（真实云端）') : '确认并开始加载验证（模拟）') }}</button>
              <span class="small muted" v-if="!vfConfirmed">需先勾选确认；后端仍会校验一次性令牌、预算、缓存完整性与并发。</span>
            </div>
            <details class="advanced"><summary>兼容性 / 预检 JSON</summary><pre class="cm-json">{{ pretty(vfPreflight) }}</pre></details>
          </div>
          <div v-if="vfStartError" class="alert alert-danger" data-testid="cm-verify-start-error">
            <strong>{{ vfStartError.code || '提交失败' }}：</strong>{{ vfStartError.message }}
          </div>
          <div v-if="vfOperation" class="cm-op-inline" data-testid="cm-verify-progress">
            <div class="small">
              <strong>验证操作：</strong>{{ vfOperation.operation_id }} ·
              <span class="pill" :class="statusPillClass(vfOperation.status)" data-testid="cm-verify-status">{{ vfOperation.status_label }}</span>
              <span class="pill" :class="isLiveMode ? (isOfflineSubstitute ? 'pill-warning' : 'pill-primary') : 'pill-warning'">{{ opModePill(vfOperation) }}</span> · {{ vfOperation.stage_label }}
            </div>
            <div v-if="vfOperation.error_code || vfOperation.error_message" class="alert alert-danger small" data-testid="cm-verify-result-error">
              <strong>{{ vfOperation.error_code || '失败' }}：</strong>{{ vfOperation.error_message }}
            </div>
            <div v-if="vfOperation.result && vfOperation.result.verification_state" class="small" style="margin-top:4px" data-testid="cm-verify-result">
              <span class="pill" :class="verifyPillClass(vfOperation.result.verification_state, vfOperation.result.simulated !== false)">{{ vfOperation.result.verification_state }} · {{ verifyResultLabel(vfOperation) }}</span>
              <span v-if="!isLiveMode" class="pill pill-warning">非真实 GPU 验证</span>
              <span v-else-if="isOfflineSubstitute" class="pill pill-warning">非真实 GPU 验证（离线替代云端）</span>
              <span v-else class="pill pill-success">真实 GPU 环境验证</span>
              <div v-if="vfOperation.result.metrics && vfOperation.result.metrics.load_seconds !== undefined" class="kv-grid" style="margin-top:6px">
                <div class="kv-item"><span class="muted">加载耗时</span><strong>{{ vfOperation.result.metrics.load_seconds }} s</strong></div>
                <div class="kv-item"><span class="muted">最小推理耗时</span><strong>{{ vfOperation.result.metrics.inference_seconds }} s</strong></div>
                <div class="kv-item"><span class="muted">输入/输出 Tokens</span><strong>{{ vfOperation.result.metrics.input_tokens ?? '未知' }} / {{ vfOperation.result.metrics.output_tokens ?? vfOperation.result.metrics.tokens_generated ?? '未知' }}</strong></div>
                <div class="kv-item"><span class="muted">Tokens / s</span><strong>{{ vfOperation.result.metrics.tokens_per_second }}</strong></div>
                <div class="kv-item"><span class="muted">峰值显存（{{ verificationPeakTag }}）</span><strong>{{ bytesToGib(vfOperation.result.metrics.peak_vram_bytes) }}</strong></div>
                <div class="kv-item"><span class="muted">环境</span><strong>{{ vfOperation.result.environment?.pytorch_version }} · ROCm {{ vfOperation.result.environment?.rocm_version }} · Transformers {{ vfOperation.result.environment?.transformers_version }}</strong></div>
              </div>
              <div v-if="vfOperation.result.output_preview" class="small cm-break" style="margin-top:4px">最小推理输出预览：{{ vfOperation.result.output_preview }}</div>
            </div>
            <div v-if="vfOperation.shutdown" class="small" style="margin-top:4px" data-testid="cm-verify-shutdown">
              <span class="pill" :class="vfOperation.shutdown.confirmed ? 'pill-success' : 'pill-danger'">自动关机：{{ vfOperation.shutdown.confirmed ? opShutdownLabel(vfOperation) : '未确认' }}</span>
              {{ vfOperation.shutdown.note }}<span v-if="opBillingText(vfOperation)" data-testid="cm-verify-billing">{{ opBillingText(vfOperation) }}</span>
            </div>
            <div class="btn-row" style="margin-top:6px">
              <button v-if="['needs_attention','interrupted'].includes(vfOperation.status)" class="btn btn-sm" @click="recoverOp(vfOperation)">恢复检查（只读）</button>
            </div>
            <div v-if="vfOperation.attention" class="alert alert-warning small" style="margin-top:6px">{{ vfOperation.attention_message }}</div>
          </div>
        </div>
      </div>
    </div>

    <!-- 安全删除云端缓存弹窗（二次确认） -->
    <div v-if="delOpen && delModel" class="cm-overlay">
      <div class="cm-modal" role="dialog" aria-modal="true" data-testid="cm-delete-modal">
        <div class="cm-modal-head">
          <h3 class="card-title">安全删除云端受管缓存：{{ delModel.display_name }}</h3>
          <button class="btn btn-sm" @click="delOpen = false">关闭</button>
        </div>
        <div class="cm-modal-body">
          <div class="small cm-break">
            模型：<strong>{{ delModel.display_name }}</strong> · 仓库 <span class="mono">{{ delModel.repository_id }}</span> · 固定 revision <span class="mono">{{ delModel.resolved_revision }}</span>
            · 精度 {{ delModel.dtype_label }}
          </div>
          <template v-if="isLiveMode">
                <div class="form-grid" style="margin-top:8px" data-testid="cm-delete-live-options">
                  <div class="field"><label>本次运行时长 runtime_minutes（1..240 分钟）</label>
                    <input class="input" type="number" min="1" max="240" :disabled="delPreflighting" v-model.number="delForm.runtime_minutes" data-testid="cm-delete-runtime" @input="onDeleteFormInput" /></div>
                  <div class="field"><label>本次积分上限（必填）</label>
                    <input class="input" type="number" min="1" step="1" placeholder="填写本次积分上限" :disabled="delPreflighting" v-model.number="delForm.max_credits" data-testid="cm-delete-max-credits" @input="onDeleteFormInput" /></div>
                </div>
                <div class="btn-row" style="margin-top:6px">
                  <button class="btn btn-sm" data-testid="cm-delete-repreflight-btn" :disabled="delPreflighting || !validBudget(delForm)" @click="runDeletePreflight">{{ delPreflighting ? '只读预检中…' : '执行只读费用预检' }}</button>
                  <span class="small muted">只读预检不启动 GPU、不扣费；更改参数后需重新预检（一次性令牌绑定计划与参数）。</span>
                </div>
          </template>
          <div v-if="delPreflighting" class="empty">正在生成只读安全删除计划…</div>
          <div v-if="delError" class="alert alert-danger" data-testid="cm-delete-error">
            <strong>{{ delError.code || '安全删除预检被拒绝' }}：</strong>{{ delError.message }}
            <ul v-if="delError.plan?.reasons?.length" class="plain-list small"><li v-for="(r,i) in delError.plan.reasons" :key="i">{{ r }}</li></ul>
          </div>
          <template v-if="delPreflight && !delPreflighting">
            <div v-if="delPreflight.not_present" class="alert alert-info" data-testid="cm-delete-not-present">
              {{ delPreflight.message || '受管缓存快照不存在（可能已删除），无需删除。' }}
            </div>
            <template v-else>
              <div v-if="!isLiveMode" class="alert alert-danger small" data-testid="cm-delete-risk">
                <strong>安全删除风险提示：</strong>{{ delPreflight.plan?.risk }}
                <br />仅允许删除有可靠归属证据的受管缓存快照（本地 Mock 缓存目录），绝不接受任意路径；不会递归删除缓存根目录、Home 或工作区根目录；
                其他模型、其他 revision 与共享 blob（被其他快照引用/硬链接）将保留；删除后不可恢复，需要重新下载并验证。
                <br /><strong>本次不启动 GPU、不产生 GPU 启动费用</strong>（删除操作仅访问本地 Mock AUP 受管缓存 API）。
              </div>
              <div v-else class="alert alert-danger small" data-testid="cm-delete-risk">
                <strong>安全删除风险提示：</strong>{{ delPreflight.plan?.risk }}
                <br />仅允许删除有可靠归属证据的受管缓存快照（云端受管缓存目录），绝不接受任意路径；不会递归删除缓存根目录、Home 或工作区根目录；
                其他模型、其他 revision 与共享 blob（被其他快照引用/硬链接）将保留；删除后不可恢复，需要重新下载并验证。
                <br /><strong>本次将启动 1 次受控云端实例执行实际扫描与删除（会产生 GPU 启动/运行费用）</strong>；预检仅只读不启动 GPU，确认后才启动，完成后自动关闭。
                <span v-if="isOfflineSubstitute">当前为离线替代云端执行环境（生产 live 调用链），不访问真实网络、不产生真实积分消耗；结果不代表真实云端。</span>
                <span v-else>实际费用以 AUP 结算为准。</span>
              </div>
              <template v-if="isLiveMode">
                <div v-if="delPreflight.plan" class="kv-grid" style="margin-top:8px" data-testid="cm-delete-live-cost">
                  <div class="kv-item"><span class="muted">GPU 配置（只读预检）</span><strong>{{ delPreflight.gpu?.name || delPreflight.plan?.gpu?.name || delModel.gpu_name || '未知' }} × {{ delPreflight.gpu?.count || delPreflight.plan?.gpu?.count || 1 }}</strong></div>
                  <div class="kv-item"><span class="muted">费率（{{ isOfflineSubstitute ? '离线替代云端只读' : 'AUP 只读' }}）</span><strong>{{ delPreflight.rate_per_minute ?? '未知' }} {{ rateUnitForUi }}（{{ delPreflight.rate_source || '来源未知' }}）</strong></div>
                  <div class="kv-item"><span class="muted">请求运行时长 / 预算上限</span><strong>{{ delPreflight.runtime_minutes }} 分钟 / {{ delPreflight.max_credits }} 积分</strong></div>
                  <div class="kv-item"><span class="muted">预计最高费用</span><strong>{{ delPreflight.estimated_max_credits }} 积分</strong></div>
                  <div class="kv-item"><span class="muted">账户余额（只读）</span><strong>{{ delPreflight.balance ?? '未知' }}（观测 {{ delPreflight.balance_observed_at || '未获取' }}）</strong></div>
                  <div class="kv-item"><span class="muted">缓存依据</span><strong>{{ delPreflight.cache_basis || 'remote_ledger_last_check' }}（实际共享/引用以云端实例实时扫描为准）</strong></div>
                </div>
                <div v-if="delFormStale" class="alert alert-warning small" style="margin-top:6px" data-testid="cm-delete-form-stale">删除参数已变更，当前确认令牌/计划已不匹配；请先执行只读费用预检。</div>
              </template>
              <div class="kv-grid" style="margin-top:6px">
                <div class="kv-item"><span class="muted">预计释放空间</span><strong>{{ delPreflight.plan?.release_display }}（{{ delPreflight.plan?.release_bytes }} 字节）</strong></div>
                <div class="kv-item"><span class="muted">待删除目标</span><strong>{{ delPreflight.plan?.file_count }} 个文件 / {{ delPreflight.plan?.target_count }} 项操作</strong></div>
                <div class="kv-item"><span class="muted">保留的共享文件</span><strong>{{ delPreflight.plan?.shared_file_count ?? (delPreflight.plan?.preserved_shared_blobs || []).length }} 个</strong></div>
                <div class="kv-item"><span class="muted">当前缓存状态</span><strong>{{ delModel.cache_state }}（{{ delModel.cache_label }}）</strong></div>
              </div>
              <div v-if="(delPreflight.plan?.preserved_shared_blobs || []).length" class="alert alert-warning small" style="margin-top:6px" data-testid="cm-delete-shared">
                <strong>共享 blob 保留（不删除）：</strong>
                <span v-for="(b,i) in delPreflight.plan.preserved_shared_blobs" :key="i" class="mono" style="margin-right:8px">{{ b.blob }}（引用：{{ (b.referenced_by || []).join('、') || '硬链接/其他 revision' }}）</span>
              </div>
              <details class="advanced">
                <summary>安全删除计划明细（{{ delPreflight.plan?.target_count }} 项）</summary>
                <ul class="plain-list small cm-break">
                  <li v-for="(t,i) in delPreflight.plan?.targets || []" :key="i"><span class="mono">{{ t.action }}</span> · {{ t.relative_path }}<span v-if="t.size"> · {{ t.size }} B</span></li>
                </ul>
                <div class="small muted">计划摘要：<span class="mono">{{ delPreflight.plan?.plan_digest }}</span></div>
              </details>
              <div class="alert alert-warning small" style="margin-top:8px">
                <strong>二次确认：</strong>请输入确认短语并勾选以下两项确认（一次性令牌绑定当前删除计划，计划变化会失效）。
              </div>
              <div class="field">
                <label>确认短语（必须完全一致）</label>
                <div class="small mono cm-break" style="margin-bottom:4px" data-testid="cm-delete-phrase-hint">{{ delPreflight.confirmation_phrase }}</div>
                <input class="input mono" v-model="delPhrase" data-testid="cm-delete-phrase" placeholder="输入上方确认短语" />
              </div>
              <label class="checkbox-row"><input type="checkbox" v-model="delAck1" data-testid="cm-delete-ack1" /><span>我了解将删除该模型固定 revision 的本地受管缓存快照，删除后不可恢复，需要重新下载并重新验证。</span></label>
              <label class="checkbox-row" style="margin-top:4px"><input type="checkbox" v-model="delAck2" data-testid="cm-delete-ack2" /><span v-if="!isLiveMode">我确认本次不会删除其他模型/其他 revision/共享 blob，也不会启动 GPU 或扣 GPU 启动费用；如删除中断，缓存不会标记为已删除。</span><span v-else>我确认本次仅删除该模型固定 revision 的受管缓存快照，不会删除其他模型/其他 revision/共享 blob；将启动 1 次受控云端实例执行实际扫描与删除（会产生费用），完成后自动关闭；如删除中断，缓存不会标记为已删除。</span></label>
              <div v-if="delExecError" class="alert alert-danger" style="margin-top:6px" data-testid="cm-delete-exec-error">
                <strong>{{ delExecError.code || '删除失败' }}：</strong>{{ delExecError.message }}
              </div>
              <div class="btn-row" style="margin-top:8px">
                <button class="btn btn-danger" data-testid="cm-delete-exec-btn"
                        :disabled="delBusy || !delAck1 || !delAck2 || delPhrase.trim() !== delPreflight.confirmation_phrase || (isLiveMode && delFormStale)"
                        @click="executeDelete">{{ delBusy ? '正在安全删除…' : (isLiveMode ? (isOfflineSubstitute ? '确认安全删除受管缓存（离线替代云端）' : '确认安全删除受管缓存（真实云端）') : '确认安全删除受管缓存（模拟）') }}</button>
                <button class="btn" @click="delOpen = false">取消</button>
              </div>
            </template>
          </template>
        </div>
      </div>
    </div>

    <!-- 模型详情抽屉 -->
    <div v-if="detailOpen" class="cm-drawer-overlay">
      <aside class="cm-drawer" role="dialog" aria-modal="true" data-testid="cm-detail-drawer">
        <div class="cm-drawer-head">
          <div style="min-width:0">
            <h3 class="card-title">模型详情：{{ detail?.model?.display_name || detailId }}</h3>
            <div class="mono small cm-break">{{ detail?.model?.repository_id }} @ {{ detail?.model?.resolved_revision }}</div>
          </div>
          <button class="btn btn-sm" data-testid="cm-detail-close" @click="closeDetail">关闭</button>
        </div>
        <div class="cm-drawer-body">
          <div v-if="detailLoading && !detail" class="empty">正在读取模型详情…</div>
          <div v-if="detailError" class="alert alert-danger" data-testid="cm-detail-error">
            {{ detailError.message || detailError }}
            <button class="btn btn-sm" style="margin-left:8px" @click="fetchDetail(detailId)">重试</button>
          </div>
          <template v-if="detail && detail.model">
            <div class="cm-detail-pills">
              <span v-if="detail.model.is_default" class="pill pill-primary">默认模型</span>
              <span class="pill" :class="cachePillClass(detail.model.cache_state)" data-testid="cm-detail-cache-state">缓存：{{ detail.model.cache_state }}（{{ detail.model.cache_label }}）</span>
              <span class="pill" :class="compatPillClass(detail.compatibility_live?.status || detail.model.compatibility_state)" data-testid="cm-detail-compat-state">兼容性：{{ detail.compatibility_live?.status }} · {{ detail.compatibility_live?.label }}</span>
              <span class="pill" :class="verifyPillClass(detail.model.verification_state, detail.model.verification_simulated)" data-testid="cm-detail-verification-state">验证：{{ detail.model.verification_label }}</span>
              <span class="pill" :class="detail.model.task_ready ? 'pill-success' : 'pill-muted'" data-testid="cm-detail-task-ready">任务可用：{{ detail.model.task_ready ? '是' : '否' }}<span v-if="!detail.model.task_ready">（{{ detail.model.task_not_ready_reason }}）</span></span>
              <span v-if="!isLiveMode" class="pill pill-warning">模拟环境</span>
              <span v-else-if="isOfflineSubstitute" class="pill pill-warning" data-testid="cm-detail-env-pill">离线替代环境（非真实 GPU）</span>
              <span v-else class="pill pill-success" data-testid="cm-detail-env-pill">真实云端环境</span>
            </div>
            <div class="btn-row" style="margin-top:8px">
              <span v-if="isLiveMode && detail.model.cache_state === 'UNKNOWN'" class="small muted" style="flex-basis:100%" data-testid="cm-cache-unknown">本版本还没有可用的缓存检查记录，云端可能已有文件。刷新记录不会扫描云端磁盘。实际核验需要启动实例，须另行确认费用。</span>
              <button class="btn btn-sm" data-testid="cm-detail-cache-check" :disabled="detailCacheChecking" @click="detailCacheCheck">{{ detailCacheChecking ? '读取中…' : isLiveMode ? '刷新缓存记录' : '检查实际缓存' }}</button>
              <button class="btn btn-sm" data-testid="cm-detail-download" :disabled="downloadDisabled(detail.model)" :title="downloadDisabledReason(detail.model)" @click="openDownload(detail.model)">下载到云端</button>
              <button class="btn btn-sm" data-testid="cm-detail-verify" :disabled="detail.model.cache_state !== 'CACHED' || verifyDisabled(detail.model)" :title="verifyDisabledReason(detail.model)" @click="openVerify(detail.model)">加载验证</button>
              <button v-if="canInspectExisting(detail.model)" class="btn btn-sm" data-testid="cm-detail-inspect-existing"
                      :disabled="verifyDisabled(detail.model)" @click="openVerify(detail.model)">核验已有云端缓存</button>
              <button class="btn btn-sm btn-primary" v-if="!detail.model.is_default" :disabled="!detail.model.enabled" @click="setDefault(detail.model)">设为默认</button>
              <button class="btn btn-sm" @click="openEdit(detail.model)">编辑</button>
              <button class="btn btn-sm btn-danger" :disabled="deleteDisabled(detail.model)" :title="deleteDisabledReason(detail.model)" data-testid="cm-detail-delete" @click="openDelete(detail.model)">安全删除云端缓存</button>
              <button class="btn btn-sm btn-danger" data-testid="cm-detail-remove" @click="openRemove(detail.model)">移除本地登记</button>
            </div>

            <div class="card cm-detail-card">
              <h4 class="cm-section-title">基本信息</h4>
              <div class="kv-grid">
                <div class="kv-item"><span class="muted">模型 ID</span><strong class="mono cm-break">{{ detail.model.model_id }}</strong></div>
                <div class="kv-item"><span class="muted">完整仓库名</span><strong class="mono cm-break">{{ detail.model.repository_id }}</strong></div>
                <div class="kv-item"><span class="muted">来源 / 元数据来源</span><strong>{{ detail.model.provider }} · {{ detail.model.source_type }} · {{ detail.model.metadata_source }}</strong></div>
                <div class="kv-item"><span class="muted">请求 revision → 固定 revision</span><strong class="mono cm-break">{{ detail.model.requested_revision }} → {{ detail.model.resolved_revision }}</strong></div>
                <div class="kv-item"><span class="muted">架构 / model_type</span><strong>{{ detail.model.architecture }}（{{ (detail.model.architectures || []).join(', ') || '未知' }}）· {{ detail.model.model_type }}</strong></div>
                <div class="kv-item"><span class="muted">参数规模</span><strong>{{ detail.model.parameter_display }}</strong></div>
                <div class="kv-item"><span class="muted">推理精度 / 推荐</span><strong>{{ detail.model.dtype_label }} / {{ detail.model.recommended_dtype }}</strong></div>
                <div class="kv-item"><span class="muted">权重格式 / 逻辑大小</span><strong>{{ detail.model.weight_format }} · {{ detail.model.weight_bytes_display }}</strong></div>
                <div class="kv-item"><span class="muted">输入预算 / 总上限</span><strong>{{ detail.model.recommended_context_length }} / {{ detail.model.context_limit ?? '未知' }}</strong></div>
                <div class="kv-item"><span class="muted">最大生成 Token</span><strong>{{ detail.model.max_new_tokens }}</strong></div>
                <div class="kv-item"><span class="muted">用途</span><strong>{{ detail.model.purpose || '未填写' }}</strong></div>
                <div class="kv-item"><span class="muted">创建 / 更新 / 最近同步</span><strong>{{ detail.model.created_at }} / {{ detail.model.updated_at }} / {{ detail.model.last_sync_time || '未获取' }}</strong></div>
                <div class="kv-item" style="grid-column: 1 / -1"><span class="muted">备注</span><strong class="cm-break">{{ detail.model.notes || '无' }}</strong></div>
              </div>
            </div>

            <div class="card cm-detail-card" data-testid="cm-detail-compat">
              <h4 class="cm-section-title">兼容性及资源预检（{{ detail.saved_from_check ? '登记时的预检结果' : '静态估算 + 当前 GPU 只读状态' }}）</h4>
              <div class="small">
                <span class="pill" :class="compatPillClass(detail.compatibility_live?.status)">{{ detail.compatibility_live?.status }} · {{ detail.compatibility_live?.label }}</span>
                {{ detail.compatibility_live?.detail }}
              </div>
              <div v-if="detail.compatibility_live?.vram" class="kv-grid" style="margin-top:8px">
                <div class="kv-item"><span class="muted">权重（按实际精度逻辑估算）</span><strong>{{ detail.compatibility_live.vram.components?.weights?.gib }} GiB（{{ detail.compatibility_live.vram.weights_source || '' }}）</strong></div>
                <div class="kv-item"><span class="muted">KV Cache</span><strong>{{ detail.compatibility_live.vram.components?.kv_cache?.gib }} GiB</strong></div>
                <div class="kv-item"><span class="muted">框架/运行开销</span><strong>{{ detail.compatibility_live.vram.components?.overhead?.gib }} GiB</strong></div>
                <div class="kv-item"><span class="muted">安全余量</span><strong>{{ detail.compatibility_live.vram.components?.safety_margin?.gib }} GiB</strong></div>
                <div class="kv-item"><span class="muted">预计总显存</span><strong>{{ detail.compatibility_live.vram.estimated_total_gib }} GiB（{{ detail.compatibility_live.vram.estimated_total_gb }} GB）</strong></div>
                <div class="kv-item"><span class="muted">GPU 可用显存</span><strong>{{ detail.compatibility_live.vram.gpu_available_vram_bytes ? bytesToGib(detail.compatibility_live.vram.gpu_available_vram_bytes) : '未知' }}</strong></div>
                <div class="kv-item"><span class="muted">利用率</span><strong>{{ detail.compatibility_live.vram.utilization_percent ?? '未知' }}% · {{ detail.compatibility_live.vram.verdict_label }}</strong></div>
                <div class="kv-item"><span class="muted">磁盘余量</span><strong>{{ detail.compatibility_live.disk?.sufficient === true ? '足够' : (detail.compatibility_live.disk?.sufficient === false ? '不足' : '未知') }}（可用 {{ detail.compatibility_live.disk?.free_bytes != null ? humanBytes(detail.compatibility_live.disk.free_bytes) : '未获取' }}，需 {{ humanBytes(detail.compatibility_live.disk?.required_bytes) }}）</strong></div>
              </div>
              <div class="small muted" style="margin-top:4px">{{ detail.compatibility_live?.vram?.formula?.notation || 'GiB = 1024³ 字节；GB = 1000³ 字节。' }}</div>
              <ul v-if="(detail.compatibility_live?.reasons || []).length" class="plain-list small">
                <li v-for="(r,i) in detail.compatibility_live.reasons" :key="i">{{ r }}</li>
              </ul>
              <details class="advanced">
                <summary>按当前 GPU 重新预检（可调精度/上下文/max_new_tokens；只读、不启动 GPU）</summary>
                <div class="form-grid">
                  <div class="field"><label>dtype</label>
                    <select class="select" v-model="detailCompatForm.dtype"><option value="float16">float16</option><option value="bfloat16">bfloat16</option><option value="float32">float32</option></select></div>
                  <div class="field"><label>context_length</label><input class="input" type="number" v-model.number="detailCompatForm.context_length" /></div>
                  <div class="field"><label>max_new_tokens</label><input class="input" type="number" v-model.number="detailCompatForm.max_new_tokens" /></div>
                  <div class="field" style="justify-content:flex-end"><button class="btn btn-sm" data-testid="cm-detail-compat-run" :disabled="detailCompatBusy" @click="runDetailCompat">{{ detailCompatBusy ? '预检中…' : '重新预检' }}</button></div>
                </div>
                <div v-if="detailCompatError" class="alert alert-danger small">{{ detailCompatError.code ? detailCompatError.code + '：' : '' }}{{ detailCompatError.message }}</div>
                <div v-if="detailCompatResult" class="small" data-testid="cm-detail-compat-result">
                  <span class="pill" :class="compatPillClass(detailCompatResult.compatibility?.status)">{{ detailCompatResult.compatibility?.status }} · {{ detailCompatResult.compatibility?.label }}</span>
                  {{ detailCompatResult.compatibility?.detail }}
                  <div v-if="detailCompatResult.compatibility?.vram" class="small muted">
                    权重 {{ detailCompatResult.compatibility.vram.components?.weights?.gib }} GiB + KV {{ detailCompatResult.compatibility.vram.components?.kv_cache?.gib }} GiB +
                    开销 {{ detailCompatResult.compatibility.vram.components?.overhead?.gib }} GiB + 余量 {{ detailCompatResult.compatibility.vram.components?.safety_margin?.gib }} GiB =
                    <strong>{{ detailCompatResult.compatibility.vram.estimated_total_gib }} GiB</strong> / 可用 {{ bytesToGib(detailCompatResult.compatibility.vram.gpu_available_vram_bytes) }}
                  </div>
                  <ul v-if="(detailCompatResult.compatibility?.reasons || []).length" class="plain-list"><li v-for="(r,i) in detailCompatResult.compatibility.reasons" :key="i">{{ r }}</li></ul>
                </div>
              </details>
              <details class="advanced">
                <summary>高级：兼容性明细 / checks（{{ (detail.compatibility_live?.checks || []).length }} 项）</summary>
                <ul class="plain-list small">
                  <li v-for="(c,i) in detail.compatibility_live?.checks || []" :key="i"><strong>{{ c.label || c.id }}</strong>：{{ c.status || c.result }} — {{ typeof c.detail === 'string' ? c.detail : pretty(c.detail) }}</li>
                </ul>
                <pre class="cm-json">{{ pretty(detail.compatibility_live || {}) }}</pre>
              </details>
            </div>

            <div class="card cm-detail-card" data-testid="cm-detail-cache">
              <h4 class="cm-section-title">云端受管缓存（与注册表分开；以实际扫描为准）</h4>
              <div class="kv-grid">
                <div class="kv-item"><span class="muted">缓存命名空间</span><strong class="mono cm-break">{{ detail.model.cache_namespace }}</strong></div>
                <div class="kv-item"><span class="muted">缓存 key</span><strong class="mono">{{ detail.model.cache_key }}</strong></div>
                <div class="kv-item"><span class="muted">状态 / 标签</span><strong>{{ detail.model.cache_state }} · {{ detail.model.cache_label }}</strong></div>
                <div class="kv-item"><span class="muted">实际占用（受管快照/blobs）</span><strong>{{ detail.model.cache_actual_display }}</strong></div>
                <div class="kv-item"><span class="muted">检查时间</span><strong>{{ detail.model.cache_checked_at || '未获取' }}</strong></div>
                <div class="kv-item"><span class="muted">缺失 / 哈希不一致</span><strong>{{ (detail.model.missing_files || []).length }} / {{ (detail.model.mismatched_files || []).length }}</strong></div>
              </div>
              <div class="small muted" style="margin-top:4px">
                逻辑权重 {{ detail.model.weight_bytes_display }}（按参数×精度估算）· 实际缓存占用 {{ detail.model.cache_actual_display }} · 夹具传输 {{ detail.model.download_transfer_display }}；
                共享文件不重复计入释放/跨版本占用详见高级 JSON。缓存丢失/损坏时不会自动删除其他模型或清空缓存根目录。
              </div>
              <div v-if="detail.model.cache_last_error" class="alert alert-warning small" style="margin-top:6px">{{ detail.model.cache_last_error }}</div>
              <div v-if="(detail.advanced?.cache_inspection?.issues || []).length" class="alert alert-warning small" style="margin-top:6px">
                <ul class="plain-list"><li v-for="(x,i) in detail.advanced.cache_inspection.issues" :key="i">{{ x }}</li></ul>
              </div>
              <details class="advanced">
                <summary>必需文件清单与实际检查（{{ (detail.advanced?.required_files || []).length }} 个）</summary>
                <div class="table-wrap">
                  <table class="data-table cm-table">
                    <thead><tr><th>文件</th><th>角色</th><th>声明大小</th><th>存在</th><th>SHA-256</th></tr></thead>
                    <tbody>
                      <tr v-for="f in detail.advanced?.required_files || []" :key="f.path">
                        <td class="mono cm-break">{{ f.path }}</td><td>{{ f.role }}</td><td>{{ humanBytes(f.size) }}</td>
                        <td>{{ f.present === false ? '清单缺失' : '是' }}</td><td class="mono cm-break small">{{ f.sha256 || '未知' }}</td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <div v-if="detail.advanced?.cache_inspection" class="small" style="margin-top:4px">
                  检查结果：{{ detail.advanced.cache_inspection.status }} · 缺失 {{ (detail.advanced.cache_inspection.missing_files || []).join('、') || '无' }} ·
                  不一致 {{ (detail.advanced.cache_inspection.mismatched_files || []).join('、') || '无' }} ·
                  部分文件 {{ (detail.advanced.cache_inspection.partial_files || []).join('、') || '无' }} ·
                  未登记文件 {{ (detail.advanced.cache_inspection.unexpected_files || []).join('、') || '无' }}
                </div>
              </details>
            </div>

            <div class="card cm-detail-card" data-testid="cm-detail-verification">
              <h4 class="cm-section-title">加载与最小推理验证</h4>
              <div class="small">
                <span class="pill" :class="verifyPillClass(detail.model.verification_state, detail.model.verification_simulated)">{{ detail.model.verification_label }}</span>
                <span v-if="detail.model.verification_state === 'VERIFIED' && detail.model.verification_simulated" class="pill pill-warning">{{ detail.model.verification_offline_substitute ? '离线替代环境：非真实 GPU 验证' : '模拟环境：非真实 GPU 验证' }}</span>
                <span v-if="detail.model.verification_state === 'VERIFIED' && detail.model.verification_real" class="pill pill-success">真实 GPU 验证</span>
                <div class="muted" style="margin-top:4px">
                  验证绑定：模型 + 固定 revision + 精度 + GPU 型号/数量/显存 + 环境版本；revision/精度/关键环境变化或缓存损坏/删除会使旧验证过期（STALE）。
                  <span v-if="detail.model.verification_stale_reason">失效原因：{{ detail.model.verification_stale_reason }}</span>
                </div>
              </div>
              <template v-if="detail.model.verification_state === 'VERIFIED'">
                <div class="kv-grid" style="margin-top:8px">
                  <div class="kv-item"><span class="muted">验证时间</span><strong>{{ detail.model.verification_timestamp || '未知' }}</strong></div>
                  <div class="kv-item"><span class="muted">验证环境（{{ verificationEnvTag }}）</span><strong>{{ detail.model.verification_environment?.gpu_name || detail.model.verification_environment?.gpu_selection || '未知' }} × {{ detail.model.verification_environment?.gpu_count || 1 }} · PyTorch {{ detail.model.verification_environment?.pytorch_version || '未知' }} · ROCm {{ detail.model.verification_environment?.rocm_version || '未知' }} · Transformers {{ detail.model.verification_environment?.transformers_version || '未知' }}</strong></div>
                  <div class="kv-item"><span class="muted">验证证明</span><strong>{{ detail.model.verification_environment?.attestation || '未知' }}（simulated={{ detail.model.verification_environment?.simulated }}）</strong></div>
                  <div class="kv-item"><span class="muted">加载耗时</span><strong>{{ detail.model.verification_metrics?.load_seconds ?? '未知' }} s</strong></div>
                  <div class="kv-item"><span class="muted">推理耗时</span><strong>{{ detail.model.verification_metrics?.inference_seconds ?? '未知' }} s</strong></div>
                  <div class="kv-item"><span class="muted">输入 / 输出 Tokens</span><strong>{{ detail.model.verification_metrics?.input_tokens ?? '未知' }} / {{ detail.model.verification_metrics?.output_tokens ?? detail.model.verification_metrics?.tokens_generated ?? '未知' }}</strong></div>
                  <div class="kv-item"><span class="muted">Tokens / s</span><strong>{{ detail.model.verification_metrics?.tokens_per_second ?? '未知' }}</strong></div>
                  <div class="kv-item"><span class="muted">峰值显存（{{ verificationPeakTag }}）</span><strong>{{ bytesToGib(detail.model.verification_metrics?.peak_vram_bytes) }}</strong></div>
                  <div class="kv-item"><span class="muted">输出预览</span><strong class="cm-break">{{ detail.model.verification_output_preview || '无' }}</strong></div>
                </div>
              </template>
              <div v-else class="small muted" style="margin-top:6px">
                尚未通过加载验证（或已失效）。需先确保缓存状态为 CACHED、兼容性预检通过，再执行“加载验证”（需二次费用确认）。
              </div>
              <details class="advanced" v-if="(detail.advanced?.verification_records || []).length">
                <summary>验证历史（最近 {{ (detail.advanced.verification_records || []).length }} 条）</summary>
                <ul class="plain-list small">
                  <li v-for="(r,i) in detail.advanced.verification_records" :key="i">{{ r.timestamp }} · {{ r.result_state }} · {{ verifyRecordModeLabel(r) }} · {{ r.error || 'ok' }}</li>
                </ul>
              </details>
            </div>

            <div class="card cm-detail-card">
              <h4 class="cm-section-title">该模型的最近云端操作</h4>
              <div v-if="!(detail.operations_recent || []).length" class="small muted">暂无该模型的操作记录。</div>
              <div v-for="op in detail.operations_recent || []" :key="op.operation_id" class="small" style="margin-top:4px">
                <span class="pill" :class="statusPillClass(op.status)">{{ op.status_label }}</span>
                {{ op.kind_label }} · {{ op.stage_label }} · {{ op.created_at }}
                <span v-if="op.error_code"> · {{ op.error_code }}：{{ op.error_message }}</span>
              </div>
            </div>

            <details class="advanced">
              <summary>高级详情（注册表记录/元数据/审计 JSON；非主界面）</summary>
              <pre class="cm-json" data-testid="cm-detail-advanced-json">{{ pretty(detail.advanced || {}) }}</pre>
            </details>
            <details class="advanced" v-if="(detail.audit_recent || []).length">
              <summary>安全审计（最近 {{ detail.audit_recent.length }} 条）</summary>
              <pre class="cm-json">{{ pretty(detail.audit_recent) }}</pre>
            </details>
          </template>
        </div>
      </aside>
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
import WorkspaceDeploy from './WorkspaceDeploy.vue'
import ComputePreview from './ComputePreview.vue'
import CloudAccounts from './CloudAccounts.vue'
import CloudSwitch from './CloudSwitch.vue'
import ModelConnection from './ModelConnection.vue'

const props = defineProps({
  runsDir: { type: String, default: '' },
  experiments: { type: Array, default: () => [] },
})
const emit = defineEmits(['toast', 'navigate', 'refresh'])
function toast(type, msg) { emit('toast', { type, msg }) }
const hasLegacyCloudProfiles = ref(false)

const overview = ref(null)
const items = ref([])
const operations = ref([])
const initialLoading = ref(true)
const refreshing = ref(false)
const modelsLoading = ref(false)
const modelsError = ref('')
const globalError = ref(null)
const lastLoadedAt = ref('')
const opRecovering = ref('')
const opActionMessage = ref('')
const detailCacheBusyId = ref('')

const filter = reactive({
  q: '', cache_state: '', compatibility: '', verified: '', enabled: '', sort: 'updated_at', order: 'desc',
})
const cacheStates = {
  UNKNOWN: '未知', NOT_DOWNLOADED: '未下载', PARTIAL: '部分/中断', DOWNLOADING: '下载中',
  CACHED: '缓存完整', CORRUPTED: '损坏', MISSING: '丢失', DELETING: '删除中', ERROR: '错误',
}
const compatStates = {
  COMPATIBLE: '适合当前 GPU', COMPATIBLE_PENDING_VERIFICATION: '预计可运行待验证', TIGHT_VRAM: '显存较紧',
  INSUFFICIENT_VRAM: '显存不足', INSUFFICIENT_DISK: '磁盘不足', UNSUPPORTED_ARCHITECTURE: '架构不支持',
  DEPENDENCY_MISSING: '依赖不足', REMOTE_CODE_REJECTED: '需远程代码', UNSAFE_WEIGHTS: '不安全权重',
  GATED_UNSUPPORTED: '受限模型不支持', PRIVATE_UNSUPPORTED: '私有模型不支持', CONTEXT_EXCEEDS_LIMIT: '上下文超限',
  UNKNOWN: '无法可靠判断',
}
const COMPAT_BLOCKING = new Set(['INSUFFICIENT_VRAM', 'INSUFFICIENT_DISK', 'UNSUPPORTED_ARCHITECTURE', 'DEPENDENCY_MISSING',
  'REMOTE_CODE_REJECTED', 'UNSAFE_WEIGHTS', 'GATED_UNSUPPORTED', 'PRIVATE_UNSUPPORTED', 'CONTEXT_EXCEEDS_LIMIT', 'UNKNOWN'])

function errorInfo(e) {
  const payload = e?.payload || {}
  const err = payload.error && typeof payload.error === 'object' ? payload.error : {}
  return {
    message: payload.detail || err.message || e?.message || '请求失败',
    code: err.code || e?.code || '',
    errors: Array.isArray(payload.errors) ? payload.errors : (e?.errors || []),
    compatibility: err.compatibility || payload.compatibility || null,
    plan: payload.plan || null,
    reason: err.reason || payload.reason || '',
    payload,
  }
}
function humanBytes(v) {
  if (v === null || v === undefined || v === '' || Number.isNaN(Number(v))) return '未知'
  let n = Number(v)
  if (n === 0) return '0 B'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let i = 0
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++ }
  return `${i === 0 ? n : n.toFixed(i >= 2 ? 2 : 1)} ${units[i]}`
}
function bytesToGib(v) {
  if (v === null || v === undefined || v === '' || Number.isNaN(Number(v))) return '未知'
  return `${(Number(v) / (1024 ** 3)).toFixed(3)} GiB`
}
function pretty(v) {
  try { return JSON.stringify(v, null, 2) } catch { return String(v) }
}
function compatBlocked(status) { return COMPAT_BLOCKING.has(String(status || 'UNKNOWN')) }
function compatPillClass(status) {
  const s = String(status || '')
  if (s === 'COMPATIBLE' || s === 'COMPATIBLE_PENDING_VERIFICATION') return 'pill-success'
  if (s === 'TIGHT_VRAM') return 'pill-warning'
  if (s === 'UNKNOWN') return 'pill-muted'
  return 'pill-danger'
}
function cachePillClass(state) {
  const s = String(state || '')
  if (s === 'CACHED') return 'pill-success'
  if (['PARTIAL', 'MISSING', 'UNKNOWN'].includes(s)) return 'pill-warning'
  if (['CORRUPTED', 'ERROR'].includes(s)) return 'pill-danger'
  if (['DOWNLOADING', 'DELETING'].includes(s)) return 'pill-primary'
  return 'pill-muted'
}
function verifyPillClass(state, simulated) {
  const s = String(state || '')
  if (s === 'VERIFIED') return simulated ? 'pill-warning' : 'pill-success'
  if (s === 'STALE' || s === 'VERIFYING' || s === 'PREFLIGHT_PASSED') return 'pill-warning'
  if (['FAILED', 'INCOMPATIBLE', 'INSUFFICIENT_VRAM', 'DEPENDENCY_MISSING'].includes(s)) return 'pill-danger'
  return 'pill-muted'
}
function statusPillClass(status) {
  const s = String(status || '')
  if (s === 'completed') return 'pill-success'
  if (s === 'failed') return 'pill-danger'
  if (s === 'needs_attention') return 'pill-warning'
  if (['pending', 'running'].includes(s)) return 'pill-primary'
  return 'pill-muted'
}

const overview2 = computed(() => overview.value || null)
const cmMode = computed(() => String(overview.value?.mode || '').toLowerCase())
const isLiveMode = computed(() => cmMode.value === 'live')
const cloudOn = computed(() => isLiveMode.value || cmMode.value === 'mock')
const isOfflineSubstitute = computed(() => {
  const o = overview.value
  if (!o || o.mode !== 'live') return false
  return Boolean(o.offline_substitute || o.execution_environment === 'offline_substitute_cloud'
    || (o.simulated === true && o.execution_environment !== 'live_aup_cloud'))
})
const modeNoticePrefix = computed(() => {
  if (isLiveMode.value) return isOfflineSubstitute.value ? '离线替代云端：' : '真实云端 live：'
  const o = overview.value
  if (o && o.mode === 'mock') return '本地 Mock 模拟：'
  return '服务状态：'
})
const rateUnitForUi = computed(() => {
  if (!isLiveMode.value) return '模拟积分/分钟'
  return isOfflineSubstitute.value ? '积分/分钟（离线替代云端）' : '积分/分钟（AUP 云端）'
})
const verificationModeLabel = computed(() => {
  if (!isLiveMode.value) return '模拟验证'
  return isOfflineSubstitute.value ? '离线替代验证' : '真实验证'
})
const verificationEnvTag = computed(() => {
  if (!isLiveMode.value) return '模拟'
  return isOfflineSubstitute.value ? '离线替代云端' : '真实云端'
})
const verificationPeakTag = computed(() => {
  if (!isLiveMode.value) return '模拟实测'
  return isOfflineSubstitute.value ? '离线替代实测' : '真实 GPU'
})
function opModePill(op) {
  if (op?.offline_substitute || op?.execution_environment === 'offline_substitute_cloud') return '离线替代'
  if (op?.execution_environment === 'live_aup_cloud') return '真实云端'
  return '模拟'
}
function opShutdownLabel(op) {
  if (!op?.shutdown?.confirmed) return '未确认'
  const env = String(op.execution_environment || op.result?.execution_environment || '')
  if (op.offline_substitute || env === 'offline_substitute_cloud') return '已确认关闭（离线替代云端）'
  if (env === 'live_aup_cloud') return '已确认关闭（真实 AUP）'
  return '已确认关闭（模拟）'
}
function opBillingText(op) {
  if (!op || typeof op !== 'object') return ''
  const b = op.billing
  const parts = []
  if (b && typeof b === 'object') {
    if (b.settlement_status === 'settled') {
      const actual = b.settled_actual_credits
      parts.push(`${b.settlement_label || '已结算'}：实际费用 ${actual !== null && actual !== undefined ? actual : '未知'} 积分`)
      if (b.billing_minutes !== null && b.billing_minutes !== undefined) parts.push(`计费 ${b.billing_minutes} 分钟`)
    } else {
      parts.push(String(b.settlement_label || '费用尚未结算'))
      parts.push(`预计最高费用 ${b.estimated_max_credits !== null && b.estimated_max_credits !== undefined ? b.estimated_max_credits : '未知'} 积分`)
      parts.push(`未结算上界 ${b.unsettled_upper_bound_credits !== null && b.unsettled_upper_bound_credits !== undefined ? b.unsettled_upper_bound_credits : '未知'} 积分`)
      const delta = b.balance_delta_observed
      const range = (b.balance_before !== null && b.balance_before !== undefined)
        || (b.balance_after !== null && b.balance_after !== undefined)
        ? `（余额 ${b.balance_before !== null && b.balance_before !== undefined ? b.balance_before : '未知'} → ${b.balance_after !== null && b.balance_after !== undefined ? b.balance_after : '未知'}）`
        : ''
      parts.push(`已观测余额变化 ${delta !== null && delta !== undefined ? delta : '未知'} 积分${range}（仅参考，不代表实际扣费）`)
    }
  } else if (op.shutdown && op.shutdown.billed_credits !== null && op.shutdown.billed_credits !== undefined) {
    const label = (op.simulated || op.execution_environment === 'mock_loopback')
      ? '本次模拟结算' : (op.offline_substitute || op.execution_environment === 'offline_substitute_cloud'
        ? '本次离线替代结算（非真实积分）' : '本次结算')
    parts.push(`${label} ${op.shutdown.billed_credits} 积分（${op.shutdown.billing_minutes} 分钟）`)
  }
  return parts.length ? ' · ' + parts.join(' · ') : ''
}
function verifyResultLabel(op) {
  const env = String(op?.result?.execution_environment || op?.execution_environment || '')
  if (op?.result?.offline_substitute || env === 'offline_substitute_cloud') return '离线替代验证'
  if (env === 'live_aup_cloud') return '真实 GPU 验证'
  return op?.result?.simulated === false ? '真实' : '模拟验证'
}
function verifyRecordModeLabel(record) {
  const r = record || {}
  if (r.offline_substitute || r.execution_environment === 'offline_substitute_cloud'
      || r.attestation === 'live_path_offline_substitute_no_real_gpu') return '离线替代'
  return r.simulated ? '模拟' : '真实'
}
const serviceStateLabel = computed(() => {
  const o = overview.value
  if (!o) return '读取中…'
  if (o.mode === 'mock') return '本地 Mock 模拟模式（仅回环）'
  if (o.mode === 'live') {
    return isOfflineSubstitute.value ? '离线替代云端（生产 live 调用链）' : '真实 AUP 云端 live'
  }
  return '未启用（仅可只读查看注册表）'
})
const serverPillClass = computed(() => {
  const s = overview.value?.server?.state
  if (s === 'running') return 'pill-primary'
  if (s === 'stop_failed' || s === 'connection_failed') return 'pill-danger'
  if (s === 'not_started') return 'pill-success'
  return 'pill-muted'
})

const activeOps = computed(() => operations.value.filter(o => ['pending', 'running'].includes(o.status)))
const attentionOps = computed(() => operations.value.filter(o => ['needs_attention', 'interrupted'].includes(o.status)))
const hasActiveOps = computed(() => activeOps.value.length > 0)
const displayOps = computed(() => operations.value.filter(o => ['pending', 'running', 'needs_attention', 'interrupted'].includes(o.status)).slice(0, 8))

function busyModelIds() {
  const ids = new Set()
  for (const op of operations.value) {
    if (['pending', 'running', 'needs_attention'].includes(op.status) && op.model_id) ids.add(op.model_id)
  }
  return ids
}
function downloadDisabled(m) {
  if (busyModelIds().has(m.model_id)) return true
  if (m.cache_state === 'CACHED') return true
  if (compatBlocked(m.compatibility_state)) return true
  if (!m.enabled) return true
  if (['DOWNLOADING', 'DELETING'].includes(m.cache_state)) return true
  return false
}
function downloadDisabledReason(m) {
  if (busyModelIds().has(m.model_id)) return '该模型有云端操作正在进行或需恢复检查'
  if (m.cache_state === 'CACHED') return '云端受管缓存已完整存在，无需重新下载（如需重新下载请先安全删除缓存）'
  if (compatBlocked(m.compatibility_state)) return `兼容性/容量预检未通过（${m.compatibility_state}）：${m.compatibility_detail || ''}`
  if (!m.enabled) return '模型已停用'
  if (['DOWNLOADING', 'DELETING'].includes(m.cache_state)) return '缓存正在下载或删除中'
  return '打开费用确认弹窗（只读预检后才可确认启动）'
}
function canInspectExisting(m) {
  return isLiveMode.value && m?.cache_state === 'UNKNOWN' && !m.allow_auto_download
}
function verifyDisabled(m) {
  if (busyModelIds().has(m.model_id)) return true
  if (m.cache_state !== 'CACHED' && !canInspectExisting(m)) return true
  if (compatBlocked(m.compatibility_state)) return true
  if (!m.enabled) return true
  return false
}
function verifyDisabledReason(m) {
  if (busyModelIds().has(m.model_id)) return '该模型有云端操作正在进行'
  if (canInspectExisting(m)) return '计费开机后核验已有云端缓存，缺失或损坏即停止，不下载'
  if (m.cache_state !== 'CACHED') return `缓存状态为 ${m.cache_state}，需先下载并保持完整后才能加载验证`
  if (compatBlocked(m.compatibility_state)) return `兼容性预检未通过（${m.compatibility_state}）`
  if (!m.enabled) return '模型已停用'
  if (isLiveMode.value) return `打开加载验证费用确认弹窗（${isOfflineSubstitute.value ? '离线替代验证' : '真实云端验证'}）`
  return '打开加载验证费用确认弹窗（模拟验证）'
}
function deleteDisabled(m) {
  if (busyModelIds().has(m.model_id)) return true
  if (['NOT_DOWNLOADED', 'UNKNOWN', 'DOWNLOADING', 'DELETING'].includes(m.cache_state)) return true
  return false
}
function deleteDisabledReason(m) {
  if (busyModelIds().has(m.model_id)) return '该模型有云端操作正在进行或需恢复检查，禁止删除'
  if (m.cache_state === 'NOT_DOWNLOADED') return '当前没有可删除的云端受管缓存快照'
  if (m.cache_state === 'UNKNOWN') return '无法确认缓存归属/状态，拒绝删除'
  if (['DOWNLOADING', 'DELETING'].includes(m.cache_state)) return '缓存正在下载或删除中'
  if (isLiveMode.value) return '打开安全删除确认（二次确认，将启动 1 次受控云端实例执行实际扫描/删除）'
  return '打开安全删除确认（二次确认，不启动 GPU）'
}

let overviewRequest = 0
function runtimeChanged(state) {
  // Keep the registration draft. Never carry checks or fee approvals across connections.
  invalidateAddCheck()
  detailOpen.value = editOpen.value = removeOpen.value = false
  dlOpen.value = vfOpen.value = delOpen.value = false
  overviewRequest++
  overview.value = { mode: state.mode, aup_runtime: state, offline_substitute: state.offline_substitute }
  // An open editor only needs the new connection state. Refresh the covered
  // registry on dismissal so background queries do not block a quick reconnect.
  if (!addOpen.value) refreshAll(false)
}
async function loadOverview() {
  const id = ++overviewRequest
  try {
    const result = await api.cloudOverview()
    if (id === overviewRequest) overview.value = result
  } catch (e) {
    if (id === overviewRequest) globalError.value = errorInfo(e)
  }
}
async function loadModels() {
  modelsLoading.value = true
  modelsError.value = ''
  try {
    const res = await api.listCloudModels({ ...filter })
    items.value = res.items || []
    if (overview.value && res.counts) {
      overview.value.counts = res.counts
      overview.value.default_model = res.default_model
    }
  } catch (e) {
    modelsError.value = errorInfo(e).message
  } finally {
    modelsLoading.value = false
  }
}
async function loadOperations() {
  try {
    const res = await api.cloudOperations({ limit: 30 })
    applyOperations(res.items || [])
  } catch { /* 轮询失败不打断页面 */ }
}
let lastOpsSignature = null
function applyOperations(list) {
  operations.value = list
  const sig = list.map(o => `${o.operation_id}:${o.status}`).join('|')
  if (lastOpsSignature === null) { lastOpsSignature = sig; return }
  if (sig !== lastOpsSignature) {
    lastOpsSignature = sig
    loadOverview()
    loadModels()
    if (detailOpen.value) fetchDetail(detailId.value, true)
  }
}
async function pollOperations() {
  try {
    const res = await api.cloudOperations({ limit: 30 })
    applyOperations(res.items || [])
  } catch { /* ignore polling errors */ }
  schedulePoll()
}
let pollTimer = null
let disposed = false
function schedulePoll() {
  if (disposed) return
  clearTimeout(pollTimer)
  const delay = (hasActiveOps.value || attentionOps.value.length) ? 600 : 2500
  pollTimer = setTimeout(pollOperations, delay)
}
async function refreshAll(showToast = true) {
  refreshing.value = true
  globalError.value = null
  try {
    await Promise.all([loadOverview(), loadModels(), loadOperations()])
    lastLoadedAt.value = new Date().toLocaleTimeString()
    if (showToast) toast('success', '已只读刷新云端模型状态（未启动 GPU、未扣费）')
  } finally {
    refreshing.value = false
    initialLoading.value = false
  }
}
function resetFilters() {
  Object.assign(filter, { q: '', cache_state: '', compatibility: '', verified: '', enabled: '', sort: 'updated_at', order: 'desc' })
  loadModels()
}

/* ---------------- 详情抽屉 ---------------- */
const detailOpen = ref(false)
const detailId = ref('')
const detail = ref(null)
const detailLoading = ref(false)
const detailError = ref(null)
const detailCacheChecking = ref(false)
const detailCompatBusy = ref(false)
const detailCompatError = ref(null)
const detailCompatResult = ref(null)
const detailCompatForm = reactive({ dtype: 'float16', context_length: 4096, max_new_tokens: 4096 })

async function fetchDetail(id, silent = false) {
  if (!id) return
  if (!silent) detailLoading.value = true
  detailError.value = null
  try {
    const res = await api.getCloudModel(id)
    if (detailId.value === id) showDetail(res)
  } catch (e) {
    detailError.value = errorInfo(e)
  } finally {
    detailLoading.value = false
  }
}
function showDetail(res) {
  detail.value = res
  detailCompatForm.dtype = res.model?.selected_dtype || 'float16'
  detailCompatForm.context_length = res.model?.recommended_context_length || 4096
  detailCompatForm.max_new_tokens = res.model?.max_new_tokens || 4096
}
async function openDetail(id, saved = null) {
  detailOpen.value = true
  detailId.value = id
  detail.value = null
  detailCompatResult.value = null
  detailCompatError.value = null
  if (saved) {
    detailLoading.value = false
    detailError.value = null
    showDetail({ ...saved, compatibility_live: saved.compatibility })
  } else {
    await fetchDetail(id)
  }
}
function closeDetail() { detailOpen.value = false }
async function refreshAfterMutation() {
  await Promise.all([loadOverview(), loadModels()])
  if (detailOpen.value) await fetchDetail(detailId.value, true)
}
async function detailCacheCheck() {
  if (!detailId.value) return
  detailCacheChecking.value = true
  try {
    const res = await api.checkCloudModelCache(detailId.value)
    if (isLiveMode) {
      toast('success', '已读取本地缓存记录，未启动云端实例。')
      if (detail.value && detailId.value === res.model_id) {
        detail.value.model = { ...detail.value.model, ...res.model }
      }
      await loadModels()
      return
    }
    toast(['CACHED'].includes(res.cache_state) ? 'success' : 'error', `缓存检查完成：${res.cache_state}（${res.cache_label}）`)
    await fetchDetail(detailId.value, true)
    await loadModels()
  } catch (e) {
    const info = errorInfo(e)
    toast('error', '缓存检查失败：' + info.message)
  } finally {
    detailCacheChecking.value = false
  }
}
async function runDetailCompat() {
  if (!detailId.value) return
  detailCompatBusy.value = true
  detailCompatError.value = null
  try {
    detailCompatResult.value = await api.preflightCloudCompat(detailId.value, {
      dtype: detailCompatForm.dtype, context_length: Number(detailCompatForm.context_length),
      max_new_tokens: Number(detailCompatForm.max_new_tokens),
    })
  } catch (e) {
    detailCompatResult.value = null
    detailCompatError.value = errorInfo(e)
  } finally {
    detailCompatBusy.value = false
  }
}

/* ---------------- 添加模型 ---------------- */
const addOpen = ref(false)
const addDraft = defineModel('addDraft', { type: Object })
const addDefaults = {
  repository_input: '', revision: 'main', display_name: '', dtype: '', context_length: '',
  max_new_tokens: '', max_prompt_chars: '', purpose: '', notes: '', allow_auto_download: false, is_default: false, enabled: true,
}
const addForm = reactive({ ...addDefaults, ...addDraft.value })
const addCheck = ref(null)
const modelBounds = ref(null)
watch(() => [addForm.repository_input, addForm.revision], () => { modelBounds.value = null }, { flush: 'sync' })
function outputSpace(model, input) {
  if (!model?.context_limit) return model?.output_limit ?? undefined
  return Math.max(0, Math.min(model.output_limit ?? Infinity, model.context_limit - (input || 256)))
}
function registrationIssue(model, input, output, chars, optional) {
  if ((!optional || input !== '') && (!Number.isSafeInteger(input) || input < 256))
    return '输入预算须为至少 256 Token 的整数。'
  if ((!optional || output !== '') && (!Number.isSafeInteger(output) || output < 1))
    return '最大输出须为正整数。'
  if (chars !== '' && (!Number.isSafeInteger(chars) || chars < 1)) return '提示词字符上限须为正整数。'
  const reserved = input || 256
  if (model?.context_limit && reserved + (output || 1) > model.context_limit)
    return '输入和输出合计超过模型总上下文 ' + model.context_limit + ' Token。' +
      (reserved >= model.context_limit ? '请调低输入预算。' : '当前最大输出可填 ' + outputSpace(model, reserved) + ' Token。')
  if (model?.output_limit && output > model.output_limit)
    return '最大输出超过模型独立上限 ' + model.output_limit + ' Token。'
  return ''
}
const addBudgetIssue = computed(() => registrationIssue(modelBounds.value, addForm.context_length,
  addForm.max_new_tokens, addForm.max_prompt_chars, true))
const addChecking = ref(false)
const addSaving = ref(false)
const addError = ref(null)
let addRevision = 0

function invalidateAddCheck() {
  addRevision++
  addChecking.value = false
  addCheck.value = null
  addError.value = null
}
watch(addForm, () => {
  invalidateAddCheck()
  addDraft.value = { ...addForm }
}, { flush: 'sync' })
function openAdd() {
  addOpen.value = true
}
function closeAdd() {
  invalidateAddCheck()
  addOpen.value = false
  if (!overview.value?.service) refreshAll(false)
}
function resetAdd() {
  Object.assign(addForm, addDefaults)
  invalidateAddCheck()
  addDraft.value = null
}
function buildAddPayload() {
  const payload = {
    repository_input: addForm.repository_input.trim(),
    revision: addForm.revision.trim() || 'main',
    display_name: addForm.display_name.trim(),
    dtype: addForm.dtype || '',
    context_length: addForm.context_length === '' ? undefined : Number(addForm.context_length),
    max_new_tokens: addForm.max_new_tokens === '' ? undefined : Number(addForm.max_new_tokens),
    max_prompt_chars: addForm.max_prompt_chars === '' ? null : Number(addForm.max_prompt_chars),
    purpose: addForm.purpose.trim(),
    notes: addForm.notes.trim(),
    allow_auto_download: Boolean(addForm.allow_auto_download),
    is_default: Boolean(addForm.is_default),
    enabled: Boolean(addForm.enabled),
  }
  return payload
}
async function runAddCheck(readOnly = false) {
  if (!cloudOn.value || addChecking.value || addSaving.value || (!readOnly && addBudgetIssue.value)) return
  invalidateAddCheck()
  const revision = addRevision
  addChecking.value = true
  try {
    const payload = buildAddPayload()
    const result = await api.checkCloudModel(readOnly
      ? { repository_input: payload.repository_input, revision: payload.revision } : payload, readOnly)
    if (revision !== addRevision || disposed) return
    modelBounds.value = { ...result.preview, resolved_revision: result.resolved_revision }
    if (readOnly) return
    if (addForm.context_length === '') addForm.context_length = result.preview.recommended_context_length
    if (addForm.max_new_tokens === '') addForm.max_new_tokens = result.preview.max_new_tokens
    addCheck.value = result
    if (!result.can_save) toast('error', '该模型与固定 revision 已登记，禁止重复登记')
  } catch (e) {
    if (revision === addRevision) addError.value = errorInfo(e)
  } finally {
    if (revision === addRevision) addChecking.value = false
  }
}
async function saveAdd() {
  if (!cloudOn.value || addSaving.value || !addCheck.value?.can_save || !addCheck.value.registration_check_id) return
  addSaving.value = true
  addError.value = null
  try {
    const res = await api.addCloudModel(addCheck.value.registration_check_id)
    if (disposed) return
    resetAdd()
    addOpen.value = false
    toast('success', `已保存本地登记：${res.model.display_name}（未启动 GPU/未扣费）`)
    // The saved record and its compatibility estimate are already local.
    // Only refresh the filtered registry, never fetch live detail or overview here.
    await openDetail(res.model.model_id, res)
    await loadModels()
  } catch (e) {
    addCheck.value = null
    addError.value = errorInfo(e)
  } finally {
    addSaving.value = false
  }
}

/* ---------------- 编辑 ---------------- */
const editOpen = ref(false)
const editModel = ref(null)
const editForm = reactive({
  display_name: '', selected_dtype: 'float16', recommended_context_length: 4096, max_new_tokens: 4096, max_prompt_chars: '', 
  notes: '', purpose: '', allow_auto_download: false, enabled: true,
})
const editBudgetIssue = computed(() => registrationIssue(editModel.value, editForm.recommended_context_length,
  editForm.max_new_tokens, editForm.max_prompt_chars, false))
const editSaving = ref(false)
const editError = ref(null)
function openEdit(m) {
  editModel.value = m
  Object.assign(editForm, {
    display_name: m.display_name || '', selected_dtype: m.selected_dtype || 'float16',
    recommended_context_length: m.recommended_context_length, max_new_tokens: m.max_new_tokens, max_prompt_chars: m.max_prompt_chars ?? '',
    notes: m.notes || '', purpose: m.purpose || '', allow_auto_download: Boolean(m.allow_auto_download),
    enabled: Boolean(m.enabled),
  })
  editError.value = null
  editOpen.value = true
}
async function saveEdit() {
  if (!editModel.value || editBudgetIssue.value) return
  editSaving.value = true
  editError.value = null
  try {
    const res = await api.updateCloudModel(editModel.value.model_id, {
      display_name: editForm.display_name.trim(), selected_dtype: editForm.selected_dtype,
      recommended_context_length: Number(editForm.recommended_context_length),
      max_new_tokens: Number(editForm.max_new_tokens), notes: editForm.notes,
      max_prompt_chars: editForm.max_prompt_chars === '' ? null : Number(editForm.max_prompt_chars),
      purpose: editForm.purpose, allow_auto_download: Boolean(editForm.allow_auto_download),
      enabled: Boolean(editForm.enabled), expected_row_version: editModel.value.row_version,
    })
    editOpen.value = false
    toast('success', res.verification_invalidated ? '已保存；配置变更使旧验证失效，需重新验证' : '已保存模型登记修改')
    await refreshAfterMutation()
  } catch (e) {
    editError.value = errorInfo(e)
  } finally {
    editSaving.value = false
  }
}

/* ---------------- 默认 / 缓存检查 / 移除 ---------------- */
async function setDefault(m) {
  try {
    await api.setDefaultCloudModel(m.model_id)
    toast('success', `已设为默认模型：${m.display_name}`)
    await refreshAfterMutation()
  } catch (e) {
    toast('error', errorInfo(e).message)
  }
}
async function quickCacheCheck(m) {
  detailCacheBusyId.value = m.model_id
  try {
    const res = await api.checkCloudModelCache(m.model_id)
    toast(res.cache_state === 'CACHED' ? 'success' : 'error',
      `缓存检查：${m.display_name} → ${res.cache_state}（${res.cache_label}）`)
    await loadModels()
    if (detailOpen.value && detailId.value === m.model_id) await fetchDetail(m.model_id, true)
    await loadOverview()
  } catch (e) {
    toast('error', '缓存检查失败：' + errorInfo(e).message)
  } finally {
    detailCacheBusyId.value = ''
  }
}
const removeOpen = ref(false)
const removeTarget = ref(null)
const removeStrategy = ref('')
const removeBusy = ref(false)
const removeError = ref(null)
function openRemove(m) {
  removeTarget.value = m
  removeStrategy.value = ''
  removeError.value = null
  removeOpen.value = true
}
async function confirmRemove() {
  if (!removeTarget.value) return
  removeBusy.value = true
  removeError.value = null
  try {
    const res = await api.removeCloudModel(removeTarget.value.model_id, {
      default_strategy: removeTarget.value.is_default ? removeStrategy.value : '',
    })
    const wasDefault = res.was_default
    removeOpen.value = false
    toast('success', `已移除本地登记：${res.display_name}；云端受管缓存文件保留未删除${wasDefault ? '（默认模型已按 ' + res.default_strategy + ' 处理）' : ''}`)
    if (detailOpen.value && detailId.value === removeTarget.value.model_id) closeDetail()
    await refreshAfterMutation()
  } catch (e) {
    removeError.value = errorInfo(e)
  } finally {
    removeBusy.value = false
  }
}

/* ---------------- 下载流程 ---------------- */
const dlOpen = ref(false)
const dlModel = ref(null)
function validBudget(form) {
  return Number.isSafeInteger(form.max_credits) && form.max_credits > 0 &&
    Number.isInteger(form.runtime_minutes) && form.runtime_minutes >= 1 && form.runtime_minutes <= 240
}
const dlForm = reactive({ runtime_minutes: 20, max_credits: '' })
const dlPreflight = ref(null)
const dlPreflighting = ref(false)
const dlError = ref(null)
const dlConfirmed = ref(false)
const dlStarting = ref(false)
const dlStartError = ref(null)
const dlOpId = ref('')
const dlOperation = computed(() => {
  if (!dlOpId.value) return null
  return operations.value.find(o => o.operation_id === dlOpId.value) || null
})
function resetDlState() {
  dlPreflight.value = null
  dlError.value = null
  dlStartError.value = null
  dlConfirmed.value = false
  dlOpId.value = ''
}
function invalidateDlPreflight() {
  dlPreflight.value = null
  dlConfirmed.value = false
  dlError.value = null
}
async function openDownload(m) {
  if (downloadDisabled(m)) return
  dlModel.value = m
  dlForm.runtime_minutes = 20
  dlForm.max_credits = ''
  resetDlState()
  dlOpen.value = true
}
function closeDownload() { dlOpen.value = false }
async function runDownloadPreflight() {
  if (!dlModel.value) return
  dlPreflighting.value = true
  dlError.value = null
  dlStartError.value = null
  dlConfirmed.value = false
  dlPreflight.value = null
  try {
    dlPreflight.value = await api.preflightCloudDownload(dlModel.value.model_id, {
      runtime_minutes: Number(dlForm.runtime_minutes), max_credits: Number(dlForm.max_credits),
    })
  } catch (e) {
    dlError.value = errorInfo(e)
  } finally {
    dlPreflighting.value = false
  }
}
async function startDownload() {
  if (!dlModel.value || !dlPreflight.value?.confirm_token || !dlConfirmed.value) return
  dlStarting.value = true
  dlStartError.value = null
  try {
    const res = await api.startCloudDownload(dlModel.value.model_id, {
      runtime_minutes: Number(dlForm.runtime_minutes), max_credits: Number(dlForm.max_credits),
      confirm_token: dlPreflight.value.confirm_token,
    })
    dlOpId.value = res.operation_id
    if (isLiveMode.value) {
      toast('success', isOfflineSubstitute.value
        ? '已提交确认令牌并启动 1 次离线替代云端受控下载（生产 live 调用链）；完成后自动关闭'
        : '已提交确认令牌并启动 1 次真实 AUP 云端受控下载；完成后自动关闭')
    } else {
      toast('success', '已提交确认令牌并启动 1 次受控（模拟）云端下载；完成后自动关闭')
    }
    await loadOperations()
    schedulePoll()
  } catch (e) {
    dlStartError.value = errorInfo(e)
    // 令牌可能已消费/过期：刷新预检状态但不自动重试启动
    if (['CONFIRM_TOKEN_INVALID', 'ACTIVE_CLOUD_OPERATION', 'ACCOUNT_BUSY'].includes(dlStartError.value.code)) {
      dlPreflight.value = null
    }
  } finally {
    dlStarting.value = false
  }
}
function retryDownloadPreflight() {
  resetDlState()
  runDownloadPreflight()
}
function gotoVerifyFromDownload() {
  const m = dlModel.value
  closeDownload()
  if (m) openVerify(m)
}

/* ---------------- 验证流程 ---------------- */
const vfOpen = ref(false)
const vfModel = ref(null)
const vfForm = reactive({ runtime_minutes: 20, max_credits: '', inspectExisting: false })
const vfPreflight = ref(null)
const vfPreflighting = ref(false)
const vfError = ref(null)
const vfConfirmed = ref(false)
const vfStarting = ref(false)
const vfStartError = ref(null)
const vfOpId = ref('')
const vfOperation = computed(() => {
  if (!vfOpId.value) return null
  return operations.value.find(o => o.operation_id === vfOpId.value) || null
})
function resetVfState() {
  vfPreflight.value = null
  vfError.value = null
  vfStartError.value = null
  vfConfirmed.value = false
  vfOpId.value = ''
}
function invalidateVfPreflight() {
  vfPreflight.value = null
  vfConfirmed.value = false
  vfError.value = null
}
async function openVerify(m) {
  if (verifyDisabled(m)) return
  vfModel.value = m
  vfForm.inspectExisting = false
  vfForm.runtime_minutes = 20
  vfForm.max_credits = ''
  resetVfState()
  vfOpen.value = true
}
function closeVerify() { vfOpen.value = false }
async function runVerifyPreflight() {
  if (!vfModel.value) return
  vfPreflighting.value = true
  vfError.value = null
  vfStartError.value = null
  vfConfirmed.value = false
  vfPreflight.value = null
  try {
    vfPreflight.value = await api.preflightCloudVerify(vfModel.value.model_id, {
      verify_existing_cache_only: vfForm.inspectExisting,
      runtime_minutes: Number(vfForm.runtime_minutes), max_credits: Number(vfForm.max_credits),
    })
  } catch (e) {
    vfError.value = errorInfo(e)
  } finally {
    vfPreflighting.value = false
  }
}
async function startVerify() {
  if (!vfModel.value || !vfPreflight.value?.confirm_token || !vfConfirmed.value) return
  vfStarting.value = true
  vfStartError.value = null
  try {
    const res = await api.startCloudVerify(vfModel.value.model_id, {
      verify_existing_cache_only: vfForm.inspectExisting,
      runtime_minutes: Number(vfForm.runtime_minutes), max_credits: Number(vfForm.max_credits),
      confirm_token: vfPreflight.value.confirm_token,
    })
    vfOpId.value = res.operation_id
    if (isLiveMode.value) {
      toast('success', isOfflineSubstitute.value
        ? '已提交确认令牌并启动 1 次离线替代云端受控加载验证（生产 live 调用链）；完成后自动关闭'
        : '已提交确认令牌并启动 1 次真实 AUP 云端受控加载验证；完成后自动关闭')
    } else {
      toast('success', '已提交确认令牌并启动 1 次受控（模拟）加载验证；完成后自动关闭')
    }
    await loadOperations()
    schedulePoll()
  } catch (e) {
    vfStartError.value = errorInfo(e)
    if (['CONFIRM_TOKEN_INVALID', 'ACTIVE_CLOUD_OPERATION', 'ACCOUNT_BUSY', 'CACHE_NOT_READY'].includes(vfStartError.value.code)) {
      vfPreflight.value = null
    }
  } finally {
    vfStarting.value = false
  }
}

/* ---------------- 安全删除流程 ---------------- */
const delOpen = ref(false)
const delModel = ref(null)
const delPreflight = ref(null)
const delPreflighting = ref(false)
const delError = ref(null)
const delAck1 = ref(false)
const delAck2 = ref(false)
const delPhrase = ref('')
const delBusy = ref(false)
const delExecError = ref(null)
const delForm = reactive({ runtime_minutes: 1, max_credits: '' })
const delFormStale = computed(() => {
  if (!isLiveMode.value || !delPreflight.value || delPreflight.value.not_present) return false
  return Number(delForm.runtime_minutes) !== Number(delPreflight.value.runtime_minutes)
    || Number(delForm.max_credits) !== Number(delPreflight.value.max_credits)
})
function onDeleteFormInput() {
  delPreflight.value = null
  delAck1.value = false
  delAck2.value = false
  delPhrase.value = ''
}
async function runDeletePreflight() {
  if (!delModel.value) return
  delPreflighting.value = true
  delError.value = null
  delExecError.value = null
  try {
    const payload = isLiveMode.value
      ? { runtime_minutes: Number(delForm.runtime_minutes), max_credits: Number(delForm.max_credits) }
      : {}
    delPreflight.value = await api.preflightCloudDelete(delModel.value.model_id, payload)
    delAck1.value = false
    delAck2.value = false
    delPhrase.value = ''
  } catch (e) {
    delPreflight.value = null
    delError.value = errorInfo(e)
  } finally {
    delPreflighting.value = false
  }
}
async function openDelete(m) {
  if (deleteDisabled(m)) return
  delModel.value = m
  delPreflight.value = null
  delError.value = null
  delExecError.value = null
  delAck1.value = false
  delAck2.value = false
  delPhrase.value = ''
  delForm.runtime_minutes = 1
  delForm.max_credits = ''
  delOpen.value = true
  if (!isLiveMode.value) await runDeletePreflight()
}
async function executeDelete() {
  if (!delModel.value || !delPreflight.value) return
  delBusy.value = true
  delExecError.value = null
  try {
    const body = {
      confirm: true, acknowledged: true, confirm_text: delPhrase.value.trim(),
      confirm_token: delPreflight.value.confirm_token,
    }
    if (isLiveMode.value) {
      body.runtime_minutes = Number(delForm.runtime_minutes)
      body.max_credits = Number(delForm.max_credits)
    }
    const res = await api.deleteCloudCache(delModel.value.model_id, body)
    delOpen.value = false
    if (isLiveMode.value) {
      const modeTag = isOfflineSubstitute.value ? '离线替代云端' : '真实云端'
      toast('success', `已安全删除受管缓存（${res.cache_state}；释放 ${res.freed_display || humanBytes(res.freed_bytes)}）；${modeTag}路径；实际缓存检查已确认`)
    } else {
      toast('success', `已安全删除受管缓存（${res.cache_state}；释放 ${res.freed_display || humanBytes(res.freed_bytes)}）；实际缓存检查已确认`)
    }
    await refreshAfterMutation()
    await loadOperations()
  } catch (e) {
    delExecError.value = errorInfo(e)
    await refreshAfterMutation()
    await loadOperations()
  } finally {
    delBusy.value = false
  }
}

/* ---------------- 操作取消/恢复 ---------------- */
async function cancelOp(op) {
  try {
    const res = await api.cancelCloudOperation(op.operation_id)
    opActionMessage.value = res.message || '已请求取消'
    toast('success', res.message || '已请求取消')
    await loadOperations()
    schedulePoll()
  } catch (e) {
    toast('error', errorInfo(e).message)
  }
}
async function recoverOp(op) {
  opRecovering.value = op.operation_id
  opActionMessage.value = ''
  try {
    const res = await api.recoverCloudOperation(op.operation_id)
    opActionMessage.value = res.message || '恢复检查完成'
    toast(res.ok ? 'success' : 'error', res.message || '恢复检查完成')
    await loadOperations()
    await refreshAfterMutation()
  } catch (e) {
    const info = errorInfo(e)
    opActionMessage.value = `恢复检查失败：${info.message}`
    toast('error', '恢复检查失败：' + info.message)
    await loadOperations()
  } finally {
    opRecovering.value = ''
  }
}

watch(() => filter.q, () => {})
onMounted(async () => {
  try {
    const res = await fetch('/api/cloud-accounts', { headers: { Accept: 'application/json' } })
    if (res.ok) {
      const data = await res.json()
      hasLegacyCloudProfiles.value = Boolean(data?.profiles && Object.keys(data.profiles).length)
    }
  } catch { /* optional */ }
  await refreshAll(false)
  schedulePoll()
})
onBeforeUnmount(() => {
  disposed = true
  clearTimeout(pollTimer)
})
</script>

<style scoped>
.cm-root { display: flex; flex-direction: column; gap: 18px; min-width: 0; }
.legacy-token-drawer { padding: 12px 16px; }
.legacy-drawer-summary { cursor: pointer; font-weight: 600; display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; color: var(--muted); }
.legacy-drawer-body { display: flex; flex-direction: column; gap: 16px; margin-top: 14px; }
.cm-wrap { flex-wrap: wrap; }
.cm-break { overflow-wrap: anywhere; word-break: break-word; min-width: 0; }
.cm-overview-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; margin-top: 12px; }
.cm-kpi { border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 12px 14px; background: var(--surface-subtle); min-width: 0; }
.cm-kpi-main { font-size: 16px; font-weight: 700; margin: 4px 0; overflow-wrap: anywhere; }
.cm-filters { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 10px 12px; align-items: end; margin-bottom: 12px; }
.cm-filter-q { grid-column: span 2; }
.cm-filter-actions { align-self: end; }
@media (max-width: 760px) { .cm-filter-q { grid-column: span 1; } }
.cm-model-grid { display: flex; flex-direction: column; gap: 12px; }
.cm-model-card { border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 12px 14px; background: var(--surface-subtle); min-width: 0; }
.cm-model-head { display: flex; justify-content: space-between; gap: 10px; align-items: flex-start; }
.cm-model-title { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 14px; overflow-wrap: anywhere; }
.cm-kv { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 3px 16px; margin-top: 8px; font-size: 12.5px; }
.cm-kv > div { min-width: 0; overflow-wrap: anywhere; }
.cm-model-actions { margin-top: 10px; }
.cm-overlay, .cm-drawer-overlay { position: fixed; inset: 0; background: rgba(15, 23, 42, 0.45); z-index: 200; display: flex; align-items: flex-start; justify-content: center; padding: 28px 16px; overflow-y: auto; }
.cm-drawer-overlay { z-index: 199; justify-content: flex-end; padding: 0; }
.cm-modal { background: var(--surface); border-radius: var(--radius); width: min(860px, 100%); box-shadow: 0 20px 60px rgba(15, 23, 42, 0.3); max-height: none; min-width: 0; }
.cm-modal-sm { width: min(600px, 100%); }
.cm-modal-head, .cm-drawer-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; padding: 14px 18px; border-bottom: 1px solid var(--border); position: sticky; top: 0; background: var(--surface); z-index: 2; border-radius: var(--radius) var(--radius) 0 0; }
.cm-modal-body { padding: 14px 18px 20px; }
.cm-drawer { width: min(720px, 100vw); height: 100vh; background: var(--bg); box-shadow: -12px 0 40px rgba(15, 23, 42, 0.25); display: flex; flex-direction: column; min-width: 0; }
.cm-drawer-head { border-radius: 0; }
.cm-drawer-body { padding: 14px 16px 32px; overflow-y: auto; flex: 1; }
.cm-detail-pills { display: flex; flex-wrap: wrap; gap: 6px; }
.cm-detail-card { padding: 12px 14px; margin-top: 12px; }
.cm-section-title { font-size: 13.5px; font-weight: 700; margin: 0 0 8px; color: var(--text); }
.cm-check-result { margin-top: 12px; }
.cm-compat-box { border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 10px 12px; background: var(--surface-subtle); margin-top: 8px; }
.cm-compat-head { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.cm-cost-box { margin-top: 10px; }
.cm-op-card { border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 10px 12px; background: var(--surface-subtle); margin-top: 8px; }
.cm-op-card.cm-op-needs_attention { border-color: #fde68a; background: var(--warning-soft); }
.cm-op-card.cm-op-running, .cm-op-card.cm-op-pending { border-color: #c7d2fe; background: #f8faff; }
.cm-op-head { display: flex; justify-content: space-between; gap: 10px; flex-wrap: wrap; align-items: flex-start; }
.cm-op-body { margin-top: 6px; min-width: 0; }
.cm-op-inline { border: 1px solid var(--border); border-radius: var(--radius-sm); padding: 10px 12px; background: var(--surface-subtle); margin-top: 10px; min-width: 0; }
.cm-progress-line { display: flex; align-items: center; gap: 8px; margin: 6px 0; flex-wrap: wrap; }
.cm-progress-bar { flex: 1; min-width: 140px; height: 10px; background: #e2e8f0; border-radius: 999px; overflow: hidden; }
.cm-progress-fill { height: 100%; background: linear-gradient(90deg, #6366f1, #3b82f6); border-radius: 999px; transition: width 0.15s ease; }
.cm-progress-fill.unknown { background: repeating-linear-gradient(45deg, #cbd5e1, #cbd5e1 6px, #e2e8f0 6px, #e2e8f0 12px); width: 100% !important; opacity: 0.6; }
.cm-json { white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word; background: #0f172a; color: #e2e8f0; border-radius: var(--radius-sm); padding: 10px 12px; font-family: var(--font-mono); font-size: 11.5px; max-height: 360px; overflow: auto; margin: 6px 0 0; }
.cm-table td, .cm-table th { vertical-align: top; }
.cm-table { font-size: 12px; }
@media (max-width: 640px) {
  .cm-overlay { padding: 10px 8px; }
  .cm-modal-head, .cm-drawer-head { padding: 10px 12px; }
  .cm-modal-body, .cm-drawer-body { padding: 10px 12px 20px; }
  .cm-kv { grid-template-columns: 1fr; }
}
</style>
