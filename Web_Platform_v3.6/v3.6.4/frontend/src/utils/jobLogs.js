export function classifyLog(msg) {
  // JavaScript word boundaries do not delimit Chinese words. Remove explicit
  // zero counters first, but still inspect the other fields in the same line.
  const text = String(msg || '')
    .replace(/(?:错误|失败|异常|超时)(?:数|次数)?\s*[:：=]?\s*0(?!\d)/g, ' ')
    .replace(/(?:没有|无|未发生)(?:错误|失败|异常|超时)|超时(?:设置|上限|预算|参数|时长)/g, ' ')
    .replace(/\b(?:0|no)\s+(?:errors?|failed|failures?|exceptions?|timeouts?)\b/gi, ' ')
  if (/(?:退出码|\bexit[\s_-]+code)\s*[:：=]?\s*[+-]?[1-9]\d*/i.test(text)) return 'error'
  if (/错误|失败|异常|超时/.test(text)) return 'error'
  if (/\b(?:errors?|failed|failures?|traceback|fatal|exceptions?|timeout|cancelled|canceled)\b/i.test(text)
      || /\b[A-Za-z]\w*(?:Error|Exception)\b/.test(text)) return 'error'
  if (/警告|跳过|未安装|降级|重试|\b(?:warn|warning|skipped|missing|retry|retrying)\b/i.test(text)) return 'warn'
  return 'info'
}
