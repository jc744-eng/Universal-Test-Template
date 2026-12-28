<template>
<section class="card cloud-frame" aria-label="AUP 云端">
 <div class="v4-actions cloud-line">
  <strong>AUP 运行环境</strong>
  <span class="pill" :class="channel==='login'?'pill-warning':key?'pill-success':'pill-muted'">{{channel==='login'?'等待登录':key?(boot.phase==='stopped'?'已确认停机':boot.lab_ready?'工作区已就绪':boot.active?'开机处理中':'已连接控制页'):'未连接'}}</span>
  <span class="muted small" v-if="key">{{site}}</span>
  <span class="spacer"></span>
  <button v-if="key" class="btn btn-sm" :disabled="!!busy||checkingLogin||!!boot.active||!!session.active||lab" @click="close">断开连接</button>
  <button v-if="key&&channel!=='login'" class="btn btn-primary" :disabled="!!busy||boot.active&&!boot.lab_ready" @click="sync">同步余额与算力</button>
 </div>
 <slot name="profiles" />
 <div v-if="!key" class="connect-row">
  <label class="field">AUP 站点<input v-model.trim="site" @input="invalidateSite" @blur="profile" class="input" placeholder="https://你的站点" :disabled="!!busy" /></label>
  <button class="btn btn-primary" v-if="bound" :disabled="!!busy" @click="connect('browser')">使用已授权浏览器</button>
  <button class="btn btn-primary" :disabled="!!busy||!site" @click="connect('auto')">{{busy==='正在检测登录状态…'?busy:'连接 AUP'}}</button>
  <button v-if="saved" data-testid="tag-profile-saved" class="btn" :disabled="!!busy" @click="forget">清除登录态</button>
  <small class="connecting-hint" :class="error?'bad':'muted'" aria-live="polite">{{error || '后台检查本站的专用登录状态。未登录时自动弹出登录窗口，登录成功后自动连接。'}}</small>
 </div>
 <div v-if="key&&channel==='login'&&!boot.active&&!session.active" class="v4-actions v4-note">
  <span aria-live="polite">{{busy || error || message || '请在独立窗口完成登录，工作台将自动转入后台。'}}</span>
  <button class="btn btn-sm" :disabled="!!busy||checkingLogin" @click="checkLogin(true)">重新检测</button>
 </div>
 <div v-if="pending&&!boot.active&&channel!=='login'" class="alert alert-warning">存在待核实的开机记录，请核实官网状态。
  <button class="btn btn-sm" @click="reconcile" :disabled="!!busy||!key">复核停机</button></div>
 <div v-if="!connected" class="cloud-intro">
   <div class="cloud-start">
    <h3>用 AUP 运行开源模型</h3>
    <span>使用自己的普通用户账号。连接和查看报价不会启动 GPU。</span>
   </div>
   <ol class="cloud-steps">
     <li><UiIcon name="connect"/><strong>连接站点</strong><span>输入站点根地址，用独立窗口完成登录。</span></li>
     <li><UiIcon name="models"/><strong>选择算力</strong><span>核对显存、时长与积分预算，确认后开机。</span></li>
     <li><UiIcon name="download"/><strong>新建模型</strong><span>在「新建模型」里选择 AUP，保存并预检后确认加载。</span></li>
   </ol>
 </div>
 <div v-if="connected" class="cloud-grid">
  <div class="cloud-form">
   <div class="pair4">
    <label class="field">运行环境<select class="select" v-model="resource" id="environment" :disabled="locked||!resources.length" @change="accelerator=''">
     <option value="">{{resources.length?'选择环境':'等待同步'}}</option><option v-for="id in resources" :value="id" :key="id">{{title(id)}}</option>
    </select></label>
    <label class="field">GPU 规格<select class="select" id="gpu" v-model="accelerator" :disabled="locked||!resource"><option value="">请选择 GPU</option><option v-for="x in gpus" :key="x.accelerator" :value="x.accelerator">{{x.name}} · {{x.label}}</option></select></label>
   </div>
   <div v-if="!resource" class="storage-line">{{lab?'已连接当前工作区，文件管理无需 GPU。':!resources.length&&!boot.active?'请点击「同步余额与算力」，再选择 GPU 并查询官网报价。':'请从本站目录选择支持模型加载的 GPU 环境。'}}</div>
   <div v-else class="storage-line" :class="{temporary:!preferred}">
    <span>{{preferred?'本站首选 · 请核对持久存储':'请核实存储策略，临时文件可能随停机清除。'}}</span>
    <button class="btn btn-sm" :disabled="!!busy" @click="mark">{{preferred?'取消首选':'设为本站首选'}}</button>
   </div>
   <details v-if="inventory.cpu_profiles?.length" class="small muted">
    <summary>CPU 环境 · {{inventory.cpu_profiles.length}} 个，管理已连接工作区的文件</summary>
    <div v-for="x in inventory.cpu_profiles" :key="x.resource">{{title(x.resource)}} · {{x.name}}</div>
   </details>
   <div class="pair4">
    <label class="field">运行时长（分钟）<input class="input" type="number" min="1" max="240" step="1" id="minutes" v-model.number="minutes" :disabled="locked"/></label>
    <label class="field">预算上限（积分）<input class="input" type="number" min="1" id="budget" v-model.number="budget" :disabled="locked" placeholder="自行设置"/></label>
   </div>
   <div v-if="!running" class="v4-actions">
    <button class="btn btn-sm" v-for="n in [15,30,60]" :key="n" :disabled="locked" @click="minutes=n">{{n}} 分钟</button>
    <span class="spacer"></span><button class="btn" :disabled="locked||!validTime||!card" @click="price">查询官网报价</button>
   </div>
   <CloudCountdown v-if="running" :focus-request="visible?clockRequest:0">
    <button type="button" class="btn btn-sm" aria-label="为本场新建模型" @click="emit('configure')"><UiIcon name="plus"/>新建模型</button>
   </CloudCountdown>
   <section v-else class="points-panel" aria-label="本场积分预估" data-testid="aup-points" aria-live="polite">
    <div>
     <span>账户余额</span>
     <strong v-if="points.available!==null">{{points.available.toLocaleString()}} <small>积分</small></strong>
     <b v-else>待同步</b>
    </div>
    <div>
     <span>本场报价</span>
     <strong v-if="points.cost!==null">{{points.cost.toLocaleString()}} <small>积分</small></strong>
     <b v-else>{{quote?'暂无报价':'待查价'}}</b>
    </div>
    <div :class="{shortfall:points.remaining<0}">
     <span>{{points.remaining<0?'积分缺口':'预计剩余积分'}}</span>
     <strong v-if="points.remaining!==null">{{Math.abs(points.remaining).toLocaleString()}} <small>积分</small></strong>
     <b v-else>{{quote?.blocked?'不可申请':'—'}}</b>
    </div>
   </section>
   <div v-if="quote?.advisory_only&&!quote.blocked" class="alert alert-warning" role="status" data-testid="capacity-advisory">{{capacityNotice}}</div>
   <div v-if="matching" class="match-note" role="status">
    <div class="v4-actions"><strong>匹配旧缓存 · {{matching.location}}</strong>
     <button class="btn btn-sm" :disabled="!!busy" @click="cancelMatch">取消匹配</button>
    </div>
    <span>预检会核对完整缓存编号，匹配前不会加载。</span>
   </div>
   <div v-if="lab && validRepo && !session.ready" class="selected-model">
    <div class="v4-actions"><strong>{{boundProfile?.label || choice.repo}}</strong>
     <button class="btn btn-sm" :disabled="!!busy" @click="emit('configure',boundProfile)">{{boundProfile?'编辑档案':'配置此模型'}}</button>
    </div>
    <small>{{boundProfile?choice.repo+' · ':''}}{{choice.ref}} · {{choice.dtype==='float16'?'FP16':'BF16'}} · {{keep?'保留到 UTT-Models':'不另存副本'}}</small>
    <small v-if="prepared && session.context_limit">预检总上下文 {{session.context_limit.toLocaleString()}} Token</small>
   </div>
  </div>
  <div class="cloud-stats">
   <div class="chip4"><div class="v4-icon"><UiIcon name="models"/></div><div><b>{{meter?.device||card?.name||'等待选择 GPU'}}</b><div class="muted small">{{card?'目录显存 '+card.label:'暂无目录规格'}}{{limits?.cpu_cores?' · '+limits.cpu_cores+' CPU':''}}{{limits?.host_ram_label?' · 内存 '+limits.host_ram_label:''}}</div></div></div>
   <div class="v4-actions"><b>当前可用显存</b><span class="spacer"></span><button class="btn btn-sm" @click="memory" :disabled="!!busy||(!lab&&!boot.lab_detected)">刷新显存</button></div>
   <div class="v4-actions"><strong class="number4">{{gib(meter?.vram_free)}}</strong><span class="spacer"></span><small class="muted">{{meter?'采样于 '+stamp(meter.updated_at):'开机后读取'}}</small></div>
   <div class="bar4"><i :style="{width:usedPct+'%'}"></i></div>
   <div class="v4-actions muted small"><span>已用 {{meter?gib(meter.vram_total-meter.vram_free):'—'}}</span><span class="spacer"></span>总量 {{gib(meter?.vram_total)}}</div>
   <div class="statrow"><span>{{session.ready?'加载前后占用差':'模型需求估算'}}</span><b>{{gib(session.ready?session.vram_used:prepared?session.required_vram:null)}}</b></div>
   <div class="statrow" v-if="!session.ready"><span>预计加载后剩余</span><b>{{prepared&&meter?gib(meter.vram_free-session.required_vram):'—'}}</b></div>
   <div v-if="prepared||session.ready" class="small muted wrap4">{{session.repo}} · {{session.commit?.slice(0,12)}} · {{session.license||'许可未知'}}<br>
   {{session.ready?'本次复用 '+(session.reused_files||0)+' 个文件，下载 '+(session.downloaded_files||0)+' 个文件':prepared?(session.can_load?'预检通过':'预检未通过，请核对显存、内存和磁盘'):'配置已变化，请重新预检'}}</div>
   <div v-if="prepared&&Number.isSafeInteger(session.reusable_files)" class="cloud-files" data-testid="model-presence">
    <b>已找到 {{session.reusable_files}} / {{session.file_count}} 个文件 · {{formatBytes(session.reusable_bytes)}}</b>
    <span v-if="session.missing_files">预计还需下载 {{session.missing_files}} 个 · {{formatBytes(session.missing_bytes)}}</span>
    <span v-else class="v4-live">文件齐全，加载时逐一校验内容</span>
    <span v-if="keep&&session.retain_bytes">另需 {{formatBytes(session.retain_bytes)}} 用于保留云端副本</span>
   </div>
   <div v-if="session.ready" class="cloud-files" data-testid="model-ready">
    <b>模型已就绪</b>
    <span v-if="session.retained">已保留在 <code>~/UTT-Models/{{session.repo}}/{{session.commit}}/</code></span>
    <span v-else>没有新建保留副本。卸载将清理本次临时文件。</span>
   </div>
  </div>
 </div>
 <CloudOperation v-if="connected&&pendingTask" :operation="operation" :label="busy" :elapsed="elapsed" :issue="progressIssue"/>
 <div v-if="connected" ref="actions" class="v4-actions cloud-bottom">
  <span role="status" class="v4-result" :class="{bad:error||quote?.blocked||(!busy&&loadBlock)}">{{operation.active?operation.title:busy||error||priceHint||loadBlock||message||modelHint}}</span>
  <button v-if="boot.active||lab" data-testid="btn-session-stop" class="btn btn-danger" :disabled="!!busy" @click="stop">停机并核账</button>
  <button v-if="boot.active&&!lab" class="btn" :disabled="!!busy" @click="poll">查看状态</button>
  <button v-if="!lab&&!boot.active" class="btn btn-primary" :disabled="!!busy||!canBoot" @click="start">开机</button>
  <template v-if="lab">
   <button v-if="!session.ready&&validRepo" class="btn" :disabled="!!busy" @click="prepare">预检模型</button>
   <button v-if="!session.ready&&validRepo" class="btn btn-primary" :disabled="!!busy||!prepared||!!loadBlock" @click="load">加载模型</button>
   <button v-if="session.ready" class="btn" :disabled="!!busy" @click="unload">卸载模型</button>
   <button v-if="session.ready && loadedProfile" class="btn btn-primary" :disabled="!!busy" @click="use">用于实践 1</button>
   <button v-else-if="session.ready && !hasLoadedProfiles" class="btn btn-primary" :disabled="!!busy" @click="emit('configure')">新建参数档案</button>
  </template>
 </div>
 <details v-if="connected" class="ledger4" data-testid="cloud-history">
   <summary>使用历史与积分账本<span v-if="historyReady"> · 本机 {{rows.length}} 场</span><span v-else-if="historyError"> · 待刷新</span></summary>
   <section aria-label="AUP 官网使用历史">
     <div class="v4-actions"><strong>官网最近会话</strong>
       <button class="btn btn-sm" :disabled="!!busy" @click="readUsage">{{usage?'刷新官网历史':'读取官网历史'}}</button>
       <small v-if="usage" class="muted">官网共计 {{usage.total}} 场 · 最近同步 {{stamp(usage.observed)}}</small>
     </div>
     <p class="muted small">只读当前站点已登录账号的 Usage 页，最多显示最近 20 场。会话记录仅在此页面查看，实际扣费以官网账单为准。</p>
     <p v-if="usageError" class="bad" role="alert">{{usageError}}</p>
     <p v-else-if="usage&&!usage.recent.length" class="muted small" role="status">官网没有返回最近会话。</p>
     <div v-else-if="usage" class="table-wrap">
       <p v-if="usage.recent.some(row=>typeof row.start==='string')" class="muted small">标有「站点时间」的记录未提供时区，保留官网原值。其余时间按本机时区显示。</p>
       <table class="table"><thead><tr><th>开始时间</th><th>结束时间</th><th>加速器</th><th>状态</th></tr></thead>
         <tbody><tr v-for="(item,index) in usage.recent" :key="index">
           <td>{{localTime(item.start)}}</td><td>{{item.end==null?'—':localTime(item.end)}}</td>
           <td>{{item.gpu||'未提供'}}</td><td>{{usageStates[item.status]||'待核实'}}</td>
         </tr></tbody>
       </table>
     </div>
   </section>
   <section aria-label="本机积分账本">
   <div class="v4-actions"><strong>本机积分账本</strong><button :disabled="!!busy" class="btn btn-sm" @click="refreshBill">刷新余额</button><button v-if="rows.length" class="btn btn-sm" @click="exportBill">导出账单</button></div>
   <p class="muted small">按站点和账号保存在本机，重连后可继续核账。余额差可能包含其他消费。</p>
   <p v-if="historyError" class="bad" role="alert">
     {{historyError}} <button :disabled="!!busy" class="btn btn-sm" @click="restoreHistory">重新读取账本</button>
   </p>
   <p v-else-if="!historyReady" role="status" class="muted small">正在核对本机账本…</p>
   <p v-else-if="historyReady&&!rows.length" role="status" class="muted small">当前账号在这台电脑上还没有开机记录。</p>
   <div v-for="row in rows" :key="row.id" class="v4-actions"><span>{{new Date(row.created*1000).toLocaleString()}} · {{row.gpu}} · {{row.opening}} → {{row.closing??'待核账'}}</span>
   <button v-if="row.closing==null" :disabled="!!busy||!!boot.active||lab" class="btn btn-sm" @click="settle(row)">核对余额</button><template v-else>
    <span v-if="row.rechecks?.length">补采 {{row.rechecks.at(-1).balance}}</span>
    <span v-if="row.declared!=null">实扣 {{row.declared}}</span>
    <template v-else>
     <button class="btn btn-sm" :disabled="!!busy||!!boot.active||lab" @click="recheck(row)">补采余额</button>
     <button class="btn btn-sm" :disabled="!!busy" @click="declare(row)">登记实扣</button>
    </template>
    <button class="btn btn-sm" :disabled="!!busy" @click="attach(row)">关联本场实验</button>
   </template></div>
   </section>
 </details>
