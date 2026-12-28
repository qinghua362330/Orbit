import {
  act,
  Children,
  isValidElement,
  useLayoutEffect,
  type ReactNode,
} from 'react'
import { createRoot, type Root } from 'react-dom/client'
import {
  environmentManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from '@tanstack/react-query'
import type { Vm } from '@/types/panel-vm'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, ApiError } from '@/lib/api'
import type { TerminalCommand } from './terminal-commands'
import { TerminalDispatch } from './terminal-dispatch'
import { TerminalProxyDialog } from './terminal-proxy-dialog'
import {
  discardTerminalQuota,
  probeTerminalQuota,
  quotaKey,
  quotaLife,
  terminalQuotaOptions,
  type TerminalQuota,
} from './terminal-quota'
import { TerminalQuotaCard } from './terminal-quota-card'
import { useTerminalInventory } from './terminal-slot-list'
import { TerminalSlotUsage } from './terminal-slot-usage'
import {
  terminalListKey,
  terminalPath,
  useTerminalSlots,
  useTerminalWrite,
  type TerminalSlot,
} from './terminal-slots'
import { refreshTerminalSubscription } from './terminal-subscription'
import {
  terminalRow,
  terminalSelectionId,
  terminalTierLabel,
} from './terminal-vm'

// Keep React's real mount/effect lifecycle and TanStack's real subscriptions.
// Capture only the controls, with an in-memory DOM and no network or browser.
const ui = vi.hoisted(() => ({
  click: vi.fn<() => void>(),
  toggle: vi.fn<(checked: boolean) => void>(),
  checked: false,
  confirm: vi.fn<() => void>(),
  confirmOpen: false,
  confirmDisabled: false,
}))
vi.mock('@/components/confirm-dialog', () => ({
  ConfirmDialog: ({
    open,
    disabled,
    handleConfirm,
  }: {
    open: boolean
    disabled?: boolean
    handleConfirm?: () => void
  }) => {
    ui.confirmOpen = open
    ui.confirmDisabled = !!disabled
    ui.confirm.mockImplementation(handleConfirm ?? (() => {}))
    return null
  },
}))
vi.mock('@/lib/api', async (original) => ({
  ...(await original<typeof import('@/lib/api')>()),
  api: vi.fn(),
}))
vi.mock('@/components/ui/button', async (original) => {
  const actual = await original<typeof import('@/components/ui/button')>()
  return {
    ...actual,
    Button: (props: React.ComponentProps<typeof actual.Button>) => {
      if (props['aria-label']?.startsWith('探测用量 ') && !props.disabled)
        ui.click.mockImplementation(props.onClick as () => void)
      return null
    },
  }
})
vi.mock('@/components/ui/switch', () => ({
  Switch: ({
    checked,
    onCheckedChange,
  }: {
    checked: boolean
    onCheckedChange: (value: boolean) => void
  }) => {
    ui.checked = checked
    ui.toggle.mockImplementation(onCheckedChange)
    return null
  },
}))

const slot: TerminalSlot = {
  id: 'slot5010',
  name: '本地测试',
  state: 'ready',
  mode: 'native',
  platform: 'kvm',
  model: 'sonnet',
  cli: null,
  active: 0,
  detail: '',
}
const path = terminalPath(slot.id) + '/quota'
const empty: TerminalQuota = {
  status: 'empty',
  checked_at_ms: null,
  stale: true,
  five_hour: null,
  seven_day: null,
  seven_day_sonnet: null,
}
const posts = () =>
  vi.mocked(api).mock.calls.filter(([, opts]) => opts?.method === 'POST')
const explicit = [
  path,
  expect.objectContaining({
    method: 'POST',
    body: JSON.stringify({ refresh: true }),
  }),
]

