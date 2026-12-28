import { useState } from 'react'
import {
  useIsMutating,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { sameTerminal } from '@/features/vm/terminal-commands'
import {
  isTerminalPanel,
  terminalClusterWarning,
  useTerminalSlots,
  type TerminalSlot,
} from '@/features/vm/terminal-slots'
import {
  canManagePolicy,
  policyIssue,
  policyWrites,
  savePolicies,
  type TerminalFlags,
} from '@/features/vm/terminal-telemetry'
import {
  PolicyControls,
  TerminalTelemetryEditor,
} from '@/features/vm/terminal-telemetry-editor'
import { GroupCard } from './fields'

const defaults: TerminalFlags = {
  disable_nonessential_traffic: true,
  disable_telemetry: true,
  disable_error_reporting: true,
  disable_feedback_survey: true,
  disable_feedback_command: true,
}

export function TerminalTelemetry() {
  return isTerminalPanel() ? (
    <div className='set-sheet mb-3'>
      <NativePolicyList />
    </div>
  ) : null
}

function NativePolicyList() {
  const { slots, pending, failed, clusterUnavailable } = useTerminalSlots()
  const native = slots?.filter((slot) => slot.mode === 'native') ?? []
  const running = native.filter(canManagePolicy)
  const [selection, select] = useState<TerminalSlot[]>([])
  const selected = running.filter((slot) =>
    selection.some((s) => sameTerminal(s, slot))
  )
  const [batch, open] = useState<TerminalSlot[]>([])
  const [flags, change] = useState(defaults)
  const client = useQueryClient()
  const [shown, show] = useState(6)
  const save = useMutation({
    networkMode: 'always',
    mutationKey: policyWrites,
    meta: { vmWrite: true },
    retry: false,
    gcTime: 0,
    mutationFn: () => savePolicies(client, batch, flags),
    onSuccess: (result) => {
      open([])
      select(batch.filter((s) => !result.verified.includes(s.id)))
    },
  })
  const writing = useIsMutating({ mutationKey: policyWrites }) > 0
  const all = !!running.length && selected.length === running.length
  return (
    <GroupCard
      title='原生 Claude Code 槽'
      note='Docker 和 KVM 原生槽默认关闭非必要流量。每槽单独保存并回读，传统 VM 设置不影响这里。订阅额度由独立进程按需查询，禁用遥测、错误报告和反馈，不改本页设置。'
    >
      {pending ? (
        <p role='status' className='set-hint'>
          正在读取原生槽…
        </p>
      ) : failed ? (
        <p role='alert' className='set-hint'>
          无法读取原生槽，请检查控制器连接。
        </p>
      ) : !native.length && !clusterUnavailable ? (
        <p className='set-hint'>还没有原生 Claude Code 槽。</p>
      ) : null}
      {clusterUnavailable ? (
        <p role='alert' className='set-hint'>
          {terminalClusterWarning}
        </p>
      ) : null}
      {native.length ? (
        <>
          <div className='flex flex-wrap items-center justify-between gap-2 py-3 text-sm'>
            <label className='inline-flex items-center gap-2'>
              <Checkbox
                checked={all || (selected.length ? 'indeterminate' : false)}
                disabled={!running.length || writing}
                aria-label='选择全部运行中的原生槽'
                onCheckedChange={(value) =>
                  select(value === true ? running : [])
                }
              />
              运行中 {running.length} / {native.length} · 已选 {selected.length}
            </label>
            <Button
              type='button'
              variant='outline'
              size='sm'
              disabled={!selected.length || writing}
              onClick={() => {
                change(defaults)
                save.reset()
                open(selected)
              }}
            >
              批量设置
            </Button>
          </div>
          {save.data ? (
            <div className='mb-3 text-sm' role='status'>
              已核对 {save.data.verified.length} 台，未完成{' '}
              {save.data.failed.length} 台。新设置在下次启动 Claude Code
              后生效。
              {save.data.failed.map((f) => (
                <p key={f.slot} className='text-destructive'>
                  {f.slot} · {f.message}
                </p>
              ))}
            </div>
          ) : null}
          <div className='divide-y rounded-xl border'>
            {native.slice(0, shown).map((slot) => (
              <TerminalTelemetryEditor
                key={[
                  slot.id,
                  slot.platform,
                  slot.node_id,
                  slot.name,
                  slot.state,
                ].join('/')}
                slot={slot}
                picker={
                  <Checkbox
                    aria-label={'选择 ' + slot.name}
                    disabled={writing || !canManagePolicy(slot)}
                    checked={selected.includes(slot)}
                    onCheckedChange={(checked) =>
                      select(
                        checked === true
                          ? [...selected, slot]
                          : selected.filter((s) => s !== slot)
                      )
                    }
                  />
                }
              />
            ))}
          </div>
          {shown < native.length && (
            <Button
              type='button'
              variant='ghost'
              size='sm'
              onClick={() => show(shown + 6)}
            >
              显示更多槽位（剩余 {native.length - shown} 台）
            </Button>
          )}
          <ConfirmDialog
            open={!!batch.length}
            onOpenChange={(v) => {
              if (!v && !save.isPending) open([])
            }}
            title={'统一设置 ' + batch.length + ' 台原生槽的遥测？'}
            desc={
              <span>
                将覆盖所选槽的五项配置。新设置仅对新启动的进程生效，已开的终端请断开后重进。
                <span className='mt-2 block max-h-28 overflow-auto break-words'>
                  {batch.map((s) => s.name + '（' + s.id + '）').join('、')}
                </span>
              </span>
            }
            disabled={writing}
            isLoading={save.isPending}
            handleConfirm={() => save.mutate()}
            confirmText='保存并核对'
          >
            <PolicyControls flags={flags} locked={writing} onEdit={change} />
            {save.error && (
              <p role='alert' className='text-sm text-destructive'>
                {policyIssue(save.error)}
              </p>
            )}
          </ConfirmDialog>
        </>
      ) : null}
    </GroupCard>
  )
}
