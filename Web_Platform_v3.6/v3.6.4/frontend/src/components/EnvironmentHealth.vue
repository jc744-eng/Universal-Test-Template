<template>
  <section class="env4" data-testid="environment-health" :aria-busy="loading">
    <div class="v4-actions env-head">
      <h1 v-if="!compact">环境监测</h1>
      <span v-if="health" class="muted small">检查于 {{ health.checked_at.replace('T',' ') }}</span>
      <span class="spacer"></span>
      <button type="button" class="btn btn-primary" :disabled="loading" @click="load">
        <UiIcon name="refresh" />{{ loading ? '检查中…' : '重新检查环境' }}
      </button>
    </div>
    <div v-if="error" role="alert" class="alert alert-danger">检查失败，{{ error }}</div>
    <div v-else-if="!health" class="empty" role="status">正在检查本机工具和版本…</div>
    <template v-else>
      <div class="card overview">
        <div class="v4-actions">
          <span class="pill" :class="health.overall_ok ? 'pill-success' : 'pill-danger'">{{ health.overall_ok ? '核心环境正常' : '核心环境异常' }}</span>
          <strong>工具已检测到 {{ found }} / {{ tools.length }}</strong>
          <span v-if="health.path_refreshed" class="muted small">重新检查会读取最新的 Windows Path，无需重启工作台</span>
          <span v-else class="muted small">重新检查会同步更新预检结果所用的工具状态</span>
        </div>
        <div v-if="health.path_refreshed===false" role="alert" class="alert alert-warning">无法读取最新的 Windows Path，本次沿用工作台当前的环境。请确认配置已保存后重试。</div>
        <div v-if="!health.overall_ok" class="alert alert-danger">请检查下方标红的运行环境。</div>
        <div class="v4-actions language-tabs" aria-label="按语言查看工具">
          <button type="button" v-for="group in groups" :key="group.name" class="btn btn-sm"
            :class="{'btn-primary':group.name===selected}" :aria-pressed="group.name===selected"
            @click="selected=group.name">{{ group.name }} · {{ count(group) }}/{{ group.tools.length }}</button>
        </div>
        <div v-for="t in current.tools" :key="t" :data-tool="t" class="tool-row">
          <div class="tool-name"><strong>{{ t }}</strong><div class="small muted">{{ labels[t] }}</div></div>
          <span class="pill" :class="available[t]?'pill-success':'pill-warning'">{{ stateLabel(t) }}</span>
          <div class="tool-note" :class="{missing:!available[t]}">{{ available[t] ? (health.tool_versions[t] || '版本未知') : advice(t) }}</div>
          <button v-if="available[t]" type="button" class="btn btn-sm download-tool downloaded"
            :aria-label="t+' 已下载'" disabled>已下载</button>
          <button v-else type="button" class="btn btn-sm download-tool btn-primary"
            :title="downloads[t]" :aria-label="t+' 一键下载'" :disabled="!!downloading"
            @click="downloadTool(t)">
            <UiIcon name="download" />{{ downloading===t?'下载中…':'一键下载' }}
          </button>
          <div v-if="notice.tool===t" :role="notice.bad?'alert':'status'" class="download-note small" :class="{missing:notice.bad}">
            {{ notice.message }}
          </div>
        </div>
        <div v-if="notice.tool&&!current.tools.includes(notice.tool)" class="download-note small" role="status" :class="{missing:notice.bad}">{{notice.tool}} · {{notice.message}}</div>
        <small class="muted">点击后联网下载 Windows x64 文件，不自动安装。安装完成后请重新检查环境。</small>
        <div v-if="language?.notes" class="language-note small">
          <strong>{{ current.name }} 实测范围</strong>
          <span>{{ language.notes }}</span>
        </div>
      </div>
      <div class="card system-overview">
        <h3 class="card-title">工作台运行环境</h3>
        <div class="health-checks">
          <div v-for="item in checks" :key="item.name" class="health-check" :class="item.ok?'ok':item.severity==='warning'?'warn':'fail'">
            <span class="health-dot" aria-hidden="true">{{ item.ok ? '✓' : '!' }}</span>
            <div class="detail"><strong>{{ item.label }}</strong><div class="muted small">{{ item.detail }}</div></div>
          </div>
        </div>
      </div>
    </template>
  </section>
</template>

