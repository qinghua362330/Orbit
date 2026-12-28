import { useRef, useState, type Ref } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { useTerminalCommand } from './terminal-commands'
import { terminalUsageTime, useTerminalDay } from './terminal-day'
import { TerminalDispatch } from './terminal-dispatch'
import type { ProbeTarget } from './terminal-history'
import { currentDispatch } from './terminal-live'
import { TerminalProcessPool } from './terminal-process-pool'
import { syncQuotaAfterActivity } from './terminal-quota'
import {
  isReceipt,
  receiptOptions,
  selectUsage,
  type UsageCounters,
  type UsageRow,
} from './terminal-receipt'
import { TerminalSessionList } from './terminal-session-list'
import { terminalPath, type TerminalSlot } from './terminal-slots'
import {
  checkUsageReport,
  terminalUsageScope,
  type TerminalHistory,
  type TerminalQueue,
  type TerminalSession,
  type TerminalSummary,
  type TerminalWindows,
} from './terminal-summary'
import { TerminalWindowsPanel } from './terminal-windows'

type Totals = UsageCounters & {
  requests: number
  errors: number
  cancelled?: number
  reused: number
  unknown_usage: number
  p50_first_ms: number | null
  cache_hit_rate: number | null
}
const statuses = { ok: '完成', tool: '工具', error: '失败', cancelled: '取消' }
const usageColumns = [
  ['input_tokens', '未缓存输入', ''],
  ['cache_read_input_tokens', '缓存读', ''],
  ['cache_creation_input_tokens', '缓存写', ''],
  ['output_tokens', '输出', ''],
  ['first_ms', '槽内首字', ' ms'],
  ['elapsed_ms', '槽内耗时', ' ms'],
] as const
type Report = {
  dispatch?: TerminalSummary['dispatch']
  today: Totals
  totals: Totals
  record_errors?: number
  snapshot_ms?: number
  sessions?: TerminalSession[]
  history?: TerminalHistory
  queue?: TerminalQueue
  process_pool?: unknown
  windows?: TerminalWindows
  recent: UsageRow[]
}

function fmt(value: number | null | undefined, suffix = '') {
  return value == null
    ? '—'
    : value.toLocaleString('zh-CN', { maximumFractionDigits: 1 }) + suffix
}