function node(tag: string) {
  return Object.assign(new EventTarget(), {
    nodeType: tag === '#text' ? 3 : 1,
    tagName: tag.toUpperCase(),
    nodeName: tag.toUpperCase(),
    ownerDocument: document,
    style: { setProperty: () => {} },
    setAttribute: () => {},
    removeAttribute: () => {},
    appendChild: () => {},
    removeChild: () => {},
    insertBefore: () => {},
  })
}
let root: Root
let client: QueryClient
const server = environmentManager.isServer()
const online = onlineManager.isOnline()
beforeEach(() => {
  vi.useFakeTimers()
  environmentManager.setIsServer(() => false)
  onlineManager.setOnline(true)
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.stubGlobal(
    'window',
    Object.assign(new EventTarget(), {
      HTMLIFrameElement: class {},
      setInterval,
      clearInterval,
    })
  )
  vi.stubGlobal(
    'document',
    Object.assign(new EventTarget(), {
      nodeType: 9,
      visibilityState: 'visible',
      activeElement: null,
      defaultView: window,
      createElement: node,
      createElementNS: (_ns: string, tag: string) => node(tag),
      createTextNode: () => node('#text'),
    })
  )
  vi.stubGlobal('location', new URL('http://localhost/'))
  vi.stubGlobal('localStorage', { getItem: () => null })
  vi.mocked(api).mockResolvedValue(empty)
  client = new QueryClient()
  root = createRoot(node('div') as unknown as HTMLDivElement)
})
afterEach(() => {
  act(() => root.unmount())
  client.clear()
  environmentManager.setIsServer(() => server)
  onlineManager.setOnline(online)
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})
async function tick(ms = 0, action?: () => void) {
  await act(async () => {
    action?.()
    await vi.advanceTimersByTimeAsync(ms)
  })
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1)
  })
}
function render(child: ReactNode) {
  return tick(0, () =>
    root.render(
      <QueryClientProvider client={client}>{child}</QueryClientProvider>
    )
  )
}
it('离线点击不排队，2xx 空回执不污染列表，只有已确认的新槽才进入后续步骤', async () => {
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  client.setQueryData(terminalListKey, [])
  const next = vi.fn()
  const submit = vi.fn<() => Promise<TerminalSlot>>()
  let send!: () => void
  function Create() {
    const write = useTerminalWrite(submit, next, {
      action: 'create',
      slot,
      existing: [],
    })
    useLayoutEffect(() => {
      send = write.mutate
    }, [write.mutate])
    return null
  }
  await render(<Create />)
  await tick(0, () => onlineManager.setOnline(false))
  await tick(0, send)
  await tick(0, () => onlineManager.setOnline(true))
  expect(submit).not.toHaveBeenCalled()
  submit.mockResolvedValueOnce({} as TerminalSlot)
  await tick(0, send)
  expect(next).not.toHaveBeenCalled()
  expect(client.getQueryData(terminalListKey)).toEqual([])
  submit.mockResolvedValueOnce(slot)
  await tick(0, send)
  expect(next).toHaveBeenCalledExactlyOnceWith(slot)
  expect(client.getQueryData(terminalListKey)).toEqual([slot])
  client.setQueryData(['panel', 'me'], { role: 'user' })
  await tick(0, send)
  expect(submit).toHaveBeenCalledTimes(2)
})
it('接单切换必须确认，失效版本和离线不发请求，连点也只写一次', async () => {
  const current = { enabled: true, revision: 40 }
  client.setQueryData(terminalListKey, [{ ...slot, dispatch: current }])
  await render(<TerminalDispatch slot={slot} current={current} />)
  await tick(0, () => ui.toggle(false))
  expect(ui.confirmOpen).toBe(true)
  expect(posts()).toHaveLength(0)
  await render(
    <TerminalDispatch slot={slot} current={{ ...current, revision: 41 }} />
  )
  expect(ui.confirmDisabled).toBe(true)
  await tick(0, ui.confirm)
  expect(posts()).toHaveLength(0)
  await render(<TerminalDispatch key='fresh' slot={slot} current={current} />)
  await tick(0, () => ui.toggle(false))
  await tick(0, () => onlineManager.setOnline(false))
  await tick(0, ui.confirm)
  await tick(0, () => onlineManager.setOnline(true))
  expect(posts()).toHaveLength(0)
  let finish!: (value: unknown) => void
  vi.mocked(api).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        finish = resolve
      })
  )
  await tick(0, () => {
    ui.confirm()
    ui.confirm()
  })
  expect(ui.confirmDisabled).toBe(true)
  expect(posts()).toEqual([
    [
      terminalPath(slot.id) + '/dispatch',
      expect.objectContaining({
        body: JSON.stringify({ enabled: false, revision: 40 }),
      }),
    ],
  ])
  await tick(0, () => finish({ enabled: false, revision: 41 }))
  expect(ui.confirmOpen).toBe(false)
  expect(client.getQueryData(terminalListKey)).toEqual([
    { ...slot, dispatch: { enabled: false, revision: 41 } },
  ])
  expect(posts()).toHaveLength(1)
})

