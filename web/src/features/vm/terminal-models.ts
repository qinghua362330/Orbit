import { queryOptions } from '@tanstack/react-query'
import { api } from '@/lib/api'
import {
  isTerminalPanel,
  terminalPath,
  type TerminalSlot,
} from './terminal-slots'

// IDs are also used in a copyable shell command. Never use a display label
// (or any unvalidated text from the guest) as the value of --model.
const alias = /^(sonnet|opus|haiku)$/
const concrete =
  /^claude-[a-z]{2,24}-[0-9]{1,2}(?:[.-][0-9]{1,2})?(?:-[0-9]{8})?$/

export function terminalModelCatalog(payload: unknown, fallback: string) {
  const rows = Array.isArray(payload)
    ? payload
    : (payload as { data?: unknown } | null)?.data
  if (!Array.isArray(rows)) throw new Error('模型列表格式错误。')
  const ids = new Set<string>()
  const resolved = new Map<string, string>()
  for (const row of rows) {
    const id = row?.id
    if (
      typeof id !== 'string' ||
      (!alias.test(id) && !concrete.test(id)) ||
      (row.owned_by != null && row.owned_by !== 'anthropic') ||
      row.enabled === false
    )
      continue
    ids.add(id)
    if (
      alias.test(id) &&
      typeof row.resolved_model === 'string' &&
      row.resolved_model.startsWith('claude-' + id + '-') &&
      concrete.test(row.resolved_model)
    )
      resolved.set(id, row.resolved_model)
  }
  // Only collapse a short name into a model that this slot actually listed.
  const choices = [...ids].filter((id) => !ids.has(resolved.get(id) ?? ''))
  const family = concrete.test(fallback) ? fallback.split('-')[1] : fallback
  // A successful empty response means the key has no usable model. Never
  // reintroduce a model the gateway has explicitly excluded.
  const preferred =
    choices.find((id) => id === resolved.get(family)) ??
    choices.find((id) => concrete.test(id) && id === fallback) ??
    choices.find((id) => id.startsWith('claude-' + family + '-')) ??
    choices.find((id) => id === family) ??
    choices[0] ??
    ''
  return { choices, preferred }
}

export function terminalModelOptions(vm: TerminalSlot, active: boolean) {
  const root = terminalPath(vm.id)
  const model = vm.model
  const ready = vm.state === 'ready' && vm.mode === 'native'
  return queryOptions({
    queryKey: ['panel', 'terminal-models', root, ready, vm.cli, model] as const,
    enabled: active && ready,
    retry: false,
    staleTime: 15_000,
    gcTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    queryFn: async ({ signal }) => {
      if (!isTerminalPanel())
        throw new Error('请从当前服务的同源面板查看模型。')
      const data = await api<unknown>(root + '/v1/models', {
        signal,
        cache: 'no-store',
        mode: 'same-origin',
        redirect: 'error',
      })
      return terminalModelCatalog(data, model)
    },
  })
}

export function terminalCliModel(id: string) {
  return alias.test(id) || concrete.test(id) ? id : 'sonnet'
}
