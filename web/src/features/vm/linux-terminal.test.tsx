import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api, loginRequest, loginTotpRequest } from '@/lib/api'
import { panelSocketUrl, publicApiBase, publicEndpoint } from '@/lib/deployment'
import {
  apiBase,
  clearSession,
  hasSession,
  LS_BASE,
  LS_TOKEN,
  LS_USER,
  sameOriginPanel,
  setApiBase,
  setSession,
  storedUser,
} from '@/lib/session'
import { CreateVmBody } from './create-vm-dialog'
import { TerminalIntegrity } from './terminal-integrity'
import { probeTerminal } from './terminal-probe'
import {
  recyclableTerminal,
  terminalPanelAllowed,
  type TerminalSlot,
} from './terminal-slots'
import { terminalMenuGroups } from './vm-action-menu'

vi.hoisted(() => {
  vi.stubEnv('VITE_TERMINAL_PLATFORM', 'linux')
  vi.stubEnv('VITE_TERMINAL_KVM', '0')
  vi.stubEnv('BASE_URL', '/orbit/')
})

const origin = 'https://panel.example'
const base = origin + '/orbit'
const vm: TerminalSlot = {
  id: 'slot1',
  name: '原生 1',
  mode: 'native',
  model: 'sonnet',
  state: 'stopped',
  active: 0,
  detail: '已停止',
  cli: null,
  can_delete: true,
  platform: 'docker',
}
const hash = '13a0a73b1ffac5dd027d6ae91715fe2d23f5c64d6a48ddf70b7012f9ece5dc62'

beforeEach(() => {
  vi.stubGlobal('location', {
    origin,
    hostname: 'panel.example',
    protocol: 'https:',
  })
  vi.stubGlobal('localStorage', {
    getItem: (key: string) =>
      (
        ({
          kin_api_base: 'https://stale.example',
          kin_console_token: 'sibling-token',
          'kin_console_token:/orbit': 'session-test',
        }) as Record<string, string>
      )[key] || null,
  })
})
afterEach(() => vi.unstubAllGlobals())

function render(
  children: React.ReactNode,
  slots: TerminalSlot[] | null,
  role = 'admin'
) {
  const client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role, user: 'test' })
  client.setQueryData(['panel', 'terminal-slots'], slots)
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  )
}

