import type { ReactNode } from 'react'
import {
  onlineManager,
  QueryClient,
  QueryClientProvider,
  QueryObserver,
  type QueryKey,
} from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { probeKey, terminalQuotaOptions } from '@/features/vm/terminal-quota'
import {
  clusterUnavailableKey,
  terminalListKey,
  terminalPath,
  type TerminalSlot,
} from '@/features/vm/terminal-slots'
import { terminalSubscriptionOptions } from '@/features/vm/terminal-subscription'
import { terminalSummaryOptions } from '@/features/vm/terminal-summary'
import { FleetActions } from './fleet-actions'
import { refreshFleet } from './fleet-refresh'

const ui = vi.hoisted(() => ({
  refresh: vi.fn<() => void>(),
  success: vi.fn(),
  error: vi.fn(),
}))
vi.mock('@/lib/api', async (original) => ({
  ...(await original<typeof import('@/lib/api')>()),
  api: vi.fn(),
}))
vi.mock('sonner', () => ({ toast: { success: ui.success, error: ui.error } }))
vi.mock('@/components/ui/button', () => ({
  Button: (props: {
    'aria-label'?: string
    children: ReactNode
    onClick: () => void
  }) => {
    if (props['aria-label'] === '刷新')
      ui.refresh.mockImplementation(props.onClick)
    return null
  },
}))

const slot: TerminalSlot = {
  id: 'slot78',
  name: '合成槽',
  mode: 'native',
  platform: 'kvm',
  state: 'ready',
  model: 'sonnet',
  detail: '',
  active: 0,
  since: 28,
  cli: null,
}
const second = { ...slot, id: 'slot79' }
const initial = onlineManager.isOnline()
let client: QueryClient
const release: (() => void)[] = []
beforeEach(() => {
  vi.stubGlobal('location', new URL('http://localhost/'))
  vi.stubGlobal('localStorage', { getItem: () => null })
  onlineManager.setOnline(true)
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnMount: false } },
  })
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  client.setQueryData(terminalListKey, [slot, second])
})
afterEach(() => {
  release.splice(0).forEach((unsubscribe) => unsubscribe())
  client.clear()
  onlineManager.setOnline(initial)
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})
function observe(key: QueryKey, read: () => Promise<unknown>) {
  if (!client.getQueryData(key)) client.setQueryData(key, {})
  release.push(
    new QueryObserver(client, { queryKey: key, queryFn: read }).subscribe(
      () => {}
    )
  )
}
function click() {
  renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <FleetActions isVmPage />
    </QueryClientProvider>
  )
  ui.refresh()
}

it('刷新只重新读取可见槽的额度缓存、套餐和汇总，不刷新隐藏槽或重复额度 POST', async () => {
  const post = vi.fn(async () => ({}))
  observe(probeKey(slot), post)
  for (const [vm, visible] of [
    [slot, true],
    [second, false],
  ] as const) {
    const overview = terminalSummaryOptions(vm, 0, !visible)
    client.setQueryData(overview.queryKey, null)
    release.push(
      new QueryObserver(client, {
        ...terminalQuotaOptions(vm, visible),
        initialData: {
          status: 'empty',
          checked_at_ms: null,
          stale: true,
          five_hour: null,
          seven_day: null,
          seven_day_sonnet: null,
        },
      }).subscribe(() => {}),
      new QueryObserver(client, {
        ...terminalSubscriptionOptions(vm),
        initialData: { status: 'unknown' },
      }).subscribe(() => {}),
      new QueryObserver(client, overview).subscribe(() => {})
    )
  }
  vi.mocked(api).mockImplementation(async (url) => {
    if (url.endsWith('/quota'))
      return {
        status: 'empty',
        checked_at_ms: null,
        stale: true,
        five_hour: null,
        seven_day: null,
        seven_day_sonnet: null,
      }
    if (url.endsWith('/subscription'))
      return { status: 'ok', subscription_type: 'team' }
    return { today: { requests: 1 } }
  })
  await refreshFleet(client)
  const path = terminalPath(slot.id)
  expect(
    vi
      .mocked(api)
      .mock.calls.map(([url]) => url)
      .sort()
  ).toEqual([
    path + '/quota',
    path + '/subscription',
    path + '/v1/overview?limit=0&since_ms=0',
  ])
  expect(
    vi
      .mocked(api)
      .mock.calls.every(([, opt]) => (opt?.method ?? 'GET') === 'GET')
  ).toBe(true)
  expect(post).not.toHaveBeenCalled()
})

it.each(['清单', '读取失败', '远端节点', '套餐', '额度'] as const)(
  '按钮真实失败不显示已刷新，区分%s',
  async (reason) => {
    observe(terminalListKey, async () => {
      if (reason === '清单') return null
      if (reason === '读取失败') throw new Error('private-info')
      if (reason === '远端节点')
        client.setQueryData(clusterUnavailableKey, true)
      return [slot]
    })
    observe(terminalQuotaOptions(slot, true).queryKey, async () => ({
      status: reason === '额度' ? 'unavailable' : 'empty',
    }))
    observe(terminalSubscriptionOptions(slot).queryKey, async () => ({
      status: reason === '套餐' ? 'busy' : 'ok',
    }))
    click()
    await vi.waitFor(() => expect(ui.error).toHaveBeenCalledTimes(1))
    const message = ui.error.mock.calls[0][0] as string
    expect(message).not.toContain('private-info')
    expect(message).toContain(
      reason === '读取失败' ? '失败' : reason === '清单' ? '列表' : reason
    )
    expect(ui.success).not.toHaveBeenCalled()
  }
)

it('离线不补发刷新，普通用户刷新托管清单不会碰管理员缓存', async () => {
  const guest = vi.fn(async () => [slot])
  const managed = vi.fn(async () => ({ items: [] }))
  observe(terminalListKey, guest)
  observe(['panel', 'vms'], managed)
  onlineManager.setOnline(false)
  click()
  await vi.waitFor(() =>
    expect(ui.error).toHaveBeenCalledWith(expect.stringContaining('离线'))
  )
  onlineManager.setOnline(true)
  client.setQueryData(['panel', 'me'], { role: 'user' })
  click()
  await vi.waitFor(() =>
    expect(ui.success).toHaveBeenCalledExactlyOnceWith('已刷新')
  )
  expect(guest).not.toHaveBeenCalled()
  expect(managed).toHaveBeenCalledTimes(1)
})
