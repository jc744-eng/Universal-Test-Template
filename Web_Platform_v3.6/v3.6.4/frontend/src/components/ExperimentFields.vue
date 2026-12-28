<template>
  <div class="identity-grid" :class="{ 'only-group': groupOnly }">
    <div v-if="!groupOnly" class="field">
      <label :for="id + '-title'">实验名称</label>
      <input class="input" :id="id + '-title'" v-model="model.title" maxlength="80"
             :placeholder="placeholder || '留空自动命名'" autocomplete="off" />
    </div>
    <div class="field">
      <label :for="id + '-group'">{{ creating ? '新分组名称' : '实验分组' }}</label>
      <div class="group-control">
        <input v-if="creating" ref="groupInput" class="input" :id="id + '-group'" v-model="model.group" :aria-invalid="!!groupError"
               placeholder="例如 温度对照" maxlength="48" autocomplete="off" />
        <select v-else class="select" :id="id + '-group'" v-model="model.group">
          <option v-if="groupOnly" :value="null" disabled>请选择目标分组</option>
          <option value="">未分组</option>
          <option v-for="g in choices" :key="g" :value="g">{{ g }}</option>
        </select>
        <button type="button" class="btn btn-sm" @click="toggle">{{ creating ? '取消新建' : '新建分组' }}</button>
      </div>
      <span v-if="groupError" class="field-hint" role="status">{{ groupError }}</span>
    </div>
    <div class="field notes-field" v-if="edit && !groupOnly">
      <label :for="id + '-note'">备注</label>
      <textarea class="textarea" rows="3" :id="id + '-note'" maxlength="600" v-model="model.note"
                placeholder="记录研究目的、改动或观察结果"></textarea>
      <span class="field-hint">备注仅在工作台显示，导出对比表时会省略。</span>
    </div>
  </div>
</template>
<script setup>
import { computed, nextTick, ref, useId } from 'vue'
const props = defineProps({
  groups: {type: Array, default: () => []}, edit: Boolean, groupOnly: Boolean, placeholder: String,
})
const model = defineModel({type: Object, required: true})
const id = useId()
const groupInput = ref(null)
const creating = ref(false)
const groupError = computed(() => {
  if (creating.value) {
    const name = (model.value.group || '').trim()
    if (!name) return '请输入新分组名称，或取消新建。'
    if (name === '未分组') return '如需移出原分组，请取消新建并选择「未分组」。'
  }
  return props.groupOnly && model.value.group == null ? '请选择目标分组，或新建分组。' : ''
})
defineExpose({ groupError })
const choices = computed(() => [...new Set([...props.groups, model.value.group].filter(Boolean))])
let before = ''
async function toggle() {
  if (creating.value) {
    creating.value = false
    model.value.group = before
  } else {
    before = model.value.group
    creating.value = true
    model.value.group = ''
    await nextTick()
    groupInput.value?.focus()
  }
}
</script>
<style scoped>
.identity-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px 18px;align-items:start}
.identity-grid .field{min-width:0;margin:0}
.group-control{display:flex;align-items:stretch;gap:7px}
.group-control :is(input,select){flex:1 1 100%;min-width:0;width:0}
.group-control .btn{flex:none;white-space:nowrap}
.notes-field{grid-column:1 / -1}
.notes-field textarea{min-height:82px;resize:vertical}
.only-group{grid-template-columns:1fr}
@media(max-width:970px){.identity-grid{grid-template-columns:1fr}}
</style>
