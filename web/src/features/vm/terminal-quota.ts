import {
  onlineManager,
  queryOptions,
  type QueryClient,
} from '@tanstack/react-query'
import { api, ApiError } from '@/lib/api'
import { terminalPath, type TerminalSlot } from './terminal-slots'
import { refreshTerminalSubscription } from './terminal-subscription'
import type { WindowReadout } from './vm-rack-model'

export const quotaProbeNotice =
  '查询时用独立的原版 Claude Code 进程请求官方订阅额度，不发送模型请求。该进程禁用遥测、错误报告和反馈，日常运行的总开关不变。'

const quotaLabels = {
  ok: '已更新',
  empty: '未探测',
  signed_out: '未登录',
  unavailable: '暂不可用',
  busy: '槽位忙',
  unsupported: '不支持',
  timeout: '探测超时',
  limited: '已限流',
} as const
export const quotaLife = 5 * 60_000

type QuotaWindow = { used_percentage: number; resets_at: number | null }
export type TerminalQuota = {
  /** Local only. A cached guest GET cannot validate a possibly changed login. */
  needsIdentityCheck?: true
  status: keyof typeof quotaLabels
  checked_at_ms: number | null
  stale: boolean
  five_hour: QuotaWindow | null
  seven_day: QuotaWindow | null
  seven_day_sonnet: QuotaWindow | null
  seven_day_opus?: QuotaWindow | null
}

// A signed-out account has no report. Keep this presentation separate from
// the quota cache and from the user's explicit probe and timer settings.
export const signedOutQuota: TerminalQuota = {
  status: 'signed_out',
  stale: false,
  checked_at_ms: null,
  five_hour: null,
  seven_day: null,
  seven_day_sonnet: null,
  seven_day_opus: null,
}

export function quotaOnline() {
  return (
    onlineManager.isOnline() &&
    (typeof navigator === 'undefined' || navigator.onLine !== false)
  )
}

export function canCheckQuota(slot: TerminalSlot) {
  return slot.mode === 'native' && slot.state === 'ready'
}

function validSample(window: QuotaWindow | null) {
  return (
    window === null ||
    (window &&
      Number.isFinite(window.used_percentage) &&
      window.used_percentage >= 0 &&
      window.used_percentage <= 100 &&
      (window.resets_at === null ||
        (Number.isSafeInteger(window.resets_at) &&
          window.resets_at > 0 &&
          window.resets_at < 10_000_000_000)))
  )
}

export function parseQuota(q: TerminalQuota) {
  if (
    !q ||
    !Object.prototype.hasOwnProperty.call(quotaLabels, q.status) ||
    typeof q.stale !== 'boolean' ||
    !(
      q.checked_at_ms === null ||
      (Number.isSafeInteger(q.checked_at_ms) &&
        q.checked_at_ms > 0 &&
        q.checked_at_ms <= 8.64e15)
    ) ||
    !validSample(q.five_hour) ||
    !validSample(q.seven_day) ||
    !validSample(q.seven_day_sonnet) ||
    !validSample(q.seven_day_opus ?? null)
  ) {
    throw new Error('无效的额度回执')
  }
  // Unauthenticated and empty slots must not carry another login's readings.
  if (
    q.status === 'signed_out' ||
    q.status === 'empty' ||
    q.status === 'unsupported'
  ) {
    return {
      ...q,
      checked_at_ms: null,
      five_hour: null,
      seven_day: null,
      seven_day_sonnet: null,
      seven_day_opus: null,
    }
  }
  const any = !!(
    q.five_hour ||
    q.seven_day ||
    q.seven_day_sonnet ||
    q.seven_day_opus
  )
  if (
    any !== (q.checked_at_ms !== null) ||
    (q.status === 'ok' ? !any : any && !q.stale)
  )
    throw new Error('无效的额度回执')
  return q
}

export function quotaExpired(q: TerminalQuota, now: number) {
  return (
    q.stale ||
    !q.checked_at_ms ||
    now - q.checked_at_ms >= quotaLife ||
    [q.five_hour, q.seven_day, q.seven_day_sonnet, q.seven_day_opus].some(
      (item) => !!item?.resets_at && item.resets_at * 1000 <= now
    )
  )
}

export function quotaLabel(q: TerminalQuota | undefined, now: number) {
  if (!q) return quotaLabels.empty
  if (q.status !== 'ok') return quotaLabels[q.status]
  return quotaExpired(q, now) ? '已过时' : quotaLabels.ok
}

// Unknown, expired and unsuccessful observations never contribute to a
// remaining-quota average. Historical values are explicitly labelled.
export function quotaWindows(
  slot: TerminalSlot,
  q: TerminalQuota | undefined,
  now: number
): WindowReadout[] {
  const note =
    slot.mode !== 'native'
      ? '未探测'
      : slot.state !== 'ready'
        ? '未运行'
        : q?.status !== 'ok' || quotaExpired(q, now)
          ? quotaLabel(q, now)
          : null
  return (['5h', '7d'] as const).map((key) => {
    const window = key === '5h' ? q?.five_hour : q?.seven_day
    return {
      key,
      label: key.toUpperCase(),
      pct: note ? null : (window?.used_percentage ?? null),
      note: note ?? (window ? null : '无读数'),
      reset: note ? null : (window?.resets_at ?? null),
    }
  })
}

