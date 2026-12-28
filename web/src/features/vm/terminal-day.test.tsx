import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  terminalDayStart,
  terminalUsageTime,
  watchTerminalDay,
} from './terminal-day'
import { useTerminalInventory } from './terminal-slot-list'
import { TerminalSlotUsage } from './terminal-slot-usage'
import { terminalPath, type TerminalSlot } from './terminal-slots'
import { terminalUsageScope } from './terminal-summary'

const { panelUrl, tokenKey } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

const boundary = Date.parse('2026-12-31T16:00:00.000Z')
const day = 86_400_000
const slot: TerminalSlot = {
  id: 'slot42',
  name: '测试槽',
  state: 'ready',
  mode: 'native',
  model: 'sonnet',
  platform: 'kvm',
  node_id: 'fixture',
  since: 101,
  cli: null,
  active: 0,
  detail: '',
}

function Inventory() {
  useTerminalInventory([], [slot])
  return null
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('终端用量统计日', () => {
  it('北京时间跨年按 UTC 16 点切换，已打开的离线页也切换查询键', () => {
    expect(terminalDayStart(boundary - 1)).toBe(boundary - day)
    expect(terminalDayStart(boundary)).toBe(boundary)
    expect(terminalDayStart(boundary + day - 1)).toBe(boundary)
    expect(terminalUsageTime(boundary - 1, true)).toBe('23:59:59')
    expect(terminalUsageTime(boundary)).toBe('2027/1/1 00:00:00')
    expect(terminalUsageTime(NaN)).toBe('—')
    vi.useFakeTimers()
    vi.setSystemTime(boundary - 2)
    const dates: number[] = []
    const stop = watchTerminalDay(() => dates.push(terminalDayStart()))
    vi.advanceTimersByTime(1)
    expect(dates).toEqual([])
    vi.advanceTimersByTime(1)
    expect(dates).toEqual([boundary])
    vi.advanceTimersByTime(day)
    expect(dates).toEqual([boundary, boundary + day])
    stop()
    expect(vi.getTimerCount()).toBe(0)
  })

  it.each([-1, 0])(
    '列表、详情与停机快照共用同一日界，距零点 %i ms',
    async (offset) => {
      vi.useFakeTimers({ toFake: ['Date'] })
      vi.setSystemTime(boundary + offset)
      vi.stubGlobal('location', new URL('http://127.0.0.1:8787'))
      vi.stubGlobal('localStorage', {
        getItem: (key: string) => (key === tokenKey ? 'test-admin' : null),
      })
      const fetch = vi.fn(async (_url: string, _options: RequestInit) =>
        Response.json({
          ok: true,
          data: {
            report: null,
            today: { requests: 0 },
            totals: { requests: 0 },
            recent: [],
          },
        })
      )
      vi.stubGlobal('fetch', fetch)
      const client = new QueryClient()
      renderToStaticMarkup(
        <QueryClientProvider client={client}>
          <Inventory />
          <TerminalSlotUsage vm={slot} />
          <TerminalSlotUsage vm={{ ...slot, state: 'stopped' }} />
        </QueryClientProvider>
      )
      const since = offset < 0 ? boundary - day : boundary
      const root = terminalPath(slot.id)
      const read = async (online: boolean, summary = false) => {
        const queryKey = [
          'panel',
          'terminal-usage',
          root,
          online,
          since,
          ...(summary ? ['summary'] : []),
          ...terminalUsageScope(slot),
        ]
        const query = client.getQueryCache().find({ queryKey, exact: true })
        expect(query).toBeDefined()
        await query!.fetch()
      }
      await read(true, true)
      await read(true)
      await read(false)
      expect(fetch.mock.calls.map(([url]) => url)).toEqual([
        panelUrl(root + '/v1/overview?limit=0&since_ms=' + since),
        panelUrl(root + '/v1/overview?limit=50&since_ms=' + since),
        panelUrl(root + '/snapshot'),
      ])
      expect(
        fetch.mock.calls.every(
          ([, init]) => !init.method || init.method === 'GET'
        )
      ).toBe(true)
      client.clear()
    }
  )
})
