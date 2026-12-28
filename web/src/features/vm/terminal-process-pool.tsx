function count(value: unknown) {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
    ? value
    : null
}

function memoryPressure(value: unknown) {
  // resident.py 的 low 指可用内存偏低，此时会减少备用进程。
  switch (value) {
    case 'normal':
      return '正常'
    case 'low':
      return '偏高'
    case 'critical':
      return '严重'
    default:
      return null
  }
}

/** 仅展示槽内上报的计数和已知状态。目标随内存变化，不能据此推算当前并发。 */
export function TerminalProcessPool({ value }: { value: unknown }) {
  const pool =
    value && typeof value === 'object' && !Array.isArray(value)
      ? (value as Record<string, unknown>)
      : {}
  const pressure = memoryPressure(pool.pressure)
  const fields = [
    ['预热目标', count(pool.standby_target)],
    ['预热就绪', count(pool.standby_ready)],
    ['空闲热会话', count(pool.warm_chats)],
    ['内存压力', pressure],
  ] as const
  return (
    <section
      aria-label='原生进程池'
      className='flex flex-wrap items-center gap-x-4 gap-y-1 rounded-md bg-muted/50 px-3 py-2 text-xs text-muted-foreground tabular-nums'
    >
      <h3 className='font-semibold text-foreground'>原生进程池</h3>
      {fields.every(([, n]) => n === null) ? (
        <span>暂未获取进程池状态</span>
      ) : (
        fields.map(([label, n]) => (
          <span key={label}>
            {label}{' '}
            <b
              className={
                n === '严重'
                  ? 'text-destructive'
                  : n === '偏高'
                    ? 'text-(--status-caution)'
                    : 'text-foreground'
              }
            >
              {n ?? '—'}
            </b>
          </span>
        ))
      )}
    </section>
  )
}
