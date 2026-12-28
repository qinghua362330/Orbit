import { QueryClient } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  terminalCliModel,
  terminalModelCatalog,
  terminalModelOptions,
} from './terminal-models'
import type { TerminalSlot } from './terminal-slots'

const { panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

const vm: TerminalSlot = {
  id: 'slot7',
  name: '测试',
  model: 'sonnet',
  mode: 'native',
  cli: '2.1.357',
  active: 0,
  state: 'ready',
  detail: '',
}
const sonnet = 'claude-sonnet-5-6'
const opus = 'claude-opus-5-6'
const entries = [
  { id: opus },
  { id: 'sonnet', resolved_model: sonnet },
  { id: 'claude-sonnet-4-5-20250929' },
  { id: sonnet, display_name: 'ignored' },
  { id: 'opus', resolved_model: opus },
  { id: sonnet },
]

afterEach(() => vi.unstubAllGlobals())

describe('原生终端模型', () => {
  it('按本槽实际清单合并短名，优先使用客户端解析出的完整 ID', () => {
    expect(terminalModelCatalog({ data: entries }, 'sonnet')).toEqual({
      choices: [opus, 'claude-sonnet-4-5-20250929', sonnet],
      preferred: sonnet,
    })
    expect(terminalModelCatalog(entries, opus).preferred).toBe(opus)
    expect(
      terminalModelCatalog([{ id: 'opus', resolved_model: opus }], 'opus')
    ).toEqual({ choices: ['opus'], preferred: 'opus' })
    expect(
      terminalModelCatalog([{ id: opus }, { id: sonnet }], 'claude-sonnet-4-6')
        .preferred
    ).toBe(sonnet)
  })
  it('有效空清单不回填默认模型，读取失败才保留原有回退', () => {
    expect(terminalModelCatalog({ data: [] }, 'sonnet')).toEqual({
      choices: [],
      preferred: '',
    })
    expect(() => terminalModelCatalog(null, 'sonnet')).toThrow(
      '模型列表格式错误'
    )
  })
  it('拒绝其他提供商、无效 ID 和命令内容，保留旧版短名', () => {
    const ids = [
      '--help',
      'opus --debug',
      'claude-sonnet-5-6;bad',
      '$(bad)',
      'claude-unknown',
      'claude-sonnet-5-6\n',
      'deepseek-flash',
    ]
    const catalog = terminalModelCatalog(
      [
        null,
        { id: 'sonnet', resolved_model: opus },
        { id: 'opus' },
        { id: 'haiku' },
        { id: sonnet, owned_by: 'openai' },
        { id: opus, enabled: false },
        ...ids.map((id) => ({ id })),
      ],
      'sonnet'
    )
    expect(catalog).toEqual({
      choices: ['sonnet', 'opus', 'haiku'],
      preferred: 'sonnet',
    })
    for (const id of ids) expect(terminalCliModel(id)).toBe('sonnet')
    expect(terminalCliModel(opus)).toBe(opus)
  })
  it('只在运行中原生槽的接口面板取模型，查询和缓存均限定本槽且无需接口密钥', async () => {
    vi.stubGlobal('location', {
      hostname: '127.0.0.1',
      origin: 'http://127.0.0.1:8787',
    })
    vi.stubGlobal('localStorage', {
      getItem: (name: string) => (name === tokenKey ? 'admin-fixture' : null),
    })
    const fetch = vi
      .fn<typeof globalThis.fetch>()
      .mockResolvedValueOnce(
        Response.json({ ok: true, data: { object: 'list', data: entries } })
      )
      .mockResolvedValueOnce(
        Response.json({
          ok: true,
          data: { object: 'list', data: [{ id: 'haiku' }] },
        })
      )
    vi.stubGlobal('fetch', fetch)
    const client = new QueryClient()
    expect(terminalModelOptions(vm, false).enabled).toBe(false)
    for (const mode of ['deepseek', 'demo'] as const)
      expect(terminalModelOptions({ ...vm, mode }, true).enabled).toBe(false)
    expect(
      terminalModelOptions({ ...vm, state: 'stopped' }, true).enabled
    ).toBe(false)
    const live = terminalModelOptions(vm, true)
    expect(live.enabled).toBe(true)
    expect((await client.fetchQuery(live)).preferred).toBe(sonnet)
    expect((await client.fetchQuery(live)).preferred).toBe(sonnet)
    const second = terminalModelOptions({ ...vm, id: 'slot8' }, true)
    expect((await client.fetchQuery(second)).preferred).toBe('haiku')
    expect(fetch.mock.calls.map(([path]) => path)).toEqual([
      panelUrl('/api/panel/terminal-slots/slot7/v1/models'),
      panelUrl('/api/panel/terminal-slots/slot8/v1/models'),
    ])
    expect(fetch.mock.calls[0][1]).toMatchObject({
      cache: 'no-store',
      mode: 'same-origin',
      redirect: 'error',
    })
    const headers = new Headers(fetch.mock.calls[0][1]?.headers)
    expect(headers.get('Authorization')).toBe('Bearer admin-fixture')
    expect(headers.has('x-api-key')).toBe(false)
    expect(JSON.stringify(client.getQueryData(live.queryKey))).not.toContain(
      'ignored'
    )
  })
})
