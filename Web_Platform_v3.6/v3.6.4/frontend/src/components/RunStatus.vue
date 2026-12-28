<template>
  <span class="run-state">
    <span class="pill" :class="hint ? 'pill-muted' : tone">{{ label || '状态未知' }}</span>
    <span v-if="hint" class="pill" data-testid="test-outcome" :class="hint.tone"
      :title="hint.text + '。任务已结束，详情请看实验报告。'">{{ compact && hint.short ? hint.short : hint.text }}</span>
  </span>
</template>

<script setup>
import { computed } from 'vue'
import { outcomeHint } from '../utils/roundReview'

const props = defineProps({ run: Object, tone: String, label: String, compact: Boolean })
const hint = computed(() => outcomeHint(props.run))
</script>

<style scoped>
.run-state { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 3px 5px; max-width: 100%; vertical-align: middle; }
</style>
