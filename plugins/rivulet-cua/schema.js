// Shared CUA v1.1.1 protocol constants and runtime validation (mirrors
// rivulet/integrations/cua_schema.py). The local driver remains authoritative.

export const PROTOCOL_VERSION = 1
export const SCHEMA_VERSION = '1.2.0'
export const CORE_VERSION = '1.5.4'
export const CAPABILITIES = ['dom', 'uia', 'region', 'full', 'unsupported']
export const OBSERVATION_MODES = ['semantic', 'region', 'full']
export const REASON_CODES = [
  'OK', 'UNIQUE_STRUCTURED_TARGET', 'STRUCTURED_AMBIGUOUS_LOCAL_VISION',
  'LOCAL_VISION_INSUFFICIENT_FULL_VISION', 'FULL_VISION_ONLY_STRATEGY',
  'STRUCTURED_ONLY_STRATEGY', 'UIA_INCOMPLETE', 'CAPABILITY_UNAVAILABLE',
  'FOREGROUND_AUTHORIZATION_REQUIRED', 'CROSS_APP_REAUTH_REQUIRED',
  'ORIGIN_NOT_AUTHORIZED', 'BROWSER_CDP_UNAVAILABLE', 'STALE_OBSERVATION',
  'WINDOW_CHANGED', 'TOKEN_REQUIRED_FOR_VISUAL_ACTION', 'UNSUPPORTED_ROUTE',
  'RECOVERY_BOUND_EXCEEDED', 'UNKNOWN_REQUIRES_VERIFICATION', 'CANCELLED',
]
export const OBSERVATION_TTL_S = 15
export const MAX_TEXT_LENGTH = 10000
export const MAX_SCROLL_CLICKS = 20
export const DEFAULT_REQUEST_TIMEOUT_MS = 60000

export const LEGACY_ACTIONS = ['screenshot', 'click', 'right_click', 'double_click', 'move', 'drag', 'scroll', 'type', 'key']
export const INPUT_ACTIONS = [...LEGACY_ACTIONS.filter(a => a !== 'screenshot'), 'invoke', 'set_value', 'batch']
export const OBSERVATION_ACTIONS = ['observe', 'wait_for_change', 'verify', 'find_element']
export const ALL_ACTIONS = [...LEGACY_ACTIONS, 'invoke', 'set_value', 'batch', ...OBSERVATION_ACTIONS]
export const ACTION_STATUSES = ['NOT_EXECUTED', 'DISPATCHED', 'VERIFIED', 'UNKNOWN', 'FAILED']
export const ERROR_CODES = [
  'STALE_OBSERVATION', 'INVALID_PARAMETERS', 'UNSUPPORTED_ACTION',
  'LEASE_HELD', 'LEASE_PAUSED', 'BLOCKED_POLICY', 'CANCELLED',
  'TIMEOUT', 'VERIFICATION_FAILED', 'DISPATCH_FAILED', 'WORKER_ERROR',
  'ATTACHMENT_FAILED', 'SKILL_INVALID', 'RECORDING_ACTIVE',
  'FFMPEG_UNAVAILABLE', 'NO_DESKTOP', 'UNSUPPORTED_ROUTE',
  'FOREGROUND_AUTHORIZATION_REQUIRED', 'CROSS_APP_REAUTH_REQUIRED',
  'ORIGIN_NOT_AUTHORIZED', 'BROWSER_CDP_UNAVAILABLE', 'CAPABILITY_UNAVAILABLE',
  'TOKEN_REQUIRED_FOR_VISUAL_ACTION', 'UNKNOWN_REQUIRES_VERIFICATION',
  'RECOVERY_BOUND_EXCEEDED', 'VERSION_MISMATCH',
]

export class CuaError extends Error {
  constructor(code, message, details = {}, status = 'FAILED') {
    super(message)
    this.name = 'CuaError'
    this.code = ERROR_CODES.includes(code) ? code : 'WORKER_ERROR'
    this.status = ACTION_STATUSES.includes(status) ? status : 'FAILED'
    this.details = details
  }
}

