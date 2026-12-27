import type { UsageLogRow } from '@/types/panel-usage-logs'
import { isTerminalKeyId } from '@/features/keys/key-scope'

export type SlotSource = 'terminal' | 'managed'

// 跟终端控制器保留的槽位编号一致。编号仅用于查清单，绝不能证明来源。
export function possibleTerminalId(id: string) {
  return typeof id === 'string' && /^slot(?:[1-9]\d{0,3})?$/.test(id)
}

export function needsSlotLookup(id: string, source?: SlotSource) {
  return source === 'terminal' || (!source && possibleTerminalId(id))
}

export function logSlotSource(
  row: Pick<UsageLogRow, 'vmId' | 'via' | 'keyId'>
): 'terminal' | 'invalid' | undefined {
  const key = typeof row.keyId === 'string' && isTerminalKeyId(row.keyId)
  if (!key && row.via !== 'terminal') return undefined
  if (!row.vmId || !possibleTerminalId(row.vmId)) return 'invalid'
  if (key && row.keyId !== 'key_terminal_' + row.vmId) return 'invalid'
  return 'terminal'
}
