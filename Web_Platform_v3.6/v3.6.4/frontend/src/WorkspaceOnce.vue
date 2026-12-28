<script setup>
import { ref, computed, onUnmounted } from 'vue'
defineProps({enabled:Boolean})
const password=ref(''), prompt=ref(''), limit=ref(16), ticket=ref(''), confirmed=ref(false)
const record=ref(null), busy=ref(false), warning=ref(''), answer=ref(''), model=ref('')
const locked=ref(false), remaining=ref(0)
const validLimit=computed(()=>Number.isInteger(limit.value) && limit.value>=1 && limit.value<=64)
const confirmSeconds=ref(0)
const counters={non_generation:'非生成',transport:'进入传输',sent:'完整写出',peer:'HTTP 确认',accepted:'模型接收',generation:'实际生成'}
const states={idle:'尚未发送',ready:'尚未发送',claimed:'已核销',entered:'传输中',written:'已写出',responded:'已收到响应',invalid:'回答未通过核验',uncertain:'结果未知',ok:'已取得有效回答'}
const tokens=computed(()=>record.value?.measured_tokens)
const finalReceipt=computed(()=>['ok','invalid','uncertain'].includes(record.value?.state)
  && Number.isFinite(record.value?.finished))
const label=computed(()=>finalReceipt.value ? states[record.value.state]
  : locked.value ? '尚无最终回执 · 结果待核对' : '预检阶段 · 仅供核对')
