import { createContext, useContext } from 'react'
import { api } from '@/lib/api'
import { linuxTerminals } from '@/lib/deployment'
import { sessionEpoch } from '@/lib/session'
import { possibleTerminalId } from './slot-route'
import {
  recyclableTerminal,
  terminalPath,
  terminalRoot,
  type TerminalSlot,
} from './terminal-slots'
import {
  checkTerminalRemoval,
  checkTerminalReply,
  checkTerminalWriter,
} from './terminal-write'

export const lifecycle = {
  start: '启动',
  stop: '停止',
  restart: '重启',
  delete: linuxTerminals ? '移入回收站' : '删除',
} as const
export type Lifecycle = keyof typeof lifecycle
export type SlotCommand =
  | Lifecycle
  | 'terminal'
  | 'api'
  | 'usage'
  | 'quota'
  | 'telemetry'
  | 'supplier'
  | 'expiry'
  | 'login'
  | 'service'
  | 'recover'
  | 'proxy'
export type TerminalCommand = (
  command: SlotCommand,
  slots: TerminalSlot[],
  done?: (ids: string[]) => void
) => void
export const TerminalCommands = createContext<TerminalCommand | null>(null)
export const useTerminalCommand = () => useContext(TerminalCommands)

export function canRun(slot: TerminalSlot, action: Lifecycle) {
  if (slot.active !== 0) return false
  switch (action) {
    case 'start':
      return slot.state === 'stopped' || slot.state === 'error'
    case 'stop':
      return slot.state === 'ready' || slot.state === 'booting'
    case 'restart':
      return slot.state === 'ready' && slot.mode !== 'deepseek'
    case 'delete':
      return recyclableTerminal(slot)
  }
}

export function sameTerminal(a: TerminalSlot, b: TerminalSlot) {
  return (
    a.id === b.id &&
    a.platform === b.platform &&
    a.mode === b.mode &&
    a.node_id === b.node_id &&
    a.name === b.name
  )
}

// The control API stops asynchronously. Never start a replacement on a missing,
// moved or re-created slot, and never fall back to a legacy /vms endpoint.
export async function runTerminalAction(
  slot: TerminalSlot,
  action: Lifecycle,
  checkAdmin?: () => void
) {
  const epoch = sessionEpoch()
  const check = () => {
    checkTerminalWriter(epoch)
    checkAdmin?.()
    if (!possibleTerminalId(slot.id)) throw new Error('槽位编号无效。')
  }
  const read = async () => {
    check()
    const list = await api<TerminalSlot[]>(terminalRoot, {
      cache: 'no-store',
      mode: 'same-origin',
      redirect: 'error',
    })
    check()
    if (
      !Array.isArray(list) ||
      list.some((row) => !row || !possibleTerminalId(row.id))
    )
      throw new Error('无法核对槽位清单，请刷新后重试。')
    const current = list.filter((row) => row.id === slot.id)
    if (
      current.length !== 1 ||
      !sameTerminal(current[0], slot) ||
      current[0].proxy_id !== slot.proxy_id
    )
      throw new Error('槽位已变化，请刷新后重试。')
    return current[0]
  }
  const current = await read()
  if (
    !canRun(current, action) ||
    current.state !== slot.state ||
    current.since !== slot.since ||
    (action === 'start' && current.mode === 'deepseek')
  )
    throw new Error('槽位状态已变化或仍有连接，请刷新后重试。')
  const post = async (op: Exclude<Lifecycle, 'restart'>) => {
    check()
    const result = await api(terminalPath(slot.id) + '/' + op, {
      method: 'POST',
      body: JSON.stringify(op === 'start' ? {} : { confirm: true }),
      mode: 'same-origin',
      redirect: 'error',
    })
    check()
    if (op === 'delete') return checkTerminalRemoval(slot.id, result)
    return checkTerminalReply({ action: op, slot }, result)
  }
  if (action !== 'restart') return post(action)
  await post('stop')
  const deadline = Date.now() + 180000
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1000))
    const latest = await read()
    if (latest.state === 'stopped' && canRun(latest, 'start'))
      return post('start')
    if (latest.state !== 'stopping') break
  }
  throw new Error('未确认停机完成，请检查槽位状态。')
}
