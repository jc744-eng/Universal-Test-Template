<template>
<section class="cost">
  <div class="card cost-input">
    <h3 class="card-title">实验费用</h3>
    <p>导入同一平台、租户、账号和时间范围的脱敏 JSON。仅在本机分析，页面隐藏或离开后清除。请勿包含凭据或个人信息。</p>
    <div class="tools">
      <button class="btn btn-primary" @click="picker.click()">导入费用证据</button>
      <input hidden ref="picker" type="file" accept=".json" @change="open">
      <button class="btn" @click="load(JSON.stringify(example),true)">查看离线示例</button>
      <button class="btn" @click="download('example.json',example)">下载输入模板</button>
      <button class="btn" v-if="report" @click="download('analysis.json',report)">导出分析</button>
      <button class="btn" v-if="report || busy" @click="clear">清除分析</button>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <details><summary>填写规则与统计口径</summary>
      <p>最多 2 MB、4096 条。scope 标识范围。sessions 每笔独立费用只填一次，id 为计费记录编号，不能使用调用或测试轮次代替。完全相同的同编号记录去重，冲突拒绝。共享费用请省略 experiment 和 link。model、gpu 仅填有证据的独占归属。</p>
      <p>unit 为积分体系或币种。meter 可填 minute、hour、second、token、local_hour（合并每小时电费与设备成本）或 free（另填 usage_unit、明确零费率及免费依据）。小数用字符串。导出时，超过安全整数范围的整数自动保存为十进制字符串，输入摘要仍按原文件计算。requested 为申请量，used 为平台统计量，二者按同一计量单位填写。</p>
      <p>selected 留空表示 Auto，candidates 填当时完整候选，actual 填实际计价配置。snapshot 包含当时适用的来源 source、带时区时间 at、每单位费率 rates 和 basis（整组 bundle、按卡 per_card 另填 cards、未知 unknown）。同一条记录的申请量和统计量共用该快照。若费率变化，原报价另存为独立的 planned 行，结束行只填 used 和当时适用费率，省略 requested。没有原报价时也请省略 requested，避免按结束费率回填。</p>
      <p>planned 仅展示报价。其余记录按单位分组，覆盖率为有单值推算的会话数除以该组去重后记录数。仅 completed 参与推算。范围、缺失编号和未完成记录均不进入小计。每小时成本要求全组均有时间和单值，按累计资源小时计算。</p>
      <p>实验须有 experiment 与关联依据 link。experiments 提供来源 source、有效样本数 valid、可比条件 basis 和基线 before。全组单值且单位一致才计算每有效样本成本和同条件变化。metric 相同才计算单位质量提升（quality 差值 ÷ 改进后成本）。分母为零时留空。各维度只供对比，不跨维度相加。</p>
    </details>
  </div>
  <template v-if="report">
    <div class="card">
      <h3>{{ demo ? '离线示例' : '用户提供的证据' }} · {{ report.scope }}</h3>
      <p>已去重 {{ report.duplicates }} 条。预计消耗不计入推算小计。实际扣费及结清均未核实，不影响预算账本。</p>
      <details><summary>核对输入文件</summary><small>SHA-256　{{ report.input_sha256 }}</small></details>
    </div>
    <article class="card" v-for="s in report.summaries" :key="s.unit">
      <h3>{{ s.unit }} · 已知推算小计</h3>
      <div class="metrics">
        <div v-for="[k,v] in metrics(s)" :key="k">{{ k }}<strong>{{ v }}</strong></div>
      </div>
      <p>依据不足中含 {{ s.intervals }} 条仅有区间的记录。未分摊 {{ s.unallocated }} 条。每资源小时 {{ s.per_hour ?? '—' }} {{ s.unit }}。</p>
      <div class="scroll" v-if="s.groups.length"><table>
        <thead><tr><th>维度</th><th>分组</th><th>单值 / 记录</th><th>已知小计</th><th>每小时</th><th>每有效样本</th><th>基线</th><th>成本变化</th><th>变化 %</th><th>质量变化</th><th>每单位提升</th></tr></thead>
        <tbody><tr v-for="g in s.groups" :key="g.axis+g.name">
          <td>{{ axes[g.axis] }}</td><td>{{ g.name }} {{ g.mixed ? '· 多单位' : '' }}</td><td>{{ g.known }} / {{ g.total }}</td>
          <td v-for="k in ['subtotal','per_hour','per_valid','before','delta','percent']" :key="k">{{ k==='percent' ? short(g[k]) : (g[k] ?? '—') }}</td>
          <td>{{ g.gain ?? '—' }} {{ g.metric }}</td><td>{{ g.gain_per_unit ?? '—' }}</td>
        </tr></tbody>
      </table></div>
    </article>
    <div class="card">
      <h3 class="card-title">费用明细 · {{ report.details.length }} 条</h3>
      <div class="scroll"><table>
        <thead><tr><th>编号 / 状态</th><th>申请 → 实际配置</th><th>申请 / 统计量</th><th>单位</th><th>预计消耗</th><th>推算消耗</th><th>实验归属</th><th>说明</th><th>费率快照</th></tr></thead>
        <tbody><tr v-for="({record:r,...d},i) in report.details" :key="i">
          <td>{{ r.id ?? '未知' }} · {{ r.status }}</td><td>{{ r.selected ?? 'Auto' }} → {{ r.actual ?? '未知' }}</td>
          <td>{{ r.requested ?? '—' }} / {{ r.used ?? '—' }} {{ r.usage_unit ?? meters[r.meter] }}</td>
          <td>{{ r.unit }}</td><td>{{ range(d.estimate) }}</td><td>{{ range(d.inferred) }}</td>
          <td>{{ d.assigned ?? '未分摊' }}</td><td>{{ d.reason ?? '按统计量推算' }}</td>
          <td><details v-if="r.snapshot"><summary>{{ r.snapshot.source }}</summary>{{ r.snapshot.at }} · {{ r.snapshot.basis }} · {{ r.cards ?? '?' }} 卡 · {{ JSON.stringify(r.snapshot.rates) }}</details><span v-else>缺失</span></td>
        </tr></tbody>
      </table></div>
    </div>
  </template>
