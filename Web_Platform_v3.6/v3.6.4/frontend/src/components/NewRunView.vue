<template>
  <div>
    <div v-if="mode === 'p1'" class="step-strip experiment-nav" role="navigation" aria-label="新建任务步骤">
      <button type="button" @click="jump('project')" class="step-chip" :class="{ done: Boolean(scanResult), active: !scanResult }">
        <span class="step-num">1</span><span>项目识别</span>
        <span class="step-state">{{ scanResult ? '已扫描' : '待扫描' }}</span>
      </button>
      <button type="button" @click="jump('model')" class="step-chip" :class="{ done: Boolean(stepModel), active: Boolean(scanResult) && !stepModel }">
        <span class="step-num">2</span><span>模型与语言框架</span>
        <span class="step-state" :title="stepModel">{{ stepModel || '待配置' }}</span>
      </button>
      <button type="button" @click="jump('spec')" class="step-chip" :class="{ done: Boolean(requirementsState) }">
        <span class="step-num">3</span><span>需求与执行参数</span>
        <span class="step-state">{{ requirementsState || '可选/待确认' }}</span>
      </button>
      <button type="button" @click="jump('submit')" class="step-chip" :class="{ done: Boolean(preflight?.ok), active: Boolean(scanResult && stepModel) && !preflight }">
        <span class="step-num">4</span><span>预检与提交</span>
        <span class="step-state">{{ preflight ? (preflight.ok ? '已通过' : '未通过') : '待预检' }}</span>
      </button>
    </div>

    <div v-else class="step-strip experiment-nav three-steps" role="navigation" aria-label="调整参数步骤">
      <button class="step-chip" type="button" @click="jump('project')"><span class="step-num">1</span><span>选择基线</span>
        <span class="step-state">{{ p3Source?.organization?.number ? runNumber(p3Source.organization.number) : p3Baseline ? '已选择' : '待选择' }}</span></button>
      <button class="step-chip" type="button" @click="jump('model')"><span class="step-num">2</span><span>调整变量</span>
        <span class="step-state">{{ selectedFields.length ? '已选 '+selectedFields.length+' 项' : '沿用基线' }}</span></button>
      <button class="step-chip" type="button" @click="jump('submit')"><span class="step-num">3</span><span>预检与提交</span>
        <span class="step-state">{{ previewDirty ? '设置已改' : preflight?.ok ? '预检通过' : '待预检' }}</span></button>
    </div>
    <div v-if="mode === 'p1' && env.server_mode === false" class="card identity-panel">
      <ExperimentFields ref="identityFields" v-model="identity" :groups="groupOptions" />
    </div>
    <!-- ================= 实践 3：基线继承 ================= -->
    <template v-if="mode === 'p3'">
      <div class="card exp-section" tabindex="-1" ref="projectArea" data-jump="project">
        <div class="card-header">
          <h3 class="card-title">选择基线与对比方式</h3>
          <button class="btn btn-sm" :disabled="!p3Baseline || !!tempError || !!depthIssue" @click="loadInheritance()">刷新继承与差异预览</button>
        </div>
        <div class="form-grid">
          <div class="field">
            <label>基线实验（按角色分组）</label>
            <select class="select" aria-label="基线实验" v-model="p3Baseline" @change="onBaselineChange">
              <option value="">请选择基线实验…</option>
              <optgroup v-for="g in groupedExperiments" :key="g.key" :label="g.label">
                <option v-for="e in g.items" :key="e.name" :value="e.name">
                  {{ pickerLabel(e) }}{{ e.attempt ? '' : '（未执行）' }}
                </option>
              </optgroup>
            </select>
            <span v-if="p3Source?.organization" class="field-hint">来源 {{ runLabel(p3Source) }} · {{ groupName(p3Source) || '未分组' }}</span>
          </div>
          <div class="field">
            <label title="variant">本次实验标签</label>
            <input class="input" v-model="p3Variant" placeholder="例如 P3-Opt" />
          </div>
          <div v-if="p3Strict" class="field">
            <label title="expected_variable">预期变量（可选）</label>
            <select class="select" v-model="p3Expected">
              <option value="">不指定（严格模式只允许恰好一个主变量变化）</option>
              <option v-for="(label, key) in variableLabels" :key="key" :value="key">{{ label }}（{{ key }}）</option>
            </select>
          </div>
          <div v-if="!cloudRun" class="field">
            <label>临时输入密钥（仅本次请求使用，不落盘）</label>
            <input class="input" type="password" v-model="p3ApiKey" autocomplete="off"
              placeholder="可选；仅用于已选择认证的服务" />
            <span class="field-hint">更换服务地址或认证方式后，请重新指定服务凭据。切换模型或服务后，原单价不再用于估算。</span>
          </div>
        </div>
        <ExperimentFields v-if="p3Source?.organization && env.server_mode === false" :key="p3Baseline" ref="identityFields" v-model="identity"
                          :groups="groupOptions" style="margin:12px 0" />
        <div class="optimization-options">
          <div>
            <strong>{{ p3Strict ? '单变量对照' : '多参数优化' }}</strong>
            <p>{{ p3Strict ? '只允许一个主变量变化，其他配置保持一致。' : '可同时勾选多项。若多个参数一起改变，只能评价整组改动的效果。' }}</p>
          </div>
          <label class="checkbox-row">
            <input type="checkbox" data-testid="strict-mode" v-model="p3Strict" @change="onStrictModeChange" />
            严格单变量模式
          </label>
        </div>
        <div v-if="attendedCloudRun && p3Preview" class="alert alert-info small">
          默认继承所选实验实际使用的参数。勾选后只改本轮，原实验保持不变。提交前请确认已加载 {{ p3Preview.resolved.model }} 的相同版本和精度。
          <button class="btn btn-sm" type="button" @click="refreshAttendedSession">刷新云端会话</button>
        </div>
        <div v-else-if="legacyCloudRun && p3Preview" class="alert alert-info small">
          沿用云端模型 {{ p3Preview.resolved.aup_model_name }} · {{ p3Preview.resolved.aup_runtime_minutes }} 分钟 · 最多 {{ p3Preview.resolved.aup_max_credits }} 积分。本次对照需单独预检和确认费用。
        </div>
        <p v-if="previewDirty && p3Baseline" class="small muted" role="status">设置已改。请点击「核对配置差异」查看这次真正改变了什么。</p>
        <div v-if="p3Preview?.audit && !previewDirty" class="alert" :class="!p3Preview.audit.ok ? 'alert-danger' : p3Preview.audit.changed_primary?.length ? 'alert-success' : 'alert-info'">
          <div v-if="p3Preview.audit.ok">
            <strong>{{ p3Preview.audit.strict ? '单变量审计通过' : '配置差异已核对' }}</strong> · {{ describeChanges(p3Preview.audit, p3Preview.diff) }}
            <span v-if="(p3Preview.audit.changed_run_control_labels || []).length">
              · 运行设置也有变化 {{ describeControls(p3Preview.audit) }}
            </span>
          </div>
          <div v-else>
            <strong>单变量审计未通过：</strong>
            <ul class="plain-list"><li v-for="(v, i) in p3Preview.audit.violations" :key="i">{{ v }}</li></ul>
          </div>
        </div>
        <div v-if="!previewDirty && p3Preview?.audit?.warnings?.length" class="alert alert-warning small" role="status">
          <ul class="plain-list"><li v-for="(w,i) in p3Preview.audit.warnings" :key="i">{{ auditWarning(w) }}</li></ul>
        </div>
        <div v-if="p3Preview?.baseline" class="muted small" style="margin-top:8px">
          基线：<strong>{{ runLabel(p3Source) || p3Preview.baseline.variant || p3Preview.baseline.name }}</strong>
          · 角色 {{ p3Preview.baseline.role?.label }} · 模型 {{ p3Preview.baseline.model || '未记录' }}
          · 模式 {{ p3Preview.baseline.model_mode }} · {{ p3Preview.baseline.has_attempt ? '已执行，可作对比基准' : '尚未执行，仅作配置继承' }}
        </div>
      </div>

      <div class="card exp-section" tabindex="-1" ref="modelArea" data-jump="model">
        <div class="card-header">
          <h3 class="card-title">本次要改的变量</h3>
          <button class="btn btn-sm" @click="moreOverrides = !moreOverrides">{{ moreOverrides ? '收起更多字段' : '更多可改字段' }}</button>
        </div>
        <details v-if="p3ProfileDiff.length" class="p3-profile-diff" data-testid="p3-profile-diff">
          <summary>档案「{{p3ComparedProfile.label}}」有 {{p3ProfileDiff.length}} 项与基线不同。本轮默认沿用基线。</summary>
          <div v-for="field in p3ProfileDiff" :key="field.key">
            {{field.label}} · 基线 {{field.before}} · 档案 {{field.after}}
          </div>
        </details>
        <div class="param-summary">
          <span>已选 {{ selectedFields.length }} 项</span>
          <span v-for="field in selectedFields" :key="field.key" class="pill pill-primary">{{ field.label }}</span>
          <span v-if="p3Preview?.audit && selectedFields.length" class="muted small" data-testid="preview-edits" role="status">{{ previewDirty ? '尚未核对' : describeChanges(p3Preview.audit, p3Preview.diff) }}</span>
          <button type="button" :disabled="!p3Baseline || !!tempError || !!depthIssue" class="btn btn-sm" @click="loadInheritance()">核对配置差异</button>
        </div>
        <div class="table-wrap param-table">
          <table class="data-table">
            <thead>
              <tr><th style="width:64px">调整</th><th>变量</th><th>来源</th><th>基线值</th><th>本次设置</th></tr>
            </thead>
            <tbody>
              <tr v-for="def in visibleOverrides" :key="def.key" :class="{chosen:p3Checked[def.key]}" :data-field="def.key">
                <td><input type="checkbox" v-model="p3Checked[def.key]" :aria-label="'调整 '+def.label" :disabled="!p3Preview || (def.key === 'context_depth' && depthLocked)" /></td>
                <td :title="def.key"><strong>{{ def.label }}</strong></td>
                <td>
                  <span v-if="p3Checked[def.key]" class="pill pill-warning">手动设置</span>
                  <span v-else-if="p3Original?.provenance?.[def.key]" class="pill" :class="sourceClass(p3Original.provenance[def.key].source)">
                    {{ sourceLabel(p3Original.provenance[def.key].source) }}
                  </span>
                  <span v-else class="muted">—</span>
                </td>
                <td class="mono small" data-testid="baseline-value" style="max-width:260px;word-break:break-all">{{ baselineValue(p3Original, def.key) }}</td>
                <td>
                  <template v-if="def.key === 'context_depth' && p3Original">
                    <ContextDepth compact :profile="depthProfile" :inactive="fixedContext" :error="depthError"
                                  :editable="!!p3Checked.context_depth" :model-value="p3Depth"
                                  @update:model-value="p3Values.context_depth = $event" @refresh="depthRefresh++">
                      <button v-if="depthLimit" type="button" class="btn btn-sm" @click="enableAutomaticContext"
                              title="将勾选上下文文件，改为按深度自动附带">改为自动附带</button>
                    </ContextDepth>
                    <div v-if="depthOutOfRange" class="small" role="alert" style="color:#b42318">{{ depthIssue }}</div>
                  </template>
                  <span v-else-if="!p3Checked[def.key]" class="muted small">{{p3Original?'沿用基线':'请先选择基线'}}</span>
                  <template v-else-if="def.key === 'context_files'">
                    <label class="small"><input type="checkbox" v-model="p3AutoContext" /> 按深度自动附带</label>
                    <input v-if="!p3AutoContext" class="input" v-model="p3Values.context_files" aria-label="固定上下文文件"
                           placeholder="路径用逗号分隔，留空则不附带" />
                  </template>
                  <template v-else-if="def.kind === 'bool'">
                    <input type="checkbox" v-model="p3Values[def.key]" :aria-label="def.label+' 的覆盖值'" :disabled="!p3Checked[def.key]" />
                  </template>
                  <textarea v-else-if="def.kind === 'textarea'" class="textarea" style="min-height:60px"
                    v-model="p3Values[def.key]" :aria-label="def.label+' 的覆盖值'" :disabled="!p3Checked[def.key]" />
                  <select v-else-if="def.kind === 'select'" class="select" v-model="p3Values[def.key]" :aria-label="def.label+' 的覆盖值'" :disabled="!p3Checked[def.key]">
                    <option v-for="opt in def.options" :key="opt" :value="opt">{{ opt }}</option>
                  </select>
                  <TemperatureInput v-else-if="def.kind === 'temperature'" v-model="p3Values[def.key]" hint
                    :sampling-required="def.key==='aup_temperature' && !!p3Effective('aup_do_sample')" :aria-label="def.label+' 的覆盖值'" />
                  <input v-else class="input" :type="def.kind === 'number' ? 'number' : 'text'" step="any"
                    v-model="p3Values[def.key]" :aria-label="def.label+' 的覆盖值'" :disabled="!p3Checked[def.key]" />
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="p3Preview?.resolved" class="alert alert-info small" style="margin-top:10px" data-testid="p3-token-hints">
          <strong>本轮参数</strong>
          <span>总上下文 {{ p3Window ? p3Window.toLocaleString() + ' Token' : '未指定' }}</span>
          · <span>最大输出 {{ p3Effective('max_tokens') ?? '—' }} Token</span>
          · <span>温度 {{ tempError ? '请检查输入' : p3Effective(p3TempKey) ?? '—' }}</span>
          <div v-if="Number(p3Effective('max_tokens')) > 0 && Number(p3Effective('max_tokens')) < 1024" style="color:#92400e;margin-top:4px">
            最大输出低于 1024 Token，生成较长的测试时可能截断。
          </div>
          <div v-if="p3Checked[p3TempKey] && !tempError" style="color:#445878;margin-top:4px">
            单次生成可能有随机波动。请核对模型调用记录，并通过重复采样评估差异。
          </div>
        </div>
      </div>

      <div v-if="p3Preview?.diff && !previewDirty" class="card">
        <div class="card-header">
          <h3 class="card-title">实验前配置差异预览</h3>
          <span class="muted small">共 {{ p3Preview.diff.changed_count }} 项记录有变化，含自动调整的设置</span>
        </div>
        <div v-if="!(p3Preview.diff.changed_rows || []).length" class="empty">当前配置与基线完全相同。</div>
        <div class="table-wrap" v-else>
          <table class="data-table">
            <thead><tr><th>字段</th><th>基线值</th><th>本轮值</th><th>类型</th></tr></thead>
            <tbody>
              <tr v-for="row in p3Preview.diff.changed_rows" :key="row.key">
                <td :title="row.key"><strong>{{ variableName(row.key, row.label) }}</strong></td>
                <td class="mono small">{{ row.before_text }}</td>
                <td class="mono small">{{ row.after_text }}</td>
                <td><span class="pill">{{ categoryLabel(row.category, row.derived) }}</span></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </template>

    <!-- ================= 实践 1：完整表单 ================= -->
    <template v-else>
      <div class="card exp-section" tabindex="-1" ref="projectArea" data-jump="project">
        <div class="card-header">
          <h3 class="card-title">被测项目与范围</h3>
          <button v-if="scanResult" class="btn btn-sm" :disabled="projectBusy" @click="scanProject(form.project_dir)">重新扫描</button>
        </div>
        <div class="form-grid">
          <div class="field" style="grid-column: span 2">
            <label for="new-project-dir">项目目录（本机路径）</label>
            <div class="inline-row">
              <input id="new-project-dir" class="input" v-model="form.project_dir" :disabled="projectBusy" placeholder="例如 D:/work/my-project" />
              <ProjectFolderButton v-if="env.local_project_picker" v-model:busy="picking" primary
                                   :disabled="projectBusy" @selected="selectDirectory" @error="msg => emit('toast', { type: 'error', msg })" />
              <button class="btn" :disabled="projectBusy || !form.project_dir" @click="scanProject(form.project_dir)">
                {{ scanning ? '扫描中…' : '扫描项目' }}
              </button>
            </div>
          </div>
          <details class="advanced" style="grid-column:span 2">
            <summary>其他导入方式 · ZIP 或公开 GitHub 仓库</summary>
            <div style="margin-top:12px">
            <label>或上传项目 ZIP（安全解压与限制校验）</label>
            <input class="input" type="file" accept=".zip" :disabled="projectBusy" @change="uploadZip" />
            <span class="field-hint">限制：≤{{ env.limits?.max_upload_mb || 200 }}MB，解压 ≤{{ env.limits?.max_uncompressed_mb || 500 }}MB，拒绝路径穿越/符号链接/重复条目/异常压缩比。</span>
          </div>
            <div class="inline-row" style="margin-top:12px">
              <input class="input" placeholder="https://github.com/owner/repo" v-model.trim="repoUrl" data-testid="public-repo" />
              <input class="input" placeholder="完整提交 SHA（留空使用默认分支）" v-model.trim="repoRevision" />
              <label><input type="checkbox" v-model="repoConsent" data-testid="public-consent" /> 允许匿名下载公开源码</label>
              <button class="btn" data-testid="public-import" :disabled="!repoConsent || !repoUrl || projectBusy" @click="importPublic">导入并扫描</button>
            </div>
            <div class="small muted" v-if="imported?.project_dir === form.project_dir">固定提交 {{ imported.revision }}</div>
          </details>
        </div>
        <details v-if="scanResult" class="scan-summary">
          <summary style="cursor:pointer">自动检测结果 · {{ scanResult.project_name }} · {{ scanResult.framework_label }} · {{ scanResult.file_count }} 个索引文件</summary>
          <div v-if="hasManualDetectionOverride" class="inline-row">
            <span v-if="hasManualDetectionOverride" class="pill pill-warning">已人工修改语言/框架/测试目录设置</span>
            <span v-else class="pill pill-muted">当前未人工覆盖自动识别</span>
            <button v-if="hasManualDetectionOverride" class="btn btn-sm" @click="resetAutoDetection">恢复自动识别</button>
          </div>
          <div class="kv-grid">
            <div class="kv-item"><span class="muted">项目</span><strong>{{ scanResult.project_name }}</strong></div>
            <div class="kv-item"><span class="muted">识别框架</span><strong>{{ scanResult.framework_label }}</strong></div>
            <div class="kv-item"><span class="muted">主要语言（含测试文件）</span><strong>{{ scanResult.languages?.primary_label || scanResult.languages?.primary_language || '未识别' }}</strong>
              <span v-if="scanResult.languages?.subtypes?.javascript || scanResult.languages?.subtypes?.typescript" class="muted small">
                文件构成：JavaScript {{ scanResult.languages.subtypes.javascript ?? 0 }} · TypeScript {{ scanResult.languages.subtypes.typescript ?? 0 }}
              </span>
            </div>
            <div class="kv-item"><span class="muted">索引文件</span><strong class="num">{{ scanResult.file_count }}</strong></div>
            <div class="kv-item"><span class="muted">测试目录</span><strong>{{ (scanResult.test_dirs || []).join('、') || '—' }}</strong></div>
            <div class="kv-item"><span class="muted">覆盖率 / 变异工具</span><strong>{{ scanResult.coverage_tool_hint || '—' }} / {{ scanResult.mutation_tool_hint || '—' }}</strong></div>
            <div class="kv-item"><span class="muted">默认测试命令</span>
              <strong class="small mono">{{ scanResult.test_command_preview?.join(' ') || '请在高级执行设置中填写' }}</strong>
            </div>
            <div class="kv-item"><span class="muted">当前生效（人工修改优先）</span>
              <strong class="small">{{ form.framework || scanResult.framework || '自动' }} / {{ form.test_dir || (scanResult.test_dirs || []).join(', ') || '自动' }}</strong>
            </div>
          </div>
          <div v-if="scanResult.unverified_tools?.length" class="alert alert-warning">未能验证或启动的工具 {{ scanResult.unverified_tools.join('、') }}</div>
          <div v-if="(scanResult.missing_tools || []).length" class="alert alert-warning" style="margin-top:10px">
            未检测到 {{ scanResult.missing_tools.join('、') }}。可在环境监测中查看安装说明。缺少可选工具时，对应的指标可能无法测量。
          </div>
          <div v-if="scanResult.capabilities?.length" class="tool-status">
            <span v-for="c in scanResult.capabilities" :key="c.id" class="pill">
              {{ c.name }} · {{ c.files }} 文件 · 变异 {{ c.mutation_setup || c.local_mutation_tool || '待核验' }}
            </span>
          </div>
        </details>
        <ProjectScope v-if="scanResult" :key="scopeKey" :path="form.project_dir"
          v-model:selection="form.target_selection" v-model:dependencies="form.include_dependencies" v-model:budget="form.context_budget_tokens"
          @files="form.focus_files = $event" @mode="scopeKind = $event">
          <div v-if="scanResult.files?.length" class="field" style="margin-top:14px">
          <label>目标源码文件 focus_files</label>
          <div class="inline-row">
            <input class="input" v-model="fileSearch" placeholder="按路径搜索…" />
            <button class="btn btn-sm" @click="selectVisible">全选当前</button>
            <button class="btn btn-sm" @click="form.focus_files = []">清空</button>
            <span class="pill pill-primary">已选 {{ form.focus_files.length }} / {{ scanResult.files.length }}</span>
          </div>
          <div class="file-list">
            <label v-for="f in visibleFiles" :key="f.path" class="file-row">
              <input type="checkbox" :value="f.path" v-model="form.focus_files" />
              <span class="mono">{{ f.path }}</span>
              <span class="muted small">{{ f.language }} · {{ f.lines }} 行</span>
            </label>
            <div v-if="!visibleFiles.length" class="empty small">没有匹配的文件。</div>
          </div>
        </div>
        </ProjectScope>
        <ContextDepth v-if="scanResult" :profile="depthProfile" :error="depthError"
                      :inactive="p1WithoutFiles ? '未勾选附带依赖文件，本轮仅提交目标源码。' : ''"
                      :model-value="p1Depth" @update:model-value="form.context_depth = $event" @refresh="depthRefresh++" />
      </div>

      <div class="card exp-section" tabindex="-1" ref="modelArea" data-jump="model">
        <div class="card-header">
          <h3 class="card-title">模型与测试框架</h3>
          <div class="inline-row">
           <select aria-label="选择已保存模型" class="select" v-model="picked" @change="pickSaved" @focus="refreshModelChoices" style="max-width:300px">
             <option value="">选择档案或手动配置</option>
             <option v-for="m in aupChoices" :key="m.id" :value="m.id">
               AUP · {{m.label}}{{m.ready?'':'（待加载）'}}
             </option>
             <option v-for="p in presetOptions" :key="p.id" :value="p.id" :disabled="p.model_mode==='local'&&!p.local_protocol">{{p.label}}</option>
           </select>
           <button class="btn btn-sm" type="button" @click="emit('navigate','models')">模型管理</button>
          </div>
        </div>
        <div v-if="picked" class="v4-actions" data-testid="current-model">
          <strong>{{selectedAup?.repo || selectedPreset?.label}}</strong>
          <span class="pill pill-success">{{form.model_mode==='aup'?'AUP 云端':form.model_mode==='local'?'本地模型':'外部 API'}}</span>
          <span class="muted">{{selectedAup ? (aupProfileBlock?'待加载':attendedSession?.device) : form.model}}</span>
          <span v-if="form.model_mode==='api'" class="pill" data-testid="response-mode"
                :title="streamRestriction || '可在更多高级参数中调整'">{{ useStream ? '流式响应' : '非流式响应' }}</span>
          <span v-if="savedProfile && !form.api_key" class="pill pill-success">使用已保存密钥</span>
          <button v-if="!aupProfileBlock" class="btn btn-sm" @click="tune=!tune">{{tune?'收起参数':form.model_mode==='aup'?'调整本轮参数':'调整参数与认证'}}</button>
          <button v-if="manualParameters.length" class="btn btn-sm" type="button" @click="restoreProfile">恢复档案参数</button>
        </div>
        <div v-if="selectedAup" data-testid="aup-generation" class="field-hint">温度 {{form.temperature}} · 最大输出 {{form.max_tokens}} Token · 总上下文 {{form.context_window || '模型上限'}} · 提示词 {{form.max_prompt_chars}} 字符</div>
        <div v-if="aupProfileBlock" class="alert alert-warning small" role="alert" data-testid="aup-profile-block">
          {{aupProfileBlock}}
          <button v-if="!picked" type="button" class="btn btn-sm" @click="pickSaved()">手动配置</button>
        </div>
        <div v-if="manualParameters.length" class="field-hint" data-testid="manual-parameters">本轮手动设置优先 · {{ manualParameters.join('、') }}</div>
        <div v-if="targetPending" class="alert alert-warning" role="alert">
          档案的服务地址、模型或认证配置已变，请核对后重新选择。
          <div class="mono">{{ selectedPreset?.model }} · {{ selectedPreset?.endpoint }} · {{ selectedPreset?.api_auth }}</div>
          <button class="btn btn-sm" type="button" @click="pickSaved">确认使用更新后的档案</button>
        </div>
        <div v-show="(!picked||tune) && !aupProfileBlock">
        <div v-if="selectedPreset && form.model_mode !== 'aup'" class="alert alert-info small" style="margin-bottom:12px">
          <strong>{{ selectedPreset.label }}</strong> · 来源分类：{{ selectedPreset.model_mode === 'local' ? '本地模型' : '外部 API' }}
          · 地址：<span class="mono">{{ selectedPreset.endpoint || '—' }}</span>
          · 能力声明：
          <span class="pill" v-for="cap in presetCapabilities" :key="cap.key" :class="cap.ok ? 'pill-success' : 'pill-warning'" style="margin-left:4px">
            {{ cap.label }} {{ cap.ok ? '声明支持' : '声明不支持' }}
          </span>
          <div class="muted" style="margin-top:4px">
            能力声明由档案提供，请按实际服务核对。外部 API 拒绝参数时不会自动改参重发。
          </div>
        </div>
        <div class="form-grid">
          <div class="field">
            <label>模型来源</label>
            <select class="select" v-model="form.model_mode" @change="picked='';presetId=''">
              <option value="api">外部 OpenAI 兼容 API</option>
              <option value="local">本地模型（Ollama / 本机服务）</option>
              <option value="aup">AUP 云端 GPU</option>
            </select>
            <span class="field-hint" v-if="form.model_mode === 'local'">本机模式仅允许 localhost、127.0.0.1 或 ::1，认证需单独选择。</span>

            <span class="field-hint" v-else-if="form.model_mode === 'api'">已有 AUP 推理服务也选此项。只调用填写的模型接口，不申请或启停算力。请使用服务专用密钥，勿填 Hub 令牌。</span>
          </div>
          <div class="field" v-if="form.model_mode === 'local'">
            <label for="run-local-endpoint">本机接口地址</label>
            <div class="inline-row">
              <input class="input" id="run-local-endpoint" v-model.trim="form.local_endpoint" autocomplete="off" :placeholder="localEndpointHint(form.local_protocol)" />
            </div>
            <LocalCatalog prefix="run" :model="form.model" :endpoint="form.local_endpoint" @choose="form.model = $event" />
          </div>
          <LocalInference v-if="form.model_mode === 'local'" prefix="run" run
            v-model:protocol="form.local_protocol" v-model:auth="form.api_auth" v-model:env="form.api_key_env" v-model:secret="form.api_key" />
          <div class="field" v-else-if="form.model_mode === 'api'">
            <label for="run-api-endpoint">API 接口地址（{{ form.api_mapping ? '自定义 JSON' : (form.api_protocol || 'Chat Completions') }}）</label>
            <ModelEnvInput endpoint id="run-api-endpoint" v-model="form.api_endpoint"
              :protocol="form.api_mapping ? 'mapped-json' : form.api_protocol"
              :placeholder="form.api_mapping ? '完整 JSON POST 地址' : (form.api_protocol === 'anthropic-messages' ? 'https://.../v1/messages' : (form.api_protocol === 'gemini-generate-content' ? 'https://.../models/<model>:generateContent' : 'https://provider.example/v1/chat/completions'))" />
          </div>
            <div class="field" v-if="form.model_mode !== 'aup'">
            <label>模型 ID</label>
            <input class="input" v-model="form.model" :disabled="form.model_mode === 'aup'"
              id="experiment-model-id" placeholder="请输入模型 ID 或选择已保存的档案" />
            </div>
          <template v-if="form.model_mode === 'api'">
            <div class="field" v-if="!form.api_mapping">
              <label for="run-api-protocol">接口协议</label>
              <select id="run-api-protocol" class="input" v-model="form.api_protocol">
                <option value="">Chat Completions（OpenAI 兼容）</option>
                <option value="anthropic-messages">Anthropic Messages（/v1/messages，非流式）</option>
                <option value="gemini-generate-content">Google Gemini 原生（:generateContent，非流式）</option>
              </select>
            </div>
            <div class="field">
              <label for="run-api-auth">认证头</label>
              <select id="run-api-auth" class="input" v-model="form.api_auth">
                <option value="bearer">Authorization · Bearer（无密钥时免认证）</option>
                <option value="x-api-key">X-API-Key</option>
                <option value="api-key">api-key</option>
                <option value="x-goog-api-key">x-goog-api-key（Google Gemini）</option>
              </select>
              <span class="field-hint">按接口协议选择。切换时清空临时密钥，请核对服务地址与密钥来源。</span>
            </div>
            <ApiCredentials prefix="run-api" run :saved="!!savedProfile" v-model:name="form.api_key_env" v-model:secret="form.api_key" />
            <div class="field" style="grid-column: 1 / -1">
              <label for="run-api-headers">自定义非敏感请求头（可选，每行 Header-Name: value）</label>
              <textarea id="run-api-headers" class="input" rows="2" v-model="form.api_headers_text"
                placeholder="例如 X-Project: demo"></textarea>
              <span class="field-hint">仅限非敏感路由/标识头，禁止填写密钥、Cookie 或 Authorization。</span>
            </div>
            <div v-if="form.api_mapping" class="field-hint" style="grid-column: 1 / -1" data-testid="mapped-summary">
              自定义 JSON · 非流式 · 不查询模型目录。模型 ID 可手填。请在模型配置管理中编辑映射。
              <details><summary>查看字段路径</summary><pre>{{ JSON.stringify(form.api_mapping, null, 2) }}</pre></details>
            </div>
            <div v-else-if="form.api_protocol === 'anthropic-messages' || form.api_protocol === 'gemini-generate-content'" class="field-hint" style="grid-column: 1 / -1">
              {{ form.api_protocol }} 原生协议 · 非流式 · 不查询 OpenAI 模型目录，请直接核对接口地址与模型 ID。
            </div>
            <ModelConnection v-else style="grid-column: span 2" test-id="api-connection-run"
              :saved-profile="savedProfile"
              :endpoint="form.api_endpoint" :model="form.model" :env-name="form.api_key_env"
              :auth="form.api_auth" :temporary-key="form.api_key" @consumed="form.api_key = ''" />
          </template>
          <template v-if="['local', 'api'].includes(form.model_mode)">
            <details class="advanced" style="grid-column: 1 / -1" data-testid="api-policy">
              <summary>模型单价与费用上限（可选）</summary>
              <p class="field-hint">仅按已上报的输入和输出 Token 估算。未计缓存优惠、分档或其他费用，实际扣费请查服务商账单。</p>
              <div class="form-grid">
                <label class="field">币种代码<input class="input" id="price-currency" v-model.trim="form.priceCurrency" maxlength="3" placeholder="三位大写字母" /></label>
                <label class="field">输入单价 / 百万 Token<input class="input" id="price-input" v-model="form.priceIn" type="number" min="0" step="any" /></label>
                <label class="field">输出单价 / 百万 Token<input class="input" id="price-output" v-model="form.priceOut" type="number" min="0" step="any" /></label>
                <label class="field">全程费用上限<input class="input" id="price-limit" v-model="form.costLimit" type="text" inputmode="decimal" placeholder="填写即阻止执行" /></label>
              </div>
              <p class="field-hint">当前无法强制约束外部服务的总扣费。设置上限后平台将阻止调用，不会按估算值放行。</p>
            </details>
          </template>
          <div class="field">
            <label>模型标签（可选）</label>
            <input class="input" v-model="form.model_tag" placeholder="可选" />
          </div>
          <template v-if="form.model_mode === 'aup'">
            <div v-if="attendedReady" class="field" style="grid-column: span 2" data-aup="attended-session-panel">
              <div class="alert alert-success">
                <div class="inline-row" style="flex-wrap:wrap;justify-content:space-between">
                  <div>
                    <strong>已连接本人 AUP 云端推理会话（普通用户单卡 · 可直接测试任意本机项目）</strong>
                    <span class="pill pill-success" style="margin-left:6px">就绪</span>
                  </div>
                  <div class="inline-row">
                    <button class="btn btn-sm" type="button" @click="refreshAttendedSession">刷新会话状态</button>
                    <button class="btn btn-sm" type="button" @click="emit('navigate', 'models')">前往模型管理（显存/停机核账）</button>
                  </div>
                </div>
                <div class="kv-grid" style="margin-top:8px">
                  <div class="kv-item"><span class="muted">已加载模型</span><strong>{{ attendedSession.repo }}</strong></div>
                  <div class="kv-item"><span class="muted">固定提交 / 精度</span><strong>{{ (attendedSession.commit || '').slice(0, 12) }} · {{ attendedSession.dtype }}</strong></div>
                  <div class="kv-item"><span class="muted">实测 GPU</span><strong>{{ attendedSession.device }}</strong></div>
                  <div class="kv-item"><span class="muted">总显存 / 当前剩余显存</span><strong>{{ fmtGiB(attendedSession.vram_total) }} / {{ fmtGiB(attendedSession.vram_free) }}</strong></div>
                  <div class="kv-item"><span class="muted">模型实占显存</span><strong>{{ fmtGiB(attendedSession.vram_used) }}</strong></div>
                  <div class="kv-item"><span class="muted">实测总上下文（Token）</span><strong>{{ attendedSession.context_limit ? Number(attendedSession.context_limit).toLocaleString() + ' Token' : '读取中' }}</strong></div>
                  <div class="kv-item"><span class="muted">加载次数 / 已服务请求</span><strong>{{ attendedSession.load_count || 1 }} 次 / {{ attendedSession.request_count || 0 }} 次</strong></div>
                </div>
                <div class="small muted" style="margin-top:6px">
                  所选代码和需求将发往当前 AUP 模型，测试和覆盖率在本机执行。会话可连续用于三个实践，结束后请回「模型管理 → AUP 云端」点「停机并核账」。
                </div>
              </div>
              <div class="form-grid" style="margin-top:10px">
                <div class="field"><label>采样温度 temperature（0–2）</label>
                  <TemperatureInput v-model="form.temperature" aria-label="采样温度 temperature" />
                  <span class="field-hint">0 为贪心解码，大于 0 启用采样；实践 3 可单变量调节。</span></div>
                <div class="field"><label>最大输出 Token（max_tokens）</label>
                  <input class="input" type="number" min="1" max="16384" v-model.number="form.max_tokens" />
                  <span class="field-hint">当前会话最多输出 16,384 Token，需为提示词留出空间。</span></div>
                <div class="field"><label>本次总上下文（context_window，可留空用模型上限）</label>
                  <input class="input" type="number" min="2" v-model.number="form.context_window"
                    @input="requestLimits?.forgetWindowSource()" :placeholder="attendedSession.context_limit ? '默认 ' + attendedSession.context_limit : '可选'" />
                  <span class="field-hint">实测总上下文 {{ attendedSession.context_limit ? Number(attendedSession.context_limit).toLocaleString() : '待读取' }} Token。</span></div>
                <div class="field"><label>提示词字符上限</label>
                  <input class="input" type="number" min="1000" v-model.number="form.max_prompt_chars" /></div>
                <div class="field"><label>批量模式</label>
                  <select class="select" v-model="form.aup_batch_mode">
                    <option value="merged">merged（合并所选目标为单条请求，推荐）</option>
                    <option value="independent">independent（每个目标文件一条请求）</option>
                  </select></div>
                <ModelLimits ref="requestLimits" mode="aup" :model="attendedSession.repo" :output="form.max_tokens"
                  :chars="form.max_prompt_chars" :preview="promptPreview" :temperature="form.temperature"
                  :session-context-limit="attendedSession.context_limit" :session-device="attendedSession.device"
                  v-model:window-size="form.context_window" @apply-output="v => { form.max_tokens = v }" />
              </div>
            </div>
            <template v-else>
            <div class="field" style="grid-column: span 2" data-aup="status-panel">
              <div class="alert alert-info small" style="margin-bottom:8px" data-aup="attended-guide">
                <strong>普通用户直连 AUP（推荐）：</strong>先到「模型管理」登录本人 AUP、选 CPU/GPU 查看显存并加载模型；加载就绪后回到本页即可直接选择本机任意项目运行实践 1 / 2 / 3（无需服务端 API Token）。
                <button class="btn btn-sm" type="button" style="margin-left:8px" @click="emit('navigate', 'models')">前往模型管理连接 AUP</button>
                <button class="btn btn-sm" type="button" style="margin-left:6px" @click="refreshAttendedSession">刷新云端会话</button>
              </div>
              <div class="alert" :class="aupStatus?.ready ? 'alert-success' : 'alert-warning'">
                <div class="inline-row" style="flex-wrap:wrap">
                  <strong>AUP 状态：</strong>
                  <span class="pill" data-aup="mode">{{ aupModeLabel }}</span>
                  <span class="pill" :class="aupStatus?.token_configured ? 'pill-success' : 'pill-danger'" data-aup="token">
                    Token：{{ aupStatus?.token_configured ? '已配置（仅状态）' : '未配置' }}
                  </span>
                  <span class="pill" :class="aupConnection.connected ? 'pill-success' : (aupConnection.checked ? 'pill-danger' : 'pill-muted')" data-aup="connection">
                    连接：{{ aupConnection.checked ? (aupConnection.connected ? '已连接' : '连接失败') : '未检测' }}
                  </span>
                  <button class="btn btn-sm" type="button" :disabled="aupProbing" data-aup="probe" @click="probeAup">
                    {{ aupProbing ? '只读检测中…' : '只读检测连接与资源' }}
                  </button>
                  <button class="btn btn-sm" type="button" :disabled="aupProbing" @click="refreshAupStatus(false)">刷新状态</button>
                </div>
                <div v-if="aupStatus && !aupStatus.ready && aupStatus.message" class="small" style="margin-top:6px" data-aup="message">{{ aupStatus.message }}</div>
                <div v-if="aupStatus?.mode === 'mock'" class="small" style="margin-top:6px">
                  <strong>本地 Mock 模拟：</strong>只连接 127.0.0.1 Mock 服务，不消耗真实积分；结果不代表真实云端验证。
                </div>
                <div v-else-if="aupStatus?.mode === 'live' && aupStatus?.offline_substitute" class="small" style="margin-top:6px" data-aup="offline-substitute-notice">
                  <strong>离线替代云端执行环境（offline_substitute_cloud）：</strong>经生产 live 调用链在本地回环替代实例运行，不访问真实网络/真实云端、不消耗真实积分；结果不代表真实 GPU 云端验证。
                </div>
                <div v-else-if="aupStatus?.mode === 'live'" class="small" style="margin-top:6px" data-aup="live-notice">
                  <strong>真实云端 live：</strong>仅访问固定地址 AUP 云端与 Hugging Face 公共模型；付费操作需明确确认与预算校验，预计费用以 AUP 结算为准。
                </div>
                <div v-if="aupConnection.error" class="small" style="margin-top:4px">只读检测错误：{{ aupConnection.error }}</div>
                <div v-if="aupConnection.checked && aupConnection.connected && aupConnection.has_existing_server" class="small" style="margin-top:4px">
                  账户已存在运行中的服务器：后端将拒绝自动启动/抢占新实例，请先确认并停止已有实例。
                </div>
                <div v-if="(aupConnection.unsettled_jobs || []).length" class="small" style="margin-top:4px">
                  存在未收尾的 AUP 任务（{{ (aupConnection.unsettled_jobs || []).map(j => j.job_id).join('、') }}）：请先到“任务/AUP 记录”执行只读恢复检查；后端拒绝启动新任务。
                </div>
                <div v-if="aupResource" class="kv-grid" style="margin-top:8px" data-aup="resource">
                  <div class="kv-item"><span class="muted">预计费用（只读预检）</span><strong>{{ costText(aupResource.estimated_cost) }}</strong></div>
                  <div class="kv-item"><span class="muted">预算占用（本地账本上限）</span><strong>{{ (aupStatus.budget_occupied?.jobs || []).length ? `${aupStatus.budget_occupied.jobs.length} 个历史任务` : '0 / 无占用记录' }}</strong></div>
                  <div class="kv-item"><span class="muted">余额变化（任务前后观测）</span><strong>{{ aupResource.balance_change?.text || '未获取' }}</strong></div>
                  <div class="kv-item"><span class="muted">已核实结算（账单/人工）</span><strong>{{ aupResource.verified_settlement?.text || '未核实' }}</strong></div>
                  <div class="kv-item"><span class="muted">GPU 可用性（只读）</span><strong>{{ aupResource.gpu?.available === true ? '可用' : (aupResource.gpu?.available === false ? '不可用' : '未获取') }}{{ aupResource.gpu?.reason ? ' · ' + aupResource.gpu.reason : '' }}</strong></div>
                  <div class="kv-item"><span class="muted">账户余额 / 每分钟费率（只读）</span><strong>{{ aupResource.balance ?? '未获取' }} / {{ aupResource.rate_per_minute ?? '未获取' }}</strong></div>
                </div>

              </div>
            </div>
            <div class="field" style="grid-column: span 2" data-aup="task-model-selector">
              <label>选择云端登记模型</label>
              <div class="inline-row">
                <select class="select" :disabled="aupTaskModelsLoading" v-model="aupSelectedKey" data-aup="model-select" aria-label="选择云端登记模型" @change="onAupTaskModelChange">
                  <option value="">请选择云端模型</option>
                  <option v-for="opt in aupTaskModelOptions" :key="opt.key" :value="opt.key">{{ opt.label }}</option>
                </select>
                <button class="btn btn-sm" type="button" data-aup="open-manager" @click="emit('navigate', 'models')">前往模型管理</button>
                <button class="btn btn-sm" type="button" :disabled="aupTaskModelsLoading" @click="refreshTaskModels()">
                  {{ aupTaskModelsLoading ? '刷新中…' : '刷新可选模型' }}
                </button>
              </div>
              <span v-if="aupTaskModelsLoading" class="field-hint">正在核对登记与验证状态…</span>
              <span v-else-if="aupSelectedModel?.task_ready" class="field-hint">
                {{ aupSelectedModel.repository_id }} · {{ aupSelectedModel.selected_dtype }} · {{ form.aup_gpu_selection }} × {{ form.aup_gpu_count }} ·
                {{ aupSelectedModel.verification_real ? '真实 GPU 验证记录' : '仅限离线验证环境' }}
              </span>
              <div v-else-if="aupSelectedModel" class="alert alert-warning small" style="margin-top:4px" data-aup="unverified-model-warning">
                <strong>{{ aupSelectedModel.display_name || aupSelectedModel.repository_id }}</strong>
                · {{ aupSelectedModel.reason || '当前不可用于任务' }}。{{ cloudNextStep(aupSelectedModel) }}
              </div>
              <span v-else-if="!aupTaskModelOptions.length" class="field-hint">请先在模型管理中登记模型。</span>
              <div v-if="(aupTaskModels.warnings || []).length" class="small warn-list" style="margin-top:4px" data-aup="task-model-warnings">{{ aupTaskModels.warnings.join(' ') }}</div>
            </div>
            <div class="field" style="grid-column:span 2">
              <div class="small muted" data-aup="privacy-warning">所选源码、需求和相关上下文将发送到云端。测试在本机执行。仅使用已有缓存，结束后自动关机，不自动重启。</div>
            </div>
            <div class="field"><label>运行时间（分钟）</label>
              <input class="input" type="number" min="1" max="240" v-model.number="form.aup_runtime_minutes" aria-label="AUP 运行时间" />
              <span class="field-hint">运行时间包含关机预留。</span></div>
            <div class="field"><label>单次积分上限</label>
              <input class="input" type="number" min="1" step="1" placeholder="填写本次积分上限" v-model.number="form.aup_max_credits" aria-label="AUP 积分上限" />
              <span class="field-hint">自行设置本次上限，预计费用超出时阻止启动。</span></div>
            <div class="field">
              <label for="aup-window">本次总上下文（Token）</label>
              <input id="aup-window" class="input" type="number" min="2" :max="registeredWindow"
                :disabled="!aupSelectedModel" v-model.number="form.context_window" />
              <span class="field-hint">登记总预算 {{ registeredWindow || '未设置' }}。本次可用输入 {{ Math.max(0, form.context_window - form.aup_max_new_tokens) }} Token，含模板和源码。</span>
            </div>
            <div class="field">
              <label for="aup-prompt-chars">提示词字符上限</label>
              <input id="aup-prompt-chars" class="input" type="number" min="1" :max="aupSelectedModel?.max_prompt_chars || undefined" v-model.number="form.max_prompt_chars" />
              <span class="field-hint"><template v-if="aupSelectedModel?.max_prompt_chars">登记上限 {{ aupSelectedModel.max_prompt_chars }} 字符。</template>字符和 Token 分开核对，预检包括模板和源码。</span>
            </div>
            <div class="field" style="grid-column:span 2">
              <label for="aup-output">每条请求最大输出 Token</label>
              <div class="btn-row">
                <input id="aup-output" class="input" type="number" style="flex:1;min-width:120px" min="1" :max="safeOutput"
                  :disabled="!aupSelectedModel" v-model.number="form.aup_max_new_tokens" @input="manualOutput = true"
                  :aria-invalid="!!aupOutputError" aria-label="AUP 最大输出 Token" />
                <button type="button" class="btn btn-sm"
                  :disabled="!safeOutput || safeOutput === form.aup_max_new_tokens || projectBusy || aupTaskModelsLoading"
                  @click="applySafeOutput" data-testid="use-safe-output">
                  使用本次上限
                </button>
              </div>
              <span v-if="aupSelectedModel" class="field-hint" data-testid="aup-output-budget">
                <strong>本次每条最多 {{ safeOutput ?? '待核对' }} Token</strong>
                · 登记输出上限 {{ aupOutputCap }} · 模型总上下文 {{ aupSelectedModel.context_limit ?? '未知' }} Token
                <template v-if="timeBudget"> · {{ timeBudget.count }} 条请求共享一次启动，启动及加载预留 {{ timeBudget.startup }} 秒，回传和关机预留 {{ timeBudget.other }} 秒。
                  按 {{ timeBudget.rate }} Token/秒估算，时间允许每条 {{ timeBudget.tokens }} Token。</template>
                <template v-if="promptReserve != null">已为{{ promptReserve.exact ? '实测' : '估算' }}输入预留 {{ promptReserve.tokens }} Token。</template>
                <template v-else-if="needsPromptCheck">请重新预览或预检，核对完整提示词后再使用上限。</template>
                <template v-else>还需核对完整提示词。</template>
                运行速度和启动耗时可能波动。
              </span>
              <span v-if="aupOutputError" class="small" style="color:#b42318" role="alert" data-testid="aup-limit-error">{{ aupOutputError }}</span>
            </div>
            <details class="advanced" style="grid-column:span 2">
              <summary>推理参数、缓存与关机预留</summary>
              <div class="form-grid" style="margin-top:12px">
            <div class="field"><label>思考模式</label>
              <select class="select" v-model="form.aup_thinking_mode" aria-label="AUP 思考模式">
                <option value="off">off（默认：关闭思考，节省 Token 预算）</option>
                <option value="on">on（仅 Qwen3-8B 等支持思考的模型；不支持的模型会被后端拒绝）</option>
              </select>
              <span class="field-hint">开启时思考内容与最终回答分开记录（不混入测试代码提取）；输出预算仍受 max_new_tokens 与 max_total_tokens 约束。</span></div>
            <div class="field"><label>采样策略</label>
              <label class="checkbox-row"><input type="checkbox" v-model="form.aup_do_sample" aria-label="AUP 采样开关" /><span>启用采样 do_sample（默认关闭=贪心解码）</span></label></div>
            <div class="field"><label>temperature（采样时生效，0–2）</label>
              <TemperatureInput v-model="form.aup_temperature" :sampling-required="form.aup_do_sample" aria-label="AUP temperature" /></div>
            <div class="field"><label>top_p（采样时生效）</label>
              <input class="input" type="number" step="0.05" v-model.number="form.aup_top_p" aria-label="AUP top_p" /></div>
            <div class="field"><label>top_k（采样时可选）</label>
              <input class="input" type="number" v-model.number="form.aup_top_k" placeholder="留空默认" aria-label="AUP top_k" /></div>
            <div class="field" data-aup="batch-mode"><label>批量模式 aup_batch_mode</label>
              <select class="select" v-model="form.aup_batch_mode" aria-label="AUP 批量模式">
                <option value="independent">independent（默认：每个目标源码一条独立请求，共享一次 GPU 启动/模型加载）</option>
                <option value="merged">merged（所有目标合并为一条请求，兼容旧行为）</option>
              </select>
              <span class="field-hint">独立请求按目标文件拆分提示词、上下文与结果映射；同一任务只启动一次 GPU、只加载一次模型；最多 {{ 50 }} 条。已选目标 {{ resolvedScope?.files.length ?? '待核对' }} 个。</span></div>
            <div class="field"><label>缓存策略 cache_strategy</label>
              <select class="select" v-model="form.aup_cache_strategy" aria-label="AUP 缓存策略">
                <option value="reuse">reuse（默认：复用同模型/同生成配置的历史成功结果，仅未命中请求触发推理）</option>
                <option value="no_reuse">no_reuse（不复用历史结果，全部请求重新推理）</option>
              </select>
              <span class="field-hint">仅在同一历史任务使用相同模型与生成配置时复用；no_reuse 会重新推理全部请求，可能增加耗时与费用。</span></div>
            <div class="field"><label>任务超时 task_timeout_seconds（可选）</label>
              <input class="input" type="number" v-model.number="form.aup_task_timeout_seconds" placeholder="默认 runtime×60+180 秒" aria-label="AUP 任务超时" />
              <span class="field-hint">须介于运行时间秒数与 +900 秒之间；留空使用默认。</span></div>
            <div class="field"><label>关机预留 reserve_shutdown_seconds</label>
              <input class="input" type="number" min="1" max="300" v-model.number="form.aup_reserve_shutdown_seconds" aria-label="AUP 关机预留秒数" />
              <span class="field-hint">默认 45 秒；确保推理结束前预留安全关机时间。</span></div>
              </div>
            </details>
            </template>
          </template>
        </div>
        <div v-if="form.model_mode !== 'aup'" class="token-params-box" style="margin-top:14px" data-testid="visible-token-params">
          <div class="muted small" style="margin-bottom:8px"><strong>Token 预算与常用参数</strong>（测试前可直接核对模型总上下文，填写参数时实时提示防截断）</div>
          <div class="form-grid">
            <div class="field"><label>max_tokens（最大输出 Token）</label><input class="input" type="number" v-model.number="form.max_tokens" />
              <span class="field-hint">含思考与代码回复；请给输入留出空间，建议 1024–4096（思考模型建议 ≥4096 或关闭思考）。</span></div>
            <div class="field"><label>context_window（总上下文 Token，可留空）</label>
              <input id="run-context-window" class="input" type="number" v-model.number="form.context_window"
                @input="requestLimits?.forgetWindowSource()" placeholder="点击下方读取，或按模型资料手填" />
              <span class="field-hint">{{ form.model_mode === 'local' ? '留空由本机服务决定实际窗口，填值或读取后立即开启预算校验。' : '留空时按已知的模型上限核算。手填后立即开启防截断校验。' }}</span></div>
            <div class="field"><label>temperature（采样温度，0–2）</label><TemperatureInput v-model="form.temperature" aria-label="采样温度 temperature" />
              <span class="field-hint">默认 0；小模型基线推荐 0.0–0.2。外部 API 不支持时不会静默删除。</span></div>
            <div class="field">
              <label class="checkbox-row" style="margin-top:24px"><input type="checkbox" v-model="form.disable_thinking" :disabled="!!form.api_mapping" />请求关闭思考（防思考链占满输出）</label>
              <span class="field-hint">可为测试代码保留输出预算。仅在接口支持 {{ form.model_mode === 'local' && form.local_protocol === 'ollama' ? 'think=false' : 'thinking.type=disabled' }} 时勾选。</span>
            </div>
            <ModelLimits ref="requestLimits" :chars="form.max_prompt_chars" :preview="promptPreview" :mode="form.model_mode" :model="form.model" :output="form.max_tokens"
              :saved-profile="savedProfile"
              :protocol="form.api_mapping ? 'mapped-json' : form.api_protocol || 'chat-completions'"
              :env-name="form.api_key_env" :auth="form.api_auth" :temporary-key="form.api_key"
              @consumed="form.api_key = ''" @choose-model="form.model = $event" context-id="run-context-window"
              :disable-thinking="form.disable_thinking" :temperature="form.temperature"
              :endpoint="form.model_mode === 'local' ? form.local_endpoint : form.api_endpoint"
              v-model:window-size="form.context_window" @apply-output="v => { form.max_tokens = v }" />
          </div>
        </div>
        <details class="advanced" v-if="form.model_mode !== 'aup'">
          <summary>更多高级参数（字符上限 / 超时 / 重试 / 流式 / 依赖深度）</summary>
          <div class="form-grid" style="margin-top:12px">
            <div class="field"><label for="limit-prompt-chars">提示词字符上限（max_prompt_chars）</label><input id="limit-prompt-chars" class="input" type="number" v-model.number="form.max_prompt_chars" />
              <span class="field-hint">单独限制字符数。超限会提示调整，不会截断提示词。</span></div>
            <div class="field"><label for="limit-api-timeout">请求超时（秒，api_timeout）</label><input id="limit-api-timeout" class="input" type="number" v-model.number="form.api_timeout" />
              <span class="field-hint">默认 900；超时属于结果不确定错误，默认不自动重发。</span></div>
            <div class="field"><label for="limit-model-retries">最多重试次数（model_retries）</label><input id="limit-model-retries" class="input" type="number" v-model.number="form.model_retries" :disabled="form.model_mode === 'local'" />
              <span v-if="form.model_mode === 'local'" class="field-hint">本机推理失败后不自动重发。</span>
              <span v-else class="field-hint">默认 2；只对明确可重试错误（429/5xx/连接失败）退避重试。</span></div>
            <div v-if="form.model_mode === 'api'" class="field">
              <label class="checkbox-row"><input type="checkbox" v-model="form.retry_invalid_reply" data-testid="retry-invalid-reply" /><span>允许模型额外修正一次回复格式</span></label>
              <span class="field-hint">默认关闭。开启后遇到格式错误，可将原回复和任务再次发送给模型并产生费用。此请求独立于网络重试次数。</span>
            </div>
            <div v-if="form.model_mode !== 'local'" class="field"><label>不确定故障自动重试（超时/断连/流中断，默认关闭）</label>
              <span class="field-hint">默认关闭；开启后可能产生重复计费，请谨慎。</span>
              <label class="checkbox-row"><input type="checkbox" v-model="form.retry_ambiguous" /><span>允许自动重发（可能重复计费，谨慎）</span></label>
            </div>
            <div class="field"><label>流式响应</label>
              <span class="field-hint">{{ streamRestriction || '如需一次性接收完整回复，请取消勾选。' }}</span>
              <label class="checkbox-row"><input type="checkbox" v-model="form.stream" :disabled="!!streamRestriction" /><span>启用 SSE 流式输出</span></label>
            </div>
          </div>
        </details>
        </div>
      </div>

      <div class="card exp-section" tabindex="-1" ref="specArea" data-jump="spec">
        <div class="card-header"><h3 class="card-title">需求与执行配置</h3></div>
        <div class="form-grid">
          <div class="field" style="grid-column: span 2">
            <label for="run-requirements">需求正文</label>
            <textarea id="run-requirements" class="textarea" v-model="form.requirements" placeholder="描述被测行为、边界与预期结果…"></textarea>
          </div>
          <div class="field">
            <label for="run-requirements-mode">需求模式</label>
            <select id="run-requirements-mode" class="select" v-model="form.requirements_mode">
              <option value="spec">需求规格（spec）</option>
              <option value="exploratory">探索式（exploratory，无独立需求）</option>
            </select>
          </div>
          <div class="field">
            <label for="run-guidance">额外指导</label>
            <input id="run-guidance" class="input" v-model="form.guidance" placeholder="可选，可在实践 3 中调整" />
          </div>
        </div>
        <details class="advanced">
          <summary>实验标签与缺陷注入</summary>
          <div class="form-grid" style="margin-top:12px">
          <div class="field">
            <label for="run-variant">配置组标签 variant</label>
            <input id="run-variant" class="input" v-model="form.variant" placeholder="P1-Base" />
          </div>
          <div class="field">
            <label for="run-design-id">design_id</label>
            <input id="run-design-id" class="input" v-model="form.design_id" placeholder="默认同 variant" />
          </div>
          <div class="field">
            <label for="run-design-role">设计角色 design_role</label>
            <select id="run-design-role" class="select" v-model="form.design_role">
              <option value="baseline">baseline（原始基线）</option>
              <option value="comparison">comparison（对比实验）</option>
            </select>
          </div>
          <div class="field"><label for="run-defect-limit">defect_limit（缺陷注入条数，0 关闭）</label><input id="run-defect-limit" class="input" type="number" v-model.number="form.defect_limit" /></div>
          <div class="field"><label for="run-defect-seed">defect_seed（缺陷注入种子）</label><input id="run-defect-seed" class="input" type="number" v-model.number="form.defect_seed" /></div>
        </div>
        </details>
        <details class="advanced">
          <summary>高级执行设置（框架 / 测试目录 / 命令 / 超时；留空自动识别）</summary>
          <div class="inline-row" style="margin-top:8px">
            <span class="pill" :class="hasManualDetectionOverride ? 'pill-warning' : 'pill-success'">
              {{ hasManualDetectionOverride ? '已手动配置框架或测试目录' : '框架与测试目录自动识别' }}
            </span>
            <span v-if="manualCommandCount" class="pill pill-warning">已手动配置 {{ manualCommandCount }} 项命令</span>
            <span v-if="scanResult" class="muted small">
              自动识别：框架 {{ scanResult.framework || '未知' }} · 测试目录 {{ (scanResult.test_dirs || []).join(', ') || '默认' }}
            </span>
            <button v-if="hasManualDetectionOverride" class="btn btn-sm" type="button" @click="resetAutoDetection">恢复自动识别</button>
          </div>
          <div class="form-grid" style="margin-top:12px">
            <div class="field"><label for="run-framework">framework</label><input id="run-framework" class="input" v-model="form.framework" :placeholder="'留空使用自动识别：' + (scanResult?.framework || '未扫描')" />
              <span class="field-hint">留空 → 使用上方自动检测框架；填写 → 作为人工覆盖显式记录。</span></div>
            <div class="field"><label for="run-test-dir">test_dir（多个用逗号分隔）</label><input id="run-test-dir" class="input" v-model="form.test_dir" :placeholder="'留空使用自动识别：' + ((scanResult?.test_dirs || []).join(',') || 'tests')" />
              <span class="field-hint">留空 → 使用自动检测测试目录；填写 → 人工覆盖。</span></div>
            <div class="field"><label for="run-test-command-text">test_command（JSON 数组，留空自动）</label><textarea id="run-test-command-text" class="textarea mono" v-model="form.test_command_text" placeholder='例如 [["python","-m","pytest","-q"]]'></textarea></div>
            <div class="field"><label for="run-baseline-command-text">baseline_command（JSON 数组，留空跳过）</label><textarea id="run-baseline-command-text" class="textarea mono" v-model="form.baseline_command_text" placeholder="[]"></textarea></div>
            <div class="field"><label for="run-coverage-command-text">coverage_command（JSON 数组，留空自动/跳过）</label><textarea id="run-coverage-command-text" class="textarea mono" v-model="form.coverage_command_text" placeholder="[]"></textarea></div>
            <div class="field"><label for="run-mutation-command-text">mutation_command（JSON 数组，留空自动/跳过）</label><textarea id="run-mutation-command-text" class="textarea mono" v-model="form.mutation_command_text" placeholder="[]"></textarea></div>
            <div class="field"><label for="run-timeout-seconds">timeout_seconds（测试/基线超时）</label><input id="run-timeout-seconds" class="input" type="number" v-model.number="form.timeout_seconds" />
              <span class="field-hint">默认 300 秒；超时会终止子进程树并标记超时。</span></div>
            <div class="field"><label for="run-coverage-timeout-seconds">coverage_timeout_seconds</label><input id="run-coverage-timeout-seconds" class="input" type="number" v-model.number="form.coverage_timeout_seconds" />
              <span class="field-hint">默认 900 秒。</span></div>
            <div class="field"><label for="run-mutation-timeout-seconds">mutation_timeout_seconds</label><input id="run-mutation-timeout-seconds" class="input" type="number" v-model.number="form.mutation_timeout_seconds" />
              <span class="field-hint">默认 1800 秒。</span></div>
            <div class="field"><label for="run-mutmut-workers">mutmut_workers（Python 可选）</label><input id="run-mutmut-workers" class="input" type="number" v-model.number="form.mutmut_workers" placeholder="留空默认" />
              <span class="field-hint">留空使用工具默认并发度。</span></div>
          </div>
        </details>
      </div>
    </template>

    <!-- ================= 预检与提交 ================= -->
    <div class="card exp-section" tabindex="-1" ref="submitArea" data-jump="submit">
      <div class="card-header">
        <h3 class="card-title">{{ mode === 'p1' ? '预检、提示词预览与提交' : '预检与提交' }}</h3>
        <button class="btn btn-sm" type="button" style="flex-shrink:0" @click="showEnvironment=true"><UiIcon name="pulse" />环境监测</button>
      </div>
      <div class="btn-row">
        <button class="btn" :disabled="preflighting || picking || scanning || (mode === 'p1' && legacyCloudRun && (aupTaskModelsLoading || !aupSelectedModel?.task_ready || !!aupOutputError || !Number.isSafeInteger(form.aup_max_credits) || form.aup_max_credits < 1)) || !!modelIssue" data-testid="preflight-btn" @click="runPreflight">{{ preflighting ? '预检中…' : (legacyCloudRun ? 'AUP 只读预检与费用确认' : '预检配置') }}</button>
        <button v-if="mode === 'p1'" class="btn" :disabled="previewing || picking || scanning || !!tempError || !!depthIssue || !!aupProfileBlock" @click="runPromptPreview">{{ previewing ? '生成中…' : '生成提示词预览' }}</button>
        <span class="muted small">提交前只做离线校验，不创建实验目录、不调用模型</span>
      </div>
      <div v-if="preflight && !legacyCloudRun" ref="preflightResult" class="alert text-break" :class="preflight.ok ? 'alert-success' : 'alert-danger'" style="margin-top:12px" data-testid="preflight-result" :role="preflight.ok ? 'status' : 'alert'">
        <strong>{{ preflight.ok ? '预检通过' : '预检发现问题' }}</strong>
        <ul v-if="(preflight.errors || []).length" class="plain-list">
          <li v-for="(e, i) in preflight.errors" :key="i">{{ e }}</li>
        </ul>
        <ul v-if="(preflight.warnings || []).length" class="plain-list warn-list">
          <li v-for="(w, i) in preflight.warnings" :key="i">{{ w }}<span v-if="String(w).startsWith('缺少本地工具') && String(w).includes('mutmut')">。本次无法取得 Python 变异得分。</span></li>
        </ul>
        <div v-if="preflight.info" class="preflight-info">
          <span v-if="preflight.info.framework || scanResult?.framework" class="pill">框架 {{ preflight.info.framework || scanResult?.framework }}</span>
          <span v-if="preflight.info.model || (mode === 'p1' && stepModel)" class="pill">模型 {{ preflight.info.model || stepModel }}<template v-if="!attendedCloudRun && preflight.info.model_mode">（{{ preflight.info.model_mode }}）</template></span>
          <span v-if="attendedCloudRun" class="pill">AUP 当前会话</span>
          <span v-else-if="savedProfile && !form.api_key || preflight.info.auth_source" class="pill">{{ savedProfile && !form.api_key ? '浏览器已保存密钥' : preflight.info.auth_source || '' }}</span>
          <span v-if="preflight.info.prompt_chars" class="pill">提示词 {{ preflight.info.prompt_chars }} 字符 ≈ {{ preflight.info.budget?.estimated_tokens }} tokens</span>
          <span v-if="preflight.info.budget" class="pill" :class="preflight.info.budget.ok ? 'pill-success' : 'pill-danger'">
            预算 {{ preflight.info.budget.ok ? '通过' : '超限' }}（不静默截断）
          </span>
        </div>
        <div v-if="preflight.info?.inheritance" class="small" style="margin-top:8px">
          {{ describeChanges(preflight.info.inheritance.audit, p3Preview?.diff) }}
          <span v-if="(preflight.info.inheritance.audit?.changed_run_control_labels || []).length">
            · 运行设置也有变化 {{ describeControls(preflight.info.inheritance.audit) }}
          </span>
          <span v-for="(w, i) in preflight.info.inheritance.audit?.warnings || []" :key="i"> · {{ w }}</span>
        </div>
      </div>
      <div class="btn-row" style="margin-top:12px">
        <span v-if="!legacyCloudRun && (mode === 'p3' || ['api', 'local', 'aup'].includes(form.model_mode))" class="field-hint" style="flex-basis:100%">提交即确认本次实验推理。所选源码将发往模型服务，本机或云端服务可能加载模型或计费。请先核对目标和收费规则。</span>
        <label v-if="env.generation_drafts && !legacyCloudRun" class="checkbox-row" style="flex-basis:100%">
          <input type="checkbox" data-testid="draft-only" v-model="draftOnly" />
          仅生成测试草稿，核验代码后再执行
          <span v-if="attendedCloudRun" class="field-hint">生成会使用当前 GPU。审阅时服务器仍可能计费。</span>
        </label>
        <label v-if="!cloudRun && !draftOnly" class="repair-choice">
          执行后额外调用模型修复
          <select v-model.number="form.repair_rounds" class="select" aria-label="模型修复轮数">
            <option :value="0">关闭</option>
            <option v-for="n in 3" :key="n" :value="n">最多 {{n}} 轮</option>
          </select>
          <small v-if="form.repair_rounds" class="warn">会再发送测试和诊断信息，可能额外计费。修复记录与原始结果分开。</small>
        </label>
        <div v-if="workspaceIssue" role="alert" class="alert alert-warning">{{ workspaceIssue }}</div>
        <button class="btn btn-primary" :disabled="submitting || preflighting || picking || scanning || !!workspaceIssue || !!modelIssue || (legacyCloudRun && !aupCanSubmit)" data-testid="submit-btn" @click="submit">{{ submitting ? '提交中…' : submitLabel }}</button>
      </div>
      <el-dialog v-model="showEnvironment" title="环境监测" width="min(920px, 94vw)" append-to-body destroy-on-close>
        <EnvironmentHealth v-if="showEnvironment" compact />
      </el-dialog>
      <div v-if="modelIssue" class="alert alert-warning small" style="margin-top:10px" data-testid="model-issue">{{ modelIssue }}</div>
      <div v-if="aupOutputError" class="alert alert-danger small" style="margin-top:10px">{{ aupOutputError }}</div>
      <div v-if="budgetHints.length || conflictHints.length" class="alert alert-warning" style="margin-top:10px">
        <strong>提交前提示：</strong>
        <ul class="plain-list">
          <li v-for="(h, i) in [...conflictHints, ...budgetHints]" :key="i">{{ h }}</li>
        </ul>
      </div>
      <div v-if="submitErrors.length" class="alert alert-danger" style="margin-top:12px">
        <strong>无法提交：</strong>
        <ul class="plain-list"><li v-for="(e, i) in submitErrors" :key="i">{{ e }}</li></ul>
      </div>
      <div v-if="legacyCloudRun && aupPreflight" class="alert" :class="aupPreflight.ok ? 'alert-success' : 'alert-danger'" style="margin-top:12px" data-aup="preflight-result" data-testid="preflight-result" role="status">
        <strong>{{ aupPreflight.ok ? 'AUP 只读预检通过（尚未启动 GPU）' : 'AUP 预检未通过' }}</strong>
        <ul v-if="(aupPreflight.errors || []).length" class="plain-list">
          <li v-for="(e, i) in aupPreflight.errors" :key="i">{{ e }}</li>
        </ul>
        <ul v-if="(aupPreflight.warnings || []).length" class="plain-list warn-list">
          <li v-for="(w, i) in aupPreflight.warnings" :key="i">{{ w }}</li>
        </ul>
        <CloudBudgetSummary :report="aupPreflight" />
        <template v-if="aupPreflight.ok">
          <div>本次模型 <strong>{{ aupPreflight.validation?.model || p3Preview?.baseline?.model || form.aup_model_name }}</strong></div>
          <div class="kv-grid" style="margin-top:8px">
            <div class="kv-item"><span class="muted">预计费用（只读预检）</span><strong>{{ costText(aupPreflight.estimated_cost) }}</strong></div>
            <div class="kv-item"><span class="muted">预算占用（本地账本上限）</span><strong>单任务积分上限 {{ aupPreflight.max_credits }}</strong></div>
            <div class="kv-item"><span class="muted">余额变化（任务前后观测）</span><strong>{{ aupPreflight.display?.balance_change?.value || '未获取' }}</strong></div>
            <div class="kv-item"><span class="muted">已核实结算（账单/人工）</span><strong>{{ aupPreflight.display?.verified_settlement?.value || '未核实' }}</strong></div>
            <div class="kv-item" data-aup="request-plan"><span class="muted">批量模式 / 请求数量</span><strong>{{ aupPreflight.batch_mode === 'merged' ? '合并单请求' : '按目标独立请求' }} · {{ aupPreflight.request_count ?? '未获取' }} 条（共享一次 GPU 启动/模型加载）</strong></div>
            <div class="kv-item" v-if="aupPreflight.capacity"><span class="muted">容量估算（输出耗时 / 可用推理窗口）</span><strong>{{ aupPreflight.capacity.total_estimated_seconds }} 秒 / {{ aupPreflight.capacity.usable_inference_seconds }} 秒 · {{ aupPreflight.capacity.fits_estimate ? '估算可容纳' : '可能不足' }}</strong></div>
            <div class="kv-item"><span class="muted">运行时间 / GPU</span><strong>{{ aupPreflight.runtime_minutes }} 分钟 · {{ aupPreflight.gpu?.expected_name || aupPreflight.gpu?.selection || '未获取' }}{{ aupPreflight.gpu?.available === true ? '（可用）' : (aupPreflight.gpu?.available === false ? '（不可用）' : '') }}</strong></div>
            <div class="kv-item"><span class="muted">连接 / 账户（只读）</span><strong>{{ aupPreflight.connected ? '已连接' : '未连接' }} · {{ aupPreflight.balance ?? '未获取' }}</strong></div>
          </div>
          <div v-if="aupPreflight.capacity && aupPreflight.capacity.fits_estimate === false" class="alert alert-warning small" style="margin-top:6px" data-aup="capacity-warning">{{ aupPreflight.capacity.warning }}</div>
          <div v-if="(aupPreflight.targets || []).length" class="small" style="margin-top:6px" data-aup="request-targets">目标源码：{{ aupPreflight.targets.join('、') }}</div>
          <div v-if="(aupPreflight.request_plan || []).length" class="small" style="margin-top:6px" data-aup="allowed-output-paths">
            平台允许输出路径（平台确定，模型不得自行决定最终落盘路径）：
            <span v-for="r in aupPreflight.request_plan" :key="r.request_id" class="mono" style="margin-right:8px">{{ r.target }} → {{ r.allowed_output_path || '未获取' }}</span>
          </div>
          <div class="small" style="margin-top:6px">一次性确认令牌绑定当前配置，将于 {{ aupPreflight.confirm_expires_at }} 过期；任何配置修改都需重新预检确认。</div>
          <div v-if="aupPreflight.mock" class="small" style="margin-top:4px"><strong>本地 Mock 模拟：</strong>预计费用与余额为模拟数据，不代表真实云端验证。</div>
          <div v-else-if="aupStatus?.offline_substitute" class="small" style="margin-top:4px" data-aup="preflight-offline-note"><strong>离线替代云端执行环境：</strong>预计费用与余额为离线替代只读数据（不产生真实积分消耗），结果不代表真实云端/GPU 验证。</div>
          <div v-else-if="aupStatus?.mode === 'live'" class="small" style="margin-top:4px" data-aup="preflight-live-note"><strong>真实云端 live：</strong>预计费用为只读估算，实际费用以 AUP 结算为准；确认后才会启动受控云端实例。</div>
          <label class="checkbox-row" style="margin-top:8px" data-aup="confirm-row">
            <input type="checkbox" v-model="aupConfirmed" data-aup="confirm-checkbox" />
            <span><strong>我已确认预计费用与云端启动风险</strong>，同意后端使用一次性确认令牌启动 AUP 云端 GPU 执行单轮批量推理（{{ aupPreflight.batch_mode === 'merged' ? '合并 1 条请求' : `按目标独立请求 ${aupPreflight.request_count ?? '多'} 条` }}，预计费用 {{ costText(aupPreflight.estimated_cost) }}，积分上限 {{ aupPreflight.max_credits }}，运行时间 {{ aupPreflight.runtime_minutes }} 分钟，自动关机开启、不自动重启）。</span>
          </label>
          <div v-if="!aupConfirmed" class="small muted" style="margin-top:4px">勾选确认后提交按钮才可用；后端仍会校验令牌、并发、预算与账户状态。</div>
        </template>
      </div>
      <details v-if="promptPreview" class="advanced" style="margin-top:12px" open>
        <summary>提示词预览<template v-if="promptPreview.request_count > 1">（共 {{ promptPreview.request_count }} 条，仅展示首条正文）</template> · {{ promptPreview.chars }} 字符 · {{ previewCountLabel }} {{ promptPreview.estimated_tokens ?? '未知' }} Token
          <span v-if="!promptPreview.budget?.ok" class="pill pill-danger">超出预算：{{ (promptPreview.budget?.violations || []).join('；') }}</span>
        </summary>
        <CloudBudgetSummary v-if="legacyCloudRun && !aupPreflight" :report="promptPreview" />
        <div class="muted small" style="margin:8px 0">已附带上下文文件：{{ (promptPreview.selected_context || []).join('、') || '无' }}</div>
        <pre class="code-viewer">{{ promptPreview.prompt }}</pre>
      </details>
    </div>
  </div>
