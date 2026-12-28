import { useState, type ReactNode } from 'react'
import {
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { ChevronDown, RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Switch } from '@/components/ui/switch'
import { terminalStates, type TerminalSlot } from './terminal-slots'
import {
  canManagePolicy,
  policyFields,
  policyIssue,
  policyLabels,
  policyOptions,
  policyWrites,
  sameFlags,
  savePolicies,
  type TerminalFlags,
  type TerminalPolicy,
} from './terminal-telemetry'

export function PolicyControls({
  flags,
  onEdit,
  locked,
}: {
  flags: TerminalFlags
  onEdit: (flags: TerminalFlags) => void
  locked: boolean
}) {
  return (
    <div className='grid gap-x-6 gap-y-3 sm:grid-cols-2'>
      {policyFields.map((key) => {
        const master = key === 'disable_nonessential_traffic'
        const forced = !master && flags.disable_nonessential_traffic
        return (
          <div key={key} className={master ? 'sm:col-span-2' : ''}>
            <label className='flex items-center justify-between gap-2 text-sm'>
              {policyLabels[key]}
              <Switch
                aria-label={policyLabels[key]}
                disabled={locked || forced}
                checked={forced || flags[key]}
                onCheckedChange={(checked) =>
                  onEdit({ ...flags, [key]: checked })
                }
              />
            </label>
            {master && (
              <p className='mt-1 text-xs text-muted-foreground'>
                开启后下方四项全部关闭。关掉总开关后，按各项选择执行。
              </p>
            )}
          </div>
        )
      })}
    </div>
  )
}

export function TerminalTelemetryEditor({
  slot,
  expanded = false,
  picker,
}: {
  slot: TerminalSlot
  expanded?: boolean
  picker?: ReactNode
}) {
  const ready = canManagePolicy(slot)
  const client = useQueryClient()
  const query = useQuery(policyOptions(slot))
  const [open, setOpen] = useState(expanded)
  const [edit, setEdit] = useState<TerminalPolicy>()
  const locked = useIsMutating({ mutationKey: policyWrites }) > 0
  const save = useMutation({
    networkMode: 'always',
    mutationKey: policyWrites,
    retry: false,
    gcTime: 0,
    meta: { vmWrite: true },
    mutationFn: (draft: TerminalPolicy) =>
      savePolicies(client, [slot], draft, draft.revision),
    onSuccess: (result) => {
      if (result.verified.length) setEdit(undefined)
    },
  })
  const stored = query.data
  const draft = edit ?? stored
  const dirty = stored && edit && !sameFlags(stored, edit)
  const conflict = !!(stored && edit && edit.revision !== stored.revision)
  const alert = query.error
    ? policyIssue(query.error)
    : conflict
      ? '设置已被更新，请重新读取。'
      : save.error
        ? policyIssue(save.error)
        : save.data?.failed[0]?.message
  const state = !ready
    ? terminalStates[slot.state] + '，启动后可设置'
    : query.error
      ? '读取失败'
      : !stored
        ? '正在读取…'
        : stored.disable_nonessential_traffic
          ? '非必要流量已关闭'
          : stored.disable_telemetry
            ? '产品遥测已关闭'
            : '允许产品遥测'
  return (
    <section className='min-w-0 space-y-3 p-4' aria-label={slot.name + ' 遥测'}>
      <div className='flex flex-wrap items-center gap-2'>
        {picker}
        <div className='min-w-0 flex-1'>
          <h4 className='text-sm font-medium break-all'>{slot.name}</h4>
          <div className='text-xs text-muted-foreground'>
            {slot.id} · {state}
          </div>
        </div>
        {ready && (
          <Button
            type='button'
            variant='ghost'
            size='sm'
            disabled={locked || query.isFetching}
            title='重新读取并放弃本槽尚未保存的更改'
            onClick={() => {
              setEdit(undefined)
              save.reset()
              void query.refetch()
            }}
          >
            <RefreshCw className='size-3.5' />
            重新读取
          </Button>
        )}
        {ready && !expanded && (
          <Button
            type='button'
            variant='outline'
            size='sm'
            aria-expanded={open}
            disabled={!stored}
            onClick={() => setOpen(!open)}
          >
            {open ? '收起' : dirty ? '未保存' : '设置'}
            <ChevronDown className={open ? 'rotate-180' : ''} />
          </Button>
        )}
      </div>
      {ready && alert && (
        <p role='alert' className='text-sm text-destructive'>
          {alert}
        </p>
      )}
      {ready && open && draft && (
        <div className='space-y-4'>
          <PolicyControls
            flags={draft}
            locked={locked || !!query.error || conflict}
            onEdit={(flags) => {
              save.reset()
              setEdit({ ...flags, revision: draft.revision })
            }}
          />
          <div className='flex flex-wrap items-center justify-between gap-2'>
            <p
              className='max-w-prose text-xs text-muted-foreground'
              role='status'
            >
              {save.data?.verified.length && !alert ? '保存并回读一致。' : ''}
              仅新启动的 Claude Code 进程采用新设置。已打开的终端需断开后重进。
            </p>
            <div className='flex gap-2'>
              {dirty && (
                <Button
                  size='sm'
                  variant='ghost'
                  type='button'
                  disabled={locked}
                  onClick={() => {
                    setEdit(undefined)
                    save.reset()
                  }}
                >
                  撤销
                </Button>
              )}
              <Button
                type='button'
                size='sm'
                disabled={
                  !dirty ||
                  locked ||
                  conflict ||
                  !!query.error ||
                  query.isFetching
                }
                loading={save.isPending}
                onClick={() => save.mutate(draft)}
              >
                保存本槽
              </Button>
            </div>
          </div>
        </div>
      )}
    </section>
  )
}
