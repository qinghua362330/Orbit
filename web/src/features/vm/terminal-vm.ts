import type { Vm } from '@/types/panel-vm'
import { terminalManagement } from './terminal-management'
import type { TerminalQuota } from './terminal-quota'
import {
  terminalModes,
  terminalProxyId,
  terminalStatus,
  type TerminalSlot,
} from './terminal-slots'
import {
  isConversation,
  terminalHealth,
  terminalCount,
  type TerminalSummary,
} from './terminal-summary'

// Only the list adapter can add this tag. It cannot be forged by an ID, a
// legacy VM response, or a field copied out of a server's JSON document.
const source = Symbol('terminal-slot')
export type TerminalRow = {
  slot: TerminalSlot
  usage?: TerminalSummary | null
  quota?: TerminalQuota
}
type InventoryVm = Vm & { [source]?: TerminalRow }

export function terminalRow(vm: Vm | undefined | null) {
  return (vm as InventoryVm | undefined | null)?.[source]
}

export const terminalSelectionId = (id: string) => 'terminal/' + id

export function terminalVm(
  slot: TerminalSlot,
  usage?: TerminalSummary | null,
  quota?: TerminalQuota
): Vm {
  const sequence = Number(/^slot(\d+)$/.exec(slot.id)?.[1])
  const today = usage?.today
  const note = terminalManagement(slot)
  const supplier = note?.supplier
  // The shared filter reserves all and untagged. Escape only those labels
  // and the escape prefix, so normal supplier tags retain their grouping.
  const supplierId =
    supplier &&
    (supplier === 'all' ||
      supplier === 'untagged' ||
      supplier.startsWith('terminal/'))
      ? 'terminal/' + supplier
      : supplier
  const n = (k: keyof NonNullable<typeof today>) =>
    terminalCount(today, k) ?? undefined
  // The internal selection key contains a separator forbidden in VM IDs.
  // Never send it to a service. Keep the guest's public ID in slot_code.
  const vm: InventoryVm = {
    [source]: { slot, usage, quota },
    id: terminalSelectionId(slot.id),
    slot_code: slot.id,
    slot_seq:
      Number.isSafeInteger(sequence) && sequence > 0 ? sequence : undefined,
    name: slot.name,
    health_24h: terminalHealth(usage),
    supplier_id: supplierId,
    supplier_name: supplier,
    subscription_expires_at: note?.subscription_expires_at,
    subscription_expires_source: note?.subscription_expires_at
      ? 'manual'
      : null,
    node_id: slot.node_id,
    proxy_id: terminalProxyId(slot.proxy_id),
    platform: 'anthropic',
    status: slot.state === 'ready' ? 'running' : slot.state,
    runtime_type:
      slot.platform === 'docker' || slot.platform === 'kvm'
        ? slot.platform
        : undefined,
    plan_hidden: true,
    // Readiness refers only to the slot. The login state belongs to /login.
    availability_state: slot.state === 'ready' ? 'available' : 'unavailable',
    cache_hit_rate: today?.cache_hit_rate,
    today_requests: n('requests'),
    today_tokens: n('total_tokens'),
    today_input_tokens: n('input_tokens'),
    today_output_tokens: n('output_tokens'),
    today_cache_read_tokens: n('cache_read_input_tokens'),
    today_cache_creation_tokens: n('cache_creation_input_tokens'),
    queue_depth: usage?.queue?.waiting,
    inflight: usage?.queue?.running,
  }
  return vm
}

export function terminalTip(vm: Vm) {
  const slot = terminalRow(vm)?.slot
  return slot
    ? [
        slot.id,
        slot.name,
        slot.node_id,
        slot.cli ? 'Claude Code ' + slot.cli : '',
      ]
        .filter(Boolean)
        .join(' · ')
    : undefined
}

export function terminalReason(slot: TerminalSlot) {
  return [
    terminalStatus(slot),
    terminalModes[slot.mode],
    slot.platform === 'kvm' && slot.state === 'booting'
      ? '虚拟机启动可能需要几分钟'
      : slot.detail,
  ]
    .filter(Boolean)
    .join(' · ')
}

export function terminalFacts(row: TerminalRow) {
  const { usage } = row
  const sessions = usage?.sessions?.filter(isConversation)
  return {
    cache:
      usage?.today?.cache_hit_rate == null
        ? null
        : usage.today.cache_hit_rate * 100,
    sessions: usage?.history?.total ?? sessions?.length,
    running:
      usage?.queue?.running ??
      sessions?.filter((s) => s.state === 'running').length,
    waiting: usage?.queue?.waiting,
    requests: terminalCount(usage?.today, 'requests'),
    tokens: terminalCount(usage?.today, 'total_tokens'),
    read: terminalCount(usage?.today, 'cache_read_input_tokens'),
    write: terminalCount(usage?.today, 'cache_creation_input_tokens'),
  }
}
