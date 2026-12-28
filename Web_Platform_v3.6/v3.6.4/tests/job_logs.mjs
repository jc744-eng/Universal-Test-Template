import assert from 'node:assert/strict'
import test from 'node:test'
import { classifyLog } from '../frontend/src/utils/jobLogs.js'

test('failed stages are searchable, including Chinese compound words', () => {
  for (const row of ['  生成后测试 · 断言失败 · 退出码 1', '推理超时。', '解析错误：无效数据',
    '错误', '任务异常', '退出码 -9', 'exit code: 42', 'TypeError: wrong type', 'tests FAILED', 'Traceback (most recent call last)']) {
    assert.equal(classifyLog(row), 'error', row)
  }
})
test('non-failures, retry notices and zero counters stay distinct', () => {
  for (const row of ['任务已完成', '生成后测试 · 通过 · 退出码 0', '错误 0 · 失败 0 · 超时 0',
    '0 failed, 2 passed', 'no errors', '超时设置 900 秒', '超时上限 60 秒', '通过 4/4 · 无错误', 'test_failure.py']) {
    assert.equal(classifyLog(row), 'info', row)
  }
  for (const row of ['警告：无效缓存', '[WARN] 取消请求', 'skipped: missing tool', '跳过变异', '重试中', 'retry 1/2']) {
    assert.equal(classifyLog(row), 'warn', row)
  }
})
