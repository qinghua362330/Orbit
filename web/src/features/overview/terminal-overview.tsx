import { Link } from '@tanstack/react-router'
import type { Dashboard } from '@/types/panel-overview'
import {
  Activity,
  ArrowDownToLine,
  ArrowUpFromLine,
  ChevronRight,
  Database,
} from 'lucide-react'
import { fmtNum } from '@/lib/format'
import { Card, CardContent } from '@/components/ui/card'
import { terminalModes, type TerminalSlot } from '@/features/vm/terminal-slots'
import { HealthDonut } from './health-gauge'
import { HostColumn } from './host-column'
import { KpiCard } from './kpi-card'

export function TerminalStatusLink({ slots }: { slots: TerminalSlot[] }) {
  const ready = slots.filter((s) => s.state === 'ready').length
  return (
    <Link
      to='/vm'
      className='inline-flex items-center gap-2 font-medium underline-offset-4 hover:underline'
    >
      Claude Code 终端{' '}
      <span className='tabular-nums'>
        {ready}/{slots.length} 运行中
      </span>
      <ChevronRight className='size-4' aria-hidden />
    </Link>
  )
}

/** The original account snapshot excludes PTY slots. Only the gateway log
 * totals cover all user API calls. Never sum them with the VM-local ledger. */
export function TerminalOverview({
  slots,
  dashboard,
}: {
  slots: TerminalSlot[]
  dashboard: Dashboard
}) {
  const running = slots.filter((s) => s.state === 'ready').length
  const pending = slots.filter(
    (s) => s.state === 'booting' || s.state === 'stopping'
  ).length
  const failed = slots.filter((s) => s.state === 'error').length
  const totals = dashboard.db_totals
  const hit = totals?.cache_hit_rate
  const hitPct = hit == null ? null : Math.round(hit * 1000) / 10
  const num = (value?: number | null) => (value == null ? '—' : fmtNum(value))
  return (
    <>
      <Card id='jump-ov-health' className='shadow-none'>
        <CardContent className='flex flex-wrap items-center gap-6 pt-6'>
          <HealthDonut
            score={
              slots.length ? Math.round((running * 100) / slots.length) : 0
            }
            label='运行率'
          />
          <div className='min-w-[min(100%,15rem)] flex-1 space-y-2.5'>
            <TerminalStatusLink slots={slots} />
            <div className='flex flex-wrap gap-2 text-xs text-muted-foreground'>
              {Object.entries(terminalModes).map(([mode, name]) => {
                const count = slots.filter((s) => s.mode === mode).length
                if (!count) return null
                return (
                  <span
                    key={mode}
                    className='rounded-md border bg-muted/30 px-2 py-1'
                  >
                    {name} · {count}
                  </span>
                )
              })}
              {slots.length === 0 && (
                <Link className='underline' to='/vm'>
                  创建第一个终端槽位
                </Link>
              )}
            </div>
            <div className='flex flex-wrap gap-3 text-xs text-muted-foreground tabular-nums'>
              <span>已停止 {slots.length - running - pending - failed}</span>
              {pending > 0 && <span>切换中 {pending}</span>}
              {failed > 0 && (
                <span className='text-destructive'>启动异常 {failed}</span>
              )}
              <span>当前连接 {slots.reduce((n, s) => n + s.active, 0)}</span>
            </div>
          </div>
          <HostColumn host={dashboard.host} />
        </CardContent>
      </Card>
      <div
        id='jump-ov-quota'
        className='grid grid-cols-2 gap-3 max-[359px]:grid-cols-1 xl:grid-cols-4'
      >
        <KpiCard
          icon={Activity}
          label='API 请求'
          value={num(totals?.requests)}
          hint='网关日志累计'
        />
        <KpiCard
          icon={ArrowDownToLine}
          label='未缓存输入'
          value={num(totals?.input_tokens)}
          hint='Token'
        />
        <KpiCard
          icon={ArrowUpFromLine}
          label='输出'
          value={num(totals?.output_tokens)}
          hint='Token'
        />
        <KpiCard
          icon={Database}
          label='缓存命中率'
          value={hitPct == null ? '—' : hitPct + '%'}
          hint={
            '读取 ' +
            num(totals?.cache_read_tokens) +
            ' / 写入 ' +
            num(totals?.cache_creation_tokens)
          }
          ringPct={hitPct}
          tone='good'
        />
      </div>
    </>
  )
}
