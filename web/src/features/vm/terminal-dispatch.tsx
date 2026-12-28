import { useState } from 'react'
import {
  onlineManager,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query'
import { toast } from 'sonner'
import { Switch } from '@/components/ui/switch'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { sameTerminal } from './terminal-commands'
import { dispatchIssue, setTerminalDispatch } from './terminal-dispatch-request'
import {
  terminalListKey,
  terminalPath,
  type TerminalSlot,
} from './terminal-slots'
import type { TerminalSummary } from './terminal-summary'
import { useWriteBusy } from './vm-write-guard'

type Dispatch = NonNullable<TerminalSummary['dispatch']>

export function TerminalDispatch({
  slot,
  current,
}: {
  slot: TerminalSlot
  current: Dispatch
}) {
  const client = useQueryClient()
  const writing = useWriteBusy()
  const [proposal, setProposal] = useState<Dispatch | null>(null)
  const queryKey = [
    'panel',
    'terminal-usage',
    terminalPath(slot.id),
    true,
  ] as const
  const save = useMutation({
    mutationFn: (before: Dispatch) => setTerminalDispatch(slot, before),
    retry: false,
    // Do not queue a delayed change for the next reconnect.
    networkMode: 'always',
    meta: { vmWrite: true, silent: true },
    gcTime: 0,
    onSuccess: async (next, before) => {
      await Promise.all([
        client.cancelQueries({ queryKey }),
        client.cancelQueries({ queryKey: terminalListKey, exact: true }),
      ])
      // Off-page rows may have no overview. Retain the confirmed result
      // for this boot only and never overwrite a newer list observation.
      client.setQueryData<TerminalSlot[] | null>(
        terminalListKey,
        (rows) =>
          rows &&
          rows.map((row) =>
            sameTerminal(slot, row) &&
            slot.since === row.since &&
            row.state === 'ready' &&
            (!row.dispatch || row.dispatch.revision <= before.revision)
              ? { ...row, dispatch: next }
              : row
          )
      )
      client.setQueriesData<TerminalSummary>({ queryKey }, (old) =>
        old?.dispatch?.revision === before.revision
          ? { ...old, dispatch: next }
          : old
      )
      toast.success(next.enabled ? '已恢复接单' : '已暂停接单，终端继续运行')
    },
    onError: (error) => toast.error(dispatchIssue(error)),
    onSettled: () => {
      setProposal(null)
      void client.invalidateQueries({ queryKey: terminalListKey, exact: true })
      void client.invalidateQueries({ queryKey })
    },
  })
  const stale =
    proposal !== null &&
    (proposal.revision !== current.revision ||
      proposal.enabled !== current.enabled)
  const pause = proposal?.enabled ?? current.enabled
  const action = pause ? '暂停接单' : '恢复接单'
  return (
    <div className='flex items-center gap-2 text-xs'>
      <Switch
        aria-label={(current.enabled ? '暂停接单 ' : '恢复接单 ') + slot.name}
        title='仅控制 API 接单，电源操作在槽位菜单中'
        checked={current.enabled}
        disabled={save.isPending}
        onCheckedChange={() => {
          if (!save.isPending) setProposal(current)
        }}
      />
      <span aria-live='polite'>
        {save.isPending
          ? '正在' + action + '…'
          : current.enabled
            ? '接单已开'
            : '已暂停接单'}
      </span>
      <ConfirmDialog
        open={proposal !== null}
        onOpenChange={(open) => {
          if (!open && !save.isPending) setProposal(null)
        }}
        title={action + ' · ' + slot.name}
        desc={
          stale
            ? '槽位或设置已变化。请关闭后重新确认。'
            : pause
              ? '暂停所有新一轮 API 请求。正在生成的回复及已经发出的工具调用可继续完成。终端保持运行，重启后仍保持暂停。'
              : '允许此槽的 API 请求继续按现有权限、出口和额度限制执行。'
        }
        confirmText={action}
        disabled={!proposal || stale || save.isPending}
        isLoading={save.isPending}
        handleConfirm={() => {
          if (!proposal || stale || save.isPending || writing(action)) return
          if (!onlineManager.isOnline()) {
            toast.error('当前离线，未提交接单设置。请联网后重新确认。')
            return
          }
          save.mutate(proposal)
        }}
      />
    </div>
  )
}
