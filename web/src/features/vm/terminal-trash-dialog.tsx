import { useRef, useState } from 'react'
import {
  onlineManager,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { ArchiveRestore, RefreshCw, Trash2 } from 'lucide-react'
import { toast } from 'sonner'
import { linuxTerminals } from '@/lib/deployment'
import { sessionEpoch } from '@/lib/session'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { meQueryOptions } from '@/features/auth/queries'
import { terminalUsageTime } from './terminal-day'
import { isTerminalPanel, terminalListKey } from './terminal-slots'
import {
  restoreTerminal,
  terminalTrashOptions,
  trashIssue,
  type RetiredSlot,
} from './terminal-trash'
import { useCloseGuard, useWriteBusy } from './vm-write-guard'

export function TerminalTrashButton({ mobile = false }: { mobile?: boolean }) {
  const me = useQuery(meQueryOptions(false))
  const [openedEpoch, setOpenedEpoch] = useState<number>()
  if (
    !linuxTerminals ||
    !isTerminalPanel() ||
    me.isPaused ||
    !me.isSuccess ||
    me.data.role !== 'admin'
  )
    return null
  const epoch = sessionEpoch()
  return (
    <>
      {mobile ? (
        <button
          type='button'
          className='m-x'
          aria-label='终端槽回收站'
          onClick={() => setOpenedEpoch(epoch)}
        >
          <Trash2 aria-hidden />
        </button>
      ) : (
        <Button
          type='button'
          size='sm'
          variant='outline'
          aria-label='终端槽回收站'
          onClick={() => setOpenedEpoch(epoch)}
        >
          <Trash2 aria-hidden />
          <span className='tx'>终端槽回收站</span>
        </Button>
      )}
      {openedEpoch === epoch && (
        <TrashDialog
          key={epoch}
          epoch={epoch}
          close={() => setOpenedEpoch(undefined)}
        />
      )}
    </>
  )
}

function TrashDialog({ epoch, close }: { epoch: number; close: () => void }) {
  const client = useQueryClient()
  const options = terminalTrashOptions(epoch)
  const list = useQuery(options)
  const [selection, select] = useState<RetiredSlot>()
  const submitting = useRef(false)
  const trigger = useRef<HTMLButtonElement>(null)
  const writing = useWriteBusy()
  const guard = useCloseGuard((open) => {
    if (!open && !submitting.current) close()
  })
  const restore = useMutation({
    mutationFn: (row: RetiredSlot) => restoreTerminal(client, epoch, row),
    retry: false,
    networkMode: 'always',
    gcTime: 0,
    meta: { silent: true, vmWrite: true },
    onSuccess: (id) => {
      client.setQueryData(options.queryKey, (rows) =>
        rows?.filter((row) => row.id !== id)
      )
      toast.success(id + ' 已恢复，槽位保持停机。')
      void client.invalidateQueries({ queryKey: terminalListKey, exact: true })
      void client.invalidateQueries({ queryKey: options.queryKey, exact: true })
    },
    onSettled: () => {
      submitting.current = false
      select(undefined)
    },
  })
  const rows = list.isSuccess && !list.isPaused ? list.data : []
  const blocked = list.isFetching || restore.isError || restore.isPending
  const confirm = () => {
    if (
      !selection ||
      blocked ||
      selection.blocked ||
      !rows.includes(selection) ||
      submitting.current ||
      writing('恢复槽位')
    )
      return
    if (!onlineManager.isOnline()) {
      toast.error('当前离线，未提交恢复请求。')
      return
    }
    submitting.current = true
    restore.mutate(selection)
  }
  function refresh() {
    if (submitting.current || list.isFetching) return
    restore.reset()
    select(undefined)
    void list.refetch()
    void client.invalidateQueries({ queryKey: terminalListKey, exact: true })
  }
  return (
    <Dialog open onOpenChange={guard}>
      <DialogContent className='max-h-[85dvh] overflow-y-auto sm:max-w-2xl'>
        <DialogHeader>
          <DialogTitle>终端槽回收站</DialogTitle>
          <DialogDescription>
            仅列出已移出的 Linux
            终端槽。恢复时核对原节点、磁盘和绑定，恢复后保持停机。
          </DialogDescription>
        </DialogHeader>
        {restore.isError && (
          <p role='alert' className='text-sm text-destructive'>
            {trashIssue(restore.error, true)}
          </p>
        )}
        {list.isPaused ? (
          <p role='status'>当前离线，请联网后刷新。</p>
        ) : list.isError ? (
          <p role='alert' className='text-sm text-destructive'>
            {trashIssue(list.error)}
          </p>
        ) : list.isPending ? (
          <p role='status'>正在读取回收站…</p>
        ) : !rows.length ? (
          <p
            role='status'
            className='py-6 text-center text-sm text-muted-foreground'
          >
            回收站为空
          </p>
        ) : (
          <ul className='divide-y rounded-lg border px-4'>
            {rows.map((row, i) => (
              <li
                key={row.id + ':' + i}
                className='flex items-center justify-between gap-3 py-3'
              >
                <div className='min-w-0 space-y-1 text-xs text-muted-foreground'>
                  <div className='text-sm font-medium wrap-anywhere text-foreground'>
                    {row.name || '未识别的回收记录'}{' '}
                    {row.id && (
                      <span className='font-mono text-xs'>{row.id}</span>
                    )}
                  </div>
                  <div className='wrap-anywhere'>
                    {[row.mode, row.runtime, row.node]
                      .filter(Boolean)
                      .join(' · ')}
                  </div>
                  {row.retired > 0 && (
                    <div>
                      移入时间 {terminalUsageTime(row.retired)}（北京时间）
                    </div>
                  )}
                  {row.blocked && (
                    <p className='text-destructive'>{row.blocked}</p>
                  )}
                </div>
                <Button
                  type='button'
                  size='sm'
                  variant='outline'
                  aria-label={'恢复槽位 ' + (row.id || '未知')}
                  title={row.blocked ?? undefined}
                  disabled={blocked || !!row.blocked}
                  onClick={(event) => {
                    if (blocked || row.blocked) return
                    trigger.current = event.currentTarget
                    select(row)
                  }}
                >
                  <ArchiveRestore />
                  恢复
                </Button>
              </li>
            ))}
          </ul>
        )}
        <DialogFooter>
          <Button
            type='button'
            variant='outline'
            aria-label='刷新回收站'
            onClick={refresh}
            disabled={restore.isPending || list.isFetching}
          >
            <RefreshCw />
            {list.isFetching ? '读取中…' : '刷新列表'}
          </Button>
          <Button
            type='button'
            onClick={() => guard(false)}
            disabled={restore.isPending}
          >
            关闭
          </Button>
        </DialogFooter>
        {selection && (
          <ConfirmDialog
            open
            onOpenChange={(open) => {
              if (!open && !submitting.current) select(undefined)
            }}
            title={'恢复 ' + selection.name + '？'}
            desc={
              <>
                恢复原槽 ID <b>{selection.id}</b>，沿用原节点 {selection.node}{' '}
                上的原磁盘和原 API Key
                绑定。保留原有归属，恢复后保持停机，不会自动启动或接单。
              </>
            }
            confirmText='确认恢复'
            returnFocusRef={trigger}
            isLoading={restore.isPending}
            disabled={blocked || !rows.includes(selection)}
            handleConfirm={confirm}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}
