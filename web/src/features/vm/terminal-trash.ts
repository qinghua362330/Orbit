import { queryOptions, type QueryClient } from '@tanstack/react-query'
import { api, isApiError } from '@/lib/api'
import { linuxTerminals } from '@/lib/deployment'
import { sessionEpoch } from '@/lib/session'
import { meQueryOptions } from '@/features/auth/queries'
import { possibleTerminalId } from './slot-route'
import {
  isTerminalPanel,
  readTerminalTrash,
  terminalModes,
  terminalPath,
  terminalRuntimes,
  terminalTrashKey,
  terminalTrashUnavailable,
  trashUnavailableMessage,
} from './terminal-slots'

const reasons = {
  legacy: '旧记录没有原 Key 的归属证明，无法恢复。',
  key_changed: '原 Key 已缺失，或绑定、归属已变化。',
  proxy_changed: '原代理已缺失或发生变化，请先核对出口配置。',
  unverified: '记录不可读或无法核实原绑定，暂不能恢复。',
} as const
const stale = '记录、节点、原盘、代理或 Key 归属已变化，请刷新后核对。'
const denied = '仅当前面板管理员可管理终端槽回收站。'
class TrashError extends Error {}

export type RetiredSlot = {
  id: string
  name: string
  runtime: string
  mode: string
  node: string
  retired: number
  revision: string | null
  blocked: string | null
}

function validRevision(value: unknown): value is string {
  return typeof value === 'string' && /^[0-9a-f]{32}$/.test(value)
}

// linux_worker._identity reserves the first ordinal as "slot", never "slot1".
function retiredId(value: unknown): value is string {
  return (
    typeof value === 'string' && value !== 'slot1' && possibleTerminalId(value)
  )
}

// Only the public display fields and the restore fence enter the query cache.
// Keep unreadable entries visible, but never guess an identity or a binding.
function parseEntry(value: unknown): RetiredSlot {
  const item = (
    value && typeof value === 'object' && !Array.isArray(value) ? value : {}
  ) as Record<string, unknown>
  const id = retiredId(item.id) ? item.id : ''
  const name =
    typeof item.name === 'string' &&
    item.name.length > 0 &&
    Array.from(item.name).length <= 36 &&
    item.name.trim() === item.name &&
    !/[\p{Cc}\p{Cf}]/u.test(item.name)
      ? item.name
      : ''
  const runtime =
    item.engine === 'docker' || item.engine === 'kvm'
      ? terminalRuntimes[item.engine]
      : ''
  const mode =
    item.mode === 'native' || item.mode === 'demo' || item.mode === 'deepseek'
      ? terminalModes[item.mode]
      : ''
  const node =
    item.node_id === null
      ? '本机'
      : typeof item.node_id === 'string' &&
          /^[a-z0-9-]{1,64}$/.test(item.node_id)
        ? item.node_id
        : ''
  const retired =
    typeof item.retired_ms === 'number' &&
    Number.isSafeInteger(item.retired_ms) &&
    item.retired_ms > 0 &&
    item.retired_ms <= 8.64e15
      ? item.retired_ms
      : 0
  const revision = validRevision(item.revision) ? item.revision : null
  const blocked =
    typeof item.reason === 'string' &&
    Object.prototype.hasOwnProperty.call(reasons, item.reason)
      ? reasons[item.reason as keyof typeof reasons]
      : item.restorable === true &&
          item.reason === null &&
          id &&
          name &&
          runtime &&
          mode &&
          node &&
          retired &&
          revision
        ? null
        : reasons.unverified
  return { id, name, runtime, mode, node, retired, revision, blocked }
}

export function parseTerminalTrash(value: unknown) {
  if (!Array.isArray(value))
    throw new TrashError('回收站列表无法读取，请刷新后重试。')
  const entries = value.map(parseEntry)
  const seen = new Set<string>()
  const duplicate = new Set<string>()
  for (const { id } of entries) {
    if (id && seen.has(id)) duplicate.add(id)
    seen.add(id)
  }
  for (const entry of entries)
    if (duplicate.has(entry.id)) entry.blocked = '原槽编号重复，请先核对记录。'
  return entries.sort((a, b) => b.retired - a.retired)
}

export function trashIssue(error: unknown, restore = false) {
  if (error instanceof TrashError) return error.message
  if (terminalTrashUnavailable(error)) return trashUnavailableMessage
  if (isApiError(error)) {
    switch (error.status) {
      case 401:
        return '面板登录已失效，请重新登录。'
      case 403:
        return denied
      case 409:
        return stale
      case 404:
      case 501:
        return '运行组件版本过旧、服务不可达或记录已不存在，请核对后刷新。'
      case 503:
        return '终端槽回收站服务暂不可用，请检查服务状态后刷新。'
    }
  }
  return restore
    ? '未能确认恢复结果，请刷新槽位列表和回收站。未自动重试。'
    : '无法读取回收站，请检查终端服务后刷新。'
}

function ensureAdmin(client: QueryClient, epoch: number) {
  const key = meQueryOptions().queryKey
  if (
    !linuxTerminals ||
    !isTerminalPanel() ||
    sessionEpoch() !== epoch ||
    client.getQueryData(key)?.role !== 'admin' ||
    client.getQueryState(key)?.status !== 'success'
  )
    throw new TrashError(denied)
}

const settings = {
  mode: 'same-origin',
  redirect: 'error',
  cache: 'no-store',
} as const

export function terminalTrashOptions(epoch: number) {
  return queryOptions({
    queryKey: [...terminalTrashKey, epoch] as const,
    queryFn: async ({ client, signal }) => {
      ensureAdmin(client, epoch)
      try {
        const data = await readTerminalTrash(signal)
        ensureAdmin(client, epoch)
        return parseTerminalTrash(data)
      } catch (error) {
        throw new TrashError(trashIssue(error))
      }
    },
    gcTime: 0,
    retry: false,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    meta: { silent: true },
  })
}

export async function restoreTerminal(
  client: QueryClient,
  epoch: number,
  row: RetiredSlot
) {
  ensureAdmin(client, epoch)
  const key = terminalTrashOptions(epoch).queryKey
  const state = client.getQueryState(key)
  const current = client.getQueryData(key)?.filter((item) => item.id === row.id)
  if (
    !retiredId(row.id) ||
    !validRevision(row.revision) ||
    row.blocked !== null ||
    state?.status !== 'success' ||
    state.fetchStatus !== 'idle' ||
    state.isInvalidated ||
    current?.length !== 1 ||
    current[0] !== row
  )
    throw new TrashError(stale)
  try {
    const result = await api<{ restored: unknown; state: unknown }>(
      terminalPath(row.id) + '/restore',
      {
        ...settings,
        method: 'POST',
        signal: AbortSignal.timeout(45000),
        body: JSON.stringify({ confirm: true, revision: row.revision }),
      }
    )
    ensureAdmin(client, epoch)
    if (result?.restored !== row.id || result.state !== 'stopped')
      throw new TrashError('未确认原槽已恢复并保持停机，请刷新后核对。')
    return row.id
  } catch (error) {
    throw new TrashError(trashIssue(error, true))
  }
}
