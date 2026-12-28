import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToReadableStream, renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { quotaKey, type TerminalQuota } from '@/features/vm/terminal-quota'
import {
  terminalListKey,
  terminalPath,
  type TerminalSlot,
} from '@/features/vm/terminal-slots'
import { SettingsPage } from './index'
import { healthProbeQueryOptions, routingQueryOptions } from './queries'
import { TerminalQuotaProbe } from './terminal-probe'

const { linux, mount, tokenKey } = await vi.hoisted(
  () => import('../vm/terminal-panel.fixture')
)

const ui = vi.hoisted(() => ({
  tab: 'anthropic-probe',
  buttons: new Map<string, { disabled?: boolean; click: () => void }>(),
}))
vi.mock('@/lib/api', async (original) => ({
  ...(await original<typeof import('@/lib/api')>()),
  api: vi.fn(),
}))
vi.mock('@tanstack/react-router', async (original) => ({
  ...(await original<typeof import('@tanstack/react-router')>()),
  Link: ({ children }: { children: ReactNode }) => <a>{children}</a>,
  useParams: () => ({ tab: ui.tab }),
  useBlocker: () => ({ status: 'idle' }),
}))
vi.mock('@/components/page-header', () => ({
  PageHeader: ({ children }: { children: ReactNode }) => (
    <main>{children}</main>
  ),
}))
vi.mock('@/components/ui/button', async (original) => {
  const actual = await original<typeof import('@/components/ui/button')>()
  return {
    ...actual,
    Button: (props: React.ComponentProps<typeof actual.Button>) => {
      const label = props['aria-label'] ?? props.children
      if (typeof label === 'string' && props.onClick)
        ui.buttons.set(label, {
          disabled: props.disabled,
          click: props.onClick as () => void,
        })
      return <actual.Button {...props} />
    },
  }
})

