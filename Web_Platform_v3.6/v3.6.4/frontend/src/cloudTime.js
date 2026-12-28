// Boot timestamps are Unix seconds recorded just before submitting the launch.
// In particular, the editable quotation form is not evidence of a running job.
export function sessionWindow(boot, session) {
  if (boot?.phase === 'stopped') return null
  if (!boot?.active && !boot?.lab_ready && !session?.active) return null
  // Never splice a partial launch record together with another run's duration.
  const matched = session?.active && session.session_id && (boot?.id != null
    ? session.session_id === boot.id
    : boot?.started_at == null && boot?.minutes == null)
  const start = boot?.started_at ?? (matched ? session.boot_started_at : null)
  const minutes = boot?.minutes ?? (matched ? session.boot_minutes : null)
  const valid = Number.isSafeInteger(start) && start > 0 && start < 1e11 &&
    Number.isSafeInteger(minutes) && minutes >= 1 && minutes <= 240
  return valid ? { start, minutes, uncertain: boot?.phase === 'uncertain' } : {}
}

const pad = n => String(n).padStart(2, '0')
function clockLabel(seconds) {
  return [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60].map(pad).join(':')
}
function localEnd(seconds, nowMs) {
  const end = new Date(seconds * 1000)
  const today = new Date(nowMs)
  let day = ''
  if (today.toDateString() !== end.toDateString()) {
    today.setDate(today.getDate() + 1)
    day = today.toDateString() === end.toDateString() ? '明天 ' : (end.getMonth() + 1) + ' 月 ' + end.getDate() + ' 日 '
  }
  return day + [end.getHours(), end.getMinutes(), end.getSeconds()].map(pad).join(':')
}

export function timeRemaining(period, nowMs) {
  if (!period) return null
  if (!period.start || period.start * 1000 > nowMs + 2000) {
    return { level: 'unknown', text: '--:--:--', note: '缺少可靠的开机时间或时长，请到 AUP 官网核对剩余时间。' }
  }
  const total = period.minutes * 60
  const deadline = period.start + total
  const seconds = Math.max(0, Math.min(total, Math.ceil(deadline - nowMs / 1000)))
  const level = !seconds ? 'expired' : seconds <= 60 ? 'urgent' :
    seconds <= 300 || period.uncertain ? 'warning' : 'normal'
  let note = '从提交开机申请开始估算，以 AUP 实际运行时间为准。'
  if (!seconds) note = '预计时长已用完，尚未确认停机。请核对 AUP 状态并核账。'
  else if (period.uncertain) note = '开机状态未确认，请尽快到 AUP 官网核对。'
  else if (seconds <= 60) note = '已进入最后 1 分钟，请立即保存工作区文件。'
  else if (seconds <= 300) note = '即将到时，请及时保存文件，结束后停机并核账。'
  return { level, seconds, minutes: period.minutes, text: clockLabel(seconds), end: localEnd(deadline, nowMs),
    percent: seconds / total * 100, note }
}

export function sessionChange(key, boot, session, status) {
  // An absent control window is not evidence of a stopped server.
  if (!key || typeof status?.open !== 'boolean') return ''
  if (!status.open) return 'disconnect'
  if (status.key && key !== status.key) return 'replace'
  const next = status.boot
  if (!next) return ''
  if (next.phase === 'stopped') {
    return boot.phase === 'stopped' && !session.active && next.id === boot.id ? '' : 'stop'
  }
  if (next.id !== boot.id && (next.id != null || boot.id != null)) return 'boot'
  if (typeof next.active === 'boolean' && !!boot.active !== next.active ||
      typeof next.lab_ready === 'boolean' && !!boot.lab_ready !== next.lab_ready ||
      typeof next.lab_detected === 'boolean' && !!boot.lab_detected !== next.lab_detected ||
      next.phase && next.phase !== boot.phase) return 'phase'
  const model = status.infer_session
  if (typeof model?.active === 'boolean' &&
      (model.active !== !!session.active || model.active &&
        ['session_id','repo','ref','commit','dtype','digest','load_count','ready','state']
          .some(k => model[k] !== session[k]))) return 'model'
  return ''
}
