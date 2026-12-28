import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  terminalClusterWarning,
  terminalListKey,
  type TerminalSlot,
} from '@/features/vm/terminal-slots'
import { WrapSamplePage } from './index'
import { codexStatusKey } from './queries'

vi.hoisted(() => {
  vi.stubEnv('VITE_TERMINAL_PLATFORM', 'linux')
  vi.stubEnv('VITE_TERMINAL_KVM', '0')
  vi.stubEnv('BASE_URL', '/orbit/')
})

vi.mock('@/components/page-header', () => ({
  PageHeader: ({ children }: { children: ReactNode }) => (
    <main>{children}</main>
  ),
}))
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

const slot: TerminalSlot = {
  id: 'slot5100',
  name: '测试远端',
  node_id: 'node-test',
  platform: 'kvm',
  mode: 'native',
  state: 'ready',
  cli: '2.1.357',
  cli_sha256: 'a'.repeat(64),
  model: 'sonnet',
  active: 0,
  detail: '此字段不应展示',
}
let client: QueryClient

beforeEach(() => {
  vi.stubGlobal('location', {
    origin: 'https://panel.example',
    hostname: 'panel.example',
    protocol: 'https:',
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, retryOnMount: false, staleTime: Infinity },
    },
  })
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  client.setQueryData(['panel', 'dashboard'], { vms: [] })
  client.setQueryData(['panel', 'kernels'], { kernels: [], licenses: {} })
  client.setQueryData(terminalListKey, [slot])
})
afterEach(() => {
  client.clear()
  vi.unstubAllGlobals()
})

function render() {
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <WrapSamplePage />
    </QueryClientProvider>
  )
}

describe('VM 安装的原生槽清单', () => {
  it('只有原生槽时展示真实运行信息，保留 KVM 旧槽，不提供重装操作', () => {
    const html = render()
    expect(html).toContain('测试远端')
    expect(html).toContain('slot5100 · 虚拟机 (KVM) · node-test')
    expect(html).toContain('运行版本 2.1.357')
    expect(html).toContain('原版启动校验通过')
    expect(html).toContain('href="/vm/slot5100" data-source="terminal"')
    expect(html).toContain('href="/import"')
    expect(html).not.toMatch(/暂无 Claude VM|全部重装并重启|此字段不应展示/)
  })

  it('托管 VM、Codex、原生槽并存时，只有传统 Claude VM 进入批量目标', () => {
    client.setQueryData(['panel', 'dashboard'], {
      vms: [
        { id: slot.id, name: '传统槽', runtime_type: 'docker' },
        { id: 'codex', kind: 'codex', name: '排除 Codex' },
      ],
    })
    const html = render()
    expect(html).toContain('全部重装并重启 · 1 台')
    expect(html).toContain('传统槽')
    expect(html).toContain('测试远端')
    expect(html).toContain('href="/vm/slot5100" data-source="terminal"')
    expect(html).not.toMatch(/排除 Codex|重装 测试远端/)
    expect(html.match(/id="jump-kernel-vms"/g)).toHaveLength(1)
  })

  it('停止时只展示上次上报值，缺少版本时不臆测已安装或已通过校验', () => {
    client.setQueryData(terminalListKey, [
      {
        ...slot,
        id: 'slot1',
        platform: 'docker',
        node_id: 'local',
        state: 'stopped',
      },
      { ...slot, id: 'slot2', state: 'booting', cli: null },
    ])
    const html = render()
    expect(html).toContain('容器 (Docker) · 网关服务器')
    expect(html).toContain('已停止')
    expect(html).toContain('上次上报 2.1.357')
    expect(html).toContain('启动中')
    expect(html).toContain('版本未上报')
    expect(html).not.toMatch(/原版启动校验通过|运行版本|未安装/)
  })

  it('区分首次读取、无槽、控制器不可用、远端不可用和陈旧缓存', () => {
    client.removeQueries({ queryKey: terminalListKey })
    expect(render()).toContain('正在读取原生槽版本')
    client.setQueryData(terminalListKey, [])
    expect(render()).toContain('暂无原生槽')
    client.setQueryData(terminalListKey, null)
    expect(render()).toContain('无法读取原生槽')
    client.setQueryData(['panel', 'terminal-cluster-unavailable'], true)
    client.setQueryData(terminalListKey, [])
    expect(render()).toContain(terminalClusterWarning)
    expect(render()).not.toContain('暂无原生槽')
    client.setQueryData(terminalListKey, [{ ...slot, node_id: 'local' }])
    expect(render()).toContain('运行版本 2.1.357')
    client
      .getQueryCache()
      .find({ queryKey: terminalListKey })
      ?.setState({
        status: 'error',
        error: new Error('test'),
      })
    expect(render()).toContain('以下为上次读取的状态')
    expect(render()).toContain('重试')
  })

  it('传统目录加载中或失败时仍可查看原生槽', () => {
    client.removeQueries({ queryKey: ['panel', 'kernels'] })
    expect(render()).toContain('测试远端')
    client
      .getQueryCache()
      .find({ queryKey: ['panel', 'kernels'] })
      ?.setState({
        status: 'error',
        error: new Error('旧目录异常'),
      })
    const html = render()
    expect(html).toContain('旧目录异常')
    expect(html).toContain('测试远端')
  })

  it('保留角色和页面权限，禁止复用上一个管理员的槽清单', () => {
    client.setQueryData(['panel', 'me'], {
      role: 'admin',
      views: ['wrap', 'vm'],
    })
    expect(render()).toContain('管理槽位')
    expect(render()).not.toContain('href="/import"')
    client.setQueryData(['panel', 'me'], { role: 'admin', views: ['wrap'] })
    expect(render()).not.toContain('测试远端')
    client.setQueryData(['panel', 'me'], { role: 'user', vm_create_quota: 10 })
    expect(render()).not.toMatch(/测试远端|原生槽安装状态|Codex 共享内核/)
  })

  it('外部明文面板不显示上一次的终端缓存或创建入口', () => {
    vi.stubGlobal('location', {
      origin: 'http://panel.example',
      hostname: 'panel.example',
      protocol: 'http:',
    })
    const html = render()
    expect(html).toContain('请在同源 HTTPS 管理面板查看原生槽')
    expect(html).not.toMatch(/测试远端|原生槽安装状态|href="\/import"/)
  })
})

describe('Codex 共享内核', () => {
  const status = {
    supported: true,
    bundle: 'abc',
    active: 'abc',
    versions: { abc: '1.2.3' },
    running: null,
    previous: null,
    abi: null,
    busy: false,
  }
  it('区分随包文件不可读、按需启动和仅收到 ABI 的运行中进程', () => {
    client.setQueryData(codexStatusKey, {
      ...status,
      bundle: null,
      active: null,
    })
    const missing = render()
    expect(missing).toContain('VERSION 和 bin/kin-codex-kernel')
    expect(missing).not.toMatch(/等待按需启动|独立更新需要 Linux/)
    client.setQueryData(codexStatusKey, status)
    expect(render()).toContain('已选择 随包版 1.2.3 · 等待按需启动')
    client.setQueryData(codexStatusKey, { ...status, abi: 2 })
    expect(render()).toContain('运行中，版本未上报')
    client.setQueryData(codexStatusKey, { ...status, running: 'abc' })
    expect(render()).toContain('运行中 随包版 1.2.3')
    client.setQueryData(codexStatusKey, {
      ...status,
      supported: false,
      bundle: null,
      active: null,
    })
    expect(render()).toContain('独立更新需要 Linux x64')
    expect(render()).not.toContain('无法确认随包内核')
  })
})
