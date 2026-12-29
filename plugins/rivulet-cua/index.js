import { createServer } from 'node:http'
import { randomBytes, randomUUID, timingSafeEqual } from 'node:crypto'
import { spawn, execFile } from 'node:child_process'
import { isAbsolute, join } from 'node:path'
import { existsSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { promisify } from 'node:util'

export const name = 'rivulet-cua'
export const inject = ['commands', 'tools', 'attachments', 'agents', 'systemPrompt']
const runFile = promisify(execFile)

export function resolveExecutable(root) {
  if (process.env.RIVULET_EXE) return process.env.RIVULET_EXE
  try {
    const config = JSON.parse(readFileSync(join(root, 'dsh-bridge.json'), 'utf8'))
    if (typeof config.executable === 'string' && isAbsolute(config.executable)) return config.executable
  } catch {}
  return join(root, 'app', 'Rivulet.exe')
}

export function userMessage(text) {
  return { id: randomUUID(), role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text }] }
}

function equal(a, b) {
  const x = Buffer.from(a || ''), y = Buffer.from(b || '')
  return x.length === y.length && timingSafeEqual(x, y)
}

async function readBody(req) {
  let size = 0
  const parts = []
  for await (const part of req) {
    size += part.length
    if (size > 65536) throw new Error('Request too large')
    parts.push(part)
  }
  return JSON.parse(Buffer.concat(parts).toString('utf8'))
}

function callTool(exe, request, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(new Error('Cancelled')); return }
    const child = spawn(exe, ['--dsh-tool'], { windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] })
    let output = '', errors = ''
    const abort = () => child.kill()
    signal?.addEventListener('abort', abort, { once: true })
    const timer = setTimeout(abort, 60000)
    child.stdout.on('data', part => { output += part.toString('utf8'); if (output.length > 16000000) abort() })
    child.stderr.on('data', part => { errors = (errors + part.toString('utf8')).slice(-2000) })
    child.on('error', reject)
    child.on('close', code => {
      clearTimeout(timer)
      signal?.removeEventListener('abort', abort)
      try {
        const result = JSON.parse(output.trim())
        if (code !== 0 || result.error) throw new Error(result.error || 'Desktop tool failed')
        resolve(result)
      } catch (error) { reject(new Error(errors || error.message)) }
    })
    child.stdin.on('error', () => {})
    child.stdin.end(JSON.stringify(request), 'utf8')
  })
}

const parameters = {
  type: 'object', additionalProperties: false, required: ['action'],
  properties: {
    action: { type: 'string', enum: ['screenshot', 'click', 'right_click', 'double_click', 'move', 'drag', 'scroll', 'type', 'key'] },
    frame_id: { type: 'string', description: 'ID from the most recent screenshot result. Required for input actions.' },
    x: { type: 'number' }, y: { type: 'number' },
    x1: { type: 'number' }, y1: { type: 'number' }, x2: { type: 'number' }, y2: { type: 'number' },
    clicks: { type: 'integer', description: 'Scroll amount, -20 to 20.' },
    text: { type: 'string' }, keys: { type: 'string', description: 'Key or chord, such as enter or ctrl+l.' },
  },
}

