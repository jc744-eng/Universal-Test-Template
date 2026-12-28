<template>
 <div class="manager">
   <div class="v4-title">
     <div><h1>模型管理</h1><p class="model-intro">{{panel==='aup'?'先连接 AUP，再配置模型和生成参数。':'实践 1 和实践 2 可沿用模型档案，实践 3 可单独调整参数。'}}</p></div>
     <button class="btn btn-primary" aria-haspopup="dialog" @click="newModel" title="新建 AUP 云端、本地模型或外部 API 档案">
       <UiIcon name="plus"/>新建模型
     </button>
   </div>
   <div class="v4-tiles model-sources" role="group" aria-label="模型来源">
    <button v-for="entry in sources" :key="entry.id" class="v4-tile" :aria-pressed="panel===entry.id" :class="{picked:panel===entry.id}" @click="selectPanel(entry.id)">
      <span class="v4-icon"><UiIcon :name="entry.icon" /></span>
      <span><b>{{entry.label}}</b><small>{{entry.id==='aup'?(liveLabel||(aupProfiles.length ? aupProfiles.length+' 个参数档案' : '环境与云端模型')): allProfiles.filter(x=>x.model_mode===entry.id).length+' 个档案'}}</small></span>
    </button>
   </div>
   <CloudPanel ref="cloud" v-show="panel==='aup'" :visible="(panel==='aup'||editingAup)&&!loading" :editing-aup="editingAup" :runs-dir="runsDir" :experiments="experiments" :clock-request="cloudRequest"
     :profiles="aupProfiles" :profile-id="active" @selection="active=$event" @configure="configureAup" @navigate="emit('navigate',$event)" @refresh="emit('refresh')">
    <template #profiles>
      <section v-if="aupProfiles.length" class="aup-profiles" aria-label="AUP 参数档案" data-testid="aup-profiles">
        <div class="aup-profiles-header"><strong>AUP 参数档案</strong><span class="muted small">保存在本浏览器 · {{aupProfiles.length}} 个</span></div>
        <div v-for="p in aupProfiles" :key="p.id" class="aup-item" :class="{selected:active===p.id}">
          <div class="aup-description">
            <div><b>{{p.label}}</b>
              <span v-if="isLoaded(p)" class="pill pill-success">模型已加载</span>
              <span v-if="active===p.id" class="pill pill-primary">已选择</span>
            </div>
            <div class="mono small muted">{{p.repo}} · <span :title="p.ref">{{shortVersion(p.ref)}}</span> · {{precision(p.dtype)}} · {{p.retain?'保留到 UTT-Models':'不另存副本'}}</div>
            <span class="small">温度 {{p.temperature}} · 最大输出 {{p.max_tokens}} · 总上下文 {{p.context_window ?? '模型上限'}} · 提示词 {{p.max_prompt_chars}} 字符</span>
          </div>
          <div class="btn-row">
            <button class="btn btn-sm btn-primary" type="button" :disabled="!isLoaded(p)&&!cloud?.canApplyProfile"
              @click="useAup(p)">{{isLoaded(p)?'用于实践 1':cloud?.lab?'选择并预检':'选用档案'}}</button>
            <button class="btn btn-sm" type="button" @click="editAup(p)">编辑</button>
            <button class="btn btn-sm" type="button" @click="editAup(p,true)">复制</button>
            <button class="btn btn-sm btn-danger" type="button" @click="removeAup(p)">删除</button>
          </div>
        </div>
        <div class="small muted" v-if="cloud?.session?.ready">可直接编辑参数。切换模型、版本或精度前，请先卸载当前模型。</div>
      </section>
    </template>
   </CloudPanel>
   <div v-if="['api','local'].includes(panel)" class="card">
    <div class="card-header"><h3>{{panel==='api'?'外部 API':'本地模型'}}</h3></div>
    <div v-if="error" class="alert alert-danger">{{error}}</div>
      <details v-if="savedExamples.length" class="advanced">
        <summary>已停用的浏览器示例档案（{{ savedExamples.length }}）</summary>
        <div v-for="item in savedExamples" :key="item.id" class="list-row">
          <span>{{ item.label }} · 该档案使用示例地址，无法提交实验。</span>
          <button class="btn btn-sm" @click="removeCustom(item.id)">删除</button>
        </div>
      </details>
      <div class="model-profile-grid">
        <div v-for="p in shown" :key="p.id" class="model-profile-card" :class="{current:active===p.id}">
          <div class="list-row">
            <div style="min-width:0">
              <strong>{{ p.label }}</strong>
              <span class="pill" :class="p.model_mode === 'local' ? 'pill-success' : 'pill-primary'" style="margin-left:6px">
                {{ p.model_mode === 'local' ? '本地模型' : '外部 API' }}
              </span>
              <span v-if="p.is_custom" class="pill pill-muted" style="margin-left:4px">浏览器档案</span>
              <span v-else class="pill pill-muted" style="margin-left:4px">预设档案</span>
              <span v-if="p.is_custom && p.savedKeyId" class="pill pill-success" data-testid="saved-key">•••••••• 已保存</span>
              <div class="muted small mono text-break">{{ p.model || '未设置模型 ID' }}</div>
            </div>
            <div class="btn-row">
              <button class="btn btn-sm btn-primary" :disabled="p.model_mode==='local'&&!p.local_protocol" @click="useModel(p.id)">{{active===p.id?'进入实践 1':'使用此模型'}}</button>
              <button type="button" class="btn btn-sm" :disabled="saving || probing" @click="prepareTest(p)">测试连接</button>
              <button v-if="p.is_custom" class="btn btn-sm" :disabled="saving" @click="loadDraft(p, false)">编辑</button>
              <button class="btn btn-sm" :disabled="saving" @click="loadDraft(p, true)">复制</button>
              <button v-if="p.is_custom" :disabled="saving" class="btn btn-sm btn-danger" @click="removeCustom(p.id)">删除</button>
            </div>
          </div>
          <div v-if="lastTest?.id === p.id" class="probe-result small" :class="{failed: !lastTest.ok}" role="status">{{ lastTest.text }}</div>
          <details class="v4-extra"><summary>接口与能力</summary>
          <div class="small" style="margin-top:8px">
            <div><span class="muted">接口：</span><span class="mono text-break">{{ p.endpoint || '—' }}</span></div>
            <div><span class="muted">上下文/输出：</span>{{ p.context_window ?? '未设置' }} / {{ p.max_tokens ?? '默认' }} tokens · 提示词 {{ p.max_prompt_chars ?? '未设置' }} 字符 · temperature {{ p.temperature ?? 0 }}</div>
          </div>
          <div v-if="p.model_mode === 'local'" class="small">
            {{ p.local_protocol ? p.local_protocol + ' · ' + p.api_auth : '旧档案 · 编辑并确认推理协议后再使用' }}
          </div>
          <template v-if="p.model_mode === 'api'">
            <div class="small">认证头 · {{ p.api_auth === 'bearer' ? 'Authorization · Bearer（无密钥时免认证）' : p.api_auth }}</div>
            <ApiCredentials :prefix="'profile-' + p.id" v-model:name="p.credentials.name" :saved="!!p.savedKeyId"
              v-model:secret="p.credentials.secret" :editable="p.is_custom" :original="p.api_key_env || ''"
              @persist="persistEnvName(p)" />
            <div v-if="p.api_mapping" class="field-hint">自定义 JSON · 非流式 · 无目录查询</div>
            <div v-else-if="p.api_protocol === 'anthropic-messages' || p.api_protocol === 'gemini-generate-content'" class="field-hint">{{ p.api_protocol }} 原生协议 · 非流式 · 无目录查询</div>
            <ModelConnection v-else :test-id="'api-connection-' + p.id" :endpoint="p.endpoint" :model="p.model"
              :auth="p.api_auth" :env-name="p.credentials.name" :saved-profile="desktop && p.is_custom && p.savedKeyId ? p : null" :temporary-key="p.credentials.secret" @consumed="p.credentials.secret = ''" />
          </template>
          <ModelConnection v-else-if="p.model_mode === 'local'" local :test-id="'local-connection-' + p.id"
            :endpoint="p.endpoint" :model="p.model" />
          <details class="advanced">
            <summary>参数支持情况</summary>
            <div class="tool-status" style="margin-top:8px">
            <span v-for="cap in capabilityBadges(p)" :key="cap.key" class="pill" :class="cap.ok ? 'pill-success' : 'pill-warning'">
              {{ cap.label }}：{{ cap.ok ? '声明支持' : '声明不支持' }}
            </span>
          </div>
          </details>
          </details>
        </div>
      </div>
      <div v-if="!shown.length && !loading" class="model-empty">
        <UiIcon :name="panel==='api'?'connect':'models'"/>
        <strong>还没有{{panel==='api'?'外部 API':'本地模型'}}档案</strong>
        <p>点击右上角「新建模型」，{{panel==='api'?'填写完整接口地址和模型 ID，再选择密钥来源。':'填写正在运行的本机服务地址，并选择对应的推理协议。'}}</p>
      </div>
    </div>

    <el-dialog v-model="editing" class="model-editor" width="min(860px, 94vw)"
      :title="editingId ? '编辑模型' : '新建模型'" align-center append-to-body destroy-on-close
      :close-on-click-modal="false" :close-on-press-escape="!saving&&!cloud?.preview" :show-close="!saving"
      @closed="resetForm">
        <div class="form-grid" :class="{'aup-form':isAup}">
          <div class="field"><label for="mp-label">档案名称</label><input id="mp-label" class="input" v-model="form.label" :maxlength="isAup?120:undefined" :placeholder="isAup ? '留空使用模型名称' : form.model_mode === 'local' ? '例如 我的本地模型' : '例如 公司内网兼容接口'" /></div>
          <div class="field"><label for="mp-mode">来源分类</label>
            <select id="mp-mode" class="select" v-model="form.model_mode" :disabled="!!editingId && isAup">
              <option value="aup" v-if="!editingId || isAup">AUP 云端</option>
              <option value="api" v-if="!editingId || !isAup">外部 OpenAI 兼容 API</option>
              <option value="local" v-if="!editingId || !isAup">本地模型（本机地址）</option>
            </select>
          </div>
          <template v-if="isAup">
            <div class="aup-editor-info">
              <div class="aup-notice">
                <div class="aup-profiles-header"><UiIcon name="cloud"/><strong>{{aupStatus}}</strong></div>
                <span>档案仅存于本浏览器。保存不会开机或下载权重。</span>
              </div>
              <select v-if="aupChoices.length" id="mp-aup-choice" class="select" aria-label="选择 AUP 模型" @change="pickAupChoice">
                <option value="">选择已加载、云端已有或已收藏的模型</option>
                <option v-for="(item,index) in aupChoices" :key="index" :value="index">{{item.source}} · {{item.repo}} · {{shortVersion(item.ref)}} · {{precision(item.dtype)}}</option>
              </select>
              <button v-if="oldBookmark" type="button" class="btn btn-sm aup-forget" @click="cloud.removeBookmark(oldBookmark)">移除此旧收藏</button>
              <CloudStorage v-if="cloud?.fileAccess" :catalog="cloud.catalog" :busy="!!cloud.busy" :loaded="!!cloud.session.ready"
                :issue="cloud.catalogIssue" :status="cloud.busy||cloud.fileStatus" :preview="cloud.preview"
                @scan="cloud.scan()" @match="matchLegacy" @remove="cloud.deleteVersion($event)"
                @dismiss="cloud.dismissPreview()" @confirm="cloud.confirmDeletion($event)"/>
              <div v-if="draftLegacy" class="aup-match">
                <span>旧缓存 {{draftLegacy.location}} · 保存并预检时核对完整编号。</span>
                <button type="button" class="btn btn-sm" @click="draftLegacy=null">取消匹配</button>
              </div>
            </div>
            <div class="field" style="grid-column:1/-1">
              <label for="mp-model">Hugging Face 模型 ID <small class="muted">支持公开的标准 Safetensors 模型</small></label>
              <input id="mp-model" class="input" v-model.trim="form.model" placeholder="组织名/模型名，或粘贴模型主页链接" @paste="pasteAup" autocomplete="off"
                :aria-invalid="!!form.model && !!identityIssue" :aria-describedby="form.model && identityIssue ? 'mp-aup-id-hint' : undefined" />
              <small v-if="form.model && identityIssue" id="mp-aup-id-hint" class="probe-error">{{identityIssue}}</small>
            </div>
            <div class="field"><label for="mp-aup-ref">版本或提交号</label>
              <input id="mp-aup-ref" class="input" v-model.trim="form.ref" placeholder="main" autocomplete="off" />
            </div>
            <div class="field"><label for="mp-aup-dtype">加载精度</label>
              <select id="mp-aup-dtype" class="select" v-model="form.dtype">
                <option value="bfloat16">BF16</option><option value="float16">FP16</option>
              </select>
            </div>
            <div class="aup-storage">
              <label class="checkbox-row"><input id="mp-aup-retain" type="checkbox" v-model="form.retain" />保留此版本到云端 UTT-Models</label>
              <small class="muted">下次加载优先复用已有文件。取消勾选不会删除文件。</small>
            </div>
            <div class="aup-generation-head"><strong>生成参数</strong>
              <span>总上下文留空沿用模型上限 · 温度 0 关闭采样</span>
            </div>
          </template>
          <template v-else>
          <div v-if="form.model_mode === 'api'" class="field" style="grid-column: 1 / -1">
            <label for="mp-protocol">接口协议</label>
            <select id="mp-protocol" class="select" v-model="form.protocol">
              <option value="chat">Chat Completions（OpenAI 兼容）</option>
              <option value="anthropic-messages">Anthropic Messages（/v1/messages，非流式）</option>
              <option value="gemini-generate-content">Google Gemini 原生（:generateContent，非流式）</option>
              <option value="json">自定义 HTTP · JSON POST（非流式）</option>
            </select>
            <span class="field-hint">已有推理服务（含 AUP）可直接填写服务地址和模型 ID，无需查询目录或管理算力。仅使用模型服务专用凭据，勿填 Hub 令牌。私有签名和 SDK 需另行适配。</span>
          </div>
          <template v-if="mapped">
            <div v-for="group in ['request','response']" :key="group" style="grid-column: 1 / -1">
              <strong>{{ group === 'request' ? '请求字段' : '响应字段' }}</strong>
              <p class="field-hint">{{ group === 'request' ? '填写四个字段的路径，如 input.query。请勿填写密钥或脚本。' : '只必填正文。数组序号从 0 开始，如 answers.0.text。用量留空表示未知。' }}</p>
              <div class="form-grid">
                <div v-for="(label, key) in fieldNames[group]" :key="key" class="field">
                  <label :for="'map-' + group + '-' + key">{{ label }}</label>
                  <input class="input" :id="'map-' + group + '-' + key" v-model.trim="form.paths[group][key]" maxlength="256" autocomplete="off" />
                </div>
              </div>
            </div>
          </template>
          <template v-if="form.model_mode === 'local'">
            <div class="alert alert-warning" v-if="legacy" style="grid-column:1/-1">
              旧档案未记录推理协议，原地址 {{ legacy.endpoint }}，原模型 {{ legacy.model }}。
              请核对协议、地址和认证方式。点击保存确认迁移，重置可取消。
            </div>
            <LocalInference prefix="mp" v-model:protocol="form.local_protocol" v-model:auth="form.api_auth" v-model:env="form.api_key_env" />
          </template>
          <div class="field" style="grid-column: 1 / -1"><label for="mp-endpoint">接口地址</label>
            <ModelEnvInput v-if="form.model_mode === 'api'" endpoint id="mp-endpoint" v-model="form.endpoint"
              :protocol="mapped ? 'mapped-json' : form.protocol" placeholder="填写完整接口地址或从环境变量选择" />
            <input v-else id="mp-endpoint" class="input" v-model.trim="form.endpoint" autocomplete="off"
              :placeholder="localEndpointHint(form.local_protocol)" />
            <LocalCatalog v-if="form.model_mode === 'local'" :key="catalogRevision" prefix="mp" :model="form.model"
                          :endpoint="form.endpoint" @choose="chooseInstalled" />
          </div>
          <div class="field"><label for="mp-model">模型 ID</label><input id="mp-model" class="input" v-model="form.model"
            :placeholder="form.model_mode === 'local' ? '从列表选择或手动输入完整名称' : '模型名称（不要填 API Key）'" /></div>
          <div v-if="form.model_mode === 'api'" class="field">
            <label for="mp-auth">认证头</label>
            <select id="mp-auth" class="select" v-model="form.api_auth">
              <option value="bearer">Authorization · Bearer（无密钥时免认证）</option>
              <option value="x-api-key">X-API-Key</option>
              <option value="api-key">api-key</option>
              <option value="x-goog-api-key">x-goog-api-key（Google Gemini）</option>
            </select>
            <span class="field-hint">可使用密钥环境变量或直接输入 API 密钥。</span>
          </div>
          <ApiCredentials v-if="form.model_mode === 'api'" prefix="mp"
            :allow-save="allowSave" :saved="!!editorCredential" v-model:remember="remember"
            v-model:name="form.api_key_env" v-model:secret="form.api_key" />
          <div v-if="originalProfile?.savedKeyId" class="inline-row" style="grid-column:1/-1">
            <span class="field-hint">{{ !editorCredential ? '保存当前修改将移除原密钥。' : saveInput ? '留空保留原密钥，输入新密钥并保存即可替换。' : '临时输入不会替换已保存的密钥。' }}</span>
            <button v-if="editorCredential" class="btn btn-sm btn-danger" type="button" :disabled="saving" @click="forgetKey">移除密钥</button>
          </div>
          <div v-if="form.model_mode === 'api'" class="field" style="grid-column: 1 / -1">
            <label for="mp-api-headers">自定义非敏感请求头（可选，每行 Header-Name: value）</label>
            <textarea id="mp-api-headers" class="input" rows="2" v-model="form.api_headers_text"
              placeholder="例如：x-opencode-session: ses_0123456789abcdef0123456789abcdef 或 HTTP-Referer: https://your-app.example"></textarea>
            <span class="field-hint">仅限非敏感路由/标识头，禁止填写 Authorization、Cookie、API Key 等凭据（密钥请填在上方认证栏）。</span>
          </div>
          </template>
          <div class="field gen-field"><label for="mp-max-tokens" title="max_tokens">最大输出（Token）<template v-if="!isAup">max_tokens</template></label><input id="mp-max-tokens" class="input" type="number" min="1" :max="isAup?aupOutputLimit:undefined" v-model.number="form.max_tokens" /></div>
          <div class="field gen-field"><label for="mp-temp" title="temperature">采样温度<template v-if="!isAup"> temperature</template></label><TemperatureInput id="mp-temp" v-model="form.temperature" hint /></div>
          <div class="field gen-field"><label for="mp-context" title="context_window">总上下文（Token）<template v-if="!isAup">context_window</template></label>
            <input id="mp-context" class="input" type="number" min="2" :max="aupLimit || undefined" v-model.number="form.context_window"
              @input="modelLimits?.forgetWindowSource()" :placeholder="isAup?(aupLimit?'默认 '+aupLimit.toLocaleString()+' Token':'默认使用模型上限'):'可选'" />
          </div>
          <div class="field gen-field"><label for="mp-chars">提示词字符上限</label><input id="mp-chars" class="input" type="number" min="1" v-model.number="form.max_prompt_chars" /></div>
          <ModelLimits v-if="isAup" ref="modelLimits" mode="aup" :model="aupDraft.repo" :aup-ref="aupDraft.ref"
            :session-context-limit="aupLimit" :aup-source="aupInfo?.source" context-id="mp-context"
            :output="form.max_tokens" @apply-output="form.max_tokens = $event"
            :chars="form.max_prompt_chars" v-model:window-size="form.context_window">
            <template #lookup>
              <strong>Token 上限</strong>
              <button v-if="!aupInfo?.live" type="button" class="btn btn-sm" data-testid="model-read-limits"
                :disabled="readingLimit || !!identityIssue" @click="readAupLimit">{{readingLimit?'读取中…':'读取总 Token'}}</button>
              <button type="button" class="btn btn-sm" @click="focusAupContext">手动填写</button>
              <span class="small muted" v-if="!aupInfo?.live">点击读取时，仅向 Hugging Face 匿名查询此模型和版本的 config.json。</span>
              <span v-if="limitMessage" role="status" class="small muted">{{limitMessage}}</span>
              <span v-else-if="!aupLimit && !form.context_window && !readingLimit" class="small muted">读取或填入总上下文后自动计算可用输入。</span>
            </template>
          </ModelLimits>
          <ModelLimits v-else ref="modelLimits" :mode="form.model_mode" :endpoint="form.endpoint" :model="form.model"
            :protocol="mapped ? 'mapped-json' : nativeExt ? form.protocol : 'chat-completions'"
            :env-name="form.api_key_env" :auth="form.api_auth" :temporary-key="form.api_key"
            :saved-profile="editorCredential" :remembering="saveInput" @consumed="consumeEditorKey" @choose-model="form.model = $event" context-id="mp-context"
            :output="form.max_tokens" @apply-output="form.max_tokens = $event"
            :chars="form.max_prompt_chars" v-model:window-size="form.context_window" />
          <div v-if="isAup && !modelLimits?.issue && !identityIssue" class="aup-editor-foot small" aria-live="polite" :class="{'probe-error':aupError}">
            {{aupError || (isLoaded(aupDraft) ? '当前模型已加载，保存后可直接在实践 1 使用。' : '实践 1 可单独调整本轮参数，实践 3 从所选基线继承。')}}
          </div>
        </div>
        <ModelConnection v-if="form.model_mode === 'api' && !mapped && !nativeExt" test-id="api-connection-form"
          :endpoint="form.endpoint" :model="form.model" :env-name="form.api_key_env"
          :auth="form.api_auth" :temporary-key="form.api_key" :saved-profile="editorCredential" :remembering="saveInput" @consumed="consumeEditorKey" />
        <div v-else-if="nativeExt" class="field-hint" style="margin:8px 0">
          {{ form.protocol }} 原生协议不查询 OpenAI 模型目录，请手动填入完整接口地址与模型 ID。
        </div>
        <div v-if="!mapped && !isAup" class="capability-toggle-row">
          <label v-for="cap in capabilityOptions" :key="cap.key" class="checkbox-row">
            <input type="checkbox" :disabled="fixedStreamOption(cap.key)"
              :checked="!fixedStreamOption(cap.key) && form.capabilities[cap.key]"
              @change="form.capabilities[cap.key] = $event.target.checked" />
            <span>{{ cap.label }}</span>
          </label>
        </div>
        <p v-if="!mapped && protocolStreamReason" class="field-hint">{{ protocolStreamReason }}</p>
        <div v-if="saveReport && (!saveReport.ok || saveReport.warnings?.length || saveReport.parameter_adjustments?.length)" ref="reportPanel"
          class="simulation-box" :class="saveReport.ok ? 'ok' : 'bad'" style="margin-top:10px" :role="saveReport.ok ? 'status' : 'alert'">
          <strong v-if="!saveReport.ok">配置未保存，请检查以下内容</strong>
          <ul v-if="(saveReport.errors || []).length" class="plain-list small">
            <li v-for="(er, i) in saveReport.errors" :key="i">{{ er }}</li>
          </ul>
          <ul v-if="(saveReport.warnings || []).length" class="plain-list small warn-list">
            <li v-for="(w, i) in saveReport.warnings" :key="i">{{ w }}</li>
          </ul>
          <div v-if="(saveReport.parameter_adjustments || []).length" class="small">
            <div v-for="(adj, i) in saveReport.parameter_adjustments" :key="i">{{ adj.parameter }} → {{ adj.action }}：{{ adj.reason }}</div>
          </div>
        </div>
        <div v-if="!isAup" class="muted small" style="margin-top:12px">
          档案仅保存在当前浏览器。<span v-if="form.model_mode === 'api' && allowSave">测试连接不会保存密钥。清除本站数据会删除档案和已保存的密钥。</span>
        </div>
      <template #footer>
        <div class="btn-row">
          <button class="btn" :disabled="saving" style="margin-right:auto" @click="resetEditor">重置</button>
          <button v-if="!isAup" type="button" class="btn" :disabled="saving || probing || !!temperatureIssue(form.temperature)" @click="prepareTest()">测试连接</button>
          <button class="btn" :disabled="saving" @click="editing=false">取消</button>
          <template v-if="isAup">
            <button class="btn" :class="{'btn-primary':!aupNext}" :disabled="aupBlocked" @click="saveAup(false)">{{editingId?'保存修改':'保存为浏览器档案'}}</button>
            <button v-if="aupNext" class="btn btn-primary" :disabled="aupBlocked" @click="saveAup(true)">{{aupNext}}</button>
          </template>
          <button v-else class="btn btn-primary" :disabled="saving || !!temperatureIssue(form.temperature) || modelLimits?.busy || !!modelLimits?.issue" @click="saveProfile">{{ saving ? '保存中…' : editingId ? '保存修改' : '保存为浏览器档案' }}</button>
        </div>
      </template>
    </el-dialog>
    <el-dialog v-model="testOpen" title="测试连接" width="min(460px, 94vw)" align-center append-to-body
      :close-on-click-modal="false" :close-on-press-escape="!probing" :show-close="!probing" @closed="clearTest">
      <div v-if="testConfig" class="connection-test">
        <strong class="text-break">{{ testConfig.model }}</strong>
        <div class="mono small text-break">{{ testConfig.endpoint }}</div>
        <div v-if="testResult" role="status" class="probe-result" :class="{failed: !testResult.ok}">
          {{ testResult.text }}
        </div>
        <template v-else>
          <div class="small">{{ testConfig.local_protocol || testConfig.api_protocol || (testConfig.api_mapping ? '自定义 JSON' : 'Chat Completions') }} · 非流式 · 最多输出 {{ Math.min(128, testConfig.max_tokens) }} Token</div>
          <div class="small">认证方式 · {{ testConfig.api_auth === 'none' ? '无认证' : testConfig.api_auth || 'bearer' }}{{ testKey ? ' · 使用输入的密钥' : testConfig.api_key_env ? ' · ' + testConfig.api_key_env : testProfile ? ' · 使用已保存密钥' : '' }}</div>
          <label v-if="testConfig.api_auth !== 'none'" class="field">临时密钥（可选）
            <input class="input" v-model="testKey" type="password" autocomplete="off" :disabled="probing"
              :placeholder="testConfig.api_key_env ? '留空使用 ' + testConfig.api_key_env : testProfile ? '留空使用已保存密钥' : '仅本次使用，不保存'" />
          </label>
          <div class="alert alert-warning small">将向以上接口发送一次「Reply only with OK.」，可能加载模型、消耗额度或计费。不会发送项目源码，不会自动重试。</div>
        </template>
      </div>
      <template #footer>
        <button class="btn" :disabled="probing" @click="testOpen=false">{{ testResult ? '关闭' : '取消' }}</button>
        <button v-if="!testResult" type="button" class="btn btn-primary" :disabled="probing" @click="runTest">{{ probing ? '测试中…' : '确认测试' }}</button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, onBeforeUnmount, reactive, ref, watch } from 'vue'
