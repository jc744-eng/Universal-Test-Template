const API_BASE = ''
let cloudRevision = ''

function getToken() {
  try {
    return localStorage.getItem('utt_access_token') || ''
  } catch {
    return ''
  }
}

export function setAccessToken(token) {
  try {
    if (token) localStorage.setItem('utt_access_token', token)
    else localStorage.removeItem('utt_access_token')
  } catch {
    // ignore
  }
}

async function request(path, options = {}, asBlob = false) {
  const token = getToken()
  const headers = { ...(options.headers || {}) }
  if (token) headers['X-Access-Token'] = token
  if (cloudRevision) headers['X-Cloud-Revision'] = cloudRevision
  const res = await fetch(API_BASE + path, { ...options, headers })
  if (res.status === 401 && path !== '/api/health' && !path.startsWith('/api/usage-')) {
    const entered = window.prompt('服务器已启用访问口令（UTT_ACCESS_TOKEN），请输入口令：')
    if (entered) {
      setAccessToken(entered.trim())
      return request(path, options, asBlob)
    }
  }
  if (!res.ok) {
    let message = `HTTP ${res.status}`
    let errors = []
    let payload = null
    try {
      payload = await res.json()
      const detail = payload.detail
      if (typeof detail === 'string') message = detail
      else if (detail && typeof detail === 'object') message = detail.message || JSON.stringify(detail)
      if (Array.isArray(payload.errors) && payload.errors.length) errors = payload.errors
      if (detail && Array.isArray(detail.errors)) errors = detail.errors
    } catch {
      // ignore
    }
    const err = new Error(message)
    err.errors = errors
    err.payload = payload
    err.status = res.status
    err.code = (payload && payload.error && payload.error.code) || payload?.detail?.code || ''
    throw err
  }
  if (asBlob === 'tool') {
    const match = /^attachment; filename="([a-zA-Z0-9][a-zA-Z0-9_.+-]{1,178})"$/.exec(res.headers.get('content-disposition') || '')
    if (!match) throw new Error('未收到有效下载文件')
    const blob = await res.blob()
    if (!blob.size || blob.size !== Number(res.headers.get('content-length'))) throw new Error('下载文件不完整，请重试')
    return {filename:match[1], blob}
  }
  if (asBlob) return res.blob()
  const result = await res.json()
  const runtime = path === '/api/aup/runtime' ? result : result?.aup_runtime
  // Never silently refresh the revision of a stale tab.
  if (runtime?.revision && (!cloudRevision || (path === '/api/aup/runtime' && options.method === 'POST'))) {
    cloudRevision = runtime.revision
  }
  return result
}

function buildQuery(params) {
  const qs = new URLSearchParams()
  for (const [k, v] of Object.entries(params || {})) {
    if (v !== undefined && v !== null && v !== '') qs.set(k, String(v))
  }
  const s = qs.toString()
  return s ? `?${s}` : ''
}

function withTokenQuery(params) {
  const token = getToken()
  return buildQuery(token ? { ...params, token } : params)
}

function postJson(path, body, method = 'POST') {
  return request(path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  })
}

