import type { ReactNode } from 'react'
import {
  QueryClient,
  QueryClientProvider,
  QueryObserver,
} from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { tierVisual } from '@/lib/tier-visual'
import { claudeTier, vmBuckets } from '@/lib/vm-status'
import { SlotRouteDetail } from './slot-route-detail'
import { terminalDayStart } from './terminal-day'
import { TerminalLoginSession } from './terminal-login-session'
import {
  discardTerminalQuota,
  quotaKey,
  terminalQuotaBoundary,
} from './terminal-quota'
import {
  terminalListKey,
  terminalPath,
  type TerminalSlot,
} from './terminal-slots'
import {
  parseSubscription,
  subscriptionKey,
  terminalSubscriptionOptions,
} from './terminal-subscription'
import { terminalUsageScope } from './terminal-summary'
import { terminalRow, terminalTierLabel, terminalVm } from './terminal-vm'
import { fleetSummary, slotAction, slotReason } from './vm-brief-model'
import { TierBadge } from './vm-brief-parts'
import { VmPosture } from './vm-posture'
import { needsAttention, vmListState } from './vm-rack-model'
import { filterVms } from './vm-table'

const { panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

vi.mock('@tanstack/react-router', async (original) => ({
  ...(await original<typeof import('@tanstack/react-router')>()),
  Link: ({ children }: { children: ReactNode }) => <span>{children}</span>,
  useNavigate: () => vi.fn(),
}))
// Render the drawer in place instead of a client-only portal.
vi.mock('@/components/ui/sheet', () => {
  const Inline = ({ children }: { children: ReactNode }) => <>{children}</>
  return {
    Sheet: Inline,
    SheetContent: Inline,
    SheetTitle: Inline,
    SheetDescription: Inline,
  }
})

const slot: TerminalSlot = {
  id: 'slot42',
  name: '原生槽',
  mode: 'native',
  state: 'ready',
  platform: 'kvm',
  node_id: 'test',
  since: 1000,
  model: 'sonnet',
  cli: null,
  detail: '',
  active: 0,
}
const max = {
  status: 'ok',
  subscription_type: 'max',
  rate_limit_tier: 'default_claude_max_20x',
} as const
const pro = { status: 'ok', subscription_type: 'pro' } as const
const read = vi.fn<(url: string, init: RequestInit) => Promise<Response>>()
const options = terminalSubscriptionOptions(slot)
const response = (data: unknown) => Response.json({ ok: true, data })
const vm = (data: unknown, value = slot) =>
  terminalVm(value, undefined, undefined, parseSubscription(data))
let client: QueryClient

it('只采用当前绑定的出口结论，保留电源开关并分开显示待确认状态', () => {
  const failed = vm(pro, { ...slot, egress_check: 'failed' })
  expect(failed.status).toBe('running')
  expect(vmListState(failed)).toBe('unavailable')
  expect(needsAttention(failed)).toBe(true)
  expect(slotReason(failed, Date.now())).toContain('出口检查未通过')
  const pending = vm(pro, { ...slot, egress_check: 'pending' })
  expect(vmListState(pending)).toBe('restricted')
  expect(slotReason(pending, Date.now())).toContain('出口待确认')
  const ready = { ...slot, egress_check: 'ok' as const }
  expect(vmListState(terminalVm(ready))).toBe('restricted')
  expect(vmListState(vm(pro, ready))).toBe('normal')
  expect(vmListState(vm({ status: 'signed_out' }, ready))).toBe('unavailable')
  expect(vmListState(vm(pro))).toBe('normal')
})

beforeEach(() => {
  client = new QueryClient()
  vi.stubGlobal('location', new URL('http://127.0.0.1:8787'))
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => (key === tokenKey ? 'test-admin' : null),
  })
  vi.stubGlobal('fetch', read)
})
afterEach(() => {
  vi.unstubAllGlobals()
  client.clear()
  read.mockReset()
})

