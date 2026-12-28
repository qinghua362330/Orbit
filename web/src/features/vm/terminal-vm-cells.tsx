import { fmtNum } from '@/lib/format'
import { fmtHitPct } from '@/lib/vm-usage'
import { Switch } from '@/components/ui/switch'
import { SupplierBadge } from '@/features/afo/supplier-badge'
import { SubscriptionExpiryBadge } from './subscription-expiry-badge'
import { canRun, useTerminalCommand } from './terminal-commands'
import { terminalUsageTime } from './terminal-day'
import { TerminalDispatch } from './terminal-dispatch'
import { liveSeats, weekUsage } from './terminal-live'
import { managementUnavailable } from './terminal-management'
import {
  terminalStates,
  terminalProxyId,
  terminalStatus,
  type TerminalSlot,
} from './terminal-slots'
import {
  terminalDispatchStatus,
  terminalDispatchNotice,
  terminalFacts,
  terminalVm,
  type TerminalRow,
} from './terminal-vm'

const number = (value: number | null | undefined) =>
  value == null ? '—' : fmtNum(value)

export function TerminalPower({ slot }: { slot: TerminalSlot }) {
  const command = useTerminalCommand()
  const checked = slot.state === 'ready' || slot.state === 'booting'
  const action = checked ? 'stop' : 'start'
  const label = (checked ? '停止槽位 ' : '启动槽位 ') + slot.name
  const hint = checked
    ? '停止整个槽位会中断等待工具结果的会话。'
    : '启动整个槽位，保留已有数据和配置。'
  return (
    <span className='flex items-center gap-2 text-xs text-muted-foreground'>
      <span>电源</span>
      <Switch
        aria-label={label}
        title={slot.active ? '仍有活动连接，请先结束会话' : hint}
        disabled={!command || !canRun(slot, action)}
        checked={checked}
        onCheckedChange={() => command?.(action, [slot])}
      />
      {slot.state === 'ready' && slot.egress_check === 'failed' ? (
        <span
          className='text-destructive'
          title='终端仍可连接。可在菜单中选择恢复状态重新检查出口。'
        >
          出口未通过
        </span>
      ) : slot.state === 'ready' && slot.egress_check === 'pending' ? (
        <span className='text-(--status-caution)'>出口待确认</span>
      ) : (
        terminalStates[slot.state]
      )}
    </span>
  )
}

export function TerminalToday({ row }: { row: TerminalRow }) {
  const x = terminalFacts(row)
  const snapshot = row.usage?.snapshot_ms
  const tip = [
    snapshot
      ? '停机快照 ' + terminalUsageTime(snapshot) + '（北京时间）'
      : '今日用量',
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
  readOnly = false,
}: {
  id: string
  row: TerminalRow
  now?: number
  readOnly?: boolean
}) {
  const admin = useTerminalCommand()
  const command = readOnly ? null : admin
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
    case 'sched': {
      const current = terminalDispatchStatus(row)
      if (typeof current === 'string')
        return (
          <span
            className='text-xs text-muted-foreground'
            role='status'
            title={
              current === 'loading'
                ? '正在读取接单状态'
                : '请稍后刷新。电源操作在槽位菜单中。'
            }
          >
            {terminalDispatchNotice(row)}
          </span>
        )
      if (current)
        return (
          <div title={terminalStatus(slot)}>
            {command ? (
              <TerminalDispatch slot={slot} current={current} />
            ) : (
              <span>{current.enabled ? '接单已开' : '已暂停接单'}</span>
            )}
            {slot.egress_check === 'failed' ? (
              <div className='sub text-destructive'>出口未通过</div>
            ) : slot.egress_check === 'pending' ? (
              <div className='sub'>出口待确认</div>
            ) : null}
          </div>
        )
      return (
        <div title={terminalStatus(slot)}>
          {readOnly ? (
            terminalStates[slot.state]
          ) : (
            <TerminalPower slot={slot} />
          )}
        </div>
      )
    }
    case 'seats': {
      const seats = liveSeats(slot, row.usage)
      if (!seats) break
      return (
        <span
          title='正在执行或等待工具回填的会话 / 最近生效的新会话上限。预热与空闲会话不占位。'
          className={
            seats.limit !== null && seats.occupied >= seats.limit
              ? 'text-(--status-caution)'
              : undefined
          }
        >
          {seats.occupied}/{seats.limit ?? '—'}
        </span>
      )
    }
    case 'tokens': {
      const week = weekUsage(row.usage)
      if (!week) break
      const info = [
        '本槽接口 · ' + week.label,
        '自 ' + terminalUsageTime(week.since_ms) + '（北京时间）',
        week.unknown_usage
          ? week.unknown_usage + ' 条用量不完整，仅合计已知值'
          : '',
        row.usage?.snapshot_ms
          ? '停机快照 ' + terminalUsageTime(row.usage.snapshot_ms)
          : '',
      ]
        .filter(Boolean)
        .join(' · ')
      return (
        <span title={info}>
          {number(week.tokens)}
          {week.unknown_usage && week.tokens !== null ? '*' : ''}
        </span>
      )
    }
    case 'spend':
    case 'perReq':
      return (
        <span
          className='ve-3'
          title='原生订阅未提供实际扣费。单次参考价可在请求日志查看。'
        >
          —
        </span>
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
