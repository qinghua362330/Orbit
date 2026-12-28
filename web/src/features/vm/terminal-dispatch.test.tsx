import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, expect, it, vi } from 'vitest'
import { api, ApiError } from '@/lib/api'
import { TerminalCommands } from './terminal-commands'
import { dispatchIssue, setTerminalDispatch } from './terminal-dispatch-request'
import { liveDispatch, liveSeats, weekUsage } from './terminal-live'
import type { TerminalSlot } from './terminal-slots'
import type { TerminalSummary } from './terminal-summary'
import { terminalDispatchStatus, terminalRow, terminalVm } from './terminal-vm'
import { TerminalColumn } from './terminal-vm-cells'
import { slotReason } from './vm-brief-model'
import { attentionState, matchesZone, vmListState } from './vm-rack-model'
import { colLabel } from './vm-table-columns'

vi.mock('@/lib/api', async (original) => ({
  ...(await original<typeof import('@/lib/api')>()),
  api: vi.fn(),
}))

const slot: TerminalSlot = {
  mode: 'native',
  platform: 'kvm',
  id: 'slot777',
  cli: null,
  since: 40,
  name: '测试',
  active: 1,
  model: 'sonnet',
  state: 'ready',
  detail: '',
  egress_check: 'ok',
}
const dispatch = { enabled: true, revision: 4321 }
const disabled = { enabled: false, revision: 4322 }
const counts = {
  requests: 5,
  total_tokens: 64,
  unknown_usage: 1,
  input_tokens: 10,
  output_tokens: 4,
  cache_read_input_tokens: 30,
  cache_creation_input_tokens: 20,
}
const summary: TerminalSummary = {
  today: { ...counts, total_tokens: 1234 },
  seats: { occupied: 3, limit: 2 },
  dispatch,
  windows: {
    week: { ...counts, basis: 'subscription', since_ms: 1710234567000 },
  },
}
function markup(id: string, usage = summary, readOnly = false) {
  return renderToStaticMarkup(
    <QueryClientProvider client={new QueryClient()}>
      <TerminalCommands.Provider value={vi.fn()}>
        <TerminalColumn row={{ slot, usage }} id={id} readOnly={readOnly} />
      </TerminalCommands.Provider>
    </QueryClientProvider>
  )
}
beforeEach(() => {
  vi.mocked(api).mockReset()
})

