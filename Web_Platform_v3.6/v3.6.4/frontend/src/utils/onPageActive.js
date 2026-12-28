import { onMounted, onActivated, onDeactivated } from 'vue'

// A lazy route may finish loading after KeepAlive has already activated its wrapper.
// Refresh once when the real page mounts, then once per subsequent activation.
export function onPageActive(refresh) {
  let active = false
  function enter() {
    if (active) return
    active = true
    return refresh()
  }
  onMounted(enter)
  onActivated(enter)
  onDeactivated(() => { active = false })
}
