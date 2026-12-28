import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { probeTerminal } from './terminal-probe'
import { TerminalProbeCard } from './terminal-probe-card'
import {
  checkProbeUsage,
  probeBody,
  probeProtocols,
  type ProbeProtocol,
} from './terminal-probe-protocol'
import { TerminalApi } from './terminal-slot-details'
import type { TerminalSlot } from './terminal-slots'

const { mount, panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

vi.mock('@tanstack/react-router', async (original) => ({
  ...(await original<typeof import('@tanstack/react-router')>()),
  Link: ({ children }: { children: ReactNode }) => <span>{children}</span>,
}))

const session = '00000000-0000-4000-8000-000000000009'
const receipt = 'req_' + 'f1'.repeat(16)
const vm: TerminalSlot = {
  id: 'slot7',
  name: '离线测试',
  model: 'sonnet',
  mode: 'demo',
  cli: null,
  active: 0,
  state: 'ready',
  detail: '',
}
const ledger = {
  request_id: receipt,
  route: '/v1/messages',
  status: 'ok' as const,
  input_tokens: 8,
  cache_read_input_tokens: 12,
  cache_creation_input_tokens: 9,
  output_tokens: 5,
  total_tokens: 34,
  first_ms: 10,
  elapsed_ms: 50,
  created_ms: 1,
}
const openAiUsage = {
  input_tokens: 29,
  cache_read_input_tokens: 12,
  output_tokens: 5,
  total_tokens: 34,
}
function chat(content: string, finish_reason: string | null = null) {
  return {
    object: 'chat.completion.chunk',
    choices: [{ index: 0, delta: { content }, finish_reason }],
  }
}

const chatFrames = [
  chat(''),
  chat('你好'),
  chat('！'),
  chat('', 'stop'),
  {
    choices: [],
    usage: {
      prompt_tokens: 29,
      completion_tokens: 5,
      total_tokens: 34,
      prompt_tokens_details: { cached_tokens: 12 },
    },
  },
  '[DONE]',
]
const responseFrames = [
  { type: 'response.created', response: { status: 'in_progress' } },
  { type: 'response.output_text.delta', delta: '你好' },
  { type: 'response.output_text.delta', delta: '！' },
  { type: 'response.output_text.done', text: '你好！' },
  {
    type: 'response.completed',
    response: {
      status: 'completed',
      usage: {
        input_tokens: 29,
        output_tokens: 5,
        total_tokens: 34,
        input_tokens_details: { cached_tokens: 12 },
      },
    },
  },
]

function stream(frames: unknown[]) {
  const lines = frames
    .map((frame) => {
      const label =
        frame && typeof frame === 'object' && 'type' in frame
          ? 'event: ' + frame.type + '\r\n'
          : ''
      return (
        label +
        'data: ' +
        (typeof frame === 'string' ? frame : JSON.stringify(frame)) +
        '\r\n\r\n'
      )
    })
    .join(': keep-alive\r\n\r\n')
  const bytes = new TextEncoder().encode(lines)
  return new Response(
    new ReadableStream({
      start(controller) {
        for (let i = 0; i < bytes.length; i += 2)
          controller.enqueue(bytes.subarray(i, i + 2))
        controller.close()
      },
    }),
    {
      headers: {
        'Content-Type': 'text/event-stream',
        'X-Session-ID': session,
        'X-Request-ID': receipt,
      },
    }
  )
}

function mocks(...replies: unknown[][]) {
  const fetch = vi.fn<typeof globalThis.fetch>()
  for (const frames of replies) {
    fetch
      .mockResolvedValueOnce(Response.json({ key: 'local-key-fixture' }))
      .mockResolvedValueOnce(stream(frames))
  }
  vi.stubGlobal('fetch', fetch)
  return fetch
}

function run(protocol: ProbeProtocol, previous = '', update = vi.fn()) {
  return probeTerminal(
    vm,
    previous ? '二' : '一',
    previous,
    new AbortController().signal,
    update,
    protocol
  )
}

beforeEach(() => {
  vi.stubGlobal('location', {
    hostname: '127.0.0.1',
    origin: 'http://127.0.0.1:8787',
  })
  vi.stubGlobal('localStorage', {
    getItem: (name: string) => (name === tokenKey ? 'admin-fixture' : null),
  })
})
afterEach(() => vi.unstubAllGlobals())

describe('三种终端协议的手动测试', () => {
  it.each(probeProtocols)(
    '%s 的输入区只展示本协议的历史、输出上限和会话 ID',
    (protocol) => {
      const fetch = mocks()
      const selections = Object.fromEntries(
        probeProtocols.map(([route], index) => [
          route,
          {
            version: 1,
            target: {
              path: '/v1/' + route,
              id: session.replace(/9$/, String(index + 1)),
              model: 'haiku',
              max_tokens: 256 + index,
              name: '历史-' + route,
            },
          },
        ])
      )
      const html = renderToStaticMarkup(
        <QueryClientProvider client={new QueryClient()}>
          <TerminalProbeCard
            vm={vm}
            protocol={protocol}
            selections={selections}
          />
        </QueryClientProvider>
      )
      expect(html.match(/<textarea/g)).toHaveLength(1)
      expect(html).toContain('/v1/' + protocol)
      for (const [path, { target }] of Object.entries(selections)) {
        expect(html.includes(target.name)).toBe(protocol === path)
        expect(html.includes(target.id)).toBe(protocol === path)
        expect(html.includes('输出上限 ' + target.max_tokens + ' Token')).toBe(
          protocol === path
        )
      }
      expect(fetch).not.toHaveBeenCalled()
    }
  )

  it('空目录不给新会话提供示例，读取失败时保留默认模型与手动刷新', () => {
    const fetch = mocks()
    const render = (error: boolean) =>
      renderToStaticMarkup(
        <TerminalApi
          vm={{ ...vm, mode: 'native', model: error ? 'sonnet' : '' }}
          models={error ? undefined : []}
          modelError={error}
          onModel={vi.fn()}
          onRefresh={vi.fn()}
          route='messages'
          onRoute={vi.fn()}
          sending={false}
          onDraft={vi.fn()}
          selections={{}}
          onSending={vi.fn()}
          onReset={vi.fn()}
        />
      )
    const empty = render(false)
    expect(empty).toContain('此 Key 暂无可用模型')
    expect(empty).toContain('刷新模型列表')
    expect(empty).not.toContain('复制请求示例')
    expect(empty).not.toContain('复制本机接入命令')
    expect(empty).not.toContain('sonnet')
    const failed = render(true)
    expect(failed).toContain('暂时无法读取模型列表')
    expect(failed).toContain('刷新模型列表')
    expect(failed).toContain('复制请求示例')
    expect(failed.replace(/&quot;/g, '"')).toContain(
      JSON.stringify(probeBody('messages', 'sonnet', '你好'))
    )
    expect(fetch).not.toHaveBeenCalled()
  })
  it('刷新到空清单时保留原会话和模型，禁止开启新对话', () => {
    const native = { ...vm, mode: 'native' as const, model: '' }
    const target = {
      id: session,
      path: '/v1/messages',
      name: '上次会话',
      model: 'claude-opus-5-6',
      max_tokens: 256,
    }
    const html = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <TerminalProbeCard
          vm={native}
          selections={{ messages: { target, version: 1 } }}
        />
      </QueryClientProvider>
    )
    expect(html).toContain(target.model)
    expect(html).toContain(target.id)
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*><span[^>]*>新对话/)
    expect(renderToStaticMarkup(<TerminalProbeCard vm={native} />)).toBe('')
  })

  it.each(probeProtocols)(
    '%s 在原生槽的接口页显示选中型号，并使用相同完整 ID 生成请求示例',
    (route) => {
      const fetch = mocks()
      const model = 'claude-opus-5-6'
      const html = renderToStaticMarkup(
        <TerminalApi
          vm={{ ...vm, mode: 'native', model }}
          models={['claude-sonnet-5-6', model]}
          onModel={vi.fn()}
          onRefresh={vi.fn()}
          route={route}
          onRoute={vi.fn()}
          sending
          onDraft={vi.fn()}
          selections={{}}
          onSending={vi.fn()}
          onReset={vi.fn()}
        />
      )
      expect(html).toContain('新对话模型')
      expect(html).toContain('刷新模型列表')
      expect(html).toMatch(/<button[^>]*role="combobox"[^>]*disabled=""/)
      expect(html.replace(/&quot;/g, '"')).toContain(
        JSON.stringify(probeBody(route, model, '你好'))
      )
      expect(html).not.toContain('local-key-fixture')
      expect(fetch).not.toHaveBeenCalled()
    }
  )

  it.each(probeProtocols)(
    '%s 的示例与发送协议一致，发送中锁定页签',
    (route) => {
      const fetch = mocks()
      const html = renderToStaticMarkup(
        <TerminalApi
          vm={{ ...vm, state: 'stopped' }}
          route={route}
          onRoute={vi.fn()}
          sending
          onDraft={vi.fn()}
          selections={{}}
          onSending={vi.fn()}
          onReset={vi.fn()}
        />
      )
      expect(
        html.match(/<button[^>]*role="tab"[^>]*disabled=""/g)
      ).toHaveLength(3)
      expect(html).toContain(location.origin + mount + '/v1/' + route)
      expect(html.replace(/&quot;/g, '"')).toContain(
        JSON.stringify(probeBody(route, vm.model, '你好'))
      )
      expect(html.includes('Authorization: Bearer')).toBe(route !== 'messages')
      expect(fetch).not.toHaveBeenCalled()
    }
  )

  it.each(['chat/completions', 'responses'] as const)(
    '%s 的历史接续保留原模型、预算和 UUID，禁止不合规 ID',
    async (protocol) => {
      const fetch = mocks(
        protocol === 'responses' ? responseFrames : chatFrames
      )
      const runWithId = (id: string) =>
        probeTerminal(
          { ...vm, model: 'haiku', max_tokens: 513 },
          '续聊',
          id,
          new AbortController().signal,
          vi.fn(),
          protocol
        )
      await expect(runWithId('0'.repeat(36))).rejects.toThrow('会话无效')
      expect(fetch).not.toHaveBeenCalled()
      const reply = await runWithId(session)
      expect(reply.session).toBe(session)
      const [path, request] = fetch.mock.calls[1]
      expect(path).toBe(mount + '/v1/' + protocol)
      expect(new Headers(request?.headers).get('X-Session-ID')).toBe(session)
      expect(JSON.parse(String(request?.body))).toMatchObject({
        model: 'haiku',
        ...(protocol === 'responses'
          ? { max_output_tokens: 513, input: '续聊' }
          : { max_tokens: 513, messages: [{ role: 'user', content: '续聊' }] }),
      })
    }
  )

  it.each(['chat/completions', 'responses'] as const)(
    '%s 流式续聊按协议发送和核对用量',
    async (protocol) => {
      const frames = protocol === 'responses' ? responseFrames : chatFrames
      const fetch = mocks(frames, frames)
      const update = vi.fn()
      const first = await run(protocol, '', update)
      expect(update.mock.calls.map(([text]) => text)).toEqual([
        '你好',
        '你好！',
      ])
      expect(first.session).toBe(session)
      expect(first.result).toMatchObject({
        text: '你好！',
        request_id: receipt,
        usage: openAiUsage,
        stop_reason: protocol === 'responses' ? 'completed' : 'stop',
      })
      expect(first.result.usage).not.toHaveProperty(
        'cache_creation_input_tokens'
      )
      expect(JSON.stringify(first)).not.toContain('local-key-fixture')
      expect(
        checkProbeUsage(protocol, receipt, first.result.usage, {
          ...ledger,
          route: '/v1/' + protocol,
        })
      ).toBe('单笔用量已核对')
      await run(protocol, first.session)
      expect(fetch.mock.calls.map(([url]) => url)).toEqual([
        panelUrl('/api/panel/terminal-slots/slot7/key'),
        mount + '/v1/' + protocol,
        panelUrl('/api/panel/terminal-slots/slot7/key'),
        mount + '/v1/' + protocol,
      ])
      for (const index of [1, 3]) {
        const request = fetch.mock.calls[index][1]!
        const headers = new Headers(request.headers)
        expect(request).toMatchObject({
          credentials: 'omit',
          mode: 'same-origin',
          redirect: 'error',
          method: 'POST',
        })
        expect(headers.get('Authorization')).toBe('Bearer local-key-fixture')
        expect(headers.get('anthropic-version')).toBeNull()
        expect(headers.get('x-api-key')).toBeNull()
        expect(headers.get('X-Session-ID')).toBe(index === 1 ? null : session)
        const value = index === 1 ? '一' : '二'
        const expected =
          protocol === 'responses'
            ? { input: value, max_output_tokens: 4096 }
            : {
                messages: [{ role: 'user', content: value }],
                max_tokens: 4096,
                stream_options: { include_usage: true },
              }
        expect(JSON.parse(String(request.body))).toEqual({
          model: vm.model,
          stream: true,
          ...expected,
        })
      }
    }
  )

  it('Responses 明确给出输出长度上限时保留已生成文本，不推测缺失用量', async () => {
    const fetch = mocks([
      ...responseFrames.slice(0, -1),
      {
        type: 'response.incomplete',
        response: {
          status: 'incomplete',
          incomplete_details: { reason: 'max_output_tokens' },
        },
      },
    ])
    const { result } = await run('responses')
    expect(result).toMatchObject({
      text: '你好！',
      stop_reason: 'max_output_tokens',
    })
    expect(result.usage).toEqual({})
    expect(fetch).toHaveBeenCalledTimes(2)
  })

  it('拒绝中断、错误和错协议流，仍能根据响应头查账，绝不重试', async () => {
    const cases: [ProbeProtocol, unknown[]][] = [
      ['chat/completions', chatFrames.slice(0, -1)],
      ['chat/completions', [chat('前半段'), '[DONE]']],
      ['chat/completions', [{ error: { message: 'private' } }, '[DONE]']],
      [
        'responses',
        [
          {
            type: 'response.failed',
            response: { error: { message: 'private' } },
          },
        ],
      ],
      ['responses', chatFrames],
      ['messages', responseFrames],
    ]
    for (const [path, frames] of cases) {
      const fetch = mocks(frames)
      await expect(run(path)).rejects.toMatchObject({
        session,
        receipt,
        message: '流式响应中断，结果未确认。',
      })
      expect(fetch).toHaveBeenCalledTimes(2)
    }
  })

  it('核对时正确区分未缓存输入、缓存读写，拒绝错行、缺失和错账', () => {
    const usage = {
      input_tokens: 8,
      output_tokens: 5,
      cache_read_input_tokens: 12,
      cache_creation_input_tokens: 9,
    }
    expect(checkProbeUsage('messages', receipt, usage, ledger)).toBe(
      '单笔用量已核对'
    )
    expect(checkProbeUsage('messages', receipt, openAiUsage, ledger)).toContain(
      '不一致'
    )
    expect(
      checkProbeUsage('messages', receipt, usage, {
        ...ledger,
        request_id: 'other',
      })
    ).toContain('未找到')
    expect(
      checkProbeUsage('messages', receipt, usage, {
        ...ledger,
        input_tokens: null,
      })
    ).toContain('不完整')
    expect(
      checkProbeUsage('responses', receipt, openAiUsage, ledger)
    ).toContain('未找到')
    expect(
      checkProbeUsage(
        'responses',
        receipt,
        { ...openAiUsage, total_tokens: 35 },
        { ...ledger, route: '/v1/responses' }
      )
    ).toContain('不一致')
  })
})
