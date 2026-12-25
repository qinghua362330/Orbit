import { queryOptions } from '@tanstack/react-query'
import { api } from '@/lib/api'

export type UsageCounters = {
  input_tokens: number | null
  output_tokens: number | null
  cache_read_input_tokens: number | null
  cache_creation_input_tokens: number | null
  total_tokens: number
}

export type UsageRow = UsageCounters & {
  request_id: string
  created_ms: number
  route: string
  status: 'ok' | 'tool' | 'error' | 'cancelled'
  first_ms: number | null
  elapsed_ms: number | null
}

export function isReceipt(value: unknown): value is string {
  return typeof value === 'string' && /^req_[0-9a-f]{32}$/.test(value)
}

// 短串只查本页。完整 ID 跨天匹配，本页没有时才允许在线查询单笔。
export function selectUsage(
  rows: UsageRow[],
  filter: string,
  since: number | undefined,
  canQuery: boolean
) {
  const value = filter.trim()
  const receipt = isReceipt(value) ? value : null
  const needle = value.toLowerCase()
  const matches = rows.filter((row) =>
    receipt
      ? row.request_id === receipt
      : (since == null || row.created_ms >= since) &&
        row.request_id.includes(needle)
  )
  return {
    matches,
    receipt,
    lookup: canQuery && !matches.length ? receipt : null,
  }
}

export function receiptOptions(root: string, receipt: string | null) {
  return queryOptions({
    queryKey: ['panel', 'terminal-receipt', root, receipt] as const,
    enabled: isReceipt(receipt),
    retry: false,
    staleTime: Infinity,
    gcTime: 60_000,
    queryFn: async ({ signal }) => {
      if (!isReceipt(receipt)) throw new Error('请求 ID 格式无效')
      const result = await api<{ recent: UsageRow[]; record_errors?: number }>(
        root + '/v1/usage?request_id=' + receipt + '&limit=1',
        { signal, cache: 'no-store', mode: 'same-origin', redirect: 'error' }
      )
      if (!Array.isArray(result?.recent)) throw new Error('用量记录格式无效')
      // 旧版可能忽略 request_id。只保留精确命中的单笔记录。
      return {
        row: result.recent.find((row) => row?.request_id === receipt),
        errors: result.record_errors,
      }
    },
  })
}
