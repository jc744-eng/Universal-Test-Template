<template>
  <section class="card deploy" data-testid="deployment">
    <header class="deploy-header">
      <div><h3 class="card-title"><UiIcon name="cloud" />本人 AUP 云端算力与模型会话</h3>
        <p>普通用户直连本人 AUP 官网：选择 CPU/GPU 查看显存、预计剩余显存与报价，在云端预检并加载公开模型 1 次，即可直接在「实践 1 / 2 / 3」测试任意本机项目。</p>
      </div>
      <el-tag :type="inferSession?.ready ? 'success' : (linkKey ? 'primary' : 'info')" effect="light" round size="large" class="tag">
        {{ own ? (inferSession?.ready ? '模型已就绪' : (linkKey ? '已连官网窗口' : '普通用户直连')) : status[record.state] || '兼容模式' }}
      </el-tag>
    </header>
    <el-steps v-if="own" :active="flowStep" finish-status="success" align-center class="cloud-steps" data-testid="cloud-flow-steps">
      <el-step title="登录官网窗口" description="仅本人登录，无令牌落盘" />
      <el-step title="同步算力与开机" description="查价限额 · 平台一键开机" />
      <el-step title="预检并加载模型" description="实测显存 · 单次加载" />
      <el-step title="三实践与停机核账" description="测试任意项目 · 两次 Stopped" />
    </el-steps>
    <section v-if="own" class="own" data-testid="project-link">
      <h4>1　连接本人 AUP 官网 · 选择 CPU / GPU 与平台内一键开机</h4>
      <p>输入你信任的 AUP 官网 HTTPS 根地址（不硬编码站点，无需复制令牌）。在独立窗口<strong>仅需完成本人登录</strong>，登录后的查价、开机、模型加载、三实践、停机与核账均可直接在当前平台完成。</p>
      <div class="actions">
        <label class="wide">AUP 站点<input type="url" placeholder="https://你的站点" autocomplete="off" v-model.trim="address" :disabled="busy || !!linkKey" @input="resetSavedProfile" @blur="checkSavedProfile"></label>
        <button class="btn btn-primary" :disabled="busy || !address" v-if="!linkKey" @click="login">{{ profileSaved && rememberLogin ? '打开官网窗口（免登录复用）' : '打开官网登录窗口' }}</button>
        <button class="btn" v-else :disabled="busy || (!!managed && !finished)" @click="endWindow">关闭专用窗口</button>
      </div>
      <div class="actions" style="margin-top:4px;gap:10px" v-if="!linkKey" data-testid="persist-login-row">
        <label class="consent" style="margin:0;flex:1;min-width:260px">
          <input type="checkbox" v-model="rememberLogin" :disabled="busy" data-testid="chk-remember-login">
          <span class="consent-text small">记住本平台专用窗口登录态（首次登录 1 次后，后续打开免重复登录；仅保存在本机独立隔离目录，不碰日常 Chrome）</span>
        </label>
        <el-tag v-if="profileSaved" type="success" effect="light" size="small" data-testid="tag-profile-saved">已记住登录态</el-tag>
        <button v-if="profileSaved" type="button" class="btn btn-sm" :disabled="busy" @click="clearSavedLogin" data-testid="btn-clear-profile">清除已保存登录态</button>
      </div>
      <div v-if="linkKey && pending" class="danger">
        上次开机结果未确认。请立即到同一官网查验、按需停机并核账。原时限过后可复核状态。
        <button class="btn" :disabled="busy" @click="reconcile">只读复核上场停机</button>
      </div>
      <p v-if="linkKey">请保持专用窗口开启。切换账号前先关闭连接。关闭窗口不会停机。</p>
      <div class="actions" v-if="linkKey && !sent && !managed">
        <button class="btn btn-primary" :disabled="busy" @click="discoverPortal" data-testid="btn-session-discover">
          {{ busy && bootBusyAction === 'discover' ? '正在同步余额与算力目录…' : '一键同步余额与可用算力' }}
        </button>
        <button class="btn" :disabled="busy" @click="lookup">{{ inventory || stale ? '刷新显存并筛选' : '读取 AUP 显存并筛选' }}</button>
        <label class="wide" v-if="inventory?.cards?.length">运行配置
          <select v-model="cardIndex" :disabled="busy || bootActive">
            <option value="">选择运行环境和显卡</option>
            <option v-for="(c,i) in inventory.cards" :key="i" :value="String(i)">环境 {{ c.resource }}　|　{{ c.name }}　|　显存 {{ c.label }}</option>
          </select>
        </label>
      </div>
      <p v-if="inventory?.cards?.length">每次使用 1 张显卡。运行环境决定可选的显卡，价格以官网报价为准。</p>
      <p v-if="inventory?.cpu_profiles?.length" class="small" data-testid="cpu-profiles-summary">
        目录同时检测到 {{ inventory.cpu_profiles.length }} 种 CPU / 内存规格（下载权重加载前亦会核验宿主机可用内存）。
      </p>
      <p v-if="selectedCard">已选 {{ selectedCard.name }} · {{ selectedCard.label }}。已按该卡筛选下方模型。<template v-if="estimate && selectedCard.capacity">预计模型占用 {{ hint(estimate) }} · <b>预计剩余显存 {{ selectedCard.capacity > estimate ? size(selectedCard.capacity - estimate) : '不足（超限）' }}</b>。</template></p>
      <section class="points" v-if="linkKey" data-testid="points">
        <header>
          <div>
            <b>积分与配置费用</b>
            <p>{{ wallet.observed ? '官网余额快照 · '+when(wallet.observed) : '登录后可查询官网余额，不会开机' }}</p>
          </div>
          <div class="balance">{{ wallet.balance ?? '—' }} <small>积分</small></div>
          <button class="btn" :disabled="busy || (!!managed && !finished)" @click="billing('points')">刷新余额与账本</button>
        </header>
        <div class="actions" v-if="selectedCard && !managed && !sent">
          <label>整场时长（分钟）<input v-model.number="minutes" type="number" min="1" max="240" step="1" :disabled="busy || bootActive"></label>
          <label>本场预算封顶（积分）<input v-model.number="bootBudget" type="number" min="1" step="1" :disabled="busy || bootActive" placeholder="例如 45" data-testid="input-boot-budget"></label>
          <button class="btn" :disabled="busy || !wholeMinutes || bootActive" @click="billing('compare')">查询所选配置价格</button>
          <button class="btn" :disabled="busy || !wholeMinutes || openBill || pending || bootActive" @click="billing('meter')">手动开机前记账</button>
        </div>
        <div v-if="selectedCard && !managed && !sent && !bootState?.lab_ready && !bootActive" class="boot-box" data-testid="attended-boot-panel">
          <label class="consent" style="margin:4px 0 10px">
            <input type="checkbox" v-model="approveBoot" :disabled="busy || openBill || pending" data-testid="chk-session-boot">
            <span class="consent-text">本人确认按当前所选配置（<b>{{ selectedCard.resource }} · {{ selectedCard.name }}</b>，<b>{{ minutes || '未填' }}</b> 分钟，封顶 <b>{{ bootBudget || '未填' }}</b> 积分）在当前平台一键开机 1 次并落盘开机前余额；已知晓如断网或站点无服务端硬封顶，须本人及时到官网核查停机。</span>
          </label>
          <div class="actions" style="margin:4px 0 0">
            <button class="btn btn-primary" :disabled="busy || !wholeMinutes || !wholeBootBudget || !approveBoot || openBill || pending" @click="bootWorkspace" data-testid="btn-session-boot">
              {{ busy && bootBusyAction === 'boot' ? '正在提交开机申请…' : '平台内一键开机并进入工作区' }}
            </button>
            <span class="small">提交前再次核对报价和官网启动按钮。若官网提示繁忙，需查价并确认后申请一次。</span>
          </div>
        </div>
        <div v-if="bootState && (bootState.phase !== 'idle' || bootState.lab_ready)" class="boot-status" :class="{danger: bootState.phase === 'uncertain' || sessionElapsedPct >= 90, warning: sessionElapsedPct >= 75 && sessionElapsedPct < 90}" data-testid="attended-boot-status" role="status">
          <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
            <div>
              <strong>工作区状态：{{ bootPhaseLabel }}</strong>
              <span v-if="bootState.message"> · {{ bootState.message }}</span>
            </div>
            <span v-if="sessionElapsedLabel" class="small" style="font-weight:600;font-variant-numeric:tabular-nums" data-testid="cloud-session-timer">
              已运行 {{ sessionElapsedLabel }} / 预估 {{ bootState.minutes || minutes || '—' }}:00
            </span>
          </div>
          <div v-if="sessionElapsedPct !== null" style="margin-top:6px">
            <el-progress :percentage="Math.min(100, sessionElapsedPct)" :status="sessionElapsedPct >= 90 ? 'exception' : (sessionElapsedPct >= 75 ? 'warning' : 'success')" :stroke-width="7" :show-text="false" />
            <div v-if="sessionElapsedPct >= 75" class="small" style="margin-top:3px;font-weight:600">
              {{ sessionElapsedPct >= 90 ? '⚠ 已接近或达到本场预估时限，请立即点下方「卸载内核并一键停机核账」避免超预算！' : '提示：已用超过 75% 预估时长，请注意控制本场实验节奏并及时停机。' }}
            </div>
          </div>
          <button v-if="bootState.phase === 'starting'" class="btn" style="margin-top:6px" :disabled="busy" @click="pollBootStatus(true)">刷新启动进度</button>
        </div>
        <p v-if="bootError" class="danger" role="alert">{{ bootError }}</p>
        <p v-if="!managed && !sent">选好运行配置和时长后查价。换配置再查可并排比较，官网表单会同步切换。查价不申请算力；点击「平台内一键开机」或手动开机均会先落盘开机前余额。</p>
        <div class="scroll" v-if="prices.length">
          <table aria-label="官网报价对比">
            <thead><tr><th>运行配置</th><th>显存</th><th>分钟</th><th>折合积分/分</th><th>预计花费</th><th>预计剩余</th><th>查价时余额</th><th>查询时间</th></tr></thead>
            <tbody><tr v-for="x in prices" :key="priceKey(x)" :class="{chosen:currentPrice(x)}">
              <td>{{ x.card.resource }} · {{ x.gpu }}<small v-if="x.blocked"> · 暂不可申请</small><small v-else-if="x.advisory_only"> · 繁忙，可手动申请</small></td>
              <td>{{ x.card.label }}</td><td>{{ x.minutes }}</td><td>{{ average(x) }}</td>
              <td><b>{{ x.cost }}</b></td><td>{{ x.cost>x.balance ? '不足 '+(x.cost-x.balance) : x.balance-x.cost }}</td><td>{{ x.balance }}</td><td>{{ when(x.observed) }}</td>
            </tr></tbody>
          </table>
          <p>按每次查询时的余额计算，均为历史快照。启动前会重新核价。</p>
        </div>
        <p v-if="billError" class="danger" role="alert">{{ billError }}</p>
        <div v-if="wallet.rows.length">
          <div class="actions">
            <b>本机积分账本 · {{ wallet.rows.length }} 场</b>
            <span>本人已核对 {{ confirmedRows.length }} 场，合计 {{ confirmedRows.length ? confirmedPoints : '—' }} 积分</span>
            <button class="btn" :disabled="busy || (!!managed && !finished)" @click="downloadBills">导出积分记录</button>
          </div>
          <div class="scroll">
            <table aria-label="本机积分账本">
              <thead><tr><th>记录时间 / 配置</th><th>预估</th><th>开机前</th><th>停机后</th><th>余额变化</th><th>本人核对实扣 / 对比关联</th></tr></thead>
              <tbody><tr v-for="x in wallet.rows" :key="x.id">
                <td>{{ when(x.created) }} · {{ x.mode==='manual' ? '手动' : (x.mode==='attended' ? '平台开机' : '自动') }}<br>{{ x.resource }} · {{ x.gpu }} · {{ x.minutes }} 分</td>
                <td>{{ x.estimate }}</td><td>{{ x.opening }}</td><td>{{ x.closing ?? '待核账' }}<div v-if="x.rechecks?.length"><small>补采 {{ x.rechecks[x.rechecks.length-1].balance }}</small></div></td>
                <td>{{ change(x.net) }}<div v-if="x.rechecks?.length"><small>补采 {{ change(x.rechecks[x.rechecks.length-1].net) }}</small></div></td>
                <td class="ledger-actions-cell">
                  <div class="ledger-actions">
                    <button class="btn btn-sm" v-if="x.closing===null" :disabled="busy || (!!managed && !finished)" @click="billing('checkout',x)">停机后核对余额</button>
                    <template v-else-if="x.declared===null">
                      <button class="btn btn-sm" :disabled="busy || (!!managed && !finished)" @click="billing('recheck',x)">补采余额</button>
                      <button class="btn btn-sm" :disabled="busy || (!!managed && !finished)" @click="billing('declare',x)">录入账单实扣</button>
                    </template>
                    <b v-else>{{ x.declared }} 积分</b>
                    <button v-if="x.closing!==null && matchingCloudExperiments(x).length" class="btn btn-sm btn-primary" :disabled="busy" @click="attachBillingRow(x)" data-testid="btn-attach-billing">
                      关联到本场云端实验（{{ matchingCloudExperiments(x).length }}）
                    </button>
                  </div>
                </td>
              </tr></tbody>
            </table>
          </div>
          <p v-if="attachMessage" role="status" style="color:#095d50;font-weight:600">{{ attachMessage }} <button class="btn" style="margin-left:8px" type="button" @click="emit('navigate', 'compare')">前往实验对比 →</button></p>
          <p>官网刚停机时可能仍显示旧余额，请先刷新官网核对。余额净减可能受其他消费、充值、退款和延迟扣费影响。仅把本人按官网账单核对的金额计入实扣合计。记录仅保存在本机，按站点和登录账号区分。</p>
        </div>
      </section>
    </section>
    <h4 v-if="own" style="margin:12px 0 4px">2　选择公开模型并核对单卡显存</h4>
    <p v-else-if="direct">兼容模式（网站直连）：适用于站点已提供的安全私有转发。先导出 Jupyter 文件，在本人 AUP 工作区的 JupyterLab 中运行，再将程序显示的回环端口安全转发到本机。禁止开放公网端口。</p>
    <p v-else>兼容模式（离线 Jupyter 文件）：将导出的 .ipynb 文件上传到本人 AUP 工作区，在 JupyterLab 中打开并运行。无需端口转发。</p>
    <div class="inventory" aria-live="polite">
      <div class="actions">
        <strong>单卡显存筛选</strong>
        <button v-if="!own && site && !channel && !final && !sent" class="btn" :disabled="busy" @click="lookup">
          {{ inventory || stale ? '刷新显存并筛选' : '读取 AUP 显存并筛选' }}
        </button>
        <button v-if="channel && !running && !final" class="btn" :disabled="busy" @click="refreshDevice">刷新工作区显存</button>
        <button v-if="(inventory || stale) && !managed && !channel && !final && !sent" class="btn" :disabled="busy" @click="forget">清除目录筛选</button>
      </div>
      <p v-if="own">连接官网并读取目录后，会自动按所选显卡容量筛选模型并计算预计剩余显存；也可直接手填 Hugging Face 模型 ID，开机进入工作区后点击下方实测预检。</p>
      <p v-else-if="site && !channel">点击后仅查询 {{ site }} 的本人身份和资源规格，不申请算力。使用本次启动指定的账号，结果保留 5 分钟。</p>
      <p v-else-if="!channel && !final">未连接账号目录。可通过 --aup-site 启用只读查询，或在网站直连配对后自动读取工作区显存。无需填写容量。</p>
      <p v-if="lookupError" class="danger">{{ lookupError }} 重新读取或清除目录筛选后可继续。</p>
      <p v-if="selectedCard">当前按 {{ selectedCard.resource }} · <b>{{ selectedCard.name }} {{ selectedCard.label }}</b> 筛选。目录最大值 {{ inventory.label }}。</p>
      <p v-else-if="inventory?.label && !channel && !final">
        Jupyter 单卡{{ inventory.incomplete ? '已识别的最大值' : '目录最大值' }}
        <b>{{ inventory.label }}</b> · 已识别 {{ inventory.known }} 种规格。
        {{ inventory.incomplete ? '部分条目信息不足。' : '' }}实际权限与库存以官网申请页为准。
      </p>
      <p v-if="channel && limit">本场单卡上限 {{ limit }} GiB</p>
      <p v-if="device">工作区单卡 {{ size(device.total) }} · 当前空闲 <b>{{ size(device.free) }}</b></p>
      <p v-if="deviceError" class="danger">{{ deviceError }}</p>
      <template v-if="automatic">
        <strong>筛选预算 {{ size(budget) }} · 预计够用 {{ counts.fit }} · 显存紧张 {{ counts.tight }} · 超限 {{ counts.over }} · 资料不足 {{ counts.unknown }}</strong>
        <p>按目录、导出限制和已测空闲值中的较低值筛选。还需核实模型版本、格式、磁盘和设备兼容性。</p>
        <button class="btn" :disabled="busy || running || final || !!sent || !!managed" @click="showAll = !showAll">{{ showAll ? '只看预计够用' : '查看全部及原因' }}</button>
      </template>
    </div>
    <fieldset class="fields" :disabled="busy || running || final || !!sent || !!managed">
      <details style="grid-column:1/-1">
        <summary>高级选项 · 进一步降低单卡预算</summary>
        <label>本次可选的单卡显存上限（GiB）
          <input v-model.trim="cap" type="text" inputmode="decimal" maxlength="11" placeholder="可留空，无法提高自动上限">
        </label>
      </details>
      <label style="grid-column:1/-1">从已登记模型或参考目录选择
        <select aria-label="选择候选模型" :value="''" @change="selectModel">
          <option value="" disabled>选择后填入仓库与版本，或在下方手填。目录仅供参考，兼容性需预检。</option>
          <option v-for="(item,i) in visible" :key="i" :value="i" :disabled="automatic && category(item) === 'over'">{{ item.label }} · {{ item.repo }} @ {{ item.ref.slice(0,12) }} · {{ hint(item.estimated_bytes) }}</option>
        </select>
      </label>
      <label>Hugging Face 模型 ID<input v-model.trim="choice.repo" placeholder="例如 Qwen/Qwen2.5-1.5B-Instruct" maxlength="193" autocomplete="off"></label>
      <label>版本或提交号<input v-model.trim="choice.ref" placeholder="分支或提交号" maxlength="96"></label>
      <label>加载精度<select v-model="choice.dtype"><option value="bfloat16">BF16</option><option value="float16">FP16</option></select></label>
      <label v-if="!own">实验时限（秒）<input type="number" min="150" max="600" step="1" v-model.number="choice.seconds"></label>
    </fieldset>
    <p v-if="automatic && !counts.fit && !showAll" class="warning">没有余量充足且信息完整的候选。可查看全部及原因，或在工作区预检其他模型。</p>
    <p v-if="budget === 0" class="danger">工作区没有空闲显存，请释放后刷新。</p>
    <div v-if="!record.memory || !matches || !capValid || overExport" class="memory" aria-live="polite">
      <strong v-if="!capValid" class="danger">显存上限须为正数，最多三位小数。</strong>
      <strong v-else-if="overExport" class="danger">本场上限不能清空或超过导出值 {{ record.exported_limit }} GiB。</strong>
      <strong v-else-if="estimate" :class="{danger:overEstimate || tight(estimate)}">目录参考 · {{ hint(estimate) }}<template v-if="selectedCard?.capacity"> · 预计剩余显存 {{ selectedCard.capacity > estimate ? size(selectedCard.capacity - estimate) : '不足（超限）' }}</template></strong>
      <strong v-else>{{ choice.repo ? '缺少该版本的显存估算，请在下方工作区实测预检' : '按单卡容量筛选模型' }}</strong>
      <p>只看单卡显存，不计系统内存或多卡总和。实际下载前会在你的 GPU 工作区内实测空闲显存与宿主机内存。</p>
      <el-alert v-if="smallModelCaution" type="warning" :closable="false" show-icon style="margin-top:8px" data-testid="small-model-caution"
        title="轻量验证档提示（<4B 小参数模型）"
        :description="smallModelCaution" />
    </div>
    <section v-if="own" class="receipt" data-testid="attended-inference-session" style="margin:6px 0">
      <h4>3　启动云端推理会话（供「实践 1 / 2 / 3」直接测试任意本机项目）</h4>
      <p v-if="!linkKey">请先在上方「步骤 1」打开官网登录窗口并在本人 AUP 开启 GPU 工作区（进入 JupyterLab），再在「步骤 2」填好模型 ID。</p>
      <p v-else>在官网开机进入本人 JupyterLab 后，点「1. 预检真实显存与模型」（不下载权重）；核对剩余显存后勾选确认并下载加载 1 次，即可直接去<strong>「实践 1 / 2 / 3」</strong>选择「模型来源 = AUP 云端 GPU」测试任意本机项目。</p>
      <div class="actions">
        <button class="btn" :disabled="busy || !linkKey || !choice.repo" @click="prepareInferSession" data-testid="btn-session-prepare">
          {{ busy && sessionBusyAction === 'prepare' ? '正在工作区预检显存…' : '1. 预检真实显存与模型' }}
        </button>
        <button v-if="inferSession?.state === 'prepared' && inferSession?.can_load" class="btn btn-primary"
          :disabled="busy || !approveSessionLoad" @click="loadInferSession" data-testid="btn-session-load">
          {{ busy && sessionBusyAction === 'load' ? '正在下载校验并加载模型…' : '2. 确认下载并加载模型（直连实践 1/2/3）' }}
        </button>
        <button v-if="inferSession?.ready" class="btn btn-primary" type="button" @click="emit('navigate', 'practice-1')" data-testid="btn-goto-practice-1">
          前往实践 1 开始测试 →
        </button>
        <button v-if="inferSession?.active" class="btn" :disabled="busy" @click="unloadInferSession" data-testid="btn-session-unload">
          卸载模型并关闭内核
        </button>
      </div>
      <div v-if="inferSession?.active" class="measured" style="margin-top:8px">
        <div>
          <strong>状态：{{ inferSession.ready ? '云端模型已就绪（可直接去实践 1 / 2 / 3 选择 AUP 云端 GPU）' : '预检完成，等待确认下载加载' }}</strong>
        </div>
        <div>
          模型 <b>{{ inferSession.repo }}</b> @ <code>{{ (inferSession.commit || '').slice(0, 12) }}</code> · 许可 {{ inferSession.license || '未知' }} · 精度 {{ inferSession.dtype }}
        </div>
        <div class="gpu-telemetry-grid stats" style="margin-top:8px">
          <div class="gpu-metric"><span>实测 GPU：<b>{{ inferSession.device }}</b></span></div>
          <div class="gpu-metric"><span>单卡总显存：<b>{{ size(inferSession.vram_total) }}</b></span></div>
          <div class="gpu-metric"><span>{{ inferSession.ready ? '当前剩余显存' : '当前空闲显存' }}：<b>{{ size(inferSession.vram_free) }}</b></span></div>
          <div class="gpu-metric" v-if="!inferSession.ready && inferSession.required_vram != null"><span>模型预计占用：<b>{{ size(inferSession.required_vram) }}</b></span></div>
          <div class="gpu-metric" v-if="!inferSession.ready && inferSession.estimated_remaining_vram != null"><span>预计加载后剩余显存：<b :class="{danger: inferSession.estimated_remaining_vram < 0}">{{ inferSession.estimated_remaining_vram >= 0 ? size(inferSession.estimated_remaining_vram) : '显存不足（缺 ' + size(-inferSession.estimated_remaining_vram) + '）' }}</b></span></div>
          <div class="gpu-metric" v-if="inferSession.ready && inferSession.vram_used != null"><span>模型实占显存：<b>{{ size(inferSession.vram_used) }}</b></span></div>
          <div class="gpu-metric" v-if="inferSession.host_ram_free != null"><span>宿主机可用内存：<b>{{ size(inferSession.host_ram_free) }}</b></span></div>
          <div class="gpu-metric" v-if="inferSession.context_limit"><span>模型实测总上下文：<b>{{ Number(inferSession.context_limit).toLocaleString() }} Token</b></span></div>
          <div class="gpu-metric" v-if="inferSession.ready"><span>已加载 {{ inferSession.load_count || 1 }} 次 · 已服务 {{ inferSession.request_count || 0 }} 次推理</span></div>
        </div>
        <div v-if="vramBarPercent !== null" class="vram-bar-wrap">
          <span class="small muted">单卡显存占用可视化（{{ inferSession.ready ? '实测已占' : '预计加载后' }}）</span>
          <el-progress :percentage="vramBarPercent" :status="vramBarPercent > 88 ? 'exception' : (vramBarPercent > 70 ? 'warning' : 'success')" :stroke-width="10" />
        </div>
        <p v-if="!inferSession.ready && !inferSession.can_load" class="danger">
          当前硬件容量不足以加载该模型（显存={{ inferSession.fits_vram ? '足够' : '不足' }}，宿主机内存={{ inferSession.fits_ram ? '足够' : '不足' }}，磁盘={{ inferSession.fits_disk ? '足够' : '不足' }}），已阻止下载。
        </p>
        <label v-if="inferSession.state === 'prepared' && inferSession.can_load" class="consent">
          <input type="checkbox" v-model="approveSessionLoad" :disabled="busy" data-testid="chk-session-load">
          <span class="consent-text">已核对本人实例、许可、模型大小（{{ size(inferSession.weights_bytes) }}）与预计剩余显存，确认下载校验并加载模型一次以供实践 1/2/3 调用。</span>
        </label>
      </div>
      <p v-if="sessionError" class="danger">{{ sessionError }}</p>
      <div v-if="linkKey && (inferSession?.active || bootState?.lab_ready || bootActive || openBill)" class="stop-bar" data-testid="attended-stop-panel">
        <div>
          <strong>4　全部实验结束：平台内一键卸载内核、停机并核账</strong>
          <p class="small" style="margin:2px 0 0">自动卸载云端模型、关闭内核、在官网停机（含二次确认弹窗）、连续两次验证 <code>Stopped</code> 并更新上方本机积分账本。</p>
        </div>
        <button class="btn btn-danger-outline" :disabled="busy" @click="stopAndCheckout" data-testid="btn-session-stop">
          {{ busy && bootBusyAction === 'stop' ? '正在卸载内核并核实停机…' : '卸载内核并一键停机核账' }}
        </button>
      </div>
    </section>
    <details class="legacy-modes" data-testid="legacy-cloud-modes" :open="mode !== 'own' || !!sent || !!managed || !!channel || !!final">
      <summary>高级 / 兼容回退模式（离线导出 .ipynb · 私有端口转发 · 单函数精简直传）</summary>
      <div class="modes" style="margin:10px 0">
        <button v-for="m in modes" :key="m.id" :aria-pressed="mode === m.id" :disabled="busy || !!channel || final || !!linkKey || reading"
                @click="forget(); mode = m.id; message = ''; password = ''; port = ''">{{ m.label }}</button>
      </div>
      <div v-if="own" class="own">
        <h4>兼容回退 · 上传 1–12 个 .py 文件在 AUP 工作区内独立运行精简三实践</h4>
        <fieldset :disabled="busy || !!sent || !!managed || reading">
          <p>单选或多选 1 至 12 个同级 .py 文件。选择一个顶层同步函数，用 JSON 参数和返回值测试。模块间用 from src.模块名 import 函数名。只提交可信且不含密钥或个人数据的代码。</p>
          <label>项目源文件<input type="file" accept=".py" multiple @change="readFiles"></label>
          <p v-if="fileError" class="danger">{{ fileError }}</p>
          <div v-if="fileNames.length">
            <p>{{ fileNames.join(' · ') }}</p>
            <div class="targets">
              <label>目标模块<select v-model="project.target"><option v-for="name in fileNames" :key="name">{{ name }}</option></select></label>
              <label>被测函数<input v-model.trim="project.function" maxlength="64" placeholder="填写函数名"></label>
            </div>
            <label>行为与边界条件<textarea v-model.trim="project.requirements" maxlength="2000" rows="3" placeholder="说明各参数的含义、输出和边界规则，作为判断预期结果的依据"></textarea></label>
            <details><summary>核对将包含在文件中的源码</summary>
              <div v-for="name in fileNames" :key="name"><b>{{ name }}</b><pre>{{ project.files[name] }}</pre></div>
            </details>
            <label class="consent"><input type="checkbox" v-model="project.trusted">我有权发送并在个人独占工作区执行这些源码，已确认内容无敏感信息。生成的预期值仍需人工核实。</label>
          </div>
        </fieldset>
        <div v-if="!sent && !managed" class="actions">
          <button class="btn" :disabled="busy || !valid" @click="validateProject">开机前检查项目</button>
          <span v-if="checkedProject">检查通过 · {{ fileNames.length }} 个文件 · {{ checkedProject.size }} 字节 · SHA-256 {{ checkedProject.sha256.slice(0,12) }}…</span>
        </div>
        <section v-if="linkKey && selectedCard && (!sent || managed)" class="receipt" data-testid="lifecycle">
          <h4>核价与自动启停</h4>
          <p>{{ selectedCard.resource }} · {{ selectedCard.name }} · 单卡 {{ selectedCard.label }}</p>
          <template v-if="!managed">
            <div class="targets">
              <span>整场 {{ minutes || "未设置" }} 分钟 · 请在上方积分区设置</span>
              <label>积分上限（含失败）<input v-model.number="points" type="number" min="1" step="1" :disabled="busy"></label>
            </div>
            <button class="btn" @click="getQuote" :disabled="busy || !checkedProject || !valid || !whole">读取官网报价</button>
            <p>将同步官网申请表中的运行环境、显卡和时长，不开机。请保持官网资源选择页打开。</p>
            <template v-if="offer">
              <strong>{{ offer.gpu }} · {{ offer.minutes }} 分钟 · 预估 {{ offer.cost }} 积分 · 余额 {{ offer.balance }} · 预计剩余 {{ offer.balance-offer.cost }} 积分</strong>
              <p v-if="offer.blocked" class="danger">集群繁忙或启动不可用。本次禁止自动提交。</p>
              <p v-if="offer.previous" class="danger">上次申请尚未核实，请立即在官网查明实例状态及扣费。</p>
              <p v-if="!offer.covered" class="warning">尚无适用于本账号和资源的已核验停费与归属规则。报价仅作参考，自动开机未开放。</p>
              <template v-if="offer.allowed">
                <label class="consent"><input type="checkbox" v-model="pay" :disabled="busy">我已核实本人独占账号和整场费用上限，同意这次开机一次，允许读取用量并在结束、失败、取消或临近时限时停止本场。期间不另行启停。</label>
                <button class="btn btn-primary" :disabled="!pay || busy || !valid || !checkedProject" @click="startJob">确认开机并在结束后自动停机</button>
              </template>
            </template>
          </template>
          <template v-else>
            <strong role="status">{{ phaseNames[managed.phase] }} · {{ managed.remaining }} 秒可用</strong>
            <p v-if="managed.phase==='workspace'">请在本次工作区新建并打开空目录 <b>{{ folder }}</b>，再点下方发送按钮。首次运行请按提示操作，可用时间不得超过上方剩余秒数。</p>
            <p v-else-if="managed.phase==='uncertain'" class="danger">无法核实提交或停止结果，可能仍在计费。立即在官网核实并按需手动停机，禁止重发。</p>
            <p v-else-if="managed.phase==='stopped'">官网已两次确认停止，实际费用请在官网核账。{{ managed.points?.closing===null ? '余额暂未稳定或可能延迟结算，请刷新官网后点击上方“停机后核对余额”。' : change(managed.points?.net ?? null)+'，详见上方积分账本。' }}</p>
            <p v-else>请保持本机程序和官网窗口运行。若失联，请立即到本人官网查验并按需停机。</p>
            <button v-if="!finished && managed.phase!=='stopping'" class="btn" :disabled="busy || cancelling" @click="cancelJob">{{ cancelling ? '已请求结束' : '取消并停止本场' }}</button>
          </template>
        </section>
        <p v-if="!managed && !sent && !checkedProject">请先在本机检查文件、函数签名和模型参数，检查通过后再申请算力。不会联网或执行源码。</p>
        <p v-if="!linkKey">可先导出项目 Jupyter 文件。通过专用窗口连接后，可从本页发送到 AUP 并读取进度。</p>
        <template v-else>
          <p v-if="!managed && (checkedProject || sent)">手动方式请在官网自行确认费用并开启本人独占单卡工作区。在英文版 JupyterLab 左侧新建并打开空目录 <b>{{ folder }}</b>。请勿在同一窗口打开其他工作区。</p>
          <p v-if="!sent">已选 {{ project.target || '—' }} · {{ project.function || '—' }} · {{ choice.repo || '请选择模型' }} @ {{ choice.ref }}</p>
          <button v-if="!sent && (!managed || managed.phase==='workspace')" class="btn btn-primary" @click="sendProject" :disabled="busy || !valid || !checkedProject">发送项目到本人 AUP</button>
          <div v-else-if="sent" class="receipt" aria-live="polite">
            <strong>本场任务 · {{ stageNames[remote.state] || '等待工作区回执' }}</strong>
            <p>{{ sent.repo }} @ {{ sent.ref }} · {{ sent.target }} · {{ sent.fn }}</p>
            <p v-if="!finished && (remote.state==='sent' || remote.state==='unknown')">请核对本场目录中的 UTT-Deploy.ipynb，打开后运行一次代码单元。按提示输入开机编号、扣除停机预留后的秒数和 PREPARE。保持文件选中，勿重复启动。</p>
            <template v-if="remote.state==='ready' && !submittedRun && (!managed || managed.phase==='working')">
              <p>提交 {{ remote.commit }} · {{ remote.license }} · 文件 {{ size(remote.size) }} · 单卡总量 {{ size(remote.total) }} · 空闲 {{ size(remote.free) }} · 预计需要 {{ size(remote.required) }}</p>
              <label class="consent"><input type="checkbox" v-model="approveRun">已核对本人实例、费用、剩余时间和许可，允许下载、加载一次并依次运行三实践。</label>
              <button class="btn btn-primary" :disabled="!approveRun || busy" @click="confirmRemote">确认下载并运行三实践</button>
            </template>
            <table v-if="remote.rows"><thead><tr><th>实践</th><th>通过 / 总数</th><th>行覆盖</th></tr></thead>
              <tbody><tr v-for="row in remote.rows" :key="row[0]"><td>{{ ['基线','反馈改进','参数对照'][row[0]-1] }}</td>
                <td>{{ row[1] }}/{{ row[2] }}</td><td>{{ row[3] }}/{{ row[4] }}</td></tr></tbody></table>
            <button v-if="remote.rows" class="btn" @click="saveReceipt">保存三实践摘要</button>
            <p v-if="terminal && !managed" class="danger">请立即在官网停机并核账。本场报告和测试保存在工作区 utt-deploy-开机编号 目录。</p>
            <button class="btn" :disabled="busy" v-if="!terminal && !managed" @click="pollRemote">查询运行进度</button>
          </div>
        </template>
        <p v-if="attendedError" class="danger">{{ attendedError }}</p>
      </div>
      <div class="actions" v-if="!channel && !final && !sent && !managed" style="margin-top:8px">
        <button class="btn btn-primary" @click="download" :disabled="busy || !valid">导出 Jupyter 文件（.ipynb）</button>
        <span>仅生成本地文件，不联网或启动算力</span>
      </div>
      <div v-if="direct && !channel && !final" class="actions pair">
        <label>本机转发端口<input type="number" min="1024" max="65535" v-model.number="port" :disabled="busy"></label>
        <label>本场配对口令<input type="password" autocomplete="new-password" v-model="password" :disabled="busy" placeholder="填写在 JupyterLab 中设置的口令"></label>
        <button class="btn" @click="pair" :disabled="busy || !password || !port">连接工作区</button>
      </div>
      <div v-if="channel || final" class="session">
        <div class="actions">
          <button v-if="!running && !final && record.state !== 'unknown'" class="btn btn-primary" :disabled="busy || !valid" @click="preview">联网预检模型</button>
          <button class="btn" v-if="!final" :disabled="busy" @click="send('status')">查询本场状态</button>
          <button class="btn" v-if="!final" :disabled="busy" @click="disconnect">断开配对</button>
          <button class="btn" v-if="!final && record.state !== 'cancelling'" :disabled="busy" @click="send('cancel')">终止本场程序</button>
        </div>
        <p v-if="!running && !final && record.state !== 'unknown'">预检会从工作区读取仓库信息和最多 64 MiB 的配置与分词器文件。预检通过后请在 120 秒内确认下载权重。</p>
        <button v-if="final" class="btn" @click="disconnect">关闭本场记录</button>
        <div v-if="record.choice" class="receipt" aria-live="polite">
          <b>{{ record.choice.repo }} · {{ record.choice.dtype }} · {{ record.choice.seconds }} 秒</b>
          <p v-if="record.commit">固定提交 {{ record.commit }} · 许可 {{ record.license }}</p>
          <div class="stats" v-if="record.size">
            <span>模型文件 <b>{{ size(record.size) }}</b></span><span>单卡总显存 <b>{{ size(record.total) }}</b></span><span>空闲显存 <b>{{ size(record.free) }}</b></span>
            <span>可用磁盘 <b>{{ size(record.disk) }}</b></span><span>单卡 <b>{{ record.device }}</b></span>
          </div>
          <div v-if="record.memory" class="measured">
            <strong>预计需要 {{ size(record.memory.required) }} / 本次可用 {{ size(record.memory.budget) }}</strong>
            <meter min="0" :max="record.memory.budget" :value="record.memory.required" aria-label="预计显存占用"></meter>
            <div>含权重及文件 {{ size(record.memory.weights) }}、KV 缓存 {{ size(record.memory.kv) }}、运行开销 {{ size(record.memory.overhead) }} 和预留 {{ size(record.memory.reserve) }}。</div>
            <strong v-if="record.memory.tight" class="danger">显存紧张，建议改选更小的模型。</strong>
            预计剩余 {{ size(record.memory.spare) }}。实际占用可能变化。
          </div>
          <p v-if="record.file">正在处理 {{ record.file }}</p>
          <p v-if="record.state === 'practicing'">模型已加载，已生成 {{ record.generated }} / 3</p>
          <p v-if="record.error" class="danger">{{ record.error }}</p>
          <template v-if="record.state === 'ready'">
            <p v-if="!matches">参数已变化，请重新预检。</p>
            <template v-else>
              <label class="consent"><input type="checkbox" v-model="approved">
                已核对模型许可、本人实例、剩余时长和费用，允许本场下载、加载一次，每项实践最多生成一次。</label>
              <button class="btn btn-primary" :disabled="!approved || busy || !valid" @click="run">下载、加载并运行三实践</button>
            </template>
          </template>
          <template v-if="record.state === 'completed'">
            <strong>{{ record.simulated ? '模拟结果 · 未验证真实 GPU' : '三实践执行完成' }}</strong>
            <table><thead><tr><th>实践</th><th>通过</th><th>行覆盖</th><th>分支覆盖</th></tr></thead>
            <tbody><tr v-for="(row,i) in record.rows" :key="i"><td>{{ ['基线','证据反馈','参数对照'][i] }}</td>
              <td>{{ row.passed }}/{{ row.use_cases }}</td><td>{{ row.line_covered }}/{{ row.line_total }}</td>
              <td>{{ ratio(row.branch_ratio) }}</td></tr></tbody></table>
          </template>
        </div>
      </div>
    </details>
    <p role="status" v-if="message">{{ message }}</p>
    <details><summary>模型要求和费用说明</summary>
      <p>仅支持 Linux 单卡、公开且无需授权申请的标准 Transformers 对话模型。需快速分词器、内置对话模板和 safetensors 权重。暂不支持自定义仓库代码及量化。预检不保证可加载。</p>
      <p>普通模式由本人在官网启停。加载模型后直接在「实践 1 / 2 / 3」中测试任意本机项目；全部完成后务必先卸载内核，再立即在官网停机并核对余额。</p>
    </details>
    <p class="warning">关闭本机网页或专用窗口不会停止云端计费。全部实验结束或失败后，请立即卸载内核并在官网确认 Stopped 与核账。</p>
  </section>
