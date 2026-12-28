import type { MaintenanceStatus } from '@/features/settings/gemini-maintenance'
import { GeminiMaintenanceLink } from '@/features/settings/gemini-maintenance-link'

export function GeminiHostRequirements({
  status,
}: {
  status: Extract<MaintenanceStatus, { available: false }>
}) {
  return (
    <div
      role='status'
      className='mt-3 space-y-2 rounded-lg border bg-muted/40 p-3 text-sm text-muted-foreground'
    >
      <p>
        {status.code === 'maintenance_endpoint_missing'
          ? '当前版本缺少 Gemini 维护接口，请先升级 Orbit。'
          : status.host_installed === true
            ? '已检测到宿主安装记录，维护服务未连接。请先检查已有服务。'
            : '维护服务未连接。首次接入需在独立的 Linux amd64 环境准备 CRAGGemini 签名包。'}
      </p>
      <p>
        请核对本实例独立的 Gemini
        运行服务、维护服务和控制接口挂载。请勿在多实例机器上运行全局安装脚本。
      </p>
      <p>接入后，在宿主设置中点击「刷新状态」复查。</p>
      <GeminiMaintenanceLink />
    </div>
  )
}
