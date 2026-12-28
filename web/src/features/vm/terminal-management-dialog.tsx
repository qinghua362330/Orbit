import { useRef, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import {
  formatLocalCalendarDate,
  shiftCalendarDate,
} from '@/lib/subscription-expiry'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { ConfirmDialog } from '@/components/confirm-dialog'
import {
  managementInputIssue,
  managementIssue,
  managementUnavailable,
  sameManagement,
  saveTerminalManagement,
  terminalManagement,
  type ManagementField,
} from './terminal-management'
import { terminalListKey, type TerminalSlot } from './terminal-slots'
import { useCloseGuard } from './vm-write-guard'

export function TerminalManagementDialog({
  slot,
  field,
  current,
  close,
}: {
  slot: TerminalSlot
  field: ManagementField
  current: TerminalSlot | undefined
  close: () => void
}) {
  const client = useQueryClient()
  const supplier = field === 'supplier'
  const original = terminalManagement(slot)
  const stored = current && terminalManagement(current)
  const previous =
    (supplier ? original?.supplier : original?.subscription_expires_at) ?? ''
  const [text, setText] = useState(previous)
  const [clearing, setClearing] = useState(false)
  const pending = useRef(false)
  const clearRef = useRef<HTMLButtonElement>(null)
  const guard = useCloseGuard((open) => {
    if (!open) close()
  })
  const write = useMutation({
    networkMode: 'always',
    meta: { vmWrite: true },
    retry: false,
    gcTime: 0,
    mutationFn: (next: string | null) =>
      saveTerminalManagement(client, slot, field, next),
    onSuccess: (_, next) => {
      toast.success(
        supplier
          ? next
            ? '已更新供应商标记'
            : '已清除供应商标记'
          : next
            ? '已保存订阅到期时间'
            : '已清除手工订阅到期时间'
      )
      close()
    },
    onSettled: () => {
      pending.current = false
      setClearing(false)
      void client.invalidateQueries({ queryKey: terminalListKey, exact: true })
    },
  })
  const conflict = !current
    ? '槽位已变化，请刷新后重新选择。'
    : (managementUnavailable(current) ??
      (!original || !stored || !sameManagement(original, stored)
        ? '槽位备注已变更，请刷新后重新编辑。'
        : null))
  const alert = conflict ?? (write.error ? managementIssue(write.error) : null)
  const issue = managementInputIssue(field, text)
  const disabled = write.isPending || !!alert
  const unchanged = (supplier ? text.trim() : text) === previous
  const save = (next: string | null) => {
    if (disabled || pending.current || (next !== null && (issue || unchanged)))
      return
    pending.current = true
    write.mutate(next)
  }
  const today = formatLocalCalendarDate(new Date())
  const anchor = !issue && text > today ? text : today
  const clearLabel = supplier ? '清除标记' : '清除手工日期'
  return (
    <Dialog open onOpenChange={guard}>
      <DialogContent className='sm:max-w-md'>
        <DialogHeader>
          <DialogTitle>
            {supplier ? '供应商归属标记' : '设置订阅到期时间'}
          </DialogTitle>
          <DialogDescription>
            槽位{' '}
            <span className='font-mono font-medium text-foreground'>
              {slot.name} ({slot.id})
            </span>{' '}
            的手工备注仅供面板显示，不扣费，也不会更改实际订阅。
          </DialogDescription>
        </DialogHeader>
        <div className='grid gap-3 py-1'>
          <div className='grid gap-1.5'>
            <Label htmlFor='terminal-management-value'>
              {supplier ? '供应商名称' : '到期日期'}
            </Label>
            <Input
              id='terminal-management-value'
              type={supplier ? 'text' : 'date'}
              autoFocus
              min={supplier ? undefined : '2000-01-01'}
              max={supplier ? undefined : '2099-12-31'}
              placeholder={supplier ? '供应商名称或渠道简称' : undefined}
              disabled={disabled}
              value={text}
              onChange={(e) => setText(e.target.value)}
              aria-invalid={!!text && !!issue}
              onKeyDown={(e) => {
                if (e.key === 'Enter' && !e.nativeEvent.isComposing) save(text)
              }}
            />
            {text && issue && (
              <p role='alert' className='text-xs text-destructive'>
                {issue}
              </p>
            )}
          </div>
          {!supplier && (
            <div className='flex flex-wrap items-center gap-1.5'>
              <span className='text-xs text-muted-foreground'>快捷延长</span>
              {[7, 30, 365].map((days) => {
                const next = shiftCalendarDate(anchor, days)
                return (
                  <Button
                    key={days}
                    type='button'
                    size='sm'
                    variant='outline'
                    className='h-7 px-2 text-xs'
                    disabled={
                      disabled || !!managementInputIssue('expiry', next)
                    }
                    onClick={() => setText(next)}
                  >
                    {days === 365 ? '+1 年' : '+' + days + ' 天'}
                  </Button>
                )
              })}
            </div>
          )}
          {alert && (
            <p role='alert' className='text-sm text-destructive'>
              {alert}
            </p>
          )}
        </div>
        <DialogFooter className='gap-2 sm:justify-between'>
          {previous ? (
            <Button
              ref={clearRef}
              variant='destructive-outline'
              size='sm'
              disabled={disabled}
              onClick={() => setClearing(true)}
            >
              {clearLabel}
            </Button>
          ) : (
            <span />
          )}
          <div className='flex items-center gap-2'>
            <Button
              variant='outline'
              size='sm'
              disabled={write.isPending}
              onClick={close}
            >
              取消
            </Button>
            {alert ? (
              <Button
                size='sm'
                disabled={write.isPending}
                onClick={() => {
                  void client.invalidateQueries({
                    queryKey: terminalListKey,
                    exact: true,
                  })
                  close()
                }}
              >
                刷新列表
              </Button>
            ) : (
              <Button
                size='sm'
                loading={write.isPending}
                disabled={disabled || !!issue || unchanged}
                onClick={() => save(text)}
              >
                {supplier ? '保存标记' : '保存'}
              </Button>
            )}
          </div>
        </DialogFooter>
        <ConfirmDialog
          open={clearing}
          onOpenChange={setClearing}
          title={clearLabel + '？'}
          desc={
            '仅清除 ' +
            slot.name +
            ' (' +
            slot.id +
            ') 的' +
            (supplier ? '供应商标记' : '手工订阅到期日期') +
            '。'
          }
          destructive
          confirmText='确认清除'
          returnFocusRef={clearRef}
          isLoading={write.isPending}
          disabled={!!alert}
          handleConfirm={() => save(null)}
        >
          {alert && (
            <p role='alert' className='text-sm text-destructive'>
              {alert}
            </p>
          )}
        </ConfirmDialog>
      </DialogContent>
    </Dialog>
  )
}