</template>

<script>
// Ephemeral in-memory session state across SPA tab switches (never written to disk or localStorage).
const _spa = {
  address: '', linkKey: '', folder: '', pending: false,
  inventory: null, cardIndex: '', minutes: 15, bootBudget: 45,
  wallet: { balance: null, observed: null, rows: [] },
  prices: [], bootState: null,
  choice: { repo: '', ref: 'main', dtype: 'bfloat16', seconds: 300 },
}
</script>

<script setup>
import { ref, computed, onBeforeUnmount, onMounted, watch } from 'vue'
import { api } from '../api'
import UiIcon from './UiIcon.vue'
import { connect } from '../deployChannel'

const props = defineProps({
  registered: { type: Array, default: () => [] },
  runsDir: { type: String, default: '' },
  experiments: { type: Array, default: () => [] },
})
const emit = defineEmits(['navigate', 'refresh', 'toast'])
const examples = ref([])
const candidates = computed(() => [
  ...props.registered.filter(x => x.repository_id && /^[a-f0-9]{40}$/.test(x.resolved_revision))
    .map(x => ({repo:x.repository_id,ref:x.resolved_revision,label:'已登记',
      estimated_bytes:x.lesson_vram_bytes})),
  ...examples.value.map(x => ({...x,label:'参考'}))
])
onMounted(async () => {
  try { site.value = (await api.inventorySite()).site } catch { /* desktop only */ }
  if (site.value && !linkKey.value) {
    // Explicit --aup-site CLI startup switches directly to the legacy site-inventory flow.
    mode.value = 'book'
  }
  try { examples.value = await api.deploymentExamples() } catch { /* manual selection remains available */ }
  await refreshInferSession()
  if (!linkKey.value && own.value) {
    try {
      const resumed = await api.attendedStatus()
      if (resumed?.open && resumed.key) {
        linkKey.value = resumed.key
        address.value = resumed.site || address.value
        folder.value = resumed.folder || ''
        pending.value = !!resumed.pending
        if (resumed.boot) bootState.value = resumed.boot
        if (resumed.infer_session?.active) inferSession.value = resumed.infer_session
        if (resumed.inventory?.max_bytes > 0) inventory.value = resumed.inventory
      }
      await checkSavedProfile()
    } catch { /* non-desktop or no active window */ }
  }
  if (linkKey.value) {
    try {
      bootState.value = await api.attended('session_boot_status', { key: linkKey.value })
      if (bootState.value?.phase === 'starting') scheduleBootPoll()
    } catch {
      // Dedicated window was closed externally; reset ephemeral link cleanly.
      linkKey.value = folder.value = ''
      bootState.value = null
    }
  }
})
function selectModel(event) {
  const item = visible.value[Number(event.target.value)]
  if (!item || (automatic.value && category(item) === "over")) return
  choice.value = {...choice.value,repo:item.repo,ref:item.ref}
  event.target.value = ''
}
function ratio(value) {
  return typeof value === 'number' && Number.isFinite(value) ? (100*value).toFixed(1)+'%' : value || '未知'
}
const modes = [{id:'own',label:'官网连接 · 云端模型会话'}, {id:'book',label:'AUP 工作区运行'}, {id:'direct',label:'网站直连'}]
const mode = ref('own'), direct = computed(() => mode.value === 'direct')
const own = computed(() => mode.value === 'own')
const inferSession = ref(null), approveSessionLoad = ref(false), sessionError = ref(''), sessionBusyAction = ref('')
async function refreshInferSession() {
  try { inferSession.value = await api.aupAttendedSession() } catch { /* ignore */ }
}
async function prepareInferSession() {
  if (!linkKey.value || !choice.value.repo || busy.value) return
  busy.value = true
  sessionBusyAction.value = 'prepare'
  sessionError.value = ''
  approveSessionLoad.value = false
  try {
    inferSession.value = await api.attended('session_prepare', {
      key: linkKey.value,
      choice: { repo: choice.value.repo.trim(), ref: (choice.value.ref || 'main').trim(), dtype: choice.value.dtype || 'bfloat16' },
    })
  } catch (e) {
    sessionError.value = e.message
  } finally {
    busy.value = false
    sessionBusyAction.value = ''
  }
}
async function loadInferSession() {
  if (!linkKey.value || !inferSession.value?.commit || !inferSession.value?.digest || !approveSessionLoad.value || busy.value) return
  busy.value = true
  sessionBusyAction.value = 'load'
  sessionError.value = ''
  try {
    inferSession.value = await api.attended('session_load', {
      key: linkKey.value,
      commit: inferSession.value.commit,
      digest: inferSession.value.digest,
    })
    approveSessionLoad.value = false
    message.value = `云端模型 ${inferSession.value.repo} 已在 ${inferSession.value.device} 加载就绪！现在可直接前往「实践 1 / 2 / 3」选择「AUP 云端 GPU」测试任意项目。`
  } catch (e) {
    sessionError.value = e.message
  } finally {
    busy.value = false
    sessionBusyAction.value = ''
  }
}
async function unloadInferSession() {
  if (!linkKey.value || busy.value) return
  busy.value = true
  sessionError.value = ''
  try {
    inferSession.value = await api.attended('session_unload', { key: linkKey.value })
    approveSessionLoad.value = false
    message.value = '已卸载云端模型并关闭推理内核，请立即在官网停机并点击「停机后核对余额」。'
  } catch (e) {
    sessionError.value = e.message
  } finally {
    busy.value = false
  }
}
const address = ref(_spa.address), linkKey = ref(_spa.linkKey), folder = ref(_spa.folder), reading = ref(false)
const rememberLogin = ref(true), profileSaved = ref(false)
let profileRequest = 0
function resetSavedProfile() {
  ++profileRequest
  profileSaved.value = false
}
async function checkSavedProfile() {
  const request = ++profileRequest
  const s = String(address.value || '').trim()
  if (!/^https:\/\/[a-zA-Z0-9.-]+(?::[0-9]{1,5})?\/?$/.test(s)) { profileSaved.value = false; return }
  try {
    const st = await api.attendedStatus(s)
    if (request === profileRequest) profileSaved.value = Boolean(st?.profile_saved)
  } catch { if (request === profileRequest) profileSaved.value = false }
}
async function clearSavedLogin() {
  if (!address.value || busy.value || linkKey.value) return
  busy.value = true
  attendedError.value = ''
  try {
    ++profileRequest
    await api.attended('clear_profile', { site: address.value })
    profileSaved.value = false
    message.value = '已清除该站点在本机专用窗口保存的登录态，下次打开需重新登录。'
    emit('toast', { type: 'success', msg: '已清除本机专用窗口登录态' })
  } catch (e) { attendedError.value = e.message }
  finally { busy.value = false }
}
const preflightReceipt = ref(null)
const sent = ref(null), remote = ref({}), approveRun = ref(false), submittedRun = ref(false)
const checkedProject = ref(null), pending = ref(_spa.pending)
const bootState = ref(_spa.bootState), bootBudget = ref(_spa.bootBudget), approveBoot = ref(false)
const bootError = ref(''), bootBusyAction = ref(''), attachMessage = ref('')
let bootPollTimer
const bootActive = computed(() => Boolean(bootState.value?.active && bootState.value?.phase === 'starting'))
const wholeBootBudget = computed(() => Number.isSafeInteger(bootBudget.value) && bootBudget.value > 0)
const bootPhaseLabels = { idle: '未开机', starting: '正在开机并等待 JupyterLab', ready: 'JupyterLab 已就绪', stopped: '已两次确认停机（Stopped）', uncertain: '状态未确认，请立即核实官网' }
const bootPhaseLabel = computed(() => bootState.value?.lab_ready ? 'JupyterLab 已就绪' : (bootPhaseLabels[bootState.value?.phase] || '未知'))
function matchingCloudExperiments(row) {
  if (typeof row?.id !== 'string' || !row.id.trim() || !Number.isSafeInteger(row.closing) || row.closing < 0) return []
  return (props.experiments || []).filter(e => e.model_mode === 'aup' &&
    e.aup_transport === 'attended_session' && e.aup_session_id === row.id)
}
const smallModelCaution = computed(() => {
  const repo = String(choice.value?.repo || '').trim()
  if (!repo) return ''
  const m = repo.match(/(?:^|[-_/])(\d+(?:\.\d+)?)\s*b(?:$|[-_/])/i)
  const billions = m ? Number(m[1]) : null
  if (billions !== null && billions > 0 && billions < 4) {
    const capGiB = selectedCard.value?.capacity ? Math.round(selectedCard.value.capacity / 2**30) : null
    const extra = capGiB && capGiB >= 16 ? `当前所选显卡显存达 ${capGiB} GiB，正式运行三实践建议优先选用 7B+ 代码模型（如 Qwen2.5-Coder-7B-Instruct）。` : '小参数模型适合快速连通验证，复杂 JSON 与断言准确率有限。'
    return `${repo} 属于 ${billions}B 轻量模型，${extra}`
  }
  return ''
})
const nowSec = ref(Math.floor(Date.now() / 1000))
const sessionTimerHandle = setInterval(() => { nowSec.value = Math.floor(Date.now() / 1000) }, 1000)
const sessionElapsedSeconds = computed(() => {
  const st = bootState.value
  if (!st || st.phase === 'stopped' || st.phase === 'idle') return null
  const startTs = Number(st.started_at || inferSession.value?.boot_started_at || 0)
  if (!startTs || startTs <= 0) return null
  return Math.max(0, nowSec.value - Math.floor(startTs))
})
const sessionElapsedLabel = computed(() => {
  if (sessionElapsedSeconds.value === null) return ''
  const m = Math.floor(sessionElapsedSeconds.value / 60)
  const s = sessionElapsedSeconds.value % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
})
const sessionElapsedPct = computed(() => {
  if (sessionElapsedSeconds.value === null) return null
  const limitMin = Number(bootState.value?.minutes || inferSession.value?.boot_minutes || minutes.value || 0)
  if (!limitMin || limitMin <= 0) return null
  return Math.round((sessionElapsedSeconds.value / (limitMin * 60)) * 100)
})
const flowStep = computed(() => {
  if (bootState.value?.phase === 'stopped' && !inferSession.value?.active) return 4
  if (inferSession.value?.ready) return 3
  if (bootState.value?.lab_ready || inferSession.value?.active) return 2
  if (linkKey.value) return 1
  return 0
})
const vramBarPercent = computed(() => {
  const s = inferSession.value
  if (!s?.active || !s.vram_total || s.vram_total <= 0) return null
  const used = s.ready
    ? Math.max(0, s.vram_total - (s.vram_free ?? s.vram_total))
    : Math.max(0, (s.vram_total - (s.vram_free ?? s.vram_total)) + (s.required_vram ?? 0))
  return Math.min(100, Math.max(1, Math.round((used / s.vram_total) * 100)))
})

