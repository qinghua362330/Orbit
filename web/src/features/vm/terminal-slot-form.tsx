import { useRef, useState, type ReactNode } from 'react'
import { api } from '@/lib/api'
import { linuxTerminals, terminalKvm } from '@/lib/deployment'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { PasswordInput } from '@/components/password-input'
import { CreateExitField, useCreateExit } from './create-exit-field'
import { TerminalPlacementFields } from './terminal-placement'
import {
  terminalModes,
  terminalPath,
  useTerminalWrite,
  type TerminalSlot,
} from './terminal-slots'
import {
  useTerminalPlacement,
  type TerminalPlacement,
} from './use-terminal-placement'
import { useWriteBusy } from './vm-write-guard'

const descriptions = {
  demo: '官方 CLI 连接本地模拟模型，适合测试会话、工具和缓存，无模型费用。',
  native: terminalKvm
    ? '创建后打开「终端」完成官方登录，API 使用独立会话。'
    : linuxTerminals
      ? '独立容器运行官方原版 Claude Code 和 Rust 终端。创建后打开「终端」完成登录，API 使用独立会话。'
      : '在独立虚拟机里直接运行官方 Claude Code。终端使用原生工具和权限确认，API 另开会话。',
  deepseek: '使用自己的 DeepSeek API Key，实际调用按服务商价格计费。',
}

function nextSlotName(slots: TerminalSlot[]) {
  const used = new Set(slots.map((slot) => slot.name))
  let index = slots.length + 1
  let name: string
  do name = '终端槽位 ' + String(index++).padStart(2, '0')
  while (used.has(name))
  return name
}

export type TerminalWizard = {
  step: 1 | 2
  next: () => void
  render: (fields: {
    slot: ReactNode
    exit: ReactNode
    submit: ReactNode
    mode: TerminalSlot['mode']
    name: string
    target?: TerminalPlacement
  }) => ReactNode
}

type SlotFormProps = {
  wizard?: TerminalWizard
  onCreated?: (slot: TerminalSlot) => void
  slots: TerminalSlot[]
  vm?: TerminalSlot
  nodeId?: string
  onDone: () => void
  onCancel?: () => void
}

export function TerminalSlotForm(props: SlotFormProps) {
  if (terminalKvm && !props.vm) return <PlacedTerminalForm {...props} />
  return <SlotForm {...props} />
}

function PlacedTerminalForm(props: SlotFormProps) {
  const placement = useTerminalPlacement(props.nodeId)
  return <SlotForm {...props} target={placement} />
}

