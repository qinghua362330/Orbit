import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  probeTarget,
  readSessionPage,
  resumeReason,
  sessionPage,
  updateSelection,
} from './terminal-history'
import { probeProtocols } from './terminal-probe-protocol'
import { TerminalSessionList } from './terminal-session-list'
import type { TerminalSession } from './terminal-summary'

const clicks = vi.hoisted(() => new Map<string, () => void>())
vi.mock('@/components/ui/button', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/ui/button')>()
  return {
    ...actual,
    Button: (props: React.ComponentProps<typeof actual.Button>) => {
      const name = props['aria-label']
      if (name && !props.disabled && props.onClick)
        clicks.set(name, props.onClick as () => void)
      return createElement(actual.Button, props)
    },
  }
})

const saved = {
  id: '00000000-0000-4000-8000-000000000001',
  name: '上次调试',
  model: 'haiku',
  turns: 3,
  last_use_ms: 1500,
  state: 'archived',
  warm: false,
  pid: null,
  path: '/v1/messages',
  max_tokens: 512,
  can_resume_probe: true,
  saved: true,
  resume_count: 2,
  prompt: 'private prompt',
}

afterEach(() => {
  clicks.clear()
  vi.unstubAllGlobals()
})

describe('历史会话', () => {
  it.each(probeProtocols)(
    '接续明确支持的 %s 会话，只传必要参数且不触发服务请求',
    (protocol, label) => {
      const fetch = vi.fn()
      const onResume = vi.fn()
      vi.stubGlobal('fetch', fetch)
      const path = '/v1/' + protocol
      const html = renderToStaticMarkup(
        <TerminalSessionList
          sessions={[{ ...saved, path }]}
          onResume={onResume}
        />
      )
      expect(html).toContain(label)
      expect(html).toContain('已保存，可恢复')
      expect(html).toContain('恢复 2 次')
      expect(html).not.toContain('private prompt')
      expect(onResume).not.toHaveBeenCalled()
      clicks.get('继续对话 上次调试')?.()
      expect(onResume).toHaveBeenCalledWith({
        id: saved.id,
        name: saved.name,
        model: saved.model,
        max_tokens: 512,
        path,
      })
      expect(fetch).not.toHaveBeenCalled()
    }
  )
  it('切换历史和新建对话只替换所属协议，禁止跨协议套用 ID', () => {
    const msg = probeTarget(saved)!
    const chat = probeTarget({
      ...saved,
      id: saved.id.replace(/1$/, '2'),
      path: '/v1/chat/completions',
    })!
    const first = updateSelection({}, 'messages', msg)
    const second = updateSelection(first, 'chat/completions', chat)
    expect(second.messages).toBe(first.messages)
    expect(updateSelection(second, 'responses', chat)).toBe(second)
    const replaced = updateSelection(second, 'chat/completions', chat)
    expect(replaced['chat/completions']?.version).toBe(2)
    expect(replaced.messages).toBe(first.messages)
    const reset = updateSelection(replaced, 'messages')
    expect(reset.messages?.target).toBeUndefined()
    expect(reset['chat/completions']).toBe(replaced['chat/completions'])
  })
  it('工具中断和已保存会话可查最近一笔，跳过运行中、无效 ID 及旧会话', () => {
    const receipt = 'req_' + 'ab'.repeat(16)
    const onUsage = vi.fn()
    const onResume = vi.fn()
    const row = { ...saved, last_request_id: receipt }
    const html = renderToStaticMarkup(
      <TerminalSessionList
        sessions={[
          row,
          {
            ...row,
            id: 'two',
            name: '',
            state: 'interrupted',
            reason: 'tool_interrupted',
          },
          { ...row, id: 'three', name: '忙碌', state: 'running' },
          { ...row, id: 'four', name: '启动', state: 'starting' },
          { ...row, id: 'five', name: '坏 ID', last_request_id: receipt + 'z' },
          { ...saved, id: 'six', name: '旧记录' },
        ]}
        onUsage={onUsage}
        onResume={onResume}
      />
    )
    expect(html.match(/aria-label="查用量 /g)).toHaveLength(2)
    expect(onUsage).not.toHaveBeenCalled()
    clicks.get('查用量 two')?.()
    clicks.get('查用量 上次调试')?.()
    expect(onUsage.mock.calls).toEqual([[receipt], [receipt]])
    expect(onResume).not.toHaveBeenCalled()
  })
  it('不从旧数据、热进程或未知状态推定续聊权限', () => {
    const blocked: Partial<TerminalSession>[] = [
      { path: '/v1/responses', can_resume_probe: undefined },
      { path: '/v1/chat/completions', can_resume_probe: false },
      { path: '/v1/other' },
      { path: '/v1/messages/' },
      { path: '/v1/chat/completions?stream=true' },
      { path: undefined },
      { can_resume_probe: false },
      { can_resume_probe: undefined, warm: true, pid: 90 },
      { state: 'running' },
      { state: 'starting' },
      { state: 'waiting_tool' },
      { state: 'interrupted', reason: 'turn_interrupted' },
      {
        path: '/v1/responses',
        state: 'interrupted',
        reason: 'tool_interrupted',
      },
      { path: '/v1/chat/completions', state: 'idle', reason: 'tool_timeout' },
      { state: 'other' },
      { standby: true },
      { id: 'bad-id' },
      { id: '-'.repeat(36) },
      { id: '0'.repeat(36) },
      { id: saved.id.replace('-', 'a') },
      { model: '  ' },
      { max_tokens: 0 },
      { max_tokens: undefined },
      { max_tokens: 1.5 },
      { max_tokens: 1_000_001 },
    ]
    for (const patch of blocked) {
      const row = { ...saved, ...patch }
      expect(probeTarget(row)).toBeNull()
      expect(resumeReason(row)).toBeTruthy()
    }
    expect(
      resumeReason({
        ...saved,
        state: 'interrupted',
        reason: 'tool_interrupted',
      })
    ).toContain('请先核对执行情况。系统不会自动重发请求。')
    const html = renderToStaticMarkup(
      <TerminalSessionList
        sessions={[
          { ...saved, path: '/v1/responses', can_resume_probe: false },
          { ...saved, id: 'two', state: 'waiting_tool' },
          {
            ...saved,
            id: 'three',
            state: 'interrupted',
            reason: 'tool_timeout',
          },
        ]}
        onResume={vi.fn()}
      />
    )
    for (const label of [
      '请通过原接口 /v1/responses',
      '回传工具结果',
      '中断，需核对',
      '等待工具超时',
    ])
      expect(html).toContain(label)
    expect(html).not.toContain('继续对话')
    expect(html.match(/aria-label="复制 X-Session-ID"/g)).toHaveLength(3)
  })
  it('按名称和 ID 过滤并分页，隐藏备用终端，限制挂载行数', () => {
    const rows = Array.from({ length: 111 }, (_, i) => ({
      ...saved,
      id: 'session-' + i,
      name: 'Debug ' + i,
      last_use_ms: i,
    }))
    const all = [...rows, { ...saved, standby: true }]
    expect(sessionPage(all, 'SESSION-109', 0).data).toEqual([rows[109]])
    expect(sessionPage(all, ' debug 88 ', 0).data).toEqual([rows[88]])
    expect(sessionPage(all, '', 1).data[0]).toBe(rows[100])
    expect(sessionPage(all, '', 11)).toMatchObject({
      total: 111,
      has_more: false,
    })
    const html = renderToStaticMarkup(<TerminalSessionList sessions={all} />)
    expect(html.match(/aria-label="复制 X-Session-ID"/g)).toHaveLength(10)
    expect(html).toContain('Debug 110')
    expect(html).not.toContain('Debug 100')
  })
  it('概览截断时，折叠状态不请求历史，保留真实总数、恢复和排队情况', () => {
    const fetch = vi.fn()
    vi.stubGlobal('fetch', fetch)
    const html = renderToStaticMarkup(
      <TerminalSessionList
        id='slot2'
        sessions={[saved]}
        history={{
          total: 120,
          archived: 115,
          interrupted: 2,
          resumed: 14,
          waiting_tool: 1,
          saved: 117,
        }}
        queue={{
          running: 2,
          limit: 2,
          key_limit: 2,
          guest_limit: 6,
          guest_measured: 1,
          waiting: 4,
          capacity: 32,
          timeout_ms: 8000,
          rejected: 1,
          timed_out: 2,
          cancelled: 3,
        }}
      />
    )
    for (const text of [
      '会话 120 个',
      '已保存 117 个（其中已归档 115 个）',
      '累计恢复 14 次',
      '中断待核对 2',
      '2 / 2',
      '4 / 32',
      '最长等待 8 秒',
      'Key 上限 2',
      '槽内资源上限 6',
      '队满拒绝 1',
    ])
      expect(html).toContain(text)
    expect(fetch).not.toHaveBeenCalled()
  })
  it('历史分页只查询同源面板，兼容原始分页与嵌套信封，限制搜索长度', async () => {
    vi.stubGlobal('location', {
      hostname: '127.0.0.1',
      origin: 'http://127.0.0.1:8787',
    })
    vi.stubGlobal('localStorage', { getItem: () => null })
    const page = { data: [saved], total: 24, has_more: true }
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(Response.json(page))
      .mockResolvedValueOnce(Response.json({ ok: true, data: page }))
    vi.stubGlobal('fetch', fetch)
    const signal = new AbortController().signal
    expect(await readSessionPage('slot2', '  名称 & ID ', 1, signal)).toEqual(
      page
    )
    expect(await readSessionPage('slot2', 'a'.repeat(90), 0, signal)).toEqual(
      page
    )
    const url = new URL(String(fetch.mock.calls[0][0]), 'http://127.0.0.1')
    expect(url.pathname).toBe('/api/panel/terminal-slots/slot2/v1/sessions')
    expect(Object.fromEntries(url.searchParams)).toEqual({
      view: 'history',
      limit: '10',
      offset: '10',
      q: '名称 & ID',
    })
    expect(fetch.mock.calls[0][1]).toMatchObject({
      signal,
      cache: 'no-store',
      mode: 'same-origin',
      redirect: 'error',
    })
    expect(String(fetch.mock.calls[1][0])).toContain('q=' + 'a'.repeat(64))
    expect(String(fetch.mock.calls[1][0])).not.toContain('a'.repeat(65))
  })
})
