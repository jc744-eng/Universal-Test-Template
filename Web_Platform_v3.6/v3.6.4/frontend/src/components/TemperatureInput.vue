<template>
  <input v-bind="$attrs" class="input" type="number" inputmode="decimal" min="0" max="2" step="0.1"
    v-model.number="value" :aria-invalid="!!issue" :aria-describedby="issue || hint ? messageId : undefined" />
  <span v-if="issue || hint" :id="messageId" class="temperature-hint" :class="{invalid:issue}" :role="issue ? 'alert' : undefined">
    {{ issue || '范围 0–2，箭头每次调整 0.1' }}
  </span>
</template>
<script setup>
import {computed, useId} from 'vue'
import {temperatureIssue} from '../utils/generation'
defineOptions({inheritAttrs:false})
const props=defineProps({samplingRequired:Boolean, hint:Boolean})
const value=defineModel()
const issue=computed(()=>temperatureIssue(value.value,props.samplingRequired))
const messageId=useId()
</script>
<style scoped>
.temperature-hint{display:block;margin-top:4px;color:var(--text-secondary);font-size:12px;line-height:1.5;white-space:normal}
.temperature-hint.invalid{color:var(--danger)}
.input[aria-invalid=true]{border-color:var(--danger)}
</style>