import LocalInference from './LocalInference.vue'
import LocalCatalog from './LocalCatalog.vue'
import { api } from '../api'
import ModelConnection from './ModelConnection.vue'
import ModelLimits from './ModelLimits.vue'
import ApiCredentials from './ApiCredentials.vue'
import ModelEnvInput from './ModelEnvInput.vue'
import {
  loadCustomProfiles, sanitizeProfile, saveCustomProfiles, isExampleProfile,
  localEndpointHint, parseHeadersText, formatHeadersText, streamDisabledReason,
} from '../utils/modelProfiles'

import UiIcon from './UiIcon.vue'
import CloudPanel from './CloudPanel.vue'
import CloudStorage from './CloudStorage.vue'
import TemperatureInput from './TemperatureInput.vue'
import {temperatureIssue} from '../utils/generation'
import {choiceIssue,repositoryFromLink} from '../cloudDisplay'
import {aupProfileKey,aupGeneration,aupMaxOutput,aupProfileIssue,isAupProfileId,readAupProfiles,replaceAupProfile,sameAupVersion} from '../utils/aupProfiles'
import {knownAupLimit,readAupConfig} from '../utils/aupTokenLimits'
import {chosen,choose,liveLabel} from '../selection'
import { canRememberKeys, matchingKey, rememberKey, removeKey, useSavedKey } from '../utils/browserKeys'
const props = defineProps({runsDir:String,experiments:Array,desktop:Boolean,cloudRequest:Number})
const allowSave = computed(() => props.desktop && canRememberKeys())
const remember = ref(true)
const saveInput = computed(() => allowSave.value && remember.value && form.model_mode === 'api' && !form.api_key_env.trim())
function consumeEditorKey() { if (!saveInput.value) form.api_key = '' }
const originalProfile = computed(() => customProfiles.value.find(p => p.id === editingId.value))
const editorCredential = computed(() => props.desktop && matchingKey(originalProfile.value, {
  ...form, api_protocol: nativeExt.value ? form.protocol : '', api_mapping: mapped.value
}) || null)
const testProfile = ref(null)
const emit=defineEmits(['navigate','refresh'])
const active=ref(chosen()),panel=ref('aup'),editing=ref(false)
watch(() => props.cloudRequest, value => { if (value) panel.value = 'aup' })
const cloud=ref(null)
const testOpen = ref(false), probing = ref(false), testConfig = ref(null), testKey = ref('')
const testResult = ref(null), lastTest = ref(null)
let testCard = null
function clearTest() {
  testProfile.value = null
  testConfig.value = null
  testKey.value = ''
  testResult.value = null
  testCard = null
}
function prepareTest(card) {
  if (probing.value || testOpen.value) return
  clearTest()
  let p
  try {
    p = card || formPayload()
  } catch (e) {
    editorError(e.message)
    return
  }
  if (!p.endpoint?.trim() || !p.model?.trim() || (p.model_mode === 'local' && !p.local_protocol)) {
    const message = '请先填写完整接口地址、模型 ID 并确认推理协议。'
    return card ? emitToast('error', message) : editorError(message)
  }
  testCard = card || null
  testConfig.value = {
    model_mode: p.model_mode, model: p.model.trim(), endpoint: p.endpoint.trim(),
    local_protocol: p.local_protocol, api_protocol: p.api_protocol, api_mapping: p.api_mapping,
    api_auth: p.api_auth, api_headers: p.api_headers, api_key_env: p.credentials?.name ?? p.api_key_env,
    max_tokens: p.max_tokens ?? 128, temperature: p.temperature ?? 0, capabilities: p.capabilities,
  }
  testKey.value = card ? card.credentials?.secret || '' : form.api_key
  testProfile.value = card ? (props.desktop && card.is_custom ? matchingKey(card, testConfig.value) : null) : editorCredential.value
  testOpen.value = true
}
async function runTest() {
  if (!testOpen.value || probing.value || testResult.value || !testConfig.value) return
  probing.value = true
  const payload = { ...testConfig.value, api_key: testKey.value, confirmed: true }
  testKey.value = ''
  if (testCard?.credentials) testCard.credentials.secret = ''
  if (!testCard) consumeEditorKey()
  try {
    try { await useSavedKey(testProfile.value, payload) }
    catch (e) { testResult.value = { ok: false, text: e.message }; return }
    const result = await api.testModelConnection(payload)
    testResult.value = { ok: result.ok, text: result.ok
      ? '连接成功 · ' + result.elapsed_ms + ' ms · 已收到模型回复'
      : result.message }
  } catch {
    testResult.value = { ok: false, text: '无法确认测试结果，请先核对工作台和模型服务记录。' }
  } finally {
    probing.value = false
    if (testCard) lastTest.value = { ...testResult.value, id: testCard.id }
  }
}
function selectPanel(id) {
  panel.value=id
  if(id==='aup')cloud.value?.checkSavedSite()
}
const sources=[{id:'aup',label:'AUP 云端',icon:'cloud'},{id:'local',label:'本地模型',icon:'models'},{id:'api',label:'外部 API',icon:'code'}]
const shown=computed(()=>allProfiles.value.filter(p=>p.model_mode===panel.value))
function newModel() {
  aupProfiles.value=readAupProfiles()
  resetForm()
  editing.value = true
}
function configureAup(profile) {
  if(profile?.id)editAup(profile)
  else newModel()
}
const catalogRevision = ref(0)
function resetEditor() {
  catalogRevision.value++
  if (isAupProfileId(editingId.value)) {
    const profile=aupProfiles.value.find(p=>p.id===editingId.value)
    if(profile)editAup(profile)
    return
  }
  const original = customProfiles.value.find(p => p.id === editingId.value)
  if (original) loadDraft(original, false)
  else resetForm(form.model_mode)
}
function useModel(id){choose(id);active.value=id;emit('navigate','practice-1')}
const data = ref({ profiles: [] })
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const saveReport = ref(null)
const customProfiles = ref(loadCustomProfiles())

