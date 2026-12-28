<template>
  <section class="practice-page page-1" data-testid="practice-page-1">
    <header class="practice-heading">
      <h1>基线测试生成</h1>
      <button type="button" class="btn btn-primary" :disabled="!run || run.projectBusy"
              @click="$emit('new-experiment')">＋ 新建实验</button>
      <p>选择项目和模型，提交后查看用例、覆盖率和变异结果。</p>
      <PracticeArt :step="1" />
    </header>
    <NewRunView ref="run" :key="experimentId" :initial="initial" practice="p1"
      :runs-dir="runsDir" :env="env" :experiments="experiments"
      @input="$emit('draft', true)" @draft="$emit('draft', $event)"
      @job-started="$emit('job-started', $event)" @toast="$emit('toast', $event)" @navigate="$emit('navigate', $event)" />
  </section>
</template>

<script setup>
import { ref, shallowRef, watch } from 'vue'
import NewRunView from './NewRunView.vue'
import PracticeArt from './PracticeArt.vue'

const props = defineProps({ runsDir: String, env: Object, experiments: { type: Array, default: () => [] }, experimentId: Number })
const emit = defineEmits(['navigate', 'toast', 'job-started', 'draft', 'new-experiment', 'busy'])
const run = ref(null)
const initial = shallowRef(null)
// KeepAlive retains this wrapper only within the same workspace.
watch(() => props.experimentId, () => { initial.value = run.value?.nextExperiment() })
watch(() => run.value?.projectBusy, busy => emit('busy', Boolean(busy)))
</script>

<style scoped>
.practice-heading {
  display:grid;
  grid-template-columns:minmax(0,1fr) auto;
  align-content:center;
  gap:6px 18px;
}
.practice-heading h1 {margin:0}
.practice-heading .btn {justify-self:end;white-space:nowrap}
.practice-heading p {grid-column:1}
.practice-heading .practice-art {right:148px;width:116px;bottom:5px}
@media(min-width:960px) {
  .practice-heading h1,.practice-heading p {padding-right:128px}
  .practice-heading .btn {grid-row:1 / 3;grid-column:2}
}
@media(max-width:959px) {
  .practice-heading .practice-art {display:none}
  .practice-heading p {grid-column:1 / -1}
}
</style>
