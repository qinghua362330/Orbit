import { act, type ReactNode } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import {
  environmentManager,
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { sessionEpoch } from '@/lib/session'
import { terminalListKey } from './terminal-slots'
import {
  parseTerminalTrash,
  restoreTerminal,
  terminalTrashOptions,
} from './terminal-trash'
import { TerminalTrashButton } from './terminal-trash-dialog'

vi.hoisted(() => {
  vi.stubEnv('VITE_TERMINAL_PLATFORM', 'linux')
  vi.stubEnv('BASE_URL', '/orbit/')
})
const ui = vi.hoisted(() => ({
  buttons: new Map<
    string,
    { disabled: boolean; onClick: (event: object) => void; title?: string }
  >(),
  confirm: vi.fn<() => void>(),
  desc: null as ReactNode,
  disabled: false,
  success: vi.fn(),
}))
vi.mock('sonner', () => ({
  toast: { success: ui.success, info: vi.fn(), error: vi.fn() },
}))
vi.mock('@/components/ui/button', () => ({
  Button: (props: {
    'aria-label': string
    disabled: boolean
    onClick: () => void
  }) => {
    ui.buttons.set(props['aria-label'], props)
    return null
  },
}))
vi.mock('@/components/ui/dialog', () => {
  const wrap = ({ children }: { children: ReactNode }) => children
  return {
    Dialog: wrap,
    DialogContent: wrap,
    DialogHeader: wrap,
    DialogDescription: wrap,
    DialogTitle: wrap,
    DialogFooter: wrap,
  }
})
vi.mock('@/components/confirm-dialog', () => ({
  ConfirmDialog: (props: {
    handleConfirm: () => void
    desc: ReactNode
    disabled: boolean
  }) => {
    ui.confirm.mockImplementation(props.handleConfirm)
    ui.desc = props.desc
    ui.disabled = props.disabled
    return null
  },
}))

const privateMarker = 'private-test'
const record = {
  id: 'slot83',
  name: '合成槽',
  mode: 'native',
  engine: 'kvm',
  node_id: 'fixture-node',
  retired_ms: 1711234567000,
  revision: 'ab12'.repeat(8),
  restorable: true,
  reason: null,
  key: privateMarker,
  metadata: { secret: privateMarker },
}
const api = 'https://panel.example/orbit/api/panel/terminal-slots'
const options = () => terminalTrashOptions(sessionEpoch())
const network = vi.fn<typeof fetch>()
const envelope = (data: unknown) => Response.json({ ok: true, data })
const admin = ['panel', 'me']
const original = {
  server: environmentManager.isServer(),
  online: onlineManager.isOnline(),
}
let client: QueryClient
let root: Root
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
      defaultView: window,
      activeElement: null,
      visibilityState: 'visible',
      createElement: node,
      createTextNode: () => node('#text'),
      createElementNS: (_: string, tag: string) => node(tag),
    })
  )
  vi.stubGlobal('location', new URL('https://panel.example/orbit/cc'))
  vi.stubGlobal('localStorage', {
    getItem: (k: string) =>
      k === 'kin_console_token:/orbit' ? 'fixture-session' : null,
  })
  vi.stubGlobal('fetch', network)
  client = new QueryClient()
  client.setQueryData(admin, { role: 'admin' })
  root = createRoot(node('div') as unknown as HTMLDivElement)
  ui.desc = null
})
afterEach(() => {
  act(() => root.unmount())
  client.clear()
  ui.buttons.clear()
  environmentManager.setIsServer(() => original.server)
  onlineManager.setOnline(original.online)
  vi.resetAllMocks()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})
async function step(action?: () => void, ms = 5) {
  await act(async () => {
    action?.()
    await vi.advanceTimersByTimeAsync(ms)
  })
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5)
  })
}
const click = (label: string) =>
  step(() => {
    const button = ui.buttons.get(label)
    expect(button, label).toBeDefined()
    expect(button?.disabled).toBeFalsy()
    button!.onClick({ currentTarget: {} })
  })
