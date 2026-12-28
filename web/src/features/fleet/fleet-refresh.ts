import { onlineManager, type QueryClient } from '@tanstack/react-query'
import { sessionEpoch } from '@/lib/session'
import { meQueryOptions } from '@/features/auth/queries'
import { dashboardQueryOptions } from '@/features/overview/queries'
import { proxiesQueryOptions } from '@/features/proxies/queries'
import { vmsListQueryOptions } from '@/features/vm/queries'
import {
  clusterUnavailableKey,
  isTerminalPanel,
  terminalListKey,
  terminalPath,
} from '@/features/vm/terminal-slots'

class RefreshIssue extends Error {}

export function refreshIssue(error: unknown) {
  return error instanceof RefreshIssue
    ? error.message
    : '部分数据刷新失败，请稍后重试。'
}

function visibleReadings(client: QueryClient) {
  const active = client
    .getQueryCache()
    .findAll({ type: 'active', queryKey: ['panel'] })
  const visible = new Set<unknown>()
  for (const { queryKey: key } of active) {
    if (key[1] === 'terminal-usage') visible.add(key[2])
    if (
      key[1] === 'terminal-quota' &&
      key[key.length - 1] !== 'probe' &&
      typeof key[2] === 'string'
    )
      visible.add(terminalPath(key[2]))
  }
  // A plan can be active solely to support search on another page. Only
  // re-read the visible slots, and never match the nested /quota POST key.
  return active.filter(
    ({ queryKey: key }) =>
      (key[1] === 'terminal-quota' && key[key.length - 1] !== 'probe') ||
      (key[1] === 'terminal-subscription' &&
        typeof key[2] === 'string' &&
        visible.has(terminalPath(key[2])))
  )
}

// After an explicit probe, preserve its result instead of immediately
// replacing it with a potentially older cache GET.
export async function invalidateFleet(client: QueryClient, manual = false) {
  const me = client.getQueryState(meQueryOptions().queryKey)
  const admin = me?.status === 'success' && me.data?.role === 'admin'
  const native = admin && isTerminalPanel()
  const readings = native && manual ? visibleReadings(client) : []
  const options = { throwOnError: manual, cancelRefetch: !manual }
  const keys = [
    dashboardQueryOptions().queryKey,
    proxiesQueryOptions().queryKey,
    vmsListQueryOptions().queryKey,
    ['panel', 'vm'],
    ...(native ? [terminalListKey, ['panel', 'terminal-usage']] : []),
  ]
  const list =
    native &&
    client.getQueryCache().find({ queryKey: terminalListKey })?.isActive()
  const results = await Promise.allSettled([
    ...keys.map((queryKey) => client.invalidateQueries({ queryKey }, options)),
    ...readings.map(({ queryKey }) =>
      client.refetchQueries({ queryKey, type: 'active', exact: true }, options)
    ),
  ])
  if (!manual) return
  if (list && !Array.isArray(client.getQueryData(terminalListKey)))
    throw new RefreshIssue('终端槽列表读取失败，请检查权限或连接后重试。')
  if (list && client.getQueryData(clusterUnavailableKey) === true)
    throw new RefreshIssue('远端节点暂不可用，当前仅显示网关服务器的终端槽。')
  if (results.some((result) => result.status === 'rejected'))
    throw new RefreshIssue('部分数据刷新失败，请稍后重试。')
  for (const query of readings) {
    if (!query.isActive()) continue
    const { data, fetchStatus } = query.state
    const status = (data as { status?: unknown } | undefined)?.status
    if (status === 'unsupported')
      throw new RefreshIssue(
        query.queryKey[1] === 'terminal-quota'
          ? '部分节点暂不支持读取额度缓存。'
          : '部分节点暂不支持读取套餐。'
      )
    if (
      fetchStatus === 'paused' ||
      !status ||
      status === 'unavailable' ||
      status === 'busy' ||
      status === 'timeout' ||
      status === 'limited'
    )
      throw new RefreshIssue(
        query.queryKey[1] === 'terminal-quota'
          ? '部分槽的额度缓存暂不可用，请在槽内核对。'
          : '部分槽的套餐暂时无法读取，请稍后重试。'
      )
  }
}

export async function refreshFleet(
  client: QueryClient,
  onRefresh?: (client: QueryClient) => Promise<void> | void
) {
  const epoch = sessionEpoch()
  if (!onlineManager.isOnline())
    throw new RefreshIssue('当前离线，请联网后重新刷新。')
  const results = await Promise.allSettled([
    invalidateFleet(client, true),
    onRefresh?.(client),
  ])
  if (epoch !== sessionEpoch() || !onlineManager.isOnline())
    throw new RefreshIssue('面板连接已变化，请重新刷新。')
  for (const result of results)
    if (result.status === 'rejected') throw result.reason
}
