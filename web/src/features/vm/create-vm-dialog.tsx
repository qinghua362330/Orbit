import { lazy, Suspense, useState, type RefObject } from 'react'
import { linuxTerminals, terminalKvm } from '@/lib/deployment'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { ChoiceTiles } from '@/components/choice-tiles'
import { PlatformChip } from '@/components/platform-chip'
import { useCloseGuard, useWriteBusy } from '@/features/vm/vm-write-guard'
import { TerminalSlotForm } from './terminal-slot-form'
import { useTerminalSlots } from './terminal-slots'

const CodexCreate = lazy(() => import('./codex-create'))

/** 所有新建的 Claude 槽均由终端表单和网关接口创建。 */
export function CreateVmDialog({
  open,
  onOpenChange,
  nodeId,
  returnFocusRef,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** 从集群进入时预选对应的远端节点。 */
  nodeId?: string
  returnFocusRef?: RefObject<HTMLElement | null>
}) {
  const guardedClose = useCloseGuard(onOpenChange)
  return (
    <Dialog open={open} onOpenChange={guardedClose}>
      <DialogContent
        className='max-h-[90vh] overflow-y-auto sm:max-w-2xl'
        onCloseAutoFocus={(e) => {
          if (!returnFocusRef?.current) return
          e.preventDefault()
          returnFocusRef.current.focus()
        }}
      >
        <DialogHeader>
          <DialogTitle>创建槽位</DialogTitle>
          <DialogDescription>
            {linuxTerminals
              ? '快速创建槽位。要逐步选择出口、导入账号并上线，请使用「导入」页。'
              : '创建后可在槽位列表中管理。'}
          </DialogDescription>
        </DialogHeader>
        {open ? (
          <CreateVmBody nodeId={nodeId} onDone={() => onOpenChange(false)} />
        ) : null}
      </DialogContent>
    </Dialog>
  )
}

export function SlotPlatform({
  value,
  onChange,
}: {
  value: 'claude' | 'gpt'
  onChange: (platform: 'claude' | 'gpt') => void
}) {
  return (
    <section className='space-y-2' id='jump-slot-platform'>
      <h4 className='text-sm font-semibold'>平台</h4>
      <ChoiceTiles
        label='槽位平台'
        value={value}
        onChange={onChange}
        choices={[
          {
            value: 'claude',
            title: <PlatformChip kind='claude' />,
            detail: '原版 Claude Code 和 Rust 终端，独立保存登录与会话。',
          },
          {
            value: 'gpt',
            title: <PlatformChip kind='codex' />,
            detail: '默认使用宿主机 Codex 内核，也可选择容器或虚拟机。',
          },
        ]}
      />
    </section>
  )
}

// 每次打开都是新草稿：关闭即卸载，不残留上次的选择。
export function CreateVmBody({
  nodeId,
  onDone,
  preferCodex = false,
}: {
  nodeId?: string
  onDone: (platform?: 'claude' | 'gpt') => void
  preferCodex?: boolean
}) {
  const [platform, setPlatform] = useState<'claude' | 'gpt'>(
    linuxTerminals && preferCodex && !nodeId ? 'gpt' : 'claude'
  )
  const busy = useWriteBusy()
  if (nodeId && !terminalKvm)
    return <p role='alert'>请在运行面板的服务器上创建 Claude Code 终端。</p>
  return (
    <div className='space-y-3'>
      {linuxTerminals && !nodeId && (
        <SlotPlatform
          value={platform}
          onChange={(next) => {
            if (!busy('切换平台')) setPlatform(next)
          }}
        />
      )}
      {platform === 'gpt' ? (
        <Suspense fallback={<p role='status'>正在读取 Codex 配置…</p>}>
          <CodexCreate onDone={onDone} />
        </Suspense>
      ) : (
        <ClaudeCreate nodeId={nodeId} onDone={onDone} />
      )}
    </div>
  )
}

function ClaudeCreate({
  nodeId,
  onDone,
}: {
  nodeId?: string
  onDone: (created?: 'claude') => void
}) {
  const { slots, pending, failed } = useTerminalSlots()
  if (pending) return <p role='status'>正在获取槽位配置…</p>
  if (!slots && !failed)
    return (
      <p role='alert'>
        {linuxTerminals
          ? '请在同源 HTTPS 管理面板创建 Claude Code 终端。'
          : 'Claude Code 终端只能在本机创建。'}
      </p>
    )
  if (failed || !slots)
    return <p role='alert'>无法获取槽位配置，请稍后重试。</p>
  return (
    <TerminalSlotForm
      slots={slots}
      nodeId={nodeId}
      onDone={() => onDone('claude')}
      onCancel={() => onDone()}
    />
  )
}
