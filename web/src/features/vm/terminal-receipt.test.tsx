import type { ComponentProps } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  isReceipt,
  receiptOptions,
  selectUsage,
  type UsageRow,
} from './terminal-receipt'
import { TerminalRequestList } from './terminal-slot-usage'
import { terminalPath } from './terminal-slots'

const { panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

const root = terminalPath('slot2')
const since = new Date(2026, 11, 25).getTime()
const receipt = 'req_' + 'ab'.repeat(16)
const row: UsageRow = {
  request_id: receipt,
  created_ms: since - 60_000,
  route: '/v1/messages',
  status: 'tool',
  first_ms: 25,
  elapsed_ms: 130,
  input_tokens: 13,
  cache_read_input_tokens: 9,
  cache_creation_input_tokens: 2,
  output_tokens: 4,
  total_tokens: 28,
}
const other = {
  ...row,
  request_id: 'req_' + 'f'.repeat(32),
  created_ms: since + 1,
}

function render(
  client: QueryClient,
  overrides: Partial<ComponentProps<typeof TerminalRequestList>> = {}
) {
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <TerminalRequestList
        report={{ recent: [other] }}
        root={root}
        online
        active
        since={since}
        filter={receipt}
        onFilter={() => undefined}
        {...overrides}
      />
    </QueryClientProvider>
  )
}

function stubUsage(body: object) {
  vi.stubGlobal('location', {
    hostname: '127.0.0.1',
    origin: 'http://127.0.0.1:8787',
  })
  vi.stubGlobal('localStorage', {
    getItem: (name: string) => (name === tokenKey ? 'test-admin' : null),
  })
  const fetch = vi
    .fn<typeof globalThis.fetch>()
    .mockResolvedValueOnce(Response.json(body))
  vi.stubGlobal('fetch', fetch)
  return fetch
}

afterEach(() => vi.unstubAllGlobals())

describe('按请求 ID 查终端用量', () => {
  it('完整 ID 命中最近记录时可跨天，短串仍按所选时间筛选', () => {
    const rows = [other, row]
    expect(selectUsage(rows, receipt, since, true)).toMatchObject({
      matches: [row],
      lookup: null,
    })
    expect(selectUsage(rows, 'req_ab', since, true).matches).toEqual([])
    expect(selectUsage(rows, 'REQ_AB', undefined, true).matches).toEqual([row])
    const html = render(new QueryClient(), { report: { recent: rows } })
    expect(html).toContain('最近请求 · 1 条')
    expect(html).toContain('aria-label="按请求 ID 筛选最近记录"')
    expect(html).toContain(new Date(row.created_ms).toLocaleString('zh-CN'))
    expect(html).not.toContain(other.request_id)
  })

  it('无效 ID、短串、离线和未选中的用量标签都不启用查询', () => {
    const client = new QueryClient()
    for (const value of [
      '',
      'req_abc',
      receipt.slice(1),
      receipt.toUpperCase(),
      receipt + '&limit=3',
      'req_' + 'z'.repeat(32),
    ]) {
      expect(isReceipt(value)).toBe(false)
      expect(selectUsage([], value, since, true).lookup).toBeNull()
    }
    expect(receiptOptions(root, null).enabled).toBe(false)
    for (const props of [
      { online: false },
      { active: false },
      { filter: 'req_ab' },
    ]) {
      const html = render(client, props)
      expect(html).toContain('最近记录中没有匹配的请求。')
      expect(html).not.toContain('单笔用量')
    }
    expect(
      client.getQueryState(receiptOptions(root, receipt).queryKey)
    ).toBeUndefined()
  })

  it('超出最近记录仅查一次，按槽位和完整 ID 隔离，不混入其它行', async () => {
    const fetch = stubUsage({ ok: true, data: { recent: [other, row] } })
    const client = new QueryClient()
    const options = receiptOptions(root, receipt)
    expect(await client.fetchQuery(options)).toMatchObject({ row })
    await client.fetchQuery(options)
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([
      panelUrl(root + '/v1/usage?request_id=' + receipt + '&limit=1'),
    ])
    const html = render(client)
    expect(html).toContain('单笔用量')
    expect(html).toContain(new Date(row.created_ms).toLocaleString('zh-CN'))
    expect(html).toContain('title="' + receipt + '"')
    for (const label of [
      '未缓存输入',
      '缓存读',
      '缓存写',
      '输出',
      '槽内首字',
      '槽内耗时',
    ]) {
      expect(html).toContain('data-label="' + label + '"')
    }
    expect(html).not.toContain(other.request_id)
    for (const props of [
      { root: terminalPath('slot3') },
      { filter: 'req_' + 'd'.repeat(32) },
    ]) {
      expect(render(client, props)).not.toContain('title="' + receipt + '"')
    }
    client.clear()
  })

  it('旧服务忽略请求 ID 时拒绝错行，记录异常提醒先核对', async () => {
    stubUsage({ recent: [other], record_errors: 1 })
    const client = new QueryClient()
    await client.fetchQuery(receiptOptions(root, receipt))
    const html = render(client)
    expect(html).not.toContain(other.request_id)
    expect(html).toContain('未找到该请求的用量记录')
    expect(html).toContain('请核对执行结果，勿重发请求')
    const history = {
      total: 1,
      saved: 1,
      archived: 0,
      interrupted: 0,
      resumed: 0,
      waiting_tool: 0,
      errors: 1,
    }
    for (const report of [
      { recent: [row], history },
      { recent: [row], record_errors: 2 },
    ]) {
      expect(render(client, { report })).toContain('用量或会话记录异常')
    }
    client.clear()
  })
})
