import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { FleetActions } from '@/features/fleet/fleet-actions'
import { MobileVmPage } from '@/features/mobile/vm-page'
import { VmListPage } from './list-page'
import { TerminalSlotList } from './terminal-slot-list'
import { terminalListKey, type TerminalSlot } from './terminal-slots'
import {
  matchesTerminal,
  terminalSummaryOptions,
  terminalTotals,
  type TerminalSummary,
} from './terminal-summary'

const vm: TerminalSlot = {
  id: 'slot2',
  name: '独立终端',
  mode: 'demo',
  model: 'sonnet',
  cli: '2.1.357',
  state: 'ready',
  detail: '已就绪',
  active: 0,
}
const report: TerminalSummary = {
  today: {
    requests: 7,
    unknown_usage: 0,
    input_tokens: 311,
    output_tokens: 83,
    cache_read_input_tokens: 102,
    cache_creation_input_tokens: 4,
    total_tokens: 500,
  },
  sessions: [
    { state: 'idle' },
    { state: 'running', standby: false },
    { state: 'idle', standby: true },
    { state: 'starting', standby: true },
  ],
}
function local() {
  vi.stubGlobal('location', {
    hostname: '127.0.0.1',
    origin: 'http://127.0.0.1:8787',
  })
  vi.stubGlobal('localStorage', {
    getItem: (name: string) =>
      name === 'kin_console_token' ? 'test-admin' : null,
  })
}
afterEach(() => vi.unstubAllGlobals())

describe('终端槽位列表', () => {
  it.each([
    ['电脑', VmListPage],
    ['手机', MobileVmPage],
  ] as const)('%s 在只有终端时保留创建并收起旧筛选', (_kind, Page) => {
    local()
    const client = new QueryClient()
    client.setQueryData(['panel', 'me'], { role: 'admin', user: 'test' })
    client.setQueryData(['panel', 'vms'], { items: [] })
    client.setQueryData(['panel', 'gemini-environments'], {
      available: false,
      environments: [],
    })
    client.setQueryData(terminalListKey, [vm])
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <Page />
      </QueryClientProvider>
    )
    expect(html).toContain('创建槽位')
    expect(html).toContain('搜索终端槽位')
    expect(html).toContain('独立终端')
    for (const text of [
      '其他槽位',
      '导入 Gemini',
      '额度探测',
      '批量操作',
      '还没有虚拟机',
    ])
      expect(html).not.toContain(text)
  })
  it('按编号、显示名、模式、模型和 CLI 版本查找', () => {
    for (const name of ['SLOT2', '  独立 ', '离线', 'SONNET', '2.1.357'])
      expect(matchesTerminal(vm, name)).toBe(true)
    expect(matchesTerminal(vm, 'slot9')).toBe(false)
  })
  it('累计实际计数，缺失项不伪装为零', () => {
    expect(terminalTotals([report, report, null])).toMatchObject({
      measured: 2,
      total: 1000,
      read: 204,
      write: 8,
      requests: 14,
    })
    expect(terminalTotals([undefined]).requests).toBeNull()
    expect(
      terminalTotals([
        {
          today: {
            ...report.today,
            unknown_usage: 1,
            cache_read_input_tokens: 0,
          },
        },
      ])
    ).toMatchObject({ partial: true, read: null })
  })
  it('运行时只查询汇总，同一结果可复用，停机只查快照，打开抽屉时暂停', async () => {
    local()
    const client = new QueryClient()
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(Response.json({ ok: true, data: report }))
      .mockResolvedValueOnce(Response.json({ ok: true, data: { report } }))
    vi.stubGlobal('fetch', fetch)
    const live = terminalSummaryOptions(vm, 123, false)
    const stopped = terminalSummaryOptions(
      { ...vm, state: 'stopped' },
      123,
      false
    )
    expect(terminalSummaryOptions(vm, 123, true).enabled).toBe(false)
    expect(
      terminalSummaryOptions({ ...vm, state: 'booting' }, 123, false).enabled
    ).toBe(false)
    expect(live.refetchInterval).toBe(15000)
    expect(stopped.refetchInterval).toBe(false)
    expect(await client.fetchQuery(live)).toEqual(report)
    expect(await client.fetchQuery(live)).toEqual(report)
    expect(await client.fetchQuery(stopped)).toEqual(report)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      '/api/panel/terminal-slots/slot2/v1/overview?limit=0&since_ms=123',
      '/api/panel/terminal-slots/slot2/snapshot',
    ])
  })
  it('列表和方格都展示真实数值、运行会话和原有操作', () => {
    const client = new QueryClient()
    const since = new Date().setHours(0, 0, 0, 0)
    client.setQueryData(
      terminalSummaryOptions(vm, since, false).queryKey,
      report
    )
    for (const grid of [true, false]) {
      const html = renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <TerminalSlotList slots={[vm]} grid={grid} standalone />
        </QueryClientProvider>
      )
      expect(html).toContain(grid ? 've-tile' : 've-row')
      expect(html).toContain('<dt>会话总数</dt><dd>2<small> · 1 执行中</small>')
      for (const field of [
        '独立终端',
        '2.1.357',
        'slot2',
        '会话总数',
        '执行中',
        '311',
        '83',
        '102',
        '缓存写',
        '终端',
        '用量',
        '接口',
        '停止',
      ])
        expect(html).toContain(field)
      expect(html).not.toContain('导入 Gemini')
    }
  })
  it('历史超过预览长度时，按后台总数和实际排队数展示', () => {
    const client = new QueryClient()
    client.setQueryData(
      terminalSummaryOptions(vm, new Date().setHours(0, 0, 0, 0), false)
        .queryKey,
      {
        ...report,
        history: {
          total: 85,
          saved: 84,
          archived: 83,
          interrupted: 0,
          waiting_tool: 0,
          resumed: 5,
        },
        queue: {
          running: 1,
          waiting: 3,
          limit: 1,
          key_limit: 1,
          capacity: 32,
          timeout_ms: 8000,
          rejected: 0,
          timed_out: 0,
          cancelled: 0,
        },
      }
    )
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TerminalSlotList slots={[vm]} standalone />
      </QueryClientProvider>
    )
    expect(html).toContain('<dt>会话总数</dt><dd>85<small> · 1 执行中</small>')
    expect(html).toContain('3 请求排队')
  })
  it('只有终端槽时收起全局内核操作，原槽或 Gemini 仍可管理', () => {
    local()
    const client = new QueryClient()
    client.setQueryData(['panel', 'me'], { role: 'admin', user: 'test' })
    client.setQueryData(terminalListKey, [vm])
    const view = (vmPage = true) =>
      renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <FleetActions isVmPage={vmPage} />
        </QueryClientProvider>
      )
    expect(view()).toContain('刷新')
    expect(view()).not.toContain('全槽更新')
    expect(view()).not.toContain('重装当前内核')
    expect(view(false)).toContain('全槽更新')
    client.setQueryData(['panel', 'vms'], { items: [{ id: 'old' }] })
    expect(view()).toContain('重装当前内核')
    client.setQueryData(['panel', 'vms'], { items: [] })
    client.setQueryData(['panel', 'gemini-environments'], {
      environments: [{ id: 'legacy' }],
    })
    expect(view()).toContain('全槽更新')
  })
})
