import { useState, type RefObject } from 'react'
import { useQueries } from '@tanstack/react-query'
import {
  Cable,
  ChartNoAxesColumn,
  Play,
  Square,
  SquareTerminal,
  Search,
  Trash2,
} from 'lucide-react'
import { api } from '@/lib/api'
import { linuxTerminals, terminalKvm } from '@/lib/deployment'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { ConfirmDialog } from '@/components/confirm-dialog'
import {
  TerminalSlotDetails,
  type TerminalSection,
} from './terminal-slot-details'
import { TerminalSlotForm } from './terminal-slot-form'
import {
  recyclableTerminal,
  useRecycleTerminal,
  terminalIntegrity,
  terminalModes,
  terminalPath,
  terminalStatus,
  useTerminalWrite,
  type TerminalSlot,
} from './terminal-slots'
import './terminal-slots.css'
import {
  isConversation,
  matchesTerminal,
  terminalCount,
  terminalSummaryOptions,
  terminalTotals,
  type TerminalSummary,
} from './terminal-summary'
import { StateMark } from './vm-brief-parts'
import './vm-tree.css'
import { useCloseGuard } from './vm-write-guard'

const PAGE_SIZE = 12
const number = (value: number | null | undefined) =>
  value == null ? '—' : value.toLocaleString('zh-CN')