const sid=document.querySelector('#app').dataset.session
const bytes=text=>new TextEncoder().encode(text)
const hex=data=>Array.from(data,x=>x.toString(16).padStart(2,'0')).join('')
let key
async function exchange(op,body){
  const base='./api/workspace/'
  const options={redirect:'error',cache:'no-store'}
  const identity=await fetch(base+'identity',options)
  if(!identity.ok || !sid || (await identity.json()).id!==sid) throw new Error()
  if(!key){
    const seed=await crypto.subtle.importKey('raw',bytes(password.value),'PBKDF2',false,['deriveKey'])
    password.value=''
    key=await crypto.subtle.deriveKey({name:'PBKDF2',salt:bytes(sid),iterations:600000,hash:'SHA-256'},
      seed,{name:'AES-GCM',length:256},false,['encrypt','decrypt'])
  }
  const iv=crypto.getRandomValues(new Uint8Array(12))
  const ciphertext=await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:bytes(op)},key,bytes(JSON.stringify(body)))
  const packet={id:sid,iv:hex(iv),body:btoa(String.fromCharCode(...new Uint8Array(ciphertext)))}
  const r=await fetch(base+op,{...options,method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(packet)})
  if(!r.ok)throw new Error()
  const reply=await r.json()
  if(!/^[0-9a-f]{24}$/.test(reply.iv)) throw new Error()
  const decoded=await crypto.subtle.decrypt({name:'AES-GCM',iv:Uint8Array.from(reply.iv.match(/../g),x=>parseInt(x,16)),
    additionalData:bytes(op+':reply:'+packet.iv)},key,Uint8Array.from(atob(reply.body),x=>x.charCodeAt(0)))
  const data=JSON.parse(new TextDecoder().decode(decoded))
  if(data.record.id!==sid) throw new Error()
  return data
}
let clock, windowEnd=0, confirmEnd=0
function withdraw(){
  ticket.value=''
  confirmed.value=false
  confirmSeconds.value=0
}
function updateTime(){
  const now=Date.now()
  remaining.value=Math.max(0,Math.ceil((windowEnd-now)/1000))
  if(!ticket.value)return
  confirmSeconds.value=Math.max(0,Math.ceil((Math.min(windowEnd,confirmEnd)-now)/1000))
  if(!confirmSeconds.value){
    withdraw()
    warning.value=remaining.value?'本次核对已过期，尚未发送。请重新核对本次请求。':'验证窗口已结束，尚未发送。'
  }
}
onUnmounted(()=>clearInterval(clock))
async function act(op){
  if(busy.value) return
  // A suspended browser may not have run its countdown timer. Recheck before
  // consuming the confirmation, even if the user still sees an enabled button.
  updateTime()
  if(op!=='status' && !remaining.value)return
  const started=Date.now()
  const body={}
  if(op==='send'){
    if(locked.value || !confirmed.value || !ticket.value) return
    Object.assign(body,{confirmed:true,ticket:ticket.value,id:record.value.id})
    locked.value=true
    withdraw()
    record.value={...record.value,state:'pending',counts:{}}
  }else if(op==='preview'){
    if(locked.value || !validLimit.value || !prompt.value.trim()) return
    Object.assign(body,{prompt:prompt.value,limit:limit.value,id:record.value.id})
  }
  warning.value=''
  busy.value=true
  try {
    const data=await exchange(op,body)
    if(op==='status'){
      if(record.value && record.value.id!==data.record.id){
        locked.value=true
        throw new Error()
      }
      model.value=data.model
      windowEnd=started+data.seconds*1000
      clearInterval(clock)
      clock=setInterval(updateTime,1000)
    }
    record.value=data.record
    withdraw()
    if(op==='preview' && data.ticket){
      ticket.value=data.ticket
      // Count from the start of this round trip to avoid adding network delay.
      confirmEnd=started+(Number.isSafeInteger(data.ticket_ttl_ms)?data.ticket_ttl_ms:0)
    }
    updateTime()
    if(!['idle','ready'].includes(data.record.state)) locked.value=true
    if(data.answer) answer.value=data.answer
  }catch {
    if(!record.value) key=null
    prompt.value=''
    withdraw()
    password.value=''
    warning.value=locked.value?'回执待核对。请只查状态，禁止重发。':'未通过校验，请核对本次工作区、口令和剩余时间。'
  }finally{busy.value=false}
}
function download(){
  if(!finalReceipt.value || busy.value) return
  const a=document.createElement('a')
  a.href=URL.createObjectURL(new Blob([JSON.stringify(record.value,null,2)],{type:'application/json'}))
  a.download='workspace-'+record.value.id+'.json'
  a.click()
  setTimeout(()=>URL.revokeObjectURL(a.href),1000)
}
</script>
<template>
<main class="once">
  <header><strong>Universal Test Template</strong><span>v3.6.4 · 工作区</span></header>
  <h1>工作区单次推理</h1>
  <p class="caption">仅处理一条短输入，无项目访问。算力由本人启停，关闭网页不会关机。</p>
  <section v-if="!enabled">
    <h2>在模型所在的工作区启动验证页</h2>
    <p>本机与云端各有自己的回环地址。通过本人获准的工作区入口打开专用页面，模型端口始终留在工作区内。</p>
    <ol><li>将测试包中的 <code>workspace.pyz</code> 和已核验的模型清单放入专用工作区。</li>
      <li>按包内说明启动，核对设备、修订、访问来源、计时及预算。不要将完整管理网站暴露到公网。</li>
      <li>在专用页面输入单独设置的访问口令。发送后核对模型实际生成次数，导出回执，再到官网停机。</li></ol>
    <p>只在本机体验流程可运行 <code>python -I workspace.pyz demo</code>。模拟不会调用 GPU。</p>
    <a href="./">返回工作台</a>
  </section>
  <template v-else>
    <section v-if="!record">
      <h2>连接本次工作区</h2>
      <label>工作区验证口令<input type="password" v-model="password" autocomplete="off" @keyup.enter="act('status')"></label>
      <p>使用启动验证页时设置的一次性会话口令。请勿填写 AUP 密码或令牌。</p>
      <button class="btn btn-primary" :disabled="busy||!password" @click="act('status')">读取本次状态</button>
    </section>
    <template v-else>
      <section>
        <header><strong>{{record.simulated?'模拟演示 · 不计入真实结果':'已加载工作区模型'}}</strong><span>验证窗口 {{remaining}} 秒</span></header>
        <h2>{{model}}</h2><p>{{record.device}} · {{record.dtype||'未使用 GPU'}}</p>
        <code v-if="record.revision">修订 {{record.revision}}</code>
        <template v-if="!locked">
          <label>短输入<textarea rows="3" :disabled="busy||!!ticket" v-model="prompt" maxlength="512" placeholder="仅限无敏感信息的合成输入"></textarea></label>
          <label>最多新增 token（1–64）<input type="number" v-model.number="limit" min="1" max="64" step="1"
            :aria-invalid="!validLimit" :aria-describedby="!validLimit?'limit-error':undefined" :disabled="busy||!!ticket"></label>
          <p v-if="!validLimit" id="limit-error" role="alert">最多新增 token 请输入 1–64 的整数。</p>
          <p>贪心生成 · 非流式 · 不重试。工作区可能持续计费，预检不调用模型。</p>
          <button class="btn btn-primary" v-if="!ticket" :disabled="busy||!remaining||!validLimit||!prompt.trim()" @click="act('preview')">核对本次请求</button>
          <template v-else>
            <p>本次确认剩余 {{ confirmSeconds }} 秒。过期后需重新核对。</p>
            <label class="confirm"><input type="checkbox" v-model="confirmed">我已确认费用和以上内容，只授权生成一次</label>
            <footer><button class="btn" :disabled="busy" @click="withdraw">返回修改</button>
              <button class="btn btn-primary" :disabled="busy||!confirmed||!confirmSeconds" @click="act('send')">确认发送一次</button></footer>
          </template>
        </template>
        <template v-else>
          <h2>{{label}}</h2>
          <pre v-if="answer" data-testid="answer">{{answer}}</pre>
          <p v-else-if="record.success">回答正文只在首次响应时显示。</p>
          <p v-if="tokens">输入 {{tokens.prompt_tokens}} · 输出 {{tokens.completion_tokens}} · 总计 {{tokens.total_tokens}} tokens</p>
        </template>
      </section>
      <section>
        <header><strong>本次调用回执</strong><span>{{label}}</span></header>
        <div class="grid"><div v-for="(caption,key) in counters" :key="key">{{caption}}<b>{{finalReceipt ? (record.counts[key]??'未知') : '待核对'}}</b></div></div>
        <p>实际扣费未核实。用毕请立即停止本人新开的服务器，并到官网核对用量及余额。</p>
        <footer><button class="btn" :disabled="busy" @click="act('status')">只查状态</button>
          <button class="btn" :disabled="busy||!finalReceipt" @click="download">导出脱敏回执</button></footer>
      </section>
    </template>
    <p role="alert" v-if="warning">{{warning}}</p>
  </template>
</main>
</template>
<style scoped>
.once{max-width:820px;margin:auto;padding:36px 22px 60px;line-height:1.7;color:#172944;overflow-wrap:anywhere}
header,footer,.confirm{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header{justify-content:space-between;color:#334fac}
h1{font-size:30px;margin:38px 0 2px}h2{font-size:20px;margin:12px 0}
p,span{color:#54637d}p{margin:12px 0}section{margin-top:24px;padding:24px;border:1px solid #dbe3ed;border-radius:16px;background:white}
label{display:grid;gap:6px;margin:16px 0;font-weight:600}textarea,input:not([type=checkbox]){width:100%;border:1px solid #bbc8da;border-radius:8px;padding:10px;font:inherit}
input[type=number]{max-width:140px}input[type=checkbox]{width:18px;height:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(105px,1fr));gap:8px;margin:16px 0}
.grid div,pre{padding:12px;background:#f0f5fc;border-radius:10px;font-size:14px;white-space:pre-wrap}
b{display:block;font-size:22px}pre{font-size:17px}li{margin-bottom:12px}p[role=alert]{color:#a3391a}
</style>
