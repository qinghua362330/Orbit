import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { logSlotSource, needsSlotLookup, type SlotSource } from './slot-route'
import { SlotRouteDetail } from './slot-route-detail'
import { terminalListKey, type TerminalSlot } from './terminal-slots'

vi.mock('@tanstack/react-router', async (original) => ({
  ...(await original<typeof import('@tanstack/react-router')>()),
  Link: ({
    children,
    search,
  }: {
    children: ReactNode
    search?: { source?: string }
  }) => <a data-source={search?.source}>{children}</a>,
  useNavigate: () => vi.fn(),
}))
vi.mock('./terminal-slot-details', () => ({
  TerminalSlotDetails: ({
    vm,
    section,
  }: {
    vm: TerminalSlot
    section: string
  }) => (
    <span>
      {vm.name}/{section}
    </span>
  ),
}))

const slot = {
  id: 'slot5873',
  mode: 'native',
  name: '本机原生槽',
  state: 'ready',
  model: 'sonnet',
  detail: '',
  active: 0,
  cli: null,
} as const
let client: QueryClient
beforeEach(() => {
  vi.stubGlobal('location', {
    hostname: '127.0.0.1',
    origin: 'http://127.0.0.1:8787',
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  client.setQueryData(['panel', 'vms'], { items: [] })
  client.setQueryData(terminalListKey, [slot])
})
afterEach(() => {
  client.clear()
  vi.unstubAllGlobals()
})
function view(source?: SlotSource) {
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <SlotRouteDetail id={slot.id} source={source}>
        托管详情
      </SlotRouteDetail>
    </QueryClientProvider>
  )
}

describe('日志跳转槽位详情', () => {
  it('网关来源与固定 key ID 都能标记原生槽，编号冲突则取消链接', () => {
    const row = { vmId: slot.id, keyId: null, via: 'terminal' }
    expect(logSlotSource(row)).toBe('terminal')
    expect(
      logSlotSource({ ...row, via: null, keyId: 'key_terminal_' + slot.id })
    ).toBe('terminal')
    expect(logSlotSource({ ...row, keyId: 'key_terminal_slot2' })).toBe(
      'invalid'
    )
    expect(logSlotSource({ ...row, vmId: 'slot5873/other' })).toBe('invalid')
    expect(logSlotSource({ ...row, via: null })).toBeUndefined()
    expect(needsSlotLookup('slot5873')).toBe(true)
    expect(needsSlotLookup('slot5873', 'managed')).toBe(false)
    expect(needsSlotLookup('vm-01')).toBe(false)
    expect(needsSlotLookup('vm-01', 'terminal')).toBe(true)
  })
  it('明确原生标记只打开原生用量，同名托管槽不改变路由', () => {
    client.setQueryData(['panel', 'vms'], { items: [{ id: slot.id }] })
    expect(view('terminal')).toContain('本机原生槽/usage')
    client.setQueryData(terminalListKey, [])
    expect(view('terminal')).not.toContain('托管详情')
  })
  it('无来源时核对两份清单，重名时由管理员选择', () => {
    expect(view()).toContain('本机原生槽/usage')
    client.setQueryData(['panel', 'vms'], { items: [{ id: slot.id }] })
    const mixed = view()
    expect(mixed).toContain('data-source="managed"')
    expect(mixed).toContain('data-source="terminal"')
    expect(mixed).not.toContain('托管详情')
    expect(mixed).not.toContain('本机原生槽/usage')
    client.setQueryData(terminalListKey, [])
    expect(view()).toContain('托管详情')
    client.setQueryData(['panel', 'terminal-cluster-unavailable'], true)
    expect(view()).not.toContain('托管详情')
  })
  it('非管理员不会看到原生槽的缓存、状态或同名提示', () => {
    client.setQueryData(['panel', 'me'], { role: 'user' })
    const visible = view('terminal')
    expect(visible).not.toContain('本机原生槽')
    expect(visible).not.toContain('托管详情')
    client.setQueryData(terminalListKey, [])
    expect(view('terminal')).toEqual(visible)
  })
})
