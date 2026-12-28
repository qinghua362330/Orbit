import { api, isApiError } from '@/lib/api'
import { validDispatch } from './terminal-live'
import { terminalPath, type TerminalSlot } from './terminal-slots'
import type { TerminalSummary } from './terminal-summary'

type Dispatch = NonNullable<TerminalSummary['dispatch']>

export async function setTerminalDispatch(
  slot: TerminalSlot,
  before: Dispatch
) {
  if (
    slot.mode !== 'native' ||
    slot.state !== 'ready' ||
    !validDispatch(before) ||
    !/^slot(?:[1-9][0-9]{0,3})?$/.test(slot.id)
  )
    throw new Error('无法确认当前槽位，请刷新。')

  // This compare-and-set is fenced by a per-boot revision. Never issue a
  // start/stop command or modify the API key to simulate dispatch state.
  const next = await api<Dispatch>(terminalPath(slot.id) + '/dispatch', {
    method: 'POST',
    mode: 'same-origin',
    cache: 'no-store',
    redirect: 'error',
    signal: AbortSignal.timeout(15000),
    body: JSON.stringify({
      enabled: !before.enabled,
      revision: before.revision,
    }),
  })
  if (
    !validDispatch(next) ||
    next.enabled !== !before.enabled ||
    next.revision !== before.revision + 1
  )
    throw new Error('未能确认调度状态，请刷新后核对。')
  return next
}

// Responses can contain upstream diagnostics. Never echo them in the panel.
export function dispatchIssue(error: unknown) {
  if (isApiError(error)) {
    switch (error.status) {
      case 401:
        return '面板登录已失效，请重新登录后核对接单状态。'
      case 403:
        return '没有修改接单状态的权限。'
      case 404:
      case 501:
        return '槽位不存在或暂不支持接单控制，请刷新槽位列表。'
      case 409:
        return '槽位或接单状态已变化，请刷新后重新确认。'
      case 429:
        return '操作过于频繁，请稍后刷新接单状态。'
    }
  }
  return '接单状态未确认，请刷新后核对。未自动重试。'
}
