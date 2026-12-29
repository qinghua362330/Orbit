import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  isCancelledError,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import type { Vm } from '@/types/panel-vm'
import { toast } from 'sonner'
import { linuxTerminals } from '@/lib/deployment'
import { sessionEpoch } from '@/lib/session'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { apiKeysQueryOptions } from '@/features/keys/queries'
import {
  canRun,
  lifecycle,
  runTerminalAction,
  sameTerminal,
  type Lifecycle,
  type TerminalCommand,
} from './terminal-commands'
import { useTerminalDay } from './terminal-day'
import { terminalManagement, type ManagementField } from './terminal-management'
import { TerminalManagementDialog } from './terminal-management-dialog'
import { TerminalProxyDialog } from './terminal-proxy-dialog'
import { probeTerminalQuota, quotaKey, canCheckQuota } from './terminal-quota'
import { useTerminalReadings } from './terminal-readings'
import { TerminalRecoveryDialog } from './terminal-recovery'
import {
  TerminalSlotDetails,
  type TerminalSection,
} from './terminal-slot-details'
import { TerminalSlotForm } from './terminal-slot-form'
import {
  terminalListKey,
  terminalTrashKey,
  terminalTrashUnavailable,
  trashUnavailableMessage,
  type TerminalSlot,
} from './terminal-slots'
import { subscriptionKey } from './terminal-subscription'
import { terminalSummaryOptions } from './terminal-summary'
import { policyKey } from './terminal-telemetry'
import { terminalTrashOptions, trashIssue } from './terminal-trash'
import { terminalVm, terminalSelectionId } from './terminal-vm'
import { checkTerminalWriter } from './terminal-write'
import { batchConfirmPhrase, matchesBatchConfirmPhrase } from './vm-batch-model'
import { useCloseGuard, useWriteBusy } from './vm-write-guard'

type Operation = {
  action: Lifecycle
  slots: TerminalSlot[]
  done?: (ids: string[]) => void
}
type Detail = {
  slot: TerminalSlot
  section: TerminalSection
  login: boolean
}

