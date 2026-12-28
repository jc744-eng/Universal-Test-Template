<template>
  <section class="depth-profile" :class="{compact}" data-testid="depth-profile">
    <div class="depth-line">
      <label v-if="!compact" :for="id">上下文深度</label>
      <select v-if="editable" class="select" :id="id" :aria-label="compact ? '上下文深度的覆盖值' : '上下文深度'"
              :disabled="!profile || !!inactive || !limit" :value="inactive ? 0 : modelValue"
              @change="emit('update:modelValue', Number($event.target.value))">
        <option :value="0">0 层 · 不自动附带</option>
        <option v-for="i in inactive ? 0 : limit" :key="i" :value="i">
          {{ i }} 层{{ profile.layer_counts.length ? ' · 新增 ' + profile.layer_counts[i-1] + (profile.independent ? ' 次引用' : ' 个文件') : '' }}
        </option>
      </select>
      <span v-else-if="profile && !inactive" class="inherited">沿用基线 {{ modelValue }} 层</span>
      <div v-if="profile" class="depth-facts" aria-live="polite">
        <span>项目最深 {{ profile.project_max }} 层</span>
        <strong v-if="profile.scope_max != null">当前最多 {{ profile.scope_max }} 层</strong>
        <span v-if="!inactive && profile.scope_max != null && modelValue <= limit">
          {{ profile.independent ? '共 ' + attached + ' 次引用' : '可附带 ' + attached + ' 个文件' }}
        </span>
      </div>
      <span v-else class="small" :class="error ? 'failed' : 'muted'" role="status">{{ error || '正在核对项目依赖…' }}</span>
      <button v-if="error || profile" type="button" class="depth-refresh" title="重新计算依赖层数"
              aria-label="重新计算依赖层数" @click="emit('refresh')"><UiIcon name="refresh" /></button>
    </div>
    <div v-if="inactive" class="inactive">{{ inactive }}<slot /></div>
    <details v-if="profile?.project_path?.length">
      <summary>查看依赖路径</summary>
      <div class="path" :title="profile.project_path.join(' → ')">
        <span v-for="(path, index) in profile.project_path" :key="path"><b v-if="index">→ </b>{{ path }}</span>
      </div>
      <p>上方展示全项目的一条最深路径，可能不经过所选文件。“当前最多”和附带数量按所选目标计算，每个文件只计首次到达的层数。仅统计扫描识别的项目内候选依赖，实际内容还受提示词预算限制。</p>
      <p v-if="profile.independent">独立请求按各自的目标统计。同一依赖在多个请求中会分别计数。</p>
    </details>
    <div v-else-if="profile" class="muted small">本次扫描未识别到项目内文件依赖。</div>
  </section>
</template>

<script setup>
import { computed, useId } from 'vue'
import UiIcon from './UiIcon.vue'
const props = defineProps({
  profile:Object, modelValue:Number, compact:Boolean, editable:{type:Boolean, default:true},
  inactive:String, error:String,
})
const emit = defineEmits(['update:modelValue', 'refresh'])
const id = useId()
const limit = computed(() => props.profile?.scope_max ?? props.profile?.project_max ?? 0)
const attached = computed(() => (props.profile?.layer_counts || []).slice(0,props.modelValue).reduce((n,c) => n+c,0))
</script>

<style scoped>
.depth-profile{display:grid;grid-template-columns:minmax(0,1fr);gap:5px;min-width:0;margin-top:12px;line-height:1.55;font-size:12px;color:var(--muted,#53617a);white-space:normal;overflow-wrap:anywhere}
.depth-profile.compact{margin:0}
.depth-line,.depth-facts,.path{display:flex;align-items:center;gap:5px 10px;flex-wrap:wrap;min-width:0}
.depth-line label,.inherited{font-size:13px;color:var(--text,#162345);font-weight:600;margin:0}
.depth-line .select{min-width:0;width:185px;max-width:100%;font-size:13px}
.depth-facts strong,.depth-refresh{color:#3852bc;font-weight:600}
.depth-facts{column-gap:9px}
.depth-refresh{padding:3px;border:0;background:transparent;border-radius:5px;display:inline-flex;align-items:center;cursor:pointer;font-size:15px}
.depth-refresh:hover,.depth-refresh:focus-visible{background:#ecf1ff}
.depth-profile details{min-width:0;margin:0}
.depth-profile summary{width:fit-content;color:var(--muted,#53617a);cursor:pointer}
.path{margin-top:5px;color:#31486f;font-family:var(--mono,monospace)}
.depth-profile p{margin:4px 0 0}
.depth-profile .failed{color:#b42318}
.inactive{color:#855014}
.compact .depth-line .select{flex:1 1 152px}
.compact .depth-facts{flex-basis:100%;order:2}
</style>
