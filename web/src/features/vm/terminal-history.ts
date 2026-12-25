import { panelFetch } from '@/lib/api'
import {
  isProbeSessionId,
  protocolByPath,
  type ProbeProtocol,
} from './terminal-probe-protocol'
import { isTerminalPanel, terminalPath } from './terminal-slots'
import { isConversation, type TerminalSession } from './terminal-summary'

export const SESSION_PAGE_SIZE = 10

export type ProbeTarget = Required<
  Pick<TerminalSession, 'id' | 'name' | 'model' | 'max_tokens' | 'path'>
>
export type ProbeSelections = Partial<
  Record<ProbeProtocol, { version: number; target?: ProbeTarget }>
>

/** 新建对话清空本协议选择。仅切换历史时替换该协议的输入组件。 */
export function updateSelection(
  selections: ProbeSelections,
  protocol: ProbeProtocol,
  target?: ProbeTarget
): ProbeSelections {
  if (target && protocolByPath(target.path)?.[0] !== protocol) return selections
  const version = (selections[protocol]?.version ?? 0) + (target ? 1 : 0)
  return { ...selections, [protocol]: { version, target } }
}

export type SessionPage = {
  data: TerminalSession[]
  total: number
  has_more: boolean
}

const interruptions = {
  tool_interrupted: '未收到工具结果，请先核对执行情况。系统不会自动重发请求。',
  turn_interrupted: '本轮响应不完整，请先核对结果。',
  history_unavailable: '原会话记录不可用，请新建对话。',
  tool_timeout: '等待工具超时，请先核对执行结果。',
}

export function sessionStatus(s: TerminalSession) {
  if (s.state === 'interrupted') return '中断，需核对'
  if (s.state === 'starting') return '启动中'
  if (s.state === 'running') return '运行中'
  if (s.state === 'waiting_tool') return '等待工具'
  if (s.state === 'archived' || (s.saved && !s.pid)) return '已保存，可恢复'
  if (s.pid) return s.warm ? '进程就绪' : '进程空闲'
  return s.turns ? '暂无进程，可恢复' : '待首次对话'
}

/** 只接续网关明确允许、且原接口可识别的纯文本会话。 */
export function resumeReason(s: TerminalSession) {
  if (!isConversation(s)) return '空白终端由新对话自动领取。'
  if (s.state === 'interrupted' || s.reason)
    return (s.reason && interruptions[s.reason]) || '请先核对上次请求结果。'
  if (s.state === 'waiting_tool') return '请在原客户端回传工具结果。'
  if (s.state === 'starting' || s.state === 'running')
    return '请等待当前操作完成。'
  if (!protocolByPath(s.path) || !['idle', 'archived'].includes(s.state))
    return '请使用原客户端及会话配置。'
  if (s.can_resume_probe !== true) return '请通过原接口 ' + s.path + ' 续聊。'
  if (
    !isProbeSessionId(s.id) ||
    typeof s.model !== 'string' ||
    !s.model.trim() ||
    !Number.isInteger(s.max_tokens) ||
    (s.max_tokens ?? 0) <= 0 ||
    (s.max_tokens ?? 0) > 1_000_000
  )
    return '会话参数不完整，请使用原客户端。'
  return ''
}

export function probeTarget(s: TerminalSession): ProbeTarget | null {
  if (resumeReason(s) || !s.path || !s.max_tokens) return null
  return {
    id: s.id,
    name: s.name,
    model: s.model,
    max_tokens: s.max_tokens,
    path: s.path,
  }
}

export function sessionPage(
  rows: TerminalSession[],
  search: string,
  index: number
): SessionPage {
  const needle = search.trim().toLowerCase()
  const hits = rows
    .filter(
      (s) =>
        isConversation(s) &&
        (!needle ||
          s.name.toLowerCase().includes(needle) ||
          s.id.toLowerCase().includes(needle))
    )
    .sort((a, b) => b.last_use_ms - a.last_use_ms)
  const start = index * SESSION_PAGE_SIZE
  return {
    data: hits.slice(start, start + SESSION_PAGE_SIZE),
    total: hits.length,
    has_more: start + SESSION_PAGE_SIZE < hits.length,
  }
}

export async function readSessionPage(
  id: string,
  search: string,
  index: number,
  signal: AbortSignal
): Promise<SessionPage> {
  if (!isTerminalPanel()) throw new Error('请从当前服务的同源面板查看会话。')
  const params = new URLSearchParams({
    view: 'history',
    limit: String(SESSION_PAGE_SIZE),
    offset: String(index * SESSION_PAGE_SIZE),
  })
  const needle = search.trim().slice(0, 64)
  if (needle) params.set('q', needle)
  // 原始分页体的 data 与 total 同级，保留分页字段，避免通用解包丢失总数。
  const response = await panelFetch(
    terminalPath(id) + '/v1/sessions?' + params,
    {
      signal,
      cache: 'no-store',
      mode: 'same-origin',
      redirect: 'error',
    }
  )
  if (!response.ok) throw new Error('无法读取会话列表。')
  const raw = await response.json()
  const page = raw?.ok === true && !Array.isArray(raw.data) ? raw.data : raw
  if (
    !Array.isArray(page?.data) ||
    !Number.isSafeInteger(page.total) ||
    page.total < 0 ||
    typeof page.has_more !== 'boolean'
  )
    throw new Error('会话分页格式无效。')
  return {
    data: (page.data as TerminalSession[])
      .filter(isConversation)
      .slice(0, SESSION_PAGE_SIZE),
    total: page.total,
    has_more: page.has_more,
  }
}
