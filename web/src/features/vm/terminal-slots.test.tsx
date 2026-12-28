import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { CreateVmBody } from './create-vm-dialog'
import { terminalDayStart } from './terminal-day'
import { TerminalIntegrity } from './terminal-integrity'
import { TerminalProxyBinding } from './terminal-proxy-field'
import { TerminalSessionList } from './terminal-session-list'
import { TerminalSlotUsage } from './terminal-slot-usage'
import {
  localTerminalPanel,
  terminalPanelAllowed,
  terminalPath,
  type TerminalSlot,
} from './terminal-slots'
import type { TerminalHistory } from './terminal-summary'

const { linux, mount } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

const origin = 'http://127.0.0.1:8787'
const vm: TerminalSlot = {
  id: 'slot2',
  name: '测试槽',
  mode: 'demo',
  state: 'ready',
  model: 'sonnet',
  detail: '',
  cli: 'Claude Code',
  active: 0,
}

function renderCreate(
  rows: TerminalSlot[] | null | undefined,
  role = 'admin',
  pageOrigin = origin
) {
  vi.stubGlobal('location', {
    origin: pageOrigin,
    hostname: new URL(pageOrigin).hostname,
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  const client = new QueryClient()
  client.setQueryData(['panel', 'me'], { user: 'test', role })
  if (rows !== undefined) client.setQueryData(['panel', 'terminal-slots'], rows)
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <CreateVmBody onDone={() => undefined} />
    </QueryClientProvider>
  )
}

afterEach(() => vi.unstubAllGlobals())

function proxyAdmin() {
  vi.stubGlobal('location', { hostname: '127.0.0.1', origin })
  vi.stubGlobal('localStorage', { getItem: () => null })
  const client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  return client
}

describe('本机终端槽', () => {
  it('运行时只显示出口摘要，不能换绑，也不会渲染代理凭证', () => {
    const summary = (proxy_id: string | null) =>
      renderToStaticMarkup(<TerminalProxyBinding vm={{ ...vm, proxy_id }} />)
    expect(summary('px-1')).toContain('px-1')
    expect(summary('px-1')).not.toContain('terminal-proxy-rebind')
    expect(summary('px-local-node-1')).toContain('节点本机')
    expect(summary(null)).toContain('未绑定')
    expect(summary('socks5://test:secret@example.invalid:1080')).not.toMatch(
      /socks5|secret|example.invalid/
    )
  })

  it('停机编辑器不在摘要或选项中渲染异常的原始代理地址', () => {
    const client = proxyAdmin()
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TerminalProxyBinding
          vm={{
            ...vm,
            state: 'stopped',
            active: 0,
            proxy_id: 'socks5://test:secret@example.invalid:1080',
          }}
        />
      </QueryClientProvider>
    )
    expect(html).toContain('已绑定')
    expect(html).not.toMatch(/socks5|secret|example.invalid/)
  })

  it('仅已停止且无活动连接的槽位可更换出口', () => {
    const client = proxyAdmin()
    const render = (active: number) =>
      renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <TerminalProxyBinding vm={{ ...vm, state: 'stopped', active }} />
        </QueryClientProvider>
      )
    expect(render(0)).toContain('terminal-proxy-rebind')
    expect(render(1)).not.toContain('terminal-proxy-rebind')
  })

  it('只在当前启动完成校验后展示完整 SHA-256 和对应版本的官方清单', () => {
    const hash = '2a'.repeat(32)
    const row: TerminalSlot = { ...vm, cli: '2.1.357', cli_sha256: hash }
    const render = (overrides: Partial<TerminalSlot> = {}) =>
      renderToStaticMarkup(<TerminalIntegrity vm={{ ...row, ...overrides }} />)
    const html = render()
    expect(html).toContain('原版启动校验通过')
    expect(html).toContain(hash)
    expect(html).toContain(
      'https://downloads.claude.ai/claude-code-releases/2.1.357/manifest.json'
    )
    expect(html).toContain('离线模拟模型')
    expect(render({ mode: 'native' })).toContain('工具由调用端执行')
    expect(render({ mode: 'deepseek' })).toContain('DeepSeek Flash')
    expect(render({ state: 'stopped' })).toBe('')
    expect(render({ state: 'error' })).toBe('')
    expect(render({ cli_sha256: null })).toBe('')
    expect(render({ cli_sha256: 'x'.repeat(64) })).toBe('')
    expect(render({ cli: '2/../../../1' })).toBe('')
    expect(render({ cli: null })).toBe('')
  })

  it('只向同源本机请求管理员数据', () => {
    expect(localTerminalPanel('127.0.0.1', origin, '')).toBe(true)
    expect(localTerminalPanel('127.0.0.1', origin, origin)).toBe(true)
    expect(
      localTerminalPanel('127.0.0.1', origin, 'https://remote.example')
    ).toBe(false)
    expect(localTerminalPanel('localhost.example', origin, '')).toBe(false)
    expect(terminalPath('a/b')).toBe('/api/panel/terminal-slots/a%2Fb')
  })

  it('远程面板只接受 Linux 同源 HTTPS 和准确的挂载路径', () => {
    const host = 'remote.example'
    const https = 'https://' + host
    const http = 'http://' + host
    expect(terminalPanelAllowed(host, https, https + mount)).toBe(linux)
    expect(terminalPanelAllowed(host, http, http + mount)).toBe(false)
    for (const base of [
      'https://other.example' + mount,
      https + mount + '/other',
      '',
    ]) {
      expect(terminalPanelAllowed(host, https, base)).toBe(false)
    }
    if (mount) expect(terminalPanelAllowed(host, https, https)).toBe(false)
  })

  it('启用但尚无槽位时也直接用原生 CLI 表单', () => {
    const html = renderCreate([])
    expect(html).toContain('Claude Code 终端')
    expect(html).toMatch(/<input[^>]*checked=""[^>]*value="native"/)
    expect(html).toContain('DeepSeek Flash')
    expect(html).toContain('离线演示')
    expect(html).toContain('创建并启动')
    expect(html).not.toContain('推理内核')
    expect(html).not.toContain('terminal-upstream')
  })

  it('配置仍在请求或扩展不可用时，不退回旧表单', () => {
    expect(renderCreate(undefined)).toContain('正在获取槽位配置')
    expect(renderCreate(null)).toContain('无法获取槽位配置')
    expect(renderCreate([vm], 'user')).not.toContain('<form')
    const remote = renderCreate(
      [vm],
      'admin',
      linux ? 'http://remote.example' : 'https://remote.example'
    )
    expect(remote).toContain(
      linux ? '请在同源 HTTPS 管理面板创建' : '只能在本机创建'
    )
    expect(remote).not.toContain('<form')
    if (linux) {
      expect(renderCreate([vm], 'admin', 'https://remote.example')).toContain(
        '创建并启动'
      )
      expect(
        renderCreate([vm], 'user', 'https://remote.example')
      ).not.toContain('<form')
    }
  })

  const stats = {
    requests: 2,
    reused: 1,
    errors: 0,
    unknown_usage: 0,
    input_tokens: 9,
    cache_read_input_tokens: 30,
    cache_creation_input_tokens: 1,
    output_tokens: 4,
    total_tokens: 44,
    cache_hit_rate: 0.75,
    p50_first_ms: 32,
  }

  it('用量区分未缓存、读缓存、写缓存和输出', () => {
    const client = new QueryClient()
    const midnight = terminalDayStart()
    client.setQueryData(
      ['panel', 'terminal-usage', terminalPath(vm.id), true, midnight],
      {
        today: stats,
        totals: stats,
        recent: [
          {
            ...stats,
            request_id: 'req_0123456789abcdef0123456789abcdef',
            created_ms: Date.now(),
            route: '/v1/messages',
            status: 'ok',
            first_ms: 32,
            elapsed_ms: 46,
          },
        ],
        sessions: [],
      }
    )
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TerminalSlotUsage vm={vm} />
      </QueryClientProvider>
    )
    expect(html).toContain('模拟计数')
    expect(html).toContain('包含槽内终端对话')
    expect(html).toContain('缓存读')
    expect(html).toContain('缓存写')
    expect(html).toContain('75%')
    expect(html).toContain('32 ms')
    expect(html).toContain('>44<')
    expect(html).toContain('后台终端')
    expect(html).toContain('会话 0 个')
    expect(html).toContain('按请求 ID 筛选最近记录')
    expect(html).toContain('>req_01234567<')
  })

  it('停机快照只展示恢复汇总，不读取会话详情，兼容未保存历史的旧快照', () => {
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    const history: TerminalHistory = {
      enabled: true,
      total: 63,
      saved: 59,
      archived: 57,
      interrupted: 4,
      waiting_tool: 0,
      resumed: 22,
      errors: 0,
    }
    function renderOffline(summary?: TerminalHistory) {
      const client = new QueryClient()
      const midnight = terminalDayStart()
      client.setQueryData(
        ['panel', 'terminal-usage', terminalPath(vm.id), false, midnight],
        {
          today: stats,
          totals: stats,
          snapshot_ms: Date.now(),
          recent: [],
          sessions: [{ id: 'private-id', name: '不应展示的会话名' }],
          history: summary,
        }
      )
      return renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <TerminalSlotUsage vm={{ ...vm, state: 'stopped' }} />
        </QueryClientProvider>
      )
    }
    const html = renderOffline(history)
    expect(html).toContain('已保存，可续聊 59 个')
    expect(html).toContain('中断需核对 4 个')
    expect(html).toContain('累计恢复 22 次')
    expect(html).not.toMatch(
      /后台终端|最近会话|已归档|等待工具|private-id|不应展示的会话名/
    )
    for (const legacy of [
      renderOffline(),
      renderOffline({ ...history, enabled: false }),
    ]) {
      expect(legacy).toContain('离线记录')
      expect(legacy).toContain('75%')
      expect(legacy).not.toContain('会话恢复')
    }
    expect(fetch).not.toHaveBeenCalled()
  })

  it('空白备用仅显示预热状态及进程，不提供固定会话 ID', () => {
    const standby = {
      id: 'internal',
      name: 'internal standby',
      model: 'sonnet',
      turns: 0,
      pid: 122,
      state: 'idle',
      standby: true,
      warm: true,
      last_use_ms: 50,
    }
    const html = renderToStaticMarkup(
      <TerminalSessionList
        sessions={[
          standby,
          {
            ...standby,
            id: 'starting',
            pid: null,
            warm: false,
            state: 'starting',
          },
        ]}
      />
    )
    expect(html).toContain('空白备用 2 个')
    expect(html).toContain('会话 0 个')
    expect(html).toContain('预热可用 · PID 122')
    expect(html).toContain('预热中')
    expect(html).toContain('自动预热不会向模型发送消息')
    expect(html).not.toContain('复制 X-Session-ID')
    expect(html).not.toContain('internal')
    expect(html).not.toContain('<details')
  })

  it('真实会话按最近使用时间折叠展示，保留旧会话与等待状态，不显示正文', () => {
    const base = {
      id: 'one',
      name: '较早会话',
      model: 'sonnet',
      turns: 0,
      pid: 123,
      state: 'idle',
      warm: true,
      last_use_ms: 10,
      prompt: 'private prompt',
    }
    const sessions = [
      base,
      {
        ...base,
        id: 'two',
        name: '最新会话',
        turns: 2,
        pid: null,
        warm: false,
        last_use_ms: 100,
      },
      { ...base, id: 'three', name: '运行', state: 'running', pid: 124 },
      { ...base, id: 'four', name: '工具', state: 'waiting_tool', pid: 125 },
    ]
    const html = renderToStaticMarkup(
      <TerminalSessionList sessions={sessions} />
    )
    expect(html).toContain('会话 4 个')
    expect(html).toContain('<summary')
    expect(html).not.toMatch(/<details[^>]* open/)
    expect(html).toContain('overflow-y-auto')
    expect(html.indexOf('最新会话')).toBeLessThan(html.indexOf('较早会话'))
    expect(sessions[0]).toBe(base)
    for (const label of [
      '运行中',
      '等待工具',
      '进程就绪',
      '暂无进程，可恢复',
      'PID 123',
      '2 轮',
    ])
      expect(html).toContain(label)
    expect(html.match(/aria-label="复制 X-Session-ID"/g)).toHaveLength(4)
    expect(html).not.toContain('private prompt')
  })
})
