import { linuxTerminals } from '@/lib/deployment'
import { CopyButton } from '@/components/copy-chip'
import { terminalIntegrity, type TerminalSlot } from './terminal-slots'

export function TerminalIntegrity({ vm }: { vm: TerminalSlot }) {
  const verified = terminalIntegrity(vm)
  if (!verified) return null
  const x64 =
    vm.platform === 'kvm' ||
    vm.platform === 'docker' ||
    (!vm.platform && linuxTerminals)
  return (
    <details className='rounded-lg border px-3 py-2 text-xs'>
      <summary className='cursor-pointer leading-6 font-medium'>
        Claude Code {verified.version} · 原版启动校验通过
      </summary>
      <div className='mt-2 space-y-2 leading-5 text-muted-foreground'>
        <p>
          终端和 API 使用同一份 Linux {x64 ? 'x86_64' : 'ARM64'} 官方程序。
          {vm.mode === 'native'
            ? '手动终端直接启动 claude，由客户端管理权限。API 单独运行，工具由调用端执行。'
            : vm.mode === 'demo'
              ? '当前使用离线模拟模型。'
              : '当前使用 DeepSeek Flash。'}
        </p>
        <div className='flex items-center gap-2'>
          <code className='min-w-0 flex-1 break-all select-all'>
            {verified.sha256}
          </code>
          <CopyButton
            text={verified.sha256}
            label='复制 SHA-256'
            className='shrink-0'
          />
        </div>
        <p>
          可在
          <a
            className='mx-1 underline underline-offset-2'
            href={verified.manifest}
            target='_blank'
            rel='noreferrer noopener'
          >
            官方发布清单
          </a>
          核对 {x64 ? 'linux-x64' : 'linux-arm64'} 的
          SHA-256。校验范围仅限启动文件。
        </p>
      </div>
    </details>
  )
}
