import { queryOptions, type QueryClient } from '@tanstack/react-query'
import { api, ApiError } from '@/lib/api'
import { sessionEpoch } from '@/lib/session'
import { sameTerminal } from './terminal-commands'
import { terminalPath, terminalRoot, type TerminalSlot } from './terminal-slots'
import { checkTerminalWriter, TerminalWriteError } from './terminal-write'

export const policyLabels = {
  disable_nonessential_traffic: '关闭非必要流量',
  disable_telemetry: '关闭产品遥测',
  disable_error_reporting: '关闭错误报告',
  disable_feedback_survey: '关闭反馈问卷',
  disable_feedback_command: '关闭反馈命令',
} as const
type Flag = keyof typeof policyLabels
export type TerminalFlags = Record<Flag, boolean>
export type TerminalPolicy = TerminalFlags & { revision: number }
export const policyFields = Object.keys(policyLabels) as Flag[]
export const policyWrites = ['panel', 'terminal-telemetry-write'] as const

export function sameFlags(a: TerminalFlags, b: TerminalFlags) {
  return policyFields.every((key) => a[key] === b[key])
}

const options = {
  mode: 'same-origin',
  cache: 'no-store',
  redirect: 'error',
} as const
const route = (slot: TerminalSlot) => terminalPath(slot.id) + '/telemetry'

export function policyKey(slot: TerminalSlot) {
  return [
    'panel',
    'terminal-telemetry',
    slot.id,
    slot.platform,
    slot.node_id,
    slot.name,
  ] as const
}

export function canManagePolicy(slot: TerminalSlot) {
  return slot.state === 'ready' && slot.mode === 'native'
}

class PolicyError extends Error {}
export function policyIssue(error: unknown) {
  if (error instanceof TerminalWriteError) return error.message
  if (error instanceof PolicyError) return error.message
  if (error instanceof ApiError) {
    if (error.status === 409) return '槽位正忙或设置已变更，请稍后重新读取。'
    if (error.status === 404 || error.status === 501)
      return '该节点暂未提供原生遥测设置。'
    if (error.status === 401 || error.status === 403)
      return '当前账号无法管理这个槽位。'
  }
  return '无法确认槽内设置，请重新读取后再试。'
}

function parsePolicy(input: TerminalPolicy) {
  if (
    !input ||
    !Number.isSafeInteger(input.revision) ||
    input.revision < 0 ||
    !policyFields.every((key) => typeof input[key] === 'boolean')
  )
    throw new PolicyError('槽内设置不完整，请重新读取。')
  return input
}
async function read(slot: TerminalSlot, signal?: AbortSignal) {
  if (!canManagePolicy(slot)) throw new PolicyError('请先启动原生槽。')
  return parsePolicy(
    await api<TerminalPolicy>(route(slot), { ...options, signal })
  )
}

export function policyOptions(slot: TerminalSlot) {
  return queryOptions({
    queryKey: policyKey(slot),
    enabled: canManagePolicy(slot),
    queryFn: ({ signal }) =>
      read(slot, AbortSignal.any([signal, AbortSignal.timeout(30_000)])),
    staleTime: 30_000,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    retry: false,
    retryOnMount: false,
    meta: { silent: true },
  })
}

// A revision belongs to a single slot. Never post another slot's version or
// send server metadata back to the guest.
async function publish(
  client: QueryClient,
  slot: TerminalSlot,
  revision: number,
  flags: TerminalFlags,
  epoch: number
) {
  const queryKey = policyKey(slot)
  await client.cancelQueries({ queryKey, exact: true })
  const body = parsePolicy({
    revision,
    disable_nonessential_traffic: flags.disable_nonessential_traffic,
    disable_telemetry: flags.disable_telemetry,
    disable_error_reporting: flags.disable_error_reporting,
    disable_feedback_survey: flags.disable_feedback_survey,
    disable_feedback_command: flags.disable_feedback_command,
  })
  checkTerminalWriter(epoch, client)
  const receipt = parsePolicy(
    await api<TerminalPolicy>(route(slot), {
      ...options,
      method: 'POST',
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(45_000),
    })
  )
  checkTerminalWriter(epoch, client)
  const current = await read(slot, AbortSignal.timeout(30_000))
  await client.cancelQueries({ queryKey, exact: true })
  checkTerminalWriter(epoch, client)
  client.setQueryData(queryKey, current)
  if (
    current.revision !== receipt.revision ||
    current.revision !== revision + 1 ||
    !sameFlags(flags, receipt) ||
    !sameFlags(flags, current)
  ) {
    throw new PolicyError('回读结果与提交值不一致，请重新读取后确认。')
  }
  return current
}

// Snapshot the selection; a new or moved guest must not inherit an old edit.
export async function savePolicies(
  client: QueryClient,
  slots: TerminalSlot[],
  flags: TerminalFlags,
  revision?: number
) {
  if (
    !slots.length ||
    (revision !== undefined && slots.length !== 1) ||
    slots.some((s) => !canManagePolicy(s)) ||
    new Set(slots.map((s) => s.id)).size !== slots.length
  ) {
    throw new PolicyError('请选择运行中的原生槽。')
  }
  const epoch = sessionEpoch()
  checkTerminalWriter(epoch, client)
  const all = await api<TerminalSlot[]>(terminalRoot, {
    ...options,
    signal: AbortSignal.timeout(30_000),
  })
  if (!Array.isArray(all)) throw new PolicyError('无法确认槽位列表，请刷新。')
  const verified: string[] = []
  const failed: { slot: string; message: string }[] = []
  for (const slot of slots) {
    try {
      checkTerminalWriter(epoch, client)
      const matches = all.filter((s) => s.id === slot.id)
      if (
        matches.length !== 1 ||
        !sameTerminal(slot, matches[0]) ||
        slot.since !== matches[0].since ||
        !canManagePolicy(matches[0])
      )
        throw new PolicyError('槽位已变化，请刷新。')
      const before =
        revision === undefined
          ? await read(slot, AbortSignal.timeout(30_000))
          : null
      checkTerminalWriter(epoch, client)
      if (before && sameFlags(flags, before))
        client.setQueryData(policyKey(slot), before)
      else
        await publish(client, slot, before?.revision ?? revision!, flags, epoch)
      verified.push(slot.id)
    } catch (error) {
      failed.push({ slot: slot.id, message: policyIssue(error) })
    }
  }
  return { verified, failed }
}
