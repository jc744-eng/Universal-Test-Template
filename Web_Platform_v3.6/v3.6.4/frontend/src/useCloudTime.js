import { computed, onBeforeUnmount, provide, ref, shallowRef, watch } from 'vue'
import { api } from './api'
import { sessionWindow, timeRemaining } from './cloudTime'
import { liveLabel } from './selection'

export const cloudTimeKey = Symbol('AUP runtime')

// One clock for the entire workbench. The model manager unmounts during a practice.
export function provideCloudTime(desktop) {
  const period = shallowRef(null)
  const modelIdentity = ref('')
  const now = ref(Date.now())
  const stale = ref(false)
  const submitting = ref(false)
  let revision = 0
  let closed = false
  const snapshot = shallowRef(null)
  let bootId
  const clock = computed(() => {
    const value = timeRemaining(period.value, now.value)
    if (!stale.value || !value?.end || value.level === 'expired') return value
    return { ...value, level: value.level === 'urgent' ? 'urgent' : 'warning',
      note: '状态暂时无法同步，正在按上次开机记录估算。请核对 AUP 官网。' }
  })

  function update(boot, session) {
    if (closed) return
    revision++
    now.value = Date.now()
    stale.value = false
    period.value = sessionWindow(boot, session)
    const previousModel = modelIdentity.value
    modelIdentity.value = session?.ready && boot?.phase !== 'stopped'
      ? JSON.stringify([session.session_id || boot?.id,session.repo,session.commit,session.dtype,session.load_count])
      : ''
    if (!period.value || boot?.id !== bootId || modelIdentity.value !== previousModel) liveLabel.value = ''
    bootId = boot?.id
  }

  // Only read the existing desktop service's in-memory snapshot. No AUP commands.
  async function sync() {
    if (closed || !desktop() || document.hidden) return
    now.value = Date.now()
    // A manual refresh must supersede a stalled poll, even if the poll completes last.
    const ticket = ++revision
    try {
      const status = await api.attendedStatus()
      if (closed || ticket !== revision) return
      if (typeof status?.open !== 'boolean' ||
          (status.open && period.value && typeof status.boot?.active !== 'boolean' && status.boot?.phase !== 'stopped')) {
        stale.value = true
        return
      }
      // A page reload can land between quote verification and submission.
      // Recheck locally until the actual launch timestamp is available.
      submitting.value = !!(status.open && status.operation?.active &&
        status.operation.action === 'session_boot' && !status.boot?.active)
      if (status.open) update(status.boot, status.infer_session)
      else update(null, null)
      snapshot.value = status
    } catch {
      if (ticket === revision && !closed) stale.value = true
    }
  }

  watch(desktop, enabled => { if (enabled) sync(); else update(null, null) }, { immediate: true })
  watch(() => !!period.value, (active, previous, cleanup) => {
    if (!active) return
    const seconds = setInterval(() => { now.value = Date.now() }, 1000)
    cleanup(() => clearInterval(seconds))
  })
  // Other tabs can stop a session. These checks never poll the AUP site.
  watch(() => submitting.value ? 2500 : period.value ? 15000 : 0, (ms, previous, cleanup) => {
    if (!ms) return
    const refresh = setInterval(sync, ms)
    cleanup(() => clearInterval(refresh))
  })
  document.addEventListener('visibilitychange', sync)
  window.addEventListener('focus', sync)
  window.addEventListener('pageshow', sync)
  onBeforeUnmount(() => {
    closed = true
    document.removeEventListener('visibilitychange', sync)
    window.removeEventListener('focus', sync)
    window.removeEventListener('pageshow', sync)
  })
  const service = { clock, update, sync, modelIdentity, snapshot }
  provide(cloudTimeKey, service)
  return service
}
