// Only directory observations. No account, credentials, model claims or payment authority.
export function catalogSnapshot(data, index, adapter) {
  if (!data || data.source !== adapter.source || data.can_apply !== false ||
      !Number.isSafeInteger(index) || index < 0 || !Array.isArray(data.resources) ||
      !/^[a-f0-9]{32}$/.test(data.run_id ?? '') ||
      !/^[a-f0-9]{64}$/.test(data.input_sha256 ?? '') ||
      typeof data.observed_at !== 'string' || !Number.isFinite(Date.parse(data.observed_at)) ||
      typeof data.enabled !== 'boolean') return null
  const row = data.resources[index]
  const count = v => v === null || (Number.isSafeInteger(v) && v > 0)
  if (!row || !count(row.cpu) || !count(row.gpu_count) ||
      !(row.memory === null || /^[0-9]+(Mi|Gi|Ti)$/.test(row.memory)) ||
      !Array.isArray(row.accelerators) || new Set(row.accelerators).size !== row.accelerators.length) return null
  const candidates = []
  for (const key of row.accelerators) {
    if (typeof key !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(key)) return null
    const rate = Object.hasOwn(data.rates ?? {}, key) ? data.rates[key] : null
    if (rate !== null && (typeof rate !== 'string' || !/^\d+(\.\d+)?([eE][+-]?\d+)?$/.test(rate) ||
        !Number.isFinite(Number(rate)))) return null
    candidates.push({key, rate})
  }
  return {
    schema: 'utt.catalog-observation/1', source: adapter.source,
    run_id: data.run_id, projection_sha256: data.input_sha256, observed_at: data.observed_at,
    row: index + 1, requirements: {cpu: row.cpu, memory: row.memory, gpu_count: row.gpu_count},
    candidates, rate_basis: {enabled: data.enabled, unit: adapter.unit, verified_charge: false},
    actual_hardware: null, model_revision: null, quantization: null, framework: null,
    configured: null, sent: null, confirmed: null, charged: null, cost_upper: null,
    can_apply: false, experiment_result: false
  }
}