</section>
</template>
<script setup>
import {ref,computed,inject,watch,onMounted,onBeforeUnmount,nextTick} from 'vue'
import {api} from '../api'
import UiIcon from './UiIcon.vue'
import CloudOperation from './CloudOperation.vue'
import CloudCountdown from './CloudCountdown.vue'
import {sessionChange} from '../cloudTime'
import {cloudTimeKey,provideCloudTime} from '../useCloudTime'
import {choiceIssue,formatBytes,quotePoints} from '../cloudDisplay'
import {identifyLegacy,confirmedLegacy} from '../legacyModels'
import {choose,liveLabel} from '../selection'
import {aupProfileIssue,sameAupVersion,profileForSession} from '../utils/aupProfiles'
const props=defineProps({runsDir:String,experiments:Array,visible:Boolean,editingAup:Boolean,profiles:{type:Array,default:()=>[]},profileId:String,clockRequest:Number})
const emit=defineEmits(['navigate','refresh','selection','configure'])
function read(k,d){try{return JSON.parse(localStorage.getItem('utt4.'+k)??'null')??d}catch{return d}}
function write(k,x){try{localStorage.setItem('utt4.'+k,JSON.stringify(x));return true}catch{error.value='浏览器未允许保存配置';return false}}
const site=ref(read('site','')),key=ref(''),saved=ref(false),channel=ref(''),browserSite=ref('')
const bound=computed(()=>!!browserSite.value&&site.value.replace(/\/$/,'').toLowerCase()===browserSite.value)
const boot=ref({}),pending=ref(false),session=ref({}),meter=ref(null),inventory=ref({}),rows=ref([]),balance=ref(null)
const cloudTime=inject(cloudTimeKey,null) || provideCloudTime(()=>false)
watch([boot,session],([current,model])=>{
 if(!applyingSnapshot)cloudTime.update(current,model)
},{flush:'sync'})
const connected=computed(()=>!!key.value&&channel.value!=='login')
const historyReady=ref(false),historyError=ref(''),usage=ref(null),usageError=ref('')
const usageStates={ACTIVE:'运行中',RUNNING:'运行中',COMPLETED:'已完成',STOPPED:'已停止',CANCELLED:'已取消',FAILED:'失败'}
const localTime=value=>typeof value==='string'?value+'（站点时间）':new Date(value*1000).toLocaleString()
const resource=ref(''),accelerator=ref(''),minutes=ref(15),budget=ref(''),quote=ref(null),keep=ref(true)
const message=ref(''),error=ref('')
const choice=ref({repo:'',ref:'main',dtype:'bfloat16'}),pinned=ref(read('cloud',[]))
const matching=ref(null)
const clean=c=>({repo:c.repo,ref:c.ref||'main',dtype:c.dtype})
const sameChoice=x=>x.repo===choice.value.repo&&x.ref===(choice.value.ref||'main')&&x.dtype===choice.value.dtype
const boundProfile=computed(()=>props.profiles.find(p=>p.id===props.profileId&&
  (session.value.ready?sameAupVersion(p,session.value):sameChoice(p))))