const capabilityOptions = [
  { key: 'supports_stream', label: '支持流式 stream' },
  { key: 'supports_temperature', label: '支持 temperature' },
  { key: 'supports_stream_options', label: '支持 stream_options' },
  { key: 'returns_reasoning', label: '可能返回 reasoning 内容' },
]

const editingId = ref('')
const fieldNames = {
  request: { model: '模型 ID', prompt: '提示词', temperature: '温度', max_tokens: '输出上限' },
  response: { text: '正文', model: '返回模型 ID', finish_reason: '结束标记（stop / length）',
    confirmed_temperature: '服务端明确确认的温度（可选）', confirmed_max_tokens: '服务端确认的输出上限（可选）',
    prompt_tokens: '输入 Token', completion_tokens: '输出 Token', total_tokens: '合计 Token' },
}
const emptyPaths = () => ({ request: {}, response: {} })
const mapped = computed(() => form.model_mode === 'api' && form.protocol === 'json')
const nativeExt = computed(() => form.model_mode === 'api' && ['anthropic-messages', 'gemini-generate-content'].includes(form.protocol))
// Protocol limits affect the submitted value, without overwriting the editable Chat settings.
const protocolStreamReason = computed(() => streamDisabledReason({
  model_mode: form.model_mode, local_protocol: form.local_protocol, api_protocol: form.protocol,
}))
function fixedStreamOption(key) {
  return !!protocolStreamReason.value && (key === 'supports_stream' || key === 'supports_stream_options')
}
const modelLimits = ref(null)
const form = reactive({
  ref:'main', dtype:'bfloat16', retain:true,
  protocol: 'chat', paths: emptyPaths(),
  label: '', model_mode: 'api', local_protocol: 'chat-completions', endpoint: '', model: '', api_auth: 'bearer', api_key_env: '',
  api_headers_text: '',
  max_tokens: 4096, max_prompt_chars: 60000, temperature: 0, context_window: null, api_key: '',
  capabilities: {
    supports_stream: true, supports_temperature: true,
    supports_stream_options: true, returns_reasoning: true,
  },
})