it('槽列表后台刷新失败时保留旧行并报错，重新获取成功后解除告警', async () => {
  let view: ReturnType<typeof useTerminalSlots>
  function Inventory() {
    view = useTerminalSlots()
    return null
  }
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  client.setQueryData(terminalListKey, [slot])
  await render(<Inventory />)
  expect(view!.failed).toBe(false)
  const refresh = () =>
    tick(0, () => {
      void client.invalidateQueries({ queryKey: terminalListKey, exact: true })
    })
  vi.mocked(api).mockRejectedValueOnce(new Error('offline'))
  await refresh()
  expect(view!.slots).toEqual([slot])
  expect(view!.failed).toBe(true)
  vi.mocked(api).mockResolvedValueOnce([])
  await refresh()
  expect(view!.slots).toEqual([])
  expect(view!.failed).toBe(false)
})

describe('列表中的套餐查询不触发额度探测', () => {
  it('隐藏页按列表缓存区分接单和暂停，切页不主动刷新隐藏槽的用量或探测额度', async () => {
    let snapshot!: Vm[]
    const sample = Array.from({ length: 40 }, (_, i) => ({
      ...slot,
      id: 'slot' + (i + 10),
      dispatch: { enabled: i % 2 === 0, revision: i + 1 },
    }))
    function Grid() {
      const { slots, watch } = useTerminalInventory([], sample)
      useLayoutEffect(() => {
        snapshot = slots
        watch([terminalSelectionId(sample[0].id)])
      }, [slots, watch])
      return null
    }
    vi.mocked(api).mockImplementation(async (url) => {
      if (url.endsWith('/subscription'))
        return { status: 'ok', subscription_type: 'team' }
      if (url.endsWith('/quota')) return empty
      return { today: { requests: 0 } }
    })
    await render(<Grid />)
    await tick(15_100)
    expect(snapshot.filter((vm) => vm.schedulable === false)).toHaveLength(20)
    expect(
      snapshot.filter((vm) => vm.availability_state === 'unavailable')
    ).toHaveLength(20)
    const active = vi
      .mocked(api)
      .mock.calls.filter(([url]) => !url.endsWith('/subscription'))
    expect(active.length).toBeGreaterThan(0)
    expect(
      active.every(([url]) => url.startsWith(terminalPath(sample[0].id) + '/'))
    ).toBe(true)
    expect(posts()).toHaveLength(0)
  })
  const plan = terminalPath(slot.id) + '/subscription'
  const reads = () =>
    vi.mocked(api).mock.calls.filter(([path]) => path === plan)
  const labels: string[] = []
  function Inventory() {
    const { slots } = useTerminalInventory([], [slot])
    useLayoutEffect(() => {
      labels.push(terminalTierLabel(slots[0]))
    }, [slots])
    return null
  }

  it('显式探测确认退出，列表立即去掉套餐和可用标记，共享一次复核，忙时不重试', async () => {
    let current!: Vm
    function List() {
      const { slots } = useTerminalInventory([], [slot])
      useLayoutEffect(() => {
        current = slots[0]
      }, [slots])
      return null
    }
    vi.mocked(api).mockImplementation(async (url) => {
      if (url === plan)
        return reads().length === 1
          ? { status: 'ok', subscription_type: 'max' }
          : { status: 'busy' }
      return { ...empty, stale: false, status: 'signed_out' }
    })
    await render(
      <>
        <List />
        <Inventory />
      </>
    )
    expect(terminalTierLabel(current)).toBe('Max')
    await tick(10, () => void probeTerminalQuota(client, slot))
    expect(terminalTierLabel(current)).toBe('未登录')
    expect(current.verified_subscription).toBeUndefined()
    expect(current.availability_state).toBe('unavailable')
    expect(current.status).toBe('running')
    await tick(31_000)
    expect(reads()).toHaveLength(2)
    expect(reads()[1][1]?.method).toBe('GET')
    expect(posts()).toEqual([explicit])
    expect(vi.mocked(api)).toHaveBeenCalledTimes(3)
  })

  it('只有晚于退出结论的有效额度才解除遮挡，旧缓存、未来或过期快照不触发复核', async () => {
    const start = Date.now()
    let snapshot = {
      ...empty,
      status: 'ok' as const,
      stale: false,
      checked_at_ms: start - 1,
      five_hour: { used_percentage: 18, resets_at: null },
    }
    vi.mocked(api).mockImplementation(async (url) => {
      if (url === plan)
        return reads().length === 1
          ? { status: 'signed_out' }
          : { status: 'ok', subscription_type: 'team', seat_tier: 'premium' }
      return snapshot
    })
    labels.length = 0
    await render(<Inventory />)
    const sample = () =>
      tick(5, () => {
        void client.fetchQuery({
          ...terminalQuotaOptions(slot, true),
          staleTime: 0,
        })
      })
    await sample()
    snapshot = { ...snapshot, checked_at_ms: Date.now(), stale: true }
    await sample()
    snapshot = { ...snapshot, checked_at_ms: Date.now() + 60_000, stale: false }
    await sample()
    expect(reads()).toHaveLength(1)
    expect(labels[labels.length - 1]).toBe('未登录')
    snapshot = { ...snapshot, checked_at_ms: Date.now() }
    await sample()
    expect(reads()).toHaveLength(2)
    expect(labels[labels.length - 1]).toBe('Team Premium')
    expect(posts()).toHaveLength(0)
    expect(vi.mocked(api)).toHaveBeenCalledTimes(6)
  })

  it('较新的套餐复核优先，相同退出快照不会在每次 GET 后重新覆盖它', async () => {
    labels.length = 0
    let confirm!: (data: unknown) => void
    vi.mocked(api).mockImplementation(async (url) => {
      if (url === plan)
        return reads().length === 1
          ? { status: 'ok', subscription_type: 'pro' }
          : new Promise((resolve) => {
              confirm = resolve
            })
      return { ...empty, status: 'signed_out', stale: false }
    })
    await render(<Inventory />)
    const sample = () =>
      tick(5, () => {
        void client.fetchQuery({
          ...terminalQuotaOptions(slot, true),
          staleTime: 0,
        })
      })
    await sample()
    expect(labels[labels.length - 1]).toBe('未登录')
    await tick(5, () => confirm({ status: 'ok', subscription_type: 'max' }))
    expect(labels[labels.length - 1]).toBe('Max')
    await sample()
    await sample()
    expect(labels[labels.length - 1]).toBe('Max')
    expect(reads()).toHaveLength(2)
    expect(posts()).toHaveLength(0)
  })

  it('健康统计刷新失败时隐藏旧柱状图，保留套餐和额度，恢复后显示新读数', async () => {
    let current!: Vm
    let requests = 7
    function List() {
      const { slots, watch } = useTerminalInventory([], [slot])
      useLayoutEffect(() => {
        watch([terminalSelectionId(slot.id)])
        current = slots[0]
      }, [slots, watch])
      return null
    }
    vi.mocked(api).mockImplementation(async (url) => {
      if (url === plan) return { status: 'ok', subscription_type: 'max' }
      if (url === path)
        return {
          ...empty,
          status: 'ok',
          stale: false,
          checked_at_ms: Date.now(),
          five_hour: { used_percentage: 15, resets_at: null },
        }
      if (!requests) throw new Error('overview failed')
      return {
        today: { requests },
        health_24h: Array.from({ length: 48 }, () => [requests, 0]),
      }
    })
    await render(<List />)
    await tick(5)
    expect(current.health_24h?.[0]).toEqual([7, 0])
    expect(terminalRow(current)?.usageState).toBeUndefined()
    requests = 0
    await tick(15_100)
    expect(current.health_24h).toBeUndefined()
    expect(terminalRow(current)?.usageState).toBe('unavailable')
    expect(current.today_requests).toBeUndefined()
    expect(terminalTierLabel(current)).toBe('Max')
    expect(terminalRow(current)?.quota?.five_hour?.used_percentage).toBe(15)
    requests = 9
    await tick(15_100)
    expect(current.health_24h?.[0]).toEqual([9, 0])
    expect(terminalRow(current)?.usageState).toBeUndefined()
    expect(current.today_requests).toBe(9)
    expect(posts()).toHaveLength(0)
  })

  it('首次读取有独立状态，只在前台每五分钟兜底，支持手动重读', async () => {
    labels.length = 0
    vi.mocked(api).mockResolvedValue({ status: 'ok', subscription_type: 'pro' })
    await render(<Inventory />)
    expect(labels[0]).toBe('读取中…')
    expect(labels).not.toContain('未识别')
    expect(labels).toContain('Pro')
    await tick(299_900)
    expect(reads()).toHaveLength(1)
    await tick(200)
    expect(reads()).toHaveLength(2)
    Object.assign(document, { visibilityState: 'hidden' })
    await tick(300_100)
    expect(reads()).toHaveLength(2)
    Object.assign(document, { visibilityState: 'visible' })
    vi.mocked(api).mockResolvedValue({ status: 'signed_out' })
    await tick(0, () => refreshTerminalSubscription(client, slot))
    expect(reads()).toHaveLength(3)
    expect(labels).toContain('未登录')
    expect(posts()).toHaveLength(0)
  })
  it.each([
    ['busy', 3],
    ['unsupported', 1],
    ['unavailable', 1],
  ] as const)(
    '%s 最多发出 %i 次读取，页面空闲不持续重试',
    async (status, count) => {
      vi.mocked(api).mockResolvedValue({ status })
      await render(<Inventory />)
      await tick(9_900)
      expect(reads()).toHaveLength(1)
      await tick(600_000)
      expect(reads()).toHaveLength(count)
      expect(posts()).toHaveLength(0)
    }
  )
})

