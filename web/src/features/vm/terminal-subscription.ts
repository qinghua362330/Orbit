import {
  onlineManager,
  queryOptions,
  type QueryClient,
} from '@tanstack/react-query'
import { ApiError, api } from '@/lib/api'
import { terminalPath, type TerminalSlot } from './terminal-slots'

export type TerminalSubscription =
  | {
      status: 'ok'
      subscription_type: 'free' | 'pro' | 'max' | 'team' | 'enterprise'
      rate_limit_tier?: 'default_claude_max_5x' | 'default_claude_max_20x'
      seat_tier?: 'standard' | 'premium'
    }
  | {
      status: 'unknown' | 'signed_out' | 'busy' | 'unavailable' | 'unsupported'
    }

const unavailable = { status: 'unavailable' } as const

// Project only public, internally consistent plan fields. Never cache an
// account record, a login identifier or an upstream response/error verbatim.
export function parseSubscription(value: unknown): TerminalSubscription {
  if (!value || typeof value !== 'object' || Array.isArray(value))
    return unavailable
  const { status, subscription_type, rate_limit_tier, seat_tier } =
    value as Record<string, unknown>
  if (status !== 'ok') {
    if (
      subscription_type != null ||
      rate_limit_tier != null ||
      seat_tier != null
    )
      return unavailable
    return status === 'unknown' ||
      status === 'signed_out' ||
      status === 'busy' ||
      status === 'unsupported'
      ? { status }
      : unavailable
  }
  if (
    subscription_type !== 'free' &&
    subscription_type !== 'pro' &&
    subscription_type !== 'max' &&
    subscription_type !== 'team' &&
    subscription_type !== 'enterprise'
  )
    return unavailable
  const plan: TerminalSubscription = { status, subscription_type }
  if (rate_limit_tier != null) {
    if (
      subscription_type !== 'max' ||
      (rate_limit_tier !== 'default_claude_max_5x' &&
        rate_limit_tier !== 'default_claude_max_20x')
    )
      return unavailable
    plan.rate_limit_tier = rate_limit_tier
  }
  if (seat_tier != null) {
    if (
      subscription_type !== 'team' ||
      (seat_tier !== 'standard' && seat_tier !== 'premium')
    )
      return unavailable
    plan.seat_tier = seat_tier
  }
  return plan
}

export function subscriptionKey(slot: TerminalSlot) {
  return [
    'panel',
    'terminal-subscription',
    slot.id,
    slot.mode,
    slot.platform,
    slot.node_id,
    slot.name,
    slot.since,
    slot.state,
  ] as const
}

export function canReadSubscription(slot: TerminalSlot) {
  return slot.mode === 'native' && slot.state === 'ready'
}

// A list and an open drawer can observe the same conflict. Keep its single
// recheck scoped to this exact query and boot, never to a persistent slot ID.
const rechecked = new WeakMap<object, 'ok' | 'signed_out'>()
export function verifyTerminalSubscription(
  client: QueryClient,
  slot: TerminalSlot,
  status: 'ok' | 'signed_out'
) {
  if (!canReadSubscription(slot)) return
  const queryKey = subscriptionKey(slot)
  const query = client
    .getQueryCache()
    .find<TerminalSubscription>({ queryKey, exact: true })
  if (!query?.isActive()) return
  const current = query.state.data?.status
  if (current === status) {
    rechecked.delete(query)
    return
  }
  if (
    (current !== 'ok' && current !== 'signed_out') ||
    query.state.fetchStatus !== 'idle' ||
    rechecked.get(query) === status ||
    !onlineManager.isOnline()
  )
    return
  rechecked.set(query, status)
  void client.refetchQueries(
    { queryKey, exact: true, type: 'active' },
    { cancelRefetch: false }
  )
}

// Reset synchronously cancels the old login's read and clears the label.
// Only mounted, enabled views of this exact boot will fetch a replacement.
export function refreshTerminalSubscription(
  client: QueryClient,
  slot: TerminalSlot
) {
  if (!canReadSubscription(slot)) return
  const queryKey = subscriptionKey(slot)
  const query = client.getQueryCache().find({ queryKey, exact: true })
  if (query) rechecked.delete(query)
  void client.resetQueries({ queryKey, exact: true })
}

export function terminalSubscriptionOptions(slot: TerminalSlot) {
  return queryOptions({
    queryKey: subscriptionKey(slot),
    enabled: canReadSubscription(slot),
    // A paused query would keep showing an earlier account while offline.
    networkMode: 'always',
    refetchOnReconnect: 'always',
    refetchOnWindowFocus: true,
    queryFn: async ({ signal }): Promise<TerminalSubscription> => {
      if (!canReadSubscription(slot) || !onlineManager.isOnline())
        return unavailable
      try {
        const data = await api(terminalPath(slot.id) + '/subscription', {
          method: 'GET',
          mode: 'same-origin',
          redirect: 'error',
          cache: 'no-store',
          signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
        })
        return parseSubscription(data)
      } catch (error) {
        if (error instanceof ApiError) {
          if ([404, 405, 501].includes(error.status))
            return { status: 'unsupported' }
          if (error.status === 409) return { status: 'busy' }
        }
        return unavailable
      }
    },
    retry: false,
    staleTime: 30_000,
    gcTime: 0,
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      const { state } = query
      if (state.data?.status === 'ok') return 5 * 60_000
      // Up to two short follow-ups per fresh lookup. A new identity or a
      // manual refresh resets the query, including its update count.
      return state.data?.status === 'busy' &&
        state.dataUpdateCount < 3 &&
        !rechecked.has(query)
        ? 10_000
        : false
    },
    meta: { silent: true },
  })
}
