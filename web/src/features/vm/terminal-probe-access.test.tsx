import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { TerminalProbeCard } from './terminal-probe-card'
import { quotaKey } from './terminal-quota'
import type { TerminalSlot } from './terminal-slots'
import type { TestChatResult } from './test-chat-types'

const { mount, panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)
const ui = vi.hoisted(() => ({
  buttons: new Map<string, { disabled?: boolean; onClick: () => void }>(),
  edit: vi.fn<(text: string) => void>(),
  draft: '',
  result: null as TestChatResult | null,
}))
vi.mock('@/components/confirm-dialog', () => ({ ConfirmDialog: () => null }))
vi.mock('./terminal-probe-attachments', () => ({
  ProbeAttachments: () => null,
}))
vi.mock('./test-chat-result-card', () => ({
  TestChatResultCard: ({ result }: { result: TestChatResult }) => {
    ui.result = result
    return null
  },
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
vi.mock('@/components/ui/textarea', () => ({
  Textarea: ({
    value,
    onChange,
  }: {
    value: string
    onChange: (event: { target: { value: string } }) => void
  }) => {
    ui.draft = value
    ui.edit.mockImplementation((text) => onChange({ target: { value: text } }))
    return null
  },
}))

const vm: TerminalSlot = {
  id: 'slot4',
  name: '离线测试',
  model: 'sonnet',
  mode: 'native',
  state: 'ready',
  active: 0,
  cli: null,
  detail: '',
}
const fetchMock = vi.fn<typeof globalThis.fetch>()
const secret = `fixture-${crypto.randomUUID()}`
const sendLabel = '发送（可能计费）'
const writes = vi.fn()
const client = new QueryClient()
let root: Root
let keyField: { value: string; attrs: Map<string, string> } | undefined

// In-memory host nodes let React mount the actual uncontrolled Input. No
// renderer process, real page, storage or network is involved.
function node(tag: string) {
  const attrs = new Map<string, string>()
  const element = Object.assign(new EventTarget(), {
    nodeType: tag === '#text' ? 3 : 1,
    tagName: tag.toUpperCase(),
    nodeName: tag.toUpperCase(),
    ownerDocument: document,
    value: '',
    attrs,
    style: { setProperty: () => {} },
    setAttribute: (k: string, v: string) => attrs.set(k.toLowerCase(), v),
    removeAttribute: (k: string) => attrs.delete(k.toLowerCase()),
    appendChild: () => {},
    removeChild: () => {},
    insertBefore: () => {},
  })
  if (tag === 'input') keyField = element
  return element
}
beforeEach(async () => {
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
    setItem: writes,
  })
  vi.stubGlobal('sessionStorage', { setItem: writes })
  vi.stubGlobal('fetch', fetchMock)
  root = createRoot(node('div') as unknown as HTMLDivElement)
  client.setQueryData(quotaKey(vm), { status: 'empty' })
  await showApi(true)
  await click('打开测试对话')
  await act(async () => ui.edit('合成消息'))
})
afterEach(() => {
  act(() => root.unmount())
  client.clear()
  ui.buttons.clear()
  ui.result = null
  keyField = undefined
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})
async function click(text: string) {
  const button = ui.buttons.get(text)
  expect(button).toBeDefined()
  expect(button?.disabled).toBeFalsy()
  await act(async () => button?.onClick())
}

async function showApi(active: boolean) {
  await act(async () =>
    root.render(
      <QueryClientProvider client={client}>
        <TerminalProbeCard vm={vm} active={active} />
      </QueryClientProvider>
    )
  )
}

it('接口页保留挂载时，切走即清空未发送的临时 Key，保留对话草稿', async () => {
  fetchMock.mockResolvedValueOnce(Response.json({}, { status: 404 }))
  await click(sendLabel)
  const field = keyField!
  field.value = secret
  await showApi(false)
  expect(field.value).toBe('')
  await showApi(true)
  expect(keyField?.value).toBe('')
  expect(ui.draft).toBe('合成消息')
  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(JSON.stringify(client.getQueriesData({}))).not.toContain(secret)
  expect(writes).not.toHaveBeenCalled()
})

it('404 后只用一次临时 Key，代理拒绝时保留草稿，成功后只失效额度 GET', async () => {
  expect(keyField).toBeUndefined()
  fetchMock.mockResolvedValueOnce(
    Response.json({ error: { message: 'private' } }, { status: 404 })
  )
  await click(sendLabel)
  expect(ui.result?.status).toBe(404)
  expect(ui.result?.error?.message).toContain('可临时输入本槽 Key')
  expect(ui.draft).toBe('合成消息')
  const field = keyField!
  expect(field.attrs.get('data-masked')).toBe('true')
  expect(field.attrs.get('autocomplete')).toBe('chrome-off')
  expect(field.attrs.has('name')).toBe(false)
  field.value = secret
  const check = () => {
    expect(field.value).toBe('')
    return Response.json({ id: vm.id, state: 'ready' })
  }
  fetchMock
    .mockImplementationOnce(async () => check())
    .mockResolvedValueOnce(
      Response.json(
        { error: { code: 'terminal_proxy_unavailable', message: secret } },
        { status: 503 }
      )
    )
  await click(sendLabel)
  expect(ui.result?.status).toBe(503)
  expect(ui.result?.error?.message).toContain('同步出口')
  expect(ui.draft).toBe('合成消息')
  expect(JSON.stringify(ui.result)).not.toContain(secret)
  expect(client.getQueryState(quotaKey(vm))?.isInvalidated).toBe(false)
  fetchMock.mockResolvedValueOnce(Response.json({}, { status: 404 }))
  await click(sendLabel)
  expect(fetchMock.mock.calls[3][0]).toBe(
    panelUrl('/api/panel/terminal-slots/slot4/key')
  )
  expect(ui.result?.status).toBe(404)
  field.value = secret
  fetchMock
    .mockImplementationOnce(async () => check())
    .mockResolvedValueOnce(
      new Response(
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\ndata: {"type":"message_stop"}\n\n',
        {
          headers: {
            'Content-Type': 'text/event-stream',
            'X-Session-ID': '00000000-0000-4000-8000-000000000011',
          },
        }
      )
    )
  await click(sendLabel)
  expect(ui.result?.ok).toBe(true)
  expect(ui.draft).toBe('')
  expect(client.getQueryState(quotaKey(vm))?.isInvalidated).toBe(true)
  expect(JSON.stringify(client.getQueriesData({}))).not.toContain(secret)
  expect(writes).not.toHaveBeenCalled()
  expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(
    [...Array(2)].flatMap(() => [
      panelUrl('/api/panel/terminal-slots/slot4/key'),
      mount + '/v1/runtime',
      mount + '/v1/messages',
    ])
  )
})

it('首轮消息中断时保留草稿，只有用户确认已核账后才能手动恢复', async () => {
  fetchMock
    .mockResolvedValueOnce(Response.json({ key: secret }))
    .mockRejectedValueOnce(new Error(secret))
  await click(sendLabel)
  expect(ui.result?.error?.message).toContain('先在用量页核对')
  expect(JSON.stringify(ui.result)).not.toContain(secret)
  expect(ui.draft).toBe('合成消息')
  expect(ui.buttons.get(sendLabel)?.disabled).toBe(true)
  await click('已核对用量，恢复手动发送')
  expect(ui.buttons.get(sendLabel)?.disabled).toBe(false)
  expect(fetchMock).toHaveBeenCalledTimes(2)
})