describe('Linux 终端槽沿用现有 vm2api 面板', () => {
  it('登录和退出只使用挂载路径的存储键和 Cookie', () => {
    const siblings = {
      kin_console_token: 'root-token',
      kin_console_user: 'root-user',
      kin_api_base: 'https://stale.example',
      'kin_console_token:/vm2api': 'old-token',
      'kin_console_user:/vm2api': 'old-user',
      'kin_api_base:/vm2api': 'https://old.example',
    }
    const values = new Map(Object.entries(siblings))
    const cookies: string[] = []
    const getItem = vi.fn((name: string) => values.get(name) ?? null)
    vi.stubGlobal('localStorage', {
      getItem,
      setItem: (name: string, value: string) => values.set(name, value),
      removeItem: (name: string) => values.delete(name),
    })
    vi.stubGlobal('document', {
      set cookie(value: string) {
        cookies.push(value)
      },
    })
    expect([LS_TOKEN, LS_USER, LS_BASE]).toEqual([
      'kin_console_token:/orbit',
      'kin_console_user:/orbit',
      'kin_api_base:/orbit',
    ])
    expect(hasSession()).toBe(false)
    expect(storedUser()).toBe('')
    setApiBase('https://stale.example')
    setSession('orbit-only', 'admin')
    expect(values.get(LS_TOKEN)).toBe('orbit-only')
    expect(storedUser()).toBe('admin')
    clearSession()
    expect(hasSession()).toBe(false)
    expect(Object.fromEntries(values)).toEqual(siblings)
    expect(getItem.mock.calls.every(([key]) => key.endsWith(':/orbit'))).toBe(
      true
    )
    expect(cookies).toHaveLength(4)
    for (const cookie of cookies) expect(cookie).toContain('; Path=/orbit/;')
  })
  it('使用同源前缀，忽略旧的跨站 API 设置、登录地址和容器内部地址', async () => {
    expect(sameOriginPanel()).toBe(true)
    expect(apiBase()).toBe(base)
    expect(publicApiBase('http://127.0.0.1:8787')).toBe(base)
    vi.stubGlobal('window', { location })
    expect(publicEndpoint('/v1/messages')).toBe(base + '/v1/messages')
    expect(publicEndpoint('/orbit/v1/messages')).toBe(base + '/v1/messages')
    expect(publicEndpoint('https://example.org/custom')).toBe(
      'https://example.org/custom'
    )
    expect(terminalPanelAllowed('panel.example', origin, base)).toBe(true)
    expect(terminalPanelAllowed('panel.example', origin, origin)).toBe(false)
    expect(
      terminalPanelAllowed(
        'panel.example',
        origin,
        'https://stale.example/orbit'
      )
    ).toBe(false)
    expect(
      terminalPanelAllowed(
        'panel.example',
        'http://panel.example',
        'http://panel.example/orbit'
      )
    ).toBe(false)
    const fetch = vi.fn(async (_: string, _opts: RequestInit) =>
      Response.json({ ok: true, token: 'fixture', data: [] })
    )
    vi.stubGlobal('fetch', fetch)
    await loginRequest({
      base: 'https://stale.example',
      username: 'admin',
      password: 'fake',
    })
    await loginTotpRequest({ challenge: 'fixture', code: 'fixture' })
    await api('/api/panel/terminal-slots')
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      base + '/api/panel/login',
      base + '/api/panel/login/totp',
      base + '/api/panel/terminal-slots',
    ])
    for (const [, opts] of fetch.mock.calls) {
      expect(opts.mode).toBe('same-origin')
      expect(opts.redirect).toBe('error')
    }
    expect(
      panelSocketUrl(apiBase(), '/api/panel/terminal-slots/slot1/ws').href
    ).toBe('wss://panel.example/orbit/api/panel/terminal-slots/slot1/ws')
    expect(
      panelSocketUrl('http://127.0.0.1:8787', '/api/panel/desktop/ws').href
    ).toBe('ws://127.0.0.1:8787/api/panel/desktop/ws')
  })
  it('默认选择原版 Claude 和独立容器，保留其他入口，故障时不回退旧表单', () => {
    const dialog = <CreateVmBody onDone={() => {}} />
    const html = render(dialog, [])
    expect(html).toContain('Claude Code 终端')
    expect(html).toContain('Codex')
    expect(html).toContain('官方原版 Claude Code 和 Rust 终端')
    expect(html).not.toContain('虚拟机 (KVM)')
    expect(html).toMatch(/<input[^>]*checked=""[^>]*value="native"/)
    expect(html).not.toMatch(/独立虚拟机|推理内核|Mac 上|本机创建/)
    expect(render(dialog, null)).toContain('无法获取槽位配置')
    expect(render(dialog, null)).not.toContain('<form')
    expect(render(dialog, [vm], 'user')).not.toContain('<form')
  })
  it('按已校验的平台展示原版 CLI，只有无活动请求的已停 Docker 槽允许删除', () => {
    const running: TerminalSlot = {
      ...vm,
      state: 'ready',
      cli: '2.1.357',
      cli_sha256: hash,
    }
    const code = renderToStaticMarkup(<TerminalIntegrity vm={running} />)
    expect(code).toContain('linux-x64')
    expect(code).toContain(hash)
    expect(code).not.toContain('linux-arm64')
    expect(recyclableTerminal(vm)).toBe(true)
    expect(recyclableTerminal(running)).toBe(false)
    expect(recyclableTerminal({ ...vm, can_delete: false })).toBe(false)
    expect(recyclableTerminal({ ...vm, active: 1 })).toBe(false)
    expect(recyclableTerminal({ ...vm, platform: 'lima' })).toBe(false)
    const removal = (slot: TerminalSlot) =>
      terminalMenuGroups(slot, vi.fn())
        .flat()
        .find((item) => item.key === 'remove')
    expect(removal(vm)?.disabled).toBe(false)
    expect(removal(vm)?.label).toBe('移入回收站')
    expect(removal(running)?.disabled).toBe(true)
  })
  it('真实请求路径带前缀，面板令牌不进入模型请求', async () => {
    const fetch = vi.fn(async (url: string, _opts: RequestInit) => {
      if (url.endsWith('/key'))
        return Response.json({ ok: true, data: { key: 'fixture-key' } })
      return new Response(
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"ok"}}\n\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\ndata: {"type":"message_stop"}\n\n',
        {
          headers: {
            'Content-Type': 'text/event-stream',
            'X-Session-ID': '00000000-0000-4000-8000-000000000001',
          },
        }
      )
    })
    vi.stubGlobal('fetch', fetch)
    await probeTerminal(vm, 'hello', '', new AbortController().signal, () => {})
    const [[keyUrl, keyOpts], [messageUrl, opts]] = fetch.mock.calls
    expect(keyUrl).toBe(base + '/api/panel/terminal-slots/slot1/key')
    expect(new Headers(keyOpts.headers).get('Authorization')).toBe(
      'Bearer session-test'
    )
    expect(messageUrl).toBe('/orbit/v1/messages')
    expect(opts.credentials).toBe('omit')
    expect(new Headers(opts.headers).get('x-api-key')).toBe('fixture-key')
    expect(new Headers(opts.headers).has('Authorization')).toBe(false)
  })
})