describe('前台同步原生槽额度快照', () => {
  const reads = () => vi.mocked(api).mock.calls.filter(([url]) => url === path)
  const snapshot = (used_percentage: number): TerminalQuota => ({
    ...empty,
    status: 'ok',
    stale: false,
    checked_at_ms: Date.now(),
    five_hour: { used_percentage, resets_at: null },
  })
  const current = () => client.getQueryData<TerminalQuota>(quotaKey(slot))

  it('共享一次读取，前台每分钟更新，隐藏、离线和离开用量页均停止', async () => {
    vi.mocked(api)
      .mockResolvedValueOnce(snapshot(15))
      .mockResolvedValue(snapshot(45))
    await render(
      <>
        <TerminalQuotaCard slot={slot} />
        <TerminalQuotaCard slot={slot} compact />
      </>
    )
    expect(reads()).toHaveLength(1)
    expect(current()?.five_hour?.used_percentage).toBe(15)
    await tick(59_900)
    expect(reads()).toHaveLength(1)
    await tick(200)
    expect(reads()).toHaveLength(2)
    expect(current()?.five_hour?.used_percentage).toBe(45)
    Object.assign(document, { visibilityState: 'hidden' })
    await tick(125_000)
    expect(reads()).toHaveLength(2)
    await tick(0, () => onlineManager.setOnline(false))
    Object.assign(document, { visibilityState: 'visible' })
    await tick(125_000)
    expect(reads()).toHaveLength(2)
    await tick(0, () => onlineManager.setOnline(true))
    expect(reads()).toHaveLength(3)
    await render(<TerminalQuotaCard slot={slot} active={false} />)
    await tick(125_000)
    expect(reads()).toHaveLength(3)
    expect(posts()).toHaveLength(0)
  })
  it.each([401, 403, 404, 405, 501])(
    '拒绝访问或旧节点 %i 不定时重试',
    async (code) => {
      vi.mocked(api).mockRejectedValue(new ApiError('denied', code))
      await render(<TerminalQuotaCard slot={slot} />)
      await tick(181_000)
      expect(reads()).toHaveLength(1)
      expect(posts()).toHaveLength(0)
    }
  )
  it('手动探测优先，中断正在同步的旧快照，迟到的回执不能覆盖新额度', async () => {
    let complete!: (data: TerminalQuota) => void
    vi.mocked(api)
      .mockResolvedValueOnce(snapshot(15))
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            complete = resolve
          })
      )
      .mockResolvedValueOnce(snapshot(70))
    await render(<TerminalQuotaCard slot={slot} />)
    await tick(60_100)
    expect(reads()).toHaveLength(2)
    const pending = reads()[1][1]?.signal
    expect(pending?.aborted).toBe(false)
    await tick(0, ui.click)
    expect(posts()).toEqual([explicit])
    expect(pending?.aborted).toBe(true)
    expect(current()?.five_hour?.used_percentage).toBe(70)
    await tick(0, () => complete(snapshot(25)))
    expect(current()?.five_hour?.used_percentage).toBe(70)
  })
  it('换号立刻清空，再从槽读取，不用面板时间推断身份，旧 busy 读数不会回填', async () => {
    vi.mocked(api)
      .mockResolvedValueOnce(snapshot(15))
      .mockResolvedValueOnce({ ...snapshot(15), status: 'busy', stale: true })
      .mockResolvedValue({
        ...snapshot(75),
        checked_at_ms: Date.now() - 30_000,
      })
    await render(<TerminalQuotaCard slot={slot} />)
    expect(current()?.five_hour?.used_percentage).toBe(15)
    await tick(0, () => {
      discardTerminalQuota(client, slot)
      expect(current()?.five_hour).toBeNull()
    })
    expect(reads()).toHaveLength(2)
    expect(current()).toMatchObject({ status: 'busy', five_hour: null })
    await tick(60_100)
    expect(current()?.five_hour?.used_percentage).toBe(75)
    expect(current()?.needsIdentityCheck).toBeUndefined()
    expect(posts()).toHaveLength(0)
  })
  it('列表只在可见槽的成功计数增加时提前同步，错误、取消、离开列表不触发', async () => {
    let today = { requests: 5, errors: 1, cancelled: 1 }
    let current!: Vm
    function Inventory({ visible }: { visible: boolean }) {
      const { slots, watch } = useTerminalInventory([], [slot])
      useLayoutEffect(() => {
        watch(visible ? [terminalSelectionId(slot.id)] : [])
        current = slots[0]
      }, [slots, watch, visible])
      return null
    }
    vi.mocked(api).mockImplementation(async (url) => {
      if (url === path) return snapshot(today.requests)
      if (url.endsWith('/subscription'))
        return { status: 'ok', subscription_type: 'pro' }
      return { today }
    })
    await render(<Inventory visible />)
    await tick(5)
    expect(reads()).toHaveLength(1)
    today = { requests: 7, errors: 2, cancelled: 2 }
    await tick(15_100)
    expect(reads()).toHaveLength(1)
    today = { ...today, requests: 8 }
    await tick(15_100)
    expect(reads()).toHaveLength(2)
    expect(terminalRow(current)?.quota?.five_hour?.used_percentage).toBe(8)
    await render(<Inventory visible={false} />)
    today = { ...today, requests: 9 }
    await tick(135_000)
    expect(reads()).toHaveLength(2)
    expect(posts()).toHaveLength(0)
  })
  it('详情 5 秒轮询不会每次读取额度，冷却期内的最后一条成功仍会同步', async () => {
    let requests = 2
    vi.mocked(api).mockImplementation(async (url) => {
      if (url === path) return snapshot(requests)
      return {
        today: { requests, errors: 0, cancelled: 0 },
        totals: { requests },
        recent: [],
      }
    })
    await render(
      <>
        <TerminalQuotaCard slot={slot} />
        <TerminalSlotUsage vm={slot} />
      </>
    )
    expect(reads()).toHaveLength(1)
    requests++
    await tick(5_100)
    expect(reads()).toHaveLength(2)
    requests++
    await tick(5_100)
    requests++
    await tick(5_100)
    expect(reads()).toHaveLength(2)
    await tick(5_100)
    expect(reads()).toHaveLength(3)
    expect(current()?.five_hour?.used_percentage).toBe(5)
    await tick(35_100)
    expect(reads()).toHaveLength(3)
    expect(posts()).toHaveLength(0)
  })
})

