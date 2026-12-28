<template>
  <div class="field">
    <label :for="prefix + '-local-protocol'">本机推理协议</label>
    <select class="select" :id="prefix + '-local-protocol'" v-model="protocol">
      <option disabled value="">请确认原服务使用的协议</option>
      <option value="chat-completions">Chat Completions · JSON / SSE</option>
      <option value="ollama">Ollama 原生 · JSON（非流式）</option>
    </select>
    <span class="field-hint">{{ protocol === 'ollama' ? '请填写完整 /api/chat 地址，原生模式不支持流式。' : '兼容地址以 /chat/completions 结尾，可自定义路径前缀。' }}目录查询不会更改推理协议。</span>
  </div>
  <div class="field">
    <label :for="prefix + '-local-auth'">本机认证方式</label>
    <select class="select" :id="prefix + '-local-auth'" v-model="auth">
      <option value="none">无认证</option>
      <option value="bearer">Authorization · Bearer</option>
      <option value="x-api-key">X-API-Key</option>
      <option value="api-key">api-key</option>
    </select>
    <span class="field-hint">本机服务可能按需加载模型、转发代码或计费。请核对目标并确认授权。失败后请先核对服务记录。</span>
  </div>
  <div v-if="auth !== 'none' && !run" class="field">
    <label for="mp-local-env">专用密钥环境变量名</label>
    <input class="input" id="mp-local-env" v-model.trim="env" autocomplete="off" placeholder="留空时须在实践页输入临时密钥" />
  </div>
  <ApiCredentials v-if="auth !== 'none' && run" prefix="run-local" run
    v-model:name="env" v-model:secret="secret" />
</template>
<script setup>
import ApiCredentials from './ApiCredentials.vue'
defineProps({prefix: String, run: Boolean})
const protocol = defineModel('protocol')
const auth = defineModel('auth')
const env = defineModel('env')
const secret = defineModel('secret')
</script>