</template>

<script setup>
import { baselineValue, displayValue } from '../utils/roundReview.js'
import ExperimentFields from './ExperimentFields.vue'
import { groupName, groupNames, pickerLabel, runLabel, runNumber, useGroupContext } from '../utils/experimentLabels'
import UiIcon from './UiIcon.vue'
import EnvironmentHealth from './EnvironmentHealth.vue'
import { computed, inject, nextTick, onBeforeUnmount, onDeactivated, reactive, ref, watch } from 'vue'
import { onPageActive } from '../utils/onPageActive'
import LocalInference from './LocalInference.vue'
import LocalCatalog from './LocalCatalog.vue'
import { api } from '../api'
import { workspaceAccessIssue } from '../utils/workspace'
import CloudBudgetSummary from './CloudBudgetSummary.vue'
import ModelConnection from './ModelConnection.vue'
import ModelLimits from './ModelLimits.vue'
import TemperatureInput from './TemperatureInput.vue'
import {generationChanges,temperatureIssue} from '../utils/generation'
import {aupProfileKey,aupGeneration,aupProfileOptions,isAupProfileId,profileForSession,readAupProfiles,baselineAupProfiles,aupParameterDiff,inheritedSessionIssue} from '../utils/aupProfiles'
import { cloudTimeKey } from '../useCloudTime'
import ApiCredentials from './ApiCredentials.vue'
import ModelEnvInput from './ModelEnvInput.vue'
import ProjectScope from './ProjectScope.vue'
import ContextDepth from './ContextDepth.vue'
import ProjectFolderButton from './ProjectFolderButton.vue'
import {chosen,choose} from '../selection'
import { allPresetProfiles, localEndpointHint, parseHeadersText, formatHeadersText, streamDisabledReason } from '../utils/modelProfiles'
import { matchingKey, useSavedKey } from '../utils/browserKeys'

