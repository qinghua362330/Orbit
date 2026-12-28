import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { slotSeqOf } from '@/lib/vm-kind'
import { FleetActions } from '@/features/fleet/fleet-actions'
import { MobileVmPage } from '@/features/mobile/vm-page'
import { VmListPage } from './list-page'
import { runTerminalAction } from './terminal-commands'
import { quotaKey } from './terminal-quota'
import { terminalListKey, type TerminalSlot } from './terminal-slots'
import { subscriptionKey } from './terminal-subscription'
import {
  matchesTerminal,
  terminalSummaryOptions,
  terminalTotals,
  type TerminalSummary,
} from './terminal-summary'
import { terminalVm, terminalFacts, terminalRow } from './terminal-vm'
import { TerminalToday } from './terminal-vm-cells'
import { terminalMenuGroups } from './vm-action-menu'
import { partitionBatchTargets, runVmBatchOperation } from './vm-batch-model'
import { sortVms } from './vm-table'

const { panelUrl, tokenKey, linux } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

vi.mock('@tanstack/react-router', async (original) => ({
  ...(await original<typeof import('@tanstack/react-router')>()),
  Link: ({ children }: { children: ReactNode }) => <span>{children}</span>,
}))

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
    getItem: (name: string) => (name === tokenKey ? 'test-admin' : null),
  })
}
afterEach(() => vi.unstubAllGlobals())

