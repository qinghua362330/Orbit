import { useEffect, useEffectEvent, useRef, useState } from 'react'
import {
  isCancelledError,
  useIsFetching,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { toast } from 'sonner'
import { fmtCountdown } from '@/lib/format'
import { useNow } from '@/hooks/use-now'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import {
  canCheckQuota,
  failedQuota,
  needsQuotaProbe,
  probeKey,
  probeTerminalQuota,
  quotaExpired,
  quotaLabel,
  quotaLife,
  terminalQuotaOptions,
  type TerminalQuota,
} from './terminal-quota'
import { terminalStates, type TerminalSlot } from './terminal-slots'
import { UsageMeter, riskFg } from './usage-meter'

const labels = {
  five_hour: '5 小时',
  seven_day: '7 天',
  seven_day_sonnet: 'Sonnet 7 天',
  seven_day_opus: 'Opus 7 天',
} as const

function QuotaReadings({
  quota,
  now,
  compact,
}: {
  quota?: TerminalQuota
  now: number
  compact: boolean
}) {
  const old = quota && (quota.status !== 'ok' || quotaExpired(quota, now))
  const keys = (Object.keys(labels) as (keyof typeof labels)[]).filter(
    (key) =>
      key === 'five_hour' ||
      key === 'seven_day' ||
      (!compact && quota?.[key] != null)
  )
  return (
    <div className='grid grid-cols-2 gap-x-5 gap-y-3'>
      {keys.map((key) => {
        const sample = quota?.[key]
        const reset = sample?.resets_at && sample.resets_at * 1000
        const used = sample?.used_percentage
        return (
          <div className='min-w-0 space-y-1 text-xs tabular-nums' key={key}>
            <div className='flex flex-wrap items-baseline justify-between gap-1'>
              <span>{labels[key]}</span>
              {used == null ? (
                <span className='text-muted-foreground'>—</span>
              ) : (
                <span className={old ? 'text-muted-foreground' : riskFg(used)}>
                  {old ? '上次剩余 ' : '剩余 '}
                  <b>{Number((100 - used).toFixed(1))}%</b>
                </span>
              )}
            </div>
            {used != null && !old ? (
              <UsageMeter value={used} size='sm' />
            ) : null}
            {used != null ? (
              <div
                className='text-[11px] text-muted-foreground'
                title={
                  reset ? new Date(reset).toLocaleString('zh-CN') : undefined
                }
              >
                {'已用 ' + Number(used.toFixed(1)) + '% · '}
                {reset
                  ? reset > now
                    ? fmtCountdown(reset - now) + ' 后重置'
                    : '重置时间已过'
                  : '重置时间未知'}
              </div>
            ) : null}
          </div>
        )
      })}
    </div>
  )
}

export function TerminalQuotaCard({
  slot,
  active = true,
  compact = false,
  skipInitialProbe = false,
}: {
  slot: TerminalSlot
  active?: boolean
  compact?: boolean
  skipInitialProbe?: boolean
}) {
  const client = useQueryClient()
  const enabled = active && canCheckQuota(slot)
  const now = useNow(30_000, enabled)
  const probing = useIsFetching({ queryKey: probeKey(slot), exact: true }) > 0
  const cached = useQuery(terminalQuotaOptions(slot, enabled && !probing))
  const quota = cached.isError
    ? failedQuota(cached.error, cached.data)
    : cached.data
  const [periodic, setPeriodic] = useState(false)
  const visited = useRef(skipInitialProbe)
  const probe = () => {
    if (enabled && !probing)
      void probeTerminalQuota(client, slot).catch((error) => {
        if (!isCancelledError(error)) toast.error('探测未完成，请重试')
      })
  }
  const onProbe = useEffectEvent(() => {
    if (document.visibilityState === 'visible') probe()
  })
  // Only opening the selected usage tab can start an implicit probe. Overview
  // and list rows share the cached GET but do not wake a CLI.
  useEffect(() => {
    if (!enabled || compact) {
      visited.current = false
      return
    }
    if (visited.current) return
    if (probing) {
      visited.current = true
      return
    }
    if (cached.isFetching || cached.isPending) return
    visited.current = true
    if (!cached.isError && quota && needsQuotaProbe(quota, Date.now()))
      onProbe()
  }, [
    enabled,
    compact,
    probing,
    cached.isFetching,
    cached.isPending,
    cached.isError,
    quota,
  ])
  useEffect(() => {
    if (!enabled || compact || !periodic) return
    const timer = setInterval(() => onProbe(), quotaLife)
    return () => clearInterval(timer)
  }, [enabled, compact, periodic])
  if (slot.mode !== 'native') return null
  const ready = canCheckQuota(slot)
  const old = quota && (quota.status !== 'ok' || quotaExpired(quota, now))
  const info = !ready
    ? terminalStates[slot.state] + '，启动后可探测'
    : probing
      ? '正在探测…'
      : cached.isFetching && !quota
        ? '正在读取…'
        : quota?.status === 'signed_out'
          ? '未登录，请先完成 Claude Code 授权'
          : quota?.status === 'empty'
            ? '未探测，点击「探测用量」'
            : quota?.status === 'limited'
              ? '已限流，请稍后重试'
              : quotaLabel(quota, now)
  return (
    <section
      className={
        'space-y-3 ' + (compact ? 'px-4 py-3' : 'rounded-xl border p-4')
      }
      aria-label={slot.name + ' 订阅额度'}
    >
      <div className='flex flex-wrap items-center justify-between gap-2'>
        <div className='min-w-0'>
          <h3 className='text-sm font-semibold break-all'>
            {compact ? slot.name : 'Claude 订阅额度'}
          </h3>
          <p role='status' className='mt-0.5 text-xs text-muted-foreground'>
            {compact && slot.id + ' · '}
            <span
              className={
                old && !probing && ready && quota?.status !== 'empty'
                  ? 'text-[color:var(--status-warn)]'
                  : undefined
              }
            >
              {info}
            </span>
            {ready && quota?.checked_at_ms
              ? ' · ' + new Date(quota.checked_at_ms).toLocaleString('zh-CN')
              : ''}
          </p>
        </div>
        <Button
          type='button'
          variant='outline'
          size='sm'
          aria-label={'探测用量 ' + slot.name}
          title='查询官方订阅额度，不发送模型请求'
          disabled={!enabled || probing}
          loading={probing}
          onClick={probe}
        >
          <RefreshCw className='size-3.5' />
          探测用量
        </Button>
      </div>
      {ready && quota?.status !== 'signed_out' ? (
        <QuotaReadings quota={quota} now={now} compact={compact} />
      ) : null}
      {!compact ? (
        <div className='flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground'>
          <span>来自槽内 Claude Code，与下方 API Token 统计分开。</span>
          <label className='flex items-center gap-2'>
            <Switch
              disabled={!enabled}
              checked={periodic}
              onCheckedChange={setPeriodic}
              aria-label='在用量页每 5 分钟刷新'
            />
            在用量页每 5 分钟刷新
          </label>
        </div>
      ) : null}
    </section>
  )
}
