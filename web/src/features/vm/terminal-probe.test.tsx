import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { probeTerminal } from './terminal-probe'
import { TerminalProbeCard } from './terminal-probe-card'
import { ProbeFailure } from './terminal-probe-errors'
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

describe('本槽临时 Key 校验', () => {
  const key = 'synthetic-temporary-key'
  const run = (signal = new AbortController().signal, supplied = key) =>
    probeTerminal(
      { ...vm, mode: 'native' },
      '测试草稿',
      session,
      signal,
      vi.fn(),
      'messages',
      [],
      supplied
    )

  it('只向同源运行时提交临时 Key，匹配后才发送本轮消息和会话 ID', async () => {
    local(linux ? 'https://panel.example' : undefined)
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(
        Response.json({ id: vm.id, state: 'ready', extra: 'untrusted' })
      )
      .mockResolvedValueOnce(response(session))
    vi.stubGlobal('fetch', fetch)
    const value = await run()
    expect(value.result.text).toBe('你好！')
    expect(JSON.stringify(value)).not.toMatch(
      /synthetic-temporary-key|untrusted/
    )
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      mount + '/v1/runtime',
      mount + '/v1/messages',
    ])
    const [, check] = fetch.mock.calls[0]
    const [, sent] = fetch.mock.calls[1]
    for (const init of [check, sent]) {
      expect(init).toMatchObject({
        mode: 'same-origin',
        cache: 'no-store',
        redirect: 'error',
        credentials: 'omit',
        referrerPolicy: 'no-referrer',
      })
      expect(new Headers(init?.headers).get('x-api-key')).toBe(key)
      expect(new Headers(init?.headers).get('Authorization')).toBeNull()
    }
    expect(check?.method).toBe('GET')
    expect(check?.body).toBeUndefined()
    expect(new Headers(check?.headers).get('X-Session-ID')).toBeNull()
    expect(sent?.method).toBe('POST')
    expect(new Headers(sent?.headers).get('X-Session-ID')).toBe(session)
    expect(String(sent?.body)).toContain('测试草稿')
    expect(String(sent?.body)).not.toContain(key)
  })
  it.each([
    { id: 'slot3', state: 'ready' },
    { id: vm.id, state: 'booting' },
    { id: vm.id, state: 'stopped' },
    { id: vm.id },
    { state: 'empty' },
    { data: { id: vm.id, state: 'ready' } },
    { id: vm.id, state: 'ready', oversized: 'x'.repeat(32_768) },
  ])('运行时无法确认当前槽时只预检，不发消息（第 %# 项）', async (info) => {
    local()
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValue(Response.json(info))
    vi.stubGlobal('fetch', fetch)
    await expect(run()).rejects.toMatchObject({
      stage: 'runtime',
      uncertain: false,
    })
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(fetch.mock.calls[0][0]).toBe(mount + '/v1/runtime')
    expect(fetch.mock.calls[0][1]?.body).toBeUndefined()
  })
  it('拒绝异源、远程 HTTP、损坏的 Key 和预检期间的来源变更', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>()
    vi.stubGlobal('fetch', fetch)
    local('http://panel.example')
    await expect(run()).rejects.toThrow('同源')
    local()
    for (const bad of ['x\r\ny', 'abc def', 'x'.repeat(513)])
      await expect(run(undefined, bad)).rejects.toThrow('格式无效')
    expect(fetch).not.toHaveBeenCalled()
    fetch.mockImplementationOnce(async () => {
      local('http://localhost:7777')
      return Response.json({ id: vm.id, state: 'ready' })
    })
    await expect(run()).rejects.toThrow('面板连接已变更')
    expect(fetch).toHaveBeenCalledTimes(1)
  })
  it('校验期间离开页面，即使迟到响应匹配也不再发送', async () => {
    local()
    const controller = new AbortController()
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockImplementationOnce(async () => {
        controller.abort()
        return Response.json({ id: vm.id, state: 'ready' })
      })
    vi.stubGlobal('fetch', fetch)
    await expect(run(controller.signal)).rejects.toMatchObject({
      name: 'AbortError',
    })
    expect(fetch).toHaveBeenCalledTimes(1)
  })
  it('临时 Key 授权失败不退回面板会话，不重试', async () => {
    local()
    const fetch = vi.fn().mockResolvedValueOnce(
      Response.json(
        {
          error: { code: 'api_key_expired', message: key },
        },
        { status: 403 }
      )
    )
    vi.stubGlobal('fetch', fetch)
    await expect(run()).rejects.toMatchObject({
      stage: 'runtime',
      status: 403,
      code: 'api_key_expired',
      uncertain: false,
      message: expect.stringContaining('已过期'),
    })
    expect(fetch).toHaveBeenCalledTimes(1)
  })
})

