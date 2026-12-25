import type { ReactNode } from 'react'
import type { Dashboard } from '@/types/panel-overview'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import type { TerminalSlot } from '@/features/vm/terminal-slots'
import { TerminalOverview } from './terminal-overview'

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children }: { children: ReactNode }) => <a>{children}</a>,
}))
vi.mock('./host-column', () => ({ HostColumn: () => null }))

const vm: TerminalSlot = {
  id: 'slot',
  name: '测试',
  mode: 'demo',
  state: 'ready',
  model: 'sonnet',
  active: 1,
  detail: '',
  cli: '2.1.357',
}

function overview(slots: TerminalSlot[], dashboard: Dashboard) {
  return renderToStaticMarkup(
    <TerminalOverview slots={slots} dashboard={dashboard} />
  )
}

describe('终端槽总览', () => {
  it('只取原网关日志总量，不重加各虚拟机内的交互请求', () => {
    const html = overview(
      [vm, { ...vm, id: 'slot2', mode: 'native', state: 'stopped', active: 0 }],
      {
        summary: { requests: 0 },
        db_totals: {
          requests: 65,
          input_tokens: 982,
          output_tokens: 649,
          cache_read_tokens: 270,
          cache_creation_tokens: 73,
          cache_hit_rate: 0.89934,
        },
      }
    )
    for (const value of [
      '1/2 运行中',
      '已停止 1',
      '当前连接 1',
      '>65<',
      '>982<',
      '>649<',
      '89.9%',
      '读取 270 / 写入 73',
    ])
      expect(html).toContain(value)
  })
  it('无日志时不填 0% 命中率', () => {
    const html = overview([], {})
    expect(html).toContain('创建第一个终端槽位')
    expect(html).not.toContain('>0%<')
    expect(html).toContain('读取 — / 写入 —')
  })
})
