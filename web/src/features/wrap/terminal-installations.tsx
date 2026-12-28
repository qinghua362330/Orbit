import { useIsFetching, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { Plus } from 'lucide-react'
import { linuxTerminals } from '@/lib/deployment'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { possibleTerminalId } from '@/features/vm/slot-route'
import {
  isTerminalPanel,
  terminalClusterWarning,
  terminalIntegrity,
  terminalListKey,
  terminalModes,
  terminalRuntimes,
  terminalStates,
  useTerminalSlots,
  type TerminalSlot,
} from '@/features/vm/terminal-slots'

function TerminalInstallation({ slot }: { slot: TerminalSlot }) {
  const running = slot.state === 'ready'
  const runtime =
    slot.platform === 'lima'
      ? 'Lima'
      : slot.platform && terminalRuntimes[slot.platform]
  const node =
    slot.node_id && slot.node_id !== 'local'
      ? slot.node_id
      : linuxTerminals
        ? '网关服务器'
        : '本机'
  const version = slot.cli && /^\d+\.\d+\.\d+$/.test(slot.cli) ? slot.cli : null
  return (
    <li className='grid gap-3 p-4 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center sm:px-5 xl:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]'>
      <div className='min-w-0 space-y-1'>
        <div className='flex flex-wrap items-center gap-2'>
          <span className='font-medium wrap-anywhere'>
            {slot.name || slot.id}
          </span>
          <Badge variant={slot.state === 'error' ? 'destructive' : 'secondary'}>
            {terminalStates[slot.state] ?? '状态未知'}
          </Badge>
        </div>
        <p className='text-sm wrap-anywhere text-muted-foreground'>
          {[slot.id, runtime, node].filter(Boolean).join(' · ')}
        </p>
      </div>
      <div className='space-y-1 sm:col-start-1 xl:col-start-auto'>
        <p className='text-sm'>
          {terminalModes[slot.mode]} ·{' '}
          {version
            ? (running ? '运行版本 ' : '上次上报 ') + version
            : '版本未上报'}
        </p>
        {terminalIntegrity(slot) && (
          <p className='text-xs text-muted-foreground'>原版启动校验通过</p>
        )}
      </div>
      {possibleTerminalId(slot.id) && (
        <Button
          asChild
          size='sm'
          variant='outline'
          className='justify-self-start sm:col-start-2 sm:row-span-2 sm:row-start-1 xl:col-start-auto xl:row-auto'
        >
          <Link
            to='/vm/$id'
            params={{ id: slot.id }}
            search={{ source: 'terminal' }}
            aria-label={`查看 ${slot.name || slot.id} 的槽位详情`}
          >
            查看详情
          </Link>
        </Button>
      )}
    </li>
  )
}

// 终端清单和传统内核目录独立加载，绝不把终端槽转换成重装目标。
export function TerminalInstallations({ canImport }: { canImport: boolean }) {
  const client = useQueryClient()
  const { slots, pending, failed, clusterUnavailable } = useTerminalSlots()
  const fetching = useIsFetching({ queryKey: terminalListKey }) > 0
  const stale = client.getQueryState(terminalListKey)?.status === 'error'
  const available = isTerminalPanel()
  const incomplete = failed || stale || clusterUnavailable
  return (
    <section
      id='jump-kernel-vms'
      aria-labelledby='terminal-vms-heading'
      className='space-y-3'
    >
      <div className='flex flex-wrap items-end justify-between gap-3'>
        <div>
          <h3 id='terminal-vms-heading' className='text-lg font-semibold'>
            VM 安装
          </h3>
          <p className='mt-1 text-base text-muted-foreground sm:text-sm'>
            原生槽随环境启动 Claude Code，不参与传统内核重装。
          </p>
        </div>
        {available && !incomplete && slots && (
          <Button asChild className='h-11' variant='outline'>
            {canImport ? (
              <Link to='/import' search={{ tab: undefined }}>
                <Plus aria-hidden />
                创建槽位
              </Link>
            ) : (
              <Link to='/vm' search={{ platform: 'claude' }}>
                管理槽位
              </Link>
            )}
          </Button>
        )}
      </div>
      {!available ? (
        <p role='alert' className='text-sm text-destructive'>
          请在同源 HTTPS 管理面板查看原生槽。
        </p>
      ) : pending ? (
        <p role='status' className='text-sm text-muted-foreground'>
          正在读取原生槽版本…
        </p>
      ) : incomplete ? (
        <div
          role='alert'
          className='flex flex-wrap items-center justify-between gap-2 rounded-lg border p-3 text-sm'
        >
          {failed || stale
            ? slots?.length
              ? '原生槽刷新失败，以下为上次读取的状态。'
              : '无法读取原生槽，请检查终端控制器和访问权限。'
            : terminalClusterWarning}
          <Button
            size='sm'
            variant='outline'
            disabled={fetching}
            onClick={() =>
              void client.refetchQueries({
                queryKey: terminalListKey,
                type: 'active',
              })
            }
          >
            重试
          </Button>
        </div>
      ) : null}
      {available && slots && slots.length > 0 && (
        <ul
          aria-label='原生槽安装状态'
          className='divide-y rounded-xl border bg-card'
        >
          {slots.map((slot) => (
            <TerminalInstallation key={slot.id} slot={slot} />
          ))}
        </ul>
      )}
      {available && !pending && !incomplete && slots?.length === 0 && (
        <p className='rounded-xl border border-dashed py-8 text-center text-muted-foreground'>
          暂无原生槽。
        </p>
      )}
    </section>
  )
}
