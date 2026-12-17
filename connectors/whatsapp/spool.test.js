// The spool's rules, without WhatsApp or the core: node --test spool.test.js (Node 20, no packages needed)
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { Spool, isFinal } from './spool.js'

const quiet = { info() {}, warn() {}, error() {} }
const fail = (status) => Object.assign(new Error(`-> ${status}`), { status })

function spoolWith(answers, dir = fs.mkdtempSync(path.join(os.tmpdir(), 'spool-'))) {
  const sent = [], done = []
  const s = new Spool(dir, {
    send: async (entry, buf) => { sent.push([entry.filename, buf.toString()]); const a = answers.shift(); if (a instanceof Error) throw a; return a },
    done: (entry, res) => done.push([entry.filename, res]), log: quiet,
  })
  return { s, sent, done, dir }
}

test('a file the core takes is sent once and deleted', async () => {
  const { s, sent, done } = spoolWith([{ document_ids: [1] }])
  const name = s.add({ filename: 'a.jpg' }, Buffer.from('A'))
  await Promise.all([s.deliver(name), s.deliver(name), s.pump()]) // the first try and the pump at the same time
  assert.deepEqual(sent, [['a.jpg', 'A']])
  assert.deepEqual(done, [['a.jpg', { document_ids: [1] }]])
  assert.deepEqual(s.pending(), [])
})

test('the core down or failing: kept and tried again; a refusal is final', async () => {
  const { s, sent, done } = spoolWith([fail(undefined), fail(502), { document_ids: [2] }, fail(409), fail(401)])
  const a = s.add({ filename: 'a.pdf' }, Buffer.from('A'))
  await s.deliver(a) // not reached (API restarting)
  assert.equal(s.retry.get(a).attempts, 1)
  await s.pump() // not yet: waits 2 s
  assert.equal(sent.length, 1)
  s.retry.get(a).nextAt = 0
  await s.pump() // 502
  assert.equal(s.retry.get(a).attempts, 2)
  s.retry.get(a).nextAt = 0
  await s.pump()
  assert.deepEqual(done.map(d => d[0]), ['a.pdf'])
  const b = s.add({ filename: 'b.msi' }, Buffer.from('B'))
  await s.deliver(b) // 409: not registered, not supported
  assert.deepEqual(s.pending(), [])
  const c = s.add({ filename: 'c.jpg' }, Buffer.from('C'))
  await s.deliver(c) // 401: the token is being changed
  assert.deepEqual(s.pending(), [c])
})

test('what is left at a stop is sent after the next start', async () => {
  const first = spoolWith([fail(503)])
  const name = first.s.add({ filename: 'left.jpg' }, Buffer.from('L'))
  await first.s.deliver(name)
  fs.writeFileSync(path.join(first.dir, '1-x.bin'), 'no entry') // stopped while writing
  fs.writeFileSync(path.join(first.dir, '2-x.json.tmp'), '{')
  const next = spoolWith([{ document_ids: [3] }], first.dir)
  next.s.cleanup()
  assert.deepEqual(fs.readdirSync(first.dir).sort(), [`${name}.bin`, `${name}.json`])
  await next.s.pump()
  assert.deepEqual(next.sent, [['left.jpg', 'L']])
  assert.deepEqual(fs.readdirSync(first.dir), [])
})

test('which answers are final', () => {
  assert.ok(isFinal(409) && isFinal(400) && isFinal(413))
  assert.ok(!isFinal(undefined) && !isFinal(500) && !isFinal(503) && !isFinal(401) && !isFinal(429))
})