const props = defineProps({
  practice: { type: String, required: true, validator: value => ['p1', 'p3'].includes(value) },
  initial: { type: Object, default: null },
  runsDir: { type: String, default: '' },
  env: { type: Object, default: () => ({}) },
  experiments: { type: Array, default: () => [] },
})
const emit = defineEmits(['job-started', 'toast', 'navigate', 'draft'])

// Each practice has its own in-memory form for the current workspace.
const mode = computed(() => props.practice)
const initial = props.initial
const preferredGroup = useGroupContext()
const groupOptions = computed(() => groupNames(props.experiments))
const identity = ref({ title: '', group: preferredGroup.value ?? '' })
const projectArea=ref(null), modelArea=ref(null), specArea=ref(null), submitArea=ref(null)
function jump(key) {
  const area={project:projectArea,model:modelArea,spec:specArea,submit:submitArea}[key]?.value
  area?.focus({preventScroll:true})
  area?.scrollIntoView({block:'start'})
}
const identityFields = ref(null)
watch(identity, value => {
  if (mode.value === 'p1') {
    preferredGroup.value = value.group.trim()
    emit('draft', true)
  }
}, {deep:true})

const form = reactive({
  project_dir: initial?.directory ?? '', requirements: '', requirements_mode: 'spec', variant: 'P1-Base', design_id: '',
  design_role: 'baseline', model_mode: 'api', local_protocol: 'chat-completions', api_protocol: '', model: '', model_tag: '', api_endpoint: '', api_mapping: null, api_headers_text: '', api_auth: 'bearer',
  priceCurrency: '', priceIn: '', priceOut: '', costLimit: '',
  local_endpoint: '', api_key_env: '', api_key: '',
  temperature: 0, context_depth: 1, max_tokens: 4096, max_prompt_chars: 60000, api_timeout: 900,
  context_window: null, disable_thinking: false, model_retries: 2, retry_ambiguous: false, retry_invalid_reply: false, stream: true, repair_rounds: 0,
  focus_files: [], target_selection: null, context_budget_tokens: 6000, include_dependencies: false, guidance: '', defect_limit: 0, defect_seed: 0,
  framework: '', test_dir: '', test_command_text: '', baseline_command_text: '',
  coverage_command_text: '', mutation_command_text: '',
  timeout_seconds: 300, coverage_timeout_seconds: 900, mutation_timeout_seconds: 1800, mutmut_workers: null,
  // AUP 云端 GPU（默认值均为已验证/推荐安全基线）
  aup_gpu_selection: 'r9700', aup_gpu_count: 1,
  aup_model_name: '', aup_model_revision: '', aup_dtype: '', aup_max_new_tokens: 2048,
  aup_do_sample: false, aup_temperature: 0.7, aup_top_p: 0.8, aup_top_k: null,
  aup_runtime_minutes: 20, aup_max_credits: '', aup_batch_mode: 'independent', aup_cache_strategy: 'reuse',
  aup_allow_model_download: false, aup_auto_shutdown: true, aup_auto_restart: false,
  aup_task_timeout_seconds: null, aup_reserve_shutdown_seconds: 45,
  aup_model_id: '', aup_model_source: 'cloud_model_registry', aup_model_key: '',
  aup_thinking_mode: 'off',
  ...initial?.manualModel,
})
const requirementsState = computed(() => {
  if (form.requirements_mode === 'exploratory') return '探索式'
  return form.requirements.trim() ? '已填写' : ''
})
const presetId = ref('')
const picked=ref(''),tune=ref(false)
const aupProfiles=ref(readAupProfiles())
const scopeKey = ref(0)
const scopeKind = ref('files')
const repoUrl = ref('')
const repoRevision = ref('')
const repoConsent = ref(false)
const imported = ref(initial?.imported ?? null)
async function importPublic() {
  if (!repoConsent.value || projectBusy.value || !repoUrl.value) return
  repoConsent.value = false
  scanning.value = true
  try {
    imported.value = await api.importPublicProject({ url: repoUrl.value, revision: repoRevision.value, confirm_public: true })
    form.project_dir = imported.value.project_dir
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
    return
  } finally { scanning.value = false }
  await scanProject(form.project_dir)
}
const scanning = ref(false)
const scanResult = ref(initial?.scan ?? null)
const workspaceIssue = computed(() => {
  const issue = workspaceAccessIssue(props.env, props.runsDir)
  if (issue || mode.value !== 'p1' || props.env.server_mode) return issue
  const space = props.env.preset_runs_dirs.find(s => s.path === props.runsDir)
  if (space.managed === false) return '旧空间的项目归属无法核实，请在侧栏新建空间。'
  if (space.project_key && scanResult.value?.project_key && space.project_key !== scanResult.value.project_key) {
    return '当前空间已绑定其他项目。请在侧栏为「' + scanResult.value.project_name + '」新建空间，或切换到该项目已有的空间。'
  }
  return ''
})
const fileSearch = ref('')

