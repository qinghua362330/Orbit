import { act, useLayoutEffect, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import {
  environmentManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from '@tanstack/react-query'
import type { Vm } from '@/types/panel-vm'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import type { TerminalCommand } from './terminal-commands'
import { quotaLife, type TerminalQuota } from './terminal-quota'
import { TerminalQuotaCard } from './terminal-quota-card'
import { useTerminalInventory } from './terminal-slot-list'
import {
  terminalListKey,
  terminalPath,
  useTerminalSlots,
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
    requests = 0
    await tick(15_100)
    expect(current.health_24h).toBeUndefined()
    expect(current.today_requests).toBeUndefined()
    expect(terminalTierLabel(current)).toBe('Max')
    expect(terminalRow(current)?.quota?.five_hour?.used_percentage).toBe(15)
    requests = 9
    await tick(15_100)
    expect(current.health_24h?.[0]).toEqual([9, 0])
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

describe('原生额度必须由用户明确触发', () => {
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
