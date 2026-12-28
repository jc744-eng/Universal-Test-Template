<template>
 <section class="cloud-progress" aria-label="当前云端操作" data-testid="cloud-progress">
  <div class="heading">
   <span class="task" aria-live="polite"><b>{{operation.label||label}}</b><span v-if="operation.title && operation.title!==operation.label"> · {{operation.title}}</span></span>
   <span class="elapsed">已用 {{formatElapsed(elapsed)}}</span>
  </div>
  <div class="line">
   <div class="track" role="progressbar" :aria-label="operation.title||label" :aria-valuemin="measured?0:undefined"
    :aria-valuemax="measured?100:undefined" :aria-valuenow="measured?percent:undefined"
    :aria-valuetext="measured?bytes:operation.title||label">
    <i :class="{'moving':!measured}" :style="measured?{width:percent+'%'}:{}"></i>
   </div>
   <b v-if="measured">{{percent}}%</b>
  </div>
  <div v-if="operation.file||measured" class="foot">
   <span>{{operation.count?'文件 '+operation.index+' / '+operation.count+' · ':''}}{{operation.file}}</span>
   <span v-if="measured">{{bytes}}</span>
  </div>
  <p v-if="issue" class="warning">{{issue}}</p>
  <p v-else-if="operation.quiet>=30" class="warning">已 {{operation.quiet}} 秒没有新的进度。工作台仍在等待工作区响应，请勿重复提交。</p>
  <p v-else-if="operation.action==='session_load'||operation.action==='session_prepare'">
   <template v-if="measured">{{operation.phase==='cache'?'显示本次写入的文件大小。':'显示模型文件的处理进度，完成后还要载入显存。'}}</template>
   <template v-else>当前阶段只报告状态。</template> 可以切页，回来后会继续显示进度。
  </p>
 </section>
</template>
<script setup>
import {computed} from 'vue'
import {formatBytes,formatElapsed} from '../cloudDisplay'
const props=defineProps({operation:{type:Object,required:true},label:String,elapsed:Number,issue:String})
const measured=computed(()=>Number.isSafeInteger(props.operation.total)&&props.operation.total>0&&Number.isSafeInteger(props.operation.done)&&props.operation.done>=0&&props.operation.done<=props.operation.total)
const percent=computed(()=>measured.value?Math.floor(100*props.operation.done/props.operation.total):0)
const bytes=computed(()=>formatBytes(props.operation.done)+' / '+formatBytes(props.operation.total))
</script>
<style scoped>
.cloud-progress{border-top:1px solid #dce4f5;background:#f5f8ff;padding:16px 23px;color:#344783;line-height:1.6;font-size:13px;overflow-wrap:anywhere}
.heading,.foot,.line{display:flex;align-items:center;justify-content:space-between;gap:5px 12px;flex-wrap:wrap}
@media(min-height:500px){.cloud-progress{position:sticky;bottom:0;z-index:2;box-shadow:0 -4px 16px #182f5c0b}}
.task{font-size:14px;color:#233971}.elapsed,.line b,.foot{font-variant-numeric:tabular-nums}
.elapsed,.foot{color:#4c6081}.track{height:9px;flex:1;background:#dce5fb;border-radius:6px;overflow:hidden}
.line{margin:6px 0;min-height:21px;flex-wrap:nowrap}.line b{min-width:43px;text-align:right}
.track i{background:#4257d7;height:100%;display:block;border-radius:6px;transition:width .3s}
.track .moving{width:32%;animation:load-moving 1.65s ease-in-out infinite alternate}
.foot span{min-width:0}.cloud-progress p{margin:4px 0 0;color:#56678b;font-size:12px}.cloud-progress p.warning{color:#935011}
@keyframes load-moving{from{transform:translateX(0)}to{transform:translateX(212%)}}
@media(prefers-reduced-motion:reduce){.track .moving{animation:none;background:repeating-linear-gradient(115deg,#5265d8 0,#5265d8 8px,#8091e2 8px,#8091e2 14px);width:100%}.track i{transition:none}}
@media(max-width:670px){.cloud-progress{padding:13px 14px}}
</style>