function scheduleBootPoll() {
  clearTimeout(bootPollTimer)
  if (!closed && linkKey.value && bootState.value?.phase === 'starting') {
    bootPollTimer = setTimeout(() => pollBootStatus(false), 2500)
  }
}
async function discoverPortal() {
  if (!linkKey.value || busy.value) return
  busy.value = true
  bootBusyAction.value = 'discover'
  bootError.value = ''
  lookupError.value = ''
  billError.value = ''
  try {
    const res = await api.attended('session_discover', { key: linkKey.value })
    if (closed) return
    wallet.value = { balance: res.balance, observed: res.observed, rows: res.rows || [] }
    if (res.boot) bootState.value = res.boot
    if (res.inventory && Number.isSafeInteger(res.inventory.max_bytes) && res.inventory.max_bytes > 0) {
      stale.value = false
      inventory.value = res.inventory
    }
    if (res.lab_ready) {
      message.value = '已同步官网余额，并检测到本人 JupyterLab 工作区已就绪，可直接到下方步骤 3 预检显存并加载模型。'
    } else {
      message.value = `已同步官网余额（${res.balance} 积分）与可用算力目录，请在下方选择运行配置、查价后一键开机。`
    }
  } catch (e) {
    bootError.value = e.message
  } finally {
    busy.value = false
    bootBusyAction.value = ''
  }
}
async function bootWorkspace() {
  if (!linkKey.value || !selectedCard.value || !wholeMinutes.value || !wholeBootBudget.value || !approveBoot.value || busy.value) return
  const preview = prices.value.find(currentPrice)
  if (preview?.blocked) { bootError.value = '官网当前不可申请，请重新查价。'; return }
  if (preview?.advisory_only && !window.confirm('官网提示 GPU 资源繁忙，当前账号仍可申请。本次报价 ' + preview.cost + ' 积分，是否确认提交一次？')) return
  busy.value = true
  bootBusyAction.value = 'boot'
  bootError.value = ''
  try {
    const res = await api.attended('session_boot', {
      key: linkKey.value,
      card: selectedCard.value,
      minutes: minutes.value,
      budget: bootBudget.value,
      authorize: true,
      ack_risk: true,
      quote_id: preview?.quote_id,
      ack_capacity: preview?.advisory_only === true,
    })
    approveBoot.value = false
    wallet.value = { balance: res.balance, observed: res.observed, rows: res.rows || [] }
    bootState.value = res.boot
    message.value = '已在平台内提交开机申请并记账，正在自动等待 JupyterLab 就绪…'
    scheduleBootPoll()
  } catch (e) {
    bootError.value = e.message
  } finally {
    busy.value = false
    bootBusyAction.value = ''
  }
}
async function pollBootStatus(manual = false) {
  if (closed || !linkKey.value) return
  if (busy.value && !manual) { scheduleBootPoll(); return }
  if (manual) busy.value = true
  try {
    const res = await api.attended('session_boot_status', { key: linkKey.value })
    if (closed) return
    bootState.value = res
    if (res.lab_ready) {
      clearTimeout(bootPollTimer)
      message.value = '云端 JupyterLab 工作区已就绪！现在请在下方步骤 3 点击「1. 预检真实显存与模型」。'
    } else if (res.phase === 'starting') {
      scheduleBootPoll()
    } else if (res.phase === 'uncertain') {
      clearTimeout(bootPollTimer)
      bootError.value = res.message || '开机状态未确认，请核对官网。'
    }
  } catch (e) {
    if (manual) bootError.value = e.message
    else scheduleBootPoll()
  } finally {
    if (manual) busy.value = false
  }
}
async function stopAndCheckout() {
  if (!linkKey.value || busy.value) return
  clearTimeout(bootPollTimer)
  busy.value = true
  bootBusyAction.value = 'stop'
  bootError.value = ''
  sessionError.value = ''
  billError.value = ''
  try {
    const res = await api.attended('session_stop', { key: linkKey.value })
    inferSession.value = { active: false, ready: false, state: 'none' }
    approveSessionLoad.value = false
    pending.value = false
    wallet.value = { balance: res.balance, observed: res.observed, rows: res.rows || [] }
    bootState.value = res.boot || { active: false, phase: 'stopped', lab_ready: false }
    attachMessage.value = ''
    let autoAttached = 0
    if (res.closed_row && props.runsDir) {
      const targets = matchingCloudExperiments(res.closed_row)
      if (targets.length) {
        try {
          const att = await api.attachCloudBilling({
            runs_dir: props.runsDir,
            experiments: targets.map(e => e.name),
            points_row: {id: res.closed_row.id},
          })
          autoAttached = (att.updated || targets).length
          attachMessage.value = `已自动将本场积分账单关联至 ${autoAttached} 个本场云端实验，并更新停机确认状态！`
          emit('refresh')
        } catch (e) {
          billError.value = '已停机，但本场账单关联失败，请核实后手动关联。' + e.message
        }
      }
    }
    message.value = res.delayed_billing_hint
      ? `官网已两次确认停机（Stopped），当前余额 ${res.balance} 积分暂未扣减（可能延迟结算），稍后可点击上方账本中的「补采余额」更新净减。`
      : `已卸载内核、两次确认官网停机（Stopped）并核对余额（当前 ${res.balance} 积分）${autoAttached ? `，且自动关联了 ${autoAttached} 个本场云端实验` : ''}。`
    emit('toast', { type: 'success', msg: autoAttached ? `已两次确认停机并自动关联 ${autoAttached} 个本场云端实验账单` : '已卸载内核并两次确认 AUP 停机（Stopped）' })
  } catch (e) {
    bootError.value = e.message
    emit('toast', { type: 'error', msg: e.message })
  } finally {
    busy.value = false
    bootBusyAction.value = ''
  }
}
async function attachBillingRow(row) {
  const targets = matchingCloudExperiments(row)
  if (!props.runsDir || !targets.length || busy.value) return
  busy.value = true
  attachMessage.value = ''
  billError.value = ''
  try {
    const names = targets.map(e => e.name)
    const res = await api.attachCloudBilling({ runs_dir: props.runsDir, experiments: names, points_row: {id: row.id} })
    attachMessage.value = `已将本场积分账单关联至 ${(res.updated || names).length} 个本场云端实验，并同步确认停机状态！`
    emit('refresh')
    emit('toast', { type: 'success', msg: attachMessage.value })
  } catch (e) {
    billError.value = e.message
    emit('toast', { type: 'error', msg: e.message })
  } finally {
    busy.value = false
  }
}
async function reconcile(){
  busy.value=true
  try{
    await api.attended("reconcile",{key:linkKey.value})
    pending.value=false
    attendedError.value=""
    message.value="已确认上场停止，实际费用请以官网为准。"
    offer.value=null
  }catch(e){attendedError.value=e.message}
  finally{busy.value=false}
}
const attendedError = ref(''), fileError = ref('')
const project = ref({files:{}, target:'', function:'', requirements:'', trusted:false})
const fileNames = computed(() => Object.keys(project.value.files))
const projectValid = computed(() => !reading.value && !!project.value.target && !!project.value.function &&
    project.value.requirements.length>=5 && project.value.trusted)
