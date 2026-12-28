import { terminalUsageTime } from './terminal-day'
import {
  terminalWindow,
  type TerminalSummary,
  type TerminalWindow,
  type TerminalWindowCounts,
  type TerminalWindowModel,
} from './terminal-summary'

const labels = {
  subscription: '订阅周',
  rolling_7d: '滚动 7 天',
  rolling_30d: '滚动 30 天',
} as const

const buckets = [
  ['input_tokens', '未缓存输入'],
  ['cache_read_input_tokens', '缓存读'],
  ['cache_creation_input_tokens', '缓存写'],
  ['output_tokens', '输出'],
] as const

function number(n: number) {
  return n.toLocaleString('zh-CN')
}

function WindowCounts({ row }: { row: TerminalWindowCounts }) {
  const count = (n: number) => (row.unknown_usage && n === 0 ? '—' : number(n))
  return (
    <>
      <div className='flex flex-wrap items-baseline gap-x-3 gap-y-1 text-xs tabular-nums'>
        <span>{number(row.requests)} 次请求</span>
        <span className='font-semibold'>
          {row.unknown_usage ? '已知 ' : ''}
          {count(row.total_tokens)} Token
        </span>
        {row.unknown_usage > 0 && (
          <span className='text-(--status-caution)'>
            {number(row.unknown_usage)} 条用量不完整
          </span>
        )}
      </div>
      <dl className='grid grid-cols-2 gap-2 text-xs tabular-nums sm:grid-cols-4'>
        {buckets.map(([key, label]) => (
          <div key={key} className='min-w-0'>
            <dt className='text-muted-foreground'>{label}</dt>
            <dd className='mt-1 wrap-anywhere'>{count(row[key])}</dd>
          </div>
        ))}
      </dl>
    </>
  )
}

function modelName(row: TerminalWindowModel) {
  if (row.kind === 'reported') return row.reported_model
  return row.kind === 'other' ? '其他已上报模型' : '未上报模型'
}

function WindowCard({ row }: { row: TerminalWindow }) {
  const period = labels[row.basis]
  return (
    <section
      aria-label={period}
      className='min-w-0 space-y-3 rounded-xl border bg-card p-3.5'
    >
      <header className='flex flex-wrap items-baseline justify-between gap-1'>
        <h4 className='text-sm font-semibold'>{period}</h4>
        <span className='text-xs text-muted-foreground'>
          自 {terminalUsageTime(row.since_ms)} 起
        </span>
      </header>
      <WindowCounts row={row} />
      {row.requests === 0 ? (
        <p className='text-xs text-muted-foreground'>此时段暂无请求。</p>
      ) : row.models?.length ? (
        <details className='border-t pt-2'>
          <summary className='cursor-pointer text-xs font-medium'>
            按模型查看 · {row.models.length} 组
          </summary>
          <ul className='divide-y'>
            {row.models.map((model) => (
              <li
                className='space-y-2 py-3 last:pb-0'
                key={model.reported_model ?? model.kind}
              >
                <bdi className='block font-mono text-xs wrap-anywhere'>
                  {modelName(model)}
                </bdi>
                <WindowCounts row={model} />
              </li>
            ))}
          </ul>
        </details>
      ) : (
        <p className='text-xs text-muted-foreground'>暂无可核对的模型分组。</p>
      )}
    </section>
  )
}

export function TerminalWindowsPanel({
  report,
  online,
}: {
  report: Pick<TerminalSummary, 'windows' | 'snapshot_ms'>
  online: boolean
}) {
  const week = terminalWindow(report, 'week')
  const month = terminalWindow(report, 'month')
  const stamp = report.snapshot_ms ? terminalUsageTime(report.snapshot_ms) : '—'
  return (
    <section aria-label='本槽接口用量' className='space-y-2'>
      <div className='flex flex-wrap items-baseline justify-between gap-1'>
        <h3 className='text-sm font-semibold'>本槽接口用量</h3>
        {!online && (
          <span className='text-xs text-muted-foreground'>
            {stamp === '—' ? '停机快照时间未知' : '停机快照 · 截至 ' + stamp}
          </span>
        )}
      </div>
      <p className='text-xs text-muted-foreground'>
        按北京时间显示。仅统计本槽经过接口的请求，可能跨多次登录。当前账号的完整用量请查看订阅额度。
      </p>
      {week || month ? (
        <div className='grid gap-3 xl:grid-cols-2'>
          {week ? (
            <WindowCard row={week} />
          ) : (
            <p className='text-xs text-muted-foreground'>暂无周用量。</p>
          )}
          {month ? (
            <WindowCard row={month} />
          ) : (
            <p className='text-xs text-muted-foreground'>暂无近 30 天用量。</p>
          )}
        </div>
      ) : (
        <p className='text-xs text-muted-foreground'>
          {online ? '暂未获取分时段用量。' : '此次快照未提供分时段用量。'}
        </p>
      )}
      {week?.unknown_usage || month?.unknown_usage ? (
        <p className='text-xs text-muted-foreground'>
          用量不完整时只合计已上报的 Token。无法确认是否为零的项目显示为 —。
        </p>
      ) : null}
    </section>
  )
}
