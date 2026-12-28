import { lazy, Suspense, useState, type ReactNode } from 'react'
import { Link } from '@tanstack/react-router'
import { Button } from '@/components/ui/button'
import { ChoiceTiles } from '@/components/choice-tiles'
import { PlatformChip } from '@/components/platform-chip'
import { machineLine, type SpecRow } from '@/features/vm/create-vm-form'
import { NodeChip } from '@/features/vm/node-chip'
import { sameTerminal } from '@/features/vm/terminal-commands'
import { TerminalLoginField } from '@/features/vm/terminal-login-field'
import { TerminalProxyBinding } from '@/features/vm/terminal-proxy-field'
import { TerminalSlotForm } from '@/features/vm/terminal-slot-form'
import {
  terminalClusterWarning,
  terminalProxyId,
  terminalRuntimeLabel,
  terminalRuntimes,
  terminalStates,
  terminalModes,
  terminalStatus,
  type TerminalSlot,
  type useTerminalSlots,
} from '@/features/vm/terminal-slots'
import { subscriptionKey } from '@/features/vm/terminal-subscription'
import { useWriteBusy } from '@/features/vm/vm-write-guard'
import { OnboardSteps, Step } from './onboard-steps'

const Details = lazy(() =>
  import('@/features/vm/terminal-slot-details').then((m) => ({
    default: m.TerminalSlotDetails,
  }))
)
type Inventory = ReturnType<typeof useTerminalSlots>

function Unavailable({ terminal }: { terminal: Inventory }) {
  if (terminal.pending) return <p role='status'>正在获取槽位配置…</p>
  return (
    <p className='text-sm text-muted-foreground' role='alert'>
      {terminal.failed
        ? '无法获取槽位配置。请确认管理员权限和终端服务状态。'
        : '请在同源 HTTPS 管理面板创建 Claude Code 终端。'}
    </p>
  )
}

export function NewTerminalSteps({
  terminal,
  controls,
  onCreated,
}: {
  terminal: Inventory
  controls: ReactNode
  onCreated: (slot: TerminalSlot) => void
}) {
  const [step, setStep] = useState<1 | 2>(1)
  const busy = useWriteBusy()
  function first() {
    if (!busy('修改规格')) setStep(1)
  }
  if (!terminal.slots)
    return (
      <OnboardSteps step={1} captions={{ 1: '新建一台' }} onGo={() => {}}>
        <Step n={1} title='槽位' step={1} done={false}>
          <div className='space-y-5'>
            {controls}
            <Unavailable terminal={terminal} />
          </div>
        </Step>
        <Step n={2} title='出口' step={1} done={false} />
        <Step n={3} title='账号' step={1} done={false} />
        <Step n={4} title='上线' step={1} done={false} />
      </OnboardSteps>
    )
  return (
    <TerminalSlotForm
      slots={terminal.slots}
      onCreated={onCreated}
      onDone={first}
      wizard={{
        step,
        next: () => setStep(2),
        render: ({ slot, exit, submit, mode, name, target }) => {
          const runtime = target?.runtime ?? 'docker'
          const label = terminalRuntimes[runtime]
          const rows: SpecRow[] = [
            { label: '平台', value: <PlatformChip kind='claude' /> },
            { label: '形态', value: label },
            {
              label: '放置',
              value: <NodeChip nodeId={target?.placement.nodeId || null} />,
            },
            ...(target && runtime === 'kvm'
              ? [
                  {
                    label: '规格',
                    value: machineLine(
                      runtime,
                      target.memory,
                      Number(target.cpus),
                      Number(target.disk)
                    ),
                  },
                ]
              : []),
            { label: '模型来源', value: terminalModes[mode] },
            { label: '名称', value: name.trim() || '未填写' },
          ]
          return (
            <OnboardSteps
              step={step}
              captions={{
                1: step === 1 ? '新建一台' : name,
                2: step === 2 ? '选择出口' : null,
              }}
              onGo={first}
              rows={rows}
              draft
            >
              <Step
                n={1}
                step={step}
                done={step === 2}
                title='槽位'
                lead={
                  step === 1
                    ? '先确定运行环境，再选择出口并创建槽位。'
                    : undefined
                }
              >
                {step === 1 ? (
                  <div className='space-y-5'>
                    {controls}
                    {terminal.clusterUnavailable && (
                      <p role='alert' className='text-xs text-muted-foreground'>
                        {terminalClusterWarning}
                      </p>
                    )}
                    {slot}
                    <div className='flex justify-end'>{submit}</div>
                  </div>
                ) : (
                  <div className='flex flex-wrap items-center gap-2 rounded-lg border px-3 py-2.5 text-sm'>
                    <b className='break-all'>{name}</b>
                    <PlatformChip kind='claude' />
                    <span>{label}</span>
                    <NodeChip nodeId={target?.placement.nodeId || null} />
                    <Button
                      type='button'
                      variant='ghost'
                      size='sm'
                      className='ms-auto'
                      onClick={first}
                    >
                      修改规格
                    </Button>
                  </div>
                )}
              </Step>
              <Step
                n={2}
                step={step}
                done={false}
                title='出口'
                lead={
                  step === 2
                    ? '创建并启动时绑定所选出口，运行中更换出口需要先停槽。'
                    : '创建时会使用所选节点的出口配置。'
                }
              >
                {step === 2 && (
                  <div className='space-y-4'>
                    {exit}
                    {target?.placement.blocked && (
                      <p className='text-sm text-destructive' role='alert'>
                        请返回槽位步骤确认节点、规格和预检结果。
                      </p>
                    )}
                    <div className='flex justify-end gap-2'>
                      <Button type='button' variant='outline' onClick={first}>
                        上一步
                      </Button>
                      {submit}
                    </div>
                  </div>
                )}
              </Step>
              <Step
                n={3}
                step={step}
                done={false}
                title='账号'
                lead={
                  mode === 'native'
                    ? '槽位启动后，在槽内完成 Claude Code 登录。'
                    : '此模式无需 Claude Code 账号。'
                }
              />
              <Step
                n={4}
                step={step}
                done={false}
                title='上线'
                lead='确认就绪后可打开终端或查看本槽接口。'
              />
            </OnboardSteps>
          )
        },
      }}
    />
  )
}