const aupProfiles=ref(readAupProfiles())
const isAup=computed(()=>form.model_mode==='aup')
const editingAup=computed(()=>editing.value && isAup.value)
const draftLegacy=ref(null)
watch(editingAup,open=>{if(!open)draftLegacy.value=null})
watch(()=>cloud.value?.catalog,rows=>{
  if(draftLegacy.value && !rows?.models.some(row=>row.key===draftLegacy.value.key))draftLegacy.value=null
})
const shortVersion=value=>/^[0-9a-f]{40}$/i.test(value) ? value.slice(0,12) : value
const precision=value=>value==='float16'?'FP16':'BF16'
const aupDraft=computed(()=>({
  label:form.label.trim() || form.model.split('/').pop(),
  repo:form.model.trim(), ref:form.ref.trim() || 'main', dtype:form.dtype, retain:form.retain, ...aupGeneration(form)
}))
const isLoaded=p=>!!cloud.value?.session?.ready && sameAupVersion(p,cloud.value.session)
const identityIssue=computed(()=>choiceIssue(aupDraft.value))
const oldBookmark=computed(()=>cloud.value?.pinned?.find(p=>sameAupVersion(aupDraft.value,p)))
const localLimit=computed(()=>isAup.value ? knownAupLimit(aupDraft.value,cloud.value?.session) : null)
const publicLimit=ref(null),readingLimit=ref(false),limitMessage=ref('')
const aupInfo=computed(()=>localLimit.value?.live ? localLimit.value : publicLimit.value || localLimit.value)
const aupLimit=computed(()=>aupInfo.value?.context)
const aupOutputLimit=computed(()=>Math.min(aupMaxOutput,(aupLimit.value || Infinity)-1))
let configRequest
function clearLookup(){
  configRequest?.abort()
  configRequest=null
  readingLimit.value=false
  publicLimit.value=null
  limitMessage.value=''
}
watch([editing,isAup,()=>form.model,()=>form.ref,()=>localLimit.value?.live],clearLookup,{flush:'sync'})
onBeforeUnmount(clearLookup)
function focusAupContext(){
  const input=document.getElementById('mp-context')
  input?.focus()
  input?.select()
}
async function readAupLimit(){
  if(!editing.value || !isAup.value || readingLimit.value || identityIssue.value || localLimit.value?.live)return
  const request=new AbortController()
  configRequest=request
  readingLimit.value=true
  limitMessage.value=''
  const deadline=setTimeout(()=>request.abort(),15000)
  try{
    const result=await readAupConfig(aupDraft.value,request.signal)
    if(configRequest!==request)return
    if(!result || request.signal.aborted)throw Error()
    publicLimit.value=result
  }catch{
    if(configRequest===request)limitMessage.value=aupLimit.value
      ? '此次未能核实公开配置，继续使用上次已知上限。'
      : '未能读取该版本的上限，可手动填写总上下文，或等工作区预检后再查看。'
  }finally{
    clearTimeout(deadline)
    if(configRequest===request){readingLimit.value=false;configRequest=null}
  }
}
const aupError=computed(()=>isAup.value ? aupProfileIssue(aupDraft.value,aupLimit.value) : '')
const aupBlocked=computed(()=>saving.value || readingLimit.value || !!cloud.value?.preview || !!aupError.value || !!modelLimits.value?.issue)
const aupNext=computed(()=>isLoaded(aupDraft.value)?'保存并用于实践 1':
  cloud.value?.lab && cloud.value.canApplyProfile ? '保存并预检' : '')
