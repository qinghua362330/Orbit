import { useState } from 'react'
import {
  skipToken,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import { toast } from 'sonner'
import { ApiError, api } from '@/lib/api'
import { linuxTerminals, panelPrefix, terminalKvm } from '@/lib/deployment'
import { apiBase, sessionEpoch } from '@/lib/session'
import { meQueryOptions } from '@/features/auth/queries'
import { apiKeysQueryOptions } from '@/features/keys/queries'
import { possibleTerminalId } from './slot-route'
import {
  checkTerminalRemoval,
  checkTerminalReply,
  checkTerminalWriter,
  type TerminalWriteIntent,
} from './terminal-write'

// 终端槽有自己的生命周期；不把它伪装成可批量换核或导入账号的普通 Vm。
export const terminalModes = {
  demo: '离线演示',
  native: '原生 Claude Code',
  deepseek: 'DeepSeek Flash',
} as const

export const terminalRuntimes = {
  kvm: '虚拟机 (KVM)',
  docker: '容器 (Docker)',
} as const

export type TerminalRuntime = keyof typeof terminalRuntimes

export const terminalStates = {
  ready: '运行中',
  booting: '启动中',
  stopping: '停止中',
  stopped: '已停止',
  error: '异常',
} as const

export type TerminalManagement = {
  revision: number
  supplier: string | null
  subscription_expires_at: string | null
}

export type TerminalSlot = {
  /** 未升级的节点不返回此字段。null 表示无法安全读取本槽备注。 */
  management?: TerminalManagement | null
  id: string
  name: string
  mode: keyof typeof terminalModes
  state: keyof typeof terminalStates
  /** 当前启动和绑定对应的后台出口结果。旧节点不提供该字段。 */
  egress_check?: 'ok' | 'pending' | 'failed'
  /** 仅限本次启动的已确认接单状态。过期或旧版控制器不提供。 */
  dispatch?: { enabled: boolean; revision: number }
  /** Start time of this boot in milliseconds. Absent on older controllers. */
  since?: number | null
  model: string
  detail: string
  active: number
  cli: string | null
  cli_sha256?: string | null
  platform?: TerminalRuntime | 'lima'
  node_id?: string | null
  can_delete?: boolean
  /** 绑定的出口代理（代理池条目编号）；未绑定为 null。 */
  proxy_id?: string | null
}

// The build flag controls creation only. Existing VMs retain their own
// platform, even if a later build disables new KVM slots.
export function terminalRuntimeLabel(vm: TerminalSlot) {
  if (vm.platform === 'kvm') return terminalRuntimes.kvm
  if (vm.platform === 'docker' && terminalKvm) return terminalRuntimes.docker
  return ''
}

export function terminalStatus(vm: TerminalSlot) {
  return [
    terminalStates[vm.state],
    vm.state === 'ready' && vm.egress_check === 'failed'
      ? '出口检查未通过'
      : vm.state === 'ready' && vm.egress_check === 'pending'
        ? '出口待确认'
        : '',
    terminalRuntimeLabel(vm),
    vm.node_id && vm.node_id !== 'local' ? vm.node_id : '',
  ]
    .filter(Boolean)
    .join(' · ')
}

export function terminalIntegrity(vm: TerminalSlot) {
  // 旧控制面只返回版本号。只有本次启动确实核验过才展示成功。
  if (
    vm.state !== 'ready' ||
    !vm.cli ||
    !/^\d+\.\d+\.\d+$/.test(vm.cli) ||
    !vm.cli_sha256 ||
    !/^[a-f0-9]{64}$/.test(vm.cli_sha256)
  )
    return null
  return {
    version: vm.cli,
    sha256: vm.cli_sha256,
    manifest:
      'https://downloads.claude.ai/claude-code-releases/' +
      vm.cli +
      '/manifest.json',
  }
}

export const terminalRoot = '/api/panel/terminal-slots'
export const terminalListKey = ['panel', 'terminal-slots'] as const
export const terminalTrashKey = ['panel', 'terminal-trash'] as const
export const clusterUnavailableKey = [
  'panel',
  'terminal-cluster-unavailable',
] as const
export const terminalClusterWarning =
  '远端终端槽列表暂不可用，当前只显示网关服务器的终端槽。系统会自动重试。'

// 控制器只应返回公开的代理编号，列表、详情和编辑框不得展示原始地址。
export function terminalProxyId(value: unknown): string | undefined {
  return typeof value === 'string' && /^[A-Za-z0-9_-]{1,64}$/.test(value)
    ? value
    : undefined
}

export function terminalPath(id: string) {
  return terminalRoot + '/' + encodeURIComponent(id)
}

export function localTerminalPanel(
  hostname: string,
  origin: string,
  base: string
) {
  return (
    ['127.0.0.1', 'localhost', '[::1]'].includes(hostname) &&
    (!base || base === origin)
  )
}

export function terminalPanelAllowed(
  hostname: string,
  origin: string,
  base: string
) {
  if (!linuxTerminals) return localTerminalPanel(hostname, origin, base)
  // Linux is opt-in at build time. Require exactly the page's mounted origin
  // and TLS; plain HTTP is permitted only for loopback development.
  return (
    base === origin + panelPrefix &&
    (origin.startsWith('https://') ||
      (origin.startsWith('http://') &&
        localTerminalPanel(hostname, origin, '')))
  )
}

export function isTerminalPanel() {
  return (
    typeof location !== 'undefined' &&
    typeof localStorage !== 'undefined' &&
    terminalPanelAllowed(location.hostname, location.origin, apiBase())
  )
}

export function useTerminalSlots() {
  const me = useQuery(meQueryOptions())
  const admin = me.data?.role === 'admin' && !me.isError && !me.isPaused
  const available = isTerminalPanel()
  const enabled = admin && available
  // This flag is metadata from the same response, shared by all list consumers.
  // Keep the slot array unchanged for optimistic updates and existing callers.
  const partial = useQuery<boolean>({
    queryKey: clusterUnavailableKey,
    queryFn: skipToken,
  })
  const query = useQuery({
    queryKey: terminalListKey,
    enabled,
    retry: false,
    staleTime: 5000,
    queryFn: async ({ signal, client }) => {
      try {
        const rows = await api<TerminalSlot[]>(
          terminalRoot,
          { signal, cache: 'no-store' },
          (headers) => {
            if (!signal.aborted && linuxTerminals) {
              const unavailable =
                headers.get('x-terminal-cluster-unavailable') === '1'
              if (client.getQueryData(clusterUnavailableKey) !== unavailable)
                client.setQueryData(clusterUnavailableKey, unavailable)
            }
          }
        )
        return Array.isArray(rows) ? rows : null
      } catch (error) {
        // 未安装扩展时停止轮询，已有槽位仍可管理。
        if (error instanceof ApiError && [403, 404].includes(error.status))
          return null
        throw error
      }
    },
    refetchInterval: ({ state }) => {
      if (state.data === null) return false
      return state.data?.some(
        (vm) => vm.state === 'booting' || vm.state === 'stopping'
      )
        ? 1500
        : 5000
    },
  })
  return {
    slots: enabled ? (query.data ?? undefined) : undefined,
    updatedAt: query.dataUpdatedAt,
    clusterUnavailable: enabled && !!query.data && partial.data === true,
    pending: available && (me.isPending || (enabled && query.isPending)),
    // A background failure leaves the previous rows in React Query. Keep
    // them visible, but don't treat the inventory as fresh or allow creation.
    failed:
      available &&
      (!admin ||
        query.isError ||
        query.isPaused ||
        (!query.isPending && !query.data)),
  }
}

export function recyclableTerminal(vm: TerminalSlot) {
  return (
    (vm.platform === 'docker' || vm.platform === 'kvm') &&
    vm.can_delete === true &&
    vm.state === 'stopped' &&
    vm.active === 0
  )
}

// Older workers may still report can_delete even without a recoverable trash
// API. Only a positive, same-origin read may enable retirement on Linux.
export async function readTerminalTrash(signal?: AbortSignal) {
  if (!linuxTerminals || !isTerminalPanel())
    throw new Error('请从终端槽面板核对回收站。')
  const timeout = AbortSignal.timeout(15000)
  return api(terminalRoot + '/trash', {
    method: 'GET',
    mode: 'same-origin',
    redirect: 'error',
    cache: 'no-store',
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  })
}

export function terminalTrashUnavailable(error: unknown) {
  return (
    error instanceof ApiError && error.code === 'terminal_trash_unavailable'
  )
}

export const trashUnavailableMessage =
  '终端槽回收站暂不可用。为保护数据，已暂停移入和恢复。请检查控制器连接和版本后重试。'

export function useRecycleTerminal(vm: TerminalSlot, onDone: () => void) {
  const client = useQueryClient()
  const [epoch] = useState(sessionEpoch)
  return useMutation({
    networkMode: 'always',
    meta: { vmWrite: true },
    gcTime: 0,
    retry: false,
    mutationFn: async () => {
      checkTerminalWriter(epoch, client)
      if (linuxTerminals) {
        const rows = await readTerminalTrash()
        checkTerminalWriter(epoch, client)
        if (!Array.isArray(rows))
          throw new Error('无法核对回收站，未移入槽位。')
      }
      const current = client
        .getQueryData<TerminalSlot[]>(terminalListKey)
        ?.filter((slot) => slot.id === vm.id)
      if (
        !possibleTerminalId(vm.id) ||
        current?.length !== 1 ||
        !recyclableTerminal(current[0]) ||
        !recyclableTerminal(vm) ||
        current[0].mode !== vm.mode ||
        current[0].platform !== vm.platform ||
        current[0].name !== vm.name ||
        current[0].node_id !== vm.node_id ||
        current[0].proxy_id !== vm.proxy_id ||
        current[0].since !== vm.since
      ) {
        throw new Error('槽位状态已变更，请刷新后重试。')
      }
      const result = await api(terminalPath(vm.id) + '/delete', {
        method: 'POST',
        body: JSON.stringify({ confirm: true }),
        mode: 'same-origin',
        redirect: 'error',
      })
      checkTerminalWriter(epoch, client)
      checkTerminalRemoval(vm.id, result)
    },
    onSuccess: async () => {
      await client.cancelQueries({ queryKey: terminalListKey })
      if (epoch !== sessionEpoch()) return
      client.setQueryData<TerminalSlot[] | null>(
        terminalListKey,
        (rows) => rows && rows.filter((slot) => slot.id !== vm.id)
      )
      void client.invalidateQueries({ queryKey: terminalListKey })
      void client.invalidateQueries({
        queryKey: apiKeysQueryOptions().queryKey,
      })
      if (linuxTerminals)
        void client.invalidateQueries({
          queryKey: terminalTrashKey,
          refetchType: 'none',
        })
      toast.success(
        linuxTerminals
          ? vm.name + ' 已移入回收站，磁盘数据和 API Key 已保留'
          : '已移除 ' + vm.name + '，磁盘数据和 API Key 已保留'
      )
      onDone()
    },
    onError: (error) => {
      if (epoch !== sessionEpoch()) return
      void client.invalidateQueries({ queryKey: terminalListKey })
      toast.error(
        terminalTrashUnavailable(error)
          ? trashUnavailableMessage
          : error.message
      )
    },
  })
}

export function useTerminalWrite(
  request: () => Promise<TerminalSlot>,
  onDone: (slot: TerminalSlot) => void,
  intent: TerminalWriteIntent
) {
  const client = useQueryClient()
  const [epoch] = useState(sessionEpoch)
  return useMutation({
    networkMode: 'always',
    meta: { vmWrite: true },
    gcTime: 0,
    retry: false,
    mutationFn: async () => {
      checkTerminalWriter(epoch, client)
      const result = await request()
      checkTerminalWriter(epoch, client)
      return checkTerminalReply(intent, result)
    },
    onSuccess: async (vm) => {
      await client.cancelQueries({ queryKey: terminalListKey })
      if (epoch !== sessionEpoch()) return
      client.setQueryData<TerminalSlot[] | null>(
        terminalListKey,
        (rows) =>
          rows &&
          (rows.some((row) => row.id === vm.id)
            ? rows.map((row) => (row.id === vm.id ? vm : row))
            : [...rows, vm])
      )
      void client.invalidateQueries({ queryKey: terminalListKey })
      if (intent.action === 'create') {
        void client.invalidateQueries({
          queryKey: apiKeysQueryOptions().queryKey,
        })
        toast.success('已创建终端槽位 ' + vm.name)
      }
      onDone(vm)
    },
    onError: (error) => {
      if (epoch !== sessionEpoch()) return
      void client.invalidateQueries({ queryKey: terminalListKey })
      toast.error(error.message)
    },
  })
}