const stageNames = {sent:'已发送，等待本人运行',preparing:'正在预检',ready:'等待确认',submitted:'已提交确认',
  running:'运行中', downloading:'下载及校验', loading:'加载模型', completed:'三轮已完成，请核对测试结果',
  failed:'执行失败', cancelled:'已取消', rejected:'未通过预检', unknown:'结果待确认'}
const terminal = computed(() => ['completed','failed','cancelled','rejected'].includes(remote.value.state))
let progressTimer
watch(() => [project.value.target,project.value.function,project.value.requirements], () => {project.value.trusted=false})
async function readFiles(event) {
  reading.value = true
  fileError.value = ''
  project.value.files = {}
  project.value.target = ''
  project.value.trusted = false
  try {
    const files = Array.from(event.target.files)
    if (!files.length || files.length>12 || files.reduce((n,f)=>n+f.size,0)>65536) throw Error('请选择 1 至 12 个文件，整个项目含需求最多 64 KiB')
    const values = {}
    for (const f of files) {
      if (!/^[A-Za-z][A-Za-z0-9_]{0,63}\.py$/.test(f.name) || Object.hasOwn(values, f.name)) throw Error('文件需要不同的 Python 模块名')
      values[f.name] = new TextDecoder('utf-8',{fatal:true}).decode(await f.arrayBuffer())
    }
    project.value.files = values
    project.value.target = files[0].name
  } catch (err) { fileError.value = err.message; event.target.value='' }
  finally { reading.value = false }
}
function settings() {
  return {origin:direct.value ? location.origin : '',choice:submitted.value,...(own.value ? {project:project.value} : {})}
}
async function login() {
  busy.value=true
  attendedError.value=''
  forget()
  try {
    ++profileRequest
    const res=await api.attended('open',{site:address.value, persist: Boolean(rememberLogin.value)})
    linkKey.value=res.key
    folder.value=res.folder
    pending.value=!!res.pending
    if (rememberLogin.value) profileSaved.value = true
  } catch (e) { attendedError.value=e.message }
  finally { busy.value=false }
}
async function endWindow() {
  if (sent.value && !terminal.value && !window.confirm('关闭连接不会停止计费或取消任务。请先在官网核查状态。仍要关闭吗？')) return
  clearTimeout(progressTimer)
  clearTimeout(bootPollTimer)
  busy.value=true
  try { await api.attended('close',{key:linkKey.value}) }
  catch (e) { attendedError.value=e.message }
  finally {
    forget()
    clearWallet()
    linkKey.value=folder.value=''
    bootState.value=null
    checkSavedProfile()
    approveBoot.value=false
    bootError.value=''
    attachMessage.value=''
    inferSession.value=null
    approveSessionLoad.value=false
    sessionError.value=''
    managed.value=null
    cancelling.value=false
    clearTimeout(watchTimer)
    sent.value=null
    preflightReceipt.value=null
    remote.value={}
    submittedRun.value=approveRun.value=busy.value=false
    project.value.trusted=false
  }
}
async function validateProject() {
  busy.value=true
  checkedProject.value=null
  attendedError.value=''
  try { checkedProject.value=await api.attended('validate',{settings:settings()}) }
  catch(e) { attendedError.value=e.message }
  finally { busy.value=false }
}
async function sendProject() {
  if (!checkedProject.value || !valid.value || !linkKey.value || busy.value || sent.value) return
  busy.value=true
  attendedError.value=''
  try {
    const validated=checkedProject.value, requested={...submitted.value}
    remote.value=await api.attended('send',{key:linkKey.value,settings:settings()})
    message.value=""
    sent.value={...requested,target:project.value.target,fn:project.value.function,project_sha256:validated.sha256,
      notebook_sha256:remote.value.digest}
    clearTimeout(expiry)
    stale.value=false
    lookupError.value=''
    if(!managed.value)progressTimer=setTimeout(pollRemote,3500)
  } catch(e) { attendedError.value=e.message }
  finally { busy.value=false }
}
async function pollRemote() {
  if (closed || !sent.value || busy.value || terminal.value) return
  busy.value=true
  clearTimeout(progressTimer)
  try {
    const next=await api.attended('status',{key:linkKey.value})
    if (JSON.stringify(next)!==JSON.stringify(remote.value)) approveRun.value=false
    if (next.state==="ready") preflightReceipt.value=next
    remote.value=next
    attendedError.value=''
    if (!terminal.value && next.state!=='ready') progressTimer=setTimeout(pollRemote,3500)
  } catch(e) { attendedError.value=e.message; approveRun.value=false }
  finally { busy.value=false }
}
function saveReceipt() {
  const data={format:"utt.project-result/1",source:"JupyterLab",choice:sent.value,preview:preflightReceipt.value,
    rows:remote.value.rows.map(([practice,passed,total,covered,lines])=>({practice,passed,total,covered,lines})),
    managed:managed.value?.task || null,points:managed.value?.points??null,card:selectedCard.value,charge:null}
  const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:"application/json"}))
  const a=document.createElement('a')
  a.href=url
  a.download='UTT-Project-Result.json'
  a.click()
  setTimeout(()=>URL.revokeObjectURL(url),30000)
}
async function confirmRemote() {
  if (busy.value || submittedRun.value || !approveRun.value || remote.value.state!=='ready') return
  submittedRun.value=busy.value=true
  try {
    remote.value=await api.attended('run',{key:linkKey.value,preview:remote.value})
    if(!managed.value)progressTimer=setTimeout(pollRemote,2500)
  } catch (e) { attendedError.value=e.message+'。请先查看工作区，禁止重复确认。' }
  finally { busy.value=false }
}