describe('原生额度的主动探测必须由用户明确触发', () => {
  it.each(['empty', 'ok', 'unavailable'] as const)(
    '缓存 %s 时，打开、重载、切页与过期只读缓存，不自动发起探测',
    async (status) => {
      vi.mocked(api).mockResolvedValue(
        status === 'ok'
          ? {
              ...empty,
              status,
              checked_at_ms: Date.now() - quotaLife,
              stale: false,
              five_hour: { used_percentage: 15, resets_at: null },
            }
          : { ...empty, status }
      )
      await render(<TerminalQuotaCard slot={slot} />)
      await tick(quotaLife + 1)
      await render(<TerminalQuotaCard slot={slot} active={false} />)
      await render(<TerminalQuotaCard slot={slot} />)
      await render(null)
      await render(<TerminalQuotaCard slot={slot} compact />)
      await render(<TerminalQuotaCard key='reload' slot={slot} />)
      expect(api).toHaveBeenCalled()
      for (const [url, opts] of vi.mocked(api).mock.calls) {
        expect(url).toBe(path)
        expect(opts?.method ?? 'GET').toBe('GET')
      }
      expect(ui.checked).toBe(false)
      await tick(0, ui.click)
      expect(posts()).toEqual([explicit])
    }
  )
  it('显式开启定时后只在前台、在线的当前用量页触发，离开后关闭', async () => {
    await render(<TerminalQuotaCard slot={slot} />)
    await tick(0, () => ui.toggle(true))
    expect(ui.checked).toBe(true)
    expect(posts()).toHaveLength(0)
    await tick(quotaLife)
    expect(posts()).toEqual([explicit])
    Object.assign(document, { visibilityState: 'hidden' })
    await tick(quotaLife)
    Object.assign(document, { visibilityState: 'visible' })
    await tick(0, () => onlineManager.setOnline(false))
    await tick(quotaLife)
    await tick(0, ui.click)
    await tick(0, () => onlineManager.setOnline(true))
    expect(posts()).toHaveLength(1)
    await tick(quotaLife)
    expect(posts()).toEqual([explicit, explicit])
    await render(<TerminalQuotaCard slot={slot} active={false} />)
    await tick(quotaLife)
    await render(<TerminalQuotaCard slot={slot} />)
    expect(ui.checked).toBe(false)
    await tick(quotaLife)
    expect(posts()).toHaveLength(2)
  })
  it('代理菜单只打开代理配置，不加载用量抽屉或发送测试请求', async () => {
    let command!: TerminalCommand
    let dialogs: ReactNode
    function Menu() {
      const { act: run, dialogs: content } = useTerminalInventory([], [slot])
      useLayoutEffect(() => {
        command = run
        dialogs = content.props.children
      }, [run, content])
      return null
    }
    await render(<Menu />)
    await tick(0, () => command('proxy', [slot]))
    const open = Children.toArray(dialogs)
    expect(open).toHaveLength(1)
    expect(isValidElement(open[0]) && open[0].type).toBe(TerminalProxyDialog)
    expect(posts()).toHaveLength(0)
  })
  it('列表的查看统计和代理菜单不探测，探测用量直接提交一次', async () => {
    let command!: TerminalCommand
    function Menu() {
      const { act: run } = useTerminalInventory([], [slot])
      useLayoutEffect(() => {
        command = run
      }, [run])
      return null
    }
    await render(<Menu />)
    await tick(0, () => command('usage', [slot]))
    await tick(0, () => command('proxy', [slot]))
    expect(posts()).toHaveLength(0)
    await tick(0, () => command('quota', [slot]))
    expect(posts()).toEqual([explicit])
  })
})
