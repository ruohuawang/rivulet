import test from 'node:test'
import assert from 'node:assert/strict'
import { toHarnessRequest } from './index.js'

test('preserves system, text and screenshot through attachment admission', async () => {
  const saved = []
  const attachments = { async saveImage(input) { saved.push(input); return { attachmentId: 'test' } } }
  const request = await toHarnessRequest({ messages: [
    { role: 'system', content: 'system' },
    { role: 'user', content: [{ type: 'text', text: 'goal' },
      { type: 'image_url', image_url: { url: 'data:image/png;base64,AAAA' } }] },
  ] }, attachments)
  assert.equal(request.system, 'system')
  assert.equal(request.messages[0].content[0].text, '[user] goal')
  assert.equal(request.messages[0].content[1].type, 'image')
  assert.equal(saved[0].mediaType, 'image/png')
})

test('rejects remote images', async () => {
  await assert.rejects(toHarnessRequest({ messages: [
    { role: 'user', content: [{ type: 'image_url', image_url: { url: 'https://example.com/a.png' } }] }
  ] }, {}))
})
import http from 'node:http'
import crypto from 'node:crypto'
import { syncBuiltinESMExports } from 'node:module'
import { apply } from './index.js'

test('bridge authenticates and streams the selected DSH model', async () => {
  const oldCreate = http.createServer, oldRandom = crypto.randomBytes
  const oldExe = process.env.RIVULET_EXE
  let server, cleanup, command, seen
  process.env.RIVULET_EXE = 'C:/missing-rivulet-test.exe'
  http.createServer = (...args) => (server = oldCreate(...args))
  crypto.randomBytes = n => Buffer.alloc(n, 1)
  syncBuiltinESMExports()
  const selection = { provider: 'test', model: 'vision' }
  const ctx = {
    commands: { register(value) { command = value } },
    effect(fn) { cleanup = fn() },
    agents: { list: () => [{ model: { current: () => selection } }] },
    attachments: { saveImage: async () => ({ attachmentId: 'image' }) },
    llm: {
      resolveModelInfo: async () => ({ context: { contextWindow: 64000 } }),
      async *stream(request) {
        seen = request
        yield { type: 'text-delta', text: 'done' }
        yield { type: 'usage', usage: { inputTokens: 10, outputTokens: 2, cacheReadTokens: 5 } }
        yield { type: 'finish', reason: { kind: 'stop' } }
      },
    },
  }
  try {
    apply(ctx)
    if (!server.listening) await new Promise(resolve => server.once('listening', resolve))
    const base = 'http://127.0.0.1:' + server.address().port
    assert.equal(command.name, 'cua')
    assert.equal((await fetch(base + '/v1/capabilities')).status, 403)
    const headers = { authorization: 'Bearer ' + '01'.repeat(32), 'content-type': 'application/json' }
    const metadata = await (await fetch(base + '/v1/capabilities', { headers })).json()
    assert.equal(metadata.context_window, 64000)
    const response = await fetch(base + '/v1/chat/completions', {
      method: 'POST', headers, body: JSON.stringify({ stream: true, messages: [
        { role: 'system', content: 'system' }, { role: 'user', content: 'task' },
      ] }),
    })
    const body = await response.text()
    assert.match(body, /done/)
    assert.match(body, /\[DONE\]/)
    assert.equal(seen.model, 'vision')
    assert.equal(seen.provider, 'test')
    assert.equal(seen.system, 'system')
  } finally {
    if (cleanup) await cleanup()
    http.createServer = oldCreate
    crypto.randomBytes = oldRandom
    if (oldExe === undefined) delete process.env.RIVULET_EXE
    else process.env.RIVULET_EXE = oldExe
    syncBuiltinESMExports()
  }
})