describe('终端槽位列表', () => {
  it.each([
    ['电脑', VmListPage],
    ['手机', MobileVmPage],
  ] as const)('%s 原生槽列表展示套餐、五小时和每周剩余', (kind, Page) => {
    local()
    const client = new QueryClient()
    client.setQueryData(['panel', 'me'], { role: 'admin', user: 'test' })
    client.setQueryData(['panel', 'vms'], { items: [] })
    client.setQueryData(['panel', 'gemini-environments'], {
      available: false,
      environments: [],
    })
    const native: TerminalSlot = { ...vm, mode: 'native', platform: 'kvm' }
    client.setQueryData(terminalListKey, [native])
    client.setQueryData(subscriptionKey(native), {
      status: 'ok',
      subscription_type: 'max',
      rate_limit_tier: 'default_claude_max_20x',
    })
    client.setQueryData(quotaKey(native), {
      status: 'ok',
      stale: false,
      checked_at_ms: Date.now(),
      five_hour: { used_percentage: 37, resets_at: null },
      seven_day: { used_percentage: 63, resets_at: null },
      seven_day_sonnet: null,
    })
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <Page onPlatformChange={() => {}} />
      </QueryClientProvider>
    )
    if (kind === '电脑') expect(html).toContain('探测用量 独立终端')
    for (const value of ['Max 20x', '5H', '7D', '63%', '37%'])
      expect(html).toContain(value)
    client.clear()
  })
  it.each([
    ['电脑', VmListPage],
    ['手机', MobileVmPage],
  ] as const)('%s 在只有终端时使用原版虚拟机列表和筛选', (_kind, Page) => {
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
        <Page onPlatformChange={() => {}} />
      </QueryClientProvider>
    )
    expect(html).toContain('筛选槽位')
    expect(html).toContain('更多操作 slot2')
    expect(html).not.toContain('搜索终端槽位')
    expect(html).not.toContain('还没有虚拟机')
    if (_kind === '电脑') {
      expect(html.includes('终端槽回收站')).toBe(linux)
      for (const text of [
        '创建槽位',
        '简明巡检',
        '详细运维',
        '方格树',
        '独立终端',
        '详情',
        've-row',
        '批量操作',
      ])
        expect(html).toContain(text)
      expect(html).not.toContain('还没有凭证')
    } else {
      expect(html).toContain('aria-label="搜索槽位"')
      expect(html).toContain('平台')
      expect(html).toContain('独立终端')
    }
  })
  it('按编号、显示名、模式、模型和 CLI 版本查找', () => {
    for (const name of ['SLOT2', '  独立 ', '离线', 'SONNET', '2.1.357'])
      expect(matchesTerminal(vm, name)).toBe(true)
    expect(matchesTerminal(vm, 'slot9')).toBe(false)
  })
  it('原生槽编号按数字升降排序，不根据自由文本或超大整数推断', () => {
    const rows = ['slot1234', 'slot2', 'slot10'].map((id) =>
      terminalVm({ ...vm, id })
    )
    expect(rows.map((row) => slotSeqOf(row))).toEqual([1234, 2, 10])
    expect(sortVms(rows, 'slot', 'asc').map((row) => row.slot_code)).toEqual([
      'slot2',
      'slot10',
      'slot1234',
    ])
    expect(sortVms(rows, 'slot', 'desc').map((row) => row.slot_code)).toEqual([
      'slot1234',
      'slot10',
      'slot2',
    ])
    for (const id of [
      'slot0',
      'slot2-test',
      'xslot23',
      'slot10000000000000000',
    ])
      expect(terminalVm({ ...vm, id }).slot_seq).toBeUndefined()
  })
  it('同名槽位按来源隔离，原生槽不会进入原版批量通道', async () => {
    const native = terminalVm(vm)
    const other = { id: vm.id, name: vm.name }
    expect(terminalRow(other)).toBeUndefined()
    expect(terminalRow({ ...other, id: native.id })).toBeUndefined()
    expect(native.id).not.toBe(other.id)
    for (const action of [
      'recover',
      'enable',
      'disable',
      'reset',
      'delete',
    ] as const)
      expect(partitionBatchTargets(action, [native]).eligible).toEqual([])
    expect(partitionBatchTargets('delete', [native, other]).eligible).toEqual([
      other,
    ])
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    const result = await runVmBatchOperation({
      action: 'delete',
      targets: [native],
    })
    expect(result.outcomes[0].status).toBe('skipped')
    expect(fetch).not.toHaveBeenCalled()
  })
  it('提交前重新核对来源、目标唯一性与活动连接，失配不得启停', async () => {
    local()
    const fetch = vi.fn<typeof globalThis.fetch>()
    vi.stubGlobal('fetch', fetch)
    for (const list of [
      [],
      [{ ...vm, node_id: 'moved' }],
      [vm, { ...vm, node_id: 'duplicate' }],
      [{ ...vm, active: 1 }],
      [{ ...vm, since: 123 }],
      [{ ...vm, proxy_id: 'px-changed' }],
    ]) {
      fetch.mockResolvedValueOnce(Response.json({ ok: true, data: list }))
      await expect(runTerminalAction(vm, 'stop')).rejects.toThrow('槽位')
    }
    expect(fetch.mock.calls).toHaveLength(6)
    for (const [url, init] of fetch.mock.calls) {
      expect(url).toBe(panelUrl('/api/panel/terminal-slots'))
      expect(init?.method ?? 'GET').toBe('GET')
    }
  })
  it('缓存命中采用实际比率，列表仅保留公开代理编号', () => {
    const usage = {
      ...report,
      today: { ...report.today, cache_hit_rate: 0.375 },
    }
    expect(terminalFacts({ slot: vm, usage }).cache).toBe(37.5)
    expect(terminalFacts({ slot: vm }).cache).toBeNull()
    expect(terminalVm({ ...vm, proxy_id: 'px-safe' }).proxy_id).toBe('px-safe')
    expect(
      terminalVm({ ...vm, proxy_id: 'https://example.invalid' }).proxy_id
    ).toBeUndefined()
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
  it('未收到有效用量回执时不把 2xx 当成空记录，停机无快照则为合法空值', async () => {
    local()
    const client = new QueryClient()
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(Response.json({ ok: true, data: {} }))
      .mockResolvedValueOnce(
        Response.json({
          ok: true,
          data: {
            report: {
              today: { requests: 0 },
              totals: { requests: 0 },
              recent: [null],
            },
          },
        })
      )
      .mockResolvedValueOnce(
        Response.json({ ok: true, data: { report: null } })
      )
    vi.stubGlobal('fetch', fetch)
    const stopped = terminalSummaryOptions(
      { ...vm, state: 'stopped' },
      123,
      false
    )
    await expect(
      client.fetchQuery(terminalSummaryOptions(vm, 123, false))
    ).rejects.toThrow('用量')
    await expect(client.fetchQuery(stopped)).rejects.toThrow('用量')
    await expect(client.fetchQuery(stopped)).resolves.toBeNull()
    expect(fetch).toHaveBeenCalledTimes(3)
    client.clear()
  })
  it('运行时只查询汇总，同一结果可复用，停机只查快照，打开抽屉时暂停', async () => {
    local()
    const client = new QueryClient()
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(Response.json({ ok: true, data: report }))
      .mockResolvedValueOnce(
        Response.json({
          ok: true,
          data: { report: { ...report, totals: report.today, recent: [] } },
        })
      )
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
    expect(await client.fetchQuery(stopped)).toMatchObject(report)
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      panelUrl(
        '/api/panel/terminal-slots/slot2/v1/overview?limit=0&since_ms=123'
      ),
      panelUrl('/api/panel/terminal-slots/slot2/snapshot'),
    ])
  })
  it('原版列表和方格共用实际计数，保留原版菜单顺序，不向旧槽发送操作', () => {
    const row = { slot: vm, usage: report }
    expect(terminalFacts(row)).toMatchObject({
      sessions: 2,
      running: 1,
      read: 102,
      write: 4,
      requests: 7,
      tokens: 500,
    })
    expect(terminalVm(vm, report)).toMatchObject({
      today_input_tokens: 311,
      today_output_tokens: 83,
    })
    const html = renderToStaticMarkup(<TerminalToday row={row} />)
    for (const field of [
      '会话总数 2',
      '执行中 1',
      '缓存读取 102',
      '缓存写入 4',
      '500 Token',
    ])
      expect(html).toContain(field)
    const slot = { ...vm, mode: 'native' as const, platform: 'kvm' as const }
    const command = vi.fn()
    const menu = terminalMenuGroups(slot, command).flat()
    expect(menu.map((i) => i.label)).toEqual([
      '连通性测试',
      '查看统计',
      '探测用量',
      '遥测设置',
      '重新授权',
      '刷新令牌',
      '打包 JSON',
      '分配给租户',
      '标记供应商',
      '设置订阅到期',
      '设为活跃',
      '恢复服务',
      '终端',
      '代理配置',
      '停止',
      '重启',
      '恢复状态',
      '重置实例',
      linux ? '移入回收站' : '删除',
    ])
    for (const item of menu.filter((i) => i.disabled)) {
      expect(item.title).toBeTruthy()
    }
    for (const key of [
      'test',
      'stats',
      'quota',
      'telemetry',
      'reauth',
      'service',
      'terminal',
      'proxy',
      'recover',
    ]) {
      const item = menu.find((item) => item.key === key)
      expect(item, key).toBeDefined()
      expect(item?.disabled, key).toBeFalsy()
      item!.run(null)
    }
    expect(command.mock.calls.map(([key]) => key)).toEqual([
      'api',
      'usage',
      'quota',
      'telemetry',
      'login',
      'service',
      'terminal',
      'proxy',
      'recover',
    ])
    expect(menu[menu.length - 1]?.disabled).toBe(true)
  })
  it('各运行阶段的禁用项都有原因，过渡状态不提示用户再次启动', () => {
    for (const state of [
      'stopping',
      'booting',
      'stopped',
      'error',
      'ready',
    ] as const) {
      const menu = terminalMenuGroups(
        { ...vm, mode: 'native', platform: 'kvm', state },
        vi.fn()
      ).flat()
      for (const item of menu.filter((i) => i.disabled)) {
        expect(item.title, state + ' ' + item.key).toBeTruthy()
        if (state === 'stopping' || state === 'booting')
          expect(item.title).not.toContain('请先启动')
      }
    }
  })
  it('已停止的槽只展示接口信息，不承诺面板回收站可恢复', () => {
    const menu = terminalMenuGroups(
      { ...vm, mode: 'native', platform: 'kvm', state: 'stopped' },
      vi.fn()
    ).flat()
    expect(menu.find((item) => item.key === 'test')?.label).toBe('接口信息')
    expect(menu.find((item) => item.key === 'remove')?.title).toContain(
      '已停止'
    )
  })
  it('历史超过预览长度时，按后台总数和实际排队数展示', () => {
    const usage: TerminalSummary = {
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
    const html = renderToStaticMarkup(
      <TerminalToday row={{ slot: vm, usage }} />
    )
    expect(html).toContain('会话总数 85')
    expect(html).toContain('执行中 1')
    expect(html).toContain('排队 3')
  })
  it('保留原版管理员菜单，原生槽禁用托管内核操作，原槽和 Gemini 仍可管理', () => {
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
    const native = view()
    for (const label of [
      '刷新',
      '额度探测',
      '全槽更新',
      '重装当前内核',
      '更多全局操作',
    ])
      expect(native).toContain(label)
    expect(native.match(/aria-disabled="true"/g)).toHaveLength(3)
    expect(native).toContain('/usage')
    expect(view(false)).toContain('aria-disabled="true"')
    client.setQueryData(['panel', 'vms'], { items: [{ id: 'old' }] })
    expect(view()).not.toContain('aria-disabled="true"')
    client.setQueryData(['panel', 'vms'], { items: [] })
    client.setQueryData(['panel', 'gemini-environments'], {
      environments: [{ id: 'legacy' }],
    })
    expect(view()).not.toContain('aria-disabled="true"')
    client.setQueryData(['panel', 'me'], { role: 'viewer', user: 'test' })
    expect(view()).toContain('刷新')
    expect(view()).not.toContain('全槽更新')
  })
})
