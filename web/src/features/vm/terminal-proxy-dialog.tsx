import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { sameTerminal } from './terminal-commands'
import { TerminalProxyBinding } from './terminal-proxy-field'
import type { TerminalSlot } from './terminal-slots'
import { useCloseGuard } from './vm-write-guard'

// Open the existing binding editor alone. Opening the usage drawer here also
// mounts account, subscription and session queries, unrelated to this action.
export function TerminalProxyDialog({
  slot,
  slots,
  close,
}: {
  slot: TerminalSlot
  slots?: TerminalSlot[]
  close: () => void
}) {
  const onOpenChange = useCloseGuard((open) => {
    if (!open) close()
  })
  const matches = slots?.filter((s) => s.id === slot.id)
  const current = matches?.length === 1 ? matches[0] : undefined
  return (
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>代理配置 · {slot.name}</DialogTitle>
          <DialogDescription>查看槽位的出口代理和绑定状态。</DialogDescription>
        </DialogHeader>
        {current &&
        sameTerminal(current, slot) &&
        current.since === slot.since &&
        current.state === slot.state ? (
          <TerminalProxyBinding vm={current} />
        ) : (
          <p role='alert'>槽位已变化，请关闭后重新选择。</p>
        )}
      </DialogContent>
    </Dialog>
  )
}
