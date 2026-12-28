<template>
  <div class="form-grid api-credentials">
    <div class="field">
      <label :for="prefix + '-env'">密钥环境变量名</label>
      <ModelEnvInput :id="prefix + '-env'" v-model="name" placeholder="选择或填写变量名" />
      <span class="field-hint" aria-live="polite">{{ status?.message || (name ? '正在识别变量…' : '可从下拉框选择密钥变量，无需填写密钥值。') }}</span>
      <button v-if="editable && name !== original" type="button" class="btn btn-sm" :disabled="!!name && !status?.valid" @click="$emit('persist')">保存变量名</button>
    </div>
    <div class="field">
      <label :for="prefix + '-key'">{{ remember && allowSave && !name ? 'API 密钥' : '临时密钥' }}{{ saved && !name ? ' · 已保存' : status?.configured ? ' · 当前使用环境变量' : '（可选）' }}</label>
      <div class="credential-box">
        <input :id="prefix + '-key'" type="password" v-model="secret" class="input" autocomplete="off"
          :placeholder="saved && !name ? '••••••••  留空使用已保存密钥' : remember && allowSave && !name ? '输入服务商 API Key' : run ? '仅本次请求内存使用' : '留空使用环境变量'" />
      </div>
      <label v-if="allowSave && !name" class="checkbox-row">
        <input id="mp-remember" type="checkbox" v-model="remember" />
        随档案保存输入的密钥并默认使用
      </label>
      <span v-if="allowSave && remember && !name" class="field-hint">点击保存后加密存入当前浏览器。共用设备请取消勾选。</span>
      <span v-else class="field-hint">临时密钥仅本次使用，不保存。</span>
    </div>
  </div>
</template>
<script setup>
import { ref, watch } from 'vue'
import { api } from '../api'
import ModelEnvInput from './ModelEnvInput.vue'
defineProps({ prefix: String, run: Boolean, editable: Boolean, original: String, allowSave: Boolean, saved: Boolean })
const remember = defineModel('remember', { default: false })
defineEmits(['persist'])
const name = defineModel('name', { default: '' })
const secret = defineModel('secret', { default: '' })
const status = ref(null)
watch(name, (value, old, onCleanup) => {
  status.value = null
  if (!value) return
  if (!/^[a-zA-Z_][a-zA-Z_0-9]{0,127}$/.test(value)) {
    status.value = { valid: false, message: '这里只填变量名。密钥请填在临时密钥框。' }
    return
  }
  let cancelled = false
  const timer = setTimeout(async () => {
    try {
      const hint = await api.credentialStatus(value)
      if (!cancelled) status.value = hint
    } catch {
      if (!cancelled) status.value = { valid: false, message: '无法识别环境变量，请检查本地网站服务。' }
    }
  }, 280)
  onCleanup(() => { cancelled = true; clearTimeout(timer) })
}, { immediate: true })
</script>
<style scoped>
.api-credentials { grid-column: 1 / -1; margin: 8px 0; }
.api-credentials button { align-self: flex-start; }
</style>