const choice = ref({..._spa.choice})
const status = {unknown:'结果待核实',idle:'已连接', checking:'正在预检', ready:'待确认', rejected:'预检未通过', starting:'准备中',
  downloading:'下载与校验', loading:'加载中', practicing:'三实践进行中', cancelling:'终止中',
  failed:'未完成', cancelled:'已终止', completed:'已完成'}
const record = ref({}), approved = ref(false), busy = ref(false), channel = ref(null)
const message = ref(''), password = ref(''), port = ref('')
const running = computed(() => ['checking','starting','downloading','loading','practicing','cancelling'].includes(record.value.state))
const final = computed(() => ['completed','failed','cancelled'].includes(record.value.state))
const site = ref(''), inventory = ref(_spa.inventory), device = ref(null), showAll = ref(false)
const lookupError = ref(''), deviceError = ref(''), stale = ref(false)
const cardIndex=ref(_spa.cardIndex), minutes=ref(_spa.minutes), points=ref(''), pay=ref(false)
const selectedCard=computed(()=>inventory.value?.cards?.[cardIndex.value])
const offer=ref(null), managed=ref(null), cancelling=ref(false)
const emptyWallet=()=>({balance:null,observed:null,rows:[]})
const wallet=ref({..._spa.wallet, rows:[...(_spa.wallet.rows||[])]}),prices=ref([..._spa.prices]),billError=ref('')
watch([address,linkKey,folder,pending,inventory,cardIndex,minutes,bootBudget,wallet,prices,bootState,choice],()=>{
  _spa.address=address.value;_spa.linkKey=linkKey.value;_spa.folder=folder.value;_spa.pending=pending.value
  _spa.inventory=inventory.value;_spa.cardIndex=cardIndex.value;_spa.minutes=minutes.value;_spa.bootBudget=bootBudget.value
  _spa.wallet=wallet.value;_spa.prices=prices.value;_spa.bootState=bootState.value;_spa.choice={...choice.value}
},{deep:true})
const openBill=computed(()=>wallet.value.rows.some(x=>x.closing===null))
const confirmedRows=computed(()=>wallet.value.rows.filter(x=>Number.isSafeInteger(x.declared)))
const confirmedPoints=computed(()=>confirmedRows.value.reduce((sum,x)=>sum+x.declared,0))
const wholeMinutes=computed(()=>Number.isSafeInteger(minutes.value)&&minutes.value>0)
function when(n){return new Date(n*1000).toLocaleString('zh-CN',{hour12:false})}
function change(n){return n===null?'待核账':n===0?'暂未变化':(n>0?'净减 ':'净增 ')+Math.abs(n)+' 积分'}
function average(x){return Number((x.cost/x.minutes).toFixed(3))}
function priceKey(x){return [x.card.resource,x.card.accelerator,x.minutes].join('/')}
function currentPrice(x){return selectedCard.value && priceKey(x)===priceKey({card:selectedCard.value,minutes:minutes.value})}
function recordPrice(q){
  const {card,cost,balance,gpu,minutes,blocked,advisory_only,quote_id}=q
  const row={card,cost,balance,gpu,minutes,blocked,advisory_only,quote_id,observed:q.observed??Math.floor(Date.now()/1000)}
  prices.value=[row,...prices.value.filter(p=>priceKey(p)!==priceKey(row))].slice(0,30)
  wallet.value.balance=balance
  wallet.value.observed=row.observed
}
function clearWallet(){
  wallet.value=emptyWallet()
  billError.value=''
  prices.value=[]
}
function syncBill(row){
  if(!row)return
  if(row.error){billError.value='自动记账未确认，请保留官网账单并手动核实。';return}
  wallet.value.rows=[row,...wallet.value.rows.filter(x=>x.id!==row.id)]
  wallet.value.observed=row.checked??row.created
  wallet.value.balance=row.closing??row.opening
}
async function billing(action,row){
  if(busy.value)return
  const args={key:linkKey.value}
  if(action==='compare'||action==='meter'){
    if(!selectedCard.value||!wholeMinutes.value)return
    Object.assign(args,{card:selectedCard.value,minutes:minutes.value})
    offer.value=null
    pay.value=false
  }
  if(action==='meter' && !window.confirm('只登记开机前余额和报价，不会启动算力。官网繁忙时可能需要排队，请勿重复申请。确认记账？'))return
  if(action==='checkout'){
    if(!window.confirm('请确认已在官网停机。将记录当前余额，差额可能包含其他消费。'))return
    args.id=row.id
  }
  if(action==='recheck'){
    if(!window.confirm('将再次读取官网停机状态和当前余额并追加补采记录，不会覆盖原核对值。确认补采？'))return
    args.id=row.id
  }
  if(action==='declare'){
    const raw=window.prompt('请按本人官网账单填写该场实扣积分，未知请取消。')
    if(raw===null)return
    if(!/^(0|[1-9][0-9]{0,8})$/.test(raw)){billError.value='请填写非负整数积分';return}
    if(!window.confirm('已核对 '+when(row.created)+' '+row.gpu+' 的账单实扣为 '+raw+' 积分？登记后不可重复录入。'))return
    Object.assign(args,{id:row.id,points:Number(raw),confirmed:true})
  }
  busy.value=true
  billError.value=''
  try{
    const {balance,observed,rows,preview}=await api.attended(action,args)
    wallet.value={balance,observed,rows}
    if(managed.value?.task){
      const match=rows.find(item=>item.id===managed.value.task)
      if(match)managed.value.points=match
    }
    if(preview)recordPrice(preview)
  }catch(e){
    clearWallet()
    billError.value=e.message+'。本机历史未删除，请核实账号后刷新。'
  }finally{busy.value=false}
}
async function downloadBills(){
  if(busy.value || (managed.value && !finished.value))return
  busy.value=true
  billError.value=''
  try{
    const {rows}=await api.attended('history',{key:linkKey.value})
    wallet.value.rows=rows
  }catch(e){
    clearWallet()
    billError.value='无法核对登录账号或完整账本，暂不导出。请重新登录后刷新。'
    return
  }finally{busy.value=false}
  const data={format:'utt.points/1',unit:'积分',declared_source:'本人对照账单录入',net_source:'开机前余额减去停机后余额',...wallet.value}
  const a=document.createElement('a')
  a.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}))
  a.download='UTT-Points.json'
  a.click()
  setTimeout(()=>URL.revokeObjectURL(a.href),30000)
}
const whole=computed(()=>[minutes.value,points.value].every(n=>Number.isSafeInteger(n)&&n>0))
const phaseNames={starting:'已提交，正在核对本场',workspace:'本人工作区已就绪',working:'本场已连接',stopping:'正在核实停机',stopped:'已停机',uncertain:'需立即核实'}
const finished=computed(()=>['uncertain','stopped'].includes(managed.value?.phase))
let watchTimer, quoteTimer
async function getQuote(){
  busy.value=true
  pay.value=false
  offer.value=null
  attendedError.value=''
  clearTimeout(quoteTimer)
  try {
    offer.value=await api.attended('quote',{key:linkKey.value,card:selectedCard.value,settings:settings(),minutes:minutes.value,budget:points.value})
    wallet.value.rows=offer.value.history
    recordPrice(offer.value)
    quoteTimer=setTimeout(()=>{offer.value=null;pay.value=false},60000)
  }catch(e){clearWallet();attendedError.value=e.message}
  finally{busy.value=false}
}
function updateManaged(result){
  managed.value=result
  syncBill(result.points)
  if(result.remote?.state){
    remote.value=result.remote
    if(remote.value.state==='ready')preflightReceipt.value=remote.value
  }
  clearTimeout(watchTimer)
  if(!closed && !finished.value) watchTimer=setTimeout(watchJob,2000)
}
async function startJob(){
  if(busy.value || !pay.value || !offer.value?.allowed || managed.value)return
  if(!window.confirm(`本次允许使用最多 ${points.value} 积分，启动 ${offer.value.gpu} 单卡 ${minutes.value} 分钟。确认开机？`))return
  busy.value=true
  attendedError.value=''
  clearTimeout(expiry)
  try{
    updateManaged(await api.attended('start',{key:linkKey.value,ticket:offer.value.ticket,settings:settings(),authorize:true}))
  }catch(e){
    updateManaged({phase:'uncertain',remaining:0})
    attendedError.value=e.message+'。请先到官网核实，勿重复提交。'
  }finally{offer.value=null;pay.value=false;busy.value=false}
}
async function watchJob(){
  if(closed || !managed.value || finished.value)return
  if(busy.value){watchTimer=setTimeout(watchJob,1200);return}
  busy.value=true
  try{updateManaged(await api.attended('monitor',{key:linkKey.value}))}
  catch(e){attendedError.value='连接未确认，请立即在官网查验实例状态。';watchTimer=setTimeout(watchJob,3500)}
  finally{busy.value=false}
}
async function cancelJob(){
  if(!window.confirm('确认结束本次工作区？未保存的结果可能丢失。'))return
  busy.value=cancelling.value=true
  try{updateManaged(await api.attended('cancel',{key:linkKey.value}))}
  catch(e){attendedError.value='取消结果待核实，请立即到官网查验。'}
  finally{busy.value=false}
}
const cap = ref('')
const capValid = computed(() => cap.value === '' ||
  (/^(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,3})?$/.test(cap.value) && Number(cap.value)>0))
