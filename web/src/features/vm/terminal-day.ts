import { useSyncExternalStore } from 'react'
import { BILLING_TIME_ZONE } from '@/lib/usage-format'
import { shanghaiDay } from './vm-stats-model'

const dayMs = 86_400_000

/** 本机和服务器面板共用原版的北京时间日桶，传给槽内的是 UTC 毫秒。 */
export function terminalDayStart(now = Date.now()) {
  return Date.parse(`${shanghaiDay(now)}T00:00:00+08:00`)
}

// 停机快照不轮询。跨日或标签页恢复时只切换查询键，不触发模型或额度探测。
export function watchTerminalDay(notify: () => void) {
  let timer: ReturnType<typeof setTimeout>
  function arm() {
    const now = Date.now()
    timer = setTimeout(check, terminalDayStart(now) + dayMs - now)
  }
  function check() {
    clearTimeout(timer)
    arm()
    notify()
  }
  arm()
  globalThis.addEventListener?.('pageshow', check)
  globalThis.addEventListener?.('focus', check)
  return () => {
    clearTimeout(timer)
    globalThis.removeEventListener?.('pageshow', check)
    globalThis.removeEventListener?.('focus', check)
  }
}

export function useTerminalDay() {
  return useSyncExternalStore(
    watchTerminalDay,
    terminalDayStart,
    terminalDayStart
  )
}

const clock = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BILLING_TIME_ZONE,
  hourCycle: 'h23',
  timeStyle: 'medium',
})
const stamp = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BILLING_TIME_ZONE,
  hourCycle: 'h23',
  dateStyle: 'short',
  timeStyle: 'medium',
})

export function terminalUsageTime(ms: number, timeOnly = false) {
  if (!Number.isSafeInteger(ms) || ms < 0 || ms > 8.64e15) return '—'
  return (timeOnly ? clock : stamp).format(ms)
}
