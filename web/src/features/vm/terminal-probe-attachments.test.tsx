import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { probeTerminal } from './terminal-probe'
import { ProbeAttachments } from './terminal-probe-attachments'
import { TerminalProbeCard } from './terminal-probe-card'
import {
  maxProbeFiles,
  planProbeFiles,
  ProbeInputError,
  serializeProbeFiles,
} from './terminal-probe-files'
import {
  probeBody,
  probeProtocols,
  type ProbeProtocol,
} from './terminal-probe-protocol'
import type { TerminalSlot } from './terminal-slots'

const { mount, panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

const session = '00000000-0000-4000-8000-000000000014'
const vm: TerminalSlot = {
  id: 'slot3',
  name: '演示槽',
  model: 'sonnet',
  mode: 'demo',
  cli: null,
  active: 0,
  state: 'ready',
  detail: '',
}
const png =
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
const pdf = '%PDF-1.4\n1 0 obj\n<<>>\nendobj\nstartxref\n9\n%%EOF'
const filename = '样本 "1".pdf'

function image() {
  return new File(
    [Uint8Array.from(atob(png), (c) => c.charCodeAt(0))],
    '样本.png',
    { type: 'image/png' }
  )
}

function documentFile() {
  return new File([pdf], filename, { type: 'application/pdf' })
}

function response(protocol: ProbeProtocol) {
  const frames = {
    messages: [
      { type: 'message_delta', delta: { stop_reason: 'end_turn' } },
      { type: 'message_stop' },
    ],
    'chat/completions': [{ choices: [{ finish_reason: 'stop' }] }, '[DONE]'],
    responses: [
      { type: 'response.completed', response: { status: 'completed' } },
    ],
  }
  const stream = frames[protocol]
    .map(
      (v) => 'data: ' + (typeof v === 'string' ? v : JSON.stringify(v)) + '\n\n'
    )
    .join('')
  return new Response(stream, {
    headers: { 'Content-Type': 'text/event-stream', 'X-Session-ID': session },
  })
}

function send(
  files: File[],
  protocol: ProbeProtocol = 'messages',
  prompt = '',
  signal = new AbortController().signal
) {
  return probeTerminal(vm, prompt, session, signal, vi.fn(), protocol, files)
}

beforeEach(() => {
  vi.stubGlobal('location', {
    hostname: '127.0.0.1',
    origin: 'http://127.0.0.1:8787',
  })
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => (key === tokenKey ? 'admin-fixture' : null),
    setItem: vi.fn(),
  })
  vi.stubGlobal('fetch', vi.fn())
})
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('测试对话附件', () => {
  it('只在演示和原生测试区显示，默认不取密钥或发送附件', () => {
    for (const mode of ['demo', 'native', 'deepseek'] as const) {
      const html = renderToStaticMarkup(
        <QueryClientProvider client={new QueryClient()}>
          <TerminalProbeCard
            vm={{ ...vm, mode }}
            selections={{
              messages: {
                version: 1,
                target: {
                  id: session,
                  model: 'sonnet',
                  max_tokens: 256,
                  name: '会话',
                  path: '/v1/messages',
                },
              },
            }}
          />
        </QueryClientProvider>
      )
      expect(html.includes('选择附件')).toBe(mode !== 'deepseek')
      expect(html.includes('添加附件')).toBe(mode !== 'deepseek')
      if (mode === 'native') expect(html).toContain('识别能力取决于模型')
      if (mode === 'demo') expect(html).toContain('演示只核对传输')
    }
    expect(fetch).not.toHaveBeenCalled()
  })

  it('草稿只展示文件名与大小，渲染与校验都不读取文件内容', () => {
    const file = image()
    const slice = vi.spyOn(file, 'slice')
    const files = [file, documentFile()]
    const plan = planProbeFiles(files)
    expect(plan.entries.every((item) => item.data === '')).toBe(true)
    expect(plan.bytes).toBe(png.length + btoa(pdf).length)
    const html = renderToStaticMarkup(
      <ProbeAttachments
        demo
        files={files}
        disabled={false}
        onChange={vi.fn()}
      />
    )
    expect(html).toContain('待发送附件')
    expect(html).toContain('移除附件 样本.png')
    expect(html).toContain('样本 &quot;1&quot;.pdf')
    expect(html).not.toContain(png)
    expect(html).not.toContain(btoa(pdf))
    expect(slice).not.toHaveBeenCalled()
    expect(localStorage.setItem).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
  })

  it.each(probeProtocols)(
    '%s 按协议编码两份附件和文字，保留原会话和顺序',
    async (protocol) => {
      vi.mocked(fetch)
        .mockResolvedValueOnce(Response.json({ key: 'local-test-key' }))
        .mockResolvedValueOnce(response(protocol))
      const text = '图片和 PDF 里分别写了什么？'
      const reply = await send([image(), documentFile()], protocol, text)
      expect(reply.session).toBe(session)
      expect(reply.result.ok).toBe(true)
      expect(JSON.stringify(reply)).not.toContain(png)
      const calls = vi.mocked(fetch).mock.calls
      expect(calls.map(([url]) => url)).toEqual([
        panelUrl('/api/panel/terminal-slots/slot3/key'),
        mount + '/v1/' + protocol,
      ])
      expect(new Headers(calls[1][1]?.headers).get('X-Session-ID')).toBe(
        session
      )
      const request = JSON.parse(String(calls[1][1]?.body))
      const pngUrl = 'data:image/png;base64,' + png
      const pdfUrl = 'data:application/pdf;base64,' + btoa(pdf)
      const expected = {
        messages: [
          {
            type: 'image',
            source: { type: 'base64', media_type: 'image/png', data: png },
          },
          {
            type: 'document',
            title: filename,
            source: {
              type: 'base64',
              media_type: 'application/pdf',
              data: btoa(pdf),
            },
          },
          { type: 'text', text },
        ],
        'chat/completions': [
          { type: 'image_url', image_url: { url: pngUrl } },
          { type: 'file', file: { filename, file_data: pdfUrl } },
          { type: 'text', text },
        ],
        responses: [
          { type: 'input_image', image_url: pngUrl, detail: 'auto' },
          { type: 'input_file', filename, file_data: pdfUrl },
          { type: 'input_text', text },
        ],
      }
      expect(request[protocol === 'responses' ? 'input' : 'messages']).toEqual([
        { role: 'user', content: expected[protocol] },
      ])
      expect(localStorage.setItem).not.toHaveBeenCalled()
    }
  )

  it.each(probeProtocols)(
    '%s 支持纯附件，不附加占位提示或重发旧附件',
    async (protocol) => {
      for (let i = 0; i < 2; i++)
        vi.mocked(fetch)
          .mockResolvedValueOnce(Response.json({ key: 'local-test-key' }))
          .mockResolvedValueOnce(response(protocol))
      await send([image()], protocol)
      await send([], protocol, '第二轮')
      const calls = vi.mocked(fetch).mock.calls
      const request = JSON.parse(String(calls[1][1]?.body))
      const blocks = (request.messages ?? request.input)[0].content
      expect(blocks).toHaveLength(1)
      expect(blocks[0]).not.toHaveProperty('text')
      expect(JSON.parse(String(calls[3][1]?.body))).toEqual(
        probeBody(protocol, vm.model, '第二轮')
      )
    }
  )

  it('拒绝超量、空文件、错误格式和伪造的内容，任一附件失败都不取 Key', async () => {
    for (const files of [
      Array<File>(maxProbeFiles + 1).fill(image()),
      [new File([], '空文件.pdf')],
      [new File(['contents'], 'note.exe')],
      [new File(['not PDF'], 'note.png', { type: 'application/pdf' })],
      [image(), new File(['not PDF'], 'file.pdf')],
      [new File([pdf], '../file.pdf', { type: 'application/pdf' })],
    ]) {
      await expect(send(files)).rejects.toBeInstanceOf(ProbeInputError)
    }
    expect(fetch).not.toHaveBeenCalled()
  })

  it('按 Base64 和 JSON 字节总量设限，在读取前拒绝超限附件', async () => {
    const file = documentFile()
    const slice = vi.spyOn(file, 'slice')
    Object.defineProperty(file, 'size', { value: 24 * 1024 * 1024 - 32 })
    // 文件编码后仍小于 32 MiB，但加入协议字段后会超出。
    expect(planProbeFiles([file]).bytes).toBeLessThan(32 * 1024 * 1024)
    await expect(send([file], 'responses')).rejects.toThrow('32 MiB')
    await expect(send([file, file])).rejects.toThrow('32 MiB')
    const large = image()
    Object.defineProperty(large, 'size', { value: 7_500_001 })
    await expect(send([large])).rejects.toThrow('7.5 MB')
    expect(slice).not.toHaveBeenCalled()
    expect(fetch).not.toHaveBeenCalled()
  })

  it('跨切片的编码不产生中间填充，字节可完整还原', async () => {
    const input = '%PDF-1.7\n' + 'p'.repeat(384 * 1024 + 1) + '\n%%EOF'
    const file = new File([input], 'document.PDF')
    const slice = vi.spyOn(file, 'slice')
    const actual = await serializeProbeFiles(
      [file],
      new AbortController().signal,
      ([item]) => item.data
    )
    expect(slice).toHaveBeenCalledTimes(2)
    expect(actual).toBe(btoa(input))
  })

  it('读文件时取消，已过期的发送不会访问密钥或模型', async () => {
    const controller = new AbortController()
    const file = documentFile()
    vi.spyOn(file, 'slice').mockImplementation(() => {
      controller.abort()
      return new Blob([pdf])
    })
    await expect(
      send([file], 'messages', '', controller.signal)
    ).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetch).not.toHaveBeenCalled()
  })

  it('取 Key 后取消也不会提交，DeepSeek 禁用附件', async () => {
    const controller = new AbortController()
    vi.mocked(fetch).mockImplementationOnce(async () => {
      controller.abort()
      return Response.json({ key: 'offline-fixture' })
    })
    await expect(
      send([image()], 'responses', '', controller.signal)
    ).rejects.toMatchObject({ name: 'AbortError' })
    await expect(
      probeTerminal(
        { ...vm, mode: 'deepseek' },
        '',
        '',
        new AbortController().signal,
        vi.fn(),
        'messages',
        [image()]
      )
    ).rejects.toThrow('仅支持文本')
    expect(fetch).toHaveBeenCalledTimes(1)
  })

  it('读取错误和上游拒绝不会带出私人路径或响应正文，不自动重试', async () => {
    const file = image()
    vi.spyOn(file, 'slice').mockImplementation(() => {
      throw new Error('/private/example.png')
    })
    await expect(send([file])).rejects.toThrow(
      '无法读取附件，请重新选择本机文件。'
    )
    vi.mocked(fetch)
      .mockResolvedValueOnce(Response.json({ key: 'local-test-key' }))
      .mockResolvedValueOnce(new Response('private error', { status: 413 }))
    await expect(send([image()])).rejects.toThrow(
      '请求过大，请缩小附件。草稿已保留。'
    )
    expect(fetch).toHaveBeenCalledTimes(2)
  })
})
