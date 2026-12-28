import { act, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { VmProxySnap } from '@/types/panel-vm'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { TerminalProxyBinding } from './terminal-proxy-field'
import {
  terminalListKey,
  terminalPath,
  type TerminalSlot,
} from './terminal-slots'

const { panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)
const ui = vi.hoisted(() => ({
  buttons: new Map<string, { disabled?: boolean; onClick: () => void }>(),
  choices: new Set<string>(),
  pick: vi.fn<(value: string) => void>(),
}))
vi.mock('@/components/ui/button', () => ({
  Button: (props: {
    children: string
    disabled?: boolean
    onClick: () => void
  }) => {
    ui.buttons.set(props.children, props)
    return null
  },
}))
vi.mock('@/components/ui/select', () => ({
  Select: ({
    children,
    onValueChange,
  }: {
    children: ReactNode
    onValueChange: (value: string) => void
  }) => {
    ui.pick.mockImplementation(onValueChange)
    ui.choices.clear()
    return children
  },
  SelectItem: ({ value, disabled }: { value: string; disabled?: boolean }) => {
    if (!disabled) ui.choices.add(value)
    return null
  },
  SelectTrigger: () => null,
  SelectContent: ({ children }: { children: ReactNode }) => children,
  SelectValue: () => null,
}))

const vm: TerminalSlot = {
  id: 'slot4',
  name: '本机测试',
  mode: 'native',
  platform: 'kvm',
  state: 'ready',
  model: 'sonnet',
  cli: null,
  detail: '',
  active: 0,
  since: 100,
  proxy_id: 'px-same',
}
const stopped: TerminalSlot = { ...vm, state: 'stopped' }
const path = terminalPath(vm.id)
const fetchMock = vi.fn<typeof globalThis.fetch>()
const client = new QueryClient()
let root: Root
let statuses: { textContent: string }[]
let summary: unknown
let proxies: VmProxySnap[]

// Mount the real slot write hook and the shared create/pool queries with
// in-memory host nodes. No browser or live panel is needed.
function node(tag: string) {
  const element = Object.assign(new EventTarget(), {
    nodeType: tag === '#text' ? 3 : 1,
    tagName: tag.toUpperCase(),
    nodeName: tag.toUpperCase(),
    ownerDocument: document,
    textContent: '',
    style: { setProperty: () => {} },
    setAttribute: (key: string, value: string) => {
      if (key === 'role' && value === 'status') statuses.push(element)
    },
    removeAttribute: () => {},
    appendChild: () => {},
    removeChild: () => {},
    insertBefore: () => {},
  })
  return element
}
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true)
  vi.stubGlobal(
    'window',
    Object.assign(new EventTarget(), { HTMLIFrameElement: class {} })
  )
  vi.stubGlobal(
    'document',
    Object.assign(new EventTarget(), {
      nodeType: 9,
      visibilityState: 'visible',
      activeElement: null,
      defaultView: window,
      createElement: node,
      createTextNode: () => node('#text'),
      createElementNS: (_ns: string, tag: string) => node(tag),
    })
  )
  vi.stubGlobal('location', new URL('http://localhost:8787/'))
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => (key === tokenKey ? 'fixture-admin' : null),
  })
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  statuses = []
  summary = { binding: 'changed', check: 'passed', url: 'private-value' }
  proxies = [
    {
      id: 'px-same',
      enabled: true,
      status: 'ok',
      kind: 'socks5',
      bind_limit: 1,
      bound_vm_ids: [vm.id],
    },
    { id: 'px-other', enabled: true, status: 'ok' },
  ]
  fetchMock.mockImplementation(async (url, init) => {
    if (url === panelUrl(path + '/egress'))
      return Response.json({ ok: true, data: summary })
    if (url === panelUrl('/api/panel/proxies'))
      return Response.json({ proxies })
    if (url === panelUrl(path + '/proxy')) {
      summary = { binding: 'current', check: 'pending' }
      return Response.json({ ...stopped, ...JSON.parse(String(init?.body)) })
    }
    throw new Error('unexpected request')
  })
  vi.stubGlobal('fetch', fetchMock)
  root = createRoot(node('div') as unknown as HTMLDivElement)
})
afterEach(() => {
  act(() => root.unmount())
  client.clear()
  ui.buttons.clear()
  ui.choices.clear()
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})
async function step(action: () => void) {
  await act(async () => {
    action()
    await new Promise((resolve) => setTimeout(resolve, 5))
  })
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 5))
  })
}
function render(slot: TerminalSlot) {
  return step(() =>
    root.render(
      <QueryClientProvider client={client}>
        <TerminalProxyBinding vm={slot} />
      </QueryClientProvider>
    )
  )
}
function click(label: string) {
  const button = ui.buttons.get(label)
  expect(button).toBeDefined()
  expect(button?.disabled).toBeFalsy()
  return step(() => button?.onClick())
}
const posts = () =>
  fetchMock.mock.calls.filter(([, opts]) => opts?.method === 'POST')
const text = () => statuses[statuses.length - 1]?.textContent

