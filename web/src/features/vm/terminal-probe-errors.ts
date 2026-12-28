import { isReceipt } from './terminal-receipt'

const stageNames = {
  key: '读取槽位 Key',
  runtime: '校验临时 Key',
  message: '发送消息',
} as const
type Stage = keyof typeof stageNames

// Never render a gateway message, error type, free-form code or request body.
// A code is meaningful only with the corresponding HTTP status.
const guidance = {
  terminal_dispatch_paused: [
    403,
    '槽位已暂停接单。请由管理员在槽位列表恢复接单后再试，终端无需重启。',
  ],
  terminal_proxy_unavailable: [
    503,
    '出口代理暂不可用。请检查槽位的代理绑定并点击「同步出口」。',
  ],
  terminal_no_slot: [503, '当前 Key 未绑定运行中的槽位，请核对绑定。'],
  terminal_offline: [503, '终端服务未连接，请检查控制器状态。'],
  auth_store_unavailable: [503, '密钥验证服务暂不可用，请稍后再试。'],
  terminal_scope_forbidden: [
    403,
    '此 Key 无权访问该槽位接口，请使用绑定本槽的 Key。',
  ],
  local_terminal_only: [403, '请从已配置的同源面板访问。'],
  api_key_expired: [403, 'Key 已过期，请由密钥持有人检查有效期。'],
  api_key_disabled: [403, 'Key 已停用，请由密钥持有人检查启用状态。'],
  model_not_allowed: [403, 'Key 不允许使用当前模型，请检查模型权限。'],
  authentication_error: [401, '身份验证失败，请检查本槽 Key 和账号授权。'],
  invalid_api_key: [401, 'Key 无效，请检查是否使用了本槽的完整 Key。'],
  concurrency_limit_exceeded: [429, 'Key 并发已满，请等待当前请求结束。'],
  user_concurrency_limit: [429, '用户并发已满，请等待其他请求结束。'],
  terminal_queue_full: [429, '槽位队列已满，请等待队列空闲。'],
  terminal_queue_timeout: [429, '槽位排队超时，请检查并发占用。'],
  api_key_quota_exhausted: [429, 'Key 请求次数已用完，请核对密钥额度。'],
  quota_exhausted: [429, 'Key 额度已用完，请核对密钥额度。'],
  rate_limit_exceeded: [429, '已达到当前时间窗口的限制，请等待额度重置。'],
  invalid_terminal_request: [400, '请求参数无效，请检查模型、消息和附件。'],
  invalid_request_error: [400, '请求未通过校验，请检查模型、消息长度和附件。'],
} as const
type Code = keyof typeof guidance

export function probeReceipt(value: unknown) {
  return typeof value === 'string' && value.length === 36 && isReceipt(value)
    ? value
    : undefined
}

function knownCode(code: unknown): code is Code {
  return (
    typeof code === 'string' &&
    Object.prototype.hasOwnProperty.call(guidance, code)
  )
}

function explain(stage: Stage, status: number) {
  if (stage === 'key') {
    if (status === 404)
      return '当前面板账号无法读取本槽 Key，可能由其他用户持有。可临时输入本槽 Key，归属不变。'
    if (status === 401 || status === 403)
      return '请检查面板登录状态和读取密钥的权限。'
    return '无法读取本槽 Key，请检查槽位状态和面板连接。'
  }
  if (stage === 'message' && status === 403)
    return '请求被拒绝，请检查本槽 Key 的权限、有效期以及槽位是否暂停接单。'
  if (status === 401 || status === 403)
    return '未通过授权，请检查本槽 Key、有效期和访问权限。'
  if (status === 429) return '请求受限，请核对并发、队列和剩余额度。'
  if (stage === 'runtime')
    return '无法确认本槽运行状态，请检查 Key 和接口连接。'
  if (status === 400 || status === 415 || status === 422)
    return '请求未通过校验，请检查模型、消息长度和附件。'
  if (status === 413) return '请求过大，请缩小附件。草稿已保留。'
  if (status === 404) return '未找到接口或模型，请检查槽位和模型配置。'
  if (status === 409 || status === 410)
    return '会话冲突或已过期，请检查是否仍有请求或工具待完成，必要时新建对话。'
  if (status === 408 || status === 504) return '等待响应超时。'
  if (status >= 500) return '网关或槽位服务异常，请检查服务状态。'
  return '无法确认请求结果，请检查网络连接。'
}

export class ProbeFailure extends Error {
  readonly code?: Code
  readonly receipt?: string
  readonly uncertain: boolean
  constructor(
    readonly stage: Stage,
    readonly status = 0,
    code?: unknown,
    receipt?: unknown,
    reason?: 'mismatch' | 'not_ready' | 'invalid_reply'
  ) {
    const trusted =
      stage !== 'key' && knownCode(code) && guidance[code][0] === status
        ? code
        : undefined
    const message =
      reason === 'mismatch'
        ? '临时 Key 与当前槽位不匹配，请使用本槽 Key。'
        : reason === 'not_ready'
          ? '槽位尚未就绪，请在槽位运行后再试。'
          : reason === 'invalid_reply'
            ? '无法确认会话或响应格式。'
            : trusted
              ? guidance[trusted][1]
              : explain(stage, status)
    super(stageNames[stage] + ' · ' + message)
    this.code = trusted
    this.receipt = probeReceipt(receipt)
    this.uncertain =
      stage === 'message' &&
      !trusted &&
      (status < 400 || status === 408 || status >= 500)
  }
}

// A guest may reject a turn after sending HTTP 200. These are SSE failure
// codes, not HTTP statuses. A partial stream always requires reconciliation.
export class ProbeFrameFailure extends Error {
  readonly code?: string
  constructor(payload: unknown) {
    const value = (payload as { code?: unknown } | null)?.code
    const code =
      knownCode(value) ||
      (typeof value === 'string' &&
        /^(?:400|401|403|404|408|409|410|413|415|422|429|500|502|503|504)$/.test(
          value
        ))
        ? value
        : undefined
    const hint = knownCode(code)
      ? guidance[code][1]
      : code
        ? explain('message', Number(code))
        : '模型未正常完成。'
    super('流式响应 · ' + hint)
    this.code = code
  }
}

// These routes return small JSON objects. Never buffer an arbitrary HTML
// error page or an unexpected SSE stream to extract a diagnostic code.
export async function probeJSON(
  response: Response
): Promise<Record<string, unknown> | undefined> {
  const reader = response.body?.getReader()
  if (!reader) return
  try {
    if (
      !/^application\/(?:[\w.-]+\+)?json(?:\s*;|$)/i.test(
        response.headers.get('Content-Type') ?? ''
      )
    )
      return
    let size = 0
    let text = ''
    const decoder = new TextDecoder('utf-8', { fatal: true })
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      size += value.byteLength
      if (size > 32_768) return
      text += decoder.decode(value, { stream: true })
    }
    const data: unknown = JSON.parse(text + decoder.decode())
    return data && typeof data === 'object' && !Array.isArray(data)
      ? (data as Record<string, unknown>)
      : undefined
  } catch {
    return
  } finally {
    void reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}

export async function probeRejection(
  stage: 'runtime' | 'message',
  response: Response
) {
  const data = await probeJSON(response)
  const error = data?.error as { code?: unknown; type?: unknown } | undefined
  return new ProbeFailure(
    stage,
    response.status,
    error?.code ?? error?.type,
    response.headers.get('X-Request-ID')
  )
}
