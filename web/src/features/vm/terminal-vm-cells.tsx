import { fmtNum } from '@/lib/format'
import { fmtHitPct } from '@/lib/vm-usage'
import { Switch } from '@/components/ui/switch'
import { SupplierBadge } from '@/features/afo/supplier-badge'
import { SubscriptionExpiryBadge } from './subscription-expiry-badge'
import { canRun, useTerminalCommand } from './terminal-commands'
import { managementUnavailable } from './terminal-management'
import {
  terminalStates,
  terminalProxyId,
  terminalStatus,
  type TerminalSlot,
} from './terminal-slots'
import { terminalFacts, terminalVm, type TerminalRow } from './terminal-vm'

const number = (value: number | null | undefined) =>
  value == null ? '—' : fmtNum(value)

export function TerminalPower({ slot }: { slot: TerminalSlot }) {
  const command = useTerminalCommand()
  const checked = slot.state === 'ready' || slot.state === 'booting'
  const action = checked ? 'stop' : 'start'
  const label = (checked ? '停止' : '启动') + ' ' + slot.name
  return (
    <span className='flex items-center gap-2 text-xs text-muted-foreground'>
      <Switch
        aria-label={label}
        title={slot.active ? '仍有活动连接，请先结束会话' : label}
        disabled={!command || !canRun(slot, action)}
        checked={checked}
        onCheckedChange={() => command?.(action, [slot])}
      />
      {terminalStates[slot.state]}
    </span>
  )
}

export function TerminalToday({ row }: { row: TerminalRow }) {
  const x = terminalFacts(row)
  const snapshot = row.usage?.snapshot_ms
  const tip = [
    snapshot ? '停机快照 ' + new Date(snapshot).toLocaleString() : '今日用量',
    '会话总数 ' + number(x.sessions),
    '缓存读取 ' + number(x.read),
    '缓存写入 ' + number(x.write),
  ].join(' · ')
  return (
    <div title={tip}>
      <div className='ve-two'>
        <b>{number(x.requests)} 次</b>
        <b>{number(x.tokens)} Token</b>
      </div>
      <div className='ve-two mt-1'>
        <span>执行中 {number(x.running)}</span>
        <span>排队 {number(x.waiting)}</span>
      </div>
    </div>
  )
}

// Unsupported columns keep their width; never invoke a legacy VM cell
// that might offer an in-place credential, supplier or scheduler edit.
export function TerminalColumn({
  id,
  row,
  now,
}: {
  id: string
  row: TerminalRow
  now?: number
}) {
  const command = useTerminalCommand()
  const { slot } = row
  const x = terminalFacts(row)
  switch (id) {
    case 'supplier':
    case 'expiry': {
      const reason = managementUnavailable(slot)
      if (reason)
        return (
          <span className='ve-3' title={reason}>
            {slot.mode === 'native' && slot.management !== undefined
              ? '配置不可读'
              : '—'}
          </span>
        )
      const vm = terminalVm(slot)
      const open = command ? () => command(id, [slot]) : undefined
      if (id === 'supplier')
        return <SupplierBadge vm={vm} compact showUntagged onClick={open} />
      if (!vm.subscription_expires_at)
        return (
          <span className='ve-3' title='未登记到期日期'>
            —
          </span>
        )
      return (
        <div>
          <SubscriptionExpiryBadge vm={vm} now={now} compact onClick={open} />
          <div className='sub'>{vm.subscription_expires_at}</div>
        </div>
      )
    }
    case 'account':
      return (
        <span className='ve-ell'>
          {slot.node_id || '—'}
          <span className='sub'>
            {slot.cli ? 'Claude Code ' + slot.cli : ''}
          </span>
        </span>
      )
    case 'exit':
      return (
        <span className='ve-ell'>
          {!slot.proxy_id
            ? '未绑定'
            : (terminalProxyId(slot.proxy_id) ?? '已绑定')}
        </span>
      )
    case 'sched':
      return (
        <div title={terminalStatus(slot)}>
          <TerminalPower slot={slot} />
        </div>
      )
    case 'today':
      return (
        <div title={row.usage?.snapshot_ms ? '停机快照' : '今日请求 / Token'}>
          {number(x.requests)}
          <div className='sub'>{number(x.tokens)} Token</div>
        </div>
      )
    case 'cache':
      return <>{fmtHitPct(x.cache)}</>
    case 'queue':
      return <>{number(x.waiting)}</>
    case 'inflight':
      return <>{number(x.running)}</>
  }
  return (
    <span className='ve-3' title='未提供'>
      —
    </span>
  )
}
