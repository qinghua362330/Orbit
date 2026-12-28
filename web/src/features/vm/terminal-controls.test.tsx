import type { ReactNode } from 'react'
import {
  onlineManager,
  QueryClient,
  QueryClientProvider,
} from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { LS_TOKEN } from '@/lib/session'
import { TerminalTelemetry } from '@/features/settings/terminal-telemetry'
import { TerminalLoginSession } from './terminal-login-session'
import {
  canCheckQuota,
  discardTerminalQuota,
  terminalQuotaBoundary,
  parseQuota,
  probeTerminalQuota,
  quotaExpired,
  quotaKey,
  quotaLabel,
  quotaLife,
  terminalQuotaOptions,
  type TerminalQuota,
} from './terminal-quota'
import { TerminalQuotaCard } from './terminal-quota-card'
import {
  terminalListKey,
  terminalPath,
  terminalRoot,
  type TerminalSlot,
} from './terminal-slots'
import {
  canManagePolicy,
  policyKey,
  policyOptions,
  savePolicies,
  type TerminalPolicy,
} from './terminal-telemetry'
import { TerminalTelemetryEditor } from './terminal-telemetry-editor'
import { terminalVm } from './terminal-vm'
import { slotQuota, windowLeft } from './vm-brief-model'
import { vmWindows } from './vm-rack-model'

const { linux, panelUrl } = await vi.hoisted(
  () => import('./terminal-panel.fixture')
)

const slot: TerminalSlot = {
  id: 'slot2',
  name: '松树',
  mode: 'native',
  platform: 'kvm',
  node_id: 'remote',
  state: 'ready',
  model: 'sonnet',
  active: 0,
  detail: '',
  cli: '2.1.357',
}
const docker: TerminalSlot = {
  ...slot,
  id: 'slot3',
  name: '杉木',
  platform: 'docker',
  node_id: 'local',
}
const stopped: TerminalSlot = {
  ...slot,
  id: 'slot4',
  name: '停机槽',
  state: 'stopped',
}
const demo: TerminalSlot = {
  ...slot,
  id: 'slot5',
  name: '演示槽',
  mode: 'demo',
}
const base: TerminalPolicy = {
  revision: 3,
  disable_nonessential_traffic: true,
  disable_telemetry: false,
  disable_error_reporting: true,
  disable_feedback_survey: false,
  disable_feedback_command: true,
}
const edited = { ...base, disable_nonessential_traffic: false }
const receipt = { ...edited, revision: 4 }
const apiFetch = vi.fn<(url: string, init: RequestInit) => Promise<Response>>()
const client = new QueryClient()
function reply(data: unknown, status = 200) {
  apiFetch.mockResolvedValueOnce(Response.json(data, { status }))
}
function render(content: ReactNode) {
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>{content}</QueryClientProvider>
  )
}
function quota(now = Date.now()): TerminalQuota {
  return {
    status: 'ok',
    checked_at_ms: now,
    stale: false,
    five_hour: {
      used_percentage: 25,
      resets_at: Math.floor(now / 1000) + 3600,
    },
    seven_day: { used_percentage: 0, resets_at: null },
    seven_day_sonnet: null,
    seven_day_opus: { used_percentage: 84.5, resets_at: null },
  }
}
beforeEach(() => {
  client.setQueryData(['panel', 'me'], { role: 'admin' })
  vi.stubGlobal('location', {
    hostname: 'localhost',
    origin: 'http://localhost',
  })
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => (key === LS_TOKEN ? 'test-admin' : null),
  })
  vi.stubGlobal('fetch', apiFetch)
})
afterEach(() => {
  vi.unstubAllGlobals()
  apiFetch.mockReset()
  client.clear()
})

it('遥测保存拒绝离线、权限失效和本次启动已变化的写入', async () => {
  const current = onlineManager.isOnline()
  try {
    onlineManager.setOnline(false)
    await expect(savePolicies(client, [slot], edited)).rejects.toThrow('离线')
    onlineManager.setOnline(true)
    client.setQueryData(['panel', 'me'], { role: 'user' })
    await expect(savePolicies(client, [slot], edited)).rejects.toThrow('管理员')
    expect(apiFetch).not.toHaveBeenCalled()
    client.setQueryData(['panel', 'me'], { role: 'admin' })
    reply([{ ...slot, since: 8 }])
    const result = await savePolicies(client, [{ ...slot, since: 7 }], edited)
    expect(result.verified).toEqual([])
    expect(result.failed[0].message).toContain('已变化')
    expect(apiFetch).toHaveBeenCalledTimes(1)
  } finally {
    onlineManager.setOnline(current)
  }
})

