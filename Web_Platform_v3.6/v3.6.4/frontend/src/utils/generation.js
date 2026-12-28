// Arrow increments are a convenience, not a rounding rule for decimal input.
export function temperatureIssue(value, samplingRequired = false) {
  const numeric = typeof value === 'number' ||
    (typeof value === 'string' && value.trim() !== '' && /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/.test(value))
  const n = numeric ? Number(value) : NaN
  if (!Number.isFinite(n) || n < 0 || n > 2) return '采样温度须填写 0 到 2 之间的数字。'
  if (samplingRequired && n === 0) return '启用云端采样时温度须大于 0，或关闭采样。'
  return ''
}

// Refresh untouched fields only. Passing no previous defaults explicitly restores the profile.
export function generationChanges(current, previous, next, streamBlocked) {
  return Object.fromEntries(Object.entries(next).filter(([key])=>
    !previous || current[key]===previous[key] || (key==='stream' && streamBlocked)))
}
