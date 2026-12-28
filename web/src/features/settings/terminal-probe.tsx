import { useState } from 'react'
import {
  useIsFetching,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { fmtResetClock } from '@/lib/fable-status'
import { fmtExpiresAt } from '@/lib/format'
import { useNow } from '@/hooks/use-now'
import { Button } from '@/components/ui/button'
import { probeNativeSlots } from '@/features/fleet/terminal-probe'
import {
  canCheckQuota,
  failedQuota,
  probeKey,
  quotaCacheNotice,
  quotaLabel,
  quotaProbeNotice,
  quotaWindows,
  terminalQuotaOptions,
} from '@/features/vm/terminal-quota'
import {
  isTerminalPanel,
  terminalClusterWarning,
  useTerminalSlots,
  type TerminalSlot,
} from '@/features/vm/terminal-slots'
import { quotaReading } from '@/features/vm/vm-brief-model'
import { GroupCard } from './fields'

export function TerminalQuotaProbe() {
  return isTerminalPanel() ? <QuotaList /> : null
}

function QuotaList() {
  const { slots, pending, failed, clusterUnavailable } = useTerminalSlots()
  const ready = slots?.filter(canCheckQuota) ?? []
  const [shown, show] = useState(6)
  const client = useQueryClient()
  const run = useMutation({
    networkMode: 'always',
    retry: false,
    gcTime: 0,
    mutationFn: (slot?: TerminalSlot) =>
      probeNativeSlots(client, slot ? [slot] : ready),
  })
  const items = run.data?.items
  return (
    <div className='set-sheet mb-3'>
      <GroupCard
        title='原生 Claude Code 订阅额度'
        note={
          quotaCacheNotice +
          '点击刷新可立即探测。' +
          quotaProbeNotice +
          '下方的健康探测只检查传统 VM 模型。'
        }
      >
        {pending ? (
          <p role='status' className='set-hint'>
            正在读取原生槽…
          </p>
        ) : failed ? (
          <p role='alert' className='set-error'>
            无法读取原生槽，请检查控制器连接。
          </p>
        ) : !ready.length && !clusterUnavailable ? (
          <p className='set-hint'>暂无运行中的原生槽。</p>
        ) : null}
        {clusterUnavailable && (
          <p role='alert' className='set-hint'>
            {terminalClusterWarning}
          </p>
        )}
        {ready.length ? (
          <>
            <div className='set-row'>
              <div className='set-row-text'>
                <span className='set-label'>运行中 {ready.length} 台</span>
                {items && (
                  <p role='status' className='set-hint'>
                    上次刷新 {items.filter((item) => item.ok).length} /{' '}
                    {items.length} 台成功
                  </p>
                )}
                {run.isError && (
                  <p role='alert' className='set-error'>
                    额度刷新未完成，请核对管理员权限和槽位状态。
                  </p>
                )}
              </div>
              <Button
                type='button'
                variant='outline'
                disabled={run.isPending}
                loading={run.isPending && !run.variables}
                onClick={() => run.mutate(undefined)}
              >
                刷新全部额度
              </Button>
            </div>
            <ul className='set-list'>
              {ready.slice(0, shown).map((slot) => (
                <QuotaRow
                  key={slot.id}
                  slot={slot}
                  disabled={run.isPending}
                  onRefresh={() => run.mutate(slot)}
                />
              ))}
            </ul>
            {shown < ready.length && (
              <Button
                type='button'
                variant='ghost'
                size='sm'
                onClick={() => show(shown + 6)}
              >
                显示更多槽位（剩余 {ready.length - shown} 台）
              </Button>
            )}
          </>
        ) : null}
      </GroupCard>
    </div>
  )
}

function QuotaRow({
  slot,
  disabled,
  onRefresh,
}: {
  slot: TerminalSlot
  disabled: boolean
  onRefresh: () => void
}) {
  const now = useNow()
  const busy = useIsFetching({ queryKey: probeKey(slot), exact: true }) > 0
  const cached = useQuery(terminalQuotaOptions(slot, !busy))
  const quota = cached.isError ? failedQuota(cached.error) : cached.data
  const windows = quotaWindows(slot, quota, now).map(quotaReading)
  const known = windows.some((w) => w.left != null)
  const note = known ? null : windows[0]?.note
  const state = busy
    ? '正在探测…'
    : cached.isPending
      ? '正在读取…'
      : (note ?? quotaLabel(quota, now))
  return (
    <li>
      <div className='min-w-0'>
        <span className='set-label'>{slot.name}</span>
        <p className='set-hint'>
          {slot.id}
          {quota?.checked_at_ms
            ? ' · ' + fmtExpiresAt(quota.checked_at_ms)
            : ''}
        </p>
        <div className='mt-1 flex flex-wrap gap-x-4 text-sm tabular-nums'>
          {windows.map((w) => (
            <span
              key={w.key}
              title={
                w.note ??
                (w.reset ? '重置于 ' + fmtResetClock(w.reset) : undefined)
              }
            >
              {w.key === '5h' ? '5 小时剩余' : '7 天剩余'}{' '}
              <b>{w.left == null ? '—' : Number(w.left.toFixed(1)) + '%'}</b>
            </span>
          ))}
        </div>
      </div>
      <span className='set-list-end'>
        <span
          role='status'
          title={
            quota?.status === 'unavailable' ? '暂不可用，请稍后重试' : undefined
          }
          className='set-status'
          data-tone={
            busy || !quota || quota.status === 'empty'
              ? undefined
              : known
                ? 'ok'
                : 'warn'
          }
        >
          {state}
        </span>
        <Button
          type='button'
          size='icon'
          variant='ghost'
          title={quotaProbeNotice}
          disabled={disabled || busy}
          loading={busy}
          aria-label={'刷新额度 ' + slot.name}
          onClick={onRefresh}
        >
          <RefreshCw aria-hidden />
        </Button>
      </span>
    </li>
  )
}