export function apply(ctx, dependencies = {}) {
  const root = join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'Rivulet')
  const exe = resolveExecutable(root)
  const token = randomBytes(32).toString('hex')
  const frames = new Map()
  let selected, orb, closed = false, queue = Promise.resolve()
  const roots = () => ctx.agents.list().filter(a => a.session?.header?.origin !== 'subagent')
  const select = id => roots().find(a => a.id === id)
  const reply = (res, status, body) => {
    res.writeHead(status, { 'content-type': 'application/json' })
    res.end(JSON.stringify(body))
  }
  const server = createServer(async (req, res) => {
    if (!equal(req.headers.authorization, 'Bearer ' + token)) return reply(res, 403, { error: 'Forbidden' })
    try {
      if (req.method === 'GET' && req.url === '/orb/sessions') {
        const agents = roots()
        const current = agents.find(a => a.id === selected?.id) || (agents.length === 1 ? agents[0] : undefined)
        const titles = ctx.get?.('sessionTitle')
        return reply(res, 200, { selected: current?.id, sessions: agents.map(a => ({
          id: a.id, label: (titles?.get(a.session)?.title || a.session?.header?.cwd?.split(/[\\/]/).at(-1) || 'DSH')
            + ' · ' + a.id.slice(0, 8),
        })) })
      }
      if (req.method === 'POST' && req.url === '/orb/send') {
        const body = await readBody(req)
        const agent = select(body.session)
        if (!agent || typeof body.text !== 'string' || !body.text.trim()) return reply(res, 400, { error: '请选择有效对话并输入内容' })
        selected = agent
        agent.followup(userMessage(body.text))
        return reply(res, 200, { ok: true })
      }
      return reply(res, 404, { error: 'Not found' })
    } catch (error) { return reply(res, 400, { error: String(error.message || error) }) }
  })
  const ready = new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', async () => {
      if (closed || !existsSync(exe)) { resolve(); return }
      try {
        const { stdout } = await (dependencies.runFile || runFile)(exe, ['--version'], { windowsHide: true, timeout: 15000 })
        if (!/^1\.0\.\d+$/.test(stdout.trim()) || Number(stdout.trim().split('.')[2]) < 1) throw new Error('Rivulet CUA requires Rivulet 1.0.1 or newer in the 1.0 series')
        if (closed) { resolve(); return }
        const env = { ...process.env, RIVULET_DSH_ORB_URL: 'http://127.0.0.1:' + server.address().port,
          RIVULET_DSH_ORB_TOKEN: token }
        orb = (dependencies.spawn || spawn)(exe, ['--dsh-orb'], { env, windowsHide: true, stdio: 'ignore' })
        orb.on('error', error => console.warn('[rivulet-cua] ' + error.message))
        resolve()
      } catch (error) { reject(error) }
    })
  })
  ready.catch(error => console.warn('[rivulet-cua] ' + error.message))

  ctx.tools.register({
    name: 'rivulet_cua', host: 'independent',
    description: 'Observe or operate the Windows desktop visually. Start with screenshot. Each result includes a fresh screenshot and frame_id. Use the latest frame_id for one input action, then inspect the returned screenshot. Coordinates are pixels in that image.',
    parameters,
    output: { schema: {}, render(_args, value) {
      return [{ type: 'text', text: JSON.stringify({ frame_id: value.frame_id, width: value.width, height: value.height }) },
        { type: 'image', attachment: value.attachment }]
    } },
    async execute(args, execution) {
      await ready
      if (closed || !existsSync(exe)) throw new Error('Set RIVULET_EXE to Rivulet.exe')
      const agent = execution.agent
      if (!agent) throw new Error('A DSH conversation is required')
      selected = agent
      const operation = queue.then(async () => {
        execution.signal?.throwIfAborted()
        const frame = frames.get(agent.id)
        if (args.action !== 'screenshot' && (!frame || args.frame_id !== frame.id)) {
          throw new Error('Take a fresh screenshot before this action')
        }
        if (args.action !== 'screenshot') frames.clear()
        else frames.delete(agent.id)
        const result = await (dependencies.callTool || callTool)(exe, { ...args, frame: frame?.dimensions }, execution.signal)
        const attachment = await ctx.attachments.saveImage({ mediaType: 'image/jpeg', data: Buffer.from(result.image, 'base64') })
        const id = randomUUID()
        frames.set(agent.id, { id, dimensions: result.frame })
        return { frame_id: id, width: result.frame.width, height: result.frame.height, attachment }
      })
      queue = operation.catch(() => {})
      return operation
    },
  })
  ctx.systemPrompt.section({
    name: 'rivulet-cua:usage', order: ctx.systemPrompt.getSectionOrder('TOOL_COMPUTER_USE'),
    text: 'For a user request beginning with /cua, use rivulet_cua to inspect and operate the desktop. Take a screenshot first, use its frame_id for one action, and inspect each returned screenshot. You own planning and answer in this DSH conversation. Do not claim completion without verifying the visible result.',
  })
  ctx.commands.register({
    name: 'cua', description: 'Operate the desktop in this DSH conversation',
    input: { hint: 'Describe the desktop task' },
    async handler(invocation) {
      const goal = invocation.rawInput.trim()
      if (!goal) return { kind: 'error', text: 'Usage: /cua <task>' }
      try {
        await ready
        if (closed || !existsSync(exe)) throw new Error('Set RIVULET_EXE to Rivulet.exe')
        selected = invocation.agent
        selected.followup(userMessage('/cua ' + goal))
        return { kind: 'success', text: '已将任务交给当前 DSH 对话。' }
      } catch (error) { return { kind: 'error', text: String(error.message || error) } }
    },
  })
  ctx.effect(() => async () => {
    closed = true
    await ready.catch(() => {})
    if (orb && orb.exitCode === null) orb.kill()
    await queue
    server.close()
    server.closeAllConnections()
    frames.clear()
  }, 'rivulet-cua')
}
