import { onlineManager, QueryClient } from '@tanstack/react-query'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { sessionEpoch } from '@/lib/session'
import { runTerminalAction } from './terminal-commands'
import { terminalRoot, terminalPath, type TerminalSlot } from './terminal-slots'
import {
  checkTerminalRemoval,
  checkTerminalReply,
  checkTerminalWriter,
} from './terminal-write'

vi.mock('@/lib/api', async (original) => ({
  ...(await original<typeof import('@/lib/api')>()),
  api: vi.fn(),
}))
const slot: TerminalSlot = {
  id: 'slot43',
  name: '测试容器',
  mode: 'native',
  state: 'ready',
  platform: 'docker',
  node_id: 'local',
  since: 712,
  cli: null,
  proxy_id: 'px-test',
  active: 0,
  detail: '',
  model: 'sonnet',
}
const stopped: TerminalSlot = {
  ...slot,
  state: 'stopped',
  since: null,
  can_delete: true,
}
const booting = { ...slot, state: 'booting', since: null } as const
const online = onlineManager.isOnline()
beforeEach(() => onlineManager.setOnline(true))
afterEach(() => {
  onlineManager.setOnline(online)
  vi.useRealTimers()
  vi.resetAllMocks()
})

it('允许本机原生旧格式、本地 Docker 与远程 KVM，只接受本次操作对应的状态', () => {
  for (const row of [
    { ...booting, platform: undefined, node_id: undefined },
    { ...booting, node_id: undefined },
    { ...slot, platform: 'kvm', node_id: 'node-test' },
  ] as const) {
    const intent = { action: 'create', slot: row, existing: [] } as const
    expect(checkTerminalReply({ ...intent, existing: [] }, row)).toEqual(row)
    expect(checkTerminalReply({ action: 'start', slot: row }, row)).toEqual(row)
    expect(() =>
      checkTerminalReply({ ...intent, existing: [row] }, row)
    ).toThrow()
  }
  expect(checkTerminalReply({ action: 'stop', slot }, stopped)).toEqual(stopped)
  for (const proxy of ['px-next', null])
    expect(
      checkTerminalReply(
        { action: 'proxy', slot: stopped, proxy },
        { ...stopped, proxy_id: proxy }
      ).proxy_id
    ).toBe(proxy)
  expect(
    checkTerminalRemoval(slot.id, { deleted: slot.id, recoverable: true })
  ).toBeUndefined()
})

it('拒绝空响应、相同编号但位置不同、旧出口、状态和回收结果不相符的回执', () => {
  for (const value of [
    {},
    null,
    undefined,
    '<html/>',
    { ok: true },
    { ...slot, id: 'old-id' },
    { ...slot, name: '异名' },
    { ...slot, mode: 'demo' },
    { ...slot, platform: 'kvm' },
    { ...slot, state: 'error' },
    { ...slot, active: -1 },
    { ...slot, proxy_id: null },
    { ...slot, node_id: 'remote' },
    { ...slot, model: undefined },
  ]) {
    expect(() =>
      checkTerminalReply({ action: 'create', slot, existing: [] }, value)
    ).toThrow('未确认')
    expect(() => checkTerminalReply({ action: 'start', slot }, value)).toThrow(
      '未确认'
    )
  }
  for (const value of [
    undefined,
    null,
    {},
    { deleted: slot.id },
    { deleted: 'slot2', recoverable: true },
    { deleted: slot.id, recoverable: false },
  ])
    expect(() => checkTerminalRemoval(slot.id, value)).toThrow('未确认')
  expect(() =>
    checkTerminalReply(
      { action: 'proxy', slot: stopped, proxy: 'next' },
      stopped
    )
  ).toThrow()
  expect(() =>
    checkTerminalReply(
      { action: 'proxy', slot: stopped, proxy: null },
      { ...stopped, proxy_id: undefined }
    )
  ).toThrow()
  expect(() => checkTerminalReply({ action: 'stop', slot }, slot)).toThrow()
})

it('启动、停止、重启和回收遇到 2xx 空结果只报未确认，不进行下一步', async () => {
  for (const action of ['start', 'stop', 'restart', 'delete'] as const) {
    const vm = action === 'start' || action === 'delete' ? stopped : slot
    vi.mocked(api)
      .mockReset()
      .mockResolvedValueOnce([vm])
      .mockResolvedValueOnce({})
    await expect(runTerminalAction(vm, action)).rejects.toThrow('未确认')
    expect(vi.mocked(api).mock.calls.map(([url]) => url)).toEqual([
      terminalRoot,
      terminalPath(vm.id) + '/' + (action === 'restart' ? 'stop' : action),
    ])
  }
})

it('重启仅在原槽停机确认后启动一次，离线或权限变化不复用旧确认', async () => {
  vi.useFakeTimers()
  vi.mocked(api)
    .mockResolvedValueOnce([slot])
    .mockResolvedValueOnce(stopped)
    .mockResolvedValueOnce([stopped])
    .mockResolvedValueOnce(booting)
  const action = runTerminalAction(slot, 'restart')
  await vi.advanceTimersByTimeAsync(1100)
  await expect(action).resolves.toEqual(booting)
  expect(
    vi
      .mocked(api)
      .mock.calls.filter(([, init]) => init?.method === 'POST')
      .map(([url]) => url)
  ).toEqual([terminalPath(slot.id) + '/stop', terminalPath(slot.id) + '/start'])
  const client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  const guard = () => checkTerminalWriter(sessionEpoch(), client)
  expect(() => checkTerminalWriter(sessionEpoch() + 1, client)).toThrow(
    '管理员'
  )
  vi.mocked(api)
    .mockReset()
    .mockResolvedValueOnce([slot])
    .mockResolvedValueOnce(stopped)
  const changed = expect(
    runTerminalAction(slot, 'restart', guard)
  ).rejects.toThrow('管理员')
  await vi.advanceTimersByTimeAsync(30)
  client.setQueryData(['panel', 'me'], { role: 'user' })
  await vi.advanceTimersByTimeAsync(1100)
  await changed
  expect(api).toHaveBeenCalledTimes(2)
  vi.mocked(api)
    .mockReset()
    .mockImplementationOnce(async () => {
      onlineManager.setOnline(false)
      return [slot]
    })
  await expect(runTerminalAction(slot, 'stop')).rejects.toThrow('离线')
  await expect(runTerminalAction(slot, 'stop')).rejects.toThrow('离线')
  onlineManager.setOnline(true)
  await vi.advanceTimersByTimeAsync(3000)
  expect(api).toHaveBeenCalledTimes(1)
  client.clear()
})