const aupStatus=computed(()=>{
  if(draftLegacy.value)return '请核对旧缓存的模型 ID 和版本'
  const s=cloud.value?.session
  if(s?.ready)return '已加载 '+s.repo+' · '+precision(s.dtype)
  return cloud.value?.lab?'工作区已就绪，可选择已有模型或填写模型 ID':'可先配置参数，工作区就绪后再加载模型'
})
const aupChoices=computed(()=>{
  const c=cloud.value
  if(!c)return []
  const choices=[]
  function add(m,source,legacy=null){
    if(!m?.repo)return
    const p={repo:m.repo,ref:m.commit || m.ref || 'main',dtype:m.dtype || 'bfloat16',source,retain:m.retain,legacy}
    if(choiceIssue(p) || choices.some(x=>sameAupVersion(x,p)))return
    choices.push(p)
  }
  if(c.session?.active)add(c.session,c.session.ready?'已加载':'已预检')
  const rows=c.catalog?.models || []
  for(const m of rows)if(m.source!=='legacy')add({...m,retain:m.source==='workspace'},'云端已有')
  for(const m of rows)if(m.source==='legacy')add({...(m.repo?m:m.match),retain:false},m.repo?'旧缓存':'旧缓存候选',m)
  for(const m of c.pinned || [])add(m,'旧收藏')
  for(const m of aupProfiles.value)add(m,'已存档案')
  return choices
})
function setAupIdentity(model) {
  form.model=model?.repo || ''
  form.ref=model?.commit || model?.ref || 'main'
  form.dtype=model?.dtype || 'bfloat16'
}
function pickAupChoice(event) {
  if(event.target.value==='')return
  const selected=aupChoices.value[Number(event.target.value)]
  if(!selected)return
  if(selected.legacy || draftLegacy.value?.match || draftLegacy.value?.repo)draftLegacy.value=selected.legacy
  setAupIdentity(selected)
  if(typeof selected?.retain==='boolean')form.retain=selected.retain
  event.target.value=''
}
function matchLegacy(entry){
  if(!cloud.value?.fileAccess || cloud.value.modelLock || !cloud.value.catalog?.models.includes(entry))return
  draftLegacy.value=entry
  if(entry.match)setAupIdentity({...entry.match,dtype:form.dtype})
  form.retain=false
  nextTick(()=>document.getElementById('mp-model')?.focus())
}
function pasteAup(event) {
  const parsed=repositoryFromLink(event.clipboardData?.getData('text') || '')
  if(!parsed)return
  event.preventDefault()
  setAupIdentity({...parsed,dtype:form.dtype})
}
function initAup() {
  const c=cloud.value
  draftLegacy.value=c?.matching || null
  setAupIdentity(!c?.matching && (c?.session?.ready || sameAupVersion(c?.choice,c?.session)) ? c.session : c?.choice)
  Object.assign(form,{retain:c?.keep!==false,temperature:0,max_tokens:2048,max_prompt_chars:60000,context_window:null})
}
function editAup(profile,copy=false) {
  resetForm('aup')
  draftLegacy.value=null
  editingId.value=copy ? '' : profile.id
  setAupIdentity(profile)
  form.label=profile.label+(copy?' · 副本':'')
  Object.assign(form,{retain:profile.retain!==false},aupGeneration(profile))
  editing.value=true
}
function applyAup(p,proceed,legacy=null) {
  if(!isLoaded(p) && !cloud.value?.canApplyProfile)return false
  if(!isLoaded(p) && !cloud.value.applyProfile(p,proceed,legacy))return false
  active.value=p.id
  choose(p.id)
  if(isLoaded(p) && proceed)emit('navigate','practice-1')
  return true
}
function useAup(p) {
  if(!applyAup(p,true,cloud.value?.matching && active.value===p.id ? cloud.value.matching : null))return
  if(!isLoaded(p) && !cloud.value?.lab)emitToast('success','已选用档案。工作区就绪后可预检并加载。')
}
function saveAup(proceed) {
  if(!isAup.value || aupBlocked.value)return
  const id=editingId.value || '@aup:'+crypto.randomUUID()
  if(!isAupProfileId(id))return
  try {
    const p={...aupDraft.value,id}
    aupProfiles.value=replaceAupProfile(id,p)
    panel.value='aup'
    editing.value=false
    const selected=applyAup(p,proceed,draftLegacy.value)
    if(!selected && active.value===id){active.value='';choose('')}
    emitToast('success',selected?'已保存 AUP 参数档案。':'已保存档案，当前模型保持不变。')
  }catch(e){editorError(e.message)}
}
function removeAup(p) {
  if(!confirm('从浏览器移除「'+p.label+'」的参数档案？云端文件、当前运行环境和实验都会保留。'))return
  try {
    aupProfiles.value=replaceAupProfile(p.id,null)
    if(active.value===p.id)active.value=''
    if(chosen()===p.id)choose('')
    emitToast('success','已移除浏览器里的 AUP 参数档案。')
  }catch(e){emitToast('error',e.message)}
}
function refreshAupProfiles(event) {
  if(!event.key || event.key===aupProfileKey){
    aupProfiles.value=readAupProfiles()
    if(isAupProfileId(active.value)&&!aupProfiles.value.some(p=>p.id===active.value))active.value=''
  }
}
onMounted(()=>window.addEventListener('storage',refreshAupProfiles))
onBeforeUnmount(()=>window.removeEventListener('storage',refreshAupProfiles))