const preflighting = ref(false)
const previewing = ref(false)
const submitting = ref(false)
const picking = ref(false)
const projectBusy = computed(() => picking.value || scanning.value || preflighting.value || previewing.value || submitting.value)
const preflight = ref(null)
const preflightResult = ref(null)
const promptPreview = ref(null)
const submitErrors = ref([])
const aupStatus = ref(null)
const attendedSession = ref(null)
const attendedReady = computed(() => Boolean(attendedSession.value?.ready))
const aupChoices = computed(()=>aupProfileOptions(aupProfiles.value,attendedSession.value))
const selectedAup = computed(()=>aupProfiles.value.find(p=>p.id===picked.value))
const detachedAup=ref(initial?.detachedAup ?? '')
const aupProfileBlock = computed(()=>{
  if (mode.value!=='p1')return ''
  if (!picked.value && form.model_mode==='aup')return detachedAup.value
  if (!isAupProfileId(picked.value)) return ''
  if (!selectedAup.value) return '此 AUP 档案已移除，请重新选择模型。'
  if (!aupChoices.value.some(p=>p.id===picked.value && p.ready))
    return '已选用这组参数。请在「模型管理 → AUP 云端」加载与档案一致的模型、版本和精度后再提交。'
  return ''
})
let sessionRead=0
async function refreshAttendedSession() {
  const id=++sessionRead
  let current
  try { current=await api.aupAttendedSession() } catch { current=null }
  if(id!==sessionRead || disposed || pausedSelection)return
  attendedSession.value=current
}
function fmtGiB(n) {
  return typeof n === 'number' && Number.isFinite(n) ? (n / (1024 ** 3)).toFixed(2) + ' GiB' : '—'
}
const aupProbing = ref(false)
const aupPreflight = ref(null)
const aupConfirmed = ref(false)
const aupTaskModels = ref({ items: [], unavailable_models: [], warnings: [] })
const aupTaskModelsLoading = ref(false)
const aupSelectedKey = ref(initial?.registryKey ?? '')
// Local registration is visible even while AUP is off. Only the task API may grant readiness.
const cloudProfiles = ref([])
const profileError = ref('')
function cloudLabel(m) {
  const state = !m.enabled ? '已停用' : (m.task_ready ? '已验证' : (m.reason || m.task_not_ready_reason || '待核对'))
  return [m.display_name || m.repository_id, 'AUP 云端', state, (m.resolved_revision || '').slice(0, 8)].join(' · ')
}
function cloudNextStep(m) {
  if (aupTaskModels.value.mode === 'disabled') return '请在模型管理中启用云端，然后刷新可选模型。'
  if (!m.enabled) return '请先在模型管理中启用此模型。'
  if (m.cache_state !== 'CACHED') return '请前往模型管理，先核对缓存，再完成加载验证。下载与验证需单独确认费用。'
  if (m.verification_state !== 'VERIFIED') return '请前往模型管理完成加载验证，费用需单独确认。'
  return '请在模型管理中核对兼容性和当前环境。'
}
const aupTaskModelOptions = computed(() => cloudProfiles.value.map(profile => {
  const ready = aupTaskModels.value.items.find(m => m.key === profile.key && m.resolved_revision === profile.resolved_revision
    && m.selected_dtype === profile.selected_dtype && m.max_new_tokens === profile.max_new_tokens
    && m.recommended_context_length === profile.recommended_context_length)
  const pending = aupTaskModels.value.unavailable_models?.find(m => m.model_id === profile.model_id)
  const reason = aupTaskModels.value.mode === 'disabled' ? '云端未启用' : pending?.reason || profile.task_not_ready_reason
  const model = ready ? { ...profile, ...ready } : { ...profile, task_ready: false, reason }
  return { ...model, label: cloudLabel(model) }
}))
const aupSelectedModel = computed(() => aupTaskModelOptions.value.find(m => m.key === aupSelectedKey.value))
const requestLimits = ref(null)
const modelIssue = computed(() => {
  if (aupProfileBlock.value) return aupProfileBlock.value
  if (tempError.value) return tempError.value
  if (depthIssue.value) return depthIssue.value
  if (mode.value === 'p3' && attendedCloudRun.value && p3Original.value) {
    return inheritedSessionIssue({...p3Source.value, ...p3Original.value.resolved}, attendedSession.value)
  }
  if (mode.value !== 'p1') return ''
  if (targetPending.value) return '请先确认档案的接收目标或选择其他模型。'
  if (legacyCloudRun.value) return ''
  if (form.model_mode === 'aup' && attendedReady.value) {
    return requestLimits.value?.busy ? '正在核对所选模型参数…' : (requestLimits.value?.issue || '')
  }
  return policyIssue.value || (requestLimits.value?.busy ? '正在核对所选模型参数…' : requestLimits.value?.issue)
})
const registeredWindow = computed(() => {
  const m = aupSelectedModel.value
  return m ? Math.min(m.context_limit || Infinity, m.recommended_context_length + aupOutputCap.value) : 0
})
const aupOutputCap = computed(() => {
  const m = aupSelectedModel.value
  return m ? Math.min(m.output_cap ?? m.max_new_tokens, m.output_limit ?? Infinity, m.max_new_tokens) : 0
})
const manualOutput = ref(false)
// Resolve files, symbols, directories and modules with the same server rules as preflight.
const scopeQuery = computed(() => {
  if (mode.value !== 'p1' || form.model_mode !== 'aup' || !form.project_dir.trim()) return null
  if (scopeKind.value === 'files' ? !form.focus_files.length : !form.target_selection) return null
  return {
    project_dir: form.project_dir.trim(),
    focus_files: [...form.focus_files],
    target_selection: form.target_selection ? { ...form.target_selection } : null,
    aup_batch_mode: form.aup_batch_mode,
  }
})
const resolvedScope = ref(null)
const scopeError = ref('')
watch(scopeQuery, async query => {
  resolvedScope.value = null
  scopeError.value = ''
  if (!query) return
  try {
    const result = await api.resolveRequests(query)
    if (query !== scopeQuery.value) return
    if (!result?.ok || !Array.isArray(result.files) || !Number.isSafeInteger(result.request_count) || result.request_count < 1)
      throw new Error('未能确定请求数量，请重新选择目标。')
    resolvedScope.value = result
  } catch (e) {
    if (query === scopeQuery.value) scopeError.value = e.message
  }
})
const timeBudget = computed(() => {
  const table = aupTaskModels.value
  const rate = table.generation_tps_floor
  const reserve = table.reserve_download_seconds
  const startup = aupSelectedModel.value?.startup_reserve_seconds ?? table.startup_reserve_seconds
  const minutes = form.aup_runtime_minutes
  const stop = form.aup_reserve_shutdown_seconds
  if (!(rate > 0) || ![startup, reserve, stop, minutes].every(Number.isSafeInteger)) return null
  const count = resolvedScope.value?.request_count
  if (!count) return null
  const other = reserve + stop
  const seconds = Math.max(0, minutes * 60 - other - startup)
  return { count, startup, other, rate, tokens: Math.floor(seconds * rate / count) }
})
const previewCountLabel = computed(() => {
  const preview = promptPreview.value
  const row = preview?.context_capacity?.requests?.[preview.request_id]
  if (!row) return '估算输入'
  return row.exact ? '分词器实测输入' : '保守估算输入'
})
const needsPromptCheck = ref(false)
const appliedCeiling = ref(null)
const promptReserve = computed(() => {
  const rows = Object.values((aupPreflight.value || promptPreview.value)?.context_capacity?.requests || {})
  if (!rows.length || rows.length !== timeBudget.value?.count) return null
  const inputs = rows.map(r => r.conservative_total_tokens - r.max_new_tokens)
  if (!inputs.every(n => Number.isSafeInteger(n) && n > 0)) return null
  return { tokens: Math.max(...inputs), exact: rows.every(r => r.exact) }
})
const safeOutput = computed(() => {
  if (!timeBudget.value || !aupSelectedModel.value || !Number.isSafeInteger(form.context_window)) return null
  if (needsPromptCheck.value && !promptReserve.value) return null
  return Math.max(0, Math.min(aupOutputCap.value, timeBudget.value.tokens, appliedCeiling.value ?? Infinity,
    Math.min(form.context_window, registeredWindow.value) - (promptReserve.value?.tokens ?? 1)))
})
const aupOutputError = computed(() => {
  if (mode.value !== 'p1' || form.model_mode !== 'aup' || !aupSelectedModel.value?.task_ready) return ''
  const n = form.aup_max_new_tokens
  const chars = form.max_prompt_chars
  const charCap = aupSelectedModel.value.max_prompt_chars
  if (!Number.isSafeInteger(form.context_window) || form.context_window < 2 || form.context_window > registeredWindow.value)
    return '本次总上下文须为 2 到 ' + registeredWindow.value + ' Token，受模型和登记预算限制。'
  if (!Number.isSafeInteger(chars) || chars < 1) return '提示词字符上限须为正整数。'
  if (charCap && chars > charCap) return '提示词字符上限超过登记值，请填入不超过 ' + charCap + ' 的整数。'
  if (form.aup_batch_mode === 'merged' && Array.from(form.requirements || '').length > chars)
    return '合并请求的需求正文已超过提示词字符上限，请缩短需求或调整上限。'
  if (!Number.isSafeInteger(form.aup_runtime_minutes) || form.aup_runtime_minutes < 1 || form.aup_runtime_minutes > 240)
    return '运行时间须为 1 到 240 分钟的整数。'
  if (!Number.isSafeInteger(form.aup_reserve_shutdown_seconds) || form.aup_reserve_shutdown_seconds < 1 || form.aup_reserve_shutdown_seconds > 300)
    return '关机预留须为 1 到 300 秒的整数。'
  if (!scopeQuery.value) return '请先选择测试目标。'
  if (!resolvedScope.value) return scopeError.value || '正在核对目标和请求数量…'
  if (!timeBudget.value) return '尚未获取时间预算参数，请刷新可选模型。'
  if (!Number.isSafeInteger(n) || n < 1 || n > aupOutputCap.value) return '最大输出须为 1 到 ' + aupOutputCap.value + ' Token，受所选模型限制。'
  if (n >= form.context_window) return '最大输出应小于本次上下文，需为提示词留出空间。'
  const budget = timeBudget.value
  if (n > budget.tokens) {
    const minutes = Math.ceil((budget.other + budget.startup + n * budget.count / budget.rate) / 60)
    return (budget.tokens ? '时间不足，每条最多 ' + budget.tokens + ' Token。' : '启动和关机预留后没有推理时间。') +
      (minutes <= 240 ? '保持当前输出至少需要 ' + minutes + ' 分钟，请同时核对积分上限。' : '请降低输出或拆分请求。')
  }
  if (promptReserve.value && n > safeOutput.value)
    return safeOutput.value ? '计入提示词后，每条最多可输出 ' + safeOutput.value + ' Token。' : '提示词已占满上下文，请缩小输入范围。'
  return ''
})
function applySafeOutput() {
  const chosen = safeOutput.value
  if (!chosen || chosen === form.aup_max_new_tokens || projectBusy.value || aupTaskModelsLoading.value) return
  const recheck = !!promptReserve.value
  manualOutput.value = true
  form.aup_max_new_tokens = chosen
  form.max_tokens = chosen
  // Output length can change the instructions in a scoped prompt. Rebuild it
  // without requesting a payment token or increasing the limit just accepted.
  if (recheck) {
    appliedCeiling.value = chosen
    runPromptPreview()
  }
}
function onAupTaskModelChange() {
  const m = aupSelectedModel.value
  form.aup_model_name = m?.repository_id || ''
  form.aup_model_revision = m?.resolved_revision || ''
  form.aup_dtype = m?.selected_dtype || ''
  form.model = form.aup_model_name
  form.aup_model_source = 'cloud_model_registry'
  form.aup_model_id = m?.model_id || ''
  form.aup_model_key = m?.key || ''
  form.aup_thinking_mode = 'off'
  manualOutput.value = false
  form.context_window = registeredWindow.value || null
  form.aup_max_new_tokens = safeOutput.value || m?.max_new_tokens || 2048
  form.max_tokens = form.aup_max_new_tokens
  form.max_prompt_chars = m?.max_prompt_chars ?? (m?.recommended_context_length ? 3 * m.recommended_context_length : 60000)
  invalidateQuote()
}
let registryLoad = 0
async function refreshTaskModels(checkReady = true) {
  const id = ++registryLoad
  if (isAupProfileId(picked.value)) {
    aupTaskModelsLoading.value=false
    return
  }
  aupTaskModelsLoading.value = true
  if (checkReady) invalidateQuote()
  try {
    const list = await api.listCloudModels()
    if (id !== registryLoad) return
    cloudProfiles.value = (list.items || []).filter(m => m.model_id).map(m => ({
      ...m, source: 'registry', key: 'registry:' + m.model_id,
    }))
    profileError.value = ''
    if (!checkReady || form.model_mode !== 'aup' || attendedReady.value) return
    const res = await api.cloudTaskModels()
    if (id !== registryLoad || form.model_mode !== 'aup' || attendedReady.value) return
    const items = (res.items || []).filter(m => m.source === 'registry' && m.task_ready && m.model_id)
    invalidateQuote()
    aupTaskModels.value = { ...res, items }
    if (!aupSelectedModel.value) {
      aupSelectedKey.value = ''
      onAupTaskModelChange()
    } else if (form.aup_model_id !== aupSelectedModel.value.model_id ||
               form.aup_model_revision !== aupSelectedModel.value.resolved_revision ||
               form.aup_dtype !== aupSelectedModel.value.selected_dtype) {
      onAupTaskModelChange()
    }
  } catch (e) {
    if (id !== registryLoad) return
    profileError.value = '云端模型列表读取失败，请刷新'
    aupTaskModels.value = { items: [], unavailable_models: [], warnings: [e.message] }
  } finally {
    if (id === registryLoad) aupTaskModelsLoading.value = false
  }
}

