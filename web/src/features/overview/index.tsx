import { useMemo } from 'react'
import { useQueries, useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { VIEW_DESCRIPTIONS, VIEW_TITLES } from '@/config/nav'
import type { Dashboard, OpsWindow } from '@/types/panel-overview'
import type { Vm } from '@/types/panel-vm'
import {
  Activity,
  ChevronRight,
  Gauge,
  Server,
  ShieldCheck,
} from 'lucide-react'
import { fmtNum } from '@/lib/format'
import { poolQuota } from '@/lib/pool-quota'
import {
  MAIN_POOL_LABELS,
  MAIN_POOL_ORDER,
  accountUsable,
  healthScore,
  mainPoolCounts,
  vmBuckets,
  vmRunning,
} from '@/lib/vm-status'
import { useNow } from '@/hooks/use-now'
import { Card, CardContent } from '@/components/ui/card'
import { PageHeader } from '@/components/page-header'
import { QueryGate } from '@/components/query-gate'
import { meQueryOptions } from '@/features/auth/queries'
import { geminiInventoryOptions } from '@/features/import/gemini-operations'
import { JumpBar } from '@/features/mobile/jump-bar'
import { ErrorCollectionSummary } from '@/features/overview/error-collection-summary'
import {
  HealthBar,
  HealthDonut,
  HealthLegend,
} from '@/features/overview/health-gauge'
import { HostColumn } from '@/features/overview/host-column'
import { KpiCard } from '@/features/overview/kpi-card'
import { OverviewSkeleton } from '@/features/overview/overview-skeleton'
import { PoolQuota } from '@/features/overview/pool-quota'
import { dashboardQueryOptions } from '@/features/overview/queries'
import { TrafficOps } from '@/features/overview/traffic-ops'
import { geminiSlot } from '@/features/vm/gemini-slot'
import {
  quotaWindows,
  terminalQuotaOptions,
} from '@/features/vm/terminal-quota'
import {
  terminalClusterWarning,
  type TerminalSlot,
  useTerminalSlots,
} from '@/features/vm/terminal-slots'
import { terminalVm } from '@/features/vm/terminal-vm'
import { TerminalStatusLink } from './terminal-overview'

type AlertTone = 'caution' | 'warn' | 'bad'
type AlertTarget = '/import' | '/logs' | '/vm'

const EMPTY_VMS: Vm[] = []
const kpiSub = (text: React.ReactNode) => (
  <small className='ml-1 text-[13px] font-medium text-muted-foreground'>
    {text}
  </small>
)

const JUMPS = [
  { id: 'jump-ov-health', label: '健康' },
  { id: 'jump-ov-quota', label: '额度' },
  { id: 'jump-ov-traffic', label: '服务质量' },
  { id: 'jump-ov-errors', label: '错误' },
]

function FiveHourKpi({ peak5, hint }: { peak5: number | null; hint: string }) {
  return (
    <KpiCard
      icon={Gauge}
      label='5h 额度使用率'
      hint={hint}
      value={
        peak5 == null ? (
          '—'
        ) : (
          <>
            {peak5.toFixed(0)}
            {kpiSub('%')}
          </>
        )
      }
      ringPct={peak5}
    />
  )
}

function NativeFiveHourKpi({
  slots,
  accountPeak,
  now,
}: {
  slots: TerminalSlot[]
  accountPeak: number | null
  now: number
}) {
  // Only observe cached reads. Visible cards in PoolQuota request snapshots.
  const quota = useQueries({
    queries: slots.map((slot) => terminalQuotaOptions(slot, false)),
  })
  const peaks = slots.flatMap((slot, i) => {
    if (quota[i].isError) return []
    const used = quotaWindows(slot, quota[i].data, now)[0].pct
    return used == null ? [] : [used]
  })
  if (accountPeak != null) peaks.push(accountPeak)
  return (
    <FiveHourKpi
      peak5={peaks.length ? Math.max(...peaks) : null}
      hint={
        peaks.length
          ? '取有效读数中的最高值'
          : slots.some((slot) => slot.state === 'ready')
            ? '请先探测原生槽用量'
            : '启动原生槽后可探测'
      }
    />
  )
}

export function OverviewPage() {
  const dash = useQuery(dashboardQueryOptions())
  const me = useQuery(meQueryOptions())
  const { slots: terminalSlots, clusterUnavailable } = useTerminalSlots()
  const isAdmin = me.data?.role === 'admin'
  const gemini = useQuery({
    ...geminiInventoryOptions(),
    enabled: isAdmin,
    // 总览页只需与 dashboard 一致的 staleTime 驱动，无需 1.5s/5s 高频轮询。
    refetchInterval: false,
  })
  const d = dash.data || {}
  const accounts = d.vms ?? EMPTY_VMS
  const vms = useMemo(
    () =>
      terminalSlots?.length
        ? [...accounts, ...terminalSlots.map((slot) => terminalVm(slot))]
        : accounts,
    [accounts, terminalSlots]
  )
  const summary = (d.summary || {}) as Record<string, unknown>
  const { running, withToken } = useMemo(() => {
    let running = 0
    let withToken = 0
    for (const v of vms) {
      if (vmRunning(v)) running += 1
      if (v.has_token) withToken += 1
    }
    return { running, withToken }
  }, [vms])
  const available = vms.filter((v) => v.has_token && accountUsable(v)).length
  const totals = terminalSlots?.length ? d.db_totals : undefined
  // 后端查询失败时这些字段为 null，显示「—」，不当成 0。
  const usageKnown = [
    summary.requests,
    summary.tokens_in,
    summary.tokens_out,
  ].every((v) => v != null)
  const segs5 = poolQuota(accounts).windows[0].segs
  const peak5 = segs5.some((s) => s.probed) ? segs5[0].usedPct : null
  const buckets = vmBuckets(vms)
  const geminiSlots: Vm[] =
    isAdmin && gemini.data?.available
      ? gemini.data.environments.map((environment) =>
          geminiSlot(environment, gemini.data)
        )
      : EMPTY_VMS
  const terminalOnly = !!terminalSlots?.length && !accounts.length
  const poolCounts = mainPoolCounts([...vms, ...geminiSlots])
  // Google 环境另查且仅管理员可查；没查到时不能显示成 0 个。
  const googleUnknown = !isAdmin
    ? '仅管理员可见'
    : gemini.data?.available
      ? null
      : '暂无数据'
  const now = useNow()
  const native = terminalSlots?.filter((s) => s.mode === 'native') ?? []
  const accountPeak = terminalOnly ? null : peak5
  const score = healthScore(vms)
  const fableCool = vms.filter(
    (v) => v.fable_cooldown_until && Number(v.fable_cooldown_until) > now
  ).length
  const cachePct =
    summary.cache_hit_rate != null ? Number(summary.cache_hit_rate) * 100 : null

  const usage = terminalSlots?.length ? gatewayUsage(totals) : null

  // `/api/panel/dashboard` 已返回近 1 小时 `ops` 与 `muted_error_classes`，避免重复拉取 `/request-logs/stats`。
  const ops: OpsWindow | null = d.ops ?? null
  const opsSince = Date.parse(ops?.since ?? '') || undefined
  const serverMuted = d.muted_error_classes

  const alerts: {
    t: string
    to: AlertTarget
    tone: AlertTone
  }[] = []
  if (available === 0 && withToken)
    alerts.push({ t: '无可用账号', to: '/import', tone: 'bad' })
  if (accounts.length > 0 && withToken === 0)
    alerts.push({ t: '无凭证', to: '/import', tone: 'bad' })
  if (fableCool > 0)
    alerts.push({
      t: `Fable 冷却 ${fableCool}`,
      to: '/vm',
      tone: 'caution',
    })
  if (ops?.errors == null)
    alerts.push({ t: '近 1 小时错误数暂不可用', to: '/logs', tone: 'caution' })
  else if (ops.errors > 0)
    alerts.push({
      t: `近 1 小时错误 ${fmtNum(ops.errors)}（不含限流与鉴权）`,
      to: '/logs',
      tone: 'bad',
    })

  return (
    <PageHeader
      title={VIEW_TITLES.overview}
      description={VIEW_DESCRIPTIONS.overview}
    >
      <QueryGate
        loading={dash.isLoading}
        error={dash.error || (d.error ? new Error(d.error) : null)}
        onRetry={() => void dash.refetch()}
        skeleton={<OverviewSkeleton />}
      >
        {clusterUnavailable && (
          <p role='alert' className='py-2 text-sm text-destructive'>
            {terminalClusterWarning}
          </p>
        )}
        <JumpBar items={JUMPS} />
        <div className='space-y-3'>
          <Card id='jump-ov-health' className='shadow-none'>
            <CardContent className='flex flex-wrap items-center gap-6 pt-6'>
              <HealthDonut score={score} label='健康' />
              <div className='min-w-[min(100%,15rem)] flex-1 space-y-2.5'>
                <HealthBar buckets={buckets} total={vms.length} />
                <HealthLegend buckets={buckets} />
                <div
                  className='flex flex-wrap items-center gap-2 text-[11.5px] text-muted-foreground'
                  aria-label='三主池二态汇总'
                >
                  {MAIN_POOL_ORDER.map((pool) => {
                    const pc = poolCounts[pool]
                    return (
                      <span
                        key={pool}
                        className='inline-flex items-center gap-1.5 rounded-md border bg-muted/30 px-2 py-0.5 tabular-nums'
                      >
                        <span className='font-medium text-foreground'>
                          {MAIN_POOL_LABELS[pool]}
                        </span>
                        {pool === 'google' && googleUnknown ? (
                          <span>{googleUnknown}</span>
                        ) : (
                          <>
                            <span className='text-[color:var(--status-ok)]'>
                              可用 {pc.available}
                              {pc.restricted > 0
                                ? `（含受限 ${pc.restricted}）`
                                : ''}
                            </span>
                            <span>·</span>
                            <span>不可用 {pc.unavailable}</span>
                          </>
                        )}
                      </span>
                    )
                  })}
                </div>
                <p className='text-[11px] text-muted-foreground'>
                  健康分与可用 / 不可用合计只算虚拟机槽位，不含 Google 环境
                </p>
                <div className='flex flex-wrap items-center gap-2'>
                  <span className='inline-flex items-center gap-1.5 rounded-full border bg-card px-3 py-1.5 text-[11.5px] text-muted-foreground'>
                    <span
                      className='block size-1.5 rounded-full'
                      style={{
                        background: summary.active_vm
                          ? 'var(--status-ok)'
                          : 'var(--status-none)',
                      }}
                    />
                    活跃{' '}
                    <span className='font-medium text-foreground'>
                      {String(summary.active_vm || '未指定')}
                    </span>
                  </span>
                  {terminalSlots && (
                    <TerminalStatusLink slots={terminalSlots} />
                  )}
                  {alerts.map((a) => (
                    <Link
                      key={a.t}
                      to={a.to}
                      search={
                        a.to === '/logs'
                          ? { failedOnly: true, startTime: opsSince }
                          : undefined
                      }
                      className='inline-flex items-center gap-1 rounded-full border px-2.5 py-1.5 text-xs font-medium transition-opacity hover:opacity-80 max-md:min-h-11 max-md:px-4'
                      style={{
                        color: `var(--status-${a.tone})`,
                        backgroundColor: `var(--status-${a.tone}-bg)`,
                        borderColor: `var(--status-${a.tone})`,
                      }}
                    >
                      {a.t}
                      <ChevronRight className='size-3 opacity-70' aria-hidden />
                    </Link>
                  ))}
                </div>
              </div>
              <HostColumn host={d.host} />
            </CardContent>
          </Card>

          <div id='jump-ov-quota'>
            <PoolQuota
              vms={accounts}
              terminalOnly={terminalOnly}
              terminals={native}
            />
          </div>

          <div className='grid grid-cols-2 gap-3 max-[359px]:grid-cols-1 xl:grid-cols-4'>
            <KpiCard
              icon={ShieldCheck}
              label='可用账号'
              value={
                terminalOnly ? (
                  '—'
                ) : (
                  <>
                    {available}
                    {kpiSub(`/ ${withToken}`)}
                  </>
                )
              }
              hint={
                terminalOnly ? '授权状态在槽位详情中查看' : '分母：有凭证的账号'
              }
              ringPct={
                terminalOnly
                  ? null
                  : withToken
                    ? (available / withToken) * 100
                    : 0
              }
              tone='good'
            />
            <KpiCard
              icon={Server}
              label='判定为运行的虚拟机'
              value={
                <>
                  {running}
                  {kpiSub(`/ ${vms.length}`)}
                </>
              }
              hint='分母：全部虚拟机'
              ringPct={vms.length ? (running / vms.length) * 100 : 0}
              tone='good'
            />
            {native.length ? (
              <NativeFiveHourKpi
                slots={native}
                accountPeak={accountPeak}
                now={now}
              />
            ) : (
              <FiveHourKpi
                peak5={accountPeak}
                hint={terminalOnly ? '当前模式不提供订阅额度' : '取账号最高值'}
              />
            )}
            <KpiCard
              icon={Activity}
              label={
                usage?.label ??
                `累计请求 · 缓存命中率 ${cachePct == null ? '—' : `${cachePct.toFixed(0)}%`}`
              }
              value={
                usage?.requests ?? (usageKnown ? fmtNum(summary.requests) : '—')
              }
              hint={
                usage?.hint ??
                (usageKnown
                  ? `累计输入 ${fmtNum(summary.tokens_in)} / 输出 ${fmtNum(summary.tokens_out)} Token，不含缓存读写`
                  : '累计用量暂不可用')
              }
              ringPct={usage ? usage.hitPct : cachePct}
              tone='good'
            />
          </div>

          <div id='jump-ov-traffic'>
            <TrafficOps ops={ops} showModels />
          </div>

          <div id='jump-ov-errors'>
            <ErrorCollectionSummary
              collection={ops?.error_collection}
              serverMuted={serverMuted}
              since={opsSince}
            />
          </div>
        </div>
      </QueryGate>
    </PageHeader>
  )
}

// 网关总量覆盖所有 API 调用。槽内交互记录会重叠，不能相加或当作订阅额度。
function gatewayUsage(totals: Dashboard['db_totals']) {
  const hit = totals?.cache_hit_rate
  const hitPct = hit == null ? null : Math.round(hit * 1000) / 10
  const num = (value?: number | null) => (value == null ? '—' : fmtNum(value))
  return {
    requests: num(totals?.requests),
    hitPct,
    label: `请求 · 缓存命中率 ${hitPct == null ? '—' : hitPct + '%'}`,
    hint: `输入 ${num(totals?.input_tokens)} / 输出 ${num(totals?.output_tokens)} Token · 读取 ${num(totals?.cache_read_tokens)} / 写入 ${num(totals?.cache_creation_tokens)}`,
  }
}