// Per-card, in-memory drafts are kept outside the objects sent to browser storage.
const cardDrafts = new Map()
function attachCredentials(profile) {
  if (profile.model_mode !== 'api') return profile
  if (!cardDrafts.has(profile.id)) {
    cardDrafts.set(profile.id, reactive({ name: profile.api_key_env || '', secret: '' }))
  }
  return { ...profile, credentials: cardDrafts.get(profile.id) }
}

async function persistEnvName(profile) {
  if (!profile.is_custom) return
  const name = profile.credentials.name.trim()
  try {
    if (name && profile.savedKeyId) {
      if (!confirm('改用环境变量将移除这份档案已保存的密钥，继续吗？')) return
      await removeKey(profile.savedKeyId)
    }
    customProfiles.value = saveCustomProfiles(customProfiles.value.map(item =>
      item.id === profile.id ? { ...item, api_key_env: name, savedKeyId: undefined } : item))
    emitToast('success', name ? '已保存变量名，未保存密钥。' : '已清除变量名。')
  } catch (e) {
    emitToast('error', e.message)
  }
}

const savedExamples = computed(() => customProfiles.value.filter(isExampleProfile))
const allProfiles = computed(() => {
  const server = (data.value.profiles || []).filter(p => !p.template_only).map(item => ({ ...item, is_custom: false }))
  const seen = new Set(server.map(item => item.id))
  const custom = customProfiles.value.filter(item => !seen.has(item.id)).map(item => ({
    ...item,
    is_custom: true,
    capabilities_advertised: item.capabilities,
  }))
  return [...server, ...custom].filter(p => !isExampleProfile(p)).map(attachCredentials)
})

