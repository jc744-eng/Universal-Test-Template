// Counts in this audit are keyed by test identity, not filenames or
// declarations. An absent or incomplete baseline is not evidence of zero.
export function caseTotal(counts) {
  const values = ['passed', 'failed', 'errors', 'skipped'].map(key => counts?.[key])
  return values.every(n => Number.isSafeInteger(n) && n >= 0)
    ? values.reduce((sum, n) => sum + n, 0) : null
}

function confirmedCases(run, key) {
  const audit = run?.test_count_audit
  if (!audit || audit.partial || !['measured', 'zero'].includes(run.metric_states?.tests)) return null
  return caseTotal(audit[key])
}

export const addedCases = run => confirmedCases(run, 'new_case_counts')
export const generatedCases = run => confirmedCases(run, 'generated_case_counts')

export function scopeLabel(run) {
  const scope = run?.test_scope ?? run?.execution_summary?.test_scope ?? run?.metrics?.test_scope
  if (scope === 'generated_only') return '仅生成文件'
  if (scope === 'all') return '按项目命令'
  return '范围未核实'
}
