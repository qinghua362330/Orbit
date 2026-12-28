import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import { TerminalProxyDialog } from './terminal-proxy-dialog'
import {
  canRecheck,
  recheckTerminal,
  recoveryMatches,
  TerminalRecoveryDialog,
} from './terminal-recovery'
import type { TerminalSlot } from './terminal-slots'
import { subscriptionKey } from './terminal-subscription'

vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  api: vi.fn(),
}))
vi.mock('@/components/ui/dialog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/ui/dialog')>()
  const View = ({ children }: { children: React.ReactNode }) => (
    <div>{children}</div>
  )
  return {
    ...actual,
    Dialog: View,
    DialogContent: View,
    DialogHeader: View,
    DialogFooter: View,
    DialogTitle: View,
    DialogDescription: View,
  }
})
const slot: TerminalSlot = {
  id: 'slot73',
  name: 'test',
  state: 'ready',
  mode: 'native',
  active: 0,
  since: 1234,
  proxy_id: 'px-test',
  node_id: 'node-test',
  platform: 'kvm',
  model: 'sonnet',
  detail: '',
  cli: null,
}
beforeEach(() => {
  vi.mocked(api).mockReset()
})
it('只提交本次启动时间和代理记录编号，不转发接口输入', async () => {
  for (const check of ['pending', 'blocked', 'passed']) {
    vi.mocked(api).mockResolvedValueOnce({ check })
    expect(await recheckTerminal(slot)).toBe(check)
    const [path, options] = vi.mocked(api).mock.lastCall!
    expect(path).toBe('/api/panel/terminal-slots/slot73/recover')
    expect(options).toMatchObject({
      mode: 'same-origin',
      redirect: 'error',
      method: 'POST',
      cache: 'no-store',
    })
    expect(JSON.parse(options!.body as string)).toEqual({
      since: 1234,
      proxy_id: 'px-test',
    })
  }
  vi.mocked(api).mockResolvedValueOnce({ check: 'ready' })
  await expect(recheckTerminal(slot)).rejects.toThrow('无法确认复查结果')
})
it('停机、换绑、已重启和信息不完整时不能复用旧按钮', async () => {
  for (const patch of [
    { state: 'stopped' as const },
    { since: null },
    { since: 0 },
    { since: -1 },
    { since: 1.5 },
    { proxy_id: undefined },
    { proxy_id: 'https://invalid.invalid' },
  ]) {
    const other = { ...slot, ...patch }
    expect(canRecheck(other)).toBe(false)
    expect(recoveryMatches(slot, other)).toBe(false)
    await expect(recheckTerminal(other)).rejects.toThrow()
  }
  expect(recoveryMatches(slot, { ...slot, since: 1235 })).toBe(false)
  expect(recoveryMatches(slot, { ...slot, node_id: 'node-other' })).toBe(false)
  expect(recoveryMatches(slot, { ...slot, proxy_id: null })).toBe(false)
  expect(canRecheck({ ...slot, proxy_id: null })).toBe(true)
  expect(api).not.toHaveBeenCalled()
})
it('运行中但未登录时给出授权入口，不显示会话可用', () => {
  const client = new QueryClient()
  client.setQueryData(subscriptionKey(slot), { status: 'signed_out' })
  const html = renderToStaticMarkup(
    <QueryClientProvider client={client}>
      <TerminalRecoveryDialog
        current={slot}
        slot={slot}
        command={vi.fn()}
        close={vi.fn()}
        focusCheck={false}
      />
    </QueryClientProvider>
  )
  expect(html).toContain('恢复服务')
  expect(html).toContain('重新授权')
  expect(html).not.toContain('启动校验通过')
  expect(api).not.toHaveBeenCalled()
  client.clear()
})
it('缺少本次启动时间或代理编号时给出复查禁用原因', () => {
  const client = new QueryClient()
  for (const vm of [
    { ...slot, since: undefined },
    { ...slot, proxy_id: undefined },
  ]) {
    const html = renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TerminalRecoveryDialog
          current={vm}
          slot={vm}
          command={vi.fn()}
          close={vi.fn()}
          focusCheck
        />
      </QueryClientProvider>
    )
    expect(html).toContain('未取得本次启动时间或代理编号')
    expect(html).toContain('复查出口')
    expect(html).not.toContain('本次出口检查通过')
  }
  expect(api).not.toHaveBeenCalled()
  client.clear()
})
it('单独打开代理绑定，重启、迁移、缺失或重复的目标都不展示操作', () => {
  const client = new QueryClient()
  const dialog = (slots: TerminalSlot[]) =>
    renderToStaticMarkup(
      <QueryClientProvider client={client}>
        <TerminalProxyDialog slot={slot} slots={slots} close={vi.fn()} />
      </QueryClientProvider>
    )
  const live = dialog([slot])
  expect(live).toContain('代理配置')
  expect(live).toContain('出口代理：px-test')
  expect(live).toContain('停止槽位后可换绑')
  expect(live).not.toContain('查看统计')
  for (const stale of [
    [],
    [slot, slot],
    [{ ...slot, since: 1235 }],
    [{ ...slot, node_id: 'new-node' }],
    [{ ...slot, state: 'stopped' as const }],
  ]) {
    const view = dialog(stale)
    expect(view).toContain('槽位已变化')
    expect(view).not.toContain('px-test')
  }
  expect(api).not.toHaveBeenCalled()
  client.clear()
})