const loadedProfile=computed(()=>profileForSession(props.profiles,session.value,props.profileId))
const hasLoadedProfiles=computed(()=>props.profiles.some(p=>sameAupVersion(p,session.value)))
const repoIssue=computed(()=>choiceIssue(choice.value))
const validRepo=computed(()=>!repoIssue.value)
const validTime=computed(()=>Number.isSafeInteger(minutes.value)&&minutes.value>0&&minutes.value<=240)
const cards=computed(()=>inventory.value.cards||[])
const resources=computed(()=>[...new Set(cards.value.map(x=>x.resource))])
const title=id=>inventory.value.resource_limits?.[id]?.title||id
const limits=computed(()=>inventory.value.resource_limits?.[resource.value])
const gpus=computed(()=>cards.value.filter(x=>x.resource===resource.value))
const card=computed(()=>gpus.value.find(x=>x.accelerator===accelerator.value))
const pref=ref('')
const preferred=computed(()=>!!resource.value&&pref.value===resource.value)
function mark(){
 if(!preferred.value&&!confirm('只记录浏览器首选项，不能改变云端存储策略。确认下次优先选择该环境？'))return
 pref.value=preferred.value?'':resource.value;write('pref.'+site.value,pref.value)
}
let inventoryDeadline=0
function expireInventory(){
 if(!inventoryDeadline||Date.now()<inventoryDeadline||boot.value.active||lab.value)return false
 setInventory(null)
 return true
}
function setInventory(inv){
 quote.value=null
 inventoryDeadline=inv?Date.now()+1000*Math.min(300,inv.ttl??300):0
 inventory.value=inv||{}
 const savedPref=read('pref.'+site.value,null)
 const matches=resources.value.filter(x=>/^(?:custom[ _-]repos\s*(?:[\/→>·:]|-)\s*)?basic[ _-]gpu[ _-]environment$/i.test(title(x).trim()))
 pref.value=savedPref??(matches.length===1?matches[0]:'')
 const wanted=boot.value.active?boot.value.card?.resource:resource.value
 resource.value=resources.value.includes(wanted)?wanted:resources.value.includes(pref.value)?pref.value:''
 if(!inv)accelerator.value=''
 else if(boot.value.active)accelerator.value=boot.value.card?.accelerator||''
 else if(!card.value)accelerator.value=''
}
const capacityNotice='官网提示 GPU 资源繁忙，当前账号仍可申请。能否分配 GPU 以官网结果为准。'
const priceHint=computed(()=>{
 if(quote.value?.blocked)return ({
  capacity:'官网提示 GPU 资源繁忙，当前启动按钮不可用。请稍后重新查价。',
  disabled:'官网暂未启用开机按钮，请核对环境、时长和可用额度。',
  gpu_changed:'官网选中的 GPU 与目录不一致，请重新同步算力。'
 })[quote.value.block_reason]||'集群繁忙或该配置不可申请，已阻止开机。'
 if(boot.value.active||lab.value)return ''
 if(!validTime.value)return '运行时长须为 1 至 240 的整数，按官网限制核验'
 if(rows.value.some(r=>r.closing==null))return '上场未核账，请在积分账本核对余额'
 if(quote.value&&balance.value<quote.value.cost)return '余额不足'
 if(quote.value&&(!Number.isSafeInteger(budget.value)||budget.value<1||budget.value<quote.value.cost))return '请设置不低于报价的整数预算'
 return ''
})
const lab=computed(()=>!!key.value&&!!boot.value.lab_ready&&boot.value.phase!=='stopped')
const running=computed(()=>!!cloudTime.clock.value || !!boot.value.active || lab.value)
const points=computed(()=>quotePoints(balance.value,quote.value))
const locked=computed(()=>!!busy.value||!!boot.value.active||lab.value)
const modelLock=computed(()=>!!busy.value||!!session.value.ready)
const hasRoom=computed(()=>!keep.value||session.value.fits_retention!==false)
const loadBlock=computed(()=>{
 if(!lab.value||!prepared.value)return ''
 const s=session.value
 if(!meter.value)return '请刷新显存'
 if(s.fits_vram===false||meter.value.vram_free<s.required_vram)return '空闲显存不足，换用较小模型或释放显存后重新预检。'
 if(s.fits_ram===false)return '宿主机内存不足，请换用较小模型或更大内存的环境。'
 if(s.fits_disk===false)return '临时空间不足，请清理工作区后再预检。'
 if(!hasRoom.value)return '保留副本的空间不足，可取消保留或清理文件后重新预检。'
 if(!s.can_load)return '模型预检未通过，请重新检查配置。'
 if(boundProfile.value){
  const issue=aupProfileIssue(boundProfile.value,s.context_limit)
  if(issue)return issue+' 请编辑档案。'
 }
 return ''
})
const modelHint=computed(()=>lab.value
 ? session.value.ready?'模型已加载，请使用对应的参数档案。':!validRepo.value?'请在「新建模型」中选择工作区已有版本或填写模型 ID。':prepared.value?'预检通过，请确认后加载模型。':'工作区已就绪，请先预检模型。'
 : boot.value.active?'正在等待工作区就绪':'选择环境和 GPU 后查价')
