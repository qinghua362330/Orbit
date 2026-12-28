import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { probeTerminal } from './terminal-probe'
import { TerminalProbeCard } from './terminal-probe-card'
import type { TerminalSlot } from './terminal-slots'
import { TestChatResultCard } from './test-chat-result-card'

const { linux, mount, panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

const session = '00000000-0000-4000-8000-000000000001'
const vm: TerminalSlot = {
  id: 'slot2',
  name: '测试',
  model: 'sonnet',
  mode: 'demo',
  cli: null,
  active: 0,
  state: 'ready',
  detail: '',
}

function local(origin = 'http://localhost:8787') {
  vi.stubGlobal('location', { hostname: new URL(origin).hostname, origin })
  vi.stubGlobal('localStorage', {
    getItem: (name: string) => (name === tokenKey ? 'fixture-admin' : null),
  })
}

function response(id: string, complete = true) {
  const lines = [
    {
      type: 'message_start',
      message: { usage: { input_tokens: 5, output_tokens: 1 } },
    },
    {
      type: 'content_block_delta',
      delta: { type: 'text_delta', text: '你好' },
    },
    { type: 'content_block_delta', delta: { type: 'text_delta', text: '！' } },
    {
      type: 'message_delta',
      delta: { stop_reason: 'end_turn' },
      usage: { output_tokens: 3 },
    },
    ...(complete ? [{ type: 'message_stop' }] : []),
  ]
    .map((event) => 'data: ' + JSON.stringify(event) + '\r\n\r\n')
    .join('')
  const bytes = new TextEncoder().encode(lines)
  return new Response(
    new ReadableStream({
      start(controller) {
        for (const byte of bytes) controller.enqueue(new Uint8Array([byte]))
        controller.close()
      },
    }),
    {
      headers: {
        'Content-Type': 'text/event-stream; charset=utf-8',
        'X-Session-ID': id,
      },
    }
  )
}

function fixture() {
  return Response.json({ ok: true, data: { key: 'offline-fixture' } })
}

afterEach(() => vi.unstubAllGlobals())

describe('测试对话', () => {
  it('流式结果只展示有效回执，没有阶段日志时不推断请求被拒', async () => {
    local()
    const receipt = 'req_' + 'a'.repeat(32)
    for (const header of [receipt, 'untrusted-value', null]) {
      const stream = response(session)
      if (header) stream.headers.set('X-Request-ID', header)
      vi.stubGlobal(
        'fetch',
        vi.fn().mockResolvedValueOnce(fixture()).mockResolvedValueOnce(stream)
      )
      const { result } = await probeTerminal(
        vm,
        '一',
        '',
        new AbortController().signal,
        vi.fn()
      )
      expect(result.request_id).toBe(header === receipt ? receipt : undefined)
      const html = renderToStaticMarkup(
        <QueryClientProvider client={new QueryClient()}>
          <TestChatResultCard result={result} running={false} />
        </QueryClientProvider>
      )
      expect(html).toContain('成功')
      expect(html).not.toContain('被拒')
      expect(html).not.toContain('执行日志')
      expect(html).not.toContain('untrusted-value')
      expect(html.includes('复制请求 ID')).toBe(header === receipt)
      expect(html.includes(receipt)).toBe(header === receipt)
    }
  })
  it('保留原面板真实的阶段日志', () => {
    const html = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <TestChatResultCard
          result={{
            ok: false,
            duration_ms: 4,
            log: [
              {
                at: '2026-01-02T00:00:00Z',
                level: 'error',
                message: '失败 测试中断',
              },
            ],
          }}
          running={false}
        />
      </QueryClientProvider>
    )
    expect(html).toContain('执行日志')
    expect(html).toContain('失败 测试中断')
  })
  it('仅演示模式自动展开，不自动取密钥或发消息', () => {
    local()
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    for (const mode of ['native', 'deepseek', 'demo'] as const) {
      const html = renderToStaticMarkup(
        <QueryClientProvider client={new QueryClient()}>
          <TerminalProbeCard vm={{ ...vm, mode }} />
        </QueryClientProvider>
      )
      if (mode === 'demo') expect(html).toContain('<textarea')
      else {
        expect(html).toContain('可能产生费用')
        expect(html).not.toContain('<textarea')
      }
    }
    expect(fetch).not.toHaveBeenCalled()
  })
  it('选中历史会话只展开输入框，点击发送才使用原模型、预算和 ID', async () => {
    local()
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(fixture())
      .mockResolvedValueOnce(response(session))
    vi.stubGlobal('fetch', fetch)
    const target = {
      id: session,
      path: '/v1/messages',
      name: '历史会话',
      model: 'haiku',
      max_tokens: 512,
    }
    const html = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <TerminalProbeCard
          vm={{ ...vm, mode: 'native' }}
          selections={{ messages: { version: 1, target } }}
        />
      </QueryClientProvider>
    )
    for (const label of [
      '接续会话',
      '历史会话',
      session,
      '新对话',
      '发送（可能计费）',
      '输入下一条消息',
    ])
      expect(html).toContain(label)
    expect(fetch).not.toHaveBeenCalled()
    await probeTerminal(
      { id: vm.id, model: target.model, max_tokens: target.max_tokens },
      '继续',
      target.id,
      new AbortController().signal,
      vi.fn()
    )
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      panelUrl('/api/panel/terminal-slots/slot2/key'),
      mount + '/v1/messages',
    ])
    const request = fetch.mock.calls[1][1]!
    expect(new Headers(request.headers).get('X-Session-ID')).toBe(session)
    expect(JSON.parse(String(request.body))).toEqual({
      model: 'haiku',
      max_tokens: 512,
      stream: true,
      messages: [{ role: 'user', content: '继续' }],
    })
  })
  it('同源取 Key 后调用用户接口，仅后续消息携带会话 ID，逐块解码中文', async () => {
    local(linux ? 'https://panel.example' : undefined)
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(fixture())
      .mockResolvedValueOnce(response(session))
      .mockResolvedValueOnce(fixture())
      .mockResolvedValueOnce(response(session))
    vi.stubGlobal('fetch', fetch)
    const update = vi.fn()
    const signal = new AbortController().signal
    const first = await probeTerminal(vm, '一', '', signal, update)
    expect(first.session).toBe(session)
    expect(first.result.text).toBe('你好！')
    expect(first.result.usage).toEqual({ input_tokens: 5, output_tokens: 3 })
    expect(update.mock.calls.map(([text]) => text)).toEqual(['你好', '你好！'])
    const second = await probeTerminal(vm, '二', first.session, signal, update)
    expect(JSON.stringify(second)).not.toContain('offline-fixture')
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      panelUrl('/api/panel/terminal-slots/slot2/key'),
      mount + '/v1/messages',
      panelUrl('/api/panel/terminal-slots/slot2/key'),
      mount + '/v1/messages',
    ])
    for (const index of [0, 2]) {
      const request = fetch.mock.calls[index][1]!
      expect(request).toMatchObject({
        credentials: 'include',
        mode: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
      })
      const headers = new Headers(request.headers)
      expect(headers.get('Authorization')).toBe('Bearer fixture-admin')
      expect(headers.has('x-api-key')).toBe(false)
    }
    for (const index of [1, 3]) {
      const request = fetch.mock.calls[index][1]!
      expect(request).toMatchObject({
        method: 'POST',
        mode: 'same-origin',
        cache: 'no-store',
        credentials: 'omit',
        redirect: 'error',
        referrerPolicy: 'same-origin',
      })
      const headers = new Headers(request.headers)
      expect(headers.get('Authorization')).toBeNull()
      expect(headers.get('x-api-key')).toBe('offline-fixture')
      expect(headers.get('X-Session-ID')).toBe(index === 1 ? null : session)
      expect(JSON.parse(String(request.body))).toMatchObject({
        stream: true,
        model: vm.model,
        messages: [{ role: 'user', content: index === 1 ? '一' : '二' }],
      })
    }
  })
  it('拒绝不受支持的来源、串会话或不完整的响应，不自动重试', async () => {
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(fixture())
      .mockResolvedValueOnce(response(session))
      .mockResolvedValueOnce(fixture())
      .mockResolvedValueOnce(response(session, false))
    vi.stubGlobal('fetch', fetch)
    const run = (sid = '') =>
      probeTerminal(vm, '一', sid, new AbortController().signal, vi.fn())
    local(linux ? 'http://example.com' : 'https://example.com')
    await expect(run()).rejects.toThrow(
      linux ? '请从同源 HTTPS 面板发起测试' : '仅支持本机同源测试'
    )
    expect(fetch).not.toHaveBeenCalled()
    local()
    await expect(run(session.replace(/1$/, '2'))).rejects.toThrow(
      '无法确认会话'
    )
    await expect(run()).rejects.toThrow('响应中断')
    expect(fetch).toHaveBeenCalledTimes(4)
  })
})