export function TerminalSlotList({
  slots,
  grid = false,
  standalone = false,
  searchRef,
}: {
  slots: TerminalSlot[]
  grid?: boolean
  standalone?: boolean
  searchRef?: RefObject<HTMLInputElement | null>
}) {
  const [opened, setOpened] = useState<{
    id: string
    section: TerminalSection
  } | null>(null)
  const [text, setText] = useState('')
  const [page, setPage] = useState(0)
  const [filter, setFilter] = useState<'all' | 'ready' | 'other'>('all')
  const shown = slots.find((item) => item.id === opened?.id)
  const running = slots.filter((vm) => vm.state === 'ready').length
  const hits = slots.filter(
    (vm) =>
      matchesTerminal(vm, text) &&
      (filter === 'all' || (vm.state === 'ready') === (filter === 'ready'))
  )
  const pages = Math.ceil(hits.length / PAGE_SIZE)
  const index = Math.min(page, Math.max(0, pages - 1))
  const rows = hits.slice(index * PAGE_SIZE, (index + 1) * PAGE_SIZE)
  const since = new Date().setHours(0, 0, 0, 0)
  const usage = useQueries({
    queries: rows.map((vm) => terminalSummaryOptions(vm, since, !!shown)),
  })
  const totals = terminalTotals(usage.map((entry) => entry.data))
  const errors = slots.filter((vm) => vm.state === 'error').length
  const working = slots.filter(
    (vm) => vm.state === 'booting' || vm.state === 'stopping'
  ).length
  const info = [
    rows.length < slots.length ? '当前页' : '全部',
    totals.measured + '/' + rows.length + ' 台上报',
    totals.partial ? '部分计数缺失' : '',
    rows.some((vm) => vm.mode === 'demo') ? '含模拟计数' : '',
  ]
    .filter(Boolean)
    .join(' · ')
  return (
    <section
      aria-label='Claude Code 终端'
      className='vm-ed ve-list terminal-list min-w-0'
    >
      {standalone && slots.length ? (
        <div className='ve-pos'>
          <section>
            <div className='ve-sh'>
              <h2>Claude Code 终端</h2>
              <span>{linuxTerminals ? 'Rust 终端' : '本机'}</span>
            </div>
            <p className='ve-say'>
              <span>
                <b>{slots.length}</b> 台，
              </span>
              <span className='normal'>
                <b>{running}</b> 台运行中
              </span>
            </p>
            <div aria-hidden className='ve-prop'>
              {running ? (
                <i className='ve-fill normal' style={{ flex: running }} />
              ) : null}
              {working ? (
                <i className='ve-fill restricted' style={{ flex: working }} />
              ) : null}
              {errors ? (
                <i className='ve-fill unavailable' style={{ flex: errors }} />
              ) : null}
              {slots.length > running + working + errors ? (
                <i
                  className='bg-muted'
                  style={{ flex: slots.length - running - working - errors }}
                />
              ) : null}
            </div>
            <p className='text-xs text-muted-foreground'>
              启停中 {working} · 已停止{' '}
              {slots.length - running - working - errors} · 异常 {errors}
            </p>
          </section>
          <section>
            <div className='ve-sh'>
              <h3>槽内今日请求</h3>
              <span>{info}</span>
            </div>
            <p className='ve-big'>
              {number(totals.requests)}
              <small>次</small>
            </p>
            <dl className='ve-kv ve-split'>
              <div>
                <dt>未缓存输入</dt>
                <dd>{number(totals.input)}</dd>
              </div>
              <div>
                <dt>输出</dt>
                <dd>{number(totals.output)}</dd>
              </div>
            </dl>
          </section>
          <section>
            <div className='ve-sh'>
              <h3>今日 Token</h3>
              <span>含缓存读写</span>
            </div>
            <p className='ve-big'>{number(totals.total)}</p>
            <dl className='ve-kv ve-split'>
              <div>
                <dt>缓存读</dt>
                <dd>{number(totals.read)}</dd>
              </div>
              <div>
                <dt>缓存写</dt>
                <dd>{number(totals.write)}</dd>
              </div>
            </dl>
          </section>
        </div>
      ) : null}
      {slots.length ? (
        <search aria-label='筛选终端槽位' className='ve-tool'>
          <div className='find'>
            <Search aria-hidden />
            <Input
              ref={searchRef}
              type='search'
              autoComplete='off'
              value={text}
              aria-label='搜索终端槽位'
              placeholder={
                terminalKvm
                  ? '搜索编号、名称、模型、环境'
                  : '搜索编号、名称、模型、版本'
              }
              onChange={(e) => {
                setText(e.target.value)
                setPage(0)
              }}
            />
            {searchRef ? <kbd>/</kbd> : null}
          </div>
          <div role='group' aria-label='终端状态' className='ve-seg'>
            {(
              [
                ['all', '全部', slots.length],
                ['ready', '运行中', running],
                ['other', '未运行', slots.length - running],
              ] as const
            ).map(([key, label, count]) => (
              <button
                key={key}
                type='button'
                aria-pressed={filter === key}
                onClick={() => {
                  setFilter(key)
                  setPage(0)
                }}
              >
                {label} {count}
              </button>
            ))}
          </div>
        </search>
      ) : null}
      {!slots.length ? (
        <div className='my-6 rounded-xl border border-dashed px-4 py-12 text-center'>
          <h2 className='font-semibold'>Claude Code 终端</h2>
          <p className='mt-2 text-sm text-muted-foreground'>
            点击「创建槽位」启动第一台独立终端。启动后可在这里查看会话、用量和
            API 接口。
          </p>
        </div>
      ) : !hits.length ? (
        <div className='py-8 text-center text-sm text-muted-foreground'>
          没有符合条件的终端槽位。
          <Button
            variant='link'
            onClick={() => {
              setText('')
              setPage(0)
              setFilter('all')
            }}
          >
            清除筛选
          </Button>
        </div>
      ) : (
        <div
          className={grid ? 've-tree' : undefined}
          data-detail={grid ? '' : undefined}
        >
          <div
            className={grid ? 've-sh' : 've-gh flex items-center gap-4 px-4'}
          >
            <h2>
              {standalone ? '终端槽位' : 'Claude Code 终端'}{' '}
              <small>{hits.length} 台</small>
            </h2>
            <span className='ms-auto text-xs text-muted-foreground'>
              今日用量
            </span>
          </div>
          <div
            role='list'
            className={grid ? 'tiles terminal-tiles' : undefined}
          >
            {rows.map((vm, i) => (
              <TerminalRow
                key={vm.id}
                vm={vm}
                grid={grid}
                report={usage[i].data}
                failed={usage[i].isError}
                last={i === rows.length - 1}
                open={(section) => setOpened({ id: vm.id, section })}
              />
            ))}
          </div>
          {pages > 1 ? (
            <div className='flex items-center justify-end gap-3 py-3 text-sm'>
              <Button
                size='sm'
                variant='outline'
                disabled={!index}
                onClick={() => setPage(index - 1)}
              >
                上一页
              </Button>
              <span>
                {index + 1} / {pages}
              </span>
              <Button
                size='sm'
                variant='outline'
                disabled={index + 1 === pages}
                onClick={() => setPage(index + 1)}
              >
                下一页
              </Button>
            </div>
          ) : null}
        </div>
      )}
      {shown && opened ? (
        <TerminalSlotDetails
          key={shown.id}
          vm={shown}
          section={opened.section}
          close={() => setOpened(null)}
        />
      ) : null}
    </section>
  )
}

