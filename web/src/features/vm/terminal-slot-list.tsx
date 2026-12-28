import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  isCancelledError,
  useMutation,
  useQueries,
  useQueryClient,
} from '@tanstack/react-query'
import type { Vm } from '@/types/panel-vm'
import { toast } from 'sonner'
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
import { terminalManagement, type ManagementField } from './terminal-management'
import { TerminalManagementDialog } from './terminal-management-dialog'
import {
  failedQuota,
  probeTerminalQuota,
  quotaKey,
  terminalQuotaOptions,
  canCheckQuota,
} from './terminal-quota'
import {
  TerminalSlotDetails,
  type TerminalSection,
} from './terminal-slot-details'
import { TerminalSlotForm } from './terminal-slot-form'
import { terminalListKey, type TerminalSlot } from './terminal-slots'
import {
  subscriptionKey,
  terminalSubscriptionOptions,
} from './terminal-subscription'
import { terminalSummaryOptions } from './terminal-summary'
import { policyKey } from './terminal-telemetry'
import { terminalVm, terminalSelectionId } from './terminal-vm'
import { batchConfirmPhrase, matchesBatchConfirmPhrase } from './vm-batch-model'
import { useCloseGuard } from './vm-write-guard'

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
  const [operation, confirm] = useState<Operation>()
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
  const since = new Date().setHours(0, 0, 0, 0)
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
      results.map((r) => (r.isError || r.isPaused ? undefined : r.data)),
  })
  const quotas = useQueries({
    queries: (terminals ?? []).map((slot) =>
      terminalQuotaOptions(
        slot,
        !shown && visible.has(terminalSelectionId(slot.id))
      )
    ),
    combine: (results) =>
      results.map((r) => (r.isError ? failedQuota(r.error, r.data) : r.data)),
  })
  // Search and distribution must also see slots outside the current page.
  // The drawer observes the same query when open, including on direct links.
  const subscriptions = useQueries({
    queries: (terminals ?? []).map(terminalSubscriptionOptions),
    combine: (results) => results.map((r) => r.data),
  })
  const slots = useMemo(() => {
    if (!terminals?.length) return regular
    return [
      ...terminals.map((slot, i) =>
        terminalVm(slot, data[i], quotas[i], subscriptions[i])
      ),
      ...regular,
    ]
  }, [regular, terminals, data, quotas, subscriptions])
  const act = useCallback<TerminalCommand>(
    (action, targets, done) => {
      const slot = targets[0]
      if (!slot) return
      switch (action) {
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
        case 'telemetry':
        case 'api':
        case 'terminal':
        case 'usage':
        case 'login':
        case 'proxy':
          show({
            slot,
            section:
              action === 'proxy'
                ? 'usage'
                : action === 'login'
                  ? 'terminal'
                  : action,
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
        {note && terminals ? (
          <TerminalManagementDialog
            key={note.slot.id + '-' + note.field}
            slot={note.slot}
            field={note.field}
            current={terminals.find((t) => sameTerminal(t, note.slot))}
            close={() => edit(undefined)}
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
  delete:
    '槽位将从列表移除，API 无法再调用。磁盘数据和已分配的 API Key 会保留。恢复需管理员在节点上手动操作，面板回收站不显示这些槽位。',
}

function ActionDialog({
  operation,
  close,
}: {
  operation: Operation
  close: () => void
}) {
  const { action, slots, done } = operation
  const [confirmInput, setConfirmInput] = useState('')
  const phrase =
    action === 'delete' && done
      ? batchConfirmPhrase('delete', slots.length)
      : null
  const confirmed =
    !phrase || matchesBatchConfirmPhrase('delete', slots.length, confirmInput)
  const guard = useCloseGuard((open) => {
    if (!open) close()
  })
  const client = useQueryClient()
  const write = useMutation({
    meta: { vmWrite: true },
    retry: false,
    gcTime: 0,
    mutationFn: async () => {
      const ok: string[] = []
      const failures: string[] = []
      for (const slot of slots) {
        try {
          await runTerminalAction(slot, action)
          // Discard cached settings on restart and before a deleted ID is reused.
          if (slot.mode === 'native') {
            client.removeQueries({ queryKey: quotaKey(slot) })
            client.removeQueries({ queryKey: subscriptionKey(slot) })
            client.removeQueries({ queryKey: policyKey(slot) })
          }
          ok.push(slot.id)
        } catch (e) {
          failures.push(
            slot.name + '：' + (e instanceof Error ? e.message : '操作失败')
          )
        }
      }
      return { ok, failures }
    },
    onSuccess: ({ ok, failures }) => {
      done?.(ok)
      if (failures.length) toast.error(failures.join('；'))
      else if (action === 'delete')
        toast.success(`已移除 ${ok.length} 台槽位，磁盘数据和 API Key 已保留`)
      else
        toast.success(
          '已提交' + ok.length + ' 台槽位的' + lifecycle[action] + '请求'
        )
      close()
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: terminalListKey })
      if (action === 'delete')
        void client.invalidateQueries({
          queryKey: apiKeysQueryOptions().queryKey,
        })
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
          ? '从列表移除 ' + target + '？'
          : lifecycle[action] + ' ' + target + '？'
      }
      desc={
        <>
          {copy[action]}
          <span className='mt-2 block max-h-40 overflow-auto text-xs'>
            {slots.map((s) => s.name + '（' + s.id + '）').join('、')}
          </span>
        </>
      }
      confirmText={
        action === 'delete' ? '确认移除' : '确认' + lifecycle[action]
      }
      destructive={action === 'delete'}
      isLoading={write.isPending}
      disabled={
        !confirmed || write.isPending || slots.some((s) => !canRun(s, action))
      }
      handleConfirm={() => {
        if (confirmed && !write.isPending) write.mutate()
      }}
    >
      {phrase ? (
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