const prepared=computed(()=>!matching.value&&session.value.state==='prepared'&&sameChoice(session.value))
const canBoot=computed(()=>!pending.value&&!!key.value&&!!card.value&&validTime.value&&!!quote.value&&!quote.value.blocked&&Number.isSafeInteger(quote.value.cost)&&quote.value.cost>=0&&Number.isSafeInteger(budget.value)&&budget.value>0&&budget.value>=quote.value.cost&&Number.isSafeInteger(balance.value)&&balance.value>=quote.value.cost&&!rows.value.some(r=>r.closing==null))
const gib=n=>Number.isFinite(n)?(n/1073741824).toFixed(2)+' GiB':'—'
const stamp=n=>new Date(n*1000).toLocaleTimeString()
const usedPct=computed(()=>meter.value?Math.max(0,Math.min(100,100*(1-meter.value.vram_free/meter.value.vram_total))):0)
watch([resource,accelerator,minutes],()=>{quote.value=null;message.value='';error.value=''}, {flush:'sync'})
watch([meter,lab,boot],()=>{liveLabel.value=lab.value?'AUP · '+(meter.value?'可用 '+gib(meter.value.vram_free):'运行中'):boot.value.active?'AUP · 开机中':''})
function removeBookmark(item){
 if(!pinned.value.includes(item)||!confirm('只移除 '+item.repo+' 的这条旧收藏？参数档案、云端文件和实验记录都会保留。'))return
 const next=pinned.value.filter(x=>x!==item)
 if(write('cloud',next))pinned.value=next
}
watch(()=>[choice.value.repo,choice.value.ref,choice.value.dtype],editChoice,{flush:'sync'})
function selectLoaded(){
 const id=loadedProfile.value?.id
 if(!id)return
 choose(id)
 emit('selection',id)
}
function use(){if(loadedProfile.value){selectLoaded();emit('navigate','practice-1')}}
function applyProfile(profile,check=false,legacy=null){
 if(modelLock.value||preview.value)return false
 if(legacy && !catalog.value?.models.some(row=>row.source==='legacy' && row.key===legacy.key))return false
 matching.value=legacy
 choice.value=clean(profile)
 keep.value=profile.retain!==false
 if(check&&lab.value){
  prepare()
  nextTick(()=>actions.value?.scrollIntoView({block:'nearest'}))
 }
 return true
}
let timer,loginTimer,dead=false,seq=0
const checkingLogin=ref(false)
function invalidateSite(){saved.value=false;seq++;error.value='';message.value=''}
async function profile(){
 const n=++seq
 if(!/^https:\/\/[a-z\d.-]+(?::\d{1,5})?\/?$/i.test(site.value)||key.value)return
 try{const r=await api.attendedStatus(site.value);if(n===seq)saved.value=!!r.profile_saved}catch{if(n===seq)saved.value=false}
}
// A response belongs to the connection, boot and model that issued it.
let generation=0,applyingSnapshot=false
const requests=new Map()
const obsolete=new Error('场次已变更，已忽略先前请求的结果。')
async function command(action,args={}){
 const ticket=generation
 requests.set(action,ticket)
 let result
 try{
  result=await api.attended(action,{key:key.value,...args})
 }catch(e){
  throw ticket!==generation?obsolete:e
 }finally{if(requests.get(action)===ticket)requests.delete(action)}
 if(ticket!==generation)throw obsolete
 return result
}
const supportsModels=ref(false)
const operation=ref({}),localTask=ref(''),progressIssue=ref(''),elapsed=ref(0)
const busy=computed(()=>localTask.value||(operation.value.active?operation.value.label:''))
const catalog=ref(null),catalogIssue=ref(''),preview=ref(null)
const fileAccess=computed(()=>props.editingAup&&props.visible&&lab.value&&supportsModels.value)
const fileStatus=ref('')
let fileVisit=0
function dismissPreview(){preview.value=null}
watch(fileAccess,()=>{fileVisit++;dismissPreview();fileStatus.value=''}, {flush:'sync'})
const actions=ref(null)
let started=0,tracking=false,clock,version=0,scanTried=false
const pendingTask=computed(()=>!!busy.value&&(elapsed.value>=1||operation.value.active))
function observe(op){
 if(!op?.active)return
 if(op.id!==operation.value.id)started=Date.now()-1000*op.elapsed
 operation.value=op
 elapsed.value=op.elapsed
 progressIssue.value=''
}
function forgetList(){
 fileVisit++;fileStatus.value=''
 catalog.value=null;matching.value=null;catalogIssue.value='';preview.value=null;scanTried=false
}
function restoreSession(record){
 session.value=record?.active?record:{}
 if(record?.active){
  choice.value=clean(record)
  meter.value=record
  if(record.ready&&typeof record.retained==='boolean')keep.value=record.retained
 }else meter.value=null
}
async function finishDetached(previous,current){
 const ticket=generation,r=await api.attendedStatus()
 if(dead||ticket!==generation||key.value!==current||localTask.value)return
 if(!r.open||r.key!==current){
  resetConnection()
  error.value='专用连接已变更，请重新核对工作区状态。'
  return
 }
 if(r.operation?.active){observe(r.operation);return}
 apply(r);pending.value=!!r.pending
 if(previous.action==='session_discover')setInventory(r.inventory)
 if(['session_prepare','session_load','session_unload','session_stop','session_delete_model'].includes(previous.action)){
  restoreSession(r.infer_session)
  forgetList()
 }
 if(previous.action==='session_stop'&&!r.boot?.active){meter.value=null;setInventory(null)}
 if(r.operation?.succeeded===false&&previous.id===r.operation.id){
  error.value=previous.label+'未完成，最后阶段为“'+r.operation.title+'”。请核对当前工作区和可用资源。'
 }else if(r.infer_session?.ready){
  message.value='已加载，可直接用于三个实践。'
 }else if(r.infer_session?.active&&r.infer_session.state==='prepared'){
  message.value=r.infer_session.can_load?'预检通过，请确认文件与资源再加载。':'预检未通过，请核对资源。'
 }else message.value=previous.label+'已结束，当前状态已同步。'
 operation.value={};progressIssue.value=''
 schedule()
 if(!historyReady.value)await restoreHistory()
}
async function tick(){
 if(dead)return
 expireInventory()
 if(!busy.value)return
 elapsed.value=Math.max(0,Math.floor((Date.now()-started)/1000))
 if(!supportsModels.value||!connected.value||!props.visible||tracking)return
 const current=key.value,seq=version
 tracking=true
 try{
  const op=await api.attendedProgress()
  if(dead||current!==key.value||seq!==version)return
  if(op.active)observe(op)
  else if(!localTask.value&&operation.value.active)await finishDetached(operation.value,current)
  else progressIssue.value=''
 }catch{
  if(seq===version)progressIssue.value='进度暂时无法更新，正在重新连接。操作结果尚未确认。'
 }finally{tracking=false}
}
async function run(label,action){
 if(busy.value)return
 version++;started=Date.now();elapsed.value=0;progressIssue.value=''
 localTask.value=label;error.value='';message.value=''
 let remoteActive=false
 const ticket=generation
 try{await action()}
 catch(e){
  if(e===obsolete||ticket!==generation)return
  if(supportsModels.value&&connected.value){
   try{
    const other=await api.attendedProgress()
    if(ticket!==generation)return
    if(other.active){observe(other);remoteActive=true}
   }catch{}
  }
  if(ticket!==generation)return
  if(e.message?.includes('同步余额与算力'))setInventory(null)
  if(!remoteActive)error.value=e.message||'未取得结果，请核实状态'
  quote.value=null
 }finally{
  if(ticket===generation){
   version++
   if(!remoteActive){operation.value={};progressIssue.value=''}
   localTask.value=''
  }
  // A launch or a stop can finish after navigation detached this panel.
  if(dead)cloudTime.sync()
 }
}
function apply(r){
 if(r.boot)boot.value=r.boot
 if(Array.isArray(r.rows)){rows.value=r.rows;historyReady.value=true;historyError.value=''}
 if(Number.isSafeInteger(r.balance))balance.value=r.balance
}
async function linked(mode){
 const r=await api.attended('open',{site:site.value,persist:mode!=='browser',channel:mode})
 site.value=r.site;key.value=r.key;pending.value=!!r.pending;channel.value=r.channel||mode;write('site',r.site)
 if(channel.value==='login')scheduleLogin()
 else { localTask.value='正在同步余额与算力…'; await discover() }
}
async function discover(){
 setInventory(null);balance.value=null
 const r=await command('session_discover')
 apply(r);setInventory(r.inventory)
 message.value=lab.value?'已连接工作区，可刷新显存。':pref.value?'已载入本站资源，请核对所选环境。':'请确认云端存储策略，再选择 GPU。'
}
function connect(mode){run(mode==='auto'?'正在检测登录状态…':'正在连接…',()=>linked(mode))}
function checkSavedSite(){
 if(!key.value && site.value && site.value===read('site','') && !bound.value)connect('auto')
}
defineExpose({checkSavedSite,choice,pinned,removeBookmark,keep,matching,session,catalog,lab,modelLock,applyProfile,
 fileAccess,catalogIssue,fileStatus,busy,preview,scan,deleteVersion,dismissPreview,confirmDeletion,
 canApplyProfile:computed(()=>!modelLock.value&&!preview.value)})
