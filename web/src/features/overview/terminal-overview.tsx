import { Link } from '@tanstack/react-router'
import { ChevronRight } from 'lucide-react'
import type { TerminalSlot } from '@/features/vm/terminal-slots'

export function TerminalStatusLink({ slots }: { slots: TerminalSlot[] }) {
  const ready = slots.filter((s) => s.state === 'ready').length
  const failed = slots.filter((s) => s.state === 'error').length
  const active = slots.reduce((n, s) => n + s.active, 0)
  const stopped = slots.filter((s) => s.state === 'stopped').length
  const pending = slots.length - ready - stopped - failed
  return (
    <Link
      to='/vm'
      search={{ platform: 'claude' }}
      className='inline-flex items-center gap-1 rounded-full border px-2.5 py-1.5 text-xs font-medium tabular-nums hover:bg-muted max-md:min-h-11'
    >
      {slots.length
        ? [
            `终端 ${ready}/${slots.length} 运行中`,
            stopped && `已停止 ${stopped}`,
            pending && `切换中 ${pending}`,
            failed && `启动异常 ${failed}`,
            `当前连接 ${active}`,
          ]
            .filter(Boolean)
            .join(' · ')
        : '创建第一个终端槽位'}
      <ChevronRight className='size-3 opacity-70' aria-hidden />
    </Link>
  )
}