export function quotaKey(slot: TerminalSlot) {
  return [
    'panel',
    'terminal-quota',
    slot.id,
    slot.mode,
    slot.platform,
    slot.node_id,
    slot.name,
    slot.since,
  ] as const
}

export function probeKey(slot: TerminalSlot) {
  return [...quotaKey(slot), 'probe'] as const
}

// Cancel both the cache read and its nested probe key before publishing the
// blank snapshot. A late response from the previous login cannot win.
export function discardTerminalQuota(client: QueryClient, slot: TerminalSlot) {
  if (slot.mode !== 'native') return
  // Both login transitions and a manual PTY visit can replace the account.
  // Re-read the local subscription only. Quota probes still require consent.
  refreshTerminalSubscription(client, slot)
  const queryKey = quotaKey(slot)
  void client.cancelQueries({ queryKey })
  client.setQueryData<TerminalQuota>(queryKey, {
    status: 'empty',
    stale: false,
    checked_at_ms: null,
    needsIdentityCheck: true,
    five_hour: null,
    seven_day: null,
    seven_day_sonnet: null,
    seven_day_opus: null,
  })
}

// The shell can change accounts without notifying the page. Drop its readings
// once per connected visit. A hidden PTY disconnect must not discard a newer
// probe obtained after the user already left the terminal tab.
export function terminalQuotaBoundary(client: QueryClient, slot: TerminalSlot) {
  let connected = false
  let visited = false
  const leave = () => {
    if (visited) discardTerminalQuota(client, slot)
    visited = false
  }
  return {
    enter: () => {
      visited = connected
    },
    leave,
    connection: (open: boolean, visible: boolean) => {
      if (!open) leave()
      connected = open
      visited = open && visible
    },
  }
}

export function failedQuota(
  error: unknown,
  previous?: TerminalQuota
): TerminalQuota {
  const code = error instanceof ApiError ? error.status : 0
  const status =
    code === 409
      ? 'busy'
      : code === 429
        ? 'limited'
        : code === 404 || code === 501
          ? 'unsupported'
          : code === 504 ||
              (error instanceof Error && error.name === 'TimeoutError')
            ? 'timeout'
            : 'unavailable'
  if (status === 'unsupported' || code === 401 || code === 403)
    previous = undefined
  return {
    status,
    stale: true,
    checked_at_ms: previous?.checked_at_ms ?? null,
    five_hour: previous?.five_hour ?? null,
    seven_day: previous?.seven_day ?? null,
    seven_day_sonnet: previous?.seven_day_sonnet ?? null,
    seven_day_opus: previous?.seven_day_opus ?? null,
  }
}

const options = {
  cache: 'no-store',
  mode: 'same-origin',
  redirect: 'error',
} as const

// A list visit may read the slot's local cache. This route never starts
// an upstream probe or polls every visible guest.
export function terminalQuotaOptions(slot: TerminalSlot, enabled: boolean) {
  return queryOptions({
    queryKey: quotaKey(slot),
    enabled: enabled && canCheckQuota(slot),
    queryFn: async ({ signal, client }) => {
      if (!canCheckQuota(slot)) throw new Error('请先启动原生槽。')
      const known = client.getQueryData<TerminalQuota>(quotaKey(slot))
      if (known?.needsIdentityCheck) return known
      return parseQuota(
        await api<TerminalQuota>(terminalPath(slot.id) + '/quota', {
          ...options,
          signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
        })
      )
    },
    retry: false,
    staleTime: 60_000,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    meta: { silent: true },
  })
}

// The menu, overview and usage tab coalesce concurrent clicks. Do not retry
// a POST. A slow cache read must never overwrite a fresh probe.
export function probeTerminalQuota(client: QueryClient, slot: TerminalSlot) {
  if (!canCheckQuota(slot)) throw new Error('仅运行中的原生槽可探测用量')
  if (!quotaOnline())
    return Promise.reject(new Error('已离线，请联网后重新探测'))
  return client.fetchQuery({
    queryKey: probeKey(slot),
    // Never queue a scheduled check for a later reconnect, after leaving the tab.
    networkMode: 'always',
    retry: false,
    staleTime: 0,
    gcTime: 0,
    meta: { silent: true },
    queryFn: async ({ signal }) => {
      const queryKey = quotaKey(slot)
      await client.cancelQueries({ queryKey, exact: true })
      signal.throwIfAborted()
      let result: TerminalQuota
      try {
        result = parseQuota(
          await api<TerminalQuota>(terminalPath(slot.id) + '/quota', {
            ...options,
            method: 'POST',
            body: JSON.stringify({ refresh: true }),
            signal: AbortSignal.any([signal, AbortSignal.timeout(75_000)]),
          })
        )
      } catch (error) {
        result = failedQuota(
          error,
          client.getQueryData<TerminalQuota>(queryKey)
        )
      }
      if (!signal.aborted) {
        // A busy response can carry the guest's earlier cached reading.
        const known = client.getQueryData<TerminalQuota>(queryKey)
        if (
          known?.needsIdentityCheck &&
          result.status !== 'ok' &&
          result.status !== 'signed_out'
        ) {
          result = { ...known, status: result.status, stale: true }
        }
        await client.cancelQueries({ queryKey, exact: true })
        if (!signal.aborted) client.setQueryData(queryKey, result)
      }
      return result
    },
  })
}