function TerminalRow({
  vm,
  grid,
  report,
  failed,
  last,
  open,
}: {
  vm: TerminalSlot
  grid: boolean
  report: TerminalSummary | null | undefined
  failed: boolean
  last: boolean
  open: (section: TerminalSection) => void
}) {
  const [confirm, setConfirm] = useState(false)
  const guard = useCloseGuard(setConfirm)
  const ready = vm.state === 'ready'
  const start = vm.state === 'stopped' || vm.state === 'error'
  const write = useTerminalWrite(
    () =>
      api<TerminalSlot>(terminalPath(vm.id) + (start ? '/start' : '/stop'), {
        method: 'POST',
        body: JSON.stringify(start ? {} : { confirm: true }),
      }),
    () => setConfirm(false)
  )
  const [deleteOpen, setDeleteOpen] = useState(false)
  const guardDelete = useCloseGuard(setDeleteOpen)
  const recycle = useRecycleTerminal(vm, () => setDeleteOpen(false))
  const canDelete = recyclableTerminal(vm)
  const busy = write.isPending || recycle.isPending || vm.state === 'stopping'
  const state = ready
    ? 'normal'
    : vm.state === 'error'
      ? 'unavailable'
      : 'restricted'
  const integrity = terminalIntegrity(vm)
  const details = [
    terminalStatus(vm),
    integrity ? '原版启动校验通过' : vm.detail,
  ]
    .filter(Boolean)
    .join(' · ')
  const sessions = ready ? report?.sessions?.filter(isConversation) : undefined
  const executing = sessions?.filter((s) => s.state === 'running').length
  const note = failed
    ? '更新失败'
    : report?.snapshot_ms
      ? '离线记录 · ' +
        new Date(report.snapshot_ms).toLocaleString('zh-CN', { hour12: false })
      : null
  const stats = report?.today
  const counts = [
    ['今日请求', number(terminalCount(stats, 'requests'))],
    [
      '会话总数',
      number(ready ? (report?.history?.total ?? sessions?.length) : null),
    ],
    ['未缓存输入', number(terminalCount(stats, 'input_tokens'))],
    ['输出', number(terminalCount(stats, 'output_tokens'))],
    ['缓存读', number(terminalCount(stats, 'cache_read_input_tokens'))],
    ['缓存写', number(terminalCount(stats, 'cache_creation_input_tokens'))],
  ]
  return (
    <div
      role='listitem'
      data-terminal-slot={vm.id}
      data-last={last ? '' : undefined}
      data-state={state}
      data-manual={vm.state === 'stopped' ? '' : undefined}
      className={grid ? 've-tile terminal-tile' : 've-row terminal-row'}
      onClick={(event) => {
        if (
          !event.currentTarget.contains(event.target as Node) ||
          (event.target as Element).closest('button')
        )
          return
        if (!window.getSelection()?.toString())
          open(ready ? 'terminal' : 'usage')
      }}
    >
      <div className='ve-who min-w-0'>
        <StateMark state={state} />
        <div className='l1'>
          <button
            className='em ve-ell'
            title={vm.name}
            onClick={() => open(ready ? 'terminal' : 'usage')}
          >
            {vm.name}
          </button>
          <Badge variant='secondary'>{terminalModes[vm.mode]}</Badge>
        </div>
        <div className='l2'>
          <span className='ve-ell' title={details}>
            {details}
          </span>
        </div>
        <div className='l2'>
          <span className='ve-ell' title={vm.cli || undefined}>
            {vm.id} · {vm.model}
            {vm.cli ? ' · ' + vm.cli : ''}
          </span>
        </div>
        {vm.platform === 'kvm' && vm.state === 'booting' && (
          <div className='l2' role='status'>
            虚拟机启动可能需要几分钟。
          </div>
        )}
        {note ? <div className='l2'>{note}</div> : null}
      </div>
      <dl className='terminal-counts'>
        {counts.map(([label, value]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>
              {value}
              {label === '会话总数' && executing != null ? (
                <small> · {executing} 执行中</small>
              ) : null}
              {label === '会话总数' && ready && !!report?.queue?.waiting ? (
                <small className='block text-(--status-caution)'>
                  {report.queue.waiting} 请求排队
                </small>
              ) : null}
            </dd>
          </div>
        ))}
      </dl>
      <div className='terminal-buttons'>
        <Button
          size='sm'
          variant='outline'
          disabled={!ready}
          onClick={() => open('terminal')}
        >
          <SquareTerminal />
          终端
        </Button>
        <Button size='sm' variant='ghost' onClick={() => open('usage')}>
          <ChartNoAxesColumn />
          用量
        </Button>
        <Button size='sm' variant='ghost' onClick={() => open('api')}>
          <Cable />
          接口
        </Button>
        <Button
          size='sm'
          variant='outline'
          disabled={busy || (!start && vm.active > 0)}
          onClick={() =>
            start && vm.mode !== 'deepseek' ? write.mutate() : setConfirm(true)
          }
        >
          {start ? <Play /> : <Square />}
          {start ? '启动' : '停止'}
        </Button>
        {canDelete && (
          <Button
            size='sm'
            variant='ghost'
            className='text-destructive'
            aria-label={'删除槽位 ' + vm.name}
            title='移入回收站'
            disabled={busy}
            onClick={() => setDeleteOpen(true)}
          >
            <Trash2 />
          </Button>
        )}
      </div>
      <ConfirmDialog
        open={deleteOpen}
        onOpenChange={guardDelete}
        title={'将 ' + vm.name + ' 移入回收站？'}
        desc='此槽将从运行列表移除，API 无法再调用它。槽内数据移入回收站，已分配的 API Key 保留。其他槽不受影响。'
        confirmText='确认移入回收站'
        destructive
        isLoading={recycle.isPending}
        disabled={busy || !canDelete}
        handleConfirm={() => {
          if (canDelete && !busy) recycle.mutate()
        }}
      />
      {start && vm.mode === 'deepseek' ? (
        <Dialog open={confirm} onOpenChange={guard}>
          <DialogContent>
            <DialogHeader>
              <DialogTitle>启动 {vm.name}</DialogTitle>
              <DialogDescription>
                为本次启动提供 DeepSeek 密钥。
              </DialogDescription>
            </DialogHeader>
            <TerminalSlotForm
              vm={vm}
              slots={[]}
              onDone={() => setConfirm(false)}
            />
          </DialogContent>
        </Dialog>
      ) : (
        <ConfirmDialog
          open={confirm}
          onOpenChange={guard}
          title={'停止 ' + vm.name + '？'}
          desc='停止后保留登录状态、数据和用量记录，已保存的对话可在启动后继续。等待工具结果的会话会中断，请先核对执行结果。系统不会自动重发请求。'
          confirmText='确认停止'
          isLoading={write.isPending}
          disabled={start || busy || vm.active > 0}
          handleConfirm={() => write.mutate()}
        />
      )}
    </div>
  )
}