describe('测试失败只返回固定诊断和受信请求 ID', () => {
  const run = () =>
    probeTerminal(vm, '一', '', new AbortController().signal, vi.fn())
  const receipt = 'req_' + 'b'.repeat(32)
  it.each([
    ['409', '会话冲突'],
    ['403', '是否暂停接单'],
    ['terminal_dispatch_paused', '槽位已暂停接单'],
    ['terminal_proxy_unavailable', '同步出口'],
    ['raw-private-code', '模型未正常完成'],
  ])(
    'HTTP 200 之后的流内失败 %s 保留回执和阶段，不伪造 HTTP 状态',
    async (code, hint) => {
      local()
      const data = JSON.stringify({
        type: 'error',
        error: { code, message: 'private-text' },
      })
      const fetch = vi
        .fn()
        .mockResolvedValueOnce(fixture())
        .mockResolvedValueOnce(
          new Response('event: error\ndata: ' + data + '\n\n', {
            headers: {
              'Content-Type': 'text/event-stream',
              'X-Request-ID': receipt,
              'X-Session-ID': session,
            },
          })
        )
      vi.stubGlobal('fetch', fetch)
      const error = await run().catch((e: unknown) => e)
      expect(error).toMatchObject({
        session,
        receipt,
        diagnostic: { message: expect.stringContaining(hint) },
      })
      expect(error).not.toHaveProperty('status')
      expect(JSON.stringify(error)).not.toMatch(/private-text|raw-private-code/)
      expect(fetch).toHaveBeenCalledTimes(2)
    }
  )
  it.each([
    [503, 'terminal_proxy_unavailable', '同步出口'],
    [403, 'terminal_dispatch_paused', '槽位已暂停接单'],
    [403, 'api_key_expired', '已过期'],
    [403, 'api_key_disabled', '已停用'],
    [401, 'authentication_error', '身份验证失败'],
    [429, 'terminal_queue_timeout', '排队超时'],
    [429, 'concurrency_limit_exceeded', '并发已满'],
    [400, 'invalid_request_error', '未通过校验'],
    [409, '409', '会话冲突'],
  ] as const)(
    'HTTP %i 报错 %s 有明确处理建议，不重试',
    async (status, code, hint) => {
      local()
      // A pause rejects before the model turn and has no usage receipt.
      const preclaim = code === 'terminal_dispatch_paused'
      const requestId = preclaim ? receipt.replace('req_', 'pre_') : receipt
      const fetch = vi
        .fn()
        .mockResolvedValueOnce(fixture())
        .mockResolvedValueOnce(
          Response.json(
            { error: { code, message: 'secret-value' } },
            { status, headers: { 'X-Request-ID': requestId } }
          )
        )
      vi.stubGlobal('fetch', fetch)
      const error = await run().catch((e: unknown) => e)
      expect(error).toBeInstanceOf(ProbeFailure)
      expect(error).toMatchObject({
        stage: 'message',
        status,
        receipt: preclaim ? undefined : receipt,
        uncertain: false,
        code: status === 409 ? undefined : code,
        message: expect.stringContaining(hint),
      })
      expect(String(error) + JSON.stringify(error)).not.toMatch(
        /secret-value|offline-fixture/
      )
      expect(fetch).toHaveBeenCalledTimes(2)
    }
  )
  it('旧节点的通用 403 提示检查接单和 Key 权限，不认定已暂停', () => {
    const error = new ProbeFailure('message', 403, '403')
    expect(error.code).toBeUndefined()
    expect(error.message).toContain('权限')
    expect(error.message).toContain('是否暂停接单')
    expect(error.message).not.toContain('槽位已暂停接单')
    for (const failure of [
      new ProbeFailure('message', 401, 'terminal_dispatch_paused'),
      new ProbeFailure('key', 403, 'terminal_dispatch_paused'),
      new ProbeFailure('runtime', 403, 'unknown'),
    ]) {
      expect(failure.code).toBeUndefined()
      expect(failure.message).not.toContain('暂停接单')
    }
  })
  it.each([
    ['private-error', receipt + 'x'],
    ['__proto__', receipt.toUpperCase()],
    ['api_key_expired', 'req_short'],
    ['toString', receipt + ', ' + receipt],
  ])(
    '禁止展示未知、伪造或状态不符的错误码与回执（第 %# 项）',
    async (code, id) => {
      local()
      const fetch = vi
        .fn()
        .mockResolvedValueOnce(fixture())
        .mockResolvedValueOnce(
          Response.json(
            { request_id: receipt, error: { message: 'secret', code } },
            { status: 502, headers: { 'X-Request-ID': id } }
          )
        )
      vi.stubGlobal('fetch', fetch)
      const error = await run().catch((e: unknown) => e)
      expect(error).toMatchObject({
        stage: 'message',
        status: 502,
        uncertain: true,
        code: undefined,
        receipt: undefined,
      })
      expect(String(error) + JSON.stringify(error)).not.toMatch(
        /secret|private-error|api_key_expired|req_|__proto__/
      )
      expect(fetch).toHaveBeenCalledTimes(2)
    }
  )
  it('面板 404 只提示归属和临时输入，不调用模型，不泄露原错误', async () => {
    local()
    const fetch = vi.fn().mockResolvedValueOnce(
      Response.json(
        {
          error: { message: 'secret', code: 'key_not_found' },
        },
        { status: 404 }
      )
    )
    vi.stubGlobal('fetch', fetch)
    const error = await run().catch((e: unknown) => e)
    expect(error).toMatchObject({
      stage: 'key',
      status: 404,
      uncertain: false,
      message: expect.stringContaining('可临时输入本槽 Key'),
    })
    expect(String(error) + JSON.stringify(error)).not.toContain('secret')
    expect(fetch).toHaveBeenCalledTimes(1)
  })
})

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
