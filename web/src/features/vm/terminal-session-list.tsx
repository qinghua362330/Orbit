import { useEffect, useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { CopyButton } from '@/components/copy-chip'
import {
  probeTarget,
  readSessionPage,
  resumeReason,
  SESSION_PAGE_SIZE,
  sessionPage,
  sessionStatus,
  type ProbeTarget,
  type SessionPage,
} from './terminal-history'
import { protocolByPath } from './terminal-probe-protocol'
import { isReceipt } from './terminal-receipt'
import {
  isConversation,
  type TerminalHistory,
  type TerminalQueue,
  type TerminalSession,
} from './terminal-summary'

type SessionProps = {
  id?: string
  sessions: TerminalSession[]
  history?: TerminalHistory
  queue?: TerminalQueue
  active?: boolean
  busy?: boolean
  onResume?: (target: ProbeTarget) => void
  onUsage?: (requestId: string) => void
}

function QueueStatus({ queue }: { queue: TerminalQueue }) {
  const { running, waiting, limit, capacity, rejected, timed_out, cancelled } =
    queue
  return (
    <div className='flex flex-wrap gap-x-4 gap-y-1 rounded-md bg-muted/50 px-3 py-2 tabular-nums'>
      <span>
        执行中{' '}
        <b className='text-foreground'>
          {running} / {limit}
        </b>
      </span>
      <span className={waiting ? 'text-(--status-caution)' : undefined}>
        排队{' '}
        <b>
          {waiting} / {capacity}
        </b>
      </span>
      <span>最长等待 {queue.timeout_ms / 1000} 秒</span>
      {queue.guest_limit != null && (
        <span title='网关先按 Key 和机器资源排队。槽内还会按订阅套餐和剩余额度判断能否接新会话。'>
          Key {queue.key_limit > 0 ? '上限 ' + queue.key_limit : '未单独限流'} ·{' '}
          {queue.guest_measured === 1 ? '槽内资源上限' : '槽内默认上限'}{' '}
          {queue.guest_limit}
        </span>
      )}
      {rejected || timed_out || cancelled ? (
        <span>
          本次启动以来，队满拒绝 {rejected} · 超时 {timed_out} · 取消{' '}
          {cancelled}
        </span>
      ) : null}
    </div>
  )
}

function SessionRow({
  session: s,
  onResume,
  onUsage,
  busy,
}: Pick<SessionProps, 'onResume' | 'onUsage' | 'busy'> & {
  session: TerminalSession
}) {
  const target = probeTarget(s)
  const reason = resumeReason(s)
  const receipt = s.last_request_id
  const protocol = protocolByPath(s.path)
  return (
    <li className='flex items-center gap-2 px-3 py-2'>
      <div className='min-w-0 flex-1 space-y-1'>
        <div className='flex flex-wrap items-center gap-x-2 gap-y-1'>
          <span className='max-w-full truncate font-medium text-foreground'>
            {s.name || s.id.slice(0, 8)}
          </span>
          <Badge
            variant='outline'
            className={
              s.state === 'interrupted' ? 'text-(--status-caution)' : undefined
            }
          >
            {sessionStatus(s)}
          </Badge>
        </div>
        <div className='flex flex-wrap gap-x-2 tabular-nums'>
          <code title={s.id}>{s.id.slice(0, 8)}</code>
          {protocol ? <span title={s.path}>{protocol[1]}</span> : null}
          <span className='max-w-full break-all'>{s.model}</span>
          <span>{s.turns} 轮</span>
          {s.pid ? <span>PID {s.pid}</span> : null}
          {s.resume_count ? <span>恢复 {s.resume_count} 次</span> : null}
          {s.last_use_ms ? (
            <span>
              {new Date(s.last_use_ms).toLocaleString('zh-CN', {
                month: 'numeric',
                day: 'numeric',
                hour: '2-digit',
                minute: '2-digit',
                hour12: false,
              })}
            </span>
          ) : null}
        </div>
        {reason ? <p className='break-words'>{reason}</p> : null}
      </div>
      <div className='flex shrink-0 items-center gap-2 max-sm:flex-col-reverse'>
        <CopyButton text={s.id} label='复制 X-Session-ID' />
        {onUsage &&
        s.state !== 'running' &&
        s.state !== 'starting' &&
        isReceipt(receipt) ? (
          <Button
            size='sm'
            variant='ghost'
            className='px-2 text-xs'
            aria-label={'查用量 ' + (s.name || s.id)}
            title='查看此会话最近一笔请求的用量'
            onClick={() => onUsage(receipt)}
          >
            查用量
          </Button>
        ) : null}
        {target && onResume ? (
          <Button
            size='sm'
            variant='outline'
            disabled={busy}
            aria-label={'继续对话 ' + (s.name || s.id)}
            onClick={() => onResume(target)}
          >
            继续对话
          </Button>
        ) : null}
      </div>
    </li>
  )
}

export function TerminalSessionList({
  id,
  sessions,
  history,
  queue,
  active = true,
  busy,
  onResume,
  onUsage,
}: SessionProps) {
  const standby = sessions.filter((s) => s.standby)
  const conversations = sessions.filter(isConversation)
  const total = history?.total ?? conversations.length
  const remote = !!id && total > conversations.length
  const [open, setOpen] = useState(false)
  const [search, setSearch] = useState('')
  const [index, setIndex] = useState(0)
  const [retry, setRetry] = useState(0)
  const [loaded, setLoaded] = useState<{ query: string; page?: SessionPage }>()
  const needle = search.trim()
  const query = JSON.stringify([id, needle, index, retry])

  // 仅在历史被截断且用户展开列表时，读取一页。筛选输入只保存在当前组件。
  useEffect(() => {
    if (!active || !open || !remote || !id) return
    const request = new AbortController()
    const refresh = async () => {
      try {
        if (document.visibilityState !== 'hidden') {
          const page = await readSessionPage(id, needle, index, request.signal)
          if (!request.signal.aborted) setLoaded({ query, page })
        }
      } catch {
        if (!request.signal.aborted) setLoaded({ query })
      }
      // 串行轮询。慢请求不会被下一次概览刷新取消。
      if (!request.signal.aborted) timer = setTimeout(refresh, 5000)
    }
    let timer = setTimeout(refresh, needle ? 250 : 0)
    return () => {
      clearTimeout(timer)
      request.abort()
    }
  }, [active, open, remote, id, needle, index, query])

  const current = loaded?.query === query ? loaded : undefined
  const page = remote
    ? current?.page
    : sessionPage(conversations, needle, index)
  const pages = Math.ceil((page?.total ?? 0) / SESSION_PAGE_SIZE)
  return (
    <section className='space-y-2 text-xs text-muted-foreground'>
      <div className='flex flex-wrap items-center gap-x-3 gap-y-1 tabular-nums'>
        <h3 className='text-sm font-semibold text-foreground'>后台终端</h3>
        <span>空白备用 {standby.length} 个</span>
        <span>会话 {total} 个</span>
        {history ? (
          <>
            {history.enabled === false ? (
              <span>未启用会话保存</span>
            ) : (
              <span>
                已保存 {history.saved} 个（其中已归档 {history.archived} 个）
              </span>
            )}
            <span>累计恢复 {history.resumed} 次</span>
            {history.waiting_tool ? (
              <span>等待工具 {history.waiting_tool}</span>
            ) : null}
            {history.interrupted ? (
              <span className='text-(--status-caution)'>
                中断待核对 {history.interrupted}
              </span>
            ) : null}
          </>
        ) : null}
      </div>
      {queue ? <QueueStatus queue={queue} /> : null}
      {standby.length ? (
        <div className='flex flex-wrap gap-2'>
          {standby.map((s) => (
            <Badge key={s.id} variant='secondary'>
              {s.warm && s.pid && s.state === 'idle' ? '预热可用' : '预热中'}
              {s.pid ? ' · PID ' + s.pid : ''}
            </Badge>
          ))}
        </div>
      ) : null}
      <p>
        新对话优先使用匹配的空白终端，自动预热不会向模型发送消息。续聊时传回{' '}
        <code>X-Session-ID</code>。
      </p>
      {total ? (
        <details
          className='rounded-lg border'
          onToggle={(e) => setOpen(e.currentTarget.open)}
        >
          <summary className='cursor-pointer px-3 py-2 font-medium text-foreground'>
            最近会话 · 按最后使用时间排序
          </summary>
          <div className='flex flex-wrap items-center justify-between gap-2 border-t px-3 py-2'>
            <Input
              type='search'
              aria-label='搜索会话名称或 ID'
              placeholder='搜索会话名称或 ID'
              autoComplete='off'
              maxLength={64}
              value={search}
              onChange={(e) => {
                setSearch(e.target.value)
                setIndex(0)
              }}
              className='h-8 w-full text-xs sm:w-64 md:text-xs'
            />
            <span>
              {busy
                ? '请等待当前消息发送完成。'
                : '选择会话后，点击发送才会调用模型。'}
            </span>
          </div>
          {!page ? (
            current ? (
              <Button
                size='sm'
                variant='ghost'
                onClick={() => setRetry(retry + 1)}
              >
                会话加载失败，重试
              </Button>
            ) : (
              <p className='px-3 py-2' role='status'>
                正在读取会话…
              </p>
            )
          ) : (
            <>
              <ul
                key={query}
                className='max-h-72 divide-y overflow-y-auto border-t'
              >
                {page.data.map((s) => (
                  <SessionRow
                    key={s.id}
                    session={s}
                    onResume={onResume}
                    onUsage={onUsage}
                    busy={busy}
                  />
                ))}
              </ul>
              {!page.data.length ? (
                <p className='px-3 py-2'>没有匹配的会话。</p>
              ) : null}
              {pages > 1 || index > 0 ? (
                <div className='flex flex-wrap items-center justify-end gap-2 border-t px-3 py-2 tabular-nums'>
                  <span className='me-auto'>{page.total} 条</span>
                  <Button
                    size='sm'
                    variant='outline'
                    disabled={index === 0}
                    onClick={() => setIndex(index - 1)}
                  >
                    上一页
                  </Button>
                  <span>
                    {index + 1} / {pages}
                  </span>
                  <Button
                    size='sm'
                    variant='outline'
                    disabled={!page.has_more}
                    onClick={() => setIndex(index + 1)}
                  >
                    下一页
                  </Button>
                </div>
              ) : null}
            </>
          )}
        </details>
      ) : null}
    </section>
  )
}
