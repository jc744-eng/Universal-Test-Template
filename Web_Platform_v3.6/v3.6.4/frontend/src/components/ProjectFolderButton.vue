<template>
  <button type="button" class="btn" :class="{ 'btn-primary': primary }"
          :disabled="disabled || busy" :aria-busy="busy"
          title="选择电脑上的项目文件夹，确认后自动扫描" @click="pick">
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
         stroke-width="1.8" stroke-linejoin="round" aria-hidden="true">
      <path d="M3 19V5a1 1 0 0 1 1-1h6l2 3h8a1 1 0 0 1 1 1v3M3 19l3-8h16l-3 8H3Z" />
    </svg>
    {{ busy ? '等待选择…' : '选择文件夹' }}
  </button>
</template>

<script setup>
import { onBeforeUnmount } from 'vue'
import { api } from '../api'

const props = defineProps({ disabled: Boolean, primary: Boolean })
const busy = defineModel('busy', { type: Boolean, required: true })
const emit = defineEmits(['selected', 'error'])
let disposed = false
onBeforeUnmount(() => { disposed = true })

async function pick() {
  if (busy.value || props.disabled) return
  busy.value = true
  try {
    const { project_dir } = await api.pickProjectDirectory()
    if (project_dir && !disposed) emit('selected', project_dir)
  } catch (error) {
    if (!disposed) emit('error', error.message)
  } finally {
    busy.value = false
  }
}
</script>
