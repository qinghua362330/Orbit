import { api } from '@/lib/api'
import { linuxTerminals, panelPrefix } from '@/lib/deployment'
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
import { isReceipt } from './terminal-receipt'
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

  constructor(session: string, receipt?: string) {
    super('流式响应中断，结果未确认。')
    this.session = session
    this.receipt = receipt
  }
}

/** 仅由发送按钮调用。每次现取 Key，直接访问用户会调用的同源接口，不经面板转发推理。 */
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
  files: readonly File[] = []
): Promise<{ session: string; result: TestChatResult; first: number | null }> {
  if (!isTerminalPanel())
    throw new Error(
      linuxTerminals ? '请从同源 HTTPS 面板发起测试。' : '仅支持本机同源测试。'
    )
  if (!isProbeProtocol(protocol) || (previous && !isProbeSessionId(previous)))
    throw new Error('接口协议或会话无效。')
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
  if (files.length && !isTerminalPanel())
    throw new ProbeInputError('面板连接已变更，请重新打开槽位。')
  const options = {
    cache: 'no-store',
    mode: 'same-origin',
    redirect: 'error',
    signal,
  } as const
  const { key } = await api<{ key: string }>(
    terminalPath(vm.id) + '/key',
    options
  )
  signal.throwIfAborted()
  if (!key || !isTerminalPanel()) throw new Error('无法获取本槽密钥。')
  const start = performance.now()
  const elapsed = () => Math.round(performance.now() - start)
  const response = await fetch(panelPrefix + '/v1/' + protocol, {
    ...options,
    method: 'POST',
    credentials: 'omit',
    referrerPolicy: 'same-origin',
    headers: {
      'Content-Type': 'application/json',
      ...(protocol === 'messages'
        ? { 'anthropic-version': '2023-06-01', 'x-api-key': key }
        : { Authorization: 'Bearer ' + key }),
      ...(previous ? { 'X-Session-ID': previous } : {}),
    },
    body,
  })
  const session = response.headers.get('X-Session-ID')
  const receipt = response.headers.get('X-Request-ID')
  if (
    !response.ok ||
    !response.body ||
    !isProbeSessionId(session) ||
    (previous && session !== previous) ||
    !response.headers.get('Content-Type')?.startsWith('text/event-stream')
  ) {
    await response.body?.cancel().catch(() => {})
    if (
      files.length &&
      !session &&
      !receipt &&
      [400, 413, 415].includes(response.status)
    )
      throw new ProbeInputError(
        response.status === 413
          ? '请求过大，请缩小附件。草稿已保留。'
          : '请求未通过校验，请检查附件格式和当前模型。草稿已保留。'
      )
    throw new Error('无法确认会话或响应格式。')
  }
  const requestId = isReceipt(receipt) ? receipt : undefined
  const { first, ...answer } = await readProbeStream(
    protocol,
    response.body,
    elapsed,
    update
  ).catch(() => {
    throw new ProbeStreamFailure(session, requestId)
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