export const api = {
  attendedStatus: (site = '') => request(`/api/deploy/attended/status${buildQuery(site ? { site } : {})}`),
  attendedProgress: () => request('/api/deploy/attended/progress', {cache:'no-store'}),
  attended: (action, data) => postJson('/api/deploy/attended', {action, ...data, consent:true}),
  inventorySite: () => request('/api/deploy/inventory'),
  inventory: site => postJson('/api/deploy/inventory', {site, consent:true}),
  deploymentExamples: () => request('/api/deploy/examples'),
  deploymentBook: data => request('/api/deploy/notebook', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data)
  }, true),
  getEnv: () => request('/api/env'),
  getEnvHealth: () => request('/api/env/health'),
  downloadTool: tool => request('/api/env/download/' + encodeURIComponent(tool), {
    method: 'POST', headers: {'X-UTT-Download': '1'}, redirect:'error', mode:'same-origin'
  }, 'tool'),
  modelLimits: payload => postJson('/api/models/limits', payload),
  testModelConnection: payload => postJson('/api/models/test-connection', payload),
  getModelProfiles: () => request('/api/models/profiles'),
  credentialStatus: name => postJson('/api/models/credential-status', { api_key_env: name }),
  modelEnvironment: (options = {}) => postJson('/api/models/environment', options),
  probeExternal: (payload) => postJson('/api/models/connection', payload),
  probeCloud: (payload) => postJson('/api/cloud-models/connection', payload),
  simulateModel: (payload) => postJson('/api/models/simulate', payload),
  getDashboard: (runsDir) => request(`/api/dashboard${buildQuery({ runs_dir: runsDir })}`),
  getPresets: () => request('/api/config/presets'),
  localModels: (endpoint, protocol) => postJson('/api/models/local', { endpoint, protocol }),
  inheritConfig: (payload) => postJson('/api/config/inherit', payload),
  diffConfig: (payload) => postJson('/api/config/diff', payload),
  validateConfig: (payload) => postJson('/api/config/validate', payload),
  preflight: (payload) => postJson('/api/preflight', payload),
  promptPreview: (payload) => postJson('/api/prompt/preview', payload),
  cleanupUploads: () => request('/api/uploads/cleanup', { method: 'POST' }),
  pickProjectDirectory: () => postJson('/api/projects/pick-directory', {}),
  createWorkspace: name => postJson('/api/projects/workspace', { name }),
  workspaceTrash: () => postJson('/api/projects/workspace/trash', {}),
  changeWorkspace: (space, action) => postJson('/api/projects/workspace/' + action,
    { path: space.path, title: space.title, confirmed: true,
      ...(action === 'delete' ? { count: space.count, archive_version: space.archive_version } : {}) }),
  scanProject: (projectDir) => postJson('/api/projects/scan', { project_dir: projectDir }),
  contextDepth: (payload) => postJson('/api/projects/context-depth', payload),
  resolveRequests: (payload) => postJson('/api/projects/resolve-requests', payload),
  uploadProject: async (file) => {
    const fd = new FormData()
    fd.append('file', file)
    return request('/api/projects/upload', { method: 'POST', body: fd })
  },
  listRuns: (runsDir, filters = {}) =>
    request(`/api/runs${buildQuery({ runs_dir: runsDir, ...filters })}`),
  getRunDetail: (expName, runsDir, attempt = '') =>
    request(`/api/runs/${encodeURIComponent(expName)}${buildQuery({ runs_dir: runsDir, attempt })}`),
  deleteRun: (expName, runsDir) =>
    request(`/api/runs/${encodeURIComponent(expName)}${buildQuery({ runs_dir: runsDir })}`, { method: 'DELETE' }),
  startRun: (payload) => postJson('/api/runs/start', payload),
  organizeRuns: (payload) => postJson('/api/runs/organize', payload),
  getFeedback: (expName, runsDir, coverage_start = 0, mutation_start = 0) =>
    request(`/api/runs/${encodeURIComponent(expName)}/feedback${buildQuery({ runs_dir: runsDir, coverage_start, mutation_start })}`),
  revisePreflight: (expName, payload) => postJson(`/api/runs/${encodeURIComponent(expName)}/revise/preflight`, payload),
  reviseRun: (expName, payload) => postJson(`/api/runs/${encodeURIComponent(expName)}/revise`, payload),
  executeDraft: (expName, payload) => postJson(`/api/runs/${encodeURIComponent(expName)}/execute`, payload),
  measureContribution: (expName, payload) => postJson(`/api/runs/${encodeURIComponent(expName)}/contribution`, payload),
  renameReply: (expName, payload) => postJson('/api/runs/' + encodeURIComponent(expName) + '/rename-reply', payload),
  offlineReply: (expName, payload) => postJson(`/api/runs/${encodeURIComponent(expName)}/offline-reply`, payload),
  resumeReply: (expName, payload) => postJson(`/api/runs/${encodeURIComponent(expName)}/resume-reply`, payload),
  saveReviewedTests: (expName, payload) => postJson(`/api/runs/${encodeURIComponent(expName)}/tests`, payload, 'PUT'),
  sampleRun: (expName, payload) => postJson(`/api/runs/${encodeURIComponent(expName)}/sample`, payload),
  compare: (runsDir, names) =>
    request(`/api/compare${buildQuery({ runs_dir: runsDir, experiments: (names || []).join(','), format: 'json' })}`, { cache: 'no-store' }),
  importCloudRun: (payload) => postJson('/api/runs/import-cloud', payload),
  exportComparison: (runsDir, names, format, snapshot) =>
    request(`/api/compare${buildQuery({ runs_dir: runsDir, experiments: (names || []).join(','), format, expected_comparison: snapshot, download: true })}`,
      { cache: 'no-store', redirect: 'error' }, true),
  getAggregate: (runsDir) => request(`/api/aggregate${buildQuery({ runs_dir: runsDir })}`),
  runAggregate: (runsDir, baselineVariant) =>
    postJson('/api/aggregate', { runs_dir: runsDir, baseline_variant: baselineVariant }),
  listJobs: () => request('/api/jobs'),
  getJob: (jobId) => request(`/api/jobs/${encodeURIComponent(jobId)}`),
  cancelJob: (jobId) => request(`/api/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' }),
  clearFinishedJobs: () => request('/api/jobs/clear-finished', { method: 'POST' }),
  artifactUrl: (expName, relPath, runsDir) =>
    `/api/runs/${encodeURIComponent(expName)}/artifact/${relPath}${withTokenQuery({ runs_dir: runsDir })}`,
  evidenceUrl: (expName, runsDir) =>
    `/api/runs/${encodeURIComponent(expName)}/api-evidence${withTokenQuery({ runs_dir: runsDir })}`,
  downloadZipUrl: (expName, runsDir, attempt = '') =>
    `/api/runs/${encodeURIComponent(expName)}/download${withTokenQuery({ runs_dir: runsDir, attempt })}`,
  exportRunUrl: (expName, runsDir, format = 'markdown', attempt = '') =>
    `/api/export/run/${encodeURIComponent(expName)}${withTokenQuery({ runs_dir: runsDir, format, attempt })}`,
  downloadCsvUrl: (runsDir, aggregationId) =>
    `/api/aggregate/csv${withTokenQuery({ runs_dir: runsDir, aggregation_id: aggregationId })}`,
  streamJobUrl: (jobId) => `/api/jobs/${encodeURIComponent(jobId)}/stream${withTokenQuery({})}`,
  getProviders: () => request('/api/models/providers'),
  computePlatforms: () => request('/api/compute-simulation'),
  simulateCompute: body => postJson('/api/compute-simulation', body),
  directoryPreview: (body) => postJson('/api/cloud-accounts/directory-preview', body),
  readDirectory: (profile, revision) => postJson('/api/cloud-accounts/read-directory', { profile, revision, consent: true }),
  costReport: raw => request('/api/cost-report', {
    method:'POST', headers:{'Content-Type':'application/json'}, body:raw, cache:'no-store', redirect:'error'
  }),
  unlockUsage: (session, enrollment, password) => request('/api/usage-unlock', {
    method:'POST', headers:{'Content-Type':'application/json','X-Usage-Session':session},
    cache:'no-store', redirect:'error', body:JSON.stringify({enrollment,password})
  }),
  usagePairing: () => request('/api/usage-pairing', {cache:'no-store', redirect:'error'}),
  unpair: session => request('/api/usage-pairing', {
    method:'DELETE', keepalive:true, headers:{'X-Usage-Session':session}, cache:'no-store', redirect:'error'
  }),
  usageGrant: (session, signal) => request('/api/usage-history', {
    headers:session ? {'X-Usage-Session':session} : {}, signal, cache:'no-store', redirect:'error'
  }),
  usageHistory: (profile, revision, grant_version, signal, session) => request('/api/usage-history', {
    method:'POST', headers:{'Content-Type':'application/json', ...(session ? {'X-Usage-Session':session} : {})}, signal, cache:'no-store', redirect:'error',
    body:JSON.stringify({profile,revision,grant_version,consent:true})
  }),
  accounts: () => request('/api/cloud-accounts'),
  changeAccount: (action, body, revision) => postJson('/api/cloud-accounts', { action, body, revision }),
  aupRuntime: () => request('/api/aup/runtime'),
  setAupRuntime: (enabled, revision) => postJson('/api/aup/runtime', { enabled, revision }),
  aupStatus: (probe = false) => request(`/api/aup/status${buildQuery({ probe: probe ? 'true' : '' })}`),
  aupAttendedSession: () => request('/api/aup/attended-session'),
  attachCloudBilling: (payload) => postJson('/api/runs/attach-cloud-billing', payload),
  aupPreflight: (payload) => postJson('/api/aup/preflight', { payload }),
  aupRuns: () => request('/api/aup/runs'),
  getAupRun: (platformJobId) => request(`/api/aup/runs/${encodeURIComponent(platformJobId)}`),
  aupRecover: (payload) => postJson('/api/aup/recover', payload),
  // ---- v3.4.2 云端模型管理中心（仅本地回环 Mock；页面只读刷新不启动 GPU/不扣费） ----
  cloudOverview: () => request('/api/cloud-models/overview'),
  cloudTaskModels: () => request('/api/cloud-models/task-models'),
  cloudService: () => request('/api/cloud-models/service'),
  listCloudModels: (params = {}) => request(`/api/cloud-models${buildQuery(params)}`),
  checkCloudModel: (payload, previewOnly = false) => postJson('/api/cloud-models/check' + (previewOnly ? '?preview_only=true' : ''), payload),
  addCloudModel: checkId => postJson('/api/cloud-models', { registration_check_id: checkId }),
  getCloudModel: (modelId) => request(`/api/cloud-models/${encodeURIComponent(modelId)}`),
  updateCloudModel: (modelId, payload) =>
    request(`/api/cloud-models/${encodeURIComponent(modelId)}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload || {}),
    }),
  removeCloudModel: (modelId, payload = {}) =>
    request(`/api/cloud-models/${encodeURIComponent(modelId)}`, {
      method: 'DELETE', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload || {}),
    }),
  setDefaultCloudModel: (modelId) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/set-default`, {}),
  checkCloudModelCache: (modelId) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/cache/check`, {}),
  preflightCloudCompat: (modelId, payload) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/preflight`, payload || {}),
  preflightCloudDownload: (modelId, payload) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/download/preflight`, payload || {}),
  startCloudDownload: (modelId, payload) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/download`, payload || {}),
  preflightCloudVerify: (modelId, payload) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/verify/preflight`, payload || {}),
  startCloudVerify: (modelId, payload) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/verify`, payload || {}),
  preflightCloudDelete: (modelId, payload) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/cache/delete/preflight`, payload || {}),
  deleteCloudCache: (modelId, payload) =>
    postJson(`/api/cloud-models/${encodeURIComponent(modelId)}/cache/delete`, payload || {}),
  cloudOperations: (params = {}) => request(`/api/cloud-models/operations${buildQuery(params)}`),
  cloudOperation: (opId) => request(`/api/cloud-models/operations/${encodeURIComponent(opId)}`),
  cancelCloudOperation: (opId) =>
    postJson(`/api/cloud-models/operations/${encodeURIComponent(opId)}/cancel`, {}),
  recoverCloudOperation: (opId) =>
    postJson(`/api/cloud-models/operations/${encodeURIComponent(opId)}/recover`, {}),
  cloudExport: () => request('/api/cloud-models/export'),
  cloudImport: (payload) => postJson('/api/cloud-models/import', payload),
  // ---- 项目分析、测试范围与公开仓库导入 ----
  v35AnalyzeProject: (payload) => postJson('/api/v35/projects/analyze', payload),
  v35ProjectTargets: (payload) => postJson('/api/v35/projects/targets', payload),
  importPublicProject: (payload) => postJson('/api/projects/github', payload),
}
