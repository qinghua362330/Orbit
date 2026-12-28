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

export type TerminalWindowCounts = {
  requests: number
  unknown_usage: number
  total_tokens: number
  input_tokens: number
  output_tokens: number
  cache_read_input_tokens: number
  cache_creation_input_tokens: number
}

type TerminalCounters = TerminalWindowCounts & {
  errors?: number
  cancelled?: number
  cache_hit_rate?: number | null
}

export type TerminalWindowModel = TerminalWindowCounts &
  (
    | { kind: 'reported'; reported_model: string }
    | { kind: 'other' | 'unreported'; reported_model: null }
  )

export type TerminalWindow = TerminalWindowCounts & {
  since_ms: number
  basis: 'subscription' | 'rolling_7d' | 'rolling_30d'
  models?: TerminalWindowModel[]
}

export type TerminalWindows = Partial<Record<'week' | 'month', TerminalWindow>>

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
  /** 当前启动时由槽内上报的硬件约束。旧版控制器不返回。 */
  guest_limit?: number
  guest_measured?: 0 | 1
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
  windows?: TerminalWindows
  dispatch?: { enabled: boolean; revision: number }
  seats?: { occupied: number; limit: number | null }
  /** 近 24 小时，从早到晚，每半小时记录成功和失败的实际请求数。 */
  health_24h?: Array<[number, number]>
  sessions?: SessionState[]
  history?: TerminalHistory
  queue?: TerminalQueue
  snapshot_ms?: number
}

const windowFields = [
  'requests',
  'unknown_usage',
  'total_tokens',
  'input_tokens',
  'output_tokens',
  'cache_read_input_tokens',
  'cache_creation_input_tokens',
] as const

function validCount(n: unknown): n is number {
  return typeof n === 'number' && Number.isSafeInteger(n) && n >= 0
}

function windowCounts(value: unknown): TerminalWindowCounts | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const row = value as Record<string, unknown>
  const counts = {} as TerminalWindowCounts
  for (const key of windowFields) {
    const n = row[key]
    if (!validCount(n)) return null
    counts[key] = n
  }
  if (
    counts.unknown_usage > counts.requests ||
    (!counts.requests && counts.total_tokens) ||
    counts.total_tokens !==
      counts.input_tokens +
        counts.output_tokens +
        counts.cache_read_input_tokens +
        counts.cache_creation_input_tokens
  )
    return null
  return counts
}

// 模型分组来自整段计量账本。分组不完整时保留独立校验过的总量，
// 不能拿最近的少量请求补齐，也不能用请求别名冒充上游实际模型。
function windowModels(
  raw: unknown,
  totals: TerminalWindowCounts
): TerminalWindowModel[] | undefined {
  if (!Array.isArray(raw) || raw.length > 10) return
  const models: TerminalWindowModel[] = []
  const seen = new Set<string>()
  let named = 0
  for (const row of raw) {
    const counts = windowCounts(row)
    if (!counts?.requests) return
    const { kind, reported_model: name } = row
    if (kind === 'reported') {
      if (
        typeof name !== 'string' ||
        !/^claude-[A-Za-z0-9_.-]{1,96}(?:\[1m\])?$/.test(name) ||
        seen.has(name) ||
        ++named > 8
      )
        return
      seen.add(name)
      models.push({ ...counts, kind, reported_model: name })
    } else {
      if (
        (kind !== 'unreported' && kind !== 'other') ||
        name !== null ||
        seen.has(kind)
      )
        return
      seen.add(kind)
      models.push({ ...counts, kind, reported_model: null })
    }
  }
  if (
    windowFields.some(
      (key) => models.reduce((sum, row) => sum + row[key], 0) !== totals[key]
    )
  )
    return
  return models
}

export function terminalWindow(
  report: Pick<TerminalSummary, 'windows'> | null | undefined,
  period: 'week' | 'month'
): TerminalWindow | null {
  const row = report?.windows?.[period]
  const counts = windowCounts(row)
  if (
    !row ||
    !counts ||
    !validCount(row.since_ms) ||
    row.since_ms > 8.64e15 ||
    (period === 'week'
      ? row.basis !== 'subscription' && row.basis !== 'rolling_7d'
      : row.basis !== 'rolling_30d')
  )
    return null
  const models = windowModels(row.models, counts)
  return {
    ...counts,
    since_ms: row.since_ms,
    basis: row.basis,
    ...(models ? { models } : {}),
  }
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

// A proxy can return a 2xx page instead of an overview. Keep this as a
// failed read, never as a successful empty report or an old-node fallback.
export function checkUsageReport(value: unknown, detail = false) {
  const report = value as {
    today?: { requests?: unknown }
    totals?: { requests?: unknown }
    recent?: unknown
    sessions?: unknown
  } | null
  if (
    !validCount(report?.today?.requests) ||
    (report?.sessions != null &&
      (!Array.isArray(report.sessions) ||
        report.sessions.some(
          (session) => !session || typeof session !== 'object'
        ))) ||
    (detail &&
      (!validCount(report?.totals?.requests) ||
        !Array.isArray(report?.recent) ||
        report.recent.some((row) => typeof row?.request_id !== 'string')))
  )
    throw new Error('未能读取槽位用量，请刷新后重试。')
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
        checkUsageReport(report)
        if (!signal.aborted) syncQuotaAfterActivity(client, vm, report?.today)
        return report
      }
      const data = await api<{ report: TerminalSummary | null }>(
        root + '/snapshot',
        { signal }
      )
      if (data?.report !== null) checkUsageReport(data?.report, true)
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