const cloudRun = computed(() => {
  if (mode.value === 'p1') return form.model_mode === 'aup'
  if (p3Checked.model_mode) return p3Values.model_mode === 'aup'
  const base = props.experiments.find(e => e.name === p3Baseline.value)
  return (base?.model_mode || p3Preview.value?.baseline?.model_mode) === 'aup'
})
const attendedCloudRun = computed(() => {
  if (!cloudRun.value) return false
  if (mode.value === 'p1') return attendedReady.value
  const base = props.experiments.find(e => e.name === p3Baseline.value)
  return base?.aup_transport === 'attended_session' || p3Preview.value?.resolved?.aup_transport === 'attended_session'
})
const legacyCloudRun = computed(() => cloudRun.value && !attendedCloudRun.value && !isAupProfileId(picked.value) && !aupProfileBlock.value)
// The active AUP model comes from the connected session, outside the editable model field.
const stepModel = computed(() => aupProfileBlock.value ? '' : (attendedCloudRun.value ? attendedSession.value?.repo : form.model)?.trim() || '')
const aupConnection = computed(() => aupStatus.value?.connection || { checked: false, connected: false, error: '' })
const aupResource = computed(() => aupStatus.value?.resource || null)
const aupModeLabel = computed(() => {
  const st = aupStatus.value
  const m = st?.mode
  if (m === 'mock') return '运行模式：本地 Mock 模拟'
  if (m === 'live') {
    if (st?.offline_substitute || st?.execution_environment === 'offline_substitute_cloud') {
      return '运行模式：离线替代云端（生产 live 调用链）'
    }
    return '运行模式：真实云端 live'
  }
  if (m === 'disabled') return '运行模式：未启用'
  return '运行模式：读取中…'
})
const aupCanSubmit = computed(() => Boolean(!aupOutputError.value && aupPreflight.value?.ok && aupPreflight.value?.confirm_token && aupConfirmed.value))
const draftOnly = ref(false)
const submitLabel = computed(() => {
  if (props.env.generation_drafts && draftOnly.value && !legacyCloudRun.value) return '生成测试草稿'
  if (mode.value === 'p3') return '提交实践 3 对照实验'
  if (cloudRun.value) return '提交实践 1 云端任务'
  return form.model_mode === 'local' ? '确认推理并提交实践 1 实验' : '提交实践 1 实验'
})
function costText(value) {
  if (value === null || value === undefined || value === '') return '未获取'
  return `${value} 积分`
}

