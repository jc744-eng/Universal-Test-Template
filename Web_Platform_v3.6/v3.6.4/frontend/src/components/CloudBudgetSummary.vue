<template>
  <div v-if="report?.capacity || report?.context_capacity" class="budget-check small" data-testid="checked-budgets">
    <div v-if="report.capacity">
      <strong>运行时间核对</strong>
      启动和加载预留 {{ report.capacity.startup_reserve_seconds }} 秒，
      回传 {{ report.capacity.reserve_download_seconds }} 秒，关机 {{ report.capacity.reserve_shutdown_seconds }} 秒。
      预计可推理 {{ report.capacity.usable_inference_seconds }} 秒，按 {{ report.capacity.request_count }} 条请求分配，
      每条时间上限约 {{ report.capacity.per_request_token_budget }} Token。
    </div>
    <div v-for="row in report.context_capacity?.requests || {}" :key="row.request_id" class="prompt-check">
      <strong>{{ row.target_file || row.request_id }}</strong>
      · 提示词 {{ row.prompt_chars ?? '未核实' }}<template v-if="row.prompt_char_limit"> / {{ row.prompt_char_limit }}</template> 字符
      · {{ row.exact ? '分词器实测输入' : '保守估算输入' }} {{ inputBudget(row) }} Token
      · 最大输出 {{ row.max_new_tokens ?? '未知' }} Token
      · {{ row.exact ? '合计' : '保守估算合计' }} {{ row.conservative_total_tokens ?? '未知' }} / {{ row.max_total_tokens ?? '未知' }} Token
      <span class="pill" :class="row.blocking ? 'pill-danger' : row.status === 'risk' ? 'pill-warning' : 'pill-success'">
        {{ row.blocking ? '未通过' : row.status === 'risk' ? '接近上限' : '通过' }}
      </span>
      <div v-if="row.max_total_tokens != null && row.conservative_total_tokens != null">
        上下文余量 {{ row.max_total_tokens - row.conservative_total_tokens }} Token · 计数方式 {{ row.count_method }}
        <span v-if="row.blocking && row.code"> · {{ row.code }}</span>
      </div>
      <div v-if="row.prompt_char_limit && row.prompt_chars > row.prompt_char_limit">
        超出字符上限 {{ row.prompt_chars - row.prompt_char_limit }} 字符
      </div>
      <div v-if="row.message && row.blocking">{{ row.message }}</div>
      <div v-if="row.suggestions?.length && (row.blocking || row.status === 'risk')">建议 {{ row.suggestions.join('。') }}</div>
    </div>
  </div>
</template>
<script setup>
defineProps({ report: Object })
function inputBudget(row) {
  const tokens = row.conservative_total_tokens - row.max_new_tokens
  return Number.isSafeInteger(tokens) && tokens > 0 ? tokens : '未知'
}
</script>
<style scoped>
.budget-check {margin:10px 0; line-height:1.8; overflow-wrap:anywhere}
.prompt-check {border-top:1px solid #cad7e5;padding-top:5px;margin-top:5px}
</style>
