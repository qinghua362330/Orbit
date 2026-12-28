import type { OrbitTiming } from '@/types/panel-usage-logs'
import { Gauge } from 'lucide-react'
import { formatDuration } from '@/lib/usage-format'

type Measurement = [string, number | undefined]

function observed(ms: number | undefined): ms is number {
  return ms != null && Number.isFinite(ms) && ms >= 0
}

// The slot does not record first_ms for structured replies held until commit.
// Only an observed, unbuffered Messages stream can use message_start as a
// proxy for when the slot sent its headers. This is a residual, never an RTT.
function relayEstimate(t: OrbitTiming): number | undefined {
  if (
    !observed(t.workerMs) ||
    !observed(t.slotIntakeMs) ||
    !observed(t.slotStartMs) ||
    !observed(t.slotFirstMs) ||
    t.slotFirstMs < t.slotStartMs ||
    !observed(t.firstEventMs) ||
    !observed(t.firstTextMs) ||
    t.firstTextMs < t.firstEventMs
  )
    return
  const remaining = t.workerMs - t.slotIntakeMs - t.slotStartMs
  return remaining >= 0 ? remaining : undefined
}

function TimingGroup({ title, rows }: { title: string; rows: Measurement[] }) {
  return (
    <div className='rounded-lg border bg-card'>
      <h5 className='border-b px-4 py-2 text-sm font-medium'>{title}</h5>
      <dl className='divide-y'>
        {rows.map(([label, ms]) => (
          <div
            key={label}
            className='flex items-center justify-between gap-2 px-4 py-2 text-sm'
          >
            <dt className='text-muted-foreground'>{label}</dt>
            <dd
              className='font-mono font-medium whitespace-nowrap'
              title={observed(ms) ? `${ms}ms` : undefined}
            >
              {observed(ms) ? formatDuration(ms) : '未观测'}
            </dd>
          </div>
        ))}
      </dl>
    </div>
  )
}

export function OrbitTimingDetails({
  timing: t,
  attempt,
  messagesStream,
}: {
  timing: OrbitTiming
  attempt?: number
  messagesStream: boolean
}) {
  const relayMs = messagesStream ? relayEstimate(t) : undefined
  const cache =
    t.egressCached === 1
      ? '（复用已就绪结果）'
      : t.egressCached === 0
        ? '（后台首次就绪）'
        : ''
  const stages: Measurement[] = [
    ['凭证初检与读取请求体', t.bodyMs],
    ['解压与准入', t.admissionMs],
    ['网关排队', t.queueMs],
    ['模型权限检查', t.policyMs],
    [`出口检查等待${cache}`, t.egressMs],
    ['额度预留', t.reserveMs],
    ['槽往返至响应头', t.workerMs],
  ]
  if (
    observed(t.headersMs) &&
    observed(t.firstEventMs) &&
    t.firstEventMs >= t.headersMs
  ) {
    stages.push(['响应头至首事件', t.firstEventMs - t.headersMs])
  }
  if (
    observed(t.firstEventMs) &&
    observed(t.firstTextMs) &&
    t.firstTextMs >= t.firstEventMs
  ) {
    stages.push(['首事件至首字', t.firstTextMs - t.firstEventMs])
  }
  const egress: Measurement[] = [
    ['本机读取槽绑定', t.egressBindingMs],
    ['代理出口 IP 查询', t.egressProxyMs],
    ['宿主出口 IP 查询', t.egressHostMs],
  ]
  const details = egress.filter(([, ms]) => observed(ms))
  const slot: Measurement[] = [
    ['接收与分配', t.slotIntakeMs],
    ['分配后至派发', t.slotDispatchMs],
    ['分配后至 CLI 初始化', t.slotCliInitMs],
    ['分配后至首事件', t.slotStartMs],
    ['分配后至首个内容块', t.slotBlockMs],
    ['分配后至首字', t.slotFirstMs],
  ]
  const slotRows = slot.filter(([, ms]) => observed(ms))

  return (
    <section className='space-y-2'>
      <div className='flex flex-wrap items-center justify-between gap-2'>
        <h4 className='flex items-center gap-2 text-sm font-semibold'>
          <Gauge className='h-4 w-4 text-purple-600' />
          原生槽延迟分解{attempt != null ? ` · 第 ${attempt} 次尝试` : ''}
        </h4>
        {observed(t.requestBytes) && Number.isSafeInteger(t.requestBytes) ? (
          <span className='text-xs text-muted-foreground'>
            解压后请求体 {t.requestBytes.toLocaleString()} B
          </span>
        ) : null}
      </div>
      <div className='grid items-start gap-3 sm:grid-cols-2'>
        <div className='space-y-3'>
          <TimingGroup title='网关各阶段耗时' rows={stages} />
          {details.length > 0 ? (
            <div className='space-y-1'>
              <TimingGroup title='最近后台出口检查' rows={details} />
              <p className='text-xs text-muted-foreground'>
                后台查询独立运行，可能早于本次请求。这里的耗时不计入本次对话。
              </p>
            </div>
          ) : null}
        </div>
        <div className='space-y-3'>
          <TimingGroup
            title='从网关入口起算'
            rows={[
              ['收到响应头', t.headersMs],
              ['收到首事件', t.firstEventMs],
              ['收到首字', t.firstTextMs],
              ['请求完成', t.completeMs],
            ]}
          />
          {slotRows.length > 0 ? (
            <TimingGroup title='槽内计时' rows={slotRows} />
          ) : null}
        </div>
      </div>
      {relayMs != null ? (
        <p className='text-xs text-muted-foreground'>
          扣除槽内接收、分配和首事件等待，槽往返剩余约 {formatDuration(relayMs)}
          ，含控制器、转发、传输和缓冲。
        </p>
      ) : null}
      <p className='text-xs text-muted-foreground'>
        槽往返已包含返回响应头前的槽内处理，不能再加上槽内耗时。
        网关收到请求头后开始计时。客户端准备、完整上传、回程与渲染需在客户端测量。
      </p>
    </section>
  )
}
