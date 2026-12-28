import { inject, ref } from 'vue'

export const groupContext = Symbol('preferred experiment group')
export const useGroupContext = () => inject(groupContext, () => ref(null), true)
export const groupName = e => e?.organization?.group || ''
export const runNumber = n => n ? '#' + String(n).padStart(3, '0') : ''
// An untouched reviewed_tests copy exists from generation time. Only the
// selected attempt describes which files actually differed when it ran.
export function executedLabel(row) {
  const version = row?.execution_summary?.test_version ?? row?.test_version
  if (version === 'original') return '模型原稿'
  if (version === 'mixed') return '混合执行稿'
  if (version !== 'reviewed') return '执行稿待核实'
  const count = row.executed_modified_file_count
  if (count === 0) return '核验稿 · 与原稿相同'
  return Number.isInteger(count) && count > 0 ? '核验稿 · 改动 ' + count + ' 个文件' : '核验稿 · 改动未核实'
}
export const runTitle = e => e?.organization?.title || e?.automatic_title || e?.variant || e?.name || ''
export const runLabel = e => [runNumber(e?.organization?.number), runTitle(e)].filter(Boolean).join(' ')
export const pickerLabel = e => [
  e.organization ? groupName(e) || '未分组' : e.project_name,
  runLabel(e), e.role_label, e.model,
].filter(Boolean).join(' · ')

export function groupNames(items) {
  return [...new Set(items.map(groupName).filter(Boolean))].sort((a,b) => a.localeCompare(b, 'zh-CN', { numeric:true }))
}
export function matchesRun(e, q) {
  return !q || [runLabel(e), groupName(e) || '未分组', e.organization?.note, e.name, e.variant,
    e.model, e.framework, e.role_label, e.project_name].some(s => String(s || '').toLowerCase().includes(q))
}

// Only the picker order changes. Technical names and statistical variants remain unchanged.
export function preferGroup(items, group) {
  if (group == null) return items
  return [...items].sort((a, b) => Number(groupName(b) === group) - Number(groupName(a) === group))
}

export function comparisonOrder(items) {
  return [...items].sort((a, b) => Number(b.role_category === 'baseline') - Number(a.role_category === 'baseline')
    || (a.organization?.number || 0) - (b.organization?.number || 0)).map(e => e.name)
}
