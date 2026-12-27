import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { Dashboard } from '@/types/panel-overview'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { quotaKey, type TerminalQuota } from '@/features/vm/terminal-quota'
import type { TerminalSlot } from '@/features/vm/terminal-slots'
import { terminalListKey } from '@/features/vm/terminal-slots'
import { OverviewPage } from './index'

vi.mock('@tanstack/react-router', async (original) => ({
  ...(await original<typeof import('@tanstack/react-router')>()),
  Link: ({ children }: { children: ReactNode }) => <a>{children}</a>,
}))
vi.mock('./host-column', () => ({ HostColumn: () => null }))

const vm: TerminalSlot = {
  id: 'slot',
  name: '测试',
  mode: 'demo',
  state: 'ready',
  model: 'sonnet',
  active: 1,
  detail: '',
  cli: '2.1.357',
}

function overview(
  slots: TerminalSlot[],
  dashboard: Dashboard,
  quota?: TerminalQuota
) {
  const client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role: 'admin', user: 'demo' })
  client.setQueryData(['panel', 'dashboard'], dashboard)
  client.setQueryData(terminalListKey, slots)
  if (quota) client.setQueryData(quotaKey(slots[0]), quota)
  vi.stubGlobal('location', {
    origin: 'http://localhost',
    hostname: 'localhost',
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  try {
    return renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <OverviewPage />
      </QueryClientProvider>
    )
  } finally {
    vi.unstubAllGlobals()
    client.clear()
  }
}

describe('终端槽总览', () => {
  it('只取原网关日志总量，不重加各虚拟机内的交互请求', () => {
    const html = overview(
      [vm, { ...vm, id: 'slot2', mode: 'native', state: 'stopped', active: 0 }],
      {
        summary: { requests: 0 },
        db_totals: {
          requests: 65,
          input_tokens: 982,
          output_tokens: 649,
          cache_read_tokens: 270,
          cache_creation_tokens: 73,
          cache_hit_rate: 0.89934,
        },
      }
    )
    for (const value of [
      '1/2 运行中',
      '已停止 1',
      '当前连接 1',
      '>65<',
      '输入 982 / 输出 649 Token',
      '号池额度',
      '三主池二态汇总',
      '判定为运行的虚拟机',
      '5h 额度使用率',
      '健康 50%',
      '可用 1',
      '不可用 1',
      '/usage',
      '89.9%',
      '读取 270 / 写入 73',
    ])
      expect(html).toContain(value)
    expect(html).not.toContain('暂无有效凭证')
    expect(html).not.toContain('无凭证')
  })
  it('只用有效的原生槽缓存计算五小时最高用量，不把空缓存或过期数据当成 0%', () => {
    const native: TerminalSlot = { ...vm, mode: 'native' }
    const cached: TerminalQuota = {
      status: 'ok',
      checked_at_ms: Date.now(),
      stale: false,
      five_hour: { used_percentage: 43, resets_at: null },
      seven_day: { used_percentage: 10, resets_at: null },
      seven_day_sonnet: null,
    }
    const html = overview([native], {}, cached)
    for (const label of [
      '取有效读数中的最高值',
      '探测用量',
      '57%',
      '90%',
      '>43<small',
    ])
      expect(html).toContain(label)
    const old = overview([native], {}, { ...cached, stale: true })
    expect(old).toContain('上次剩余')
    expect(old).toContain('请先探测原生槽用量')
    expect(old).not.toContain('>43<small')
    expect(overview([native], {})).toContain('请先探测原生槽用量')
  })
  it('无日志时不填 0% 命中率', () => {
    expect(overview([], {})).toContain('创建第一个终端槽位')
    const html = overview([vm], {})
    expect(html).not.toContain('>0%<')
    expect(html).toContain('读取 — / 写入 —')
  })
})