const overExport = computed(() => !!record.value.exported_limit && Number(cap.value) > Number(record.value.exported_limit))
const limit = computed(() => {
  const limits = [capValid.value && cap.value, record.value.exported_limit].filter(Boolean)
  // Round the catalog down to the portable setting's precision, never up.
  if (inventory.value?.max_bytes) limits.push(String(Math.floor((selectedCard.value?.capacity ?? inventory.value.max_bytes) / 2**30 * 1000) / 1000))
  return limits.sort((a,b) => Number(a)-Number(b))[0]
})
const submitted = computed(() => limit.value ? {...choice.value, vram_gib:limit.value} : choice.value)
watch([cardIndex,minutes,points,checkedProject,inventory,submitted,project],()=>{
  offer.value=null
  pay.value=false
  clearTimeout(quoteTimer)
},{deep:true})
const automatic = computed(() => !!(inventory.value?.max_bytes || device.value || record.value.exported_limit))
const budget = computed(() => Math.min(limit.value ? Math.floor(Number(limit.value)*2**30) : Infinity, device.value?.free ?? Infinity))
const exceeds = n => !!n && n > budget.value
const tight = n => !!n && n > 0.9 * budget.value
function category(item) {
  const n = item.estimated_bytes
  return !n ? 'unknown' : exceeds(n) ? 'over' : tight(n) ? 'tight' : 'fit'
}
const counts = computed(() => {
  const result = {fit:0, tight:0, over:0, unknown:0}
  for (const item of candidates.value) result[category(item)]++
  return result
})
const visible = computed(() => automatic.value && !showAll.value
  ? candidates.value.filter(item => category(item) === 'fit') : candidates.value)