function SlotForm({
  slots,
  vm,
  target,
  wizard,
  onCreated,
  onDone,
  onCancel = onDone,
}: SlotFormProps & { target?: TerminalPlacement }) {
  const [mode, setMode] = useState<TerminalSlot['mode']>(vm?.mode ?? 'native')
  const exit = useCreateExit(target?.placement.nodeId ?? '')
  const [name, setName] = useState(() => vm?.name ?? nextSlotName(slots))
  const secret = useRef<HTMLInputElement>(null)
  const writing = useWriteBusy()
  const write = useTerminalWrite(
    async () => {
      // 密钥只从当前输入框读取，避免进入 mutation.variables、查询缓存或本地存储。
      const upstream_key =
        mode === 'deepseek' ? secret.current?.value.trim() : undefined
      const body = vm
        ? { upstream_key }
        : {
            name: name.trim(),
            mode,
            upstream_key,
            ...(exit.proxyId ? { proxy_id: exit.proxyId } : {}),
            ...target?.payload,
          }
      return api<TerminalSlot>(
        vm ? terminalPath(vm.id) + '/start' : '/api/panel/vms/create',
        {
          method: 'POST',
          body: JSON.stringify(body),
          mode: 'same-origin',
          redirect: 'error',
        }
      )
    },
    (slot) => {
      if (!vm && onCreated) onCreated(slot)
      else onDone()
    },
    vm
      ? { action: 'start', slot: vm }
      : {
          action: 'create',
          existing: slots,
          slot: {
            name: name.trim(),
            mode,
            platform:
              target?.runtime ?? (linuxTerminals ? 'docker' : undefined),
            node_id: target?.placement.nodeId || 'local',
            proxy_id: exit.proxyId || null,
          },
        }
  )
  const slot = vm ? null : (
    <>
      <div className='space-y-2'>
        {!wizard && (
          <h3 className='text-base font-semibold'>Claude Code 终端</h3>
        )}
        <Label htmlFor='terminal-name'>槽位名称</Label>
        <Input
          id='terminal-name'
          required
          maxLength={36}
          disabled={write.isPending}
          value={name}
          onChange={(event) => setName(event.target.value)}
          onFocus={(e) => e.target.select()}
        />
      </div>
      {target && (
        <TerminalPlacementFields draft={target} disabled={write.isPending} />
      )}
      <fieldset className='space-y-2' disabled={write.isPending}>
        <legend className='text-sm font-medium'>模型来源</legend>
        {(['native', 'deepseek', 'demo'] as const).map((value) => (
          <label
            key={value}
            className='flex cursor-pointer items-start gap-3 rounded-lg border p-3 has-checked:border-primary has-checked:bg-muted/40'
          >
            <input
              type='radio'
              name='terminal-mode'
              value={value}
              checked={mode === value}
              onChange={() => setMode(value)}
              className='mt-1 accent-primary'
            />
            <span className='text-sm font-medium'>
              {terminalModes[value]}
              <span className='mt-0.5 block text-xs font-normal text-muted-foreground'>
                {wizard && value === 'native'
                  ? '创建后在账号步骤完成官方登录，API 使用独立会话。'
                  : descriptions[value]}
              </span>
            </span>
          </label>
        ))}
      </fieldset>
    </>
  )
  const exitFields = (
    <>
      {!vm && exit.visible ? (
        <CreateExitField
          exit={exit}
          remote={Boolean(target?.placement.nodeId)}
        />
      ) : null}
      {mode === 'deepseek' ? (
        <div className='space-y-2'>
          <Label htmlFor='terminal-upstream'>DeepSeek API Key</Label>
          <PasswordInput
            id='terminal-upstream'
            ref={secret}
            disabled={write.isPending}
            required
            minLength={12}
            maxLength={512}
          />
          <p className='text-xs text-muted-foreground'>
            仅在运行期间使用，停止后再次启动需重新输入。
          </p>
        </div>
      ) : null}
    </>
  )
  const blocked =
    write.isPending || target?.placement.blocked || (!vm && !name.trim())
  const submit = (
    <Button type='submit' disabled={blocked}>
      {write.isPending
        ? '提交中…'
        : vm
          ? '启动'
          : wizard?.step === 1
            ? '下一步，选择出口'
            : '创建并启动'}
    </Button>
  )
  return (
    <form
      autoComplete='off'
      className={wizard ? undefined : target ? 'space-y-3' : 'space-y-4 pt-2'}
      onSubmit={(event) => {
        event.preventDefault()
        if (blocked) return
        if (wizard?.step === 1) wizard.next()
        else if (!writing(vm ? '启动' : '创建')) write.mutate()
      }}
    >
      {wizard ? (
        wizard.render({ slot, exit: exitFields, submit, mode, name, target })
      ) : (
        <>
          {slot}
          {exitFields}
          {!vm ? (
            <p className='text-xs text-muted-foreground'>
              {linuxTerminals
                ? '创建后自动启动。每个槽独立保存登录状态和会话，在「接口」中复制本槽的 API Key。'
                : '创建后自动启动独立虚拟机，并由 Orbit 分配本槽的 API Key。'}
            </p>
          ) : null}
          <div
            className={
              target
                ? 'sticky bottom-0 z-10 flex justify-end gap-2 border-t bg-background py-2'
                : 'flex justify-end gap-2'
            }
          >
            <Button
              type='button'
              variant='outline'
              disabled={write.isPending}
              onClick={onCancel}
            >
              取消
            </Button>
            {submit}
          </div>
        </>
      )}
    </form>
  )
}