// All desktop and mobile views use the existing VM list, sorting, filtering,
// groups and selection controls. Only the detail and operations differ.
export function useTerminalInventory(
  regular: Vm[],
  terminals?: TerminalSlot[]
) {
  const client = useQueryClient()
  const [detail, show] = useState<Detail>()
  const [proxy, configureProxy] = useState<TerminalSlot>()
  const [operation, confirm] = useState<Operation>()
  const [repair, diagnose] = useState<{
    slot: TerminalSlot
    focusCheck: boolean
  }>()
  const [note, edit] = useState<{
    slot: TerminalSlot
    field: ManagementField
  }>()
  const shown = detail
    ? terminals?.find((t) => sameTerminal(t, detail.slot))
    : undefined
  useEffect(() => {
    // If the guest disappears, do not silently reconnect to a replacement.
    if (detail && !shown) show(undefined)
  }, [detail, shown])
  const [visible, setVisible] = useState<ReadonlySet<string>>(() => new Set())
  const watch = useCallback((ids: readonly string[]) => {
    setVisible((prev) =>
      prev.size === ids.length && ids.every((id) => prev.has(id))
        ? prev
        : new Set(ids)
    )
  }, [])
  const since = useTerminalDay()
  const data = useQueries({
    queries: (terminals ?? []).map((slot) =>
      terminalSummaryOptions(
        slot,
        since,
        !!shown || !visible.has(terminalSelectionId(slot.id))
      )
    ),
    // Unlike the usage drawer, these compact health bars have no stale-data
    // warning. Suppress a failed snapshot until its next successful read.
    combine: (results) =>
      results.map((r) => ({
        usage: r.isError || r.isPaused ? undefined : r.data,
        // Keep only the previous switch for a read-only warning. Never
        // redisplay stale counters or make a failed poll actionable.
        previousDispatch:
          (r.isError || r.isPaused) && !r.data?.snapshot_ms
            ? r.data?.dispatch
            : undefined,
        state:
          r.isError || r.isPaused
            ? ('unavailable' as const)
            : r.isPending
              ? ('loading' as const)
              : undefined,
      })),
  })
  // Search and distribution must also see slots outside the current page.
  // The drawer observes the same query when open, including on direct links.
  const readings = useTerminalReadings(
    terminals ?? [],
    (slot) => !shown && visible.has(terminalSelectionId(slot.id))
  )
  const slots = useMemo(() => {
    if (!terminals?.length) return regular
    return [
      ...terminals.map((slot, i) =>
        terminalVm(
          slot,
          data[i].usage,
          readings[i].quota,
          readings[i].subscription,
          data[i].state,
          data[i].previousDispatch
        )
      ),
      ...regular,
    ]
  }, [regular, terminals, data, readings])
  const act = useCallback<TerminalCommand>(
    (action, targets, done) => {
      const slot = targets[0]
      if (!slot) return
      switch (action) {
        case 'service':
        case 'recover':
          if (targets.length === 1)
            diagnose({ slot, focusCheck: action === 'recover' })
          return
        case 'supplier':
        case 'expiry':
          if (targets.length === 1 && terminalManagement(slot))
            edit({ slot, field: action })
          return
        case 'quota':
          if (!canCheckQuota(slot)) return
          void probeTerminalQuota(client, slot).catch((error) => {
            if (!isCancelledError(error)) toast.error('探测未完成，请重试')
          })
          show({ slot, section: 'usage', login: false })
          return
        case 'proxy':
          if (
            targets.length === 1 &&
            (slot.platform === 'docker' || slot.platform === 'kvm')
          )
            configureProxy(slot)
          return
        case 'telemetry':
        case 'api':
        case 'terminal':
        case 'usage':
        case 'login':
          show({
            slot,
            section: action === 'login' ? 'terminal' : action,
            login: action === 'login',
          })
          return
        default:
          confirm({ action, slots: targets, done })
      }
    },
    [client]
  )
  return {
    slots,
    watch,
    act,
    dialogs: (
      <>
        {shown && detail ? (
          <TerminalSlotDetails
            key={JSON.stringify(subscriptionKey(shown))}
            vm={shown}
            section={detail.section}
            login={detail.login}
            close={() => show(undefined)}
          />
        ) : null}
        {proxy ? (
          <TerminalProxyDialog
            slot={proxy}
            slots={terminals}
            close={() => configureProxy(undefined)}
          />
        ) : null}
        {note && terminals ? (
          <TerminalManagementDialog
            key={note.slot.id + '-' + note.field}
            slot={note.slot}
            field={note.field}
            current={terminals.find((t) => sameTerminal(t, note.slot))}
            close={() => edit(undefined)}
          />
        ) : null}
        {repair ? (
          <TerminalRecoveryDialog
            key={JSON.stringify(subscriptionKey(repair.slot))}
            slot={repair.slot}
            current={terminals?.find((s) => sameTerminal(s, repair.slot))}
            command={act}
            close={() => diagnose(undefined)}
            focusCheck={repair.focusCheck}
          />
        ) : null}
        {operation ? (
          <ActionDialog
            operation={operation}
            close={() => confirm(undefined)}
          />
        ) : null}
      </>
    ),
  }
}

const copy: Record<Lifecycle, string> = {
  start: '从原槽位启动，保留原有数据和配置。',
  stop: '停止后保留登录状态、数据和用量记录。等待工具结果的会话会中断，请先核对执行结果。',
  restart:
    '将先停止，再从原槽位启动。等待工具结果的会话会中断，请先核对执行结果。',
  delete: linuxTerminals
    ? '移入回收站后，API 无法再调用。保留原磁盘和 API Key 绑定。原节点、磁盘、代理和 Key 归属通过核对后，可从终端槽回收站恢复为停机状态。'
    : '槽位将从列表移除，API 无法再调用。磁盘数据和已分配的 API Key 会保留。恢复需管理员在节点上手动操作，面板回收站不显示这些槽位。',
}