export function TerminalSlotUsage({
  vm,
  onResume,
  busy,
  active = true,
  allowDispatch,
}: {
  vm: TerminalSlot
  onResume?: (target: ProbeTarget) => void
  busy?: boolean
  active?: boolean
  /** 日志深链经过管理员及槽位来源核验，单独授权接单开关。 */
  allowDispatch?: boolean
}) {
  const [today, setToday] = useState(true)
  const [filter, setFilter] = useState('')
  const searchRef = useRef<HTMLInputElement>(null)
  function changeFilter(value: string) {
    setFilter(value)
    if (isReceipt(value.trim())) setToday(false)
  }
  function showUsage(requestId: string) {
    changeFilter(requestId)
    searchRef.current?.focus({ preventScroll: true })
    searchRef.current?.scrollIntoView({ block: 'center', inline: 'nearest' })
  }
  const online = vm.state === 'ready'
  const command = useTerminalCommand()
  const since = useTerminalDay()
  const root = terminalPath(vm.id)
  const query = useQuery({
    queryKey: [
      'panel',
      'terminal-usage',
      root,
      online,
      since,
      ...terminalUsageScope(vm),
    ],
    enabled: active,
    queryFn: async ({ signal, client }) => {
      if (online) {
        const report = await api<Report>(
          root + '/v1/overview?limit=50&since_ms=' + since,
          {
            signal,
          }
        )
        checkUsageReport(report, true)
        if (!signal.aborted) syncQuotaAfterActivity(client, vm, report?.today)
        return report
      }
      const snapshot = await api<{ report: Report | null }>(
        root + '/snapshot',
        { signal }
      )
      if (snapshot?.report !== null) checkUsageReport(snapshot?.report, true)
      return snapshot.report
    },
    staleTime: 0,
    retry: false,
    refetchInterval: online ? 5000 : false,
  })
  const report = query.data
  if (query.isPending)
    return (
      <p role='status'>
        {query.isPaused ? '当前离线，联网后读取用量。' : '正在读取用量…'}
      </p>
    )
  if (!report)
    return query.isError ? (
      <Button variant='outline' onClick={() => void query.refetch()}>
        读取失败，重试
      </Button>
    ) : (
      <p className='text-sm text-muted-foreground'>
        暂无离线记录，启动后可查看用量。
      </p>
    )
  // The mobile list enters this same view via 查看统计. Reuse its current
  // overview rather than opening a second subscription to the row summary.
  const dispatch =
    (allowDispatch ?? !!command) && active && !query.isPaused && !query.isError
      ? currentDispatch(vm, report)
      : null
  const stats = today ? report.today : report.totals
  const count = (n: number | null) =>
    stats.requests && stats.requests === stats.unknown_usage && !n
      ? '—'
      : fmt(n)
  const fields = [
    ['请求次数', fmt(stats.requests)],
    ['总 Token', count(stats.total_tokens)],
    [
      '缓存命中率',
      stats.cache_hit_rate == null ? '—' : fmt(100 * stats.cache_hit_rate, '%'),
    ],
    ['槽内首字中位数', fmt(stats.p50_first_ms, ' ms')],
    ['未缓存输入', count(stats.input_tokens)],
    ['缓存读', count(stats.cache_read_input_tokens)],
    ['缓存写', count(stats.cache_creation_input_tokens)],
    ['输出', count(stats.output_tokens)],
  ]
  return (
    <div className='space-y-4'>
      <div className='flex items-center justify-between'>
        <h3 className='font-semibold'>Token 用量</h3>
        <div className='ve-seg sm'>
          <button aria-pressed={today} onClick={() => setToday(true)}>
            今日
          </button>
          <button aria-pressed={!today} onClick={() => setToday(false)}>
            累计
          </button>
        </div>
      </div>
      {query.isError ? (
        <p role='alert'>更新失败，显示上次数据。</p>
      ) : query.isPaused ? (
        <p role='status'>当前离线，显示上次数据。</p>
      ) : null}
      {dispatch ? (
        <div className='flex flex-wrap items-center justify-between gap-2'>
          <h3 className='text-sm font-medium'>API 接单</h3>
          <TerminalDispatch slot={vm} current={dispatch} />
        </div>
      ) : null}
      {!online ? (
        <p className='text-xs text-muted-foreground'>
          {report.snapshot_ms && terminalUsageTime(report.snapshot_ms) !== '—'
            ? '离线记录 · 截至 ' +
              terminalUsageTime(report.snapshot_ms) +
              '（北京时间）'
            : '离线记录 · 快照时间未知'}
        </p>
      ) : null}
      {!online && report.history?.enabled ? (
        <section className='flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground tabular-nums'>
          <h3 className='text-sm font-semibold text-foreground'>会话恢复</h3>
          <span>已保存，可续聊 {fmt(report.history.saved)} 个</span>
          <span
            className={
              report.history.interrupted ? 'text-(--status-caution)' : undefined
            }
          >
            中断需核对 {fmt(report.history.interrupted)} 个
          </span>
          <span>累计恢复 {fmt(report.history.resumed)} 次</span>
        </section>
      ) : null}
      <dl className='grid grid-cols-2 gap-4 rounded-xl border p-4 md:grid-cols-4'>
        {fields.map(([label, value]) => (
          <div key={label}>
            <dt className='text-xs text-muted-foreground'>{label}</dt>
            <dd className='mt-1 text-lg font-semibold tabular-nums'>{value}</dd>
          </div>
        ))}
      </dl>
      <p className='text-xs text-muted-foreground'>
        今日用量按北京时间统计。
        {vm.mode === 'demo' ? '离线演示使用模拟计数。' : ''}
        {vm.mode === 'native'
          ? '只统计经过接口的请求，手动终端对话不计入。'
          : '这里包含槽内终端对话。总览和密钥页只统计网关请求。'}
        进程复用 {fmt(stats.reused)} 次，失败 {fmt(stats.errors)}{' '}
        次。缓存命中率按缓存读占全部输入计算。
        {stats.unknown_usage
          ? stats.unknown_usage + ' 条用量不完整，仅合计已知值。'
          : ''}
      </p>
      {online && vm.mode === 'native' ? (
        <TerminalProcessPool
          value={
            query.isError || query.isPaused ? undefined : report.process_pool
          }
        />
      ) : null}
      {vm.mode === 'native' ? (
        <TerminalWindowsPanel report={report} online={online} />
      ) : null}
      {online && (report.sessions || report.queue || report.history) ? (
        <TerminalSessionList
          id={vm.id}
          sessions={report.sessions ?? []}
          history={report.history}
          queue={report.queue}
          active={active}
          onResume={query.isError ? undefined : onResume}
          onUsage={showUsage}
          busy={busy}
        />
      ) : null}
      <TerminalRequestList
        report={report}
        root={root}
        online={online}
        active={active}
        since={today ? since : undefined}
        filter={filter}
        onFilter={changeFilter}
        searchRef={searchRef}
      />
    </div>
  )
}

