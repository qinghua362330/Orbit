import { useState, type ReactNode } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useNavigate } from '@tanstack/react-router'
import { Button } from '@/components/ui/button'
import { meQueryOptions } from '@/features/auth/queries'
import { VmDetailSkeleton } from './detail-skeleton'
import { vmsListQueryOptions } from './queries'
import { possibleTerminalId, type SlotSource } from './slot-route'
import { sameTerminal } from './terminal-commands'
import { TerminalSlotDetails } from './terminal-slot-details'
import {
  isTerminalPanel,
  terminalListKey,
  useTerminalSlots,
  type TerminalSlot,
} from './terminal-slots'
import { subscriptionKey } from './terminal-subscription'
import { useCloseGuard, VmWriteGuard } from './vm-write-guard'

function SlotNotice({ children }: { children: ReactNode }) {
  return (
    <div className='space-y-4 p-4'>
      <Link to='/vm' className='text-sm text-muted-foreground hover:underline'>
        返回虚拟机列表
      </Link>
      {children}
    </div>
  )
}

function NativeDetails({ vm }: { vm: TerminalSlot }) {
  const [initial] = useState(vm)
  const navigate = useNavigate()
  const close = useCloseGuard(() => void navigate({ to: '/vm' }))
  if (!sameTerminal(initial, vm))
    return <SlotNotice>槽位已变化，请重新选择。</SlotNotice>
  return (
    <SlotNotice>
      <VmWriteGuard />
      <TerminalSlotDetails
        key={JSON.stringify(subscriptionKey(vm))}
        vm={vm}
        section='usage'
        close={() => close(false)}
      />
    </SlotNotice>
  )
}

// 只有旧日志或书签需要比对两份清单。明确标记的终端不存在、不可见或
// 暂时离线时，一律不降级到可能同名的托管槽。
export function SlotRouteDetail({
  id,
  source,
  children,
}: {
  id: string
  source?: SlotSource
  children: ReactNode
}) {
  const client = useQueryClient()
  const me = useQuery(meQueryOptions())
  const inventory = useTerminalSlots()
  const managed = useQuery({
    ...vmsListQueryOptions(),
    enabled: !source && !!me.data,
    retry: false,
  })
  const unavailable = (
    <SlotNotice>未找到该槽位，或当前账号无权查看。</SlotNotice>
  )
  if (me.isPending) return <VmDetailSkeleton />
  if (!me.data || me.isError || !possibleTerminalId(id)) return unavailable
  const admin = me.data.role === 'admin' && isTerminalPanel()
  if (source === 'terminal' && !admin) return unavailable
  if ((!source && managed.isPending) || (admin && inventory.pending))
    return <VmDetailSkeleton />
  if (!source && managed.isError)
    return <SlotNotice>槽位清单加载失败，请刷新后重试。</SlotNotice>

  const legacy = !source && managed.data?.items.some((vm) => vm.id === id)
  if (!admin) return legacy ? children : unavailable
  const native = inventory.slots?.filter((vm) => vm.id === id) ?? []
  if (
    native.length > 1 ||
    client.getQueryState(terminalListKey)?.status === 'error' ||
    (!native.length && (inventory.clusterUnavailable || inventory.failed))
  )
    return <SlotNotice>无法确认槽位来源，请在列表中重新选择。</SlotNotice>
  if (legacy && native.length)
    return (
      <SlotNotice>
        <p>两个槽位都使用编号 {id}，请选择要查看的槽位。</p>
        <div className='flex flex-wrap gap-2'>
          <Button asChild variant='outline'>
            <Link to='/vm/$id' params={{ id }} search={{ source: 'terminal' }}>
              原生 Claude Code
            </Link>
          </Button>
          <Button asChild variant='outline'>
            <Link to='/vm/$id' params={{ id }} search={{ source: 'managed' }}>
              托管槽位
            </Link>
          </Button>
        </div>
      </SlotNotice>
    )
  if (native.length) return <NativeDetails vm={native[0]} />
  return legacy ? children : unavailable
}
