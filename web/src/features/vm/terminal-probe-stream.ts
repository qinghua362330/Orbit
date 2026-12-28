import { ProbeFrameFailure } from './terminal-probe-errors'
import { tokenCount, type ProbeProtocol } from './terminal-probe-protocol'
import type { TestChatUsage } from './test-chat-types'

type StreamUsage = TestChatUsage & {
  prompt_tokens?: number
  completion_tokens?: number
  total_tokens?: number
  prompt_tokens_details?: { cached_tokens?: number }
  input_tokens_details?: { cached_tokens?: number }
}
type Frame = {
  type?: string
  error?: unknown
  usage?: StreamUsage
  message?: { usage?: StreamUsage }
  content_block?: { type?: string; text?: string }
  delta?: string | { type?: string; text?: string; stop_reason?: string }
  choices?: {
    index?: number
    delta?: { content?: string }
    finish_reason?: string
  }[]
  response?: {
    status?: string
    error?: unknown
    usage?: StreamUsage
    incomplete_details?: { reason?: string }
  }
}

function copyUsage(target: TestChatUsage, source?: StreamUsage) {
  if (!source) return
  // 只取已知非负计数。Messages 的后续用量是累计值，不能再与首帧相加。
  for (const name of [
    'input_tokens',
    'output_tokens',
    'cache_read_input_tokens',
    'cache_creation_input_tokens',
    'total_tokens',
  ] as const) {
    const value = source[name]
    if (tokenCount(value)) target[name] = value
  }
}

// 客机每个 SSE 事件写一行 JSON。Chat 的 finish_reason 后还有独立的 usage 帧。
export async function readProbeStream(
  protocol: ProbeProtocol,
  stream: ReadableStream<Uint8Array>,
  elapsed: () => number,
  update: (text: string, first: number) => void
) {
  const reader = stream.getReader()
  const decoder = new TextDecoder('utf-8', { fatal: true })
  const usage: TestChatUsage = {}
  let buffer = ''
  let text = ''
  let first: number | null = null
  let stop: string | undefined

  function append(chunk?: string) {
    if (!chunk) return
    if (typeof chunk !== 'string') throw new Error('无效的文本增量。')
    first ??= elapsed()
    text += chunk
    update(text, first)
  }

  function consume(data: string) {
    if (data === '[DONE]') {
      if (protocol !== 'chat/completions' || !stop)
        throw new Error('流式响应中断。')
      return true
    }
    const frame: Frame = JSON.parse(data)
    if (
      frame.error ||
      frame.type === 'error' ||
      frame.type === 'response.failed' ||
      frame.type === 'response.cancelled' ||
      frame.response?.error
    )
      throw new ProbeFrameFailure(frame.error ?? frame.response?.error)
    if (protocol === 'messages') {
      const delta = typeof frame.delta === 'object' ? frame.delta : undefined
      if (frame.type === 'message_start') copyUsage(usage, frame.message?.usage)
      if (
        frame.type === 'content_block_start' &&
        frame.content_block?.type === 'text'
      )
        append(frame.content_block.text)
      if (frame.type === 'content_block_delta' && delta?.type === 'text_delta')
        append(delta.text)
      if (frame.type === 'message_delta') {
        copyUsage(usage, frame.usage)
        stop = delta?.stop_reason ?? stop
      }
      return frame.type === 'message_stop' && !!stop
    }
    if (protocol === 'chat/completions') {
      const choice = frame.choices?.find((item) => (item.index ?? 0) === 0)
      append(choice?.delta?.content)
      if (choice?.finish_reason) stop = choice.finish_reason
      if (frame.usage)
        copyUsage(usage, {
          input_tokens: frame.usage.prompt_tokens,
          output_tokens: frame.usage.completion_tokens,
          cache_read_input_tokens:
            frame.usage.prompt_tokens_details?.cached_tokens,
          total_tokens: frame.usage.total_tokens,
        })
      return false
    }
    if (
      frame.type === 'response.output_text.delta' &&
      typeof frame.delta === 'string'
    )
      append(frame.delta)
    if (
      frame.type !== 'response.completed' &&
      frame.type !== 'response.incomplete'
    )
      return false
    const end = frame.response
    if (!end || (end.status && frame.type !== 'response.' + end.status))
      throw new Error('无法确认响应状态。')
    stop =
      frame.type === 'response.completed'
        ? 'completed'
        : (end.incomplete_details?.reason ?? 'incomplete')
    if (end.usage)
      copyUsage(usage, {
        input_tokens: end.usage.input_tokens,
        output_tokens: end.usage.output_tokens,
        cache_read_input_tokens: end.usage.input_tokens_details?.cached_tokens,
        total_tokens: end.usage.total_tokens,
      })
    return true
  }

  try {
    for (;;) {
      const { value, done } = await reader.read()
      buffer += decoder.decode(value, { stream: !done })
      const lines = buffer.split('\n')
      buffer = done ? '' : (lines.pop() ?? '')
      for (const line of lines) {
        if (!line.startsWith('data:')) continue
        const data = line.slice(5).trim()
        if (data && consume(data))
          return { text, first, usage, stop_reason: stop }
      }
      if (done) throw new Error('流式响应中断。')
    }
  } finally {
    await reader.cancel().catch(() => {})
    reader.releaseLock()
  }
}