export function TerminalRequestList({
  report,
  root,
  active,
  online,
  since,
  filter,
  onFilter,
  searchRef,
}: {
  report: Pick<Report, 'recent' | 'record_errors' | 'history'>
  root: string
  active: boolean
  online: boolean
  since?: number
  filter: string
  onFilter: (value: string) => void
  searchRef?: Ref<HTMLInputElement>
}) {
  const { matches, receipt, lookup } = selectUsage(
    report.recent,
    filter,
    since,
    active && online
  )
  const exact = useQuery(receiptOptions(root, lookup))
  const recent =
    lookup && exact.data?.row?.request_id === lookup
      ? [exact.data.row]
      : matches
  const warning =
    (report.record_errors ?? 0) > 0 ||
    (report.history?.errors ?? 0) > 0 ||
    (lookup && (exact.data?.errors ?? 0) > 0)
  return (
    <>
      {warning ? (
        <p role='alert' className='text-xs text-(--status-caution)'>
          用量或会话记录异常，请核对执行结果，勿重发请求。
        </p>
      ) : null}
      <div className='flex flex-wrap items-center justify-between gap-2'>
        <h3 className='text-sm font-semibold'>
          {lookup ? '单笔用量' : '最近请求 · ' + recent.length + ' 条'}
        </h3>
        <Input
          ref={searchRef}
          aria-label='按请求 ID 筛选最近记录'
          type='search'
          autoComplete='off'
          placeholder='按请求 ID 筛选最近记录'
          title={online ? '输入完整请求 ID 可跨天查询' : undefined}
          value={filter}
          maxLength={36}
          onChange={(event) => onFilter(event.target.value)}
          className='h-8 w-full font-mono text-xs sm:w-[22rem] md:text-xs'
        />
      </div>
      {lookup && exact.isPending ? (
        <p role='status' className='text-sm text-muted-foreground'>
          正在查询单笔用量…
        </p>
      ) : lookup && exact.isError ? (
        <Button
          variant='outline'
          size='sm'
          onClick={() => void exact.refetch()}
        >
          用量查询失败，重新查询
        </Button>
      ) : !recent.length ? (
        <p className='text-sm text-muted-foreground'>
          {lookup
            ? '未找到该请求的用量记录，请核对请求 ID。'
            : filter.trim()
              ? '最近记录中没有匹配的请求。'
              : '暂无请求记录。'}
        </p>
      ) : (
        <Table
          aria-label='请求用量'
          className='text-xs whitespace-nowrap tabular-nums max-sm:block'
        >
          <TableHeader className='max-sm:sr-only'>
            <TableRow>
              {[
                '北京时间 / 请求 ID',
                '接口',
                '状态',
                ...usageColumns.map(([, label]) => label),
              ].map((title) => (
                <TableHead key={title}>{title}</TableHead>
              ))}
            </TableRow>
          </TableHeader>
          <TableBody className='max-sm:block'>
            {recent.map((row) => (
              <TableRow
                key={row.request_id}
                className='max-sm:grid max-sm:grid-cols-4 max-sm:items-center max-sm:gap-x-2 max-sm:gap-y-2 max-sm:py-3 max-sm:first:pt-0 max-sm:[&>td]:min-w-0 max-sm:[&>td]:p-0 max-sm:[&>td]:wrap-anywhere max-sm:[&>td]:whitespace-normal'
              >
                <TableCell className='max-sm:col-span-2'>
                  {terminalUsageTime(row.created_ms, since != null && !receipt)}
                  <code
                    className='block text-[11px] text-muted-foreground'
                    title={row.request_id}
                  >
                    {row.request_id.slice(0, 12)}
                  </code>
                </TableCell>
                <TableCell>
                  {row.route === '/v1/chat/completions' ? (
                    <>
                      <span className='sm:hidden'>Chat</span>
                      <span className='max-sm:hidden'>chat/completions</span>
                    </>
                  ) : (
                    row.route.replace('/v1/', '')
                  )}
                </TableCell>
                <TableCell className='max-sm:text-end'>
                  {statuses[row.status]}
                </TableCell>
                {usageColumns.map(([field, label, unit]) => (
                  <TableCell
                    key={field}
                    data-label={label}
                    className={
                      'max-sm:before:block max-sm:before:text-[11px] max-sm:before:text-muted-foreground max-sm:before:content-[attr(data-label)]' +
                      (unit ? ' max-sm:col-span-2' : '')
                    }
                  >
                    {fmt(row[field], unit)}
                  </TableCell>
                ))}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </>
  )
}