const presetOptions = ref([])
function readPresets() { presetOptions.value = allPresetProfiles(props.env) }
watch(() => props.env, readPresets, { immediate: true })
const selectedPreset = computed(() => presetOptions.value.find(p => p.id === presetId.value) || null)
const savedProfile = computed(() => mode.value === 'p1' && props.env.server_mode === false &&
  form.model_mode === 'api' && selectedPreset.value?.is_custom ? matchingKey(selectedPreset.value, form) : null)
const streamRestriction = computed(() => streamDisabledReason({
  model_mode: form.model_mode, local_protocol: form.local_protocol,
  api_protocol: form.api_protocol, api_mapping: form.api_mapping,
  capabilities: selectedPreset.value?.capabilities || selectedPreset.value?.capabilities_advertised,
}))
const useStream = computed(() => Boolean(form.stream && !streamRestriction.value))
watch(streamRestriction, reason => {
  if (reason) form.stream = false
}, { flush: 'sync' })
const policyIssue = computed(() => {
  if (!['local', 'api'].includes(form.model_mode)) return ''
  if (form.costLimit !== '') return '无法强制约束模型总费用上限，已阻止执行。'
  const caps = selectedPreset.value?.capabilities || {}
  if (caps.supports_temperature === false) return '档案声明不支持温度参数，请选择兼容配置。'
  return ''
})
function apiPolicy() {
  if (!['local', 'api'].includes(form.model_mode)) return undefined
  const policy = {}
  const caps = selectedPreset.value?.capabilities
  if (caps && form.model_mode === 'api') policy.capabilities = { ...caps }
  if (form.priceCurrency || form.priceIn !== '' || form.priceOut !== '')
    policy.rates = { input: form.priceIn, output: form.priceOut, currency: form.priceCurrency }
  if (form.costLimit !== '') policy.limit = form.costLimit
  return Object.keys(policy).length ? policy : undefined
}
const presetCapabilityLabels = {
  supports_stream: '流式 stream',
  supports_temperature: 'temperature',
  supports_stream_options: 'stream_options',
  returns_reasoning: 'reasoning 分离',
}
const presetCapabilities = computed(() => {
  const caps = selectedPreset.value?.capabilities || selectedPreset.value?.capabilities_advertised || {}
  return Object.entries(presetCapabilityLabels).map(([key, label]) => ({ key, label, ok: caps[key] !== false }))
})
const hasManualDetectionOverride = computed(() => Boolean(form.framework.trim() || form.test_dir.trim()))
const manualCommandCount = computed(() => [
  form.test_command_text, form.baseline_command_text, form.coverage_command_text, form.mutation_command_text,
].filter(value => value?.trim()).length)
const conflictHints = computed(() => {
  const hints = []
  if (form.model_mode === 'aup') {
    if (form.api_key) hints.push('AUP 云端不使用浏览器临时密钥。')
    const focusCount = new Set((form.focus_files || []).map(x => String(x || '').trim()).filter(Boolean)).size
    if (form.aup_batch_mode === 'merged') {
      if (focusCount > 1) hints.push(`合并模式：已选 ${focusCount} 个目标文件将合并为 1 条模型请求。`)
    } else if (focusCount > 1) {
      hints.push(`独立请求模式：已选 ${focusCount} 个目标文件将提交 ${focusCount} 条独立请求，共享一次 GPU 模型加载。`)
    }
    if (focusCount > 50) hints.push('独立请求数量超过上限 50；请减少目标文件或选择 merged。')
    if (legacyCloudRun.value && form.aup_task_timeout_seconds !== null && form.aup_task_timeout_seconds !== '' &&
        Number(form.aup_task_timeout_seconds) < Number(form.aup_runtime_minutes) * 60) {
      hints.push('任务超时小于运行时间（秒），后端预检会拒绝。')
    }
  }
  if (form.model_mode === 'api' && !form.api_endpoint.trim() && form.model) {
    hints.push('尚未填写 API 接口地址；预检会阻止或提示，请确认是否使用默认端点。')
  }
  if (form.model_mode !== 'aup' && form.context_window && Number(form.max_tokens) > Number(form.context_window)) {
    hints.push(`max_tokens（${form.max_tokens}）大于 context_window（${form.context_window}），预算预检将无法通过。`)
  }
  if (form.retry_ambiguous) {
    hints.push('已开启“不确定故障自动重试”，超时/断连/流中断可能触发重复调用与计费。')
  }
  if ((mode.value === 'p1' && form.model_mode === 'api' && form.retry_invalid_reply) ||
      (mode.value === 'p3' && p3Effective('model_mode') === 'api' && p3Effective('retry_invalid_reply') !== false)) {
    hints.push('回复格式有误时，可能额外请求模型修正一次并产生费用。')
  }
  return hints
})
const budgetHints = computed(() => {
  const hints = []
  if (preflight.value?.info?.budget && preflight.value.info.budget.ok === false) {
    hints.push(`提示词预算超限：${(preflight.value.info.budget.violations || []).join('；') || '请调整上下文或模型窗口'}`)
  }
  if (promptPreview.value?.budget && promptPreview.value.budget.ok === false) {
    hints.push(`提示词预览预算超限：${(promptPreview.value.budget.violations || []).join('；')}`)
  }
  if (mode.value === 'p1' && legacyCloudRun.value) {
    if (!aupSelectedModel.value?.task_ready) hints.push('请先选择已验证且缓存可用的云端模型。')
    if (!form.focus_files.length && !form.target_selection) {
      hints.push('请勾选目标文件或指定函数等测试范围。')
    }
    if (form.aup_allow_model_download) {
      hints.push('已允许首次下载模型权重（allow_model_download）：可能显著增加云端启动时间与积分费用（默认关闭）。')
    }
    if (form.aup_cache_strategy === 'no_reuse') {
      hints.push('缓存策略 no_reuse：不复用历史同配置结果，全部请求会重新推理，可能增加推理时间与费用。')
    }
  } else if (mode.value === 'p1' && attendedCloudRun.value) {
    if (!form.focus_files.length && !form.target_selection) {
      hints.push('请勾选目标文件或指定函数等测试范围。')
    }
  } else if (mode.value === 'p1' && scanResult.value && !form.target_selection && !(form.focus_files || []).length) {
    hints.push(`未手动勾选目标源码，将按模型批次规划扫描到的 ${scanResult.value.files?.length || 0} 个候选文件；文件较多时请留意上下文预算。`)
  }
  return hints
})

function resetAutoDetection() {
  form.framework = ''
  form.test_dir = ''
  emit('toast', { type: 'success', msg: '已恢复使用自动识别的框架与测试目录。' })
}



const visibleFiles = computed(() => {
  const files = scanResult.value?.files || []
  const q = fileSearch.value.trim().toLowerCase()
  return q ? files.filter(f => f.path.toLowerCase().includes(q)) : files
})

function selectVisible() {
  const set = new Set(form.focus_files)
  for (const f of visibleFiles.value) set.add(f.path)
  form.focus_files = Array.from(set)
}

let normalizingScanPath = false
watch(() => form.project_dir.trim(), (path, previous) => {
  if (normalizingScanPath) return
  // Folder selection and imports can change the path without a native input event.
  if (mode.value === 'p1' && path) emit('draft', true)
  if (!previous) return
  scanResult.value = null
  // A new project must never inherit the previous project's executable commands.
  form.framework = ''
  form.test_dir = ''
  form.test_command_text = ''
  form.baseline_command_text = ''
  form.coverage_command_text = ''
  form.mutation_command_text = ''
  form.target_selection = null
  scopeKind.value = 'files'
  form.focus_files = []
  fileSearch.value = ''
  preflight.value = null
  promptPreview.value = null
  submitErrors.value = []
  aupPreflight.value = null
  aupConfirmed.value = false
}, { flush: 'sync' })

function selectDirectory(path) {
  form.project_dir = path
  return scanProject(path)
}

async function scanProject(path) {
  if (scanning.value) return
  if (!path || !path.trim()) { emit('toast', { type: 'error', msg: '请填写项目目录。' }); return }
  scanning.value = true
  try {
    const res = await api.scanProject(path.trim())
    if (disposed || form.project_dir.trim() !== path.trim()) return
    // The server canonicalizes a user path. This is still the same project.
    normalizingScanPath = true
    try { form.project_dir = res.project_dir } finally { normalizingScanPath = false }
    const files = new Set((res.files || []).map(file => file.path))
    form.focus_files = form.focus_files.filter(file => files.has(file))
    form.target_selection = null
    scopeKind.value = 'files'
    scopeKey.value++
    scanResult.value = res
    emit('toast', { type: 'success', msg: `扫描完成：${res.project_name} · ${res.framework_label}` })
  } catch (e) {
    scanResult.value = null
    emit('toast', { type: 'error', msg: e.message })
  } finally { scanning.value = false }
}