function scheduleLogin(){
 clearTimeout(loginTimer)
 if(!dead&&channel.value==='login'&&!boot.value.active&&!session.value.active)
  loginTimer=setTimeout(()=>checkLogin(false),1800)
}
async function checkLogin(manual){
 if(dead||channel.value!=='login'||busy.value||checkingLogin.value||boot.value.active||session.value.active)return
 clearTimeout(loginTimer)
 const current=key.value
 checkingLogin.value=true
 try{
  const result=await command('login_state')
  if(dead||key.value!==current||busy.value)return
  if(result.signed_in){
   await run('登录成功，正在转入后台…',async()=>{await disconnect();await linked('background')})
  }else{
   if(manual)message.value='尚未检测到登录成功，请完成登录。'
   scheduleLogin()
  }
 }catch(e){
  if(dead||key.value!==current||busy.value)return
  try{
   const state=await api.attendedStatus()
   if(!state.open&&key.value===current){
    resetConnection()
    await profile()
    error.value='登录窗口已关闭，请重新连接 AUP。'
    return
   }
  }catch{}
  error.value='未能检测登录状态，请检查窗口后重新检测。'
 }finally{checkingLogin.value=false}
}
function sync(){run('正在同步…',async()=>{const state=await api.attendedStatus()
 if(!state.open){await disconnect();throw Error('连接已过期，请重新连接。')}
 await discover()
})}
async function disconnect(){
 if((await api.attendedStatus()).open)await command('close')
 for(let i=0;i<40;i++){
  await new Promise(r=>setTimeout(r,150))
  if(!(await api.attendedStatus()).open)break
  if(i===39)throw Error('正在关闭登录窗口，请稍后刷新。')
 }
 resetConnection()
 await profile()
}
function resetConnection(){
 operation.value={};forgetList()
 clearTimeout(loginTimer)
 historyReady.value=false;historyError.value='';usage.value=null;usageError.value='';pending.value=false
 key.value='';channel.value='';saved.value=false;inventoryDeadline=0;inventory.value={};boot.value={};meter.value=null;balance.value=null;rows.value=[];quote.value=null;session.value={};resource.value='';accelerator.value=''
}
function close(){run('断开连接…',disconnect)}
function forget(){if(confirm('删除本机此站点的独立登录态？不影响云端文件。'))run('清除登录态…',async()=>{await api.attended('clear_profile',{site:site.value});saved.value=false})}
function reconcile(){run('正在复核…',async()=>{await command('reconcile');pending.value=!!(await api.attendedStatus()).pending;message.value=pending.value?'仍未确认停机':'已复核'})}
function price(){run('正在读取报价…',async()=>{
 if(expireInventory()||!card.value)return
 const selected=card.value
 quote.value=null
 const r=await command('compare',{card:selected,minutes:minutes.value})
 if(expireInventory()||card.value!==selected)return
 apply(r);quote.value=r.preview
 message.value='已获取报价，提交时将再次核价。'
})}
function schedule(){clearTimeout(timer);if(!dead&&boot.value.phase==='starting')timer=setTimeout(poll,4500)}
async function poll(){
 if(busy.value){schedule();return}
 await run('核对开机状态…',async()=>{boot.value=await command('session_boot_status');message.value=boot.value.message||(lab.value?'工作区已就绪':'等待启动')});schedule()
}
function start(){
 if(expireInventory()||!canBoot.value)return
 const {quote_id,advisory_only,cost}=quote.value
 const notice=advisory_only?capacityNotice+'\n':''
 if(!confirm(title(resource.value)+' · '+card.value.name+' · '+minutes.value+' 分钟，报价 '+cost+' 积分，预算 '+budget.value+' 积分。\n'+notice+(preferred.value?'':'临时环境停机后数据可能丢失。')+'断网或关闭页面不会停机，需本人核实停机。确认按预算开机一次？'))return
 if(expireInventory()||!canBoot.value)return
 run('提交一次开机申请…',async()=>{
  quote.value=null;pending.value=true
  try{apply(await command('session_boot',{card:card.value,minutes:minutes.value,budget:budget.value,authorize:true,ack_risk:true,quote_id,ack_capacity:advisory_only===true}));schedule()}
  catch(e){if(e===obsolete)throw e;const s=await api.attendedStatus();if(s.key===key.value){pending.value=!!s.pending;apply(s);schedule()}throw e}
 })
}
function memory(){run('正在读取 GPU…',async()=>{
 meter.value=null
 meter.value=await command('session_memory')
 if(!lab.value&&boot.value.lab_detected){
  const s=await api.attendedStatus()
  if(s.key===key.value){apply(s);message.value=s.boot?.message||'';schedule()}
 }
})}
function editChoice(){
 error.value='';message.value=''
}
function labelVersions(rows){
 return identifyLegacy(rows,{profiles:[...pinned.value,...props.profiles],experiments:props.experiments||[],session:session.value})
  .catch(()=>rows)
}
// The active space's summaries can arrive after the first scan. Reuse the
// scan locally without creating another kernel or invalidating a delete ticket.
watch([()=>props.experiments,pinned,()=>props.profiles],async(_,__,onCleanup)=>{
 const current=catalog.value
 if(!current?.models.some(x=>x.source==='legacy'&&!x.repo))return
 let cancelled=false
 onCleanup(()=>{cancelled=true})
 const models=await labelVersions(current.models.map(({match,...row})=>row))
 if(!cancelled&&!dead&&catalog.value===current)catalog.value={...current,models}
})
async function readModels(){
 if(dead||!props.visible||!lab.value){scanTried=false;return}
 scanTried=true
 catalogIssue.value=''
 const current=key.value,bootId=boot.value.id
 try{
  const r=await command('session_models')
  const models=await labelVersions(r.models)
  if(!dead&&current===key.value&&bootId===boot.value.id&&lab.value){
   catalog.value={...r,models}
   return r.models
  }
 }catch(e){
  if(e===obsolete)throw e
  catalog.value=null
  catalogIssue.value=e.message||'本次未能识别云端模型。可刷新列表或手动填入完整 ID。'
  throw e
 }
}
function scan(){
 if(!supportsModels.value||!lab.value||preview.value)return
 fileStatus.value=''
 return run('识别云端已有模型…',readModels)
}
function cancelMatch(){
 matching.value=null
 choice.value={repo:'',ref:'main',dtype:choice.value.dtype}
}
async function deleteVersion(entry){
 if(!fileAccess.value||modelLock.value||preview.value||!entry.owned||!catalog.value?.models.includes(entry))return
 const visit=fileVisit
 fileStatus.value=''
 await run('核对所选版本与共享文件…',async()=>{
  const plan=await command('session_delete_model',{model_key:entry.key,ticket:''})
  if(!dead&&fileAccess.value&&fileVisit===visit&&plan.version?.key===entry.key){
   // Show an offline name only on a full match with the fresh preview.
   if(!plan.version.repo&&entry.match&&!entry.match.provisional&&entry.legacy_id===plan.version.legacy_id){
    plan.version={...plan.version,repo:entry.match.repo,commit:entry.match.commit}
   }
   preview.value=plan
  }
 })
 if(visit===fileVisit)fileStatus.value=error.value
}
async function confirmDeletion(plan){
 if(!fileAccess.value||modelLock.value||!plan||plan!==preview.value)return
 const visit=fileVisit
 preview.value=null
 await run('删除所选版本并刷新列表…',async()=>{
  try{
   const result=await command('session_delete_model',{model_key:plan.version.key,ticket:plan.ticket})
   session.value={};meter.value=null;matching.value=null
   message.value='已移除 '+result.removed+' 个云端模型文件。实验和档案已保留。'
  }finally{
   if(visit===fileVisit)await readModels().catch(()=>{})
  }
 })
 if(visit===fileVisit)fileStatus.value=error.value||message.value
}
function prepare(){
 if(!validRepo.value||modelLock.value)return
 return run('校验版本与真实剩余显存…',async()=>{
  session.value={};meter.value=null
  const target=matching.value
  const request=clean(choice.value)
  if(target?.legacy_id)request.legacy_id=target.legacy_id
  const result=await command('session_prepare',{choice:request})
  if(target){
   const raw=await readModels()
   if(!raw||matching.value!==target||!confirmedLegacy(raw,target.key,result)){
    throw Error('此版本与所选旧缓存的完整编号不匹配，已阻止加载。请核对版本或取消匹配。')
   }
   matching.value=null
  }
  session.value=result
  meter.value=result
  if(!target&&result.cache_sources?.includes('legacy'))await readModels().catch(()=>{})
 })
}
function load(){
 if(!lab.value||!prepared.value||loadBlock.value||busy.value)return
 const s=session.value
 const detail=Number.isSafeInteger(s.missing_files)
  ? (s.missing_files?'预计需下载 '+s.missing_files+' 个文件（'+formatBytes(s.missing_bytes)+'）。':'已找到全部文件，将逐一校验，不再下载权重。')
  : '将校验已有文件，并下载缺失文件。'
 if(!confirm('加载 '+s.repo+' @ '+s.commit+' ？\n'+detail+'\n'+(keep.value?'在工作区 UTT-Models 下保留此版本。':'本次不额外保留副本。已有文件不受影响。')))return
 run('正在加载，请勿重复提交…',async()=>{
  session.value=await command('session_load',{commit:s.commit,digest:s.digest,keep_cache:keep.value})
  meter.value=session.value;selectLoaded()
  message.value='已加载，三个实践可使用本次模型。'
  if(supportsModels.value&&session.value.retained)await readModels().catch(()=>{})
 })
}
function unload(){
 if(confirm('卸载模型并关闭本平台内核？已保留的文件不会删除，服务器仍可能计费。'))
  run('卸载中…',async()=>{
   await command('session_unload')
   const profile=boundProfile.value
   session.value={};meter.value=null
   if(profile){choice.value=clean(profile);keep.value=profile.retain!==false}
   message.value='已卸载，服务器仍需停机。'
   if(supportsModels.value)await readModels().catch(()=>{})
  })
}
async function linkBill(row){
 if(!row?.id||!Number.isSafeInteger(row.closing)||row.closing<0)return
 const runs=(await api.listRuns(props.runsDir)).experiments||props.experiments||[]
 const targets=runs.filter(e=>e.model_mode==='aup'&&e.aup_transport==='attended_session'&&e.aup_session_id===row.id)
 if(!targets.length){message.value+=' 未找到本场实验。';return}
 await api.attachCloudBilling({runs_dir:props.runsDir,experiments:targets.map(e=>e.name),points_row:{id:row.id}});emit('refresh');message.value+=' 已关联本场实验。'
}
function attach(row){run('正在关联…',()=>linkBill(row))}
function stop(){if(!confirm('将卸载模型、停止此账号当前服务器并核账。请先保存工作区文件，确认继续？'))return
 clearTimeout(timer);run('停机核账中…',async()=>{const r=await command('session_stop',boot.value.active&&boot.value.id?{id:boot.value.id}:{});apply(r);boot.value=r.boot||{phase:'stopped'};session.value={};meter.value=null;pending.value=!!r.pending;setInventory(null);message.value='停机已确认'+(Number.isSafeInteger(r.balance)?'，余额 '+r.balance+' 积分':'')+(r.delayed_billing_hint?'，可能延迟结算，请稍后复核。':'。');await linkBill(r.closed_row)})}