const show = () =>
  step(() =>
    root.render(
      <QueryClientProvider client={client}>
        <TerminalTrashButton />
      </QueryClientProvider>
    )
  )

it('只接受三种已支持模式和明确可恢复的记录，异常及重复编号一律禁用', () => {
  for (const mode of ['native', 'demo', 'deepseek']) {
    for (const engine of ['docker', 'kvm']) {
      const [row] = parseTerminalTrash([
        { ...record, mode, engine, node_id: null },
      ])
      expect(row.blocked).toBeNull()
      expect(row.node).toBe('本机')
      expect(JSON.stringify(row)).not.toContain(privateMarker)
    }
  }
  for (const change of [
    { id: '../slot83' },
    { id: 'slot1' },
    { name: 'a'.repeat(37) },
    { name: ' bad-name' },
    { engine: 'unknown' },
    { mode: 'unknown' },
    { name: 'bad\nname' },
    { node_id: 'https://invalid.invalid' },
    { retired_ms: -1 },
    { retired_ms: 1.5 },
    { revision: null },
    { revision: 'a'.repeat(31) },
    { revision: 'A'.repeat(32) },
    { reason: privateMarker },
    { reason: undefined },
    { restorable: false },
    { restorable: 1 },
  ])
    expect(
      parseTerminalTrash([{ ...record, ...change }])[0].blocked
    ).toBeTruthy()
  for (const row of parseTerminalTrash([record, record]))
    expect(row.blocked).toContain('重复')
  expect(() => parseTerminalTrash({})).toThrow('无法读取')
})

it('回收站仅按需查询，不自动轮询，旧记录和归属、代理异常逐条解释', async () => {
  const reasons = ['legacy', 'unverified', 'key_changed', 'proxy_changed']
  network.mockResolvedValueOnce(
    envelope(
      reasons.map((reason, i) => ({
        ...record,
        reason,
        revision: null,
        restorable: false,
        id: 'slot' + (91 + i),
      }))
    )
  )
  await show()
  expect(network).not.toHaveBeenCalled()
  await click('终端槽回收站')
  await step(undefined, 600_000)
  expect(network).toHaveBeenCalledExactlyOnceWith(
    api + '/trash',
    expect.objectContaining({
      method: 'GET',
      mode: 'same-origin',
      redirect: 'error',
      cache: 'no-store',
    })
  )
  for (const [i, reason] of [
    '归属证明',
    '不可读',
    '原 Key',
    '原代理',
  ].entries()) {
    const button = ui.buttons.get('恢复槽位 slot' + (91 + i))
    expect(button?.disabled).toBe(true)
    expect(button?.title).toContain(reason)
    button?.onClick({})
  }
  expect(ui.desc).toBeNull()
  expect(JSON.stringify(client.getQueriesData({}))).not.toContain(privateMarker)
})

it('仅原 ID 和版本恢复，确认前核对原盘、Key 和停机，连续点击只提交一次，成功刷新两份列表', async () => {
  client.setQueryData(terminalListKey, [])
  let done!: (response: Response) => void
  network
    .mockResolvedValueOnce(envelope([record]))
    .mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          done = resolve
        })
    )
    .mockResolvedValueOnce(envelope([]))
  await show()
  await click('终端槽回收站')
  await click('恢复槽位 slot83')
  expect(network).toHaveBeenCalledTimes(1)
  const confirmation = renderToStaticMarkup(<>{ui.desc}</>)
  for (const hint of ['slot83', '原磁盘', '原 API Key', '保持停机'])
    expect(confirmation).toContain(hint)
  expect(confirmation).not.toContain(record.revision)
  expect(confirmation).not.toContain(privateMarker)
  await step(() => {
    ui.confirm()
    ui.confirm()
  })
  expect(ui.disabled).toBe(true)
  expect(network).toHaveBeenCalledTimes(2)
  expect(network).toHaveBeenNthCalledWith(
    2,
    api + '/slot83/restore',
    expect.objectContaining({
      method: 'POST',
      mode: 'same-origin',
      redirect: 'error',
      cache: 'no-store',
      body: JSON.stringify({ confirm: true, revision: record.revision }),
    })
  )
  await step(() => done(envelope({ restored: 'slot83', state: 'stopped' })))
  expect(network).toHaveBeenCalledTimes(3)
  expect(network.mock.calls[2][0]).toBe(api + '/trash')
  expect(client.getQueryState(terminalListKey)?.isInvalidated).toBe(true)
  expect(client.getQueryData(options().queryKey)).toEqual([])
  expect(ui.success).toHaveBeenCalledExactlyOnceWith(
    expect.stringContaining('保持停机')
  )
})

