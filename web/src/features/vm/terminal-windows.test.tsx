import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { terminalDayStart } from './terminal-day'
import { TerminalSlotUsage } from './terminal-slot-usage'
import { terminalPath, type TerminalSlot } from './terminal-slots'
import {
  terminalUsageScope,
  terminalWindow,
  type TerminalSummary,
  type TerminalWindow,
  type TerminalWindows,
} from './terminal-summary'

const slot: TerminalSlot = {
  id: 'slot42',
  name: '测试槽',
  state: 'ready',
  mode: 'native',
  platform: 'docker',
  model: 'sonnet',
  node_id: 'local',
  since: 1000,
  cli: null,
  active: 0,
  detail: '',
}
const at = Date.parse('2026-12-28T16:00:00Z')
const day = 86_400_000
const counts = (n: number) => ({
  requests: n,
  unknown_usage: 0,
  input_tokens: 2 * n,
  output_tokens: 3 * n,
  cache_read_input_tokens: 5 * n,
  cache_creation_input_tokens: 7 * n,
  total_tokens: 17 * n,
})
const reported = {
  ...counts(1),
  kind: 'reported',
  reported_model: 'claude-fixture[1m]',
} as const
const week: TerminalWindow = {
  ...counts(1),
  since_ms: at - 3 * day,
  basis: 'subscription',
  models: [reported],
}
const month: TerminalWindow = {
  ...counts(3),
  since_ms: at - 30 * day,
  basis: 'rolling_30d',
  models: [
    reported,
    { ...counts(1), kind: 'unreported', reported_model: null },
    { ...counts(1), kind: 'other', reported_model: null },
  ],
}

function read(value: unknown) {
  return terminalWindow({ windows: { week: value as TerminalWindow } }, 'week')
}

function usage(windows?: TerminalWindows, offline = false, timestamp = at) {
  const vm = offline ? { ...slot, state: 'stopped' as const } : slot
  const client = new QueryClient()
  const key = [
    'panel',
    'terminal-usage',
    terminalPath(vm.id),
    !offline,
    terminalDayStart(),
    ...terminalUsageScope(vm),
  ]
  client.setQueryData(key, {
    today: counts(2),
    totals: counts(42),
    recent: [],
    windows,
    snapshot_ms: offline ? timestamp : undefined,
  })
  const markup = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <TerminalSlotUsage vm={vm} />
    </QueryClientProvider>
  )
  client.clear()
  expect(markup).not.toMatch(/private-|\$|估算金额/)
  expect(markup).toContain('>34<')
  return markup.replace(/<[^>]*>/g, '').replace(/\s+/g, '')
}

describe('原生槽计量窗口', () => {
  it('列表无模型分组也能读取四桶，旧摘要、坏计数和错用时段不冒充零', () => {
    const report: TerminalSummary = {
      today: counts(0),
      windows: { week: { ...week, models: undefined }, month },
    }
    const { models: _, ...summary } = week
    expect(terminalWindow(report, 'week')).toEqual(summary)
    expect(terminalWindow(report, 'month')).toEqual(month)
    expect(terminalWindow(null, 'month')).toBeNull()
    expect(
      terminalWindow({ today: counts(2) } as TerminalSummary, 'week')
    ).toBeNull()
    for (const raw of [
      null,
      [],
      false,
      'private-data',
      month,
      { ...week, basis: 'private-basis' },
      { ...week, since_ms: -1 },
      { ...week, since_ms: 2 ** 53 },
      { ...week, requests: 0 },
      { ...week, unknown_usage: 2 },
      { ...week, total_tokens: 16 },
    ])
      expect(read(raw)).toBeNull()
    for (const key of Object.keys(counts(1))) {
      for (const value of [undefined, '1', null, -1, true, 1.5, NaN, 2 ** 53])
        expect(read({ ...week, [key]: value })).toBeNull()
    }
  })

  it('原生详情展示订阅周、滚动月和模型四桶，未上报与其他聚合分开', () => {
    const markup = usage({ week, month })
    expect(markup).toContain('本槽接口用量')
    expect(markup).toContain('可能跨多次登录')
    expect(markup).toContain('订阅周自2026/12/2600:00:00起')
    expect(markup).toContain('滚动30天自2026/11/2900:00:00起')
    expect(markup).toContain('3次请求51Token未缓存输入6缓存读15缓存写21输出9')
    expect(markup).toContain('按模型查看·3组')
    for (const name of ['claude-fixture[1m]', '未上报模型', '其他已上报模型'])
      expect(markup).toContain(
        name + '1次请求17Token未缓存输入2缓存读5缓存写7输出3'
      )
  })

  it('按快照时点解释滚动窗口，未知字段不按零显示，旧快照保留基础统计', () => {
    const partial = {
      ...counts(0),
      requests: 1,
      input_tokens: 12,
      total_tokens: 12,
      unknown_usage: 1,
    }
    const markup = usage(
      {
        week: {
          ...partial,
          basis: 'rolling_7d',
          since_ms: at - 7 * day,
          models: [{ ...reported, ...partial }],
        },
        month: { ...month, ...counts(0), models: [] },
      },
      true
    )
    expect(markup).toContain('停机快照·截至2026/12/2900:00:00')
    expect(markup).toContain('滚动7天自2026/12/2200:00:00起')
    expect(markup).not.toContain('订阅周')
    expect(markup).toContain(
      '已知12Token1条用量不完整未缓存输入12缓存读—缓存写—输出—'
    )
    expect(markup).toContain('0次请求0Token')
    expect(markup).toContain('此时段暂无请求')
    const legacy = usage(undefined, true)
    expect(legacy).toContain('此次快照未提供分时段用量')
    expect(legacy).toContain('离线记录·截至2026/12/2900:00:00')
    expect(usage(undefined, true, NaN)).toContain('快照时间未知')
  })

  it('只展示最多八个合法模型和两个合并项，校验分组总和与白名单', () => {
    const named = Array.from({ length: 9 }, (_, i) => ({
      ...reported,
      reported_model: 'claude-fixture-' + i,
      extra: 'private-name',
    }))
    const unknown = { ...counts(1), kind: 'unreported', reported_model: null }
    const other = { ...counts(1), kind: 'other', reported_model: null }
    const models = [...named.slice(0, 8), unknown, other]
    const hiddenField = 'private-secret'
    const full = read({
      ...week,
      ...counts(10),
      models,
      secret: hiddenField,
    })
    expect(full?.models).toHaveLength(10)
    expect(full).not.toHaveProperty('secret')
    expect(JSON.stringify(full)).not.toContain('private-')
    for (const bad of [
      named,
      [...models, named[8]],
      [unknown, unknown],
      [named[0], named[0]],
      [{ ...unknown, reported_model: 'private-id' }],
      [{ ...reported, reported_model: 'claude-fixture\nprivate-text' }],
      [{ ...reported, reported_model: 'claude-' + 'x'.repeat(97) }],
      [{ ...reported, input_tokens: 1, output_tokens: 4 }],
      [{ ...reported, unknown_usage: 1 }],
      [{ ...reported, requests: 2 }],
      [{ ...reported, kind: 'private-kind' }],
      [null],
    ]) {
      const checked = read({ ...week, ...counts(bad.length), models: bad })
      expect(checked?.requests).toBe(bad.length)
      expect(checked?.models).toBeUndefined()
    }
    const malformed = {
      ...week,
      models: [{ ...reported, reported_model: 'private-model' }],
    }
    const markup = usage({ week: malformed, month: week })
    expect(markup).toContain('暂无可核对的模型分组')
    expect(markup).toContain('暂无近30天用量')
  })
})