export function decodeObservationToken(token) {
  if (typeof token !== 'string' || !token.startsWith('obs1.')) return null
  try {
    const base64 = token.slice(5).replace(/-/g, '+').replace(/_/g, '/')
    const pad = '='.repeat((4 - base64.length % 4) % 4)
    const raw = typeof Buffer !== 'undefined'
      ? Buffer.from(base64 + pad, 'base64').toString('utf8')
      : decodeURIComponent(escape(atob(base64 + pad)))
    const data = JSON.parse(raw)
    if (!data || data.v !== PROTOCOL_VERSION || typeof data.ts !== 'number' || typeof data.id !== 'string') return null
    return data
  } catch { return null }
}

function finite(value, name) {
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    throw new CuaError('INVALID_PARAMETERS', `${name} 必须为有限数字`)
  }
  return value
}

function coordinate(value, name, limit, space = 'frame') {
  const n = finite(value, name)
  if (space === 'norm1000') {
    if (n < 0 || n > 1000) throw new CuaError('INVALID_PARAMETERS', `${name} must be in 0..1000`)
    return n * Math.max(0, limit - 1) / 1000
  }
  if (space !== 'frame') throw new CuaError('INVALID_PARAMETERS', 'coord_space must be frame or norm1000')
  if (n < 0 || n >= limit) throw new CuaError('INVALID_PARAMETERS', `${name} 超出最近截图范围 (0..${limit - 1})`)
  return n
}

const KEY_CHORD = /^(?:(?:ctrl|alt|shift|win)\+)*(?:[a-z0-9]|enter|tab|esc|escape|space|backspace|del|delete|insert|home|end|pageup|pagedown|up|down|left|right|capslock|f(?:[1-9]|1[0-9]|2[0-4])|plus)$/
export const DEFAULT_BLOCKED_COMBOS = ['win+l', 'ctrl+alt+del', 'win+u']
const RESERVED_COMBO = 'ctrl+alt+shift+f12'

