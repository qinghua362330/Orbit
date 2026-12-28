import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { sessionEpoch } from '@/lib/session'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { canRun, sameTerminal, type TerminalCommand } from './terminal-commands'
import { parseEgress, egressLabel, egressKey } from './terminal-proxy-field'
import {
  terminalIntegrity,
  terminalListKey,
  terminalPath,
  terminalProxyId,
  terminalStatus,
  type TerminalSlot,
} from './terminal-slots'
import { terminalSubscriptionOptions } from './terminal-subscription'
import { checkTerminalWriter } from './terminal-write'
import { useCloseGuard } from './vm-write-guard'

export function canRecheck(slot: TerminalSlot) {
  return (
    slot.state === 'ready' &&
    Number.isSafeInteger(slot.since) &&
    (slot.since ?? 0) > 0 &&
    (slot.proxy_id === null || !!terminalProxyId(slot.proxy_id))
  )
}

export function recoveryMatches(start: TerminalSlot, current?: TerminalSlot) {
  return (
    !!current &&
    sameTerminal(start, current) &&
    start.since === current.since &&
    start.proxy_id === current.proxy_id &&
    start.state === current.state
  )
}

export async function recheckTerminal(slot: TerminalSlot) {
  if (!canRecheck(slot)) throw new Error('请刷新列表并确认槽位仍在运行')
  const reply = await api<{ check?: unknown }>(
    terminalPath(slot.id) + '/recover',
    {
      method: 'POST',
      mode: 'same-origin',
      redirect: 'error',
      cache: 'no-store',
      signal: AbortSignal.timeout(15000),
      body: JSON.stringify({ since: slot.since, proxy_id: slot.proxy_id }),
    }
  )
  if (
    reply?.check === 'passed' ||
    reply?.check === 'pending' ||
    reply?.check === 'blocked'
  )
    return reply.check
  throw new Error('无法确认复查结果')
}

const authLabels = {
  ok: '已识别订阅',
  signed_out: '未登录，请重新授权',
  unavailable: '暂时无法确认',
  busy: '正在执行，请稍后复查',
  unknown: '尚未识别套餐',
  unsupported: '需升级槽内服务',
}

