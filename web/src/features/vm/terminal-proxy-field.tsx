import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { proxiesQueryOptions } from '@/features/proxies/queries'
import type { VmProxySnap } from '@/types/panel-vm'
import { terminalPath, useTerminalWrite, type TerminalSlot } from './terminal-slots'

/** 本机出口是宿主机自己的 IP，绑到槽位等于没走代理。 */
function bindable(proxy: VmProxySnap) {
  const id = proxy.id ?? ''
  return (
    !id.startsWith('px-local') &&
    proxy.kind !== 'local' &&
    proxy.enabled !== false &&
    !proxy.blocked_reason &&
    !!proxy.host &&
    Number(proxy.port) > 0
  )
}

function label(proxy: VmProxySnap) {
  return [proxy.label, proxy.id, proxy.host + ':' + proxy.port]
    .filter(Boolean)
    .join(' · ')
}

export function TerminalProxySelect({
  value,
  disabled,
  onChange,
}: {
  value: string
  disabled?: boolean
  onChange: (value: string) => void
}) {
  const pool = useQuery({ ...proxiesQueryOptions(), enabled: !disabled })
  const rows = (pool.data?.proxies ?? []).filter(bindable)
  return (
    <div className='space-y-2'>
      <Label htmlFor='terminal-proxy'>出口代理</Label>
      <select
        id='terminal-proxy'
        className='h-9 w-full rounded-md border bg-transparent px-2 text-sm'
        disabled={disabled}
        value={value}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value=''>不使用代理（走宿主出口）</option>
        {rows.map((proxy) => (
          <option key={proxy.id} value={proxy.id}>
            {label(proxy)}
          </option>
        ))}
      </select>
      <p className='text-xs text-muted-foreground'>
        绑定后槽内 Claude Code 只能经该代理出网；出口 IP 与绑定不符时会直接拒绝请求，不会退回宿主
        IP。
      </p>
    </div>
  )
}

export function TerminalProxyBinding({ vm }: { vm: TerminalSlot }) {
  const [choice, setChoice] = useState(vm.proxy_id ?? '')
  const busy = vm.state !== 'stopped' || vm.active > 0
  const write = useTerminalWrite(
    () =>
      api<TerminalSlot>(terminalPath(vm.id) + '/proxy', {
        method: 'POST',
        body: JSON.stringify({ proxy_id: choice || null }),
      }),
    () => undefined
  )
  const unchanged = (vm.proxy_id ?? '') === choice
  return (
    <section className='space-y-2 rounded-lg border p-3'>
      <div className='text-sm font-medium'>
        出口代理：
        {vm.proxy_id ? (
          <span className='font-mono'>{vm.proxy_id}</span>
        ) : (
          <span className='text-muted-foreground'>未绑定（走宿主出口）</span>
        )}
      </div>
      <TerminalProxySelect
        value={choice}
        disabled={write.isPending || busy}
        onChange={setChoice}
      />
      <Button
        size='sm'
        disabled={write.isPending || busy || unchanged}
        onClick={() => write.mutate()}
      >
        {vm.proxy_id && !choice ? '解绑' : '换绑'}
      </Button>
      {busy ? (
        <p className='text-xs text-muted-foreground'>
          请先停止槽位，再更换或解除出口代理。
        </p>
      ) : null}
    </section>
  )
}
