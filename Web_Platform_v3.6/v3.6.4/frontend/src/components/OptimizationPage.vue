<template>
  <section class="practice-page page-3" data-testid="practice-page-3">
    <header class="practice-heading">
      <div><h1>多参数优化</h1><p>继承基线，组合调整模型参数和测试策略。对比改动前后的覆盖率与变异结果。</p></div>
      <PracticeArt :step="3" />
    </header>
    <div v-if="!experiments.length" class="comparison-empty">
      <span>当前空间暂无可选实验。请切换实验空间或先创建基线。</span>
      <button type="button" class="btn btn-sm" @click="$emit('navigate','new-p1')">去创建基线</button>
    </div>
    <NewRunView practice="p3" :runs-dir="runsDir" :env="env" :experiments="experiments"
      @job-started="$emit('job-started', $event)" @toast="$emit('toast', $event)" @navigate="$emit('navigate', $event)" />
  </section>
</template>

<script setup>
import NewRunView from './NewRunView.vue'
import PracticeArt from './PracticeArt.vue'

defineProps({ runsDir: String, env: Object, experiments: { type: Array, default: () => [] } })
defineEmits(['navigate', 'toast', 'job-started'])
</script>