// 清单的 ready 仅代表进程可用，不能凭它把已登录的终端归为“空槽”。
// 只有明确选中的槽才读取 /login，不能批量探测账号。
export function ResumeTerminal({
  terminal,
  onSelect,
}: {
  terminal: Inventory
  onSelect: (slot: TerminalSlot) => void
}) {
  const rows = terminal.slots?.filter((s) => s.mode === 'native') ?? []
  if (!rows.length && !terminal.clusterUnavailable) return null
  return (
    <div className='space-y-2'>
      <h3 className='text-sm font-medium'>继续接入 Claude Code</h3>
      <p className='text-xs text-muted-foreground'>
        选中后检查该槽的登录状态。
      </p>
      {terminal.clusterUnavailable && (
        <p role='alert' className='text-xs text-muted-foreground'>
          {terminalClusterWarning}
        </p>
      )}
      {rows.length > 0 && (
        <ChoiceTiles
          label='继续接入 Claude Code'
          layout='list'
          value=''
          choices={rows.map((vm) => ({
            value: vm.id,
            title: vm.name || vm.id,
            detail: vm.id + ' · ' + terminalStatus(vm),
          }))}
          onChange={(id) => {
            const row = rows.find((v) => v.id === id)
            if (row) onSelect(row)
          }}
        />
      )}
    </div>
  )
}

export function SelectedTerminalSteps({
  terminal,
  initial,
  onReset,
}: {
  terminal: Inventory
  initial: TerminalSlot
  onReset: () => void
}) {
  const rows = terminal.slots?.filter((s) => s.id === initial.id) ?? []
  if (rows.length !== 1 || !sameTerminal(initial, rows[0]))
    return (
      <div className='space-y-3'>
        {terminal.slots ? (
          <p role='alert'>
            {terminal.clusterUnavailable
              ? terminalClusterWarning
              : '原生槽位已变化或不在清单中，请重新选择。'}
          </p>
        ) : (
          <Unavailable terminal={terminal} />
        )}
        <Button size='sm' type='button' onClick={onReset}>
          更换槽位
        </Button>
      </div>
    )
  const vm = rows[0]
  return (
    <TerminalAccount
      key={JSON.stringify(subscriptionKey(vm))}
      vm={vm}
      onReset={onReset}
    />
  )
}

