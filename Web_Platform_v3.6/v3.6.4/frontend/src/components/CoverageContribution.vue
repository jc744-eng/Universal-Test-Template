<template>
  <section class="contribution" data-testid="coverage-contribution">
    <div class="inline-row">
      <strong>新测试多覆盖了多少代码？</strong>
      <button v-if="available" type="button" class="btn btn-sm" :disabled="busy" @click="$emit('measure')">
        {{ busy ? '正在提交…' : report ? '重新核算覆盖贡献' : '核算覆盖贡献' }}
      </button>
    </div>
    <p v-if="!report && !available" class="small muted">这次没有可用的覆盖报告，请检查覆盖率命令和运行日志。</p>
    <p v-else-if="!report" class="small muted">点击核算会在本机再跑测试，对比加入新测试前后的覆盖范围。不会调用模型。</p>
    <template v-else>
      <p v-if="!report.comparable" class="small alert alert-warning">覆盖数据不足或基线不可比，无法确定新增覆盖。</p>
      <div class="table-wrap" tabindex="0" aria-label="分套件覆盖结果，可横向滚动">
        <table class="data-table">
          <thead><tr><th>测试范围</th><th>通过 / 总数</th><th>{{ projectUnit === 'statement' ? '语句覆盖' : projectUnit === 'line' ? '行覆盖' : '源码覆盖' }}</th><th>分支覆盖</th></tr></thead>
          <tbody>
            <tr v-for="row in suites" :key="row.key">
              <td>{{ row.label }}</td><td>{{ countText(row.counts) }}</td>
              <td>{{ coverageText(project?.[projectUnit], row.key) }}</td>
              <td>{{ coverageText(project?.branch, row.key) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p class="small muted">仅生成文件按所选执行稿单独运行。新增覆盖取合并套件覆盖、原项目未覆盖的部分。缺少可靠证据时显示「—」。</p>
    </template>
  </section>
</template>
<script setup>
import { computed } from 'vue'
import { caseTotal } from '../utils/caseCounts'
const props = defineProps({ report: Object, available: Boolean, busy: Boolean, unit: String })
defineEmits(['measure'])
const project = computed(() => props.report?.scopes?.project)
const projectUnit = computed(() => props.report?.unit || props.unit || 'line')
const reliable = source => source?.counts_reliable === true ? source.test_counts : null
const suites = computed(() => [
  { key: 'baseline', label: '原项目', counts: reliable(props.report?.baseline) },
  { key: 'generated_only', label: '仅生成文件', counts: reliable(props.report?.generated?.generated_only_execution) },
  { key: 'combined', label: '合并套件', counts: reliable(props.report?.combined) },
  { key: 'added', label: '新增覆盖' },
])
function countText(counts) {
  const total = caseTotal(counts)
  return total == null ? '—' : counts.passed + ' / ' + total
}
function coverageText(metric, key) {
  if (!metric || !Number.isSafeInteger(metric.denominator) || metric.denominator <= 0) return '—'
  if (key === 'added' && (!props.report.comparable || metric.comparable === false)) return '—'
  if (key === 'generated_only' && props.report.generated?.generated_only_comparable === false) return '—'
  const covered = metric[key === 'added' ? 'added_count' : key + '_covered_count']
  if (!Number.isSafeInteger(covered) || covered < 0 || covered > metric.denominator) return '—'
  return covered + ' / ' + metric.denominator + ' (' + (covered * 100 / metric.denominator).toFixed(1) + '%)'
}
</script>
<style scoped>
.contribution{margin:14px 0;padding:12px 14px;background:var(--surface,#fff);border:1px solid var(--border);border-radius:12px}
.contribution .inline-row{justify-content:space-between;flex-wrap:wrap}
p{margin:8px 0 0;line-height:1.65}
.table-wrap{margin-top:10px;font-variant-numeric:tabular-nums}
</style>
