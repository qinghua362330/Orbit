import { RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { ChoiceTiles, Segmented } from '@/components/choice-tiles'
import { LOCAL_MACHINE_NAME } from '@/features/cluster/model'
import { VM_DISK_GB_MAX, VM_VCPU_OPTIONS } from './machine-spec'
import { PlacementField } from './placement-field'
import { terminalRuntimes, type TerminalRuntime } from './terminal-slots'
import {
  KERNEL,
  MEMORY,
  MIN_DISK,
  type TerminalPlacement,
} from './use-terminal-placement'

export function TerminalPlacementFields({
  draft: d,
  disabled,
}: {
  draft: TerminalPlacement
  disabled: boolean
}) {
  const remote = !!d.placement.nodeId
  const localIssue = !remote && d.localKvmError
  const message =
    d.nodeError ||
    d.dockerError ||
    (d.wrongNode ? '预检结果与所选节点不匹配，请重新检查。' : d.hardwareError)
  return (
    <>
      <div className='space-y-1'>
        <PlacementField
          placement={d.placement}
          kernel={KERNEL}
          runtimeType={d.runtime}
          disabled={disabled}
          localLabel={LOCAL_MACHINE_NAME}
          showPreflight={d.checkRemote}
          prepareImage={false}
        />
        {message && (
          <p role='alert' className='text-xs text-destructive'>
            {message}
          </p>
        )}
        {!remote && d.cluster.isError && (
          <p role='alert' className='text-xs text-destructive'>
            无法读取远端节点，仍可使用网关服务器。{d.cluster.error.message}
          </p>
        )}
        {(d.nodeError || d.cluster.isError || localIssue) && (
          <Button
            size='sm'
            type='button'
            variant='ghost'
            disabled={disabled || d.cluster.isFetching || d.local.isFetching}
            onClick={() => {
              void d.cluster.refetch()
              if (!remote) void d.local.refetch()
            }}
          >
            <RefreshCw aria-hidden /> 重新检测机器
          </Button>
        )}
      </div>
      <fieldset className='space-y-2'>
        <legend className='text-sm font-medium'>运行环境</legend>
        <ChoiceTiles<TerminalRuntime>
          label='槽位形态'
          value={d.runtime}
          onChange={d.setChoice}
          choices={[
            {
              value: 'docker',
              title: terminalRuntimes.docker,
              detail: '与宿主机共享 Linux 内核。',
              disabled,
            },
            {
              value: 'kvm',
              title: terminalRuntimes.kvm,
              detail: localIssue || '使用独立内核，启动可能需要几分钟。',
              disabled: disabled || !!localIssue,
            },
          ]}
        />
        <p className='text-xs leading-relaxed text-muted-foreground'>
          两种环境都运行官方原版 Claude Code 和 Rust 终端。
        </p>
      </fieldset>
      {d.runtime === 'kvm' && (
        <div className='flex flex-wrap items-start gap-x-5 gap-y-3'>
          <div className='space-y-1.5'>
            <Label>内存</Label>
            <Segmented
              label='槽位内存'
              value={d.memory}
              onChange={d.setMemory}
              disabled={disabled}
              options={MEMORY.map((value) => ({
                value,
                label: value.toUpperCase(),
              }))}
            />
          </div>
          <div className='space-y-1.5'>
            <Label htmlFor='terminal-vcpus'>vCPU</Label>
            <Select
              disabled={disabled}
              value={d.cpus}
              onValueChange={d.setCpus}
            >
              <SelectTrigger
                id='terminal-vcpus'
                aria-label='槽位 vCPU'
                className='w-24'
              >
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                {VM_VCPU_OPTIONS.map((n) => (
                  <SelectItem key={n} value={String(n)}>
                    {n}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </div>
          <div className='space-y-1.5'>
            <Label htmlFor='terminal-disk'>磁盘 (GB)</Label>
            <Input
              id='terminal-disk'
              type='number'
              disabled={disabled}
              required
              min={MIN_DISK}
              max={VM_DISK_GB_MAX}
              step={1}
              className='w-24 tabular-nums'
              value={d.disk}
              aria-invalid={!d.validDisk}
              onChange={(e) => d.setDisk(e.target.value)}
            />
            {!d.validDisk && (
              <p role='alert' className='text-xs text-destructive'>
                请输入 {MIN_DISK} 到 {VM_DISK_GB_MAX} 的整数。
              </p>
            )}
          </div>
        </div>
      )}
    </>
  )
}
