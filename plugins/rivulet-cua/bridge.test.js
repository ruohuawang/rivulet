import test from 'node:test'
import assert from 'node:assert/strict'
import { EventEmitter } from 'node:events'
import { apply, resolveExecutable, userMessage } from './index.js'

test('messages have the DSH user message shape', () => {
  const message = userMessage('hello')
  assert.equal(message.role, 'user')
  assert.deepEqual(message.source, { kind: 'user' })
  assert.deepEqual(message.content, [{ type: 'text', text: 'hello' }])
  assert.notEqual(message.id, userMessage('hello').id)
})

test('only starts the orb and routes input and tools to DSH', async () => {
  const old = process.env.RIVULET_EXE
  process.env.RIVULET_EXE = process.execPath
  const sent = [], launches = [], calls = []
  const agent = { id: 'session-one', session: { header: { origin: 'user', cwd: 'C:/work' } },
    followup: message => sent.push(message) }
  const other = { id: 'session-two', session: { header: { origin: 'user' } }, followup: () => assert.fail() }
  const sub = { id: 'sub', session: { header: { origin: 'subagent' } } }
  let tool, command, cleanup, env, section
  const ctx = {
    agents: { list: () => [agent, other, sub] },
    tools: { register: t => { tool = t } },
    commands: { register: c => { command = c } },
    systemPrompt: { getSectionOrder: () => 1, section: s => { section = s } },
    attachments: { saveImage: async () => ({ attachmentId: 'image' }) },
    effect: fn => { cleanup = fn() },
  }
  try {
    apply(ctx, {
      runFile: async () => ({ stdout: '1.0.1' }),
      spawn: (_exe, args, options) => {
        launches.push(args); env = options.env
        const child = new EventEmitter()
        child.exitCode = null
        child.kill = () => { child.exitCode = 0 }
        return child
      },
      callTool: async (_exe, request) => {
        calls.push(request)
        return { image: 'AAAA', frame: { width: 100, height: 50, phys_width: 200, phys_height: 100 } }
      },
    })
    const result = await command.handler({ rawInput: '打开浏览器', agent })
    assert.equal(result.kind, 'success')
    assert.deepEqual(launches, [['--dsh-orb']])
    assert.equal(sent[0].content[0].text, '/cua 打开浏览器')
    assert.match(section.text, /rivulet_cua/)
    const headers = { authorization: 'Bearer ' + env.RIVULET_DSH_ORB_TOKEN, 'content-type': 'application/json' }
    const url = env.RIVULET_DSH_ORB_URL
    assert.equal((await fetch(url + '/orb/sessions')).status, 403)
    const sessions = await (await fetch(url + '/orb/sessions', { headers })).json()
    assert.equal(sessions.sessions.length, 2)
    assert.equal(sessions.selected, agent.id)
    assert.equal((await fetch(url + '/orb/send', { method: 'POST', headers,
      body: JSON.stringify({ session: agent.id, text: '继续' }) })).status, 200)
    assert.equal(sent[1].content[0].text, '继续')
    const execution = { agent, signal: new AbortController().signal }
    const frame = await tool.execute({ action: 'screenshot' }, execution)
    await assert.rejects(tool.execute({ action: 'click', x: 2, y: 3, frame_id: 'bad' }, execution), /screenshot/)
    const next = await tool.execute({ action: 'click', x: 2, y: 3, frame_id: frame.frame_id }, execution)
    assert.notEqual(next.frame_id, frame.frame_id)
    assert.equal(calls[1].frame.width, 100)
    assert.equal(tool.output.render({}, next)[1].type, 'image')
    await assert.rejects(tool.execute({ action: 'click', frame_id: frame.frame_id }, execution), /screenshot/)
  } finally {
    if (cleanup) await cleanup()
    if (old === undefined) delete process.env.RIVULET_EXE
    else process.env.RIVULET_EXE = old
  }
})

test('executable path honors environment override', () => {
  const old = process.env.RIVULET_EXE
  try {
    process.env.RIVULET_EXE = 'C:/test/Rivulet.exe'
    assert.equal(resolveExecutable('C:/root'), 'C:/test/Rivulet.exe')
  } finally {
    if (old === undefined) delete process.env.RIVULET_EXE
    else process.env.RIVULET_EXE = old
  }
})