function TerminalAccount({
  vm,
  onReset,
}: {
  vm: TerminalSlot
  onReset: () => void
}) {
  const [logged, setLogged] = useState(false)
  const [section, show] = useState<'terminal' | 'api'>()
  const native = vm.mode === 'native'
  const ready = vm.state === 'ready' && (!native || logged)
  const step = ready ? 4 : 3
  const account = !native ? '无需授权' : logged ? '已登录' : '待登录'
  const proxy =
    terminalProxyId(vm.proxy_id) ?? (vm.proxy_id ? '已绑定' : '宿主出口')
  const rows = [
    { label: '槽位', value: vm.id },
    { label: '平台', value: <PlatformChip kind='claude' /> },
    { label: '形态', value: terminalRuntimeLabel(vm) || '独立终端' },
    { label: '放置', value: <NodeChip nodeId={vm.node_id} /> },
    { label: '出口', value: proxy },
    { label: '账号', value: account },
  ]
  return (
    <OnboardSteps
      step={step}
      captions={{
        1: vm.name,
        2: proxy,
        3: account,
        4: ready ? '已就绪' : terminalStates[vm.state],
      }}
      rows={rows}
      onGo={(n) =>
        document
          .getElementById('onboard-step-' + n)
          ?.scrollIntoView({ block: 'center' })
      }
    >
      <Step n={1} title='槽位' step={step} done>
        <div className='flex flex-wrap items-center gap-2 rounded-lg border px-3 py-2.5 text-sm'>
          <b className='break-all'>{vm.name}</b>
          <PlatformChip kind='claude' />
          <span>{terminalStatus(vm)}</span>
          <Button
            type='button'
            size='sm'
            variant='ghost'
            className='ms-auto'
            onClick={onReset}
          >
            更换槽位
          </Button>
        </div>
      </Step>
      <Step n={2} title='出口' step={step} done>
        <TerminalProxyBinding vm={vm} />
      </Step>
      <Step n={3} title='账号' step={step} done={ready}>
        {vm.state === 'ready' ? (
          native ? (
            <TerminalLoginField
              vm={vm}
              initialOpen
              onReadyChange={setLogged}
              detailsOpen={!!section}
              onShowTerminal={() => show('terminal')}
            />
          ) : (
            <p className='text-sm'>
              {terminalModes[vm.mode]}无需登录 Claude Code。
            </p>
          )
        ) : (
          <p role='status' className='text-sm'>
            {terminalStates[vm.state]} · {vm.detail || '请等待槽位就绪。'}
          </p>
        )}
      </Step>
      <Step n={4} title='上线' step={step} done={ready}>
        <p role='status' className='text-sm'>
          {ready
            ? '槽位已就绪。'
            : vm.state === 'ready'
              ? '等待确认 Claude Code 登录状态。'
              : '请先确认槽位已启动。'}
        </p>
        <div className='mt-4 flex flex-wrap gap-2'>
          {ready && (
            <Button type='button' size='sm' onClick={() => show('api')}>
              查看接口
            </Button>
          )}
          {vm.state === 'ready' && (
            <Button
              type='button'
              size='sm'
              variant='outline'
              onClick={() => show('terminal')}
            >
              打开终端
            </Button>
          )}
          <Button type='button' size='sm' variant='ghost' asChild>
            <Link
              to='/vm/$id'
              params={{ id: vm.id }}
              search={{ source: 'terminal' }}
            >
              打开槽位详情
            </Link>
          </Button>
          {ready && (
            <Button size='sm' type='button' variant='ghost' onClick={onReset}>
              再上线一台
            </Button>
          )}
        </div>
      </Step>
      {section && (
        <Suspense fallback={<p role='status'>正在打开槽位…</p>}>
          <Details
            vm={vm}
            section={section}
            close={() => {
              show(undefined)
            }}
          />
        </Suspense>
      )}
    </OnboardSteps>
  )
}