export function validateActionParams(action, args = {}, frame = null) {
  if (!ALL_ACTIONS.includes(action)) throw new CuaError('UNSUPPORTED_ACTION', `不支持的桌面动作: ${action}`)
  const params = { ...(args || {}) }
  if (action === 'wait_for_change') {
    const timeout_s = params.timeout_s === undefined ? 5 : finite(params.timeout_s, 'timeout_s')
    const threshold = params.threshold === undefined ? 0.01 : finite(params.threshold, 'threshold')
    if (timeout_s < 0.1 || timeout_s > 60) throw new CuaError('INVALID_PARAMETERS', 'timeout_s 必须在 0.1 到 60 秒之间')
    if (threshold < 0 || threshold > 1) throw new CuaError('INVALID_PARAMETERS', 'threshold 必须在 0 到 1 之间')
    return { action, args: { timeout_s, threshold, baseline_token: params.baseline_token } }
  }
  if (action === 'verify') {
    if (params.expectation !== undefined && (typeof params.expectation !== 'object' || params.expectation === null || Array.isArray(params.expectation))) {
      throw new CuaError('INVALID_PARAMETERS', 'expectation 必须是对象')
    }
    return { action, args: { expectation: params.expectation || {} } }
  }
  if (action === 'observe') {
    let mode = params.mode || 'semantic'
    if (!OBSERVATION_MODES.includes(mode)) throw new CuaError('INVALID_PARAMETERS', 'mode must be semantic, region or full')
    const wantsImage = Boolean(params.include_image || params.visual_localization || params.screenshot || mode !== 'semantic')
    if (mode === 'region' && !params.region) throw new CuaError('INVALID_PARAMETERS', 'region mode requires a region')
    if (mode === 'semantic' && wantsImage) mode = params.region ? 'region' : 'full'
    return { action, args: { region: params.region, mode, include_image: wantsImage,
      screenshot: Boolean(params.screenshot), visual_localization: Boolean(params.visual_localization) } }
  }
  if (action === 'find_element') return { action, args: { semantic_target: params.semantic_target } }
  if (action === 'screenshot') return { action, args: {} }
  if (action === 'batch') {
    if (!Array.isArray(params.steps) || !params.steps.length || params.steps.length > 5) {
      throw new CuaError('INVALID_PARAMETERS', 'A batch requires 1 to 5 steps')
    }
    return { action, args: { steps: params.steps } }
  }
  if (['invoke', 'set_value'].includes(action) ||
      (params.element_id && ['click', 'right_click', 'double_click', 'move', 'scroll'].includes(action))) {
    if (typeof params.element_id !== 'string' || !params.element_id) {
      throw new CuaError('INVALID_PARAMETERS', 'A current element_id is required')
    }
    if (action === 'set_value' && !['string', 'number', 'boolean'].includes(typeof params.value)) {
      throw new CuaError('INVALID_PARAMETERS', 'A scalar value is required')
    }
    return { action, args: { element_id: params.element_id } }
  }

  const width = Number(frame?.width || 0)
  const height = Number(frame?.height || 0)
  const physWidth = Number(frame?.phys_width || 0)
  const physHeight = Number(frame?.phys_height || 0)
  if (Math.min(width, height, physWidth, physHeight) <= 0) {
    throw new CuaError('STALE_OBSERVATION', '缺少有效的观察 token，请先观察桌面')
  }
  const out = {}
  if (['click', 'right_click', 'double_click', 'move', 'scroll'].includes(action)) {
    out.x = coordinate(params.x, 'x', width, params.coord_space)
    out.y = coordinate(params.y, 'y', height, params.coord_space)
  } else if (action === 'drag') {
    out.x1 = coordinate(params.x1, 'x1', width, params.coord_space)
    out.y1 = coordinate(params.y1, 'y1', height, params.coord_space)
    out.x2 = coordinate(params.x2, 'x2', width, params.coord_space)
    out.y2 = coordinate(params.y2, 'y2', height, params.coord_space)
  }
  let canonical = action
  if (action === 'right_click' || action === 'double_click') {
    out.button = action === 'right_click' ? 'right' : 'left'
    out.clicks = action === 'double_click' ? 2 : 1
    canonical = 'click'
  }
  if (action === 'scroll') {
    const clicks = params.clicks
    if (!Number.isInteger(clicks) || clicks === 0 || Math.abs(clicks) > MAX_SCROLL_CLICKS) {
      throw new CuaError('INVALID_PARAMETERS', `滚动量必须为 -${MAX_SCROLL_CLICKS} 到 ${MAX_SCROLL_CLICKS} 的非零整数`)
    }
    out.clicks = clicks
  }
  if (action === 'type' || action === 'key') {
    const field = action === 'type' ? 'text' : 'keys'
    const value = params[field]
    if (typeof value !== 'string' || !value || value.length > MAX_TEXT_LENGTH) {
      throw new CuaError('INVALID_PARAMETERS', `${field} 为空或超过 ${MAX_TEXT_LENGTH} 字符`)
    }
    if (action === 'type' && /[\u0000-\u0008\u000b-\u001f]/.test(value)) {
      throw new CuaError('INVALID_PARAMETERS', 'text 包含不允许的控制字符')
    }
    if (action === 'key') {
      const chord = value.trim().toLowerCase()
      if (!KEY_CHORD.test(chord)) {
        throw new CuaError('BLOCKED_POLICY', '按键组合无效', {}, 'NOT_EXECUTED')
      }
      if (chord === RESERVED_COMBO || DEFAULT_BLOCKED_COMBOS.includes(chord)) {
        throw new CuaError('BLOCKED_POLICY', '按键组合位于禁止列表或保留给用户', {}, 'NOT_EXECUTED')
      }
      out.keys = chord
    } else out.text = value
  }
  return { action: canonical, args: out }
}