export function TerminalRecoveryDialog({
  slot,
  current,
  command,
  close,
  focusCheck,
}: {
  slot: TerminalSlot
  current?: TerminalSlot
  command: TerminalCommand
  close: () => void
  focusCheck: boolean
}) {
  const client = useQueryClient()
  const same = recoveryMatches(slot, current)
  const ready = same && slot.state === 'ready'
  const native = slot.mode === 'native'
  const integrity = terminalIntegrity(slot)
  const subscription = useQuery({
    ...terminalSubscriptionOptions(slot),
    enabled: ready && native,
    refetchOnMount: 'always',
    refetchInterval: false,
  })
  const probe = useQuery({
    queryKey: [
      ...egressKey(slot.id),
      'diagnosis',
      slot.platform,
      slot.node_id,
      slot.proxy_id,
      slot.since,
      slot.state,
    ],
    enabled: same,
    staleTime: 0,
    retry: false,
    gcTime: 0,
    meta: { silent: true },
    queryFn: async ({ signal }) =>
      parseEgress(
        await api(terminalPath(slot.id) + '/egress', {
          method: 'GET',
          cache: 'no-store',
          mode: 'same-origin',
          redirect: 'error',
          signal: AbortSignal.any([signal, AbortSignal.timeout(15000)]),
        })
      ),
  })
  const finding = probe.isError || probe.isPaused ? null : probe.data
  const mismatch =
    finding?.binding === 'changed' || finding?.binding === 'unavailable'
  const recovery = useMutation({
    networkMode: 'always',
    retry: false,
    gcTime: 0,
    meta: { vmWrite: true },
    mutationFn: () => {
      checkTerminalWriter(sessionEpoch(), client)
      return recheckTerminal(slot)
    },
    onSettled: async () => {
      await Promise.all([
        client.invalidateQueries({ queryKey: terminalListKey }),
        client.invalidateQueries({ queryKey: egressKey(slot.id) }),
      ])
    },
  })
  function act(action: Parameters<TerminalCommand>[0]) {
    if (!current || !same || recovery.isPending) return
    close()
    command(action, [current])
  }
  const working = recovery.isPending
  const onOpenChange = useCloseGuard((open) => {
    if (!open) close()
  })
  const blocker = working
    ? '正在复查出口…'
    : !canRecheck(slot)
      ? '未取得本次启动时间或代理编号，请先刷新槽位列表。'
      : probe.isFetching
        ? '正在读取出口状态…'
        : !finding
          ? '无法读取出口状态，请刷新后重试。'
          : mismatch
            ? egressLabel(slot, finding)
            : undefined
  const auth =
    subscription.isError || subscription.isPaused
      ? undefined
      : subscription.data?.status
  return (
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {focusCheck ? '恢复状态' : '恢复服务'} · {slot.name}
          </DialogTitle>
          <DialogDescription>
            检查本次启动、订阅和出口。复查不会发送模型消息，也不会更换代理或覆盖登录。
          </DialogDescription>
        </DialogHeader>
        {!same || !current ? (
          <p role='alert'>槽位已变化，请关闭后重新打开。</p>
        ) : (
          <>
            <dl className='grid grid-cols-[auto_1fr] gap-x-4 gap-y-3 text-sm'>
              <dt>槽位</dt>
              <dd>{terminalStatus(slot)}</dd>
              <dt>连接</dt>
              <dd>{current.active} 个活动连接</dd>
              {ready && (
                <>
                  <dt>官方程序</dt>
                  <dd>
                    {integrity
                      ? '启动校验通过 · ' + integrity.version
                      : '未取得启动校验结果'}
                  </dd>
                </>
              )}
              {ready && native && (
                <>
                  <dt>账号</dt>
                  <dd>
                    {subscription.isFetching
                      ? '检查中…'
                      : auth
                        ? authLabels[auth]
                        : '暂时无法确认'}
                  </dd>
                </>
              )}
              <dt>出口</dt>
              <dd role='status'>
                {probe.isFetching ? '正在读取…' : egressLabel(slot, finding)}
              </dd>
            </dl>
            {working ? (
              <p role='status'>等待后台检查本次启动的出口…</p>
            ) : recovery.isError ? (
              <p role='alert'>复查未完成，请刷新状态后重试。</p>
            ) : recovery.data === 'pending' && finding?.check !== 'passed' ? (
              <p role='status'>后台还没有确认结果，请稍后刷新。</p>
            ) : recovery.data === 'blocked' && finding?.check === 'blocked' ? (
              <p role='alert'>出口仍未通过。请核对代理配置。</p>
            ) : recovery.data === 'passed' &&
              finding?.check === 'passed' &&
              !mismatch ? (
              <p role='status'>
                本次出口检查通过。模型调用需在接口页单独验证。
              </p>
            ) : null}
            {ready &&
            blocker &&
            !working &&
            !mismatch &&
            (!canRecheck(slot) || !probe.isFetching) ? (
              <p role='status' className='text-xs text-muted-foreground'>
                {blocker}
              </p>
            ) : null}
            <div className='flex flex-wrap gap-2'>
              {ready && (
                <Button
                  size='sm'
                  disabled={!!blocker}
                  title={blocker}
                  onClick={() => {
                    if (!blocker) recovery.mutate()
                  }}
                >
                  {working ? '正在复查…' : '复查出口'}
                </Button>
              )}
              {ready &&
                native &&
                auth === 'signed_out' &&
                (slot.platform === 'docker' || slot.platform === 'kvm') && (
                  <Button
                    size='sm'
                    variant='outline'
                    disabled={working}
                    onClick={() => act('login')}
                  >
                    重新授权
                  </Button>
                )}
              {canRun(current, 'start') && current.mode !== 'deepseek' && (
                <Button
                  size='sm'
                  disabled={working}
                  onClick={() => act('start')}
                >
                  启动
                </Button>
              )}
              {ready && canRun(current, 'restart') && !mismatch && (
                <Button
                  size='sm'
                  variant='outline'
                  disabled={working}
                  onClick={() => act('restart')}
                >
                  重启
                </Button>
              )}
              {ready && mismatch && canRun(current, 'stop') && (
                <Button
                  size='sm'
                  variant='outline'
                  disabled={working}
                  onClick={() => act('stop')}
                >
                  停止后换绑
                </Button>
              )}
              {slot.state === 'stopped' &&
                (slot.platform === 'docker' || slot.platform === 'kvm') && (
                  <Button
                    size='sm'
                    variant='outline'
                    disabled={working}
                    onClick={() => act('proxy')}
                  >
                    代理配置
                  </Button>
                )}
              {ready && (
                <Button
                  size='sm'
                  variant='outline'
                  disabled={working}
                  onClick={() => act('api')}
                >
                  接口信息
                </Button>
              )}
            </div>
            <DialogFooter>
              <Button
                variant='outline'
                disabled={
                  working || probe.isFetching || subscription.isFetching
                }
                onClick={() => {
                  void probe.refetch()
                  if (ready && native) void subscription.refetch()
                  void client.invalidateQueries({ queryKey: terminalListKey })
                }}
              >
                刷新状态
              </Button>
              <Button disabled={working} onClick={() => onOpenChange(false)}>
                关闭
              </Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}
