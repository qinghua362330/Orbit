import { useEffect, useMemo } from 'react'
import { useQueries, useQueryClient } from '@tanstack/react-query'
import {
  failedQuota,
  quotaExpired,
  signedOutQuota,
  terminalQuotaOptions,
  type TerminalQuota,
} from './terminal-quota'
import type { TerminalSlot } from './terminal-slots'
import {
  terminalSubscriptionOptions,
  verifyTerminalSubscription,
  type TerminalSubscription,
} from './terminal-subscription'

type Reading = {
  subscription?: TerminalSubscription
  quota?: TerminalQuota
  evidence?: 'signed_out' | 'ok'
}

// An old quota GET may finish after the plan lookup. Only a fresh sample's
// actual check time can displace a confirmed logout. Never infer a tier.
function resolve(
  subscription: TerminalSubscription | undefined,
  planAt: number,
  quota: TerminalQuota | undefined,
  receivedAt: number
): Reading {
  if (quota?.status === 'signed_out' && !quota.stale) {
    if (
      subscription?.status === 'ok' &&
      planAt > (quota.signedOutAt ?? receivedAt)
    )
      return { subscription }
    return {
      subscription: { status: 'signed_out' },
      quota: signedOutQuota,
      evidence: 'signed_out',
    }
  }
  const checked = quota?.checked_at_ms
  const fresh =
    quota?.status === 'ok' &&
    checked != null &&
    checked <= receivedAt &&
    !quotaExpired(quota, Date.now())
  if (subscription?.status === 'signed_out') {
    if (fresh && checked > planAt)
      return { subscription: { status: 'unknown' }, quota, evidence: 'ok' }
    return { subscription, quota: signedOutQuota }
  }
  return { subscription, quota, evidence: fresh ? 'ok' : undefined }
}

// The drawer observes quota passively. Only its existing usage card (or
// a visible list row) enables GET. This join never starts a quota probe.
export function useTerminalReadings(
  slots: TerminalSlot[],
  visible?: (slot: TerminalSlot) => boolean
) {
  const client = useQueryClient()
  const quotas = useQueries({
    queries: slots.map((slot) => terminalQuotaOptions(slot, !!visible?.(slot))),
    combine: (results) =>
      results.map((r) => ({
        data: r.isError ? failedQuota(r.error, r.data) : r.data,
        at: r.dataUpdatedAt,
      })),
  })
  const plans = useQueries({
    queries: slots.map(terminalSubscriptionOptions),
    combine: (results) =>
      results.map((r) => ({
        data: r.data,
        at: r.dataUpdatedAt,
        fetching: r.isFetching,
      })),
  })
  const rows = useMemo(
    () =>
      plans.map(({ data, at, fetching }, i) => ({
        ...resolve(data, at, quotas[i].data, quotas[i].at),
        fetching,
      })),
    [plans, quotas]
  )
  useEffect(() => {
    rows.forEach(({ evidence, fetching }, i) => {
      if (evidence && !fetching)
        verifyTerminalSubscription(client, slots[i], evidence)
    })
  }, [client, slots, rows])
  return rows
}
