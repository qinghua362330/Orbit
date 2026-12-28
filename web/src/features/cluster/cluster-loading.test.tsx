import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ClusterApiNode } from '@/types/panel-cluster'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { LS_TOKEN } from '@/lib/session'
import type { TerminalSlot } from '@/features/vm/terminal-slots'
import { ClusterPage } from './index'
import {
  CLUSTER_NODES_ACTIVE_POLL_MS,
  CLUSTER_NODES_KEY,
  CLUSTER_NODES_STEADY_POLL_MS,
  clusterNodesQueryOptions,
  clusterNodesRefetchInterval,
} from './queries'

const { linux, mount } = await vi.hoisted(
  () => import('../vm/terminal-panel.fixture')
)
const kvm = linux && import.meta.env.VITE_TERMINAL_KVM === '1'
const controlName = linux ? '网关服务器' : '本机 VPS'
const panel = linux
  ? `https://panel.example.test${mount}/cc`
  : 'http://127.0.0.1:8787'

type MockQueryResult = {
  data?: unknown
  error?: unknown
  isLoading?: boolean
  isPending?: boolean
  isFetching?: boolean
  isPlaceholderData?: boolean
}

const clusterTestState = vi.hoisted(() => ({
  terminals: null as TerminalSlot[] | null,
  capturedQueries: [] as Array<{
    queryKey: readonly unknown[]
    refetchInterval?: unknown
  }>,
  responses: {
    dash: { data: { vms: [], host: null }, isLoading: false, error: null },
    me: {
      data: { role: 'admin', user: 'alice' },
      isLoading: false,
      error: null,
    },
    cluster: { data: [], isLoading: false, isPending: false, error: null },
    localLink: {
      data: {
        checked_at: '2026-12-19T00:00:00Z',
        control: {
          mode: 'process',
          container: null,
          network_mode: null,
          listen_host: '127.0.0.1',
          listen_port: 13800,
          loopback_only: true,
        },
        nat: {
          public_ip: null,
          observed_via: null,
          local_ips: [],
          behind_nat: null,
          inbound: null,
        },
        docker: {
          ok: true,
          version: '27',
          running: 0,
          containers: 0,
          slots: 0,
          error: null,
        },
      },
      isLoading: false,
      error: null,
    },
    pools: { data: { pools: [] }, isLoading: false, error: null },
  } as Record<
    'dash' | 'me' | 'cluster' | 'localLink' | 'pools',
    MockQueryResult
  >,
}))

vi.mock('@tanstack/react-router', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@tanstack/react-router')>()),
  createFileRoute: () => (options: unknown) => ({ options }),
  Link: ({ children, to }: { children?: React.ReactNode; to?: string }) => (
    <a href={to}>{children}</a>
  ),
}))

vi.mock('@tanstack/react-query', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@tanstack/react-query')>()
  return {
    ...actual,
    useQuery: (opts: {
      queryKey: readonly unknown[]
      refetchInterval?: unknown
    }) => {
      clusterTestState.capturedQueries.push(opts)
      const key = opts.queryKey
      if (key[0] === 'panel' && key[1] === 'me')
        return clusterTestState.responses.me
      if (key[0] === 'panel' && key[1] === 'terminal-slots')
        return { data: clusterTestState.terminals }
      if (key[0] === 'panel' && key[1] === 'cluster' && key[2] === 'nodes') {
        return clusterTestState.responses.cluster
      }
      if (key[0] === 'panel' && key[1] === 'cluster' && key[2] === 'local') {
        return clusterTestState.responses.localLink
      }
      if (key[0] === 'panel' && key[1] === 'vm-pools') {
        return clusterTestState.responses.pools
      }
      return clusterTestState.responses.dash
    },
  }
})

function makeNode(
  id: string,
  state: ClusterApiNode['link']['state'],
  overrides?: Partial<ClusterApiNode>
): ClusterApiNode {
  return {
    id,
    label: id,
    host: '10.0.0.1',
    port: 22,
    username: 'root',
    auth_type: 'key',
    host_key_alg: 'ssh-ed25519',
    host_key_sha256: 'abc',
    jump_node_id: null,
    created_at: '2026-12-19T00:00:00Z',
    updated_at: '2026-12-19T00:00:00Z',
    link: { state },
    health: null,
    bridge: null,
    install: null,
    ...overrides,
  }
}

