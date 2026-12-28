import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { GEMINI_MAINTENANCE_SECTION_ID } from '@/lib/gemini-recovery'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { meQueryOptions } from '@/features/auth/queries'
import type { GeminiInventory } from '@/features/import/gemini-environments'

function runtimeReason({ host_message, host_error }: GeminiInventory) {
  if (host_message) return host_message
  switch (host_error) {
    case 'gemini_host_socket_missing':
      return '网关找不到 Gemini 控制接口，请检查运行服务和容器挂载。'
    case 'gemini_host_socket_denied':
      return '网关无权连接 Gemini 控制接口，请检查用户组和目录权限。'
    case 'gemini_host_socket_refused':
      return 'Gemini 控制接口拒绝连接，请检查运行服务状态。'
    case 'gemini_host_timeout':
      return 'Gemini 运行服务响应超时，请稍后重试。'
    default:
      return '无法读取 Gemini 环境，请检查本实例的宿主服务。'
  }
}

export function GeminiHostNotice({
  inventory,
}: {
  inventory: GeminiInventory
}) {
  return (
    <Alert role='status'>
      <AlertTitle>Gemini 运行服务未连接</AlertTitle>
      <AlertDescription className='[overflow-wrap:anywhere]'>
        <p>{runtimeReason(inventory)}</p>
        <p>
          {inventory.stale
            ? '仅有上次读取的记录，暂时无法确认当前环境。'
            : '暂时无法确认环境数量。首次接入需在独立的 Linux amd64 环境准备 CRAGGemini 签名包。'}
        </p>
        <p>
          同机有多套服务时，请勿共用其他实例的控制接口或直接运行旧版安装脚本。
        </p>
      </AlertDescription>
    </Alert>
  )
}

export function GeminiMaintenanceLink() {
  const me = useQuery(meQueryOptions())
  return (
    <span className='block text-sm'>
      {me.data?.role === 'admin' ? (
        <Link
          to='/settings/$tab'
          params={{ tab: 'google-host' }}
          hash={GEMINI_MAINTENANCE_SECTION_ID}
          className='text-primary underline underline-offset-4'
        >
          设置 › Google › 宿主
        </Link>
      ) : (
        <span className='text-muted-foreground'>
          请管理员到「设置 › Google › 宿主」处理。
        </span>
      )}
    </span>
  )
}
