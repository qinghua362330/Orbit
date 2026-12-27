import {
  lazy,
  Suspense,
  useCallback,
  useRef,
  useState,
  useSyncExternalStore,
} from 'react'
import {
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { meQueryOptions } from '@/features/auth/queries'
import { dashboardQueryOptions } from '@/features/overview/queries'
import { proxiesQueryOptions } from '@/features/proxies/queries'
import { vmsListQueryOptions } from '@/features/vm/queries'
import { quotaProbeNotice } from '@/features/vm/terminal-quota'
import { isTerminalPanel, terminalListKey } from '@/features/vm/terminal-slots'
import type { FleetDialogKind } from './fleet-dialogs'
import { fleetMode, probeFleet } from './terminal-probe'

// 维护弹窗点开才下载；提交期间弹窗不能关闭，所以按钮不用再显示加载态。
const FleetDialogs = lazy(() =>
  import('./fleet-dialogs').then((m) => ({ default: m.FleetDialogs }))
)

function errorText(value: unknown): string {
  if (!value) return ''
  if (typeof value === 'string') return value
  if (value instanceof Error) return value.message
  if (typeof value === 'object') {
    const rec = value as Record<string, unknown>
    const nested = rec.error as Record<string, unknown> | undefined
    return String(
      rec.message ||
        nested?.message ||
        rec.code ||
        nested?.code ||
        JSON.stringify(value)
    )
  }
  return String(value)
}

async function invalidateFleet(qc: QueryClient) {
  await Promise.all([
    qc.invalidateQueries({ queryKey: terminalListKey }),
    qc.invalidateQueries({ queryKey: ['panel', 'terminal-usage'] }),
    qc.invalidateQueries({ queryKey: dashboardQueryOptions().queryKey }),
    qc.invalidateQueries({ queryKey: proxiesQueryOptions().queryKey }),
    qc.invalidateQueries({ queryKey: vmsListQueryOptions().queryKey }),
    qc.invalidateQueries({
      predicate: (q) =>
        Array.isArray(q.queryKey) &&
        q.queryKey[0] === 'panel' &&
        q.queryKey[1] === 'vm',
    }),
  ])
}

// 页头只观察已加载的清单。清单未返回时不可把终端槽交给传统批量接口。
function useFleetMode(qc: QueryClient, onVmPage: boolean) {
  const subscribe = useCallback(
    (notify: () => void) =>
      qc.getQueryCache().subscribe((event) => {
        if (event.type === 'updated' || event.type === 'removed') notify()
      }),
    [qc]
  )
  const snapshot = () => fleetMode(qc, onVmPage)
  return useSyncExternalStore(subscribe, snapshot, snapshot)
}

export function FleetActions({
  onRefresh,
  isVmPage = false,
}: {
  onRefresh?: (qc: QueryClient) => Promise<void> | void
  isVmPage?: boolean
} = {}) {
  const qc = useQueryClient()
  const me = useQuery(meQueryOptions())
  const mode = useFleetMode(qc, isVmPage)
  const terminalOnly = mode !== 'legacy'
  // 额度探测、全槽更新、重装内核都是管理员接口，其它角色点了只会 403。
  const canManage = me.data?.role === 'admin'
  const [dialog, setDialog] = useState<FleetDialogKind | null>(null)
  const [opened, setOpened] = useState(false)
  const openDialog = (kind: FleetDialogKind) => {
    setOpened(true)
    setDialog(kind)
  }
  const moreBtnRef = useRef<HTMLButtonElement>(null)
  const returnFocusRef = useRef<HTMLButtonElement | null>(null)
  const refresh = useMutation({
    mutationFn: () => Promise.all([invalidateFleet(qc), onRefresh?.(qc)]),
    onSuccess: () => toast.success('已刷新'),
  })
  const probe = useMutation({
    mutationFn: () => probeFleet(qc),
    networkMode: isTerminalPanel() ? 'always' : 'online',
    retry: false,
    onSuccess: async ({ items, skipped, warnings }) => {
      const omitted = skipped ? ` · 跳过 ${skipped} 个非原生或未运行的槽` : ''
      const warning = warnings.length ? ` · ${warnings.join('，')}` : ''
      const ok = items.filter((x) => x && x.ok).length
      const failed = items.filter((x) => x && !x.ok)
      if (failed.length) {
        const reasons = failed
          .slice(0, 2)
          .map(
            (x) => `${x.vm_id || x.id || '?'} ${errorText(x.error) || '失败'}`
          )
          .join('；')
        toast.error(
          `探测 ${ok}/${items.length} · 失败 ${failed.length}${reasons ? ` · ${reasons}` : ''}${omitted}${warning}`
        )
      } else if (warnings.length) {
        toast.error(
          items.length
            ? `已探测 ${ok} 个槽${omitted}${warning}`
            : warnings.join('，')
        )
      } else if (items.length) {
        toast.success(`探测完成 ${ok}/${items.length}${omitted}`)
      } else {
        toast.info(`没有可探测的槽位${omitted}`)
      }
      await invalidateFleet(qc)
    },
    onError: (error: Error) => toast.error(error.message),
  })
  // 保留原菜单与快捷键顺序。终端槽没有传统内核，不调用原虚拟机的维护接口。
  const extraActions: [
    string,
    boolean,
    () => void,
    string | undefined,
    string?,
  ][] = [
    [
      '额度探测',
      probe.isPending,
      () => probe.mutate(),
      mode === 'inactive'
        ? '仅运行中的原生 Claude Code 槽可读取 /usage 额度'
        : undefined,
      quotaProbeNotice,
    ],
    [
      '全槽更新',
      false,
      () => openDialog('fleet'),
      '全槽更新仅适用于使用托管内核的槽位',
    ],
    [
      '重装当前内核',
      false,
      () => openDialog('kernel'),
      '原生 Claude Code 无需重装托管内核',
    ],
  ]
  return (
    <div className='flex items-center md:gap-2'>
      <Button
        variant='outline'
        size='sm'
        aria-label='刷新'
        title='刷新'
        className='max-md:size-11 max-md:border-0 max-md:bg-transparent max-md:px-0 max-md:shadow-none max-md:dark:bg-transparent'
        onClick={() => refresh.mutate()}
        loading={refresh.isPending}
      >
        <RefreshCw aria-hidden='true' className='size-4 md:hidden' />
        <span className='hidden md:inline'>刷新</span>
      </Button>
      {canManage ? (
        <>
          {extraActions.map(([label, pending, run, hint, tip]) => (
            <Button
              key={label}
              variant='outline'
              size='sm'
              className='hidden aria-disabled:cursor-help md:inline-flex'
              title={terminalOnly ? (hint ?? tip) : undefined}
              aria-disabled={(terminalOnly && !!hint) || undefined}
              onClick={(e) => {
                if (terminalOnly && hint) {
                  toast.info(hint)
                  return
                }
                returnFocusRef.current = e?.currentTarget ?? null
                run()
              }}
              loading={pending}
            >
              {label}
            </Button>
          ))}
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                ref={moreBtnRef}
                variant='outline'
                size='icon'
                aria-label='更多全局操作'
                title='更多全局操作'
                className='size-11 border-0 bg-transparent text-base leading-none shadow-none md:hidden dark:bg-transparent'
              >
                ⋯
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align='end'>
              {extraActions.map(([label, pending, run, hint, tip]) => (
                <DropdownMenuItem
                  key={label}
                  disabled={pending}
                  title={terminalOnly ? (hint ?? tip) : undefined}
                  onSelect={() => {
                    if (terminalOnly && hint) {
                      toast.info(hint)
                      return
                    }
                    returnFocusRef.current = moreBtnRef.current
                    run()
                  }}
                >
                  {label}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
        </>
      ) : null}

      {opened && !terminalOnly && canManage ? (
        <Suspense fallback={null}>
          <FleetDialogs
            open={dialog}
            onClose={() => setDialog(null)}
            returnFocusRef={returnFocusRef}
            moreBtnRef={moreBtnRef}
            invalidate={() => invalidateFleet(qc)}
          />
        </Suspense>
      ) : null}
    </div>
  )
}
