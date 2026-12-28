import type { TerminalSlot } from './terminal-slots'
import { terminalWindow, type TerminalSummary } from './terminal-summary'

type Dispatch = NonNullable<TerminalSummary['dispatch']>

export function validDispatch(
  record: Dispatch | undefined
): record is Dispatch {
  return (
    !!record &&
    typeof record.enabled === 'boolean' &&
    Number.isSafeInteger(record.revision) &&
    record.revision > 0
  )
}

// Never recover a running switch from an offline snapshot or stale boot.
export function liveDispatch(
  slot: TerminalSlot,
  usage?: Pick<TerminalSummary, 'dispatch' | 'snapshot_ms'> | null
) {
  return slot.state === 'ready' &&
    slot.mode === 'native' &&
    !usage?.snapshot_ms &&
    validDispatch(usage?.dispatch)
    ? usage.dispatch
    : null
}

// The inventory and overview can arrive out of order. Never let an older
// reading overwrite a confirmed switch, or use a snapshot for live writes.
export function currentDispatch(
  slot: TerminalSlot,
  usage?: Pick<TerminalSummary, 'dispatch' | 'snapshot_ms'> | null
) {
  if (
    usage?.snapshot_ms ||
    (usage?.dispatch !== undefined && !validDispatch(usage.dispatch))
  )
    return null
  const listed = liveDispatch(slot, slot)
  const current = liveDispatch(slot, usage)
  if (!current || !listed) return current ?? listed
  if (
    current.revision === listed.revision &&
    current.enabled !== listed.enabled
  )
    return null
  return current.revision >= listed.revision ? current : listed
}

export function liveSeats(slot: TerminalSlot, usage?: TerminalSummary | null) {
  const seats = usage?.seats
  if (
    slot.state !== 'ready' ||
    slot.mode !== 'native' ||
    usage?.snapshot_ms ||
    !seats ||
    !Number.isSafeInteger(seats.occupied) ||
    seats.occupied < 0 ||
    (seats.limit !== null &&
      (!Number.isSafeInteger(seats.limit) ||
        seats.limit < 1 ||
        seats.limit > 12))
  )
    return null
  // An existing tool handoff may outlive a capacity reduction.
  return seats
}

export function weekUsage(usage?: TerminalSummary | null) {
  const week = terminalWindow(usage, 'week')
  if (!week) return null
  const entirelyMissing =
    week.unknown_usage > 0 &&
    week.unknown_usage === week.requests &&
    !week.total_tokens
  return {
    ...week,
    tokens: entirelyMissing ? null : week.total_tokens,
    label: week.basis === 'subscription' ? '订阅周' : '近 7 天',
  }
}
