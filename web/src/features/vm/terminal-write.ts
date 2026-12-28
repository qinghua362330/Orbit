import { onlineManager, type QueryClient } from '@tanstack/react-query'
import { sessionEpoch } from '@/lib/session'
import { meQueryOptions } from '@/features/auth/queries'
import { possibleTerminalId } from './slot-route'
import type { TerminalSlot } from './terminal-slots'

type Identity = Pick<
  TerminalSlot,
  'mode' | 'name' | 'platform' | 'node_id' | 'proxy_id'
>
export class TerminalWriteError extends Error {}
export type TerminalWriteIntent =
  | { action: 'create'; slot: Identity; existing: TerminalSlot[] }
  | { action: 'start' | 'stop'; slot: TerminalSlot }
  | { action: 'proxy'; slot: TerminalSlot; proxy: string | null }

// A restart includes a read and a potentially long wait. A reconnect or
// another panel login must never turn an old confirmation into a new write.
export function checkTerminalWriter(epoch: number, client?: QueryClient) {
  if (
    !onlineManager.isOnline() ||
    (typeof navigator !== 'undefined' && navigator.onLine === false)
  )
    throw new TerminalWriteError('当前离线，请联网后核对槽位状态并重新确认。')
  const me = client?.getQueryState(meQueryOptions().queryKey)
  if (
    sessionEpoch() !== epoch ||
    (client && (me?.status !== 'success' || me.data?.role !== 'admin'))
  )
    throw new TerminalWriteError(
      '管理员会话已变化，请重新打开面板并核对槽位状态。'
    )
}

export function checkTerminalRemoval(id: string, value: unknown) {
  const reply = value as { deleted?: unknown; recoverable?: unknown } | null
  if (
    !possibleTerminalId(id) ||
    reply?.deleted !== id ||
    reply.recoverable !== true
  )
    throw new Error('未确认槽位已移入回收站，请刷新槽位列表后核对。')
}

// A successful HTTP status is insufficient. The worker acknowledges an
// asynchronous start/stop with the public row for the expected guest.
export function checkTerminalReply(
  intent: TerminalWriteIntent,
  value: unknown
) {
  const row = value as TerminalSlot | null
  const { slot, action } = intent
  if (
    !row ||
    !possibleTerminalId(row.id) ||
    !row.name ||
    row.name !== slot.name ||
    row.mode !== slot.mode ||
    typeof row.model !== 'string' ||
    !row.model ||
    typeof row.detail !== 'string' ||
    !(row.cli === null || typeof row.cli === 'string') ||
    !Number.isSafeInteger(row.active) ||
    row.active < 0 ||
    (row.node_id ?? 'local') !== (slot.node_id ?? 'local') ||
    (row.platform ?? 'lima') !== (slot.platform ?? 'lima') ||
    (intent.action === 'create'
      ? intent.existing.some((s) => s.id === row.id)
      : row.id !== intent.slot.id) ||
    (intent.action === 'proxy'
      ? row.proxy_id !== intent.proxy || row.since !== intent.slot.since
      : (row.proxy_id ?? null) !== (slot.proxy_id ?? null)) ||
    (action === 'stop'
      ? row.state !== 'stopping' && row.state !== 'stopped'
      : action === 'proxy'
        ? row.state !== 'stopped' || row.active !== 0
        : row.state !== 'booting' && row.state !== 'ready')
  )
    throw new Error('未确认槽位操作结果，请刷新列表核对，未自动重试。')
  return row
}
