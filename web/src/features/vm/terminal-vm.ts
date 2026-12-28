import type { Vm } from '@/types/panel-vm'
import { terminalVmSource as source } from '@/lib/vm-kind'
import { claudeTier } from '@/lib/vm-status'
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
  quota?: TerminalQuota
  subscription?: TerminalSubscription
}
type InventoryVm = Vm & { [source]?: TerminalRow }

export function terminalRow(vm: Vm | undefined | null) {
  return (vm as InventoryVm | undefined | null)?.[source]
}

export const terminalSelectionId = (id: string) => 'terminal/' + id

export function terminalVm(
  slot: TerminalSlot,
  usage?: TerminalSummary | null,
  quota?: TerminalQuota,
  reading?: TerminalSubscription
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
    [source]: {
      slot,
      usage,
      quota: subscription?.status === 'signed_out' ? signedOutQuota : quota,
      subscription,
    },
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
    // Keep the power state and terminal controls intact. Only an explicit
    // sign-out changes the list's availability, never a failed plan read.
    availability_state:
      slot.state === 'ready' && subscription?.status !== 'signed_out'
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
