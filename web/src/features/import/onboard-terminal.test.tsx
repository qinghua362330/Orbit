import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type {
  TerminalSlot,
  useTerminalSlots,
} from '@/features/vm/terminal-slots'
import { ResumeTerminal, SelectedTerminalSteps } from './onboard-terminal'

vi.hoisted(() => {
  vi.stubEnv('BASE_URL', '/orbit/')
  vi.stubEnv('VITE_TERMINAL_PLATFORM', 'linux')
  vi.stubEnv('VITE_TERMINAL_KVM', '1')
})

vi.mock('@tanstack/react-router', () => ({
  Link: ({
    to,
    params,
    search,
    children,
  }: {
    to: string
    params?: { id: string }
    search?: { source?: string }
    children: ReactNode
  }) => (
    <a href={to.replace('$id', params?.id || '')} data-source={search?.source}>
      {children}
    </a>
  ),
}))

const native: TerminalSlot = {
  id: 'slot5100',
  name: '自建测试',
  node_id: 'node-qa',
  platform: 'kvm',
  mode: 'native',
  state: 'ready',
  active: 0,
  cli: '2.1.357',
  detail: '',
  model: 'sonnet',
}
const demo: TerminalSlot = {
  ...native,
  id: 'slot5101',
  name: '演示测试',
  mode: 'demo',
}
let client: QueryClient

beforeEach(() => {
  vi.stubGlobal('location', {
    origin: 'https://panel.example',
    hostname: 'panel.example',
    protocol: 'https:',
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role: 'admin' })
})
afterEach(() => {
  client.clear()
  vi.unstubAllGlobals()
})

function inventory(slots: TerminalSlot[]): ReturnType<typeof useTerminalSlots> {
  return {
    slots,
    updatedAt: 1,
    clusterUnavailable: false,
    pending: false,
    failed: false,
  }
}
function render(rows: TerminalSlot[], initial = native) {
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <SelectedTerminalSteps
        terminal={inventory(rows)}
        initial={initial}
        onReset={vi.fn()}
      />
    </QueryClientProvider>
  )
}

describe('Linux 接入步骤', () => {
  it('继续接入只提供可授权的原生槽，不把演示槽当作待授权账号', () => {
    const html = renderToStaticMarkup(
      <ResumeTerminal terminal={inventory([native, demo])} onSelect={vi.fn()} />
    )
    expect(html).toContain(native.name)
    expect(html).not.toContain(demo.name)
  })
  it('就绪不等于已登录，详情始终指定终端来源', () => {
    const html = render([native])
    expect(html).toContain('等待确认 Claude Code 登录状态')
    expect(html).toContain('href="/vm/slot5100" data-source="terminal"')
    expect(html).not.toContain('查看接口')
  })
  it('离线演示不要求订阅登录', () => {
    const html = render([demo], demo)
    expect(html).toContain('槽位已就绪')
    expect(html).toContain('查看接口')
    expect(html).not.toContain('待登录')
  })
  it('启动异常不提供终端或接口', () => {
    const html = render([{ ...native, state: 'error' }])
    expect(html).toContain('请先确认槽位已启动')
    expect(html).not.toMatch(/查看接口|打开终端/)
  })
  it.each([
    { reason: '缺失', rows: [] },
    { reason: '编号冲突', rows: [native, native] },
    { reason: '迁移到其他节点', rows: [{ ...native, node_id: 'other' }] },
    { reason: '名称变化', rows: [{ ...native, name: 'new' }] },
    {
      reason: '模型来源改变',
      rows: [{ ...demo, id: native.id, name: native.name }],
    },
  ])('槽位$reason 时必须重新选择', ({ rows }) => {
    const html = render(rows)
    expect(html).toContain('请重新选择')
    expect(html).not.toMatch(/查看接口|打开终端|槽位详情|授权链接/)
  })
})
