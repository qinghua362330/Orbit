import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { quotaKey } from '@/features/vm/terminal-quota'
import {
  terminalListKey,
  terminalRoot,
  type TerminalSlot,
} from '@/features/vm/terminal-slots'
import { FleetActions } from './fleet-actions'
import { probeFleet, probeNativeSlots } from './terminal-probe'

vi.mock('@/lib/api', async (original) => ({
  ...(await original<typeof import('@/lib/api')>()),
  api: vi.fn(),
}))

const slot: TerminalSlot = {
  id: 'slot5873',
  name: '测试槽',
  state: 'ready',
  mode: 'native',
  platform: 'kvm',
  active: 0,
  detail: '',
  model: 'sonnet',
  cli: null,
}

function quota() {
  return {
    status: 'ok',
    checked_at_ms: Date.now(),
    stale: false,
    five_hour: { used_percentage: 0, resets_at: null },
    seven_day: null,
    seven_day_sonnet: null,
  }
}

let client: QueryClient
beforeEach(() => {
  vi.stubGlobal('location', {
    hostname: '127.0.0.1',
    origin: 'http://127.0.0.1:8787',
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  client = new QueryClient()
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  client.setQueryData(['panel', 'vms'], { items: [] })
  client.setQueryData(terminalListKey, [slot])
})
afterEach(() => {
  client.clear()
  vi.unstubAllGlobals()
  vi.resetAllMocks()
})

describe('全局额度探测', () => {
  it('原生设置页只请求指定运行槽，不触发托管探测', async () => {
    client.setQueryData(['panel', 'vms'], { items: [{ id: 'slot1' }] })
    vi.mocked(api).mockResolvedValueOnce(quota())
    const result = await probeNativeSlots(client, [
      slot,
      { ...slot, id: 'slot4', mode: 'demo' },
      { ...slot, id: 'slot5', state: 'stopped' },
    ])
    expect(result).toMatchObject({
      items: [{ id: slot.id, ok: true }],
      skipped: 2,
    })
    expect(api).toHaveBeenCalledTimes(1)
    expect(api).toHaveBeenCalledWith(
      terminalRoot + '/' + slot.id + '/quota',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ refresh: true }),
      })
    )
    await expect(probeNativeSlots(client, [slot, slot])).rejects.toThrow('重名')
    client.setQueryData(['panel', 'me'], { role: 'user' })
    await expect(probeNativeSlots(client, [slot])).rejects.toThrow('管理员')
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('只有运行中的原生槽时，打开额度探测，继续禁用两项托管内核操作', async () => {
    const view = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <FleetActions isVmPage />
      </QueryClientProvider>
    )
    expect(view.match(/aria-disabled="true"/g)).toHaveLength(2)
    expect(view).not.toContain('终端输入 /usage')
    expect(api).not.toHaveBeenCalled()
    vi.mocked(api).mockResolvedValueOnce([slot]).mockResolvedValueOnce(quota())
    const result = await probeFleet(client)
    expect(result.items).toMatchObject([{ id: slot.id, ok: true }])
    expect(vi.mocked(api).mock.calls.map(([path]) => path)).toEqual([
      terminalRoot,
      terminalRoot + '/slot5873/quota',
    ])
    expect(vi.mocked(api).mock.calls[1][1]).toMatchObject({
      method: 'POST',
      body: JSON.stringify({ refresh: true }),
    })
    expect(client.getQueryData(quotaKey(slot))).toMatchObject({
      status: 'ok',
      five_hour: { used_percentage: 0 },
    })
  })

  it('混合面板保留托管探测，每次最多同时启动两个原生探测，跳过停止和演示槽', async () => {
    client.setQueryData(['panel', 'vms'], { items: [{ id: 'slot1' }] })
    const slots = [
      ...[1, 2, 3, 4, 5, 6].map((i) => ({ ...slot, id: 'slot' + i })),
      { ...slot, id: 'slot7', state: 'stopped' },
      { ...slot, id: 'slot8', mode: 'demo' },
    ]
    let inFlight = 0
    let max = 0
    vi.mocked(api).mockImplementation(async (path, opts) => {
      if (path === terminalRoot) return slots
      if (path === '/api/panel/probe')
        return { items: [{ vm_id: 'slot1', ok: true }] }
      if (opts?.method !== 'POST') throw Error('not POST')
      inFlight++
      max = Math.max(max, inFlight)
      await Promise.resolve()
      inFlight--
      if (path.endsWith('/slot2/quota')) throw Error('private')
      if (path.endsWith('/slot3/quota')) return { ...quota(), stale: true }
      return quota()
    })
    const result = await probeFleet(client)
    expect(max).toBe(2)
    expect(result.skipped).toBe(2)
    expect(result.items).toHaveLength(7)
    expect(result.items.filter((row) => row.ok)).toHaveLength(5)
    expect(result.items).toContainEqual({
      id: 'slot3',
      ok: false,
      error: '已过时',
    })
    expect(JSON.stringify(result)).not.toContain('private')
    expect(api).toHaveBeenCalledWith('/api/panel/probe', {
      method: 'POST',
      body: JSON.stringify({ hop: true, force: true }),
    })
    expect(
      vi.mocked(api).mock.calls.filter(([path]) => path.endsWith('/quota'))
    ).toHaveLength(6)
  })

  it('从日志等未加载清单的页面探测，清单不可用时不回退到托管探测', async () => {
    client.removeQueries({ queryKey: ['panel', 'vms'] })
    client.removeQueries({ queryKey: terminalListKey })
    vi.mocked(api).mockImplementation(async (path) => {
      if (path === '/api/panel/vms') return { items: [] }
      throw Error('private')
    })
    const result = await probeFleet(client)
    expect(result.items).toEqual([])
    expect(result.warnings).toEqual(['无法读取原生槽清单'])
    expect(
      vi.mocked(api).mock.calls.some(([, opts]) => opts?.method === 'POST')
    ).toBe(false)
  })

  it('重复的原生编号不会启动任何探测', async () => {
    vi.mocked(api).mockResolvedValueOnce([slot, { ...slot, name: '其他机器' }])
    await expect(probeFleet(client)).rejects.toThrow('重名')
    expect(api).toHaveBeenCalledTimes(1)
  })

  it('非管理员即使有管理员留下的缓存也不启动探测', async () => {
    client.setQueryData(['panel', 'me'], { role: 'user' })
    await expect(probeFleet(client)).rejects.toThrow('管理员')
    expect(api).not.toHaveBeenCalled()
  })
})
