import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { remoteLinkTone } from '@/features/cluster/model'
import {
  clusterNodesQueryOptions,
  nodePreflightQueryOptions,
} from '@/features/cluster/queries'
import { VM_DISK_GB_MAX, kvmAvailabilityFromLocal } from './machine-spec'
import { vmCreateOptionsQueryOptions } from './queries'
import type { TerminalRuntime } from './terminal-slots'

export const KERNEL = 'orbit-terminal'
export const MEMORY = ['2g', '3g', '4g', '8g', '16g'] as const
export const MIN_DISK = 8

/** Keep the target ID even if a node goes offline or disappears while the
 * dialog is open. Never substitute the gateway for a selected remote host. */
export function useTerminalPlacement(initialNodeId = '') {
  const [nodeId, setTarget] = useState(initialNodeId)
  const [choice, setChoice] = useState<TerminalRuntime>()
  const [memory, setMemory] = useState<(typeof MEMORY)[number]>('3g')
  const [cpus, setCpus] = useState('2')
  const [disk, setDisk] = useState('12')
  const remote = !!nodeId
  const runtime = choice ?? (remote ? 'kvm' : 'docker')
  const kvm = runtime === 'kvm'
  const setNodeId = (next: string) => {
    if (next === nodeId) return
    setTarget(next)
    // An explicit KVM choice must survive changes in node availability.
    if (choice !== 'kvm') setChoice(undefined)
  }
  const cluster = useQuery({
    ...clusterNodesQueryOptions('adaptive'),
    retry: false,
  })
  const nodes = cluster.data ?? []
  const node = nodes.find((item) => item.id === nodeId)
  const local = useQuery({
    ...vmCreateOptionsQueryOptions(),
    enabled: !remote,
  })
  const probe = kvmAvailabilityFromLocal({
    fetching: local.isFetching,
    error: local.error,
    kvm: local.data?.kvm,
  })
  const localKvmError =
    probe.status === 'loading'
      ? '正在检测网关服务器的 KVM…'
      : probe.status !== 'ok'
        ? probe.reason
        : probe.accel !== 'kvm'
          ? '该服务器未启用硬件 KVM，不支持软件模拟。'
          : ''
  const nodeError = !remote
    ? ''
    : cluster.error
      ? '无法读取集群节点。' + cluster.error.message
      : !node
        ? cluster.isPending
          ? '正在读取目标节点…'
          : '所选节点已不在集群中，请重新选择。'
        : node.link.state !== 'ready'
          ? node.link.error?.message || remoteLinkTone(node).text
          : ''
  const checkRemote = remote && !nodeError
  const preflight = useQuery({
    ...nodePreflightQueryOptions(nodeId, KERNEL, runtime),
    enabled: checkRemote,
    // A positive overall result alone could include a software emulation
    // warning. A VM here must have a positive hardware check on this node.
    select: (report) => ({
      ...report,
      ok:
        report.ok &&
        report.node_id === nodeId &&
        (!kvm || report.checks.some((c) => c.id === 'kvm' && c.ok === true)),
    }),
  })
  const report = preflight.data
  const kvmCheck = report?.checks.find((c) => c.id === 'kvm')
  const hardwareError =
    checkRemote && kvm && report && kvmCheck?.ok !== true
      ? '预检未确认硬件 KVM，请选择其他节点或改用容器。'
      : ''
  const wrongNode = report && report.node_id !== nodeId
  const dockerError =
    remote &&
    !kvm &&
    !nodeError &&
    node?.health?.docker?.ok === false &&
    !report?.ok
      ? node.health.docker.error || '节点的 Docker 健康检查未通过。'
      : ''
  const diskGb = Number(disk)
  const validDisk =
    Number.isInteger(diskGb) && diskGb >= MIN_DISK && diskGb <= VM_DISK_GB_MAX
  const blocked =
    (kvm && !validDisk) ||
    (remote
      ? !!nodeError ||
        preflight.isFetching ||
        preflight.isError ||
        report?.ok !== true
      : kvm && !!localKvmError)
  return {
    runtime,
    setChoice,
    memory,
    setMemory,
    cpus,
    setCpus,
    disk,
    setDisk,
    validDisk,
    cluster,
    local,
    nodeError,
    localKvmError,
    hardwareError,
    dockerError,
    wrongNode,
    checkRemote,
    placement: { visible: true, nodes, nodeId, setNodeId, preflight, blocked },
    payload: {
      runtime_type: runtime,
      ...(remote && { node_id: nodeId }),
      ...(kvm && { machine: { memory, vcpus: Number(cpus), disk_gb: diskGb } }),
    },
  }
}

export type TerminalPlacement = ReturnType<typeof useTerminalPlacement>
