import assert from 'node:assert/strict'
import test from 'node:test'
import { sessionWindow, timeRemaining, sessionChange } from '../frontend/src/cloudTime.js'
import { quotePoints } from '../frontend/src/cloudDisplay.js'

const start = new Date(2026, 0, 2, 11, 40, 0).getTime() / 1000
const run = { active: true, id: 'one', phase: 'starting', started_at: start, minutes: 30 }
const at = (elapsed, boot = run) => timeRemaining(sessionWindow(boot), (start + elapsed) * 1000)

test('remaining points use the current official quote only and distinguish zero and a shortfall',()=>{
  assert.deepEqual(quotePoints(100,null),{available:100,cost:null,remaining:null})
  assert.deepEqual(quotePoints(100,{cost:35,budget:40}),{available:100,cost:35,remaining:65})
  assert.equal(quotePoints(35,{cost:35}).remaining,0)
  assert.equal(quotePoints(35,{cost:0}).remaining,35)
  assert.equal(quotePoints(20,{cost:35}).remaining,-15)
  assert.equal(quotePoints(100,{cost:35,blocked:true}).remaining,null)
  assert.equal(quotePoints(100,{cost:35,advisory_only:true}).remaining,65)
  for(const n of [null,undefined,true,'35',-1,1.2,Infinity,Number.MAX_SAFE_INTEGER+1]){
    assert.equal(quotePoints(100,{cost:n}).remaining,null)
    assert.equal(quotePoints(n,{cost:35}).remaining,null)
  }
})

test('a quoted duration, idle connection and a confirmed stop never start a timer', () => {
  assert.equal(sessionWindow(), null)
  assert.equal(sessionWindow({ minutes: 15, phase: 'idle' }), null)
  assert.equal(sessionWindow({ ...run, active: false, phase: 'stopped' }, { active: true }), null)
  assert.equal(sessionWindow({ ...run, active: false }), null)
})

test('time is anchored to the launch, including startup, model loading and tab suspension', () => {
  assert.equal(at(0).text, '00:30:00')
  assert.equal(at(.75).text, '00:30:00')
  assert.equal(at(1).text, '00:29:59')
  const ready = { ...run, phase: 'ready', lab_ready: true }
  assert.equal(at(900,ready).percent, 50)
  assert.equal(at(901,ready).text, '00:14:59')
  assert.equal(at(901,ready).end, '12:10:00')
  assert.equal(at(901,{ ...ready, started_at: start + 900, minutes: 15 }).text, '00:14:59')
  assert.equal(at(0,{ ...run, minutes: 240 }).text, '04:00:00')
})

test('warnings are exact, and expiry never implies a verified stop', () => {
  assert.equal(at(1499).level, 'normal')
  assert.equal(at(1500).level, 'warning')
  assert.equal(at(1739).level, 'warning')
  assert.equal(at(1740).level, 'urgent')
  assert.equal(at(1799.5).text, '00:00:01')
  for (const secs of [1800,1801,45000]) {
    const result=at(secs)
    assert.equal(result.level, 'expired')
    assert.equal(result.text, '00:00:00')
    assert.equal(result.percent, 0)
    assert.match(result.note,/核对/)
  }
})

test('unknown timing is not guessed from a different session or editable minutes', () => {
  const unknown={ active:true, id:'one', phase:'ready' }
  const info={ active:true, session_id:'one', boot_started_at:start, boot_minutes:15 }
  assert.equal(timeRemaining(sessionWindow(unknown,info), start*1000).text,'00:15:00')
  assert.equal(timeRemaining(sessionWindow({lab_ready:true},info), start*1000).text,'00:15:00')
  assert.equal(timeRemaining(sessionWindow({lab_ready:true,minutes:45},info), start*1000).level,'unknown')
  assert.equal(timeRemaining(sessionWindow(unknown,{...info,session_id:'two'}), start*1000).level,'unknown')
  for(const minutes of [null,0,241,NaN,true,1.5,'30']) assert.equal(at(0,{...run,minutes}).level,'unknown')
  for(const started_at of [null,-1,0,Infinity,start*1000]) assert.equal(at(0,{...run,started_at}).level,'unknown')
  assert.equal(at(0,{lab_ready:true,phase:'ready'}).level,'unknown')
  assert.match(at(0,{...run,phase:'uncertain'}).note,/核对/)
})

test('an end time after midnight explicitly indicates the next day', () => {
  const late = new Date(2026,0,2,23,58,0).getTime()
  const period = sessionWindow({ ...run, started_at:late/1000, minutes:15 })
  assert.equal(timeRemaining(period,late).end, '明天 00:13:00')
  assert.equal(timeRemaining(period,late+120000).end, '00:13:00')
})

test('control availability, confirmed stop and replacement are separate observations', () => {
  const boot = { id: 'old', active: true, phase: 'ready', lab_ready: true }
  const current = { open: true, key: 'page', boot }
  const change = status => sessionChange('page', boot, {}, status)
  assert.equal(change(null), '')
  assert.equal(change({ open: true }), '')
  assert.equal(change({ open: false }), 'disconnect')
  assert.equal(change({ ...current, key: 'other' }), 'replace')
  assert.equal(change(current), '')
  assert.equal(change({ ...current, boot: { ...boot, id: 'next' } }), 'boot')
  assert.equal(change({ ...current, boot: { ...boot, lab_ready: false } }), 'phase')
  assert.equal(change({ ...current, boot: { ...boot, phase: 'stopped' } }), 'stop')
})

test('a new load invalidates a meter sample but an inference on the same model does not', () => {
  const boot = { id: 'abc', active: true, phase: 'ready', lab_ready: true }
  const running = { active: true, session_id: 'abc', repo: 'demo/tiny', ready: true, load_count: 2 }
  const change = fields => sessionChange('page', boot, running,
    { open: true, key: 'page', boot, infer_session: { ...running, ...fields } })
  assert.equal(change({ request_count: 3, updated_at: 10000 }), '')
  for (const diff of [{ active: false }, { load_count: 3 }, { repo: 'other/tiny' },
    { ready: false }, { session_id: 'def' }]) assert.equal(change(diff), 'model')
})
