<template>
  <section class="evidence-batch" :data-testid="kind + '-batch'" :aria-busy="busy">
    <header>
      <h4>{{ title }}</h4>
      <div v-if="size > 0 && total > size" class="actions">
        <button type="button" class="btn btn-sm" :disabled="busy || start === 0"
          :aria-label="title + '上一批'" @click="emit('move', Math.max(0, start - size))">上一批</button>
        <button type="button" class="btn btn-sm" :disabled="busy || end >= total"
          :aria-label="title + '下一批'" @click="emit('move', end)">下一批</button>
      </div>
    </header>
    <p class="muted small" aria-live="polite">
      <template v-if="!total && kind === 'mutation' && feedback.mutation_report?.total">缺少可定位的逐项明细，本轮未选用变异。</template>
      <template v-else-if="!total">没有可选的明细</template>
      <template v-else-if="!size">本轮不选取 · 共 {{ total }} 条</template>
      <template v-else>本轮选用第 {{ start + 1 }}–{{ end }} 条 · 共 {{ total }} 条</template>
      <template v-if="end - start > rows.length"> · 仅预览前 {{ rows.length }} 条，调小每批条数可逐批核对</template>
    </p>
    <div v-for="(gap, i) in rows" :key="start + i" class="evidence-row">
      <template v-if="kind === 'coverage'">
        <span class="pill">{{ 'missing_branch_to' in gap ? '分支' : '行' }}</span>
        <code>{{ gap.file }} · {{ lineLabel(gap) }}<template v-if="gap.missing_branch_to > 0"> → {{ gap.missing_branch_to }}</template></code>
      </template>
      <template v-else>
        <span class="pill">{{ statusLabel(gap) }}</span>
        <code>{{ gap.file }} · {{ lineLabel(gap) }} · {{ gap.class }} {{ gap.method }}{{ gap.descriptor }}</code>
        <code>{{ gap.mutator }}<template v-if="gap.index != null"> · 索引 {{ gap.index }}</template><template v-if="gap.block != null"> · 块 {{ gap.block }}</template></code>
      </template>
      <code v-if="gap.source">{{ gap.source }}</code>
    </div>
  </section>
</template>

<script setup>
import { computed } from 'vue'

const props = defineProps({
  kind: { type: String, required: true },
  feedback: { type: Object, required: true },
  limit: { type: [String, Number], default: '' },
  busy: Boolean,
})
const emit = defineEmits(['move'])
const title = computed(() => props.kind === 'coverage' ? '未覆盖的行与分支' : '待补测的变异')
const start = computed(() => props.feedback[props.kind + '_start'] || 0)
const total = computed(() => props.feedback[props.kind + '_gap_count'] || 0)
const size = computed(() => props.limit === '' ? total.value : Math.max(0, Number(props.limit)))
const end = computed(() => Math.min(start.value + size.value, total.value))
const rows = computed(() => (props.feedback[props.kind + '_gaps'] || []).slice(0, size.value))
const lineLabel = gap => gap.line > 0 ? '第 ' + gap.line + ' 行' : '未提供行号'
function statusLabel(gap) {
  if (gap.status === 'SURVIVED') return '已覆盖，未检出'
  if (['NO_COVERAGE', 'NO_TESTS'].includes(gap.status)) return '未覆盖'
  return gap.status || '状态未知'
}
</script>

<style scoped>
.evidence-batch { margin: 16px 0 4px }
header, .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px }
header { justify-content: space-between }
h4 { margin: 0 }
p { margin: 6px 0 }
.evidence-row { grid-template-columns: minmax(0, 1fr) }
</style>
