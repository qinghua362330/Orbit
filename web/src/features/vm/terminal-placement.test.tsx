import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { NodePreflight } from '@/types/panel-cluster'
import type { KvmProbe } from '@/types/panel-vm'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { machineTerminals } from '@/features/cluster/model'
import {
  CLUSTER_NODES_KEY,
  nodePreflightQueryOptions,
} from '@/features/cluster/queries'
import { CreateVmBody } from './create-vm-dialog'
import { vmCreateOptionsQueryOptions } from './queries'
import { terminalDayStart } from './terminal-day'
import { TerminalIntegrity } from './terminal-integrity'
import { TerminalSlotForm } from './terminal-slot-form'
import {
  recyclableTerminal,
  terminalListKey,
  type TerminalSlot,
} from './terminal-slots'
import {
  matchesTerminal,
  terminalSummaryOptions,
  terminalTotals,
} from './terminal-summary'
import { terminalVm, terminalRow, terminalReason } from './terminal-vm'
import { TerminalToday } from './terminal-vm-cells'
import {
  useTerminalPlacement,
  type TerminalPlacement,
} from './use-terminal-placement'

vi.hoisted(() => {
  vi.stubEnv('VITE_TERMINAL_PLATFORM', 'linux')
  vi.stubEnv('VITE_TERMINAL_KVM', '1')
  vi.stubEnv('BASE_URL', '/orbit/')
})

const slot: TerminalSlot = {
  id: 'kvm1',
  name: '远端终端',
  platform: 'kvm',
  node_id: 'n1',
  state: 'ready',
  mode: 'native',
  active: 0,
  model: 'sonnet',
  cli: '2.1.357',
  cli_sha256: 'a'.repeat(64),
  detail: '就绪',
  can_delete: true,
}
const container: TerminalSlot = {
  ...slot,
  id: 'd1',
  platform: 'docker',
  name: '网关槽',
  node_id: undefined,
}
const target = {
  id: 'n1',
  link: { state: 'ready' },
  label: '目标 A',
  host: 'a.example',
}
const passed: NodePreflight = {
  node_id: 'n1',
  ok: true,
  image: { present: false, ref: 'legacy', job: null },
  checks: [{ id: 'kvm', ok: true, level: 'error', message: '硬件可用' }],
}
const preflightKey = nodePreflightQueryOptions(
  'n1',
  'orbit-terminal',
  'kvm'
).queryKey
let client: QueryClient
beforeEach(() => {
  vi.stubGlobal('location', {
    origin: 'https://panel.example',
    hostname: 'panel.example',
  })
  vi.stubGlobal('localStorage', { getItem: () => null })
  client = new QueryClient({
    defaultOptions: { queries: { refetchOnMount: false } },
  })
  client.setQueryData(['panel', 'me'], { role: 'admin', user: 'owner' })
  client.setQueryData(terminalListKey, [slot, container])
  client.setQueryData(CLUSTER_NODES_KEY, [target])
  client.setQueryData(vmCreateOptionsQueryOptions().queryKey, {
    vm: {},
    crag_supported: false,
    kvm: { ok: true, accel: 'kvm', error: null },
  })
  client.setQueryData(preflightKey, passed)
})
afterEach(() => {
  client.clear()
  vi.unstubAllGlobals()
})
function render(children: React.ReactNode) {
  return renderToStaticMarkup(
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  )
}
function draft(nodeId?: string) {
  let current!: TerminalPlacement
  function Capture() {
    current = useTerminalPlacement(nodeId)
    return null
  }
  render(<Capture />)
  return current
}