</section>
</template>
<script setup>
import { onUnmounted, ref, shallowRef } from 'vue'
import { api } from '../api'
import { download } from '../costFiles'
import example from '../costExample.json'
const picker=ref(), report=shallowRef(), error=ref(''), demo=ref(false), busy=ref(false)
const meters={minute:'分钟',second:'秒',hour:'小时',local_hour:'本地小时',token:'Token'}
const axes={experiment:'实验',gpu:'GPU',model:'模型'}
const range=v=>v ? [...new Set(v)].join('–') : '依据不足'
const percent=v=>v==null?'—':short(v)+'%'
function short(value){
  if(value==null) return '—'
  return /\.\d{3,}$/.test(value) ? '≈'+Number(value).toFixed(2) : value
}
const metrics=s=>[['记录数',s.total],['可推算单值',s.known],['依据不足',s.unknown],['统计覆盖率',percent(s.coverage)],['已知小计',s.subtotal ?? '—']]
let generation=0
function clear(){generation++;report.value=null;error.value='';busy.value=false}
function open(event){
  const file=event.target.files[0]
  event.target.value=''
  if(file) load(file,false)
}
async function load(input,sample){
  clear()
  const current=generation
  busy.value=true
  try{
    if(!sample && input.size>2000000) throw Error('文件超过 2 MB')
    const raw=sample ? input : await input.arrayBuffer()
    if(current!==generation) return
    const data=await api.costReport(raw)
    if(current===generation){report.value=data;demo.value=sample}
  }catch(e){if(current===generation) error.value=e.message}
  finally{if(current===generation) busy.value=false}
}
function hide(){if(document.hidden) clear()}
document.addEventListener('visibilitychange',hide)
window.addEventListener('pagehide',clear)
onUnmounted(()=>{clear();document.removeEventListener('visibilitychange',hide);window.removeEventListener('pagehide',clear)})
</script>
<style scoped>
.cost{display:grid;gap:16px;grid-template-columns:minmax(0,1fr);overflow-wrap:anywhere}
.card{padding:22px}
h3{margin:0 0 14px}
.tools,.metrics{display:flex;flex-wrap:wrap;gap:10px}
.metrics div{background:#f2f6ff;padding:14px;border-radius:12px;flex:1;min-width:120px}
strong{display:block;color:#3752d3;font-size:20px;margin-top:6px}
p,small{color:#51607a;line-height:1.65}
summary{cursor:pointer;color:#3653d4;margin-top:12px}
.scroll{overflow:auto;max-height:480px}
table{border-collapse:collapse;width:100%;font-size:13px}
td,th{text-align:left;white-space:nowrap;padding:12px 9px;border-bottom:1px solid #e2e8f4}
th{position:sticky;top:0;background:#f4f7fc}
[role=alert]{color:#ae283f}
</style>