describe('原生槽换号与手动终端', () => {
  it('连续两次均已登录时识别 A → B，不另存邮箱，不随相同状态轮询重复清理', async () => {
    client.setQueryData(quotaKey(slot), quota())
    const unchanged = quota()
    client.setQueryData(quotaKey(docker), unchanged)
    const changed = vi.fn(() => discardTerminalQuota(client, slot))
    const login = new TerminalLoginSession(
      terminalPath(slot.id) + '/login',
      changed
    )
    const a = {
      state: 'idle',
      active: false,
      loggedIn: true,
      url: null,
      email: 'owner-a@example.invalid',
    }
    const b = { ...a, email: 'owner-b@example.invalid' }
    for (const identity of [
      a,
      { ...a, email: 'OWNER-A@example.invalid' },
      b,
      b,
    ]) {
      reply(identity)
      await login.read()
    }
    expect(changed).toHaveBeenCalledTimes(1)
    expect(changed.mock.calls[0]).toEqual([])
    expect(client.getQueryData(quotaKey(slot))).toMatchObject({
      status: 'empty',
      five_hour: null,
      needsIdentityCheck: true,
    })
    expect(client.getQueryData(quotaKey(docker))).toEqual(unchanged)
    expect(apiFetch.mock.calls.map(([url]) => url)).toEqual(
      Array(4).fill(panelUrl(terminalPath(slot.id) + '/login'))
    )
    expect(JSON.stringify(client.getQueriesData({}))).not.toContain(
      'example.invalid'
    )
  })
  it('终端离开时旧探测立刻中止，拒绝迟到结果和 busy 携带的旧读数，重新探测后恢复', async () => {
    const guard = terminalQuotaBoundary(client, slot)
    const a = quota()
    client.setQueryData(quotaKey(slot), a)
    guard.connection(false, true)
    expect(client.getQueryData(quotaKey(slot))).toEqual(a)
    guard.connection(true, true)
    let complete!: (response: Response) => void
    apiFetch.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          complete = resolve
        })
    )
    const pending = probeTerminalQuota(client, slot).catch(() => null)
    await vi.waitFor(() => expect(apiFetch).toHaveBeenCalledTimes(1))
    guard.leave()
    expect(apiFetch.mock.calls[0][1].signal?.aborted).toBe(true)
    complete(Response.json(a))
    await pending
    const opts = { ...terminalQuotaOptions(slot, true), staleTime: 0 }
    reply({ ...a, stale: true })
    expect(await client.fetchQuery(opts)).toMatchObject({
      status: 'empty',
      five_hour: null,
    })
    expect(apiFetch).toHaveBeenCalledTimes(2)
    expect(apiFetch.mock.calls[1][1].method ?? 'GET').toBe('GET')
    reply({ ...a, status: 'busy', stale: true })
    expect(await probeTerminalQuota(client, slot)).toMatchObject({
      status: 'busy',
      five_hour: null,
    })
    const b = { ...a, five_hour: { used_percentage: 2, resets_at: null } }
    reply(b)
    expect(await probeTerminalQuota(client, slot)).toEqual(b)
    guard.connection(false, false)
    expect(client.getQueryData(quotaKey(slot))).toEqual(b)
    guard.connection(true, false)
    guard.enter()
    guard.connection(false, true)
    expect(client.getQueryData(quotaKey(slot))).toMatchObject({
      status: 'empty',
      five_hour: null,
    })
    expect(apiFetch).toHaveBeenCalledTimes(4)
  })
  it('离开终端时也阻止旧 GET 回填，但不会清掉其他槽的读数', async () => {
    let complete!: (response: Response) => void
    apiFetch.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          complete = resolve
        })
    )
    const slow = client
      .fetchQuery(terminalQuotaOptions(slot, true))
      .catch(() => null)
    discardTerminalQuota(client, slot)
    expect(apiFetch.mock.calls[0][1].signal?.aborted).toBe(true)
    complete(Response.json(quota()))
    await slow
    expect(client.getQueryData(quotaKey(slot))).toMatchObject({
      status: 'empty',
      seven_day: null,
    })
  })
})
describe('原生槽订阅额度', () => {
  it('拒绝缺少时间戳或状态冲突的额度读数', () => {
    const q = quota()
    expect(() => parseQuota({ ...q, checked_at_ms: null })).toThrow('无效')
    expect(() => parseQuota({ ...q, status: 'busy', stale: false })).toThrow(
      '无效'
    )
  })
  it('只缓存额度白名单，不接受远端伪造的本地换号标志或额外字段', () => {
    const q = quota()
    const payload = {
      ...q,
      needsIdentityCheck: true as const,
      email: 'discard@example.invalid',
      five_hour: { ...q.five_hour!, token: 'drop' },
    }
    expect(parseQuota(payload)).toEqual(q)
    expect(parseQuota({ ...payload, status: 'empty' })).not.toHaveProperty(
      'email'
    )
  })
  it('列表和概览读同一个缓存，并发手动探测只发一条显式刷新 POST', async () => {
    const previous = quota(),
      current = {
        ...previous,
        seven_day: { used_percentage: 66, resets_at: null },
      }
    reply({ ok: true, data: previous })
    const opts = terminalQuotaOptions(slot, true)
    expect(terminalQuotaOptions(slot, false).enabled).toBe(false)
    expect(opts.refetchIntervalInBackground).toBe(false)
    await client.fetchQuery(opts)
    await client.fetchQuery(opts)
    expect(apiFetch).toHaveBeenCalledTimes(1)
    expect(apiFetch.mock.calls[0][1].method ?? 'GET').toBe('GET')
    reply(current)
    const values = await Promise.all([
      probeTerminalQuota(client, slot),
      probeTerminalQuota(client, slot),
    ])
    expect(values).toEqual([current, current])
    expect(client.getQueryData(quotaKey(slot))).toEqual(current)
    expect(apiFetch.mock.calls.map(([url]) => url)).toEqual(
      Array(2).fill(panelUrl(terminalPath(slot.id) + '/quota'))
    )
    expect(apiFetch.mock.calls[1][1]).toMatchObject({
      method: 'POST',
      body: JSON.stringify({ refresh: true }),
      cache: 'no-store',
      mode: 'same-origin',
      redirect: 'error',
    })
    expect(
      client.getQueryData(quotaKey({ ...slot, node_id: 'other' }))
    ).toBeUndefined()
  })
  it.each([demo, stopped, { ...slot, mode: 'deepseek' as const }])(
    '跳过不可操作的 $mode/$state，绝不访问传统 VM、模型或密钥接口',
    async (s) => {
      expect(canCheckQuota(s)).toBe(false)
      expect(terminalQuotaOptions(s, true).enabled).toBe(false)
      expect(() => probeTerminalQuota(client, s)).toThrow('运行中')
      expect(canManagePolicy(s)).toBe(false)
      expect(policyOptions(s).enabled).toBe(false)
      await expect(savePolicies(client, [s], edited)).rejects.toThrow('运行中')
      expect(apiFetch).not.toHaveBeenCalled()
    }
  )
  it('5h、7d 用量统一换算为剩余，0、过时和未读各自独立', () => {
    const q = quota(),
      now = q.checked_at_ms!
    const vm = terminalVm(slot, undefined, q)
    expect(vmWindows(vm, now).map((w) => w.pct)).toEqual([25, 0])
    expect(windowLeft(vm, '5h', now)).toBe(75)
    expect(windowLeft(vm, '7d', now)).toBe(100)
    expect(windowLeft(vm, '5h', now + quotaLife)).toBeNull()
    expect(slotQuota(vm, now + quotaLife)).toMatchObject({
      kind: 'readings',
      items: [
        { note: '已过时', left: null },
        { note: '已过时', left: null },
      ],
    })
    expect(windowLeft(terminalVm(slot), '5h', now)).toBeNull()
    expect(windowLeft(terminalVm(stopped, undefined, q), '5h', now)).toBeNull()
    expect(
      quotaExpired(
        {
          ...q,
          seven_day_opus: {
            used_percentage: 15,
            resets_at: Math.floor(now / 1000),
          },
        },
        now
      )
    ).toBe(true)
    expect(quotaExpired({ ...q, stale: true }, now)).toBe(true)
    expect(quotaLabel({ ...q, status: 'busy' }, now)).toBe('槽位忙')
    expect(quotaLabel({ ...q, status: 'timeout' }, now)).toBe('探测超时')
  })
  it('拒绝越界百分数和错传的毫秒重置时间', () => {
    const q = quota()
    for (const sample of [
      { used_percentage: -2, resets_at: null },
      { used_percentage: 100.01, resets_at: null },
      { used_percentage: 8, resets_at: Date.now() },
    ]) {
      expect(() => parseQuota({ ...q, seven_day: sample })).toThrow('无效')
    }
  })
  it('失败时保留明确标注的上次读数，未登录时不显示上个账号的数据', async () => {
    const q = quota()
    client.setQueryData(quotaKey(slot), q)
    reply({ message: 'internal diagnostics' }, 429)
    const failure = await probeTerminalQuota(client, slot)
    expect(failure).toMatchObject({
      status: 'limited',
      stale: true,
      five_hour: q.five_hour,
    })
    expect(
      windowLeft(terminalVm(slot, undefined, failure), '5h', Date.now())
    ).toBeNull()
    const old = render(<TerminalQuotaCard slot={slot} />)
    expect(old).toContain('已限流')
    expect(old).toContain('上次剩余')
    expect(old).not.toContain('internal diagnostics')
    expect(old).not.toContain('role="meter"')
    reply({ ...q, status: 'signed_out' })
    expect(await probeTerminalQuota(client, slot)).toMatchObject({
      status: 'signed_out',
      five_hour: null,
    })
    const signedOut = render(<TerminalQuotaCard slot={slot} />)
    expect(signedOut).toContain('未登录')
    expect(signedOut).not.toContain('75%')
    expect(signedOut).not.toContain('上次剩余')
  })
  it('按需显示模型专用窗口，分开订阅额度和 API Token 记录', () => {
    client.setQueryData(quotaKey(slot), quota())
    const detail = render(<TerminalQuotaCard slot={slot} />)
    for (const label of [
      'Claude 订阅额度',
      'API Token',
      '5 小时',
      '7 天',
      '75%',
      '100%',
      'Opus 7 天',
      '15.5%',
      '后重置',
      '仅在当前用量页每 5 分钟刷新',
      '打开时只读缓存',
      '成功对话后会提前同步',
      '独立的原版 Claude Code',
      '禁用遥测、错误报告和反馈',
      '日常运行的总开关不变',
      '探测用量',
    ])
      expect(detail).toContain(label)
    expect(detail).toContain('aria-checked="false"')
    expect(detail).not.toContain('Sonnet 7 天')
    const compact = render(<TerminalQuotaCard slot={slot} compact />)
    expect(compact).toContain('75%')
    expect(compact).not.toContain('每 5 分钟刷新')
    expect(render(<TerminalQuotaCard slot={stopped} />)).toContain(
      '已停止，启动后可探测'
    )
    expect(render(<TerminalQuotaCard slot={demo} />)).toBe('')
    expect(apiFetch).not.toHaveBeenCalled()
  })
})
describe('原生槽遥测', () => {
  it('单槽提交精确的 6 个字段，列表重验后写入并二次 GET 回读', async () => {
    reply([slot])
    reply(receipt)
    reply(receipt)
    const submitted = { ...edited, untrusted: 'discard' }
    expect(
      await savePolicies(client, [slot], submitted, edited.revision)
    ).toEqual({ verified: [slot.id], failed: [] })
    const path = panelUrl(terminalPath(slot.id) + '/telemetry')
    expect(
      apiFetch.mock.calls.map(([url, opts]) => [url, opts.method ?? 'GET'])
    ).toEqual([
      [panelUrl(terminalRoot), 'GET'],
      [path, 'POST'],
      [path, 'GET'],
    ])
    expect(JSON.parse(String(apiFetch.mock.calls[1][1].body))).toEqual(edited)
    expect(client.getQueryData(policyKey(slot))).toEqual(receipt)
  })
  it('批量逐槽读取版本，只重报未完成的槽，409 不重试且不泄露后端详情', async () => {
    reply([docker, slot, stopped])
    reply(base)
    reply(receipt)
    reply(receipt)
    reply({ ...base, revision: 20 })
    reply({ message: 'private diagnostic' }, 409)
    const result = await savePolicies(client, [slot, docker], edited)
    expect(result.verified).toEqual([slot.id])
    expect(result.failed[0].slot).toBe(docker.id)
    expect(result.failed[0].message).toContain('正忙或设置已变更')
    expect(result.failed[0].message).not.toContain('private')
    expect(
      apiFetch.mock.calls
        .filter(([, init]) => init.method === 'POST')
        .map(([, init]) => JSON.parse(String(init.body)).revision)
    ).toEqual([3, 20])
    expect(apiFetch).toHaveBeenCalledTimes(6)
    expect(client.getQueryData(policyKey(docker))).toBeUndefined()
  })
  it('跳过未改动的设置，拒绝变更节点的目标，回读不一致绝不显示成功', async () => {
    reply([slot, { ...docker, node_id: 'different' }])
    reply(receipt)
    const result = await savePolicies(client, [slot, docker], edited)
    expect(result.verified).toEqual([slot.id])
    expect(result.failed[0].message).toContain('已变化')
    expect(
      apiFetch.mock.calls.every(([, init]) => init.method !== 'POST')
    ).toBe(true)
    reply([slot])
    reply(receipt)
    reply(base)
    const mismatch = await savePolicies(client, [slot], edited, 3)
    expect(mismatch.verified).toEqual([])
    expect(mismatch.failed[0].message).toContain('回读结果')
    expect(client.getQueryData(policyKey(slot))).toEqual(base)
  })
  it('不以默认开关冒充当前读数，总开关开启时锁住四个细项，关掉后保留原选项', async () => {
    reply({ revision: 3, disable_telemetry: false })
    await expect(client.fetchQuery(policyOptions(slot))).rejects.toThrow(
      '不完整'
    )
    expect(render(<TerminalTelemetryEditor slot={slot} expanded />)).toContain(
      '读取失败'
    )
    client.setQueryData(policyKey(slot), base)
    const locked = render(<TerminalTelemetryEditor slot={slot} expanded />)
    expect(locked).toContain('非必要流量已关闭')
    expect(locked.match(/aria-checked="true"/g)).toHaveLength(5)
    expect(
      locked
        .match(/<button[^>]*role="switch"[^>]*>/g)
        ?.filter((tag) => tag.includes(' disabled='))
    ).toHaveLength(4)
    expect(locked).toContain('保存本槽')
    expect(locked).toContain('断开后重进')
    client.setQueryData(policyKey(slot), receipt)
    const manual = render(<TerminalTelemetryEditor slot={slot} expanded />)
    expect(manual).toContain('允许产品遥测')
    expect(manual.match(/aria-checked="false"/g)).toHaveLength(3)
  })
  it('设置页仅列原生槽并明确停机态，只在受支持的同源面板显示管理控件', () => {
    client.setQueryData(['panel', 'me'], { role: 'admin', user: 'demo' })
    client.setQueryData(terminalListKey, [slot, stopped, demo])
    client.setQueryData(policyKey(slot), base)
    const settings = render(<TerminalTelemetry />)
    for (const label of [
      '原生 Claude Code 槽',
      '批量设置',
      '选择 松树',
      '已停止，启动后可设置',
      '非必要流量已关闭',
    ])
      expect(settings).toContain(label)
    expect(settings).not.toContain(demo.name)
    vi.stubGlobal('location', {
      hostname: 'other.example',
      origin: 'https://other.example',
    })
    if (linux) {
      expect(render(<TerminalTelemetry />)).toContain('选择 松树')
      vi.stubGlobal('location', {
        hostname: 'other.example',
        origin: 'http://other.example',
      })
    }
    expect(render(<TerminalTelemetry />)).toBe('')
  })
})
