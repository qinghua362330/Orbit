import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { TerminalCommands } from './terminal-commands'
import { terminalDayStart } from './terminal-day'
import { TerminalSlotUsage } from './terminal-slot-usage'
import { terminalPath, type TerminalSlot } from './terminal-slots'
import { terminalUsageScope } from './terminal-summary'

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
const pool = {
  standby_target: 4,
  standby_ready: 2,
  warm_chats: 1,
  pressure: 'normal',
  extra: 'private-field',
}

function usage(
  value: unknown,
  change?: Partial<TerminalSlot>,
  control?: {
    admin?: boolean
    active?: boolean
    dispatch?: unknown
    snapshot_ms?: number
  }
) {
  const vm = { ...slot, ...change }
  const client = new QueryClient()
  const key = [
    'panel',
    'terminal-usage',
    terminalPath(vm.id),
    vm.state === 'ready',
    terminalDayStart(),
    ...terminalUsageScope(vm),
  ]
  const stats = { requests: 2, reused: 1, errors: 0, total_tokens: 8 }
  client.setQueryData(key, {
    process_pool: value,
    dispatch: control?.dispatch,
    snapshot_ms: control?.snapshot_ms,
    today: stats,
    totals: stats,
    recent: [],
  })
  const markup = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <TerminalCommands.Provider value={control?.admin ? () => {} : null}>
        <TerminalSlotUsage vm={vm} active={control?.active} />
      </TerminalCommands.Provider>
    </QueryClientProvider>
  )
  client.clear()
  expect(markup).not.toContain('private-')
  expect(markup).toContain('今日用量按北京时间统计')
  return markup.replace(/<[^>]*>/g, '').replace(/\s+/g, '')
}

describe('原生进程池读数', () => {
  it('手机与桌面的查看统计共用现有读数，只为在线管理员显示真实接单控制', () => {
    const ready = { admin: true, dispatch: { enabled: false, revision: 8 } }
    expect(usage(pool, {}, ready)).toContain('API接单已暂停接单')
    for (const control of [
      { ...ready, admin: false },
      { ...ready, active: false },
      { ...ready, snapshot_ms: 123 },
      { ...ready, dispatch: null },
      { ...ready, dispatch: { enabled: true, revision: 0 } },
    ])
      expect(usage(pool, {}, control)).not.toContain('API接单')
    expect(usage(pool, { state: 'stopped' }, ready)).not.toContain('API接单')
    expect(usage(pool, { mode: 'demo' }, ready)).not.toContain('API接单')
  })
  it('仅在运行中的原生槽展示真实目标、就绪、空闲热会话和内存压力', () => {
    expect(usage(pool)).toContain(
      '原生进程池预热目标4预热就绪2空闲热会话1内存压力正常'
    )
    expect(usage({ ...pool, pressure: 'low' }, { platform: 'kvm' })).toContain(
      '内存压力偏高'
    )
    expect(
      usage({ ...pool, pressure: 'critical', standby_target: 0 })
    ).toContain('预热目标0预热就绪2空闲热会话1内存压力严重')
    for (const change of [
      { state: 'stopped' },
      { mode: 'demo' },
      { mode: 'deepseek' },
    ] as const)
      expect(usage(pool, change)).not.toContain('原生进程池')
  })

  it('零值不丢失，缺失、错误类型或自由文本不当成计数或压力', () => {
    expect(
      usage({
        standby_target: 0,
        standby_ready: 'private-count',
        warm_chats: false,
        pressure: 'private-field',
      })
    ).toContain('预热目标0预热就绪—空闲热会话—内存压力—')
    for (const value of [
      null,
      undefined,
      [],
      'private-input',
      {
        standby_target: -1,
        standby_ready: 1.5,
        warm_chats: 2 ** 53,
        pressure: 'constructor',
      },
    ])
      expect(usage(value)).toContain('暂未获取进程池状态')
  })
})
