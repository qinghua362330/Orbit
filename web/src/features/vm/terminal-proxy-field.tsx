import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import type { ProxyPoolPayload } from '@/types/panel-proxy'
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
import { meQueryOptions } from '@/features/auth/queries'
import {
  proxyBindable,
  proxyIsLocal,
  proxyOptionLabel,
} from '@/features/proxies/proxy-sort'
import { PROXIES_QUERY_KEY } from '@/features/proxies/queries'
import { useCreateExit } from './create-exit-field'
import {
  isTerminalPanel,
  terminalListKey,
  terminalPath,
  terminalProxyId,
  useTerminalWrite,
  type TerminalSlot,
} from './terminal-slots'
import { useWriteBusy } from './vm-write-guard'

type Egress = {
  binding: 'current' | 'changed' | 'unavailable' | 'local' | 'unbound'
  check: 'passed' | 'blocked' | 'pending'
}

// Keep the public enum pair only. A successful check can still describe the
// previous binding, so the binding comparison always takes precedence.
export function parseEgress(value: unknown): Egress | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null
  const { binding, check } = value as Partial<Egress>
  if (
    binding !== 'current' &&
    binding !== 'changed' &&
    binding !== 'unavailable' &&
    binding !== 'local' &&
    binding !== 'unbound'
  )
    return null
  if (check !== 'passed' && check !== 'blocked' && check !== 'pending')
    return null
  return { binding, check }
}

export function egressLabel(vm: TerminalSlot, data?: Egress | null) {
  if (!data) return '出口状态未知'
  if (data.binding === 'changed')
    return vm.state === 'stopped'
      ? '代理池已更新，请同步出口'
      : '代理池已更新，停止槽位后同步出口'
  if (data.binding === 'unavailable') return '绑定配置不可用，请检查代理池'
  const label =
    data.binding === 'current'
      ? '绑定与代理池一致'
      : data.binding === 'local'
        ? '节点本机出口'
        : '未绑定代理'
  if (
    vm.state !== 'ready' ||
    (data.binding !== 'current' && data.check === 'pending')
  )
    return label
  const check =
    data.check === 'passed'
      ? '出口检查通过'
      : data.check === 'blocked'
        ? '出口检查未通过，请检查代理'
        : '等待出口检查'
  return label + ' · ' + check
}

export function egressKey(id: string) {
  return ['panel', 'terminal-egress', id] as const
}

function EgressStatus({ vm }: { vm: TerminalSlot }) {
  const path = terminalPath(vm.id) + '/egress'
  const result = useQuery({
    queryKey: [
      ...egressKey(vm.id),
      path,
      vm.platform,
      vm.node_id,
      vm.since,
      vm.state,
      terminalProxyId(vm.proxy_id),
    ],
    queryFn: async ({ signal, client }) => {
      if (
        !isTerminalPanel() ||
        client.getQueryData(meQueryOptions().queryKey)?.role !== 'admin'
      )
        return null
      try {
        return parseEgress(
          await api<unknown>(path, {
            method: 'GET',
            mode: 'same-origin',
            redirect: 'error',
            cache: 'no-store',
            signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
          })
        )
      } catch {
        return null
      }
    },
    retry: false,
    staleTime: 15_000,
    gcTime: 0,
    refetchInterval: ({ state }) =>
      vm.state === 'ready' && state.data
        ? state.data.binding === 'current' && state.data.check === 'pending'
          ? 15_000
          : 60_000
        : false,
    refetchIntervalInBackground: false,
    meta: { silent: true },
  })
  const data = result.isPaused || result.isError ? null : result.data
  const warning =
    data?.binding === 'changed' ||
    data?.binding === 'unavailable' ||
    data?.check === 'blocked'
  return (
    <span
      role='status'
      className={
        warning
          ? 'text-xs text-[color:var(--status-warn)]'
          : 'text-xs text-muted-foreground'
      }
    >
      {result.isLoading ? '正在读取出口状态…' : egressLabel(vm, data)}
    </span>
  )
}

/**
 * 槽位详情里的出口：和原版创建槽位同一套出口选择（本地代理 / socks5 / 自动分配），
 * 换绑时提交代理池条目编号；清空 = 解绑。
 */
export function TerminalProxyBinding({ vm }: { vm: TerminalSlot }) {
  if (!isTerminalPanel()) return <ProxySummary vm={vm} />
  return <PanelBinding vm={vm} />
}

function PanelBinding({ vm }: { vm: TerminalSlot }) {
  // The slot inventory owns /me. Merely viewing a summary never loads the pool.
  const me = useQuery(meQueryOptions(false))
  const admin = me.data?.role === 'admin' && !me.isError && !me.isPaused
  if (admin && vm.state === 'stopped' && vm.active === 0)
    return (
      <ProxyEditor
        key={[vm.id, vm.node_id, vm.since, terminalProxyId(vm.proxy_id)].join(
          ':'
        )}
        vm={vm}
      />
    )
  return <ProxySummary vm={vm} admin={admin} />
}