describe('原生 Claude 套餐', () => {
  it('管理员日志深链沿用本次用量的接单开关，普通用户和无权限快照不显示', () => {
    client.setQueryData(terminalListKey, [slot])
    const key = [
      'panel',
      'terminal-usage',
      terminalPath(slot.id),
      true,
      terminalDayStart(),
      ...terminalUsageScope(slot),
    ]
    const today = { requests: 0, errors: 0, total_tokens: 0 }
    const report = {
      today,
      totals: today,
      recent: [],
      dispatch: { enabled: false, revision: 41 },
    }
    client.setQueryData(key, report)
    const view = () =>
      renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <SlotRouteDetail id={slot.id} source='terminal'>
            托管槽
          </SlotRouteDetail>
        </QueryClientProvider>
      )
    client.setQueryData(['panel', 'me'], { role: 'admin' })
    expect(view()).toContain('恢复接单 原生槽')
    client.setQueryData(key, { ...report, snapshot_ms: 111 })
    expect(view()).not.toContain('恢复接单 原生槽')
    client.setQueryData(key, report)
    client.setQueryData(['panel', 'me'], { role: 'user' })
    expect(view()).not.toContain('恢复接单 原生槽')
    expect(read).not.toHaveBeenCalled()
  })
  it.each([
    ['free', null, null, 'Free'],
    ['pro', null, null, 'Pro'],
    ['max', null, null, 'Max'],
    ['max', 'default_claude_max_5x', null, 'Max 5x'],
    ['max', 'default_claude_max_20x', null, 'Max 20x'],
    ['team', null, 'premium', 'Team Premium'],
    ['team', null, 'standard', 'Team Standard'],
    ['team', null, null, 'Team'],
    ['enterprise', null, null, 'Enterprise'],
  ] as const)('只使用明确的套餐和档位 %s %s %s', (type, rate, seat, label) => {
    const row = vm({
      status: 'ok',
      subscription_type: type,
      rate_limit_tier: rate,
      seat_tier: seat,
    })
    expect(row.has_token).toBeUndefined()
    expect(row.plan_hidden).toBe(false)
    expect(claudeTier(row).text).toBe(label)
    expect(tierVisual(row).label).toBe(label)
    expect(renderToStaticMarkup(<TierBadge vm={row} />)).toContain(label)
    expect(filterVms([row], label.toUpperCase(), 'all', 'claude')).toEqual([
      row,
    ])
    expect(filterVms([row], label, 'all', 'gpt')).toEqual([])
    if (seat)
      expect(tierVisual(row).accent).toBe(seat === 'premium' ? 'max' : 'pro')
  })

  it('缺字段、错误倍率和冲突身份不显示旧套餐，普通槽仍需要凭证', () => {
    for (const data of [
      null,
      {},
      { status: 'ok' },
      { ...pro, status: 'unknown' },
      { ...max, subscription_type: 'pro' },
      { ...max, rate_limit_tier: 'max_100x' },
      { ...max, seat_tier: 'premium' },
      { ...pro, subscription_type: 'other' },
    ]) {
      expect(parseSubscription(data)).toEqual({ status: 'unavailable' })
      expect(terminalTierLabel(vm(data))).toBe('读取失败')
    }
    const old = JSON.parse(JSON.stringify(vm(max)))
    expect(claudeTier(old).key).toBe('none')
    expect(claudeTier({ ...old, has_token: true, plan_hidden: true }).key).toBe(
      'hidden'
    )
    expect(claudeTier({ ...old, has_token: true }).text).toBe('Max 20x')
  })

  it('分布和搜索区分未登录和未识别，不据此改写运行状态', () => {
    const rows = [
      vm(max),
      vm(max),
      vm({ status: 'signed_out' }),
      vm({ status: 'unknown' }),
      vm({ ...max, rate_limit_tier: 'default_claude_max_5x' }),
    ]
    expect(filterVms(rows, '', 'normal')).toHaveLength(4)
    expect(filterVms(rows, '未登录', 'all')).toEqual([rows[2]])
    expect(filterVms(rows, '20x', 'all')).toHaveLength(2)
    expect(filterVms(rows, '5x', 'all')).toEqual([rows[4]])
    const html = renderToStaticMarkup(
      <VmPosture
        vms={rows}
        kind='claude'
        filter='all'
        showGoogle={false}
        onFilter={vi.fn()}
        onPlatform={vi.fn()}
      />
    )
    for (const label of [
      'Max 20x <b>2',
      'Max 5x <b>1',
      '未登录 <b>1',
      '未识别 <b>1',
    ])
      expect(html).toContain(label)
  })

  it('仅官方明确退出时从可用统计移除，运行事实和终端入口保留', () => {
    const signedOut = vm({ status: 'signed_out' })
    const rest = [
      terminalVm(slot),
      vm(pro),
      vm({ status: 'busy' }),
      vm({ status: 'unknown' }),
      vm({ status: 'unavailable' }),
      vm({ status: 'unsupported' }),
    ]
    const rows = [signedOut, ...rest]
    expect(signedOut.status).toBe('running')
    expect(slotAction(signedOut)).toEqual({ kind: 'detail', label: '终端' })
    expect(slotReason(signedOut, Date.now())).toContain('未登录')
    expect(vmListState(signedOut)).toBe('unavailable')
    expect(vmBuckets(rows)).toMatchObject({ available: 6, unavailable: 1 })
    expect(fleetSummary(rows).counts).toMatchObject({
      normal: 6,
      unavailable: 1,
    })
    expect(filterVms(rows, '', 'available')).toEqual(rest)
    expect(filterVms(rows, '', 'unavailable')).toEqual([signedOut])
    expect(filterVms(rows, '', 'focus')).toEqual([signedOut])
  })

  it('额度按启动时间隔离，明确退出时列表和直接路由均不显示旧额度', () => {
    const previous = {
      status: 'ok' as const,
      checked_at_ms: Date.now(),
      stale: false,
      five_hour: { used_percentage: 37, resets_at: null },
      seven_day: null,
      seven_day_sonnet: null,
    }
    client.setQueryData(['panel', 'me'], { role: 'admin' })
    client.setQueryData(terminalListKey, [slot])
    client.setQueryData(quotaKey(slot), previous)
    expect(
      client.getQueryData(quotaKey({ ...slot, since: 2000 }))
    ).toBeUndefined()
    const detail = () =>
      renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <SlotRouteDetail id={slot.id} source='terminal'>
            旧槽
          </SlotRouteDetail>
        </QueryClientProvider>
      )
    client.setQueryData(subscriptionKey(slot), pro)
    expect(detail()).toContain('63%')
    const signedOut = { status: 'signed_out' } as const
    client.setQueryData(subscriptionKey(slot), signedOut)
    const row = terminalVm(slot, undefined, previous, signedOut)
    expect(terminalRow(row)?.quota).toMatchObject({
      status: 'signed_out',
      five_hour: null,
    })
    const html = detail()
    expect(html).toContain('未登录')
    expect(html).not.toMatch(/63%|37%/)
    client.setQueryData(subscriptionKey(slot), signedOut, {
      updatedAt: previous.checked_at_ms - 1,
    })
    const resumed = detail()
    expect(resumed).toContain('63%')
    expect(resumed).not.toContain('未登录')
    client.setQueryData(subscriptionKey(slot), pro, {
      updatedAt: previous.checked_at_ms - 1,
    })
    client.setQueryData(quotaKey(slot), {
      status: 'signed_out',
      stale: false,
      signedOutAt: previous.checked_at_ms,
    })
    const loggedOut = detail()
    expect(loggedOut).toContain('未登录')
    expect(loggedOut).not.toContain('>Pro<')
    expect(read).not.toHaveBeenCalled()
  })

  it('列表与直接路由共用同源 GET，只缓存白名单，不请求额度', async () => {
    read.mockResolvedValueOnce(
      response({ ...max, email: 'never-publish', token: 'never-store' })
    )
    await Promise.all([client.fetchQuery(options), client.fetchQuery(options)])
    expect(read).toHaveBeenCalledTimes(1)
    expect(read).toHaveBeenCalledWith(
      panelUrl(terminalPath(slot.id) + '/subscription'),
      expect.objectContaining({
        method: 'GET',
        mode: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
      })
    )
    expect(client.getQueryData(subscriptionKey(slot))).toEqual(max)
    client.setQueryData(['panel', 'me'], { role: 'admin' })
    client.setQueryData(terminalListKey, [slot])
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <SlotRouteDetail id={slot.id} source='terminal'>
          旧槽
        </SlotRouteDetail>
      </QueryClientProvider>
    )
    expect(html).toContain('Max 20x')
    expect(html).toContain('刷新套餐')
    expect(html).not.toMatch(/旧槽|never-publish|never-store/)
  })

  it('旧节点、断网和繁忙状态不保留成功结果', async () => {
    for (const [code, status] of [
      [404, 'unsupported'],
      [501, 'unsupported'],
      [409, 'busy'],
      [0, 'unavailable'],
    ] as const) {
      client.setQueryData(subscriptionKey(slot), max)
      if (code)
        read.mockResolvedValueOnce(
          Response.json({ message: 'private' }, { status: code })
        )
      else read.mockRejectedValueOnce(new Error('private'))
      expect(await client.fetchQuery({ ...options, staleTime: 0 })).toEqual({
        status,
      })
      expect(client.getQueryData(subscriptionKey(slot))).toEqual({ status })
    }
  })

  it('槽位和启动时间隔离，停机与非原生模式均不读取或展示遗留值', async () => {
    client.setQueryData(subscriptionKey(slot), max)
    for (const other of [
      { ...slot, id: 'slot43' },
      { ...slot, node_id: 'other' },
      { ...slot, since: 2000 },
    ])
      expect(client.getQueryData(subscriptionKey(other))).toBeUndefined()
    for (const change of [
      { state: 'stopped' },
      { state: 'booting' },
      { mode: 'demo' },
      { mode: 'deepseek' },
    ] as const) {
      const other = { ...slot, ...change }
      const disabled = terminalSubscriptionOptions(other)
      expect(disabled.enabled).toBe(false)
      await client.fetchQuery(disabled)
      expect(vm(max, other).verified_subscription).toBeUndefined()
      expect(vm(max, other).plan_hidden).toBe(true)
    }
    expect(read).not.toHaveBeenCalled()
  })

  it('手动终端离开和登录换号取消旧读取，过期结果不能覆盖新账户', async () => {
    let finish!: (r: Response) => void
    read.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve
        })
    )
    const observer = new QueryObserver(client, options)
    const unsubscribe = observer.subscribe(() => {})
    try {
      read.mockResolvedValueOnce(response(pro))
      const guard = terminalQuotaBoundary(client, slot)
      guard.connection(true, true)
      guard.leave()
      expect(read.mock.calls[0][1].signal?.aborted).toBe(true)
      await client.fetchQuery(options)
      finish(response(max))
      await Promise.resolve()
      expect(client.getQueryData(subscriptionKey(slot))).toEqual(pro)
      const login = new TerminalLoginSession(
        terminalPath(slot.id) + '/login',
        () => discardTerminalQuota(client, slot)
      )
      for (const email of ['a@example.invalid', 'b@example.invalid']) {
        read.mockResolvedValueOnce(
          response({ state: 'idle', loggedIn: true, active: false, email })
        )
        if (email.startsWith('b'))
          read.mockResolvedValueOnce(response({ status: 'signed_out' }))
        await login.read()
      }
      await client.fetchQuery(options)
      expect(client.getQueryData(subscriptionKey(slot))).toEqual({
        status: 'signed_out',
      })
      expect(read.mock.calls.map(([url]) => url.split('/').pop())).toEqual([
        'subscription',
        'subscription',
        'login',
        'login',
        'subscription',
      ])
      expect(
        read.mock.calls.every(([, init]) => (init.method ?? 'GET') === 'GET')
      ).toBe(true)
    } finally {
      unsubscribe()
    }
  })
})
