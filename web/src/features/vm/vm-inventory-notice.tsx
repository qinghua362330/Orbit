import { ApiError } from '@/lib/api'
import { Alert, AlertDescription } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'

// 部分清单先返回时，提示与表格保持同级。重试完成不能重新挂载菜单或中断键盘焦点。
export function VmInventoryNotice({
  loading,
  error,
  onRetry,
}: {
  loading: boolean
  error: unknown
  onRetry: () => void
}) {
  if (loading)
    return (
      <p role='status' className='px-3 py-2 text-xs text-muted-foreground'>
        正在加载其他槽位…
      </p>
    )
  if (!error || (error instanceof ApiError && error.status === 401)) return null
  return (
    <Alert>
      <AlertDescription className='flex w-full flex-wrap items-center justify-between gap-2 text-xs'>
        <span>部分槽位未能刷新，已加载的槽位仍可操作。</span>
        <Button
          type='button'
          size='sm'
          variant='outline'
          className='h-7 shrink-0 text-xs'
          onClick={onRetry}
        >
          重试
        </Button>
      </AlertDescription>
    </Alert>
  )
}