function ProxySummary({ vm, admin }: { vm: TerminalSlot; admin?: boolean }) {
  // 运行时只能查看绑定。只展示控制器的公开编号，不加载带凭证的代理池。
  const id = terminalProxyId(vm.proxy_id)
  const binding =
    vm.proxy_id === undefined
      ? '未提供代理编号'
      : !vm.proxy_id
        ? '未绑定（走宿主出口）'
        : !id
          ? '已绑定'
          : proxyIsLocal({ id })
            ? '节点本机 · ' + id
            : id
  return (
    <div className='flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b px-4 py-2 text-xs sm:px-6'>
      <span className='min-w-0 wrap-anywhere'>出口代理：{binding}</span>
      {admin ? <EgressStatus vm={vm} /> : null}
      {vm.state !== 'stopped' ? (
        <span className='text-muted-foreground'>停止槽位后可换绑</span>
      ) : admin && vm.active !== 0 ? (
        <span className='text-muted-foreground'>
          仍有活动连接，请先结束会话再换绑
        </span>
      ) : null}
    </div>
  )
}

// Radix 的空字符串表示清空选择。保留两个不会与代理编号冲突的显示值。
const UNBOUND = ':unbound'
const HIDDEN = ':hidden'

function ProxyEditor({ vm }: { vm: TerminalSlot }) {
  const client = useQueryClient()
  const writing = useWriteBusy()
  const exit = useCreateExit(vm.node_id ?? '')
  const id = terminalProxyId(vm.proxy_id)
  const initial =
    vm.proxy_id === null || vm.proxy_id === '' ? UNBOUND : (id ?? HIDDEN)
  const fallback =
    vm.proxy_id === undefined ? '未提供代理编号' : (id ?? '已绑定')
  const [choice, setChoice] = useState(initial)
  const options = exit.options.flatMap((proxy) => {
    const value = terminalProxyId(proxy.id)
    return value ? [{ ...proxy, id: value }] : []
  })
  const current = options.find((p) => p.id === id)
  // useCreateExit excludes full entries. Refreshing this slot's existing
  // binding does not allocate another seat. Use that same pool cache only.
  const bound =
    id && exit.visible
      ? client
          .getQueryData<ProxyPoolPayload>(PROXIES_QUERY_KEY)
          ?.proxies?.find((p) => p.id === id)
      : undefined
  const syncable = !!bound && proxyBindable(bound) && !proxyIsLocal(bound)
  const syncing = choice === initial && syncable
  const valid =
    choice === initial
      ? syncable
      : choice === UNBOUND
        ? !!vm.proxy_id
        : options.some((p) => p.id === choice)
  const write = useTerminalWrite(
    () => {
      if (
        !valid ||
        !isTerminalPanel() ||
        client.getQueryData(meQueryOptions().queryKey)?.role !== 'admin'
      )
        throw new Error('请重新选择可用的出口。')
      const slots = client.getQueryData<TerminalSlot[]>(terminalListKey)
      if (
        slots &&
        !slots.some(
          (row) =>
            row.id === vm.id &&
            row.node_id === vm.node_id &&
            row.since === vm.since &&
            row.proxy_id === vm.proxy_id &&
            row.state === 'stopped' &&
            row.active === 0
        )
      )
        throw new Error('槽位状态已变更，请刷新后重试。')
      return api<TerminalSlot>(terminalPath(vm.id) + '/proxy', {
        method: 'POST',
        mode: 'same-origin',
        redirect: 'error',
        body: JSON.stringify({ proxy_id: choice === UNBOUND ? null : choice }),
      })
    },
    (slot) => {
      void client.resetQueries({ queryKey: egressKey(slot.id) })
    },
    { action: 'proxy', slot: vm, proxy: choice === UNBOUND ? null : choice }
  )
  return (
    <section className='space-y-2 rounded-lg border p-3'>
      <div className='text-sm font-medium'>
        出口代理：
        {initial !== UNBOUND ? (
          <span>
            {current
              ? proxyOptionLabel(current, exit.poolLimit, exit.labelOpts)
              : fallback}
          </span>
        ) : (
          <span className='text-muted-foreground'>未绑定（走宿主出口）</span>
        )}
      </div>
      <EgressStatus vm={vm} />
      <div className='space-y-1'>
        <Label htmlFor='terminal-proxy-rebind'>更换出口</Label>
        <Select
          value={choice}
          onValueChange={setChoice}
          disabled={write.isPending}
        >
          <SelectTrigger id='terminal-proxy-rebind' aria-label='出口代理'>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={UNBOUND}>不绑定（走宿主出口）</SelectItem>
            {initial !== UNBOUND && !current && (
              <SelectItem disabled={!syncable} value={initial}>
                {fallback}
              </SelectItem>
            )}
            {options.map((p) => (
              <SelectItem key={p.id} value={p.id}>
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
      <div className='flex gap-2'>
        <Button
          type='button'
          size='sm'
          disabled={write.isPending || !valid}
          onClick={() => {
            if (!writing('换绑出口')) write.mutate()
          }}
        >
          {write.isPending
            ? '正在提交…'
            : syncing
              ? '同步出口'
              : vm.proxy_id && choice === UNBOUND
                ? '解绑'
                : '换绑'}
        </Button>
        {choice !== initial ? (
          <Button
            type='button'
            size='sm'
            variant='ghost'
            disabled={write.isPending}
            onClick={() => setChoice(initial)}
          >
            取消
          </Button>
        ) : null}
      </div>
    </section>
  )
}