const estimate = computed(() => candidates.value.find(x => x.repo === choice.value.repo && x.ref === choice.value.ref)?.estimated_bytes)
const overEstimate = computed(() => exceeds(estimate.value) || budget.value === 0)
let expiry
function forget() {
  cardIndex.value=""
  clearTimeout(expiry)
  inventory.value = null
  message.value = ''
  lookupError.value = ''
  showAll.value = stale.value = approved.value = false
}
async function lookup() {
  busy.value = true
  forget()
  try {
    const result = own.value ? await api.attended('inventory',{key:linkKey.value}) : await api.inventory(site.value)
    if (closed) return
    stale.value = true
    if (!Number.isSafeInteger(result.max_bytes) || result.max_bytes <= 0) {
      lookupError.value = '未识别可用的 Jupyter 单卡规格。请核对官网资源，或直连工作区实测。'
      return
    }
    stale.value = false
    inventory.value = result
    expiry = setTimeout(() => {
      if (channel.value) return // paired sessions keep the lower ceiling and measure hardware
      stale.value = true
      inventory.value = null
      showAll.value = false
      approved.value = false
      lookupError.value = '目录已过期。'
    }, (result.ttl ?? 300)*1000)
  } catch (e) { stale.value = true; lookupError.value = e.message }
  finally { busy.value = false }
}
async function refreshDevice() {
  busy.value = true
  approved.value = showAll.value = false
  deviceError.value = ''
  try {
    const result = await channel.value('capacity', {})
    if (!Number.isSafeInteger(result.total) || !Number.isSafeInteger(result.free) ||
        result.free < 0 || result.total <= 0 || result.free > result.total) throw new Error()
    device.value = result
  } catch {
    deviceError.value = '未取得最新空闲显存。请刷新，预检时会重新检查。'
  } finally { busy.value = false }
}
function hint(n) {
  if (!n) return '资料不足，需工作区预检'
  return '预计需要 ' + size(n) + (exceeds(n) ? '，超出上限，请选更小的模型' : tight(n) ? '，显存紧张，建议选更小的模型' : '')
}
const matches = computed(() => Object.keys(submitted.value).length === Object.keys(record.value.choice || {}).length &&
  Object.keys(submitted.value).every(k => submitted.value[k] === record.value.choice?.[k]))
