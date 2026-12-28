import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from '@/lib/api'
import { healthSummary } from '@/lib/vm-health'
import {
  buildSupplierFilterOptions,
  matchesSupplierFilter,
} from '@/features/afo/types'
import { VmListPage } from './list-page'
import { TerminalCommands } from './terminal-commands'
import { terminalDayStart } from './terminal-day'
import {
  managementInputIssue,
  managementIssue,
  saveTerminalManagement,
  terminalManagement,
} from './terminal-management'
import { TerminalManagementDialog } from './terminal-management-dialog'
import {
  terminalListKey,
  terminalRoot,
  type TerminalSlot,
} from './terminal-slots'
import {
  matchesTerminal,
  terminalHealth,
  terminalSummaryOptions,
  type TerminalSummary,
} from './terminal-summary'
import { terminalVm } from './terminal-vm'
import { TerminalColumn } from './terminal-vm-cells'
import { terminalMenuGroups } from './vm-action-menu'

vi.mock('@tanstack/react-router', async (original) => ({
  ...(await original<typeof import('@tanstack/react-router')>()),
  Link: ({ children }: { children: ReactNode }) => <span>{children}</span>,
}))
vi.mock('@/components/ui/dialog', async (original) => {
  const group = ({ children }: { children: ReactNode }) => <div>{children}</div>
  return {
    ...(await original<typeof import('@/components/ui/dialog')>()),
    Dialog: ({ open, children }: { open: boolean; children: ReactNode }) =>
      open ? <div>{children}</div> : null,
    DialogContent: group,
    DialogDescription: group,
    DialogFooter: group,
    DialogHeader: group,
    DialogTitle: group,
  }
})

vi.mock('@/lib/api', async (original) => ({
  ...(await original<typeof import('@/lib/api')>()),
  api: vi.fn(),
}))

const record = {
  revision: 4,
  supplier: '华东 A',
  subscription_expires_at: '2000-02-29',
}
const slot: TerminalSlot = {
  id: 'slot5873',
  name: '测试终端',
  mode: 'native',
  state: 'stopped',
  node_id: 'node-a',
  cli: null,
  model: 'sonnet',
  detail: '',
  active: 0,
  platform: 'kvm',
  management: record,
}
const summary: TerminalSummary = {
  today: {
    requests: 5,
    unknown_usage: 0,
    input_tokens: 10,
    output_tokens: 6,
    cache_read_input_tokens: 0,
    cache_creation_input_tokens: 0,
    total_tokens: 16,
  },
  health_24h: Array.from({ length: 48 }, (_, i): [number, number] =>
    i === 0 ? [3, 0] : i === 47 ? [0, 1] : [0, 0]
  ),
}