it('运行时只读已展开槽的管理员摘要，原绑定通过也要提示代理池已更新', async () => {
  await render(vm)
  expect(fetchMock.mock.calls).toEqual([
    [
      panelUrl(path + '/egress'),
      expect.objectContaining({
        method: 'GET',
        mode: 'same-origin',
        redirect: 'error',
        cache: 'no-store',
      }),
    ],
  ])
  expect(fetchMock.mock.calls[0][1]?.body).toBeUndefined()
  expect(text()).toBe('代理池已更新，停止槽位后同步出口')
  expect(JSON.stringify(client.getQueriesData({}))).not.toContain(
    'private-value'
  )
  expect(ui.buttons.size).toBe(0)
  summary = { binding: 'current', check: 'blocked' }
  await render({ ...vm, since: 101 })
  expect(text()).toContain('未通过')
  expect(fetchMock).toHaveBeenCalledTimes(2)
})
it.each([
  ['current', 'passed', '出口检查通过'],
  ['current', 'pending', '等待出口检查'],
  ['local', 'pending', '节点本机出口'],
  ['unbound', 'pending', '未绑定代理'],
  ['unavailable', 'passed', '绑定配置不可用'],
  ['future', 'passed', '出口状态未知'],
  ['current', 'future', '出口状态未知'],
])('出口摘要 %s / %s 只展示可信状态', async (binding, check, label) => {
  summary = { binding, check }
  await render(vm)
  expect(text()).toContain(label)
  expect(fetchMock).toHaveBeenCalledTimes(1)
})
it('旧端点 404 没有误报成功，也不请求代理池', async () => {
  fetchMock.mockResolvedValueOnce(
    Response.json({ error: { message: 'private' } }, { status: 404 })
  )
  await render(vm)
  expect(text()).toBe('出口状态未知')
  expect(fetchMock).toHaveBeenCalledTimes(1)
})
it('非管理员和不可信来源均不发请求，不允许换绑', async () => {
  client.setQueryData(['panel', 'me'], { role: 'user' })
  await render(vm)
  await render(stopped)
  vi.stubGlobal('location', new URL('http://outside.example/'))
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  await render(stopped)
  expect(fetchMock).not.toHaveBeenCalled()
  expect(ui.buttons.size).toBe(0)
})
it('满容量仍可以原 ID 同步，先取消换绑不提交，成功后重新取摘要', async () => {
  await render(stopped)
  expect(text()).toBe('代理池已更新，请同步出口')
  expect(ui.choices.has('px-same')).toBe(true)
  await step(() => ui.pick('px-other'))
  await click('取消')
  expect(posts()).toHaveLength(0)
  await click('同步出口')
  expect(posts()).toEqual([
    [
      panelUrl(path + '/proxy'),
      expect.objectContaining({
        mode: 'same-origin',
        redirect: 'error',
        body: JSON.stringify({ proxy_id: 'px-same' }),
      }),
    ],
  ])
  expect(text()).toBe('绑定与代理池一致')
  expect(
    fetchMock.mock.calls.filter(([url]) => url === panelUrl(path + '/egress'))
  ).toHaveLength(2)
  expect(
    fetchMock.mock.calls.filter(
      ([url]) => url === panelUrl('/api/panel/proxies')
    )
  ).toHaveLength(1)
})
it.each([
  ['px-other', '换绑', 'px-other'],
  [':unbound', '解绑', null],
] as const)('明确选择 %s 才执行%s', async (choice, label, id) => {
  await render(stopped)
  await step(() => ui.pick(choice))
  expect(posts()).toHaveLength(0)
  await click(label)
  expect(posts()).toHaveLength(1)
  expect(posts()[0][1]?.body).toBe(JSON.stringify({ proxy_id: id }))
})
it.each([
  { id: 'px-local' },
  { id: 'px-local-node-1' },
  { id: 'px-same', kind: 'local' },
  { id: 'px-same', enabled: false },
  { id: 'px-same', status: 'dead' },
  { id: 'socks5://fixture:private@example.invalid:1080' },
])('本机、失效或不安全的代理不能原 ID 同步（第 %# 项）', async (proxy) => {
  proxies = [proxy]
  await render({ ...stopped, proxy_id: proxy.id })
  expect(ui.buttons.has('同步出口')).toBe(false)
  expect(posts()).toHaveLength(0)
  expect(
    JSON.stringify(
      client
        .getQueryCache()
        .findAll()
        .map((q) => q.queryKey)
    )
  ).not.toContain('private')
})
it('提交前发现槽已启动，拒绝旧页面操作，绝不自动解绑', async () => {
  await render(stopped)
  client.setQueryData(terminalListKey, [vm])
  await click('同步出口')
  expect(posts()).toHaveLength(0)
})
it('同一 ID 同步失败时保留原绑定，不自动重试或退回宿主出口', async () => {
  client.setQueryData(terminalListKey, [stopped])
  await render(stopped)
  fetchMock.mockResolvedValueOnce(Response.json({ ok: false }, { status: 409 }))
  await click('同步出口')
  expect(posts()).toHaveLength(1)
  expect(posts()[0][1]?.body).toBe(
    JSON.stringify({ proxy_id: stopped.proxy_id })
  )
  expect(client.getQueryData(terminalListKey)).toEqual([stopped])
  expect(text()).toBe('代理池已更新，请同步出口')
})
