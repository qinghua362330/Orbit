import type { Vm } from '@/types/panel-vm'
import { terminalVmSource as source } from '@/lib/vm-kind'
import { claudeTier } from '@/lib/vm-status'
import { currentDispatch } from './terminal-live'
import { terminalManagement } from './terminal-management'
import { signedOutQuota, type TerminalQuota } from './terminal-quota'
import {
  terminalModes,
  terminalProxyId,
  terminalStatus,
  type TerminalSlot,
} from './terminal-slots'
import {
  canReadSubscription,
  type TerminalSubscription,
} from './terminal-subscription'
import {
  isConversation,
  terminalHealth,
  terminalCount,
  type TerminalSummary,
} from './terminal-summary'

export type TerminalRow = {
  slot: TerminalSlot
  usage?: TerminalSummary | null
  usageState?: 'loading' | 'unavailable'
  previousDispatch?: TerminalSummary['dispatch']
  quota?: TerminalQuota
  subscription?: TerminalSubscription
}
type InventoryVm = Vm & { [source]?: TerminalRow }

export function terminalRow(vm: Vm | undefined | null) {
  return (vm as InventoryVm | undefined | null)?.[source]
}

// A failed poll or a stale snapshot must not replace the dispatch switch
// under the operator's pointer with a button that shuts down the guest.
export function terminalDispatchStatus({
  slot,
  usage,
  usageState,
  previousDispatch,
}: TerminalRow) {
  if (slot.mode !== 'native' || slot.state !== 'ready') return null
  if (usageState === 'unavailable') {
    const previous = currentDispatch(slot, { dispatch: previousDispatch })
    return previous?.enabled === false ? 'paused-stale' : 'unavailable'
  }
  const current = currentDispatch(slot, usage)
  if (current) return current
  if (usageState) return usageState
  if (
    usage === null ||
    usage?.snapshot_ms ||
    usage?.dispatch !== undefined ||
    slot.dispatch !== undefined
  )
    return 'unavailable'
  // Older nodes can report perfectly valid counters without this feature.
  return null
}

export function terminalDispatchNotice(row: TerminalRow) {
  const state = terminalDispatchStatus(row)
  if (state === 'loading') return '读取接单状态…'
  if (state === 'paused-stale') return '上次已暂停接单，当前状态待确认'
  if (state === 'unavailable') return '接单状态暂不可用'
  return state?.enabled === false ? '已暂停接单' : null
}

export const terminalSelectionId = (id: string) => 'terminal/' + id

export function terminalVm(
  slot: TerminalSlot,
  usage?: TerminalSummary | null,
  quota?: TerminalQuota,
  reading?: TerminalSubscription,
  usageState?: TerminalRow['usageState'],
  previousDispatch?: TerminalSummary['dispatch']
): Vm {
  const subscription = canReadSubscription(slot) ? reading : undefined
  const verified =
    subscription?.status === 'ok'
      ? {
          subscription_type: subscription.subscription_type,
          rate_limit_tier: subscription.rate_limit_tier,
          seat_tier: subscription.seat_tier
            ? 'team_' + subscription.seat_tier
            : undefined,
        }
      : undefined
  const sequence = Number(/^slot(\d+)$/.exec(slot.id)?.[1])
  const today = usage?.today
  const row: TerminalRow = {
    slot,
    usage,
    usageState,
    previousDispatch,
    quota: subscription?.status === 'signed_out' ? signedOutQuota : quota,
    subscription,
  }
  const dispatch = terminalDispatchStatus(row)
  const paused = typeof dispatch !== 'string' && dispatch?.enabled === false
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
    [source]: row,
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
    plan_hidden: !verified,
    verified_subscription: verified,
    ...(paused ? { schedulable: false, schedule_state: 'off' as const } : {}),
    // Power and dispatch are independent. A pending check is still visible
    // to the operator, but a failed exit or signed-out CLI cannot take turns.
    availability_state:
      slot.state === 'ready' &&
      !paused &&
      dispatch !== 'paused-stale' &&
      slot.egress_check !== 'failed' &&
      subscription?.status !== 'signed_out' &&
      quota?.status !== 'signed_out'
        ? 'available'
        : 'unavailable',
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

export function terminalTierLabel(vm: Vm) {
  const row = terminalRow(vm)
  if (!row || !canReadSubscription(row.slot)) return '未识别'
  switch (row.subscription?.status) {
    case 'ok':
      return claudeTier(vm).text
    case 'signed_out':
      return '未登录'
    case 'busy':
      return '槽位忙'
    case 'unsupported':
      return '暂不支持'
    case 'unavailable':
      return '读取失败'
    case 'unknown':
      return '未识别'
    default:
      return '读取中…'
  }
}

export function terminalTierTip(row: TerminalRow) {
  if (row.slot.mode !== 'native') return '未提供订阅信息'
  if (row.slot.state !== 'ready') return '启动槽位后读取套餐'
  switch (row.subscription?.status) {
    case 'ok':
      return 'Claude Code 订阅套餐'
    case 'signed_out':
      return 'Claude Code 未登录'
    case 'busy':
      return '槽位繁忙，可稍后在详情中刷新套餐'
    case 'unsupported':
      return '当前节点不支持读取订阅套餐'
    case 'unavailable':
      return '暂时无法读取订阅套餐'
    case 'unknown':
      return 'Claude Code 未提供套餐信息'
    default:
      return '正在读取订阅套餐'
  }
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
