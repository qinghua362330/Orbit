import type { QueryClient } from '@tanstack/react-query'
import { api, ApiError } from '@/lib/api'
import { sessionEpoch } from '@/lib/session'
import { meQueryOptions } from '@/features/auth/queries'
import { geminiInventoryOptions } from '@/features/import/gemini-operations'
import { dashboardQueryOptions } from '@/features/overview/queries'
import { vmsListQueryOptions } from '@/features/vm/queries'
import { possibleTerminalId } from '@/features/vm/slot-route'
import {
  canCheckQuota,
  probeTerminalQuota,
  quotaExpired,
  quotaLabel,
} from '@/features/vm/terminal-quota'
import {
  isTerminalPanel,
  terminalListKey,
  terminalRoot,
  type TerminalSlot,
} from '@/features/vm/terminal-slots'

type ProbeItem = {
  vm_id?: string
  id?: string
  ok?: boolean
  error?: unknown
}

function hasManagedSlots(client: QueryClient) {
  const vms =
    client.getQueryData(vmsListQueryOptions().queryKey)?.items ??
    client.getQueryData(dashboardQueryOptions().queryKey)?.vms
  if (
    client.getQueryData(geminiInventoryOptions().queryKey)?.environments?.length
  )
    return true
  return vms && vms.length > 0
}

// 页头不轮询。其他页面没有预加载清单时，点击后才确认要探测的槽。
export function fleetMode(client: QueryClient, onVmPage: boolean) {
  if (!isTerminalPanel()) return 'legacy'
  const slots = client.getQueryData<TerminalSlot[] | null>(terminalListKey)
  if (slots === null || (!onVmPage && !slots) || hasManagedSlots(client))
    return 'legacy'
  return slots?.some(canCheckQuota) ? 'native' : 'inactive'
}

async function managedProbe(): Promise<ProbeItem[]> {
  const data = await api<{ items?: ProbeItem[] }>('/api/panel/probe', {
    method: 'POST',
    body: JSON.stringify({ hop: true, force: true }),
  })
  return data.items ?? []
}

function adminGuard(client: QueryClient) {
  const epoch = sessionEpoch()
  return () => {
    if (
      sessionEpoch() !== epoch ||
      client.getQueryData(meQueryOptions().queryKey)?.role !== 'admin'
    )
      throw new Error('请以管理员身份重新打开面板')
  }
}

export async function probeFleet(client: QueryClient): Promise<{
  items: ProbeItem[]
  warnings: string[]
  skipped: number
}> {
  const checkAdmin = adminGuard(client)
  checkAdmin()
  if (!isTerminalPanel()) {
    const items = await managedProbe()
    checkAdmin()
    return { items, skipped: 0, warnings: [] }
  }

  const warnings: string[] = []
  const [slots, managed] = await Promise.all([
    api<TerminalSlot[]>(
      terminalRoot,
      { cache: 'no-store', mode: 'same-origin', redirect: 'error' },
      (headers) => {
        if (headers.get('x-terminal-cluster-unavailable') === '1')
          warnings.push('原生槽部分节点不可用')
      }
    ).catch((error: unknown) => {
      if (!(
        error instanceof ApiError &&
        error.status === 404 &&
        client.getQueryData(terminalListKey) === null
      ))
        warnings.push('无法读取原生槽清单')
      return []
    }),
    hasManagedSlots(client) ??
      client
        .fetchQuery({ ...vmsListQueryOptions(), retry: false })
        .then((data) => data.items.length > 0)
        .catch(() => {
          warnings.push('无法读取托管槽清单')
          return false
        }),
  ])
  checkAdmin()
  validateSlots(slots)
  const [native, legacy] = await Promise.all([
    readNativeSlots(client, slots, checkAdmin),
    managed
      ? managedProbe().catch(() => {
          warnings.push('托管槽探测失败')
          return []
        })
      : [],
  ])
  checkAdmin()
  return {
    items: [...native.items, ...legacy],
    warnings,
    skipped: native.skipped,
  }
}

function validateSlots(slots: readonly TerminalSlot[]) {
  if (
    !Array.isArray(slots) ||
    slots.some((s) => !s || !possibleTerminalId(s.id)) ||
    new Set(slots.map((s) => s.id)).size !== slots.length
  )
    throw new Error('原生槽清单无效或有重名，请先刷新')
}

/** 仅探测选定的原生槽，不触发其他供应商或传统 VM 的健康检查。 */
export async function probeNativeSlots(
  client: QueryClient,
  slots: readonly TerminalSlot[]
) {
  const checkAdmin = adminGuard(client)
  checkAdmin()
  validateSlots(slots)
  return readNativeSlots(client, slots, checkAdmin)
}

async function readNativeSlots(
  client: QueryClient,
  slots: readonly TerminalSlot[],
  checkAdmin: () => void
) {
  const ready = slots.filter(canCheckQuota)
  const rows: ProbeItem[] = []
  let next = 0
  async function worker() {
    while (next < ready.length) {
      checkAdmin()
      const slot = ready[next++]
      try {
        const sample = await probeTerminalQuota(client, slot)
        const now = Date.now()
        const ok = sample.status === 'ok' && !quotaExpired(sample, now)
        rows.push({
          id: slot.id,
          ok,
          error: ok ? undefined : quotaLabel(sample, now),
        })
      } catch {
        rows.push({ id: slot.id, ok: false, error: '探测未完成' })
      }
    }
  }

  // 控制原生 CLI 的并发数，任一槽失败不取消余下槽或托管内核的独立探测。
  await Promise.all(Array.from({ length: Math.min(2, ready.length) }, worker))
  checkAdmin()
  return { items: rows, skipped: slots.length - ready.length }
}
