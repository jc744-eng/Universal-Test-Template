// Synthetic, explicitly selected teaching example. No account, tariff or billing data.
export function exampleUsage() {
  return {
    observed_at: new Date().toISOString(), total_minutes: 146, total_sessions: 8,
    sessions: [
      { resource:'示例工作区', accelerator_type:'GPU', start:'2026-01-12 14:10', status:'running' },
      { resource:'示例笔记本', accelerator:'示例加速器 A', start:'2026-01-12 10:30:00', end:'2026-01-12 10:30:36', minutes:0, status:'completed' },
      { resource:'示例工作区', accelerator_type:'CPU', start:'2026-01-11 09:20', end:'2026-01-11 10:05', minutes:45, status:'completed' }
    ]
  }
}
