// The backend supplies absolute paths. A browser on Windows may be looking
// at a Linux server, so the browser's own platform cannot select the rules.
export function workspaceKey(path) {
  if (typeof path !== 'string' || !path) return ''
  if (/^(?:[A-Za-z]:[\\/]|\\\\|\/\/)/.test(path)) {
    return path.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase()
  }
  if (!path.startsWith('/')) return ''
  return path.replace(/\/+$/, '') || '/'
}

export function jobWorkspace(job) {
  const paths = [job?.runs_dir, job?.meta?.runs_dir, job?.result?.runs_dir].filter(Boolean)
  const key = workspaceKey(paths[0])
  return key && paths.every(path => workspaceKey(path) === key) ? paths[0] : ''
}

export function workspaceAccessIssue(env, directory) {
  if (typeof env?.server_mode !== 'boolean') return '尚未获取工作台配置，请等待读取或重新连接。'
  if (env.server_mode) return ''
  if (!Array.isArray(env.preset_runs_dirs)) return '实验空间列表尚未就绪，请刷新数据。'
  const space = env.preset_runs_dirs.find(s => s?.path && s.path === directory)
  if (!space || space.placeholder) return '请先在侧栏新建或恢复实验空间。'
  return ''
}