it('只投递带当前版本的调度请求，不停机、不修改密钥、不重试', async () => {
  vi.mocked(api).mockResolvedValueOnce(disabled)
  expect(await setTerminalDispatch(slot, dispatch)).toEqual(disabled)
  expect(api).toHaveBeenCalledExactlyOnceWith(
    '/api/panel/terminal-slots/slot777/dispatch',
    expect.objectContaining({
      method: 'POST',
      mode: 'same-origin',
      redirect: 'error',
      body: JSON.stringify({ enabled: false, revision: 4321 }),
    })
  )
})
it('过期应答、缺版本、相反方向和请求失败都不会自动补发', async () => {
  for (const response of [
    undefined,
    {},
    dispatch,
    { ...disabled, revision: 8 },
    { ...disabled, enabled: true },
  ]) {
    vi.mocked(api).mockResolvedValueOnce(response)
    await expect(setTerminalDispatch(slot, dispatch)).rejects.toThrow()
  }
  vi.mocked(api).mockRejectedValueOnce(new Error('版本冲突'))
  await expect(setTerminalDispatch(slot, dispatch)).rejects.toThrow('版本冲突')
  expect(api).toHaveBeenCalledTimes(6)
})
it('调度冲突、权限、限流和未知结果有独立提示，不复制上游诊断内容', () => {
  for (const [status, hint] of [
    [401, '重新登录'],
    [403, '权限'],
    [404, '暂不支持'],
    [409, '已变化'],
    [429, '频繁'],
    [503, '未自动重试'],
  ] as const) {
    const message = dispatchIssue(new ApiError('private-body', status))
    expect(message).toContain(hint)
    expect(message).not.toContain('private-body')
  }
  expect(dispatchIssue(new Error('private-body'))).toContain('未自动重试')
})
it('拒绝非原生槽、错误目标、停机状态和畸形版本，不产生网络请求', async () => {
  for (const other of [
    { ...slot, id: 'slot/../other' },
    { ...slot, mode: 'demo' as const },
    { ...slot, state: 'stopped' as const },
  ]) {
    await expect(setTerminalDispatch(other, dispatch)).rejects.toThrow()
  }
  for (const revision of [NaN, 0, -1, 1.5, 2 ** 53]) {
    await expect(
      setTerminalDispatch(slot, { ...dispatch, revision })
    ).rejects.toThrow()
  }
  expect(api).not.toHaveBeenCalled()
})
it('只读视图没有可点的调度或电源，离线快照不代表实时接单状态', () => {
  expect(markup('sched')).toContain('暂停接单 测试')
  expect(markup('sched')).not.toContain('停止槽位')
  expect(markup('sched', { ...summary, dispatch: disabled })).toContain(
    '恢复接单 测试'
  )
  for (const usage of [summary, { ...summary, dispatch: undefined }]) {
    expect(markup('sched', usage, true)).not.toContain('role="switch"')
  }
  const old = { ...summary, snapshot_ms: 2345 }
  expect(liveDispatch(slot, old)).toBeNull()
  expect(liveSeats(slot, old)).toBeNull()
  expect(liveDispatch({ ...slot, state: 'stopped' }, summary)).toBeNull()
  expect(colLabel('sched', 'claude', [terminalVm(slot, summary)])).toBe(
    '调度 · 接单'
  )
})
it('主动暂停不报故障，暂停时出口异常和退出登录仍进入关注列表', () => {
  const paused = { ...summary, dispatch: disabled }
  const vm = terminalVm(slot, paused)
  expect(vmListState(vm)).toBe('unavailable')
  expect(attentionState(vm)).toBeNull()
  expect(
    attentionState(terminalVm({ ...slot, egress_check: 'failed' }, paused))
  ).toBe('unavailable')
  expect(
    attentionState(
      terminalVm(slot, paused, undefined, { status: 'signed_out' })
    )
  ).toBe('unavailable')
})
it('未翻页槽按已确认的列表接单状态分区，旧汇总不得覆盖新版本', () => {
  const plan = { status: 'ok', subscription_type: 'team' } as const
  const paused = { ...slot, dispatch: disabled }
  const staged = terminalVm(paused, undefined, undefined, plan, 'loading')
  expect(vmListState(staged)).toBe('unavailable')
  expect(matchesZone(staged, 'unavailable')).toBe(true)
  expect(matchesZone(staged, 'focus')).toBe(false)
  expect(slotReason(staged, 0)).toContain('已暂停接单')
  expect(vmListState(terminalVm(paused, summary, undefined, plan))).toBe(
    'unavailable'
  )
  const newer = {
    ...summary,
    dispatch: { enabled: true, revision: disabled.revision + 1 },
  }
  expect(vmListState(terminalVm(paused, newer, undefined, plan))).toBe('normal')
  const conflict = { ...summary, dispatch: { ...disabled, enabled: true } }
  expect(vmListState(terminalVm(paused, conflict, undefined, plan))).toBe(
    'restricted'
  )
  expect(terminalDispatchStatus({ slot: paused, usage: conflict })).toBe(
    'unavailable'
  )
})
it('读取失败保留上次暂停提示，新启动和未知状态不沿用历史调度开关', () => {
  const plan = { status: 'ok', subscription_type: 'pro' } as const
  const stale = terminalVm(
    slot,
    undefined,
    undefined,
    plan,
    'unavailable',
    disabled
  )
  expect(vmListState(stale)).toBe('unavailable')
  expect(stale.schedulable).toBeUndefined()
  expect(slotReason(stale, 0)).toContain('上次已暂停接单')
  const html = renderToStaticMarkup(
    <TerminalCommands.Provider value={vi.fn()}>
      <TerminalColumn row={terminalRow(stale)!} id='sched' />
    </TerminalCommands.Provider>
  )
  expect(html).toContain('当前状态待确认')
  expect(html).not.toContain('role="switch"')
  for (const state of ['loading', 'unavailable'] as const) {
    const unknown = terminalVm(slot, undefined, undefined, plan, state)
    expect(vmListState(unknown)).toBe('restricted')
    expect(matchesZone(unknown, 'normal')).toBe(false)
  }
  const fresh = terminalVm(
    { ...slot, dispatch: { enabled: true, revision: 4421 } },
    undefined,
    undefined,
    plan,
    'unavailable',
    disabled
  )
  expect(slotReason(fresh, 0)).not.toContain('上次已暂停接单')
})
it('会话位可在缩容时暂时超出上限，缺少上限时不冒充不限', () => {
  expect(markup('seats')).toContain('3/2')
  expect(
    markup('seats', { ...summary, seats: { occupied: 1, limit: null } })
  ).toContain('1/—')
  for (const limit of [NaN, 0, -1, 13]) {
    expect(
      liveSeats(slot, { ...summary, seats: { occupied: 0, limit } })
    ).toBeNull()
  }
})
it('周用量列避免用今日合计替代，区分未知和实际零值', () => {
  expect(markup('tokens')).toContain('64*')
  expect(markup('tokens')).toContain('订阅周')
  expect(weekUsage({ ...summary, windows: undefined })).toBeNull()
  const value = (unknown_usage: number) =>
    weekUsage({
      ...summary,
      windows: {
        week: {
          since_ms: 1234,
          basis: 'rolling_7d',
          requests: 1,
          unknown_usage,
          total_tokens: 0,
          input_tokens: 0,
          output_tokens: 0,
          cache_read_input_tokens: 0,
          cache_creation_input_tokens: 0,
        },
      },
    })
  expect(value(1)?.tokens).toBeNull()
  expect(value(0)?.tokens).toBe(0)
})
