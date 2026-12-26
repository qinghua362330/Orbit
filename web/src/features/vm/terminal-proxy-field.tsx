import { useState } from 'react'
import { api } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { proxyOptionLabel } from '@/features/proxies/proxy-sort'
import { useCreateExit } from './create-exit-field'
import {
  terminalPath,
  useTerminalWrite,
  type TerminalSlot,
} from './terminal-slots'

/**
 * 槽位详情里的出口：和原版创建槽位同一套出口选择（本地代理 / socks5 / 自动分配），
 * 换绑时提交代理池条目编号；清空 = 解绑。
 */
export function TerminalProxyBinding({ vm }: { vm: TerminalSlot }) {
  if (vm.state === 'stopped' && vm.active === 0)
    return <ProxyEditor key={vm.id + ':' + (vm.proxy_id ?? '')} vm={vm} />

  // 运行时只能查看绑定。只展示控制器的公开编号，不加载带凭证的代理池。
  const id = vm.proxy_id
  const binding = !id
    ? '未绑定（走宿主出口）'
    : !/^[A-Za-z0-9_-]{1,64}$/.test(id)
      ? '已绑定'
      : id === 'px-local' || id.startsWith('px-local-node-')
        ? '节点本机 · ' + id
        : id
  return (
    <div className='flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b px-4 py-2 text-xs sm:px-6'>
      <span className='min-w-0 wrap-anywhere'>出口代理：{binding}</span>
      <span className='text-muted-foreground'>停止槽位后可换绑</span>
    </div>
  )
}

function ProxyEditor({ vm }: { vm: TerminalSlot }) {
  const exit = useCreateExit(vm.node_id ?? '')
  const [choice, setChoice] = useState(vm.proxy_id ?? '')
  const write = useTerminalWrite(
    () =>
      api<TerminalSlot>(terminalPath(vm.id) + '/proxy', {
        method: 'POST',
        body: JSON.stringify({ proxy_id: choice || null }),
      }),
    () => undefined
  )
  const unchanged = (vm.proxy_id ?? '') === choice
  const options = exit.options
  const current = options.find((p) => p.id === vm.proxy_id)
  return (
    <section className='space-y-2 rounded-lg border p-3'>
      <div className='text-sm font-medium'>
        出口代理：
        {vm.proxy_id ? (
          <span>
            {current
              ? proxyOptionLabel(current, exit.poolLimit, exit.labelOpts)
              : vm.proxy_id}
          </span>
        ) : (
          <span className='text-muted-foreground'>未绑定（走宿主出口）</span>
        )}
      </div>
      <div className='space-y-1'>
        <Label htmlFor='terminal-proxy-rebind'>更换出口</Label>
        <Select value={choice} onValueChange={setChoice}>
          <SelectTrigger id='terminal-proxy-rebind' aria-label='出口代理'>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value=''>不绑定（走宿主出口）</SelectItem>
            {options.map((p) => (
              <SelectItem key={p.id} value={p.id || ''}>
                {proxyOptionLabel(p, exit.poolLimit, exit.labelOpts)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <p className='text-xs text-muted-foreground'>
        绑定后槽内 Claude Code 只能经该出口出网；出口 IP
        与绑定不符时会直接拒绝请求，不会退回宿主 IP。本地代理 = 该机器自身出口。
      </p>
      <Button
        size='sm'
        disabled={write.isPending || unchanged}
        onClick={() => write.mutate()}
      >
        {vm.proxy_id && !choice ? '解绑' : '换绑'}
      </Button>
    </section>
  )
}
