<template>
  <details v-if="quality?.total" class="findings" data-testid="test-findings" :open="open">
    <summary>{{ title }} · {{ quality.total }} 条检查提示</summary>
    <p class="small muted">
      下面是阅读测试代码时发现的线索，不影响分数。Python 可以定位到用例，其他语言只检查部分常见写法。
    </p>
    <ul>
      <li v-for="(item, index) in quality.findings" :key="index">
        <code v-if="item.file">{{ item.file }}{{ item.line ? ' 第 ' + item.line + ' 行' : '' }} {{ item.test || '' }}</code>
        {{ findingMessage(item) }}
      </li>
    </ul>
    <p v-if="quality.total > quality.findings?.length" class="small muted">这里只显示前 {{ quality.findings.length }} 处。</p>
  </details>
</template>

<script setup>
function findingMessage(item) {
  if (item.code === 'relaxed') return '原来只接受一个答案，现在可能有多个答案都能通过。请按需求确认哪些答案应该判错。'
  if (item.code === 'changed') return '这条测试改过了。请确认它仍然检查原来的场景。'
  if (item.code === 'duplicate') return '几条测试的代码相同。请确认它们是否真的测了不同的情况。'
  if (item.code === 'constant') return '这条检查写的是固定值，程序返回错了也可能通过。'
  if (item.code === 'self_compare') return '这条测试在拿结果和它自己比较。请换成独立的预期结果。'
  return item.message
}
defineProps({ quality: Object, title: { type: String, default: '这次运行的测试' }, open: Boolean })
</script>

<style scoped>
.findings { margin: 8px 0; font-size: 13px; overflow-wrap: anywhere; line-height: 1.65; }
.findings summary { color: #92400e; font-weight: 600; cursor: pointer; }
.findings p { margin: 5px 0; }
.findings ul { padding: 0 0 0 18px; margin: 6px 0; }
.findings li + li { margin-top: 5px; }
.findings code { font-size: 12px; white-space: normal; margin-right: 4px; }
</style>