function capabilityBadges(profile) {
  const caps = profile.capabilities_advertised || profile.capabilities || {}
  return capabilityOptions.map(cap => ({ key: cap.key, label: cap.label.replace(/（.*?）/g, ''), ok: caps[cap.key] !== false }))
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    const updated = await api.getModelProfiles()
    cardDrafts.clear()
    data.value = updated
    customProfiles.value = loadCustomProfiles()
    const p=allProfiles.value.find(x=>x.id===active.value);if(p&&!props.cloudRequest)panel.value=p.model_mode
  } catch (e) {
    error.value = e.message
  } finally {
    loading.value = false
  }
}

function formPayload() {
  const issue=temperatureIssue(form.temperature)
  if (issue) throw new Error(issue)
  const payload = {
    label: form.label, model_mode: form.model_mode, endpoint: form.endpoint,
    api_protocol: nativeExt.value ? form.protocol : undefined,
    api_headers: form.model_mode === 'api' ? parseHeadersText(form.api_headers_text) : undefined,
    api_mapping: mapped.value ? {
      request: { ...form.paths.request },
      response: Object.fromEntries(Object.entries(form.paths.response).filter(([,value]) => value)),
    } : undefined,
    profile_only: true, api_auth: form.api_auth, local_protocol: form.model_mode === 'local' ? form.local_protocol : undefined,
    model: form.model, api_key_env: form.api_key_env,
    max_prompt_chars: Number(form.max_prompt_chars), max_tokens: Number(form.max_tokens), temperature: Number(form.temperature),
    context_window: form.context_window === '' || form.context_window === null ? null : Number(form.context_window),
    capabilities: mapped.value
      ? { supports_stream: false, supports_stream_options: false, supports_temperature: true, returns_reasoning: false }
      : protocolStreamReason.value
        ? { ...form.capabilities, supports_stream: false, supports_stream_options: false }
        : { ...form.capabilities },
  }
  payload.stream = !streamDisabledReason(payload)
  return payload
}

let edit = 0
watch([form, remember], () => {
  edit++
  saveReport.value = null
}, { deep: true, flush: 'sync' })
const legacy = ref(null)
const reportPanel = ref(null)
watch(saveReport, async report => {
  if (!report || report.ok) return
  await nextTick()
  reportPanel.value?.scrollIntoView({ block: 'nearest' })
})
function editorError(message) {
  saveReport.value = { ok: false, errors: [message] }
}
watch(() => form.model_mode, mode => {
  form.api_key = ''
  form.api_key_env = ''
  form.local_protocol = 'chat-completions'
  form.api_auth = mode === 'local' ? 'none' : 'bearer'
  form.model = ''
  form.endpoint = ''
  saveReport.value=null
  if(mode==='aup')initAup()
}, { flush: 'sync' })
watch(() => [form.local_protocol, form.protocol, form.api_auth, form.endpoint], () => {
  form.api_key_env = ''
  form.api_key = ''
}, {flush:'sync'})
watch(() => [form.model, form.api_key_env], () => { form.api_key = '' }, { flush: 'sync' })

function loadDraft(profile, copy) {
  editing.value=true
  resetForm()
  const item = sanitizeProfile(profile)
  editingId.value = copy ? '' : item.id
  form.model_mode = item.model_mode
  if (item.model_mode === 'local') {
    form.local_protocol = item.local_protocol || ''
    if (!item.local_protocol) legacy.value = item
  }
  form.label = copy ? item.label + ' · 副本' : item.label
  form.protocol = item.api_mapping ? 'json' : (item.api_protocol || 'chat')
  for (const key of ['endpoint','model','api_auth','api_key_env','max_tokens','max_prompt_chars','temperature','context_window']) {
    if (item[key] != null) form[key] = item[key]
  }
  form.api_headers_text = item.model_mode === 'api' ? formatHeadersText(item.api_headers) : ''
  Object.assign(form.capabilities, item.capabilities)
  form.paths = item.api_mapping || emptyPaths()
}

function chooseInstalled(name) {
  if (!form.label.trim() || form.label === form.model) form.label = name
  form.model = name
}

async function saveProfile() {
  if (saving.value) return
  const checked = modelLimits.value?.checkedRevision(form)
  if (checked == null) return editorError(modelLimits.value?.issue || '请等待模型参数核对完成。')
  if (!form.label.trim() || !form.endpoint.trim() || !form.model.trim()) {
    editorError('请填写档案名称、接口地址和模型 ID。')
    return
  }
  saving.value = true
  try {
    const payload = formPayload()
    const secret = saveInput.value ? form.api_key.trim() : ''
    consumeEditorKey()
    saveReport.value = null
    const revision = edit
    const result = await api.simulateModel(payload)
    // Re-reading limits for the same model can invalidate the save without editing a field.
    if (revision !== edit || checked !== modelLimits.value?.checkedRevision(form))
      return editorError('模型配置或参数已更新，请核对后重新保存。')
    saveReport.value = result
    if (!result.ok) return
    const id = editingId.value || `custom-${crypto.randomUUID?.() || Date.now().toString(36)}`
    const clean = sanitizeProfile({
      id,
      label: form.label.trim(),
      model_mode: form.model_mode,
      endpoint: form.endpoint.trim(),
      model: form.model.trim(),
      api_protocol: payload.api_protocol,
      api_headers: payload.api_headers,
      api_mapping: payload.api_mapping, api_auth: form.api_auth, local_protocol: payload.local_protocol,
      api_key_env: form.api_key_env.trim(),
      max_tokens: Number(form.max_tokens), max_prompt_chars: Number(form.max_prompt_chars),
      temperature: Number(form.temperature),
      context_window: form.context_window === '' || form.context_window === null ? null : Number(form.context_window),
      capabilities: payload.capabilities,
      notes: '浏览器本地保存的配置档案（不含密钥）',
    })
    const previous = originalProfile.value?.savedKeyId
    const next = secret ? await rememberKey(clean, secret) : editorCredential.value?.savedKeyId
    try {
      if (revision !== edit || checked !== modelLimits.value?.checkedRevision(form))
        throw new Error('模型配置已变更，请核对后重新保存。')
      if (next) clean.savedKeyId = next
      customProfiles.value = saveCustomProfiles(editingId.value
        ? customProfiles.value.map(item => item.id === id ? clean : item)
        : [...customProfiles.value, clean])
    } catch (e) {
      if (secret && next) await removeKey(next)
      throw e
    }
    form.api_key = ''
    if (!editingId.value || !active.value || active.value === id) {
      active.value=id
      choose(id)
    }
    editing.value=false
    panel.value=clean.model_mode
    cardDrafts.delete(id)
    if (lastTest.value?.id === id) lastTest.value = null
    edit++
    if (previous && previous !== next) {
      try { await removeKey(previous) }
      catch { return emitToast('error','档案已更新，但未能清理旧密钥。请检查浏览器站点存储。') }
    }
    emitToast('success', next ? '已保存档案和本机密钥。' : '已保存档案。')
  } catch (e) {
    editorError(e.message)
  } finally {
    saving.value = false
  }
}

