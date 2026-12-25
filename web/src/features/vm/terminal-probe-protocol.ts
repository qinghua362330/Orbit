import type { ProbeFileData } from './terminal-probe-files'
import type { UsageRow } from './terminal-receipt'
import type { TestChatUsage } from './test-chat-types'

export const probeProtocols = [
  ['messages', 'Messages'],
  ['chat/completions', 'Chat Completions'],
  ['responses', 'Responses'],
] as const

export type ProbeProtocol = (typeof probeProtocols)[number][0]

export function isProbeProtocol(value: string): value is ProbeProtocol {
  return probeProtocols.some(([path]) => path === value)
}

export function protocolByPath(path: unknown) {
  return probeProtocols.find(([route]) => path === '/v1/' + route)
}

// 与客机归档使用的规范 UUID 字符串一致，历史选择和响应头采用同一校验。
export function isProbeSessionId(value: unknown): value is string {
  return (
    typeof value === 'string' &&
    /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/.test(value)
  )
}

function probeContent(
  protocol: ProbeProtocol,
  prompt: string,
  files: readonly ProbeFileData[]
) {
  if (!files.length) return prompt
  const blocks: Record<string, unknown>[] = files.map(
    ({ mime, name, data }) => {
      const pdf = mime === 'application/pdf'
      if (protocol === 'messages')
        return {
          ...(pdf ? { type: 'document', title: name } : { type: 'image' }),
          source: { type: 'base64', media_type: mime, data },
        }
      const uri = 'data:' + mime + ';base64,' + data
      if (protocol === 'responses')
        return pdf
          ? { type: 'input_file', filename: name, file_data: uri }
          : { type: 'input_image', image_url: uri, detail: 'auto' }
      return pdf
        ? { type: 'file', file: { filename: name, file_data: uri } }
        : { type: 'image_url', image_url: { url: uri } }
    }
  )
  if (prompt)
    blocks.push({
      type: protocol === 'responses' ? 'input_text' : 'text',
      text: prompt,
    })
  return blocks
}

/** 示例和真实测试使用同一请求体。续聊由 X-Session-ID 标识，只发送本轮输入。 */
export function probeBody(
  protocol: ProbeProtocol,
  model: string,
  prompt: string,
  limit = 4096,
  files: readonly ProbeFileData[] = []
) {
  const base = { model, stream: true }
  const content = probeContent(protocol, prompt, files)
  const messages = [{ role: 'user', content }]
  if (protocol === 'responses')
    return {
      ...base,
      input: files.length ? messages : prompt,
      max_output_tokens: limit,
    }
  return {
    ...base,
    messages,
    max_tokens: limit,
    ...(protocol === 'chat/completions'
      ? { stream_options: { include_usage: true } }
      : {}),
  }
}

export function tokenCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

export function checkProbeUsage(
  protocol: ProbeProtocol,
  requestId: string,
  usage?: TestChatUsage | null,
  row?: UsageRow
) {
  if (!row || row.request_id !== requestId || row.route !== '/v1/' + protocol)
    return '未找到对应的用量记录，请在用量页核对，勿重发。'
  const unverified = '用量信息不完整，请在用量页核对，勿重发。'
  const mismatch = '回包与用量记录不一致，请核对，勿重发。'
  if (row.status !== 'ok') return mismatch
  const input = row.input_tokens
  const read = row.cache_read_input_tokens
  const write = row.cache_creation_input_tokens
  if (!usage || !tokenCount(input) || !tokenCount(read) || !tokenCount(write))
    return unverified
  // Messages 的入站数不含缓存。两种 OpenAI 兼容回包的入站数都包含读和写。
  const messages = protocol === 'messages'
  const pairs: [unknown, unknown][] = [
    [usage.input_tokens, messages ? input : input + read + write],
    [usage.output_tokens, row.output_tokens],
    [usage.cache_read_input_tokens, read],
    messages
      ? [usage.cache_creation_input_tokens, write]
      : [usage.total_tokens, row.total_tokens],
  ]
  if (pairs.some(([a, b]) => tokenCount(a) && tokenCount(b) && a !== b))
    return mismatch
  if (pairs.some(([a, b]) => !tokenCount(a) || !tokenCount(b)))
    return unverified
  return '单笔用量已核对'
}