it('非管理员、旧登录和已改变的清单不能复用旧确认', async () => {
  network.mockResolvedValueOnce(envelope([record]))
  const [row] = await client.fetchQuery(options())
  await expect(
    restoreTerminal(client, sessionEpoch() + 1, row)
  ).rejects.toThrow('管理员')
  client.setQueryData(
    options().queryKey,
    parseTerminalTrash([{ ...record, revision: 'e'.repeat(32) }])
  )
  await expect(restoreTerminal(client, sessionEpoch(), row)).rejects.toThrow(
    '变化'
  )
  client.setQueryData(admin, { role: 'user' })
  await show()
  expect(ui.buttons.has('终端槽回收站')).toBe(false)
  await expect(client.fetchQuery(options())).rejects.toThrow('管理员')
  await expect(restoreTerminal(client, sessionEpoch(), row)).rejects.toThrow(
    '管理员'
  )
  expect(network).toHaveBeenCalledTimes(1)
})

it('冲突后保持禁用，人工刷新才可使用新版本，不自动重放原请求', async () => {
  const revision = 'f'.repeat(32)
  network
    .mockResolvedValueOnce(envelope([record]))
    .mockResolvedValueOnce(
      Response.json({ error: { message: privateMarker } }, { status: 409 })
    )
    .mockResolvedValueOnce(envelope([{ ...record, revision }]))
    .mockResolvedValueOnce(envelope({ restored: record.id, state: 'stopped' }))
    .mockResolvedValueOnce(envelope([]))
  await show()
  await click('终端槽回收站')
  await click('恢复槽位 slot83')
  await step(ui.confirm)
  expect(ui.buttons.get('恢复槽位 slot83')?.disabled).toBe(true)
  expect(ui.success).not.toHaveBeenCalled()
  await step(undefined, 60_000)
  expect(network).toHaveBeenCalledTimes(2)
  await click('刷新回收站')
  await click('恢复槽位 slot83')
  await step(ui.confirm)
  expect(network.mock.calls[3][1]?.body).toBe(
    JSON.stringify({ confirm: true, revision })
  )
  expect(network).toHaveBeenCalledTimes(5)
})

it.each([
  [403, '管理员'],
  [409, '归属已变化'],
  [503, '运行组件版本过旧'],
  [502, '未能确认'],
] as const)('恢复失败 %i 不回显后台信息、不自动重试', async (status, hint) => {
  network
    .mockResolvedValueOnce(envelope([record]))
    .mockResolvedValueOnce(
      Response.json({ error: { message: privateMarker } }, { status })
    )
  const [row] = await client.fetchQuery(options())
  const result = await restoreTerminal(client, sessionEpoch(), row).catch(
    (error: unknown) => error
  )
  expect(String(result)).toContain(hint)
  expect(String(result)).not.toContain(privateMarker)
  expect(network).toHaveBeenCalledTimes(2)
})
it.each([
  { restored: 'slot84', state: 'stopped' },
  { restored: 'slot83', state: 'ready' },
  { restored: 'slot83' },
])('不接受恢复目标或停机状态不符的成功响应（第 %# 项）', async (reply) => {
  network
    .mockResolvedValueOnce(envelope([record]))
    .mockResolvedValueOnce(envelope(reply))
  const [row] = await client.fetchQuery(options())
  await expect(restoreTerminal(client, sessionEpoch(), row)).rejects.toThrow(
    '未确认原槽'
  )
  expect(network).toHaveBeenCalledTimes(2)
})
