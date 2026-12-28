import type { QueryClient } from '@tanstack/react-query'
import { api, ApiError } from '@/lib/api'
import { sessionEpoch } from '@/lib/session'
import { meQueryOptions } from '@/features/auth/queries'
import { possibleTerminalId } from './slot-route'
import { sameTerminal } from './terminal-commands'
import {
  isTerminalPanel,
  terminalListKey,
  terminalPath,
  terminalRoot,
  type TerminalManagement,
  type TerminalSlot,
} from './terminal-slots'
import { checkTerminalWriter, TerminalWriteError } from './terminal-write'

export type ManagementField = 'supplier' | 'expiry'
const changed = '槽位备注已变更，请刷新后重新编辑。'
class ManagementError extends Error {}

export function managementIssue(error: unknown) {
  if (error instanceof TerminalWriteError) return error.message
  if (error instanceof ManagementError) return error.message
  if (error instanceof ApiError) {
    if (error.status === 409) return changed
    if (error.status === 403 || error.status === 401)
      return '当前账号无法管理这个槽位。'
    if (error.status === 404 || error.status === 501)
      return '未找到对应的槽位或节点尚未升级，请刷新。'
  }
  return '未能确认保存结果，请刷新核对。'
}

function supplierValid(value: string) {
  return (
    value.length > 0 &&
    Array.from(value).length <= 64 &&
    value.trim() === value &&
    !/[^\p{L}\p{N}\p{P}\p{S}\p{M} ]/u.test(value)
  )
}

function expiryValid(value: string) {
  if (!/^20\d{2}-\d{2}-\d{2}$/.test(value)) return false
  const date = new Date(value + 'T00:00:00Z')
  return (
    Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value
  )
}

export function managementInputIssue(field: ManagementField, value: string) {
  return field === 'supplier'
    ? supplierValid(value.trim())
      ? null
      : '请填写 1 至 64 个可打印字符。'
    : expiryValid(value)
      ? null
      : '请填写 2000 至 2099 年间的有效日期。'
}

function validManagement(
  data: TerminalManagement | null | undefined
): data is TerminalManagement {
  return (
    !!data &&
    Number.isSafeInteger(data.revision) &&
    data.revision >= 0 &&
    (data.supplier === null ||
      (typeof data.supplier === 'string' && supplierValid(data.supplier))) &&
    (data.subscription_expires_at === null ||
      (typeof data.subscription_expires_at === 'string' &&
        expiryValid(data.subscription_expires_at)))
  )
}

export function terminalManagement(slot: TerminalSlot) {
  return slot.mode === 'native' &&
    possibleTerminalId(slot.id) &&
    validManagement(slot.management)
    ? slot.management
    : null
}

export function managementUnavailable(slot: TerminalSlot) {
  if (slot.mode !== 'native') return '仅原生 Claude Code 槽支持此操作'
  if (slot.management === undefined) return '节点尚未升级，暂不支持槽位备注'
  return terminalManagement(slot) ? null : '配置不可读，请先检查槽位备注'
}

export function sameManagement(a: TerminalManagement, b: TerminalManagement) {
  return (
    a.revision === b.revision &&
    a.supplier === b.supplier &&
    a.subscription_expires_at === b.subscription_expires_at
  )
}

const options = {
  mode: 'same-origin',
  cache: 'no-store',
  redirect: 'error',
} as const

async function read(slot: TerminalSlot) {
  const list = await api<TerminalSlot[]>(terminalRoot, {
    ...options,
    signal: AbortSignal.timeout(30_000),
  })
  const rows = Array.isArray(list)
    ? list.filter((row) => row.id === slot.id)
    : []
  if (rows.length !== 1 || !sameTerminal(rows[0], slot))
    throw new ManagementError('槽位已变化，请刷新后重新选择。')
  const data = terminalManagement(rows[0])
  if (!data)
    throw new ManagementError(managementUnavailable(rows[0]) ?? changed)
  return data
}

// Each edit starts from the full record visible when the dialog opened.
// Preserve the other field, and never attach ordinary VM or account data.
export async function saveTerminalManagement(
  client: QueryClient,
  slot: TerminalSlot,
  field: ManagementField,
  value: string | null
) {
  const epoch = sessionEpoch()
  function checkAdmin() {
    if (
      !isTerminalPanel() ||
      sessionEpoch() !== epoch ||
      client.getQueryData(meQueryOptions().queryKey)?.role !== 'admin'
    )
      throw new ManagementError('当前账号无法管理这个槽位。')
    checkTerminalWriter(epoch, client)
  }
  checkAdmin()
  const base = terminalManagement(slot)
  if (!base) throw new ManagementError(managementUnavailable(slot) ?? changed)
  const issue = value === null ? null : managementInputIssue(field, value)
  if (issue) throw new ManagementError(issue)
  const payload: TerminalManagement = {
    revision: base.revision,
    supplier: field === 'supplier' ? (value?.trim() ?? null) : base.supplier,
    subscription_expires_at:
      field === 'expiry' ? value : base.subscription_expires_at,
  }
  if (sameManagement(base, payload)) return base
  const latest = await read(slot)
  if (!sameManagement(latest, base)) throw new ManagementError(changed)
  checkAdmin()
  const receipt = await api<TerminalManagement>(
    terminalPath(slot.id) + '/management',
    {
      ...options,
      method: 'POST',
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(30_000),
    }
  )
  checkAdmin()
  const verified = await read(slot)
  if (
    !validManagement(receipt) ||
    receipt.revision !== base.revision + 1 ||
    !sameManagement(verified, receipt) ||
    !sameManagement({ ...payload, revision: receipt.revision }, receipt)
  )
    throw new ManagementError('回读结果与提交值不一致，请刷新核对。')
  await client.cancelQueries({ queryKey: terminalListKey, exact: true })
  checkAdmin()
  client.setQueryData<TerminalSlot[] | null>(
    terminalListKey,
    (rows) =>
      rows?.map((row) =>
        sameTerminal(slot, row) &&
        row.management &&
        sameManagement(row.management, base)
          ? { ...row, management: verified }
          : row
      ) ?? rows
  )
  return verified
}