function readUsage(){
 run('正在读取官网历史…',async()=>{
  usage.value=null;usageError.value=''
  const current=key.value
  try{
   const result=await command('usage_history')
   if(!dead&&current===key.value)usage.value=result
  }catch(e){if(e!==obsolete)usageError.value=e.message||'未能核实官网会话。请检查登录状态。'}
 })
}
function restoreHistory(){
 if(!connected.value||!props.visible||historyReady.value||dead)return
 return run('正在核对本机账本…',async()=>{
  const current=key.value
  try{
   const result=await command('history')
   if(!dead&&current===key.value)apply(result)
  }catch(e){if(e!==obsolete&&!dead&&current===key.value)historyError.value='暂未能读取本机账本。请核对登录状态后重试。'}
 })
}
function refreshBill(){run('同步账本…',async()=>{apply(await command('points'));quote.value=null})}
function settle(row){if(confirm('已确认服务器停止，核对该场余额？'))run('核对中…',async()=>{apply(await command('checkout',{id:row.id}));quote.value=null})}
function recheck(row){run('正在复核…',async()=>{apply(await command('recheck',{id:row.id}));quote.value=null;message.value='已追加余额记录，首次核账保留。'})}
function declare(row){
 const text=prompt('根据正式账单填写本场实扣积分。余额变化可能包含其他消费。')
 if(text===null)return
 const points=Number(text)
 if(!/^\d+$/.test(text)||!Number.isSafeInteger(points)){error.value='实扣应为非负整数';return}
 if(!confirm('确认登记本场实扣 '+points+' 积分？登记后不可改写。'))return
 run('正在登记…',async()=>{apply(await command('declare',{id:row.id,points,confirmed:true}));message.value='已登记，点击关联可更新本场实验。'})
}
function exportBill(){
 const a=document.createElement('a')
 a.href=URL.createObjectURL(new Blob([JSON.stringify(rows.value.map(({created,opening,closing,declared,gpu,minutes,estimate,rechecks})=>({created,opening,closing,declared,gpu,minutes,estimate,rechecks})),null,2)],{type:'application/json'}))
 a.download='aup-bills.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)
}
// Reconcile only the existing local snapshot. Never start a new cloud operation
// or change the selected profile merely because a different tab changed state.
watch(cloudTime.snapshot,r=>{
 if(dead||!key.value)return
 const change=sessionChange(key.value,boot.value,session.value,r)
 if(!change)return
 // Let the command that is completing here process its own receipt and billing.
 if(change==='disconnect'&&requests.has('close'))return
 if(change==='stop'&&requests.has('session_stop')&&r.boot.id===boot.value.id)return
 if(change==='boot'&&requests.has('session_boot'))return
 if(change==='model'&&['session_prepare','session_load','session_unload','session_stop','session_delete_model'].some(a=>requests.has(a)))return
 if(change==='phase'&&['session_boot','session_boot_status','session_discover'].some(a=>requests.has(a)))return
 // Verifying a detected Lab can itself promote that Lab to ready.
 if(change==='phase'&&requests.has('session_memory')&&!lab.value&&r.boot.lab_ready)return
 applyingSnapshot=true
 try{
  generation++;version++;requests.clear()
  localTask.value=''
  clearTimeout(timer)
  operation.value={};progressIssue.value='';error.value='';message.value=''
  if(change==='disconnect'||change==='replace'){
   resetConnection()
   pending.value=!!r.pending
   error.value=change==='disconnect'
    ? '控制连接已断开，无法确认停机。请到官网核对运行状态和计费。'
    : '控制连接已变更，已清除旧场次信息。请重新打开模型管理，核对当前工作区。'
   return
  }
  boot.value=r.boot
  pending.value=!!r.pending
  const model=r.infer_session
  session.value=change!=='stop'&&model?.active&&(!model.session_id||!r.boot.id||model.session_id===r.boot.id)?model:{}
  meter.value=null;quote.value=null
  forgetList();scanTried=true
  if(change==='boot'&&r.boot.active){
   setInventory(r.inventory||inventory.value)
   minutes.value=r.boot.minutes??''
   budget.value=r.boot.budget??''
  }
  if(change==='stop')setInventory(null)
  if(['boot','stop'].includes(change)){
   balance.value=null;rows.value=[];historyReady.value=false
   usage.value=null;usageError.value=''
  }
  message.value=change==='stop'?'已确认停机，请同步账本核对积分。':
   change==='model'?'当前模型已变更，请重新核对模型和可用显存。':
   change==='boot'?'场次已变更，请核对当前工作区和可用显存。':'已同步工作区状态。'
 }finally{applyingSnapshot=false}
},{flush:'sync'})
watch(()=>props.visible,visible=>{if(visible)restoreHistory()})
watch([lab,()=>key.value,()=>boot.value.id],forgetList,{flush:'sync'})
watch([()=>props.visible,lab,supportsModels,busy],()=>{
 if(!dead&&props.visible&&lab.value&&supportsModels.value&&!busy.value&&!scanTried&&!preview.value)scan()
},{flush:'post'})
onMounted(async()=>{
 clock=setInterval(tick,900)
 const selected=props.profiles.find(p=>p.id===props.profileId)
 if(selected){choice.value=clean(selected);keep.value=selected.retain!==false}
 try{
  const previous=cloudTime.snapshot.value
  const initial=await api.attendedStatus()
  if(dead)return
  const r=cloudTime.snapshot.value!==previous?cloudTime.snapshot.value:initial
  supportsModels.value=r.model_catalog===true
  browserSite.value=r.browser_site||''
  if(!site.value)site.value=browserSite.value
  if(!r.open){pending.value=!!r.pending;cloudTime.update(null,null);await profile();return}
  key.value=r.key;site.value=r.site;channel.value=r.channel;pending.value=r.pending;apply(r);setInventory(r.inventory)
  if(boot.value.minutes)minutes.value=boot.value.minutes
  if(boot.value.budget)budget.value=boot.value.budget
  if(r.infer_session?.active)restoreSession(r.infer_session)
  if(r.operation?.active)observe(r.operation)
  if(r.channel==='login'&&r.persist)scheduleLogin()
  schedule()
  await restoreHistory()
 }catch(e){error.value=e.message}
})
onBeforeUnmount(()=>{dead=true;version++;clearInterval(clock);clearTimeout(timer);clearTimeout(loginTimer)})
</script>
<style scoped>
.cloud-frame{overflow:clip}
.points-panel{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:0;align-items:stretch;padding:14px 0;border:1px solid #dfe7f5;border-radius:11px;background:#f7f9fe;container-type:inline-size}
.points-panel>div{display:flex;flex-direction:column;justify-content:space-between;gap:7px;min-width:0;padding:0 14px;overflow-wrap:anywhere}
.points-panel>div+div{border-left:1px solid #dde5f4}
.points-panel span,.points-panel small{font-size:12px;font-weight:500;color:#516182}
.points-panel strong,.points-panel b{font-size:18px;line-height:24px;font-variant-numeric:tabular-nums;color:var(--text)}
.points-panel b{font-size:14px;font-weight:500;color:#667695}
.points-panel>div:last-child strong{color:#087661}
.points-panel>div.shortfall:last-child :is(strong,span,small){color:#ac3428}
@container(max-width:365px){
 .points-panel>div{padding:0 6px;text-align:center}
 .points-panel strong{font-size:16px}
 .points-panel small{display:block;line-height:1.3}
}
.match-note{display:grid;gap:5px;font-size:13px;line-height:1.55;color:#476084;background:#f6f9ff;padding:10px 12px;border:1px solid #dce6fc;border-radius:10px}
.match-note strong{font-size:14px;color:var(--text)}
.cloud-bottom{scroll-margin-block:90px 22px}
.selected-model{display:grid;gap:6px;min-width:0;overflow-wrap:anywhere;border-top:1px solid var(--border);padding-top:12px}
.selected-model small{color:#576887;line-height:1.55}
.cloud-files{background:#f3f7ff;padding:12px 14px;border-radius:10px;display:grid;gap:3px;font-size:13px;color:#516182;line-height:1.55;overflow-wrap:anywhere}
.cloud-files b{color:#203866}.cloud-files code{font-size:12px;white-space:normal}
</style>
