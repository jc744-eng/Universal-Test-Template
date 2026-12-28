// 浏览器本地模型配置档案：只保存非敏感配置与能力声明，绝不保存真实 API Key。
const STORAGE_KEY = 'utt_model_profiles_v32'
const ALLOWED_KEYS = [
  'id', 'label', 'model_mode', 'local_protocol', 'api_protocol', 'endpoint', 'model', 'api_auth', 'api_key_env',
  'max_tokens', 'max_prompt_chars', 'temperature', 'context_window', 'notes', 'capabilities', 'parameter_profile',
]
const CAPABILITY_KEYS = ['supports_stream', 'supports_temperature', 'supports_stream_options', 'returns_reasoning']

// The current request path sends stream_options with SSE. Either restriction requires JSON.
export function streamDisabledReason(profile) {
  if (profile.model_mode === 'local' && profile.local_protocol === 'ollama')
    return '当前 Ollama 协议使用非流式响应。'
  if (profile.model_mode === 'api' && (profile.api_mapping ||
      ['anthropic-messages', 'gemini-generate-content'].includes(profile.api_protocol)))
    return '当前协议仅支持非流式响应。'
  if (profile.capabilities?.supports_stream === false)
    return '模型档案已关闭流式支持，本次使用非流式响应。'
  if (profile.capabilities?.supports_stream_options === false)
    return '模型档案不支持 stream_options，本次使用非流式响应。'
  return ''
}

function sanitizeCapabilities(raw) {
  const source = raw && typeof raw === 'object' ? raw : {}
  return Object.fromEntries(CAPABILITY_KEYS.map(key => [key, typeof source[key] === 'boolean' ? source[key] : true]))
}

export function localEndpointHint(protocol) {
  return protocol === 'ollama'
    ? '填写本机服务地址，路径示例 /api/chat'
    : '填写本机服务地址，路径示例 /v1/chat/completions'
}

export function parseHeadersText(text) {
  const raw = String(text || '').trim()
  if (!raw) return undefined
  if (raw.startsWith('{')) {
    const obj = JSON.parse(raw)
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) throw new Error('自定义请求头 JSON 须为键值对象。')
    const out = {}
    for (const [k, v] of Object.entries(obj)) out[String(k).trim()] = String(v).trim()
    return Object.keys(out).length ? out : undefined
  }
  const out = {}
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim()
    if (!trimmed) continue
    const idx = trimmed.indexOf(':')
    if (idx <= 0) throw new Error(`自定义请求头格式无效（应为 Header-Name: value）：${trimmed}`)
    const k = trimmed.slice(0, idx).trim()
    const v = trimmed.slice(idx + 1).trim()
    if (!k || !v) throw new Error(`自定义请求头键或值不能为空：${trimmed}`)
    out[k] = v
  }
  return Object.keys(out).length ? out : undefined
}

export function formatHeadersText(headers) {
  if (!headers || typeof headers !== 'object') return ''
  return Object.entries(headers)
    .filter(([k, v]) => typeof k === 'string' && typeof v === 'string' && k.trim() && v.trim())
    .map(([k, v]) => `${k.trim()}: ${v.trim()}`)
    .join('\n')
}

export function sanitizeProfile(profile) {
  const source = profile && typeof profile === 'object' ? profile : {}
  const clean = {}
  if (source.model_mode === 'api' && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(source.savedKeyId))
    clean.savedKeyId = source.savedKeyId
  for (const key of ALLOWED_KEYS) {
    if (key === 'capabilities') {
      clean.capabilities = sanitizeCapabilities(source.capabilities)
    } else if (source[key] !== undefined && source[key] !== null && typeof source[key] !== 'object') {
      clean[key] = source[key]
    }
  }
  if (clean.model_mode === 'api' && source.api_headers && typeof source.api_headers === 'object' && !Array.isArray(source.api_headers)) {
    const safeHeaders = {}
    for (const [k, v] of Object.entries(source.api_headers)) {
      if (typeof k !== 'string' || typeof v !== 'string') continue
      const low = k.trim().toLowerCase()
      if (!low || /secret|password|credential|token|auth|cookie|api-?key/.test(low)) continue
      if (/\b(?:basic|bearer)\s+\S+|hf_[a-z0-9_-]+|AKIA[a-z0-9]+|-----BEGIN\s+(?:[a-z0-9-]+\s+)*PRIVATE\s+KEY|\b(?:sk|pk)-[a-z0-9_-]{12,}|\bAIza[\w-]{20,}|\bgh[pousr]_[a-z0-9]{16,}|\bgithub_pat_\w{16,}/i.test(v)) continue
      safeHeaders[k.trim()] = v.trim()
    }
    if (Object.keys(safeHeaders).length) clean.api_headers = safeHeaders
  }
  if (clean.model_mode === 'api' && source.api_mapping != null) {
    // Keep field paths only. A malformed map must fail validation, never imply a protocol switch.
    const paths = (group, allowed) => Object.fromEntries(allowed.flatMap(key =>
      typeof group?.[key] === 'string' ? [[key, group[key]]] : []))
    clean.api_mapping = {
      request: paths(source.api_mapping.request, ['model', 'prompt', 'temperature', 'max_tokens']),
      response: paths(source.api_mapping.response, ['text', 'model', 'finish_reason', 'confirmed_temperature', 'confirmed_max_tokens', 'prompt_tokens', 'completion_tokens', 'total_tokens']),
    }
  }
  if (!clean.id) clean.id = `custom-${Date.now().toString(36)}`
  if (!clean.label) clean.label = clean.id
  if (!clean.model_mode) clean.model_mode = 'api'
  if (clean.model_mode === 'local') {
    delete clean.api_protocol
    if (!clean.local_protocol) {
      clean.api_key_env = ''
      delete clean.api_auth
    } else if (clean.api_auth === undefined) clean.api_auth = 'none'
  } else if (clean.api_auth === undefined) {
    clean.api_auth = 'bearer'
  }
  // 防御性删除任何可能被误传入的密钥字段
  for (const forbidden of ['api_key', '_model_api_key', 'password', 'token', 'authorization']) {
    delete clean[forbidden]
  }
  return clean
}

export function loadCustomProfiles() {
  try {
    const raw = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]')
    if (!Array.isArray(raw)) return []
    return raw.filter(item => item && typeof item === 'object').map(sanitizeProfile)
  } catch {
    return []
  }
}

export function saveCustomProfiles(profiles) {
  const clean = (Array.isArray(profiles) ? profiles : []).map(sanitizeProfile)
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(clean))
  } catch {
    throw new Error('浏览器无法保存档案，请检查本地存储权限或剩余空间。')
  }
  return clean
}

// Older servers and browser storage may still include a documentation endpoint.
// Keep the original saved records intact so users can review/remove them.
export function isExampleProfile(profile) {
  try {
    const host = new URL(profile.endpoint).hostname.toLowerCase().replace(/\.+$/, '')
    return ['example', 'example.com', 'example.net', 'example.org'].some(domain =>
      host === domain || host.endsWith('.' + domain))
  } catch {
    return false
  }
}

export function allPresetProfiles(env) {
  const presets = (env?.model_presets || []).filter(p => !p.template_only).map(sanitizeProfile)
  const custom = loadCustomProfiles().map(p => ({ ...p, is_custom: true }))
  const seen = new Set(presets.map(p => p.id))
  return [...presets, ...custom.filter(p => !seen.has(p.id))].filter(p => !isExampleProfile(p))
}