async function uploadZip(event) {
  if (scanning.value) return
  const file = event.target.files?.[0]
  if (!file) return
  scanning.value = true
  try {
    const res = await api.uploadProject(file)
    if (disposed) return
    form.project_dir = res.project_dir
    form.target_selection = null
    scopeKind.value = 'files'
    scopeKey.value++
    scanResult.value = res
    emit('toast', { type: 'success', msg: `上传并解压完成：${res.project_name}` })
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally {
    scanning.value = false
    event.target.value = ''
  }
}

// Track only generation defaults. Editing a profile never copies user input or
// authentication to a different destination via the automatic refresh path.
const generationLabels = { max_tokens: '最大输出', context_window: '总上下文', max_prompt_chars: '提示词字符上限', temperature: '采样温度', stream: '响应方式' }
const appliedDefaults = ref(null)
const appliedIdentity = ref('')
function destination(p) {
  return JSON.stringify([p.model_mode, p.endpoint, p.model, p.local_protocol, p.api_protocol, p.api_mapping,
    p.api_auth, p.api_key_env ?? '', p.api_headers, p.savedKeyId])
}
const targetPending = computed(() => !!selectedPreset.value && !!appliedIdentity.value &&
  destination(selectedPreset.value) !== appliedIdentity.value)
const manualParameters = computed(() => {
  if (!(selectedPreset.value || selectedAup.value) || !appliedDefaults.value || targetPending.value) return []
  return Object.keys(generationLabels).filter(k => form[k] !== appliedDefaults.value[k]).map(k => generationLabels[k])
})
function setGeneration(p, preserve = false) {
  const next = { max_tokens: p.max_tokens ?? 4096, context_window: p.context_window ?? null,
    max_prompt_chars: p.max_prompt_chars ?? 60000, temperature: p.temperature ?? 0,
    stream: !streamRestriction.value && p.stream !== false }
  const changes=generationChanges(form,preserve ? appliedDefaults.value : null,next,streamRestriction.value)
  if ('context_window' in changes) requestLimits.value?.forgetWindowSource()
  Object.assign(form,changes)
  appliedDefaults.value = next
}
function restoreProfile() {
  if (selectedAup.value) applyAupDefaults(false)
  else if (selectedPreset.value && !targetPending.value) setGeneration(selectedPreset.value)
}
function applyAupDefaults(preserve) {
  if (selectedAup.value) setGeneration({...aupGeneration(selectedAup.value),stream:false},preserve)
}
function applyPreset() {
  const cloud = cloudProfiles.value.find(m => m.key === presetId.value)
  if (cloud) {
    form.api_key = ''
    form.model_mode = 'aup'
    return
  }
  const preset = presetOptions.value.find(p => p.id === presetId.value)
  if (!preset) {
    if (form.api_mapping) {
      form.api_endpoint = ''
      form.model = ''
      form.api_key_env = ''
    }
    form.api_mapping = null
    form.api_key = ''
    return
  }
  requestLimits.value?.forgetWindowSource()
  form.api_key = ''
  form.model_mode = preset.model_mode || 'api'
  form.api_mapping = preset.api_mapping || null
  form.api_protocol = preset.model_mode === 'api' && !preset.api_mapping ? (preset.api_protocol || '') : ''
  if (form.api_mapping) {
    form.disable_thinking = false
    form.model_retries = 0
  }
  if (form.model_mode === 'local') {
    form.local_protocol = preset.local_protocol || ''
  }
  appliedIdentity.value = destination(preset)
  form.api_auth = preset.api_auth || (form.model_mode === 'local' ? 'none' : 'bearer')
  if (preset.model) form.model = preset.model
  if (preset.endpoint) {
    if (form.model_mode === 'local') form.local_endpoint = preset.endpoint
    else form.api_endpoint = preset.endpoint
  }
  form.api_key_env = preset.api_key_env || ''
  form.api_headers_text = form.model_mode === 'api' ? formatHeadersText(preset.api_headers) : ''
  setGeneration(preset)
  emit('toast', { type: 'success', msg: `已应用预设：${preset.label}` })
}

function parseJsonCommand(text, label) {
  const raw = String(text || '').trim()
  if (!raw) return undefined
  let value
  try { value = JSON.parse(raw) } catch { throw new Error(`${label} 不是合法 JSON：请填写字符串数组或步骤数组` ) }
  if (!Array.isArray(value)) throw new Error(`${label} 须为 JSON 数组`)
  return value
}

function buildP1Payload(previewOnly = false) {
  if (aupProfileBlock.value) throw new Error(aupProfileBlock.value)
  if (tempError.value) throw new Error(tempError.value)
  if (depthIssue.value) throw new Error(depthIssue.value)
  if (form.model_mode === 'local') {
    if (!previewOnly && !form.local_endpoint.trim()) throw new Error('请填写本机接口地址，或选择已保存的本地模型档案。')
    if (form.costLimit !== '') throw new Error('无法强制执行费用上限，已阻止本机推理。请检查费用设置。')
    const caps = selectedPreset.value?.capabilities
    if (caps?.supports_temperature === false)
      throw new Error('档案声明不支持所选参数，请先核对模型能力。')
  }
  if (scopeKind.value !== 'files' && !form.target_selection) throw new Error('请先选择具体测试目标。')
  if (!previewOnly && form.model_mode === 'aup' && !attendedReady.value && (aupTaskModelsLoading.value || !aupSelectedModel.value?.task_ready)) throw new Error('请选择已验证的云端登记模型，或先在「模型管理」加载 AUP 云端推理会话。')
  const customHeaders = form.model_mode === 'api' ? parseHeadersText(form.api_headers_text) : undefined
  const payload = {
    runs_dir: props.runsDir || undefined,
    project_dir: form.project_dir.trim(),
    requirements: form.requirements,
    requirements_mode: form.requirements_mode,
    variant: form.variant || 'P1-Base',
    design_id: form.design_id || '',
    design_role: form.design_role || 'baseline',
    model_mode: form.model_mode,
    model: form.model.trim(),
    model_tag: form.model_tag,
    api_policy: apiPolicy(),
    api_protocol: form.model_mode === 'api' && !form.api_mapping && form.api_protocol ? form.api_protocol : undefined,
    api_mapping: form.model_mode === 'api' ? form.api_mapping || undefined : undefined,
    api_headers: customHeaders,
    api_auth: form.api_auth, local_protocol: form.model_mode === 'local' ? form.local_protocol : undefined,
    api_endpoint: form.model_mode === 'api' ? form.api_endpoint.trim() : '',
    local_endpoint: form.local_endpoint.trim(),
    api_key_env: form.api_key_env.trim(),
    api_key: form.api_key,
    temperature: Number(form.temperature), context_depth: scanResult.value ? p1Depth.value : undefined,
    max_tokens: Number(form.max_tokens), max_prompt_chars: Number(form.max_prompt_chars),
    api_timeout: Number(form.api_timeout),
    context_window: form.context_window === '' || form.context_window === null || form.context_window === undefined ? null : Number(form.context_window),
    disable_thinking: form.model_mode !== "aup" && form.disable_thinking,
    model_retries: Number(form.model_retries), retry_ambiguous: Boolean(form.retry_ambiguous), stream: useStream.value,
    retry_invalid_reply: form.model_mode === 'api' ? form.retry_invalid_reply : undefined,
    focus_files: Array.from(form.focus_files || []),
    ...(form.target_selection ? { target_selection: form.target_selection,
      context_budget_tokens: Number(form.context_budget_tokens),
      ...(p1WithoutFiles.value
        ? { context_files: [] } : {}) } : {}),
    guidance: form.guidance, defect_limit: Number(form.defect_limit), defect_seed: Number(form.defect_seed),
    framework: form.framework.trim() || undefined,
    test_dir: form.test_dir.trim() || undefined,
    timeout_seconds: Number(form.timeout_seconds),
    coverage_timeout_seconds: Number(form.coverage_timeout_seconds),
    mutation_timeout_seconds: Number(form.mutation_timeout_seconds),
    mutmut_workers: form.mutmut_workers === '' || form.mutmut_workers === null ? undefined : Number(form.mutmut_workers),
  }
  if (form.model_mode === 'local' && payload.context_window == null) delete payload.context_window
  if (form.model_mode === 'aup') {
    delete payload.api_auth
    delete payload.api_endpoint
    delete payload.local_endpoint
    delete payload.api_key_env
    delete payload.api_key
    delete payload.api_headers
    payload.stream = false
    if (attendedReady.value) {
      payload.aup_transport = 'attended_session'
      payload.aup_model_source = 'attended_session'
      payload.model = attendedSession.value.repo
      payload.aup_model_name = attendedSession.value.repo
      payload.aup_model_revision = attendedSession.value.commit || ''
      payload.aup_dtype = attendedSession.value.dtype || 'bfloat16'
      payload.max_tokens = form.max_tokens === '' ? 2048 : Number(form.max_tokens ?? 2048)
      payload.aup_max_new_tokens = payload.max_tokens
      payload.temperature = Number(form.temperature ?? 0.7)
      payload.aup_temperature = payload.temperature
      payload.aup_do_sample = payload.temperature > 0
      payload.aup_batch_mode = form.aup_batch_mode || 'merged'
      payload.model_retries = 0
      payload.retry_ambiguous = false
    } else {
      payload.model = (form.model || form.aup_model_name || '').trim()
      payload.max_tokens = Number(form.aup_max_new_tokens)
      payload.temperature = Number(form.aup_temperature)
      Object.assign(payload, {
        aup_gpu_selection: form.aup_gpu_selection,
        aup_gpu_count: Number(form.aup_gpu_count),
        aup_model_name: form.aup_model_name,
        aup_model_revision: form.aup_model_revision,
        aup_dtype: form.aup_dtype,
        aup_model_id: form.aup_model_id || '',
        aup_model_source: 'cloud_model_registry',
        aup_model_key: form.aup_model_key || '',
        aup_thinking_mode: form.aup_thinking_mode || 'off',
        aup_max_new_tokens: Number(form.aup_max_new_tokens),
        aup_do_sample: Boolean(form.aup_do_sample),
        aup_temperature: Number(form.aup_temperature),
        aup_top_p: Number(form.aup_top_p),
        aup_top_k: form.aup_top_k === '' || form.aup_top_k === null || form.aup_top_k === undefined ? null : Number(form.aup_top_k),
        aup_runtime_minutes: Number(form.aup_runtime_minutes),
        aup_max_credits: Number(form.aup_max_credits),
        aup_batch_mode: form.aup_batch_mode || 'independent',
        aup_cache_strategy: form.aup_cache_strategy || 'reuse',
        aup_allow_model_download: Boolean(form.aup_allow_model_download),
        aup_auto_shutdown: true,
        aup_auto_restart: false,
        aup_task_timeout_seconds: form.aup_task_timeout_seconds === '' || form.aup_task_timeout_seconds === null || form.aup_task_timeout_seconds === undefined ? null : Number(form.aup_task_timeout_seconds),
        aup_reserve_shutdown_seconds: Number(form.aup_reserve_shutdown_seconds),
      })
    }
  }
  const cmds = [
    ['test_command', form.test_command_text, 'test_command'],
    ['baseline_command', form.baseline_command_text, 'baseline_command'],
    ['coverage_command', form.coverage_command_text, 'coverage_command'],
    ['mutation_command', form.mutation_command_text, 'mutation_command'],
  ]
  for (const [key, text, label] of cmds) {
    const parsed = parseJsonCommand(text, label)
    if (parsed !== undefined) payload[key] = parsed
  }
  return payload
}

// ---------------- 实践 3 状态 ----------------
const p3Baseline = ref('')
const p3Source = computed(() => props.experiments.find(e => e.name === p3Baseline.value))
watch(p3Baseline, () => {
  identity.value = {title:'', group:groupName(p3Source.value)}
  if (p3Source.value) preferredGroup.value = identity.value.group
}, {flush:'sync'})
const p3Variant = ref('P3-Opt')
const p3Expected = ref('')
const p3Strict = ref(false)
const p3ApiKey = ref('')
const previewDirty = ref(false)
const p3Preview = ref(null)
const p3Original = ref(null)
const p3Checked = reactive({})
const p3Values = reactive({})
const p3AutoContext = ref(false)
const p3Effective = key => p3Checked[key] ? p3Values[key] : p3Original.value?.resolved?.[key]
const p3TempKey = computed(() => legacyCloudRun.value ? 'aup_temperature' : 'temperature')
const tempError = computed(() => {
  if (mode.value === 'p3') {
    const key = p3TempKey.value
    if (!p3Checked[key]) return ''
    return temperatureIssue(p3Values[key], key === 'aup_temperature' && !!p3Effective('aup_do_sample'))
  }
  return legacyCloudRun.value ? temperatureIssue(form.aup_temperature, form.aup_do_sample) : temperatureIssue(form.temperature)
})
const p3Window = computed(() => Number(p3Effective('context_window') ||
  (attendedCloudRun.value && !modelIssue.value ? attendedSession.value?.context_limit : 0) || 0))

const overrideDefs = [
  { key: 'guidance', label: '额外指导', kind: 'textarea' },
  { key: 'requirements', label: '需求正文', kind: 'textarea' },
  { key: 'requirements_mode', label: '需求模式', kind: 'select', options: ['spec', 'exploratory'] },
  { key: 'aup_max_credits', label: '单次积分上限', kind: 'number' },
  { key: 'aup_runtime_minutes', label: '运行时间（分钟）', kind: 'number' },
  { key: 'aup_max_new_tokens', label: '最大输出 Token', kind: 'number' },
  { key: 'aup_do_sample', label: '启用云端采样', kind: 'bool' },
  { key: 'aup_temperature', label: '云端采样温度', kind: 'temperature' },
  { key: 'model', label: '模型 ID', kind: 'text' },
  { key: 'model_mode', label: '模型来源', kind: 'select', options: ['api', 'local'] },
  { key: 'endpoint', label: '模型接口地址', kind: 'text' },
  { key: 'local_protocol', label: '本机推理协议', kind: 'select', options: ['chat-completions', 'ollama'] },
  { key: 'api_protocol', label: '外部 API 协议', kind: 'select', options: ['chat-completions', 'anthropic-messages', 'gemini-generate-content'] },
  { key: 'api_auth', label: 'API 认证头', kind: 'select', options: ['none', 'bearer', 'x-api-key', 'api-key', 'x-goog-api-key'] },
  { key: 'api_key_env', label: '密钥环境变量名', kind: 'text' },
  { key: 'max_tokens', label: '输出上限', kind: 'number' },
  { key: 'max_prompt_chars', label: '提示词字符上限', kind: 'number' },
  { key: 'temperature', label: '采样温度', kind: 'temperature' },
  { key: 'context_depth', label: '上下文深度', kind: 'number' },
  { key: 'api_timeout', label: 'API 超时秒数', kind: 'number' },
  { key: 'context_window', label: '总上下文', kind: 'number' },
  { key: 'stream', label: '流式响应', kind: 'bool' },
  { key: 'retry_ambiguous', label: '请求结果未知时自动重试', kind: 'bool' },
  { key: 'retry_invalid_reply', label: '允许模型额外修正一次回复格式', kind: 'bool' },
  { key: 'run_exclude', label: '执行时排除（逗号分隔）', kind: 'list' },
  { key: 'scan_exclude', label: '扫描时排除（逗号分隔）', kind: 'list' },
  { key: 'focus_files', label: '目标源码（逗号分隔）', kind: 'list' },
  { key: 'context_files', label: '上下文文件', kind: 'list' },
  { key: 'defect_limit', label: '缺陷注入条数', kind: 'number' },
  { key: 'defect_seed', label: '缺陷注入种子', kind: 'number' },
  { key: 'test_dir', label: '测试目录（逗号分隔）', kind: 'list' },
  { key: 'framework', label: '框架', kind: 'text' },
  { key: 'model_tag', label: '模型标签', kind: 'text' },
]

const groupedExperiments = computed(() => {
  const groups = [
    { key: 'baseline', label: '原始基线', items: [] },
    { key: 'revision', label: '改进实验（实践 2）', items: [] },
    { key: 'comparison', label: '对比实验（实践 3）', items: [] },
    { key: 'sample', label: '重复采样', items: [] },
    { key: 'other', label: '其他', items: [] },
  ]
  const map = Object.fromEntries(groups.map(g => [g.key, g]))
  const preferred = {key:'preferred', label:'当前分组 · ' + (preferredGroup.value || '未分组'), items:[]}
  for (const e of props.experiments || []) {
    if (preferredGroup.value !== null && groupName(e) === preferredGroup.value) {
      preferred.items.push(e)
      continue
    }
    const key = map[e.role_category] ? e.role_category : 'other'
    map[key].items.push(e)
  }
  return [preferred, ...groups].filter(g => g.items.length)
})

function formatForInput(key, value) {
  if (Array.isArray(value)) return value.join(', ')
  if (value === null || value === undefined) return ''
  return String(value)
}

function fillP3Values(resolved) {
  for (const def of overrideDefs) {
    if (p3Values[def.key] === undefined || p3Values[def.key] === '') {
      p3Values[def.key] = def.kind === 'bool' ? Boolean(resolved?.[def.key]) : formatForInput(def.key, resolved?.[def.key])
    }
  }
}

// Practice 3 starts from the run's immutable configuration, including manual
// edits made in practice 1. Browser settings may explain differences only.
const p3ComparedProfile=computed(()=>{
  const matches=baselineAupProfiles(aupProfiles.value,p3Original.value?.resolved,attendedSession.value)
  return matches.find(p=>p.id===p3ProfileChoice.value) || (matches.length===1 ? matches[0] : null)
})
const p3ProfileChoice=ref(chosen())
const p3ProfileDiff=computed(()=>{
  const base=p3Original.value?.resolved
  const changes=aupParameterDiff(p3ComparedProfile.value,base)
  return overrideDefs.filter(d=>Object.hasOwn(changes,d.key)).map(d=>({
    key:d.key,label:d.label,before:displayValue(base[d.key]),after:displayValue(changes[d.key])
  }))
})
function refreshP3Profiles(){
  p3ProfileChoice.value=chosen()
  aupProfiles.value=readAupProfiles()
}
async function onBaselineChange() {
  refreshP3Profiles()
  p3Expected.value = ''
  p3ApiKey.value = ''
  moreOverrides.value = false
  p3AutoContext.value = false
  for (const d of overrideDefs) { p3Checked[d.key] = false; p3Values[d.key] = '' }
  p3Preview.value = null
  p3Original.value = null
  if (!p3Baseline.value) return
  await loadInheritance()
}
function onStrictModeChange() {
  if (!p3Strict.value) p3Expected.value = '' 
  nextTick(() => loadInheritance())
}

const moreOverrides = ref(false)
const allowedOverrides = computed(() => overrideDefs.filter(({key}) => {
  if (key === 'retry_invalid_reply') return !cloudRun.value && p3Effective('model_mode') === 'api'
  if (!cloudRun.value) return !key.startsWith("aup_")
  if (attendedCloudRun.value) {
    if (key.startsWith("aup_")) return false
    return !['model','model_mode','endpoint','local_protocol','api_protocol','api_auth','api_key_env','stream','retry_ambiguous'].includes(key)
  }
  if (key === 'focus_files' && p3Preview.value?.resolved?.target_selection) return false
  return !['model','model_mode','endpoint','api_auth','api_key_env','max_tokens','temperature','api_timeout','stream','retry_ambiguous'].includes(key)
}))
const variableLabels = computed(() => {
  const editable = new Set(allowedOverrides.value.map(def => def.key))
  return Object.fromEntries((p3Preview.value?.diff?.rows || [])
    .filter(row => row.category === 'primary' && row.key !== 'retry_invalid_reply' && editable.has(row.key))
    .map(row => [row.key, row.label]))
})
function variableName(key,label) {
  return overrideDefs.find(def=>def.key===key)?.label || label || key
}
const numericOverrides=new Set(overrideDefs.filter(d=>['temperature','number'].includes(d.kind)).map(d=>d.key))
function describeChanges(audit,diff) {
  const names=audit?.changed_primary_labels || []
  const keys=audit?.changed_primary || []
  if (!keys.length) return names.join('、') || '主变量与基线相同'
  return keys.map((key,i)=>{
    const title=variableName(key,names[i])
    const row=diff?.changed_rows?.find(row=>row.key===key)
    if (!row || !numericOverrides.has(key)) return title
    const values=[row.before_text,row.after_text]
    return values.every(x=>typeof x==='number' ? Number.isFinite(x) : typeof x==='string' && /^-?\d+(?:\.\d+)?$/.test(x))
      ? title+' '+values.join(' → ') : title
  }).join('、')
}
function describeControls(audit) {
  const names=audit.changed_run_control_labels || []
  return audit.changed_run_control?.map((key,i)=>variableName(key,names[i])).join('、') || names.join('、')
}
function auditWarning(message) {
  if (message.startsWith('配置与基线的主变量完全相同')) return '主变量没变。想看某个参数的影响，请在下方调整它。只想再测一次可以继续。'
  if (message.startsWith('自由对比模式：本次同时修改了')) return '多个变量一起改了，只能比较整体结果，无法单独判断某个变量的影响。'
  if (message.startsWith('自由对比模式：同时修改了运行控制参数')) return '运行设置也改了。请在差异预览里确认它们会不会影响结果。'
  return message
}
const selectedFields = computed(() => allowedOverrides.value.filter(d => p3Checked[d.key]))
const visibleOverrides = computed(() => allowedOverrides.value.filter(({key}) =>
  moreOverrides.value || p3Checked[key] || p3Expected.value === key ||
  ['temperature', 'max_tokens', 'context_depth', 'aup_do_sample', 'aup_temperature', 'guidance', 'requirements', 'requirements_mode', 'aup_max_credits', 'aup_runtime_minutes', 'aup_max_new_tokens', 'max_prompt_chars', 'context_window'].includes(key)
))

function overrideList(key) {
  if (key === 'context_files' && p3AutoContext.value) return null
  return String(p3Values[key] || '').split(',').map(s => s.trim()).filter(Boolean)
}
function buildOverrides() {
  if (tempError.value) throw new Error(tempError.value)
  if (depthIssue.value) throw new Error(depthIssue.value)
  const overrides = {}
  for (const def of allowedOverrides.value) {
    if (!p3Checked[def.key]) continue
    const raw = p3Values[def.key]
    if (def.kind === 'list') {
      overrides[def.key] = overrideList(def.key)
    } else if (def.kind === 'number' || def.kind === 'temperature') {
      if (raw === '' || raw === null || raw === undefined) overrides[def.key] = null
      else overrides[def.key] = Number(raw)
    } else if (def.kind === 'bool') {
      overrides[def.key] = Boolean(raw)
    } else {
      overrides[def.key] = String(raw ?? '')
    }
  }
  return overrides
}

let inheritanceId = 0
let disposed = false
const depthRefresh = ref(0)
const depthProfile = ref(null)
const depthError = ref('')
const p1WithoutFiles = computed(() => ['class','function'].includes(form.target_selection?.kind) && !form.include_dependencies)
const depthQuery = computed(() => {
  if (mode.value === 'p3' && p3Baseline.value && p3Original.value) {
    const overrides = {}
    for (const key of ['focus_files', 'scan_exclude', 'context_files']) {
      if (p3Checked[key]) overrides[key] = overrideList(key)
    }
    for (const key of ['model_mode', 'aup_batch_mode']) {
      if (p3Checked[key]) overrides[key] = p3Values[key]
    }
    return { baseline_run:p3Baseline.value, runs_dir:props.runsDir, overrides }
  }
  if (mode.value !== 'p1' || !scanResult.value) return null
  return {
    project_dir: form.project_dir.trim(), focus_files: [...form.focus_files],
    target_selection: form.target_selection ? {...form.target_selection} : null,
    model_mode: form.model_mode, aup_batch_mode: form.aup_batch_mode,
  }
})
const depthLimit = computed(() => depthProfile.value?.scope_max ?? depthProfile.value?.project_max ?? 0)
const p1Depth = computed(() => {
  if (p1WithoutFiles.value) return 0
  return form.context_depth <= depthLimit.value ? form.context_depth : Math.min(1, depthLimit.value)
})
const p3Depth = computed(() => Number(p3Effective('context_depth') ?? 1))
const fixedContext = computed(() => {
  const info = depthProfile.value
  if (!info || info.automatic) return ''
  return info.manual_count ? '已固定 ' + info.manual_count + ' 个文件，深度不生效。' : '未附带依赖文件，深度不生效。'
})
const depthOutOfRange = computed(() => mode.value === 'p3' && depthProfile.value?.automatic &&
  (!Number.isSafeInteger(p3Depth.value) || p3Depth.value < 0 || p3Depth.value > depthLimit.value))
const depthLocked = computed(() => !depthProfile.value || !!fixedContext.value ||
  (!depthLimit.value && !depthOutOfRange.value && !p3Checked.context_depth))
function enableAutomaticContext() {
  p3AutoContext.value = true
  p3Checked.context_files = true
}
watch(() => p3Checked.context_depth, checked => {
  if (checked && depthOutOfRange.value) p3Values.context_depth = Math.min(1, depthLimit.value)
}, {flush:'sync'})
const depthIssue = computed(() => {
  if (!depthQuery.value) return ''
  if (depthError.value) return depthError.value
  if (depthOutOfRange.value) return '原值超出当前范围，请勾选调整为 0 至 ' + depthLimit.value + ' 层。'
  return !depthProfile.value ? '正在核对项目依赖…' : ''
})
watch([depthQuery, depthRefresh], ([query], previous, onCleanup) => {
  depthProfile.value = null
  depthError.value = ''
  if (!query) return
  let current = true
  const timer = setTimeout(async () => {
    try {
      const result = await api.contextDepth(query)
      if (!current || disposed) return
      if (!Number.isSafeInteger(result?.project_max) || !Array.isArray(result.layer_counts))
        throw new Error('未能确定依赖层数，请重新扫描。')
      depthProfile.value = result
      if (mode.value === 'p3' && p3Checked.context_depth && (!result.automatic || depthOutOfRange.value))
        p3Checked.context_depth = false
      if (mode.value === 'p1' && form.context_depth > depthLimit.value)
        form.context_depth = 1
    } catch (error) {
      if (current && !disposed) depthError.value = error.message
    }
  }, 140)
  onCleanup(() => { current = false; clearTimeout(timer) })
}, {immediate:true, flush:'sync'})
onBeforeUnmount(() => {
  disposed = true
  inheritanceId++
})
watch(() => ['endpoint', 'model_mode', 'local_protocol', 'api_protocol', 'api_auth'].map(key =>
  p3Checked[key] ? p3Values[key] : null), () => {
  p3ApiKey.value = ''
  p3Values.api_key_env = ''
}, { flush: 'sync' })
watch(() => [p3Checked.model, p3Values.model, p3Checked.api_key_env, p3Values.api_key_env],
  () => { p3ApiKey.value = '' }, { flush: 'sync' })
watch([p3Checked, p3Values, p3AutoContext, p3Strict, p3Expected], () => {
  inheritanceId++
  previewDirty.value = true
}, { deep: true, flush: 'sync' })
async function loadInheritance() {
  const request = ++inheritanceId
  const base = p3Baseline.value
  const space = props.runsDir
  if (!base || disposed || tempError.value) return false
  const current = () => request === inheritanceId && base === p3Baseline.value && space === props.runsDir && !disposed
  try {
    const res = await api.inheritConfig({
      baseline_run: base, runs_dir: space,
      overrides: p3Preview.value ? buildOverrides() : {},
      strict_single_variable: p3Strict.value, expected_variable: p3Strict.value ? p3Expected.value : '',
    })
    if (!current()) return false
    // A mode switch can supersede the initial request. Only the first accepted
    // response for this baseline seeds inputs. Later previews preserve even explicit empty values.
    if (!p3Preview.value) {
      p3Original.value = res
      p3AutoContext.value = res.resolved?.context_files == null
      fillP3Values(res.resolved)
    }
    p3Preview.value = res
    previewDirty.value = false
    return true
  } catch (e) {
    if (!current()) return false
    previewDirty.value = true
    emit('toast', { type: 'error', msg: e.message })
    return false
  }
}

function buildP3Payload() {
  return {
    runs_dir: props.runsDir || undefined,
    baseline_run: p3Baseline.value,
    overrides: buildOverrides(),
    strict_single_variable: p3Strict.value,
    expected_variable: p3Strict.value ? p3Expected.value : '',
    variant: p3Variant.value || 'P3-Opt',
    design_id: p3Variant.value || 'P3-Opt',
    design_role: 'comparison',
    api_key: cloudRun.value ? '' : p3ApiKey.value,
  }
}

function currentPayload() {
  const payload = mode.value === 'p3' ? buildP3Payload() : buildP1Payload()
  if (props.env.generation_drafts && draftOnly.value && !legacyCloudRun.value) payload.draft_only = true
  payload.v35_model_repair_rounds = cloudRun.value || payload.draft_only ? 0 : form.repair_rounds
  return payload
}

function sourceLabel(s) {
  return ({ inherited: '继承基线', explicit: '显式覆盖', reset_default: '重置为默认', default: '系统默认',
    unrecorded: '基线未记录', derived: '派生字段', preset: '预设补齐', normalized_local: '本地模式已清空凭据',
    service_changed: '已清除旧服务绑定' }[s] || s || '—')
}
function categoryLabel(category, derived) {
  return ({ primary: '主变量', run_control: '运行控制参数', derived: '派生', metadata: '元数据' }[category]
    || (derived ? '派生' : '主变量'))
}
function sourceClass(s) {
  return ({ inherited: 'pill-primary', explicit: 'pill-warning', reset_default: '', default: 'pill-muted', normalized_local: 'pill-success' }[s] || '')
}
async function runPreflight() {
  if (preflighting.value) return
  const version = formVersion
  preflighting.value = true
  submitErrors.value = []
  preflight.value = null
  aupPreflight.value = null
  aupConfirmed.value = false
  try {
    if (mode.value === 'p3' && !p3Baseline.value) throw new Error('请先选择基线实验。')
    if (mode.value === 'p3' && cloudRun.value) {
      for (const key of ['aup_runtime_minutes','aup_max_credits','aup_max_new_tokens','max_prompt_chars','context_window']) {
        if (p3Checked[key] && (!Number.isSafeInteger(Number(p3Values[key])) || Number(p3Values[key]) < 1))
          throw new Error('已选择覆盖的参数须填入正整数，取消勾选即可继承原值。')
      }
    }
    if (mode.value === 'p3') {
      const accepted = await loadInheritance()
      if (!accepted || disposed || version !== formVersion) return
    }
    if (modelIssue.value) throw new Error(modelIssue.value)
    const payload = currentPayload()
    if (savedProfile.value && !payload.api_key) {
      await useSavedKey(savedProfile.value, payload)
      if (disposed || version !== formVersion) return
    }
    if (legacyCloudRun.value) {
      if (aupOutputError.value) throw new Error(aupOutputError.value)
      const res = await api.aupPreflight(payload)
      if (version !== formVersion) return
      aupPreflight.value = res
      if (mode.value === 'p1' && res.context_capacity) needsPromptCheck.value = true
      preflight.value = {
        ok: Boolean(res.ok), errors: res.errors || [], warnings: res.warnings || [],
        info: { model: payload.model, model_mode: 'aup', framework: scanResult.value?.framework || form.framework || '',
          auth_source: '服务端环境变量 AUP_API_TOKEN（不返回前端）' },
      }
    } else {
      const res = await api.preflight(payload)
      if (!disposed && version === formVersion) preflight.value = res
    }
  } catch (e) {
    if (disposed || version !== formVersion) return
    const errors = e.errors?.length ? e.errors : [e.message]
    if (legacyCloudRun.value) submitErrors.value = errors
    else preflight.value = { ok: false, errors }
  } finally {
    preflighting.value = false
    await nextTick()
    if (!disposed && version === formVersion) preflightResult.value?.scrollIntoView({ block: 'nearest' })
  }
}

async function runPromptPreview() {
  if (previewing.value) return
  previewing.value = true
  try {
    const version = formVersion
    const payload = buildP1Payload(true)
    const preview = await api.promptPreview(payload)
    if (version === formVersion) {
      promptPreview.value = preview
      if (cloudRun.value && preview.context_capacity) needsPromptCheck.value = true
    }
  } catch (e) {
    emit('toast', { type: 'error', msg: e.message })
  } finally { previewing.value = false }
}

async function submit() {
  if (submitting.value) return
  if (workspaceIssue.value) return
  submitting.value = true
  submitErrors.value = []
  try {
    // Bind this click to its own payload and preview. A later successful check
    // may clear previewDirty, but must never authorize this pending submission.
    if (identityFields.value?.groupError) throw new Error(identityFields.value.groupError)
    const version = formVersion
    const payload = currentPayload()
    const labels = {...identity.value}
    if (mode.value === 'p3') {
      if (!p3Baseline.value) throw new Error('请先选择基线实验。')
      if (!p3Preview.value) throw new Error('请先完成基线配置核对，再提交实验。')
      if (previewDirty.value) {
        const accepted = await loadInheritance()
        if (disposed) return
        if (!accepted || version !== formVersion || previewDirty.value ||
            payload.baseline_run !== p3Baseline.value || payload.runs_dir !== (props.runsDir || undefined)) {
          throw new Error('配置已变更或核对未完成，本次未启动实验。请重新确认后再提交。')
        }
      }
    }
    if (modelIssue.value) throw new Error(modelIssue.value)
    if (legacyCloudRun.value) {
      if (aupOutputError.value) throw new Error(aupOutputError.value)
      if (!aupPreflight.value?.ok || !aupPreflight.value?.confirm_token) {
        throw new Error('请先执行 AUP 只读预检并确认预计费用（预检不会启动 GPU）。')
      }
      if (!aupConfirmed.value) throw new Error('请勾选确认预计费用与云端启动风险后再提交。')
      payload.aup_confirm_token = aupPreflight.value.confirm_token
      invalidateQuote()
    }
    if (savedProfile.value && !payload.api_key) {
      await useSavedKey(savedProfile.value, payload)
      if (disposed || version !== formVersion) return
    }
    if (workspaceIssue.value) throw new Error(workspaceIssue.value)
    if (props.env.server_mode === false && (mode.value === 'p1' || p3Source.value?.organization)) payload.organization = labels
    const pending = api.startRun(payload)
    form.api_key = ''
    p3ApiKey.value = ''
    const job = await pending
    if (mode.value === 'p1') emit('draft', false)
    emit('toast', { type: 'success', msg: job.deduplicated ? '已有相同配置的活动任务，已定位到该任务。' : `任务已提交：${job.title}` })
    emit('job-started', job)
  } catch (e) {
    submitErrors.value = e.errors?.length ? e.errors : [e.message]
    emit('toast', { type: 'error', msg: e.message })
  } finally { submitting.value = false }
}

async function refreshAupStatus(probe = false) {
  if (probe) aupProbing.value = true
  try {
    aupStatus.value = await api.aupStatus(Boolean(probe))
  } catch (e) {
    if (probe) emit('toast', { type: 'error', msg: e.message })
    if (!aupStatus.value) {
      aupStatus.value = { mode: 'disabled', enabled: false, ready: false, token_configured: false,
        message: e.message, connection: { checked: false, connected: false, error: '' }, resource: null }
    }
  } finally {
    if (probe) aupProbing.value = false
  }
}
async function probeAup() {
  await refreshAupStatus(true)
  if (aupStatus.value?.connection?.connected) {
    emit('toast', { type: 'success', msg: 'AUP 只读检测完成：已连接（未启动 GPU、未消耗积分）' })
  } else {
    emit('toast', { type: 'error', msg: aupStatus.value?.connection?.error || aupStatus.value?.message || 'AUP 只读检测失败' })
  }
}

watch(() => form.model_mode, mode => {
  form.retry_invalid_reply = false
  form.api_key = ''
  form.api_key_env = ''
  form.api_auth = mode === 'local' ? 'none' : 'bearer'
  if (mode === 'local') {
    form.local_protocol = 'chat-completions'
    form.model_retries = 0
    form.retry_ambiguous = false
  }
}, {flush:'sync'})
watch(() => [form.api_endpoint, form.api_auth, form.api_protocol, form.api_mapping], () => {
  if (form.model_mode === 'api') {
    form.api_key_env = ''
    form.api_headers_text = ''
  }
}, { flush: 'sync' })
watch(() => [form.local_protocol, form.local_endpoint, form.api_auth], () => {
  if (form.model_mode === 'local') {
    form.api_key_env = ''
  }
}, {flush:'sync'})
watch(() => [props.runsDir, form.model, form.local_endpoint, form.local_protocol, form.api_endpoint, form.api_protocol, form.api_mapping, form.api_auth, form.api_key_env], () => { form.api_key = '' }, { flush: 'sync' })
// A changed target invalidates quotes, never the user's spending limit.
watch(() => [props.runsDir, form.model_mode, form.model, form.local_endpoint, form.local_protocol, form.api_endpoint, form.api_protocol, form.api_mapping, form.api_auth, form.api_key_env], () => {
  form.priceCurrency = form.priceIn = form.priceOut = ''
}, { flush: 'sync' })
// AUP owns a separate registered budget while ModelLimits is unmounted.
let nonCloudWindow = null
watch(() => form.model_mode, (m, previous) => {
  if (m !== 'api') { form.api_key = ''; form.api_mapping = null; form.api_protocol = '' }
  aupPreflight.value = null
  aupConfirmed.value = false
  preflight.value = null
  if (m === 'aup') {
    nonCloudWindow = requestLimits.value?.windowForNextModel() ?? null
    form.model = ''
    form.api_key = ''
    aupSelectedKey.value = cloudProfiles.value.find(item => item.key === presetId.value)?.key || ''
    presetId.value = ''
    aupTaskModels.value = { items: [], unavailable_models: [], warnings: [] }
    if (!isAupProfileId(picked.value)) onAupTaskModelChange()
    form.stream = false
    form.aup_batch_mode = 'merged'
    refreshAttendedSession()
    refreshAupStatus(false)
    refreshTaskModels()
  } else if (previous === 'aup') {
    registryLoad++
    aupTaskModelsLoading.value = false
    aupSelectedKey.value = ''
    form.model = ''
    form.context_window = nonCloudWindow
    form.max_tokens = 4096
    form.max_prompt_chars = 60000
    form.aup_max_credits = ''
    form.stream = !streamRestriction.value
    refreshTaskModels(false)
  } else if (selectedPreset.value?.model_mode !== m) {
    presetId.value = ''
  }
})

let formVersion = 0
function invalidateQuote() {
  formVersion++
  appliedCeiling.value = null
  aupPreflight.value = null
  aupConfirmed.value = false
  preflight.value = null
  promptPreview.value = null
}
watch([form, draftOnly, mode, p3Baseline, p3ApiKey, p3Checked, p3Values, p3AutoContext, depthRefresh, p3Strict, p3Expected, p3Variant, () => props.runsDir],
  invalidateQuote, { deep: true, flush: 'sync' })
// Returning from the model manager can replace the session without changing form.model.
watch(() => {
  if (!attendedCloudRun.value || !attendedReady.value) return ''
  const { session_id, repo, commit, dtype, context_limit } = attendedSession.value
  return JSON.stringify([session_id, repo, commit, dtype, context_limit])
}, invalidateQuote, { flush: 'sync' })

// Recalculate only untouched defaults. Never rewrite a user's manual output.
watch([timeBudget, () => form.context_window, aupOutputCap], () => {
  if (mode.value !== 'p1' || !legacyCloudRun.value || manualOutput.value || !timeBudget.value) return
  const cap = Math.min(aupOutputCap.value, timeBudget.value.tokens, form.context_window - 1)
  if (cap > 0 && cap !== form.aup_max_new_tokens) {
    form.aup_max_new_tokens = cap
    form.max_tokens = cap
  }
})
const showEnvironment=ref(false)
function detachAup(){
  if(chosen()===picked.value)choose('')
  picked.value=''
  presetId.value=''
  appliedDefaults.value=null
  tune.value=false
  detachedAup.value='所选 AUP 档案已移除，请重新选择模型。'
  invalidateQuote()
}
async function pickSaved(){
  const id=picked.value
  detachedAup.value=''
  tune.value=false
  form.api_key=''
  appliedIdentity.value=''
  appliedDefaults.value=null
  if(!id){presetId.value='';choose('');return}
  if(isAupProfileId(id)){
    if(!selectedAup.value){detachAup();return}
    presetId.value=''
    invalidateQuote()
    if(form.model_mode==='aup')refreshAttendedSession()
    form.model_mode='aup'
    await nextTick()
    if (disposed || pausedSelection || picked.value!==id) return
    applyAupDefaults(false)
  }else{
    const p=presetOptions.value.find(x=>x.id===id)
    if(!p)return
    if(form.model_mode==='aup'){form.model_mode=p.model_mode;await nextTick()}
    presetId.value=id;applyPreset()
  }
  choose(id)
}
let pausedSelection = null

// Carry only the project and model identity into a fresh form. Never copy
// request parameters, temporary credentials, previews or consent.
function nextExperiment() {
  const saved = chosen()
  const profile = pausedSelection && saved !== pausedSelection.id ? saved : picked.value
  const directory = form.project_dir
  const context = {
    directory, profile, scan: scanResult.value,
    imported: imported.value?.project_dir === directory ? imported.value : null,
    destination: profile && profile === presetId.value ? appliedIdentity.value : '',
  }
  if (!profile) {
    const { model_mode, model, local_endpoint, local_protocol, api_endpoint, api_protocol, api_auth } = form
    if (model_mode === 'aup') {
      context.detachedAup = detachedAup.value
      context.registryKey = aupSelectedKey.value
      context.manualModel = { model_mode, stream: false, aup_batch_mode: 'merged' }
    } else if (model_mode === 'local') {
      context.manualModel = { model_mode, model, local_endpoint, local_protocol, api_auth, model_retries: 0 }
    } else {
      context.manualModel = { model_mode, model, api_endpoint, api_protocol, api_auth }
    }
  }
  return context
}
defineExpose({ projectBusy, nextExperiment })

const cloudTime=inject(cloudTimeKey,null)
if(cloudTime?.modelIdentity)watch(cloudTime.modelIdentity,()=>{
  if(!pausedSelection && !disposed && mode.value==='p1')refreshAttendedSession()
})
function refreshModelChoices(){
  if(disposed || pausedSelection || mode.value!=='p1' || document.hidden)return
  refreshActiveProfile({key:aupProfileKey})
  refreshAttendedSession()
}
function refreshActiveProfile(event) {
  if (pausedSelection || disposed) return
  if (mode.value === 'p3'){
    if(!event?.key || event.key===aupProfileKey)refreshP3Profiles()
    return
  }
  if (!event?.key || event.key===aupProfileKey) {
    aupProfiles.value=readAupProfiles()
    if (isAupProfileId(picked.value)) {
      if(!selectedAup.value){detachAup();return}
      applyAupDefaults(true)
      if (aupProfileBlock.value) invalidateQuote()
    }
  }
  if (!picked.value || isAupProfileId(picked.value)) return
  if (event && event.key && event.key !== 'utt_model_profiles_v32') return
  readPresets()
  if (!selectedPreset.value) {
    form.api_key = form.api_key_env = form.api_headers_text = form.model = ''
    form.api_endpoint = form.local_endpoint = picked.value = presetId.value = ''
    form.api_mapping = null
    appliedIdentity.value = ''
    appliedDefaults.value = null
    return
  }
  if (targetPending.value) {
    form.api_key = ''
    invalidateQuote()
    return
  }
  setGeneration(selectedPreset.value, true)
}
function stopModelUpdates(){
  sessionRead++
  window.removeEventListener('storage', refreshActiveProfile)
  window.removeEventListener('focus',refreshModelChoices)
  window.removeEventListener('pageshow',refreshModelChoices)
  document.removeEventListener('visibilitychange',refreshModelChoices)
}
onBeforeUnmount(stopModelUpdates)
onDeactivated(() => {
  stopModelUpdates()
  pausedSelection = { id: chosen() }
  showEnvironment.value = false
  repoConsent.value = false
  form.api_key = ''
  p3ApiKey.value = ''
  form.aup_allow_model_download = false
  submitErrors.value = []
  invalidateQuote()
  if (p3Preview.value) previewDirty.value = true
})
onPageActive(async () => {
  // The model manager can update browser profiles while this page is inactive.
  // Only a new selection or an edited profile should replace hand-tuned values.
  const previous = pausedSelection
  pausedSelection = null
  window.addEventListener('storage', refreshActiveProfile)
  if(mode.value==='p3'){
    refreshP3Profiles()
    refreshAttendedSession()
    return
  }
  window.addEventListener('focus',refreshModelChoices)
  window.addEventListener('pageshow',refreshModelChoices)
  document.addEventListener('visibilitychange',refreshModelChoices)
  readPresets()
  if (previous) refreshActiveProfile()
  else aupProfiles.value=readAupProfiles()
  let saved = !previous && initial ? initial.profile : chosen()
  if(saved==='@active'){
    await refreshAttendedSession()
    if(disposed || pausedSelection || chosen()!==saved)return
    saved=profileForSession(aupProfiles.value,attendedSession.value)?.id || ''
  }else refreshAttendedSession()
  if (isAupProfileId(saved) && !aupProfiles.value.some(p => p.id === saved)) {
    if (!previous && initial) {
      picked.value = saved
      form.model_mode = 'aup'
      detachAup()
      return
    }
    saved = ''
  }
  const apply = !previous || saved !== previous.id && saved !== picked.value
  if(isAupProfileId(saved)){
    if(apply || !picked.value){picked.value=saved;await pickSaved()}
  }else{
    const p=apply && (presetOptions.value.find(x=>x.id===saved) ||
      (!initial&&!previous&&!saved&&!chosen()&&!aupProfiles.value.length&&presetOptions.value.length===1?presetOptions.value[0]:null))
    if (p && (p.model_mode !== 'local' || p.local_protocol)) {
      picked.value = p.id
      if (!previous && initial?.destination && initial.destination !== destination(p)) {
        // Resetting the experiment is not consent to use a changed service or key.
        presetId.value = p.id
        appliedIdentity.value = initial.destination
        form.model_mode = p.model_mode
      } else await pickSaved()
    }
  }
  if (form.model_mode === 'aup') refreshAupStatus(false)
  refreshTaskModels(form.model_mode === 'aup')
})
</script>
