import { createContext, useContext } from 'react'
import { api } from '@/lib/api'
import {
  recyclableTerminal,
  terminalPath,
  terminalRoot,
  type TerminalSlot,
} from './terminal-slots'

export const lifecycle = {
  start: '启动',
  stop: '停止',
  restart: '重启',
  delete: '删除',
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
export async function runTerminalAction(slot: TerminalSlot, action: Lifecycle) {
  const read = async () => {
    const list = await api<TerminalSlot[]>(terminalRoot, { cache: 'no-store' })
    const current = list.filter((row) => row.id === slot.id)
    if (current.length !== 1 || !sameTerminal(current[0], slot))
      throw new Error('槽位已变化，请刷新后重试。')
    return current[0]
  }
  const current = await read()
  if (
    !canRun(current, action) ||
    current.state !== slot.state ||
    (action === 'start' && current.mode === 'deepseek')
  )
    throw new Error('槽位状态已变化或仍有连接，请刷新后重试。')
  const post = (op: Exclude<Lifecycle, 'restart'>) =>
    api<TerminalSlot>(terminalPath(slot.id) + '/' + op, {
      method: 'POST',
      body: JSON.stringify(op === 'start' ? {} : { confirm: true }),
      mode: 'same-origin',
      redirect: 'error',
    })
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