const valid = computed(() => (!own.value || projectValid.value) && !stale.value && capValid.value && !overExport.value && !overEstimate.value && /^[\w.-]+\/[\w.-]+$/.test(choice.value.repo) && /^[\w.-]+$/.test(choice.value.ref)
  && Number.isInteger(choice.value.seconds) && choice.value.seconds >= 150 && choice.value.seconds <= 600)
const size = n => (n / 2**30).toFixed(2) + ' GiB'
let timer, closed = false
watch([project,submitted],()=>{checkedProject.value=null; message.value=''}, {deep:true})
watch([choice,cap], () => { approved.value = false; message.value = '' }, {deep:true})
async function download() {
  busy.value = true
  try {
    const file = await api.deploymentBook(settings())
    const url = URL.createObjectURL(file)
    const a = document.createElement('a')
    a.download = 'UTT-Deploy.ipynb'
    a.href = url
    a.click()
    setTimeout(() => URL.revokeObjectURL(url), 30000)
    message.value = '已生成 UTT-Deploy.ipynb。选择手动上传或网站发送其中一种方式，勿重复运行。手动上传请保留原文件名，使用 Python 3 内核。'
  } catch(e) { message.value = e.message }
  finally { busy.value = false }
}
function disconnect() {
  clearTimeout(timer)
  channel.value = null
  device.value = null
  deviceError.value = ''
  forget()
  password.value = ''
  approved.value = false
  record.value = {}
  message.value = '已断开。工作区程序和算力不会自动停止。'
}
async function pair() {
  busy.value = true
  try {
    const pending = connect(port.value, password.value)
    password.value = ''
    const link = await pending
    const state = await link('status',{})
    if (closed) return
    channel.value = link
    if (stale.value) forget()
    clearTimeout(expiry)
    if (state.choice) {
      const {vram_gib, ...base} = state.choice
      choice.value = base
      cap.value = vram_gib || ''
    }
    apply(state)
    if (channel.value && !running.value) await refreshDevice()
  } catch { message.value = '未能连接，请核对网站地址、私有转发端口和本场口令。' }
  finally { busy.value = false }
}
function apply(state) {
  const previousTicket = record.value.ticket
  record.value = state
  if (state.memory && state.state === 'ready' && record.value.ticket !== previousTicket) { deviceError.value = ''; device.value = {total:state.total,free:state.free} }
  if (state.state === 'ready' && !state.memory) {
    disconnect()
    message.value = '工作区程序版本较旧，请结束本场并使用新版导出文件。'
    return
  }
  message.value = ''
  if (final.value) { channel.value = null; device.value = null; clearTimeout(expiry) }
  if (running.value && !closed) timer = setTimeout(() => send('status'), 1200)
}
async function send(op, data={}) {
  clearTimeout(timer)
  busy.value = true
  approved.value = false
  try { apply(await channel.value(op,data)) }
  catch {
    message.value = '未确认操作结果或授权已过期。请先查询本场状态，禁止重复执行。'
    record.value = {state:'unknown'}
  } finally { busy.value = false }
}
function preview() { send('preview', {choice:{...submitted.value}, allow_metadata:true}) }
function run() {
  if (approved.value && valid.value && matches.value && !busy.value && record.value.state === 'ready') send('run', {ticket:record.value.ticket, confirmed:true})
}
onBeforeUnmount(() => {
  closed = true
  clearInterval(sessionTimerHandle)
  clearTimeout(watchTimer)
  clearTimeout(quoteTimer)
  clearTimeout(progressTimer)
  clearTimeout(bootPollTimer)
  clearTimeout(timer)
  clearTimeout(expiry)
  if (channel.value) disconnect()
})
</script>

<style scoped>
.deploy-header { padding-bottom: 14px; border-bottom: 1px solid var(--el-border-color-light, #edf2f7); margin-bottom: 14px; align-items: flex-start }
.deploy-header > div { flex: 1 1 520px; min-width: 0 }
.deploy-header .tag { flex-shrink: 0; align-self: flex-start }
.cloud-steps { margin: 8px 0 18px; padding: 14px 12px 10px; background: #f8fafc; border: 1px solid var(--el-border-color, #e2e8f0); border-radius: 12px }
.points{padding:16px 18px;border:1px solid #a7f3d0;background:#f4fbf8;border-radius:12px;margin:16px 0}
.points .balance{font-size:26px;font-weight:700;color:#047857;font-variant-numeric:tabular-nums;letter-spacing:-0.02em}
.points small{font-size:13px;font-weight:500}
.points header p{font-size:12px;margin:2px 0 0}
.points table{font-size:13px;background:#fff;font-variant-numeric:tabular-nums;border-collapse:collapse;border-radius:8px;overflow:hidden;border:1px solid #d1fae5}
.points th{background:#ecfdf5;color:#065f46;font-weight:600;padding:9px 10px}
.points td{padding:9px 10px;vertical-align:middle}
.points .scroll{overflow-x:auto;border-radius:8px}
.points .chosen{background:#eff6ff}
.points .btn{white-space:nowrap}
.points td,.points th{min-width:58px;white-space:nowrap}
.points td:first-child{white-space:normal;min-width:210px;max-width:340px;line-height:1.5}
.points td.ledger-actions-cell{white-space:normal;min-width:200px}
.ledger-actions{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.points .actions{align-items:end}

.own {padding:16px 18px; background:#f8fafc; border:1px solid var(--el-border-color,#e2e8f0); border-radius:12px; margin:14px 0}
.own h4 {font-size:15px; margin:6px 0 8px; color:#0f172a; font-weight:650}
.own .wide {flex:1; min-width:220px}
.own fieldset {padding:0; border:0; min-width:0}
.own textarea,.own pre {font:inherit; border:1px solid #cbd5e1; padding:10px; border-radius:8px; background:#fff; max-height:190px; overflow:auto}
.own pre {font:13px var(--font-mono,monospace); white-space:pre-wrap}
.targets {display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:12px}
.deploy { padding: 22px 24px; font-size: 14px; line-height: 1.6; overflow-wrap: anywhere }
header,.actions,.stats,.modes { display:flex; flex-wrap:wrap; align-items:center; gap:12px }
header { justify-content:space-between }
p { color:#475569; margin:8px 0 }
.tag { font-weight:600 }
.modes { gap:6px; margin:14px 0 8px }
.modes button { font:inherit; padding:6px 14px; color:#334155; border:1px solid #cbd5e1; border-radius:8px; background:#fff; cursor:pointer; transition:all .15s }
.modes button[aria-pressed=true] { background:#eff6ff; color:#1d4ed8; border-color:#93c5fd; font-weight:600 }
.fields { display:grid; grid-template-columns:2fr 1.2fr 1fr 1fr; gap:12px; border:none; margin:16px 0; padding:0; min-width:0 }
label {display:grid; gap:4px; min-width:0}
input:not([type=checkbox]),select { width:100%; min-width:0; padding:8px 11px; border:1px solid #cbd5e1; border-radius:8px; font:inherit; background:#fff }
input:not([type=checkbox]):focus,select:focus { outline:none; border-color:var(--el-color-primary,#2563eb); box-shadow:0 0 0 3px rgba(37,99,235,0.14) }
.actions { align-items:end; margin:12px 0 }
.actions span { color:#475569; align-self:center; font-size:13px }
.pair,.session { border-top:1px solid #e2e8f0; padding-top:14px }
.receipt { padding:18px; border-radius:12px; background:#f8fafc; border:1px solid var(--el-border-color,#e2e8f0) }
.consent { display:grid; grid-template-columns:auto 1fr; align-items:start; gap:10px; margin:12px 0; cursor:pointer; line-height:1.65 }
.consent input { width:auto; margin-top:4px }
.consent-text { display:inline; white-space:normal; word-break:break-word; color:#1e293b }
table { width:100%; text-align:left; margin-top:8px }
th,td { padding:8px 10px; border-bottom:1px solid #e2e8f0 }
.inventory { background:#f0fdf9; border:1px solid #99f6e4; padding:14px 16px; border-radius:12px; margin-top:14px }
.inventory .actions { margin:0 0 6px; align-items:center }
.inventory p { margin:5px 0; font-size:13px }
.inventory b { color:#0f766e }
.memory { background:#f8fafc; border-left:4px solid var(--el-color-primary,#2563eb); padding:10px 14px; border-radius:0 8px 8px 0; margin-bottom:12px }
.memory p { margin:2px 0 0; font-size:13px }
.measured { margin-top:12px; padding:14px 16px; background:#fff; border:1px solid #dbeafe; border-radius:10px; color:#1e293b }
.gpu-telemetry-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:8px 14px }
.gpu-metric { padding:8px 11px; background:#f8fafc; border:1px solid #e2e8f0; border-radius:8px; font-size:13px }
.vram-bar-wrap { margin-top:10px; display:grid; gap:4px }
.measured meter { display:block; width:100%; height:14px; margin:4px 0 }
.boot-box{margin:10px 0;padding:14px 16px;border:1px solid #93c5fd;background:#eff6ff;border-radius:10px}
.boot-status{margin:8px 0;padding:11px 14px;border:1px solid #6ee7b7;background:#ecfdf5;border-radius:10px;color:#065f46;font-size:13px}
.boot-status.warning{border-color:#fcd34d;background:#fffbeb;color:#92400e}
.boot-status.danger{border-color:#fda4af;background:#fef2f2;color:#991b1b}
.stop-bar{margin-top:14px;padding:14px 16px;border:1px solid #fecaca;background:#fef2f2;border-radius:10px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px}
.btn-danger-outline{border:1px solid #dc2626;background:#fff;color:#b91c1c;font-weight:600}
.btn-danger-outline:hover:not(:disabled){background:#fee2e2;color:#991b1b;border-color:#b91c1c}
.legacy-modes{margin-top:14px;padding:12px 14px;border:1px solid var(--el-border-color,#e2e8f0);border-radius:10px;background:#fff}
.warning { margin:12px 0 0; color:#92400e; font-size:13px }
.danger { color:#b91c1c }
summary { cursor:pointer; color:#1d4ed8; font-weight:600 }
@media(max-width:780px){.fields{grid-template-columns:1fr 1fr}.fields label:first-child{grid-column:1/-1}.deploy{padding:14px}}
</style>