let client: QueryClient
beforeEach(() => {
  vi.stubGlobal('location', {
    hostname: '127.0.0.1',
    origin: 'http://127.0.0.1:8787',
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role: 'admin', user: 'test' })
  client.setQueryData(['panel', 'vms'], { items: [] })
  client.setQueryData(['panel', 'gemini-environments'], {
    available: false,
    environments: [],
  })
  client.setQueryData(terminalListKey, [slot])
})
afterEach(() => {
  client.clear()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

describe('原生槽管理备注', () => {
  it('备注编辑保留原值，显示实际日期范围与用途，后台修改后只能刷新再编辑', () => {
    const render = (
      field: 'supplier' | 'expiry',
      current: TerminalSlot = slot
    ) =>
      renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <TerminalManagementDialog
            slot={slot}
            field={field}
            current={current}
            close={vi.fn()}
          />
        </QueryClientProvider>
      )
    const supplier = render('supplier')
    expect(supplier).toContain('供应商归属标记')
    expect(supplier).toContain('value="华东 A"')
    expect(supplier).toContain('清除标记')
    const date = render('expiry')
    for (const text of [
      '设置订阅到期时间',
      '清除手工日期',
      '不扣费',
      '不会更改实际订阅',
      'value="2000-02-29"',
      'min="2000-01-01"',
      'max="2099-12-31"',
    ]) {
      expect(date).toContain(text)
    }
    const changed = render('supplier', {
      ...slot,
      management: { ...record, revision: 5 },
    })
    expect(changed).toContain('请刷新后重新编辑')
    expect(changed).toContain('刷新列表')
    expect(changed).not.toContain('保存标记')
    expect(api).not.toHaveBeenCalled()
  })
  it('关机可用，原生菜单、供应商筛选和日期搜索都使用同一份备注', () => {
    const command = vi.fn()
    const notes = terminalMenuGroups(slot, command)
      .flat()
      .filter((x) => x.key === 'supplier' || x.key === 'expiry')
    expect(notes.map((x) => x.label)).toEqual(['标记供应商', '设置订阅到期'])
    for (const item of notes) {
      expect(item.disabled).toBeFalsy()
      item.run(null)
    }
    expect(command.mock.calls).toEqual([
      ['supplier', [slot]],
      ['expiry', [slot]],
    ])
    const vm = terminalVm(slot)
    expect(vm).toMatchObject({
      supplier_id: '华东 A',
      supplier_name: '华东 A',
      subscription_expires_at: '2000-02-29',
      subscription_expires_source: 'manual',
    })
    expect(buildSupplierFilterOptions([vm]).options).toEqual([
      { id: '华东 A', label: '华东 A', count: 1 },
    ])
    expect(matchesTerminal(slot, '华东 a')).toBe(true)
    expect(matchesTerminal(slot, '2000-02')).toBe(true)
    const html = renderToStaticMarkup(
      <TerminalCommands.Provider value={command}>
        <TerminalColumn id='supplier' row={{ slot }} />
        <TerminalColumn id='expiry' row={{ slot }} />
      </TerminalCommands.Provider>
    )
    expect(html).toContain('供应商 华东 A，点击编辑')
    expect(html).toContain('2000-02-29')
    expect(html).toContain('手工登记')
    expect(api).not.toHaveBeenCalled()
  })
  it('供应商名称和筛选器保留字相同也能筛选', () => {
    for (const supplier of ['all', 'untagged', 'terminal/all']) {
      const vm = terminalVm({ ...slot, management: { ...record, supplier } })
      const option = buildSupplierFilterOptions([vm]).options[0]
      expect(option.label).toBe(supplier)
      expect(['all', 'untagged']).not.toContain(option.id)
      expect(matchesSupplierFilter(vm, option.id)).toBe(true)
      expect(matchesSupplierFilter(vm, 'untagged')).toBe(false)
    }
  })
  it('明确区分未升级、记录损坏、非原生模式，全部禁止写入', async () => {
    for (const [vm, reason] of [
      [{ ...slot, management: undefined }, '节点尚未升级'],
      [{ ...slot, management: null }, '配置不可读'],
      [{ ...slot, management: { ...record, revision: -1 } }, '配置不可读'],
      [{ ...slot, mode: 'demo' }, '仅原生'],
    ] as const) {
      const menu = terminalMenuGroups(vm, vi.fn()).flat()
      for (const item of menu.filter((x) =>
        ['supplier', 'expiry'].includes(x.key)
      )) {
        expect(item.disabled).toBe(true)
        expect(item.title).toContain(reason)
      }
      expect(terminalManagement(vm)).toBeNull()
      await expect(
        saveTerminalManagement(client, vm, 'expiry', '2029-01-01')
      ).rejects.toThrow(reason)
    }
    const html = renderToStaticMarkup(
      <TerminalColumn
        id='supplier'
        row={{ slot: { ...slot, management: null } }}
      />
    )
    expect(html).toContain('配置不可读')
    expect(api).not.toHaveBeenCalled()
  })
  it('按 Unicode 码点校验供应商，严格校验日历日期和范围', () => {
    expect(
      managementInputIssue('supplier', '  ' + '🌟'.repeat(64) + '  ')
    ).toBeNull()
    for (const bad of [
      ' ',
      '🌟'.repeat(65),
      'a\u0000b',
      'a\u200bb',
      'a\nb',
      'a\u202eb',
    ])
      expect(managementInputIssue('supplier', bad)).toBeTruthy()
    for (const good of ['2000-01-01', '2000-02-29', '2099-12-31'])
      expect(managementInputIssue('expiry', good)).toBeNull()
    for (const bad of [
      '1999-12-31',
      '2100-01-01',
      '2027-02-29',
      '2026-12-32',
      '2025-1-1',
    ])
      expect(managementInputIssue('expiry', bad)).toBeTruthy()
  })
  it.each([
    ['supplier', '  供应商 B  ', { ...record, supplier: '供应商 B' }],
    ['supplier', null, { ...record, supplier: null }],
    [
      'expiry',
      '2028-02-29',
      { ...record, subscription_expires_at: '2028-02-29' },
    ],
    ['expiry', null, { ...record, subscription_expires_at: null }],
  ] as const)(
    '编辑 %s = %s 保留另一字段，只提交三个白名单字段并回读清单',
    async (field, value, body) => {
      const updated = { ...body, revision: 5 }
      vi.mocked(api)
        .mockResolvedValueOnce([slot])
        .mockResolvedValueOnce(updated)
        .mockResolvedValueOnce([{ ...slot, management: updated }])
      const result = await saveTerminalManagement(client, slot, field, value)
      expect(result).toEqual(updated)
      const calls = vi.mocked(api).mock.calls
      expect(calls.map(([path]) => path)).toEqual([
        terminalRoot,
        terminalRoot + '/slot5873/management',
        terminalRoot,
      ])
      expect(calls[1][1]).toMatchObject({
        method: 'POST',
        mode: 'same-origin',
        redirect: 'error',
      })
      expect(JSON.parse(calls[1][1]?.body as string)).toEqual(body)
      expect(client.getQueryData(terminalListKey)).toEqual([
        { ...slot, management: updated },
      ])
    }
  )
  it('原槽已变化、重名或字段被另一管理员修改时不发 POST', async () => {
    for (const list of [
      [],
      [slot, slot],
      [{ ...slot, node_id: 'node-b' }],
      [{ ...slot, management: null }],
      [{ ...slot, management: { ...record, revision: 5 } }],
    ]) {
      vi.mocked(api).mockResolvedValueOnce(list)
      await expect(
        saveTerminalManagement(client, slot, 'supplier', 'test')
      ).rejects.toThrow()
    }
    expect(
      vi.mocked(api).mock.calls.every(([path]) => path === terminalRoot)
    ).toBe(true)
  })
  it('409 不重试或回显原始错误，读回不一致不写前端缓存', async () => {
    vi.mocked(api)
      .mockResolvedValueOnce([slot])
      .mockRejectedValueOnce(new ApiError('private', 409))
    const conflict = await saveTerminalManagement(
      client,
      slot,
      'supplier',
      'test'
    ).catch(managementIssue)
    expect(conflict).toContain('请刷新')
    expect(conflict).not.toContain('private')
    expect(api).toHaveBeenCalledTimes(2)
    vi.mocked(api)
      .mockResolvedValueOnce([slot])
      .mockResolvedValueOnce({ ...record, supplier: 'test', revision: 5 })
      .mockResolvedValueOnce([slot])
    await expect(
      saveTerminalManagement(client, slot, 'supplier', 'test')
    ).rejects.toThrow('回读')
    expect(client.getQueryData(terminalListKey)).toEqual([slot])
  })
  it('非管理员持有旧缓存也不能改备注', async () => {
    client.setQueryData(['panel', 'me'], { role: 'user' })
    await expect(
      saveTerminalManagement(client, slot, 'supplier', 'test')
    ).rejects.toThrow('无法管理')
    expect(api).not.toHaveBeenCalled()
  })
})

describe('终端 24 小时健康时间线', () => {
  it('只计算 48 桶里的实测请求，缺失、负数、非整数和不完整的快照均显示未知', () => {
    const buckets = terminalVm(slot, summary).health_24h
    expect(buckets).toEqual(summary.health_24h)
    expect(healthSummary(buckets)).toMatchObject({
      ok: 3,
      err: 1,
      req: 4,
      pct: 75,
    })
    expect(terminalHealth(null)).toBeUndefined()
    const rest = summary.health_24h!.slice(1)
    for (const pair of [[1, -1], [1.2, 0], [NaN, 0], [0, 1, 2], [1]]) {
      expect(
        terminalHealth({
          ...summary,
          health_24h: [pair as [number, number], ...rest],
        })
      ).toBeUndefined()
    }
    expect(terminalHealth({ ...summary, health_24h: rest })).toBeUndefined()
    const empty = terminalHealth({
      ...summary,
      health_24h: Array.from({ length: 48 }, () => [0, 0]),
    })
    expect(empty).toHaveLength(48)
    expect(healthSummary(empty).pct).toBeNull()
  })
  it('简明巡检复用原版供应商与到期徽章，健康分母不使用今日请求或空桶', () => {
    const now = terminalDayStart()
    const key = terminalSummaryOptions(slot, now, false).queryKey
    const view = () =>
      renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <VmListPage />
        </QueryClientProvider>
      )
    expect(view()).toContain('未提供')
    client.setQueryData(key, summary)
    const html = view()
    expect(html).toContain('供应商 华东 A，点击编辑')
    expect(html).toContain('手工登记')
    expect(html).toContain('近 24h 成功 3 / 总数 4')
    expect(html).toContain('75.0%')
    expect(html).toContain('4 次')
  })
})
