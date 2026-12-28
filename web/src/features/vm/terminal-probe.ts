import { api, ApiError } from '@/lib/api'
import { linuxTerminals, panelPrefix } from '@/lib/deployment'
import {
  ProbeFailure,
  ProbeFrameFailure,
  probeJSON,
  probeReceipt,
  probeRejection,
} from './terminal-probe-errors'
import {
  maxProbeCharacters,
  ProbeInputError,
  serializeProbeFiles,
} from './terminal-probe-files'
import {
  isProbeProtocol,
  isProbeSessionId,
  probeBody,
  type ProbeProtocol,
} from './terminal-probe-protocol'
import { readProbeStream } from './terminal-probe-stream'
import {
  isTerminalPanel,
  terminalPath,
  type TerminalSlot,
} from './terminal-slots'
import type { TestChatResult } from './test-chat-types'

/** 流中断时仅带回已核验的响应头，便于查账，不显示上游错误正文。 */
export class ProbeStreamFailure extends Error {
  readonly session: string
  readonly receipt?: string

  constructor(
    session: string,
    receipt?: string,
    readonly diagnostic?: ProbeFrameFailure
  ) {
    super('流式响应中断，结果未确认。')
    this.session = session
    this.receipt = receipt
  }
}

const privateRequest = {
  cache: 'no-store',
  mode: 'same-origin',
  redirect: 'error',
} as const

async function confirmedKey(
  id: string,
  signal: AbortSignal,
  supplied?: string
) {
  if (supplied === undefined) {
    try {
      const value = await api<{ key: string }>(terminalPath(id) + '/key', {
        ...privateRequest,
        signal,
      })
      if (typeof value?.key === 'string' && value.key) return value.key
    } catch (error) {
      signal.throwIfAborted()
      throw new ProbeFailure(
        'key',
        error instanceof ApiError ? error.status : 0
      )
    }
    throw new ProbeFailure('key')
  }

  // A temporary key must identify this exact ready slot. No panel cookie,
  // prompt, attachment or conversation ID is sent during this check.
  if (!/^[\x21-\x7e]{1,512}$/.test(supplied))
    throw new ProbeInputError('临时 Key 格式无效，请重新输入完整的本槽 Key。')
  const response = await fetch(panelPrefix + '/v1/runtime', {
    ...privateRequest,
    method: 'GET',
    credentials: 'omit',
    referrerPolicy: 'no-referrer',
    headers: { 'x-api-key': supplied },
    signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
  }).catch(() => {
    signal.throwIfAborted()
    throw new ProbeFailure('runtime')
  })
  if (!response.ok) throw await probeRejection('runtime', response)
  const runtime = await probeJSON(response)
  signal.throwIfAborted()
  if (!runtime || typeof runtime.id !== 'string' || !runtime.id)
    throw new ProbeFailure('runtime', response.status)
  if (runtime.id !== id)
    throw new ProbeFailure(
      'runtime',
      response.status,
      undefined,
      undefined,
      'mismatch'
    )
  if (runtime.state !== 'ready')
    throw new ProbeFailure(
      'runtime',
      response.status,
      undefined,
      undefined,
      'not_ready'
    )
  return supplied
}

/** 仅由发送按钮调用。默认现取 Key，临时输入仅对本次同源请求有效。 */
export async function probeTerminal(
  vm: Pick<TerminalSlot, 'id' | 'model'> & {
    max_tokens?: number
    mode?: TerminalSlot['mode']
  },
  prompt: string,
  previous: string,
  signal: AbortSignal,
  update: (text: string, first: number) => void,
  protocol: ProbeProtocol = 'messages',
  files: readonly File[] = [],
  temporaryKey?: string
): Promise<{ session: string; result: TestChatResult; first: number | null }> {
  if (!isTerminalPanel())
    throw new ProbeInputError(
      linuxTerminals ? '请从同源 HTTPS 面板发起测试。' : '仅支持本机同源测试。'
    )
  const origin = location.origin
  if (!isProbeProtocol(protocol) || (previous && !isProbeSessionId(previous)))
    throw new ProbeInputError('接口协议或会话无效。')
  if (prompt.length > maxProbeCharacters)
    throw new ProbeInputError('测试消息过长，请精简内容。')
  if (files.length && (vm.mode === 'deepseek' || vm.model === 'deepseek-flash'))
    throw new ProbeInputError('此槽位仅支持文本测试。')
  const body = files.length
    ? await serializeProbeFiles(files, signal, (items) =>
        JSON.stringify(
          probeBody(protocol, vm.model, prompt, vm.max_tokens, items)
        )
      )
    : JSON.stringify(probeBody(protocol, vm.model, prompt, vm.max_tokens))
  signal.throwIfAborted()
  if (!isTerminalPanel() || location.origin !== origin)
    throw new ProbeInputError('面板连接已变更，请重新打开槽位。')
  const key = await confirmedKey(vm.id, signal, temporaryKey)
  signal.throwIfAborted()
  if (!isTerminalPanel() || location.origin !== origin)
    throw new ProbeInputError('面板连接已变更，请重新打开槽位。')
  const start = performance.now()
  const elapsed = () => Math.round(performance.now() - start)
  const response = await fetch(panelPrefix + '/v1/' + protocol, {
    ...privateRequest,
    signal,
    method: 'POST',
    credentials: 'omit',
    referrerPolicy: temporaryKey === undefined ? 'same-origin' : 'no-referrer',
    headers: {
      'Content-Type': 'application/json',
      ...(protocol === 'messages'
        ? { 'anthropic-version': '2023-06-01', 'x-api-key': key }
        : { Authorization: 'Bearer ' + key }),
      ...(previous ? { 'X-Session-ID': previous } : {}),
    },
    body,
  }).catch(() => {
    signal.throwIfAborted()
    throw new ProbeFailure('message')
  })
  if (!response.ok) throw await probeRejection('message', response)
  const session = response.headers.get('X-Session-ID')
  const receipt = response.headers.get('X-Request-ID')
  if (
    !response.body ||
    !isProbeSessionId(session) ||
    (previous && session !== previous) ||
    !response.headers.get('Content-Type')?.startsWith('text/event-stream')
  ) {
    await response.body?.cancel().catch(() => {})
    throw new ProbeFailure(
      'message',
      response.status,
      undefined,
      receipt,
      'invalid_reply'
    )
  }
  const requestId = probeReceipt(receipt)
  const { first, ...answer } = await readProbeStream(
    protocol,
    response.body,
    elapsed,
    update
  ).catch((error) => {
    throw new ProbeStreamFailure(
      session,
      requestId,
      error instanceof ProbeFrameFailure ? error : undefined
    )
  })
  return {
    session,
    first,
    result: {
      ok: true,
      log: [],
      request_id: requestId,
      model: vm.model,
      duration_ms: elapsed(),
      status: response.status,
      ...answer,
    },
  }
}