beforeEach(() => {
  clusterTestState.terminals = null
  clusterTestState.capturedQueries = []
  clusterTestState.responses.dash = {
    data: { vms: [], host: null },
    isLoading: false,
    error: null,
  }
  clusterTestState.responses.me = {
    data: { role: 'admin', user: 'alice' },
    isLoading: false,
    error: null,
  }
  clusterTestState.responses.cluster = {
    data: [],
    isLoading: false,
    isPending: false,
    error: null,
  }
  clusterTestState.responses.localLink = {
    data: {
      checked_at: '2026-12-19T00:00:00Z',
      control: {
        mode: 'process',
        container: null,
        network_mode: null,
        listen_host: '127.0.0.1',
        listen_port: 13800,
        loopback_only: true,
      },
      nat: {
        public_ip: null,
        observed_via: null,
        local_ips: [],
        behind_nat: null,
        inbound: null,
      },
      docker: {
        ok: true,
        version: '27',
        running: 0,
        containers: 0,
        slots: 0,
        error: null,
      },
    },
    isLoading: false,
    error: null,
  }
  clusterTestState.responses.pools = {
    data: { pools: [] },
    isLoading: false,
    error: null,
  }
})

describe('集群中的本机终端槽', () => {
  const first: TerminalSlot = {
    id: 'slot',
    name: '本地验证',
    state: 'ready',
    mode: 'demo',
    active: 2,
    cli: null,
    model: 'sonnet',
    detail: '',
  }

  function render(
    slots: TerminalSlot[] | null,
    selected = 'local',
    legacy = false
  ) {
    vi.stubGlobal('location', new URL(panel))
    vi.stubGlobal('localStorage', {
      getItem: (key: string) =>
        key === 'vm2api.cluster.machine' ? selected : null,
    })
    clusterTestState.terminals = slots
    const { responses } = clusterTestState
    responses.dash.data = {
      host: { mem_total: 8 * 1024 ** 3, mem_used: 1024 ** 3 },
      vms: legacy ? [{ id: 'vm1', name: '旧槽', runtime_type: 'kvm' }] : [],
    }
    responses.localLink.data = {
      ...(responses.localLink.data as object),
      docker: { ok: true, slots_mem: 0 },
    }
    if (selected !== 'local')
      responses.cluster.data = [makeNode(selected, 'ready')]
    const html = renderToStaticMarkup(
      <QueryClientProvider client={new QueryClient()}>
        <ClusterPage />
      </QueryClientProvider>
    )
    return { html, text: html.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ') }
  }

  afterEach(() => vi.unstubAllGlobals())

  it('本机按实际状态计数，非空时仍可继续创建并进入槽位管理', () => {
    const { html, text } = render([
      first,
      { ...first, id: 'slot2', name: '第二台', state: 'booting' },
    ])
    expect(text).toContain('槽位 2')
    const label = linux ? 'Claude Code 终端运行中' : '本机终端运行中'
    const hint = !linux
      ? '每台 3 GiB 内存 · 仅本机可创建'
      : kvm
        ? '原版 Claude Code + Rust 终端'
        : '独立容器 · 原版 Claude Code + Rust 终端'
    expect(text).toContain(`${label} 1 / 2 ${hint}`)
    expect(text).toContain(`${controlName} 2`)
    expect(text).toContain('第二台')
    expect(html).toContain('aria-label="启动中"')
    expect(html).toContain('href="/vm"')
    expect(text).toContain('在这台机器上新建槽')
    expect(html).not.toMatch(/这台机器上还没有槽|还能放|2G 槽|迁移或扩容/)
  })

  it('只把旧槽送入旧列表、详情和迁移入口', () => {
    const { html, text } = render([first], 'local', true)
    expect(text).toContain('槽位 2 终端 1 · 其他 1')
    expect(text).toContain(`${controlName} 2`)
    expect(html.match(/href="\/vm\/\$id"/g)).toHaveLength(1)
    expect(html).toContain('迁移或扩容 旧槽')
    expect(html).not.toContain('迁移或扩容 本地验证')
  })

  it('空列表时本机可创建终端槽，仅启用 Linux KVM 时允许远端节点创建', () => {
    const local = render([])
    expect(local.text).toContain('尚未创建终端槽位')
    expect(local.text).toContain('在这台机器上新建槽')
    expect(local.html).not.toContain('2G 槽')
    const remote = render([first], 'remote')
    expect(remote.html).not.toMatch(/本地验证|2G 槽/)
    if (kvm) {
      expect(remote.text).toContain('尚未创建终端槽位')
      expect(remote.text).toContain('在这台机器上新建槽')
      expect(remote.html).toContain('href="/vm"')
      expect(remote.text).not.toMatch(/终端槽位仅可在本机创建|该节点没有槽位/)
    } else {
      expect(remote.text).toContain(
        linux
          ? '请在运行管理面板的服务器上创建 Claude Code 终端'
          : '终端槽位仅可在本机创建'
      )
      expect(remote.html).not.toContain('在这台机器上新建槽')
    }
  })

  it('没有安装扩展时保留原来的 KVM 容量和空态', () => {
    const { text } = render(null)
    expect(text).toContain('按 2G 槽算')
    expect(text).toContain('这台机器上还没有槽')
    expect(text).not.toContain('管理终端槽位')
  })

  it('非管理员不可见缓存里的本机终端及操作', () => {
    clusterTestState.responses.me.data = { role: 'super', user: 'ops' }
    const { html } = render([first])
    expect(html).not.toMatch(/本地验证|管理终端槽位|在这台机器上新建槽/)
  })
})

describe('cluster tiered polling (§4.6 ②)', () => {
  it('polls at 5s when any node is transitioning and slows down to 20s when all nodes are steady', () => {
    expect(CLUSTER_NODES_ACTIVE_POLL_MS).toBe(5000)
    expect(CLUSTER_NODES_STEADY_POLL_MS).toBe(20_000)

    expect(clusterNodesRefetchInterval('success', [])).toBe(20_000)
    expect(
      clusterNodesRefetchInterval('success', [
        makeNode('n1', 'ready'),
        makeNode('n2', 'error'),
      ])
    ).toBe(20_000)

    expect(
      clusterNodesRefetchInterval('success', [
        makeNode('n1', 'ready'),
        makeNode('n2', 'connecting'),
      ])
    ).toBe(5000)

    expect(
      clusterNodesRefetchInterval('success', [makeNode('n1', 'backoff')])
    ).toBe(5000)

    expect(
      clusterNodesRefetchInterval('success', [makeNode('n1', 'idle')])
    ).toBe(5000)

    expect(
      clusterNodesRefetchInterval('success', [
        makeNode('n1', 'ready', {
          install: {
            status: 'running',
            log: '',
            exit_code: null,
            started_at: '2026-12-19T00:00:00Z',
            finished_at: null,
          },
        }),
      ])
    ).toBe(5000)

    expect(
      clusterNodesRefetchInterval('success', [
        makeNode('n1', 'ready', {
          direct_link: {
            address: '10.0.0.1',
            port: 8443,
            state: 'pending',
            latency_ms: null,
            error: null,
            gate_error: null,
            checked_at: null,
          },
        }),
      ])
    ).toBe(5000)

    expect(clusterNodesRefetchInterval('error', undefined)).toBe(20_000)
  })

  it('wires adaptive polling into ClusterPage instead of a fixed 5s interval', () => {
    const qc = new QueryClient()
    renderToStaticMarkup(
      <QueryClientProvider client={qc}>
        <ClusterPage />
      </QueryClientProvider>
    )
    const nodesQuery = clusterTestState.capturedQueries.find(
      (q) =>
        q.queryKey[0] === CLUSTER_NODES_KEY[0] &&
        q.queryKey[1] === CLUSTER_NODES_KEY[1] &&
        q.queryKey[2] === CLUSTER_NODES_KEY[2]
    )
    expect(nodesQuery?.refetchInterval).toBeTypeOf('function')
    const fn = nodesQuery!.refetchInterval as (query: {
      state: { status: string; data?: ClusterApiNode[] }
    }) => number | false
    expect(
      fn({ state: { status: 'success', data: [makeNode('n1', 'ready')] } })
    ).toBe(20_000)
    expect(
      fn({ state: { status: 'success', data: [makeNode('n1', 'connecting')] } })
    ).toBe(5000)
  })
})

describe('cluster QueryGate & progressive secondary skeletons (P2①, perf)', () => {
  it('shows ClusterSkeleton only while primary dash data is still loading on initial load', () => {
    clusterTestState.responses.dash = {
      data: undefined,
      isLoading: true,
      isPending: true,
      error: null,
    }
    const qc = new QueryClient()
    const html = renderToStaticMarkup(
      <QueryClientProvider client={qc}>
        <ClusterPage />
      </QueryClientProvider>
    )
    expect(html).toContain('data-slot="skeleton"')
    expect(html).not.toContain('每 30 秒体检一次')
  })

  it('disables and does not retry vm-pools for super role without blocking initial render (P2①)', () => {
    clusterTestState.responses.me = {
      data: { role: 'super', user: 'ops' },
      isLoading: false,
      error: null,
    }
    clusterTestState.responses.pools = {
      data: undefined,
      isLoading: true,
      isPending: true,
      error: null,
    }
    const qc = new QueryClient()
    const html = renderToStaticMarkup(
      <QueryClientProvider client={qc}>
        <ClusterPage />
      </QueryClientProvider>
    )
    const poolsQuery = clusterTestState.capturedQueries.find(
      (q) => q.queryKey[0] === 'panel' && q.queryKey[1] === 'vm-pools'
    ) as
      | { queryKey: readonly unknown[]; enabled?: boolean; retry?: unknown }
      | undefined
    expect(poolsQuery).toBeDefined()
    expect(poolsQuery?.enabled).toBe(false)
    expect(poolsQuery?.retry).toBe(false)
    expect(html).toContain('每 30 秒体检一次')
    expect(html).not.toContain('data-slot="skeleton"')
  })

  it.each(['cluster', 'localLink', 'pools'] as const)(
    'renders primary KPI cards immediately when slow secondary %s is still loading and shows a local skeleton',
    (pendingKey) => {
      clusterTestState.responses.dash = {
        data: {
          vms: [
            {
              id: 'vm-local-1',
              name: 'slot-1',
              status: 'running',
              runtime_type: 'docker',
            },
          ],
          host: null,
        },
        isLoading: false,
        error: null,
      }
      clusterTestState.responses[pendingKey] = {
        data: undefined,
        isLoading: true,
        isPending: true,
        error: null,
      }
      const qc = new QueryClient()
      const html = renderToStaticMarkup(
        <QueryClientProvider client={qc}>
          <ClusterPage />
        </QueryClientProvider>
      )
      expect(html).toContain('每 30 秒体检一次')
      expect(html).toContain('data-slot="skeleton"')
    }
  )

  it('renders cluster content once dash, cluster, localLink, and pools settle', () => {
    const qc = new QueryClient()
    const html = renderToStaticMarkup(
      <QueryClientProvider client={qc}>
        <ClusterPage />
      </QueryClientProvider>
    )
    expect(html).not.toContain('data-slot="skeleton"')
    expect(html).toContain('每 30 秒体检一次')
  })
})

describe('cluster route loader (§4.6 ②)', () => {
  it('prefetches dashboardQueryOptions and clusterNodesQueryOptions', async () => {
    const storage = new Map([[LS_TOKEN, 'panel-token']])
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => storage.get(k) ?? null,
      setItem: (k: string, v: string) => storage.set(k, v),
      removeItem: (k: string) => storage.delete(k),
    })

    const { Route } = await import('@/routes/_authenticated/cluster')
    const opts = Route.options as {
      loader?: (ctx: { context: { queryClient: QueryClient } }) => unknown
    }
    expect(opts.loader).toBeTypeOf('function')

    const qc = new QueryClient()
    qc.setQueryData(['panel', 'me'], {
      role: 'admin',
      user: 'alice',
      views: ['cluster'],
    })
    const ensureSpy = vi
      .spyOn(qc, 'ensureQueryData')
      .mockResolvedValue({} as never)

    await opts.loader!({ context: { queryClient: qc } })
    const keys = ensureSpy.mock.calls.map((c) => c[0].queryKey)
    expect(keys).toContainEqual(['panel', 'dashboard'])
    expect(keys).toContainEqual(
      clusterNodesQueryOptions(false, 'alice').queryKey
    )

    vi.unstubAllGlobals()
  })
})
