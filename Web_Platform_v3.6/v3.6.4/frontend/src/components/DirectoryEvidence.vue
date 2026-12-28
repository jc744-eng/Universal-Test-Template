<template>
  <section class="audit" aria-label="申请前证据核查">
    <div class="heading">
      <b>申请前证据核查 · 仅限只读</b>
      <button class="btn btn-sm" @click="save">导出脱敏核查结果</button>
    </div>
    <p>共 {{ report.total }} 行，{{ report.manual_rows }} 行可指定配置试算，{{ report.auto_rows }} 行可按 Auto 试算。另有 {{ report.rates_outside_rows }} 项费率未出现在行级候选中。</p>
    <p>第 {{ row.row }} 行可指定试算 {{ row.selectable }} / {{ row.candidates }} 项 · 缺费率 {{ row.missing }} 项 · 精度不适用 {{ row.unsupported }} 项</p>
    <p v-if="row.reasons.length" class="warning">{{ row.reasons.map(k=>labels[k]).join('。') }}</p>
    <b>仍需平台证明</b>
    <div v-for="(keys,area) in report.outstanding" :key="area" class="proof">
      <span>{{ labels[area] }}</span> {{ keys.map(k=>labels[k]).join('、') }}
    </div>
    <small>只核查当前快照。试算不代表有权申请、库存充足或已获得最高扣费保证。不会创建或取消任务。</small>
  </section>
</template>
<script setup>
import { computed } from 'vue'
import { download } from '../costFiles'
const props=defineProps({data:Object,index:Number,validate:Function})
const report=computed(()=>props.data.readiness)
const row=computed(()=>report.value.rows[props.index])
const labels={
  pricing_disabled:'计费开关关闭', no_candidates:'没有行级候选', count_unknown:'缺少设备数量依据',
  card_rule_unknown:'缺少适用的卡数计价规则', missing_rate:'候选费率缺失，无法给出完整区间',
  unsupported_rate:'部分费率无法精确表示',
  identity:'账号归属', instance_tenant:'实例和租户边界',non_reuse:'稳定标识不复用',credential_owner:'凭据与账号绑定',
  billing:'费用上限', billing_period:'计费周期',rounding:'取整方式',additional_fees:'附加费',enforceable_cap:'可强制执行的上限',
  lifecycle:'排队与结清',request_correlation:'申请与实例对应关系',cancel_finality:'取消与自动启动的最终状态',
  billing_stop:'停止计费时点',final_settlement:'最终结清凭证'
}
async function save(){
  if (!await props.validate()) return
  const {run_id,observed_at,input_sha256,readiness}=props.data
  download('directory-review.json',{run_id,observed_at,projection_sha256:input_sha256,readiness})
}
</script>
<style scoped>
.audit{margin-top:16px;border:1px solid #dce4ef;border-radius:12px;padding:16px;font-size:13px;line-height:1.65}
.heading{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px}
select{max-width:100%;margin-left:6px}
.proof{margin:6px 0}
.proof span{color:#324abc;font-weight:600;margin-right:10px}
.warning{color:#925308}
small{color:#536682}
</style>