describe('Orbit 终端节点、环境和规格', () => {
  it('本机默认 Docker，保留原生节点选择，普通容器不发远端 ID 和规格', () => {
    const current = draft()
    expect(current.payload).toEqual({ runtime_type: 'docker' })
    expect(current.placement.blocked).toBe(false)
    const page = render(<CreateVmBody onDone={() => {}} />)
    expect(page).toContain('目标节点')
    expect(page).toContain('容器 (Docker)')
    expect(page).toContain('虚拟机 (KVM)')
    expect(page).toContain('Codex')
    expect(page).not.toContain('槽位 vCPU')
  })
  it.each([
    { ok: false, accel: null, error: '缺少硬件' },
    { ok: true, accel: 'tcg', error: null },
    { ok: true, accel: null, error: null },
  ] satisfies KvmProbe[])(
    '本机无硬件加速时关闭 KVM，保留 Docker (%o)',
    (kvm) => {
      client.setQueryData(vmCreateOptionsQueryOptions().queryKey, {
        vm: {},
        crag_supported: false,
        kvm,
      })
      const current = draft()
      expect(current.localKvmError).not.toBe('')
      expect(current.payload).toEqual({ runtime_type: 'docker' })
      expect(current.placement.blocked).toBe(false)
    }
  )
  it('集群点击节点后带入该节点并按真实 KVM 预检，沿用既有规格控件', () => {
    const current = draft('n1')
    expect(current.placement.blocked).toBe(false)
    expect(current.payload).toEqual({
      runtime_type: 'kvm',
      node_id: 'n1',
      machine: { memory: '3g', vcpus: 2, disk_gb: 12 },
    })
    const page = render(<CreateVmBody nodeId='n1' onDone={() => {}} />)
    expect(page).toContain('槽位 vCPU')
    expect(page).toContain('硬件可用')
    expect(page).toContain('预检通过')
    expect(page).not.toMatch(/镜像准备|准备镜像|推理内核|Codex/)
  })
  it.each([
    { ...passed, checks: [] },
    {
      ...passed,
      checks: [{ id: 'kvm', ok: false, level: 'warn', message: 'TCG' }],
    },
    { ...passed, node_id: 'different' },
    { ...passed, ok: false },
  ] satisfies NodePreflight[])(
    '硬件未证实、错节点或失败时阻止提交，不改变用户已选的 KVM (%o)',
    (data) => {
      client.setQueryData(preflightKey, data)
      const current = draft('n1')
      expect(current.placement.blocked).toBe(true)
      expect(current.payload.runtime_type).toBe('kvm')
      expect(current.payload.node_id).toBe('n1')
    }
  )
  it('离线或被移除的节点不回退到本机，显示健康错误', () => {
    client.setQueryData(CLUSTER_NODES_KEY, [
      { ...target, link: { state: 'error', error: { message: '连接失败' } } },
    ])
    const down = draft('n1')
    expect(down.placement.blocked).toBe(true)
    expect(down.nodeError).toContain('连接失败')
    client.setQueryData(CLUSTER_NODES_KEY, [])
    const gone = draft('n1')
    expect(gone.placement.blocked).toBe(true)
    expect(gone.payload.node_id).toBe('n1')
    expect(gone.nodeError).toContain('已不在集群')
  })
  it('重新启动 DeepSeek 不再次选择节点或运行环境', () => {
    const html = render(
      <TerminalSlotForm
        slots={[]}
        vm={{ ...slot, mode: 'deepseek', state: 'stopped' }}
        onDone={() => {}}
      />
    )
    expect(html).toContain('DeepSeek API Key')
    expect(html).not.toMatch(/目标节点|槽位形态|vCPU/)
  })
})

describe('混合 Docker 和 KVM 终端槽', () => {
  it('正确按机器归组，旧容器不会被算入远端', () => {
    const local = { ...container, id: 'local-explicit', node_id: 'local' }
    const remote = {
      ...container,
      id: 'remote-docker',
      node_id: 'n2',
      state: 'stopped' as const,
    }
    const terminals = { slots: [container, slot, local, remote], running: 3 }
    expect(
      machineTerminals(
        { role: 'remote', id: 'n1' },
        { ...terminals, clusterUnavailable: true }
      )
    ).toBeUndefined()
    expect(machineTerminals({ role: 'local', id: 'local' }, terminals)).toEqual(
      { slots: [container, local], running: 2 }
    )
    expect(machineTerminals({ role: 'remote', id: 'n1' }, terminals)).toEqual({
      slots: [slot],
      running: 1,
    })
    expect(machineTerminals({ role: 'remote', id: 'n2' }, terminals)).toEqual({
      slots: [remote],
      running: 0,
    })
  })
  it('两种环境独立记录用量与缓存，列表和方格都能按环境或节点搜索', () => {
    const now = terminalDayStart()
    const slots = [slot, container]
    const rows = slots.map((vm, i) => {
      const today = {
        requests: 2 + i,
        input_tokens: 21 + i,
        output_tokens: 40 + i,
        cache_read_input_tokens: 103 + i,
        cache_creation_input_tokens: 5 + i,
        total_tokens: 169 + i * 4,
        unknown_usage: 0,
      }
      client.setQueryData(terminalSummaryOptions(vm, now, false).queryKey, {
        today,
      })
      return { today }
    })
    expect(terminalTotals(rows)).toMatchObject({
      measured: 2,
      requests: 5,
      input: 43,
      output: 81,
      read: 207,
      write: 11,
    })
    expect(matchesTerminal(slot, 'KVM')).toBe(true)
    expect(matchesTerminal(slot, 'n1')).toBe(true)
    expect(matchesTerminal(container, 'docker')).toBe(true)
    for (const [i, entry] of slots.entries()) {
      const row = terminalRow(terminalVm(entry, rows[i]))!
      const html = render(<TerminalToday row={row} />)
      expect(html).toContain('缓存读取 ' + (103 + i))
      expect(terminalReason(entry)).toContain(
        entry.platform === 'kvm' ? '虚拟机 (KVM)' : '容器 (Docker)'
      )
    }
  })
  it('KVM 使用 Linux x64 校验，启动中不放行回收，已停槽仍以服务端授权为准', () => {
    expect(render(<TerminalIntegrity vm={slot} />)).toContain('linux-x64')
    const booting = { ...slot, state: 'booting' as const }
    expect(terminalReason(booting)).toContain('启动可能需要几分钟')
    expect(recyclableTerminal(booting)).toBe(false)
    expect(recyclableTerminal({ ...slot, state: 'stopped' })).toBe(true)
    expect(
      recyclableTerminal({ ...slot, state: 'stopped', can_delete: false })
    ).toBe(false)
    expect(recyclableTerminal({ ...slot, state: 'stopped', active: 1 })).toBe(
      false
    )
  })
})