const kvm: TerminalSlot = {
  id: 'slot5851',
  name: '原生一',
  state: 'ready',
  mode: 'native',
  platform: 'kvm',
  active: 0,
  detail: '',
  model: 'sonnet',
  cli: null,
}
const docker: TerminalSlot = {
  ...kvm,
  id: 'slot5852',
  name: '原生二',
  platform: 'docker',
}
const stopped: TerminalSlot = {
  ...kvm,
  id: 'slot5853',
  name: '已停测试槽',
  state: 'stopped',
}
const demo: TerminalSlot = {
  ...kvm,
  id: 'slot5854',
  name: '演示测试槽',
  mode: 'demo',
}
const sample = (): TerminalQuota => ({
  status: 'ok',
  checked_at_ms: Date.now(),
  stale: false,
  five_hour: { used_percentage: 32, resets_at: null },
  seven_day: { used_percentage: 0, resets_at: null },
  seven_day_sonnet: null,
})
const health = { config: {}, snapshot: null, snapshots: null }
let client: QueryClient
beforeEach(() => {
  vi.stubGlobal('location', {
    hostname: 'localhost',
    origin: 'http://localhost',
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  client.setQueryData(['panel', 'vms'], { items: [{ id: 'traditional' }] })
  client.setQueryData(terminalListKey, [kvm, docker, stopped, demo])
  client.setQueryData(quotaKey(kvm), sample())
  client.setQueryData(healthProbeQueryOptions().queryKey, health)
  client.setQueryData(routingQueryOptions().queryKey, {
    health_probe: { anthropic: { enabled: false } },
  })
})
afterEach(() => {
  vi.unstubAllGlobals()
  client.clear()
  vi.resetAllMocks()
  ui.buttons.clear()
})
function render() {
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <TerminalQuotaProbe />
    </QueryClientProvider>
  )
}
async function settings(tab: string) {
  ui.tab = tab
  ui.buttons.clear()
  const stream = await renderToReadableStream(
    <QueryClientProvider client={client}>
      <SettingsPage />
    </QueryClientProvider>
  )
  await stream.allReady
  return new Response(stream).text()
}
describe('设置里的原生订阅额度探测', () => {
  it('原生额度独立于传统健康探测开关，仅在 Anthropic 的探测页显示', async () => {
    const page = await settings('anthropic-probe')
    for (const text of [
      '原生 Claude Code 订阅额度',
      '健康探测',
      '页面可见时每分钟同步槽内快照，不触发官方查询',
      '点击刷新可立即探测',
      '独立的原版 Claude Code',
      '禁用遥测、错误报告和反馈',
      '日常运行的总开关不变',
      '刷新全部额度',
      '5 小时剩余',
      '7 天剩余',
      '68%',
      '100%',
      '刷新额度 原生一',
      '刷新额度 原生二',
    ])
      expect(page).toContain(text)
    for (const slot of [stopped, demo]) expect(page).not.toContain(slot.name)
    expect(ui.buttons.get('立即探测')?.disabled).toBe(true)
    expect(ui.buttons.get('刷新全部额度')?.disabled).toBe(false)
    expect(await settings('openai-probe')).not.toContain(
      '原生 Claude Code 订阅额度'
    )
    expect(api).not.toHaveBeenCalled()
  })
  it('传统健康探测仍使用独立模型接口', async () => {
    client.setQueryData(routingQueryOptions().queryKey, {
      health_probe: { anthropic: { enabled: true } },
    })
    vi.mocked(api).mockResolvedValue(health)
    await settings('anthropic-probe')
    const button = ui.buttons.get('立即探测')!
    expect(button.disabled).toBe(false)
    button.click()
    await vi.waitFor(() => expect(api).toHaveBeenCalledTimes(1))
    expect(api).toHaveBeenCalledWith(
      '/api/panel/health-probe',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ platform: 'anthropic' }),
      })
    )
  })
  it('传统配置未加载也能看原生缓存，不自动调用探测', async () => {
    client.removeQueries({ queryKey: routingQueryOptions().queryKey })
    expect(await settings('anthropic-probe')).toContain(
      '原生 Claude Code 订阅额度'
    )
    expect(api).not.toHaveBeenCalled()
  })
  it('手动刷新单槽或全部运行中的原生槽，只提交显式刷新请求并共享列表缓存', async () => {
    vi.mocked(api).mockResolvedValue(sample())
    render()
    ui.buttons.get('刷新额度 原生二')!.click()
    await vi.waitFor(() =>
      expect(client.getQueryData(quotaKey(docker))).toMatchObject({
        status: 'ok',
      })
    )
    expect(vi.mocked(api).mock.calls.map(([url]) => url)).toEqual([
      terminalPath(docker.id) + '/quota',
    ])
    render()
    ui.buttons.get('刷新全部额度')!.click()
    await vi.waitFor(() => expect(api).toHaveBeenCalledTimes(3))
    expect(
      vi
        .mocked(api)
        .mock.calls.slice(1)
        .map(([path]) => path)
        .sort()
    ).toEqual([
      terminalPath(kvm.id) + '/quota',
      terminalPath(docker.id) + '/quota',
    ])
    for (const [, options] of vi.mocked(api).mock.calls)
      expect(options).toMatchObject({
        method: 'POST',
        body: JSON.stringify({ refresh: true }),
      })
  })
  it('批量刷新覆盖折叠的槽位，未展开时不主动读取其他额度', async () => {
    const slots = Array.from({ length: 7 }, (_, i) => ({
      ...kvm,
      id: 'slot' + (5900 + i),
      name: '折叠测试' + i,
    }))
    client.setQueryData(terminalListKey, slots)
    const page = render()
    expect(page).toContain('显示更多槽位')
    expect(page).not.toContain(slots[6].name)
    expect(api).not.toHaveBeenCalled()
    vi.mocked(api).mockResolvedValue(sample())
    ui.buttons.get('刷新全部额度')!.click()
    await vi.waitFor(() => expect(api).toHaveBeenCalledTimes(slots.length))
    expect(
      vi
        .mocked(api)
        .mock.calls.map(([path]) => path)
        .sort()
    ).toEqual(slots.map((slot) => terminalPath(slot.id) + '/quota'))
  })
  it.each([
    ['signed_out', '未登录'],
    ['unavailable', '暂不可用，请稍后重试'],
    ['timeout', '探测超时'],
    ['ok', '已过时'],
  ] as const)('状态 %s 不把旧读数展示为有效剩余', (status, label) => {
    client.setQueryData(terminalListKey, [kvm])
    client.setQueryData(quotaKey(kvm), { ...sample(), status, stale: true })
    const html = render()
    expect(html).toContain(label)
    expect(html).not.toContain('%')
    expect(html.match(/<b>—<\/b>/g)).toHaveLength(2)
    expect(api).not.toHaveBeenCalled()
  })
  it('跨过窗口重置点的读数即使缓存未标过期也隐藏', () => {
    client.setQueryData(terminalListKey, [kvm])
    client.setQueryData(quotaKey(kvm), {
      ...sample(),
      five_hour: {
        used_percentage: 32,
        resets_at: Math.floor(Date.now() / 1000) - 1,
      },
    })
    const page = render()
    expect(page).toContain('已过时')
    expect(page).not.toContain('%')
    expect(api).not.toHaveBeenCalled()
  })
  it('只有分模型读数时不虚构总额度', () => {
    client.setQueryData(terminalListKey, [kvm])
    client.setQueryData(quotaKey(kvm), {
      ...sample(),
      five_hour: null,
      seven_day: null,
      seven_day_opus: sample().five_hour,
    })
    const page = render()
    expect(page).toContain('无读数')
    expect(page).not.toContain('%')
    expect(page).not.toContain('已更新')
  })
  it('停机和演示槽没有额度按钮', () => {
    client.setQueryData(terminalListKey, [demo, stopped])
    expect(render()).toContain('暂无运行中的原生槽')
    expect(ui.buttons.has('刷新全部额度')).toBe(false)
  })
  it('远端明文 HTTP 不显示原生额度和缓存', () => {
    vi.stubGlobal('location', new URL(`http://remote.example${mount}/cc`))
    expect(render()).toBe('')
    expect(api).not.toHaveBeenCalled()
  })
  it('远端 HTTPS 仅 Linux 启用原生额度，刷新固定使用面板同源挂载路径', async () => {
    const base = 'https://remote.example' + mount
    vi.stubGlobal('location', new URL(base + '/cc'))
    if (!linux) {
      expect(render()).toBe('')
      expect(api).not.toHaveBeenCalled()
      return
    }
    const storage = new Map([
      ['kin_api_base', 'https://stale.example'],
      [tokenKey, 'fixture-token'],
    ])
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => storage.get(key) ?? null,
    })
    const fetch = vi.fn(async () => Response.json({ ok: true, data: sample() }))
    vi.stubGlobal('fetch', fetch)
    const original =
      await vi.importActual<typeof import('@/lib/api')>('@/lib/api')
    vi.mocked(api).mockImplementationOnce(original.api)
    expect(render()).toContain('刷新额度 原生二')
    expect(fetch).not.toHaveBeenCalled()
    ui.buttons.get('刷新额度 原生二')!.click()
    await vi.waitFor(() =>
      expect(client.getQueryData(quotaKey(docker))).toMatchObject({
        status: 'ok',
      })
    )
    expect(fetch).toHaveBeenCalledExactlyOnceWith(
      base + '/api/panel/terminal-slots/slot5852/quota',
      expect.objectContaining({
        mode: 'same-origin',
        redirect: 'error',
        method: 'POST',
        headers: expect.objectContaining({
          Authorization: 'Bearer fixture-token',
        }),
        body: JSON.stringify({ refresh: true }),
      })
    )
  })
})