function ActionDialog({
  operation,
  close,
}: {
  operation: Operation
  close: () => void
}) {
  const { action, slots, done } = operation
  const [epoch] = useState(sessionEpoch)
  const [confirmInput, setConfirmInput] = useState('')
  const phrase =
    action === 'delete' && done
      ? batchConfirmPhrase('delete', slots.length)
      : null
  const confirmed =
    !phrase || matchesBatchConfirmPhrase('delete', slots.length, confirmInput)
  const writing = useWriteBusy()
  const guard = useCloseGuard((open) => {
    if (!open) close()
  })
  const client = useQueryClient()
  // Desktop, mobile and batch actions share this dialog. Probe only here,
  // never during list rendering or for unrelated lifecycle operations.
  const needsTrash = linuxTerminals && action === 'delete'
  const options = terminalTrashOptions(epoch)
  const trash = useQuery({
    ...options,
    enabled: needsTrash,
    refetchOnMount: 'always',
  })
  const blocked =
    needsTrash &&
    (!trash.isFetchedAfterMount ||
      !trash.isSuccess ||
      trash.fetchStatus !== 'idle')
  const disabled =
    blocked || !confirmed || slots.some((slot) => !canRun(slot, action))
  const write = useMutation({
    networkMode: 'always',
    meta: { vmWrite: true },
    retry: false,
    gcTime: 0,
    mutationFn: async () => {
      const ok: string[] = []
      const failures: string[] = []
      for (const slot of slots) {
        try {
          await runTerminalAction(slot, action, () => {
            checkTerminalWriter(epoch, client)
            if (needsTrash) {
              const state = client.getQueryState(options.queryKey)
              if (
                state?.status !== 'success' ||
                state.fetchStatus !== 'idle' ||
                state.isInvalidated
              )
                throw new Error('回收站状态已变化，请重新核对。')
            }
          })
          // Discard cached settings on restart and before a deleted ID is reused.
          if (slot.mode === 'native') {
            client.removeQueries({ queryKey: quotaKey(slot) })
            client.removeQueries({ queryKey: subscriptionKey(slot) })
            client.removeQueries({ queryKey: policyKey(slot) })
          }
          ok.push(slot.id)
        } catch (e) {
          if (needsTrash && terminalTrashUnavailable(e)) {
            failures.push(slot.name + '：' + trashUnavailableMessage)
            break
          }
          failures.push(
            slot.name + '：' + (e instanceof Error ? e.message : '操作失败')
          )
        }
      }
      return { ok, failures }
    },
    onSuccess: ({ ok, failures }) => {
      if (epoch !== sessionEpoch()) return
      done?.(ok)
      if (failures.length) toast.error(failures.join('；'))
      else if (action === 'delete')
        toast.success(
          linuxTerminals
            ? `${ok.length} 台槽位已移入回收站，磁盘数据和 API Key 已保留`
            : `已移除 ${ok.length} 台槽位，磁盘数据和 API Key 已保留`
        )
      else
        toast.success(
          '已提交' + ok.length + ' 台槽位的' + lifecycle[action] + '请求'
        )
      close()
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: terminalListKey })
      if (action === 'delete') {
        if (linuxTerminals)
          void client.invalidateQueries({
            queryKey: terminalTrashKey,
            refetchType: 'none',
          })
        void client.invalidateQueries({
          queryKey: apiKeysQueryOptions().queryKey,
        })
      }
    },
  })
  const single = slots.length === 1 ? slots[0] : null
  if (single?.mode === 'deepseek' && action === 'start')
    return (
      <Dialog open onOpenChange={guard}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>启动 {single.name}</DialogTitle>
            <DialogDescription>
              为本次启动提供 DeepSeek 密钥。
            </DialogDescription>
          </DialogHeader>
          <TerminalSlotForm vm={single} slots={[]} onDone={close} />
        </DialogContent>
      </Dialog>
    )
  const target = single ? single.name : slots.length + ' 台槽位'
  return (
    <ConfirmDialog
      open
      onOpenChange={guard}
      title={
        action === 'delete'
          ? linuxTerminals
            ? '将 ' + target + ' 移入回收站？'
            : '从列表移除 ' + target + '？'
          : lifecycle[action] + ' ' + target + '？'
      }
      desc={
        <>
          {blocked ? (
            trash.isError ? (
              <span role='alert' className='text-destructive'>
                {trashIssue(trash.error)}
              </span>
            ) : (
              <span role='status'>
                {trash.isPaused
                  ? '当前离线，请联网后重新核对回收站。'
                  : '正在核对终端槽回收站…'}
              </span>
            )
          ) : (
            copy[action]
          )}
          <span className='mt-2 block max-h-40 overflow-auto text-xs'>
            {slots.map((s) => s.name + '（' + s.id + '）').join('、')}
          </span>
        </>
      }
      confirmText={
        action === 'delete' && !linuxTerminals
          ? '确认移除'
          : '确认' + lifecycle[action]
      }
      destructive={action === 'delete'}
      isLoading={write.isPending}
      disabled={disabled || write.isPending}
      handleConfirm={() => {
        if (!disabled && !write.isPending && !writing(lifecycle[action]))
          write.mutate()
      }}
    >
      {phrase && !blocked ? (
        <label className='space-y-2 text-sm'>
          <span>
            请输入 <code>{phrase}</code> 确认
          </span>
          <Input
            disabled={write.isPending}
            autoComplete='off'
            value={confirmInput}
            onChange={(e) => setConfirmInput(e.target.value)}
            placeholder={phrase}
          />
        </label>
      ) : null}
    </ConfirmDialog>
  )
}
