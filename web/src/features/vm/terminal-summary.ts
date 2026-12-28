import { queryOptions } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { terminalManagement } from './terminal-management'
import { syncQuotaAfterActivity } from './terminal-quota'
import {
  terminalModes,
  terminalPath,
  terminalRuntimeLabel,
  type TerminalSlot,
} from './terminal-slots'

type TerminalCounters = {
  requests: number
  errors?: number
  cancelled?: number
  unknown_usage: number
  total_tokens: number
  cache_hit_rate?: number | null
  input_tokens: number
  output_tokens: number
  cache_read_input_tokens: number
  cache_creation_input_tokens: number
}

type SessionState = { state: string; standby?: boolean }

export type TerminalSession = SessionState & {
  id: string
  name: string
  model: string
  turns: number
  pid: number | null
  warm: boolean
  last_use_ms: number
  last_request_id?: string | null
  path?: string
  max_tokens?: number
  can_resume_probe?: boolean
  saved?: boolean
  reason?:
    | 'tool_interrupted'
    | 'turn_interrupted'
    | 'history_unavailable'
    | 'tool_timeout'
  resume_count?: number
}

export type TerminalHistory = {
  enabled?: boolean
  errors?: number
  total: number
  archived: number
  interrupted: number
  resumed: number
  waiting_tool: number
  saved: number
}

export type TerminalQueue = {
  running: number
  waiting: number
  limit: number
  key_limit: number
  capacity: number
  timeout_ms: number
  rejected: number
  timed_out: number
  cancelled: number
}

/** 只排除自动预热。旧记录及用户显式创建的零轮会话仍是会话。 */
export function isConversation(session: SessionState) {
  return session.standby !== true
}

export type TerminalSummary = {
  today: TerminalCounters
  /** 近 24 小时，从早到晚，每半小时记录成功和失败的实际请求数。 */
  health_24h?: Array<[number, number]>
  sessions?: SessionState[]
  history?: TerminalHistory
  queue?: TerminalQueue
  snapshot_ms?: number
}

export function terminalHealth(usage?: TerminalSummary | null) {
  const buckets = usage?.health_24h
  if (!Array.isArray(buckets) || buckets.length !== 48) return undefined
  let total = 0
  for (const pair of buckets) {
    if (!Array.isArray(pair) || pair.length !== 2) return undefined
    for (const value of pair) {
      if (!Number.isSafeInteger(value) || value < 0) return undefined
      total += value
    }
  }
  return Number.isSafeInteger(total) ? buckets : undefined
}

export function matchesTerminal(vm: TerminalSlot, text: string) {
  const q = text.trim().toLowerCase()
  const note = terminalManagement(vm)
  return [
    vm.id,
    vm.name,
    vm.model,
    terminalModes[vm.mode],
    vm.cli,
    terminalRuntimeLabel(vm),
    vm.node_id,
    note?.supplier,
    note?.subscription_expires_at,
  ].some((field) => field?.toLowerCase().includes(q))
}

// Do not compare activity counters across reboots or replacement guests.
export function terminalUsageScope(vm: TerminalSlot) {
  return vm.mode === 'native' ? [vm.platform, vm.node_id, vm.since] : []
}

// 列表只取本页汇总。抽屉请求明细；离线快照、手动刷新和测试后的失效通知共用原用量键。
export function terminalSummaryOptions(
  vm: TerminalSlot,
  since: number,
  paused: boolean
) {
  const root = terminalPath(vm.id)
  const online = vm.state === 'ready'
  return queryOptions({
    queryKey: [
      'panel',
      'terminal-usage',
      root,
      online,
      since,
      ...(online ? ['summary'] : []),
      ...terminalUsageScope(vm),
    ] as const,
    enabled:
      !paused && (online || vm.state === 'stopped' || vm.state === 'error'),
    queryFn: async ({ signal, client }) => {
      if (online) {
        const report = await api<TerminalSummary>(
          root + '/v1/overview?limit=0&since_ms=' + since,
          { signal }
        )
        if (!signal.aborted) syncQuotaAfterActivity(client, vm, report?.today)
        return report
      }
      const data = await api<{ report: TerminalSummary | null }>(
        root + '/snapshot',
        { signal }
      )
      return data.report
    },
    meta: { silent: true },
    retry: false,
    staleTime: 12_000,
    refetchInterval: online ? 15_000 : false,
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: false,
  })
}

export function terminalCount(
  stats: TerminalCounters | undefined,
  key: keyof TerminalCounters
) {
  if (!stats) return null
  const value = stats[key]
  if (key !== 'requests' && stats.unknown_usage && value === 0) return null
  return value != null && Number.isFinite(value) ? value : null
}

export function terminalTotals(rows: (TerminalSummary | null | undefined)[]) {
  const reports = rows.filter((row): row is TerminalSummary => !!row?.today)
  const sum = (key: keyof TerminalCounters) => {
    const numbers = reports.map((r) => terminalCount(r.today, key))
    if (!numbers.length || numbers.some((n) => n == null)) return null
    return numbers.reduce<number>((total, n) => total + (n ?? 0), 0)
  }
  return {
    measured: reports.length,
    partial: reports.some((r) => r.today.unknown_usage > 0),
    requests: sum('requests'),
    total: sum('total_tokens'),
    input: sum('input_tokens'),
    output: sum('output_tokens'),
    read: sum('cache_read_input_tokens'),
    write: sum('cache_creation_input_tokens'),
  }
}