async function forgetKey() {
  const item = originalProfile.value
  if (!item?.savedKeyId || !confirm('从此浏览器移除已保存的密钥？服务商处的密钥仍然有效。')) return
  saving.value = true
  try {
    await removeKey(item.savedKeyId)
    customProfiles.value = saveCustomProfiles(customProfiles.value.map(p =>
      p.id === item.id ? { ...p, savedKeyId: undefined } : p))
    form.api_key = ''
    cardDrafts.delete(item.id)
    lastTest.value = null
    emitToast('success', '已移除本机密钥。')
  } catch (e) { editorError(e.message) }
  finally { saving.value = false }
}

async function removeCustom(id) {
  if(!confirm('移除浏览器里的连接档案及已保存的密钥，保留模型文件和实验记录。继续吗？'))return
  saving.value = true
  try {
    const key = customProfiles.value.find(p => p.id === id)?.savedKeyId
    if (key) await removeKey(key)
    customProfiles.value = saveCustomProfiles(customProfiles.value.filter(item => item.id !== id))
    if(active.value===id){choose('');active.value=''}
    cardDrafts.delete(id)
    if (editingId.value === id) resetForm()
    emitToast('success', '已删除浏览器中的模型卡片，模型文件保留。')
  } catch (e) {
    emitToast('error', e.message)
  } finally { saving.value = false }
}

function resetForm(source=panel.value) {
  if(typeof source!=='string')source=panel.value
  remember.value = true
  legacy.value = null
  edit++
  editingId.value = ''
  form.protocol = 'chat'
  form.paths = emptyPaths()
  form.label = ''
  form.model_mode = source
  form.local_protocol = 'chat-completions'
  form.endpoint = ''
  form.model = ''
  form.api_key_env = ''
  form.api_headers_text = ''
  form.api_auth = form.model_mode === 'local' ? 'none' : 'bearer'
  form.max_tokens = 4096
  form.max_prompt_chars = 60000
  form.temperature = 0
  form.context_window = null
  if(source==='aup')initAup()
  form.api_key = ''
  Object.assign(form.capabilities, {
    supports_stream: true, supports_temperature: true,
    supports_stream_options: true, returns_reasoning: true,
  })
  saveReport.value = null
}

function emitToast(type, msg) {
  window.dispatchEvent(new CustomEvent('utt-toast', { detail: { type, msg } }))
}

onMounted(load)
</script>

<style>
.el-dialog.model-editor {
  display: flex;
  flex-direction: column;
  max-height: 90dvh;
  padding: 0;
  border-radius: 16px;
  overflow: hidden;
}
.model-editor .el-dialog__header { padding: 18px 52px 16px 22px; border-bottom: 1px solid var(--border); }
.model-editor .el-dialog__title { font-weight: 650; }
.model-editor .el-dialog__headerbtn { top: 7px; right: 6px; }
.model-editor .el-dialog__body { overflow-y: auto; overscroll-behavior: contain; padding: 18px 22px; }
.model-editor .el-dialog__footer { padding: 14px 22px; border-top: 1px solid var(--border); }
.model-editor .field { min-width: 0; margin-bottom: 4px; }
.model-editor .btn { border-radius: 8px; }
@media (min-width: 680px) {
  .model-editor .form-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 679px) {
  .model-editor .el-dialog__body, .model-editor .el-dialog__footer { padding: 12px 14px; }
  .model-editor .btn { padding-inline: 10px; }
}
</style>

<style scoped>
.aup-profiles { padding:14px 22px; border-bottom:1px solid var(--border); display:grid; gap:9px; background:#fbfcff }
.aup-profiles-header,.aup-generation-head,.aup-description>div:first-child { display:flex; align-items:center; gap:7px; flex-wrap:wrap }
.aup-item { display:flex; gap:12px; justify-content:space-between; align-items:center; flex-wrap:wrap; background:white; border:1px solid var(--border); border-radius:10px; padding:12px 14px }
.aup-item.selected { border-color:#a8b7fc; background:#f5f7ff }
.aup-description { display:grid; gap:4px; min-width:0; flex:1 1 295px; overflow-wrap:anywhere }
.aup-item .btn-row { flex-wrap:wrap }
.aup-editor-info,.aup-editor-foot,.aup-generation-head,.aup-storage { grid-column:1/-1; min-width:0; overflow-wrap:anywhere }
.aup-storage { display:flex; align-items:center; flex-wrap:wrap; gap:5px 12px }
.aup-match { display:flex; align-items:center; flex-wrap:wrap; gap:6px 10px; width:100% }
.aup-storage label { margin:0 }
.aup-form { row-gap:10px }
.aup-form .field { margin-bottom:0 }
.aup-form label small { font-weight:400; padding-left:5px }
.aup-notice { display:grid; gap:5px; min-width:0; flex:1 1 325px }
.aup-forget { justify-self:start }
.aup-editor-info { display:flex; align-items:center; flex-wrap:wrap; gap:8px; padding:10px 12px; border:1px solid #d8e4fc; border-radius:10px; background:#f4f8ff; color:#284b93; font-size:13px }
.aup-editor-info .select { min-width:0; width:100%; max-width:100%; flex:1 1 300px; text-overflow:ellipsis }
.aup-generation-head { border-top:1px solid var(--border); padding-top:10px }
@media(min-width:860px) {
  .model-editor .form-grid.aup-form { grid-template-columns:repeat(4,minmax(0,1fr)) }
  .aup-form>.field:not(.gen-field) { grid-column:span 2 }
}
.aup-generation-head span { color:var(--text-secondary); font-size:12px }
.aup-editor-foot { padding:5px 0 }
@media(max-width:620px){.aup-profiles{padding:12px}.aup-item{padding:10px}.aup-item .btn-row{gap:5px}}
.probe-error { color: var(--danger); }
#mp-endpoint { min-width: 160px; flex: 1; }
#mp-installed { margin-top: 4px; }

.model-profile-grid { grid-template-columns: repeat(auto-fit, minmax(min(100%, 360px), 1fr)); }
.model-profile-card .list-row { flex-wrap: wrap; padding-inline: 0; }
.model-profile-card .btn-row { flex-wrap: wrap; max-width: 100%; }
.connection-test { display:grid; gap:12px; text-align:left; overflow-wrap:anywhere; }
.probe-result { margin-top:8px; padding:10px 12px; background:#ecfdf5; color:#047857; border-radius:8px; }
.probe-result.failed { background:#fff7ed; color:#9a3412; }
.model-profile-card button { white-space: nowrap; }
</style>
