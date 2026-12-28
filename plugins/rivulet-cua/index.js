import { createServer } from 'node:http'
import { randomBytes, timingSafeEqual } from 'node:crypto'
import { execFile, spawn } from 'node:child_process'
import { isAbsolute, join } from 'node:path'
import { existsSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { promisify } from 'node:util'

export const name = 'rivulet-cua'
export const inject = ['commands', 'llm', 'attachments', 'agents']
const runFile = promisify(execFile)

export function resolveExecutable(root) {
  if (process.env.RIVULET_EXE) return process.env.RIVULET_EXE
  try {
    const config = JSON.parse(readFileSync(join(root, 'dsh-bridge.json'), 'utf8'))
    if (typeof config.executable === 'string' && isAbsolute(config.executable)) return config.executable
  } catch {}
  return join(root, 'app', 'Rivulet.exe')
}

function secureEqual(a, b) {
  const x = Buffer.from(a || ''), y = Buffer.from(b || '')
  return x.length === y.length && timingSafeEqual(x, y)
}

async function readBody(req) {
  let size = 0
  const parts = []
  for await (const part of req) {
    size += part.length
    if (size > 48 * 1024 * 1024) throw new Error('Request too large')
    parts.push(part)
  }
  return JSON.parse(Buffer.concat(parts).toString('utf8'))
}

// The DSH adapter receives screenshots through its attachment service.
export async function toHarnessRequest(body, attachments) {
  const system = [], blocks = []
  for (const message of body.messages || []) {
    const parts = typeof message.content === 'string'
      ? [{ type: 'text', text: message.content }] : (message.content || [])
    if (message.role === 'system' || message.role === 'developer') {
      system.push(parts.filter(p => p.type === 'text').map(p => p.text).join('\n'))
      continue
    }
    for (const part of parts) {
      if (part.type === 'text') {
        blocks.push({ type: 'text', text: '[' + message.role + '] ' + part.text })
      } else if (part.type === 'image_url') {
        const match = /^data:(image\/(?:png|jpeg|webp|gif));base64,([A-Za-z0-9+/=\r\n]+)$/.exec(part.image_url?.url || '')
        if (!match) throw new Error('Only inline raster images are supported')
        const attachment = await attachments.saveImage({ mediaType: match[1], data: Buffer.from(match[2], 'base64') })
        blocks.push({ type: 'image', attachment })
      } else throw new Error('Unsupported message content')
    }
  }
  return { system: system.join('\n\n'), messages: [{ role: 'user', content: blocks }] }
}

export function apply(ctx) {
  const token = randomBytes(32).toString('hex')
  const root = join(process.env.LOCALAPPDATA || join(homedir(), 'AppData', 'Local'), 'Rivulet')
  const exe = resolveExecutable(root)
  let selected, desktop, env, ready, prepared = false, closed = false
  const server = createServer(async (req, res) => {
    const fail = (status, message) => {
      if (res.headersSent) { res.end(); return }
      res.writeHead(status, { 'content-type': 'application/json' })
      res.end(JSON.stringify({ error: { message } }))
    }
    if (!secureEqual(req.headers.authorization, 'Bearer ' + token)) return fail(403, 'Forbidden')
    if (req.method === 'GET' && req.url === '/v1/capabilities') {
      try {
        const selection = selected?.model.current() || ctx.agents.list().at(-1)?.model.current()
        const info = selection && await ctx.llm.resolveModelInfo(selection.provider, selection.model)
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ context_window: info?.context?.contextWindow || null }))
      } catch { fail(503, 'Model metadata unavailable') }
      return
    }
    if (req.method !== 'POST' || req.url !== '/v1/chat/completions') return fail(404, 'Not found')
    const abort = new AbortController()
    res.on('close', () => { if (!res.writableEnded) abort.abort() })
    try {
      const selection = selected?.model.current() || ctx.agents.list().at(-1)?.model.current()
      if (!selection) return fail(503, 'Select a model in a DSH conversation first')
      const body = await readBody(req)
      const request = await toHarnessRequest(body, ctx.attachments)
      const stream = ctx.llm.stream({ ...selection, ...request, maxTokens: body.max_tokens, signal: abort.signal })
      const streaming = body.stream === true
      if (streaming) res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' })
      let content = '', usage, reason = 'stop'
      const send = obj => res.write('data: ' + JSON.stringify(obj) + '\n\n')
      for await (const chunk of stream) {
        if (chunk.type === 'text-delta') {
          content += chunk.text
          if (streaming) send({ choices: [{ index: 0, delta: { content: chunk.text }, finish_reason: null }] })
        } else if (chunk.type === 'usage') {
          const u = chunk.usage
          const prompt = u.inputTokens + (u.cacheReadTokens || 0) + (u.cacheWriteTokens || 0)
          usage = { prompt_tokens: prompt, completion_tokens: u.outputTokens,
            total_tokens: u.totalTokens ?? prompt + u.outputTokens,
            ...(u.cacheReadTokens === undefined ? {} : { prompt_tokens_details: { cached_tokens: u.cacheReadTokens } }) }
        } else if (chunk.type === 'finish') {
          if (chunk.reason.kind === 'error' || chunk.reason.kind === 'aborted') throw new Error('DSH model call failed')
          if (chunk.reason.kind === 'max-tokens') reason = 'length'
        }
      }
      if (streaming) {
        send({ choices: [{ index: 0, delta: {}, finish_reason: reason }], ...(usage ? { usage } : {}) })
        res.end('data: [DONE]\n\n')
      } else {
        res.writeHead(200, { 'content-type': 'application/json' })
        res.end(JSON.stringify({ choices: [{ message: { role: 'assistant', content }, finish_reason: reason }], usage }))
      }
    } catch { fail(502, 'DSH model bridge failed') }
  })
  ready = new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', async () => {
      const port = server.address().port
      const workspace = process.env.RIVULET_WORKSPACE || join(homedir(), 'rivulet-workspace')
      env = { ...process.env, RIVULET_BASE_URL: 'http://127.0.0.1:' + port + '/v1',
        RIVULET_API_KEY: token, RIVULET_MODEL: 'dsh-shared',
        RIVULET_DSH_CAPABILITIES: 'http://127.0.0.1:' + port + '/v1/capabilities',
        RIVULET_WORKSPACE: workspace }
      if (closed || !existsSync(exe)) { resolve(); return }
      try {
        const { stdout } = await runFile(exe, ['--version'], { windowsHide: true, timeout: 15000 })
        if (stdout.trim() !== '1.0.0') throw new Error('Rivulet CUA requires Rivulet 1.0.0')
      } catch (error) { reject(error); return }
      if (closed) { resolve(); return }
      // The desktop executor is exclusive across workspaces. Reuse the
      // normal workspace and restart only an idle daemon with this bridge.
      const prepare = spawn(exe, ['--dsh-prepare'], { env, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] })
      let output = ''
      prepare.stdout.on('data', b => { output += b.toString('utf8') })
      prepare.stderr.resume()
      prepare.on('error', reject)
      prepare.on('close', code => {
        if (code !== 0) {
          let message = 'Could not prepare the Rivulet desktop'
          try { message = JSON.parse(output.trim()).error || message } catch {}
          reject(new Error(message)); return
        }
        prepared = true
        if (!closed) {
          desktop = spawn(exe, ['desktop', '--daemon-workspace', workspace], { env, windowsHide: true, stdio: 'ignore' })
          desktop.on('error', () => {})
        }
        resolve()
      })
    })
  })
  // Prevent an unhandled rejection if the listener cannot start before a command.
  ready.catch(error => console.warn('[rivulet-cua] ' + error.message))
  function submit(goal, signal) {
    return new Promise((resolve, reject) => {
      if (signal.aborted) { reject(new Error('Request cancelled')); return }
      const child = spawn(exe, ['--dsh-submit'], { env, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] })
      let out = ''
      const cancel = () => child.kill()
      signal.addEventListener('abort', cancel, { once: true })
      child.stdout.on('data', b => { out += b.toString('utf8') })
      child.stderr.resume()
      child.on('error', reject)
      child.on('close', code => {
        signal.removeEventListener('abort', cancel)
        try {
          const result = JSON.parse(out.trim())
          if (code !== 0 || !result.task_id) throw new Error(result.error || 'Rivulet submit failed')
          resolve(result.task_id)
        } catch (e) { reject(e) }
      })
      child.stdin.end(goal, 'utf8')
    })
  }
  ctx.commands.register({
    name: 'cua', description: 'Run a task with Rivulet Desktop Assistant',
    input: { hint: 'Describe the desktop task' },
    async handler(invocation) {
      const goal = invocation.rawInput.trim()
      if (!goal) return { kind: 'error', text: 'Usage: /cua <task>' }
      try {
        selected = invocation.agent
        await ready
        if (closed || !existsSync(exe)) throw new Error('Set RIVULET_EXE to the installed Rivulet.exe path')
        if (!desktop || desktop.exitCode !== null) {
          desktop = spawn(exe, ['desktop', '--daemon-workspace', env.RIVULET_WORKSPACE],
            { env, windowsHide: true, stdio: 'ignore' })
          desktop.on('error', () => {})
        }
        const task = await submit(goal, invocation.signal)
        return { kind: 'success', text: 'Rivulet task submitted: ' + task + '. View progress in Desktop Assistant.' }
      } catch (e) { return { kind: 'error', text: String(e.message || e) } }
    },
  })
  ctx.effect(() => async () => {
    closed = true
    await ready.catch(() => {})
    if (prepared && env && existsSync(exe)) {
      await new Promise(resolve => {
        const stop = spawn(exe, ['--dsh-stop'], { env, windowsHide: true, stdio: 'ignore' })
        const timer = setTimeout(() => { stop.kill(); resolve() }, 15000)
        stop.on('error', () => { clearTimeout(timer); resolve() })
        stop.on('close', () => { clearTimeout(timer); resolve() })
      })
    }
    if (desktop && desktop.exitCode === null) desktop.kill()
    server.close()
    server.closeAllConnections()
  }, 'rivulet-cua bridge')
}