<script setup>
import {computed, onMounted, ref, watch} from 'vue'
import UiIcon from './UiIcon.vue'
import {api} from '../api'
const props=defineProps({refreshKey:{type:Number,default:0},compact:Boolean})
const health=ref(null),loading=ref(false),error=ref(''),selected=ref('Python')
const groups=[
  {name:'Python',tools:['python','pytest','coverage','mutmut']},
  {name:'Java',tools:['java','mvn','gradle']},
  {name:'JS / TS',tools:['node','npm','npx']},
  {name:'Go',tools:['go','gremlins']},
  {name:'Rust',tools:['cargo','cargo-mutants']},
  {name:'C# / .NET',tools:['dotnet']}
]
const labels={
  python:'解释器',pytest:'单元测试',coverage:'覆盖率',mutmut:'变异测试',
  java:'Java 运行时',mvn:'Maven 构建',gradle:'Gradle 构建',node:'Node.js 运行时',
  npm:'随 Node.js 提供',npx:'随 Node.js 提供',go:'Go 工具链',gremlins:'变异测试',cargo:'通过 Rustup 安装',
  'cargo-mutants':'变异测试',dotnet:'.NET 命令行'
}
const downloads={
  python:'Python 3.14.3 安装程序',pytest:'pytest Python Wheel',coverage:'coverage Python Wheel',mutmut:'mutmut Python Wheel',
  java:'Temurin JDK 21 压缩包',mvn:'Apache Maven 3.9.9 压缩包',gradle:'Gradle 二进制发行包',
  node:'Node.js 22 安装程序',npm:'随 Node.js 22 安装程序提供',npx:'随 Node.js 22 安装程序提供',
  go:'Go 安装程序',gremlins:'Gremlins 发布包，无二进制时提供源码',
  cargo:'Rustup 安装程序，含 Cargo 工具链选项','cargo-mutants':'cargo-mutants 发布包，无二进制时提供源码',
  dotnet:'.NET 8 SDK 安装程序'
}
const downloading=ref(''),notice=ref({})
async function downloadTool(tool){
  if(downloading.value)return
  downloading.value=tool
  notice.value={tool,message:'正在从官方发布源获取 '+downloads[tool]+'，请保持页面打开。'}
  try{
    const {filename,blob}=await api.downloadTool(tool)
    const url=URL.createObjectURL(blob)
    const a=document.createElement('a')
    a.href=url
    a.download=filename
    document.body.appendChild(a)
    try{a.click()}finally{a.remove();setTimeout(()=>URL.revokeObjectURL(url),60000)}
    const hint=filename.endsWith('-source.zip')?'这是源码包，需要编译。':
      filename.endsWith('.whl')?'请使用工作台对应的 Python 通过 pip 安装此文件及依赖。':
      ['npm','npx'].includes(tool)?'该工具随 Node.js 提供。':'请手动安装或配置后重新检查。'
    notice.value={tool,message:'已交给浏览器保存 '+filename+'。'+hint}
  }catch(e){
    notice.value={tool,bad:true,message:e.message||'下载失败，请稍后重试。'}
  }finally{
    downloading.value=''
  }
}
const available=computed(()=>health.value?.tools_available||{})
const tools=groups.flatMap(group=>group.tools)
const count=group=>group.tools.filter(t=>available.value[t]).length
const found=computed(()=>tools.filter(t=>available.value[t]).length)
const current=computed(()=>groups.find(g=>g.name===selected.value))
const language=computed(()=>health.value?.language_capabilities?.find(row=>
  row.name===current.value.name || (row.id==='javascript'&&selected.value==='JS / TS')))
function stateLabel(t){
  if(available.value[t])return '已检测到'
  return {unknown:'未能验证',broken:'启动失败'}[health.value.tool_status?.[t]]||'未检测到'
}
function advice(t){
  const state=health.value.tool_status?.[t]
  if(state==='unknown')return '检查超时或受到环境限制，请稍后重试。'
  if(state==='broken')return '工具已找到，但入口或依赖加载失败，请检查当前运行环境。'
  if(t==='gradle')return '未找到全局 Gradle。提供 Gradle Wrapper 的项目可使用自带脚本。'
  if(t==='mutmut')return '无法取得 Python 变异得分。仍可生成测试，pytest 和覆盖率可独立运行。'
  return health.value.tool_suggestions?.find(item=>item.tool===t)?.suggestion||'按项目需要配置此工具。'
}
const checks=computed(()=>{
  const h=health.value
  if(!h)return []
  const rows=h.checks.filter(item=>item.name!=='port'||String(h.default_port)===location.port)
  if(String(h.default_port)!==location.port)rows.push({name:'service',label:'当前服务',ok:true,detail:location.host})
  return rows
})
async function load(){
  if(loading.value)return
  loading.value=true
  error.value=''
  try{
    health.value=await api.getEnvHealth()
    if(available.value[notice.value.tool])notice.value={}
  }
  catch(e){health.value=null;error.value=e.message||'请检查本机服务。'}
  finally{loading.value=false}
}
onMounted(load)
watch(()=>props.refreshKey,load)
</script>

<style scoped>
.env4{max-width:none;margin:auto;display:grid;gap:16px;grid-template-columns:minmax(0,1fr)}
.env4 .card{margin:0;min-width:0}
.env-head h1{font-size:25px;margin:0 12px 0 0}
.spacer{flex:1}
.overview{display:grid;gap:12px}
.language-note{display:grid;gap:3px;background:#f4f7fc;padding:11px 14px;border-radius:9px;color:#425678;line-height:1.6}
.language-note strong{color:var(--text)}
.tool-row{display:grid;grid-template-columns:minmax(112px,1fr) 98px minmax(0,3fr) auto;align-items:center;gap:12px;padding:13px 0 3px;border-top:1px solid var(--border);font-size:14px}
.tool-row .pill{justify-self:start}
.tool-note,.detail{min-width:0;overflow-wrap:anywhere}
.tool-note{font-size:13px;color:#475879}
.download-tool{justify-self:end;white-space:nowrap;width:106px;max-width:100%}
.download-tool.downloaded:disabled{background:#5c6f8b;border-color:#5c6f8b;color:#fff;opacity:1;cursor:default}
.download-note{grid-column:1/-1;overflow-wrap:anywhere;background:#f4f7ff;border-radius:8px;padding:10px 12px;color:#3049a8}
.download-note.missing{color:#9d3219;background:#fff4ef}
.tool-note.missing{color:#96510a}
.health-checks{margin-top:16px;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr))}
.health-dot{flex-shrink:0}
@media(max-width:680px){.tool-row{grid-template-columns:minmax(0,1fr) auto;gap:8px}.tool-name{overflow-wrap:anywhere}.download-tool{grid-area:1/2}.tool-row .pill{grid-area:2/1}.tool-note{grid-column:1/-1}.overview{grid-template-columns:minmax(0,1fr)}}
</style>
