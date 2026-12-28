import { Fragment, useRef, type RefObject } from 'react'
import type { Vm } from '@/types/panel-vm'
import {
  Ban,
  BarChart3,
  CalendarClock,
  Download,
  Gauge,
  Globe,
  LifeBuoy,
  Link2,
  MoreHorizontal,
  Play,
  Power,
  PowerOff,
  SquareTerminal,
  RefreshCw,
  RadioTower,
  RotateCcw,
  SlidersHorizontal,
  Star,
  Tag,
  Trash2,
  Undo2,
  UserRoundPlus,
  type LucideIcon,
} from 'lucide-react'
import { canRefreshCredential, credTypeOf } from '@/lib/cred-type'
import { cn } from '@/lib/utils'
import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { isActiveVmPointer } from '@/features/vm/active-vm'
import { restrictionTitle } from '@/features/vm/clear-restriction'
import { useVmActions, type VmActions } from '@/features/vm/vm-actions-context'
import { canReclaimVm } from '@/features/vm/vm-owner'
import { useVmPerms, type VmPerms } from '@/features/vm/vm-perms'
import {
  canRun,
  lifecycle,
  useTerminalCommand,
  type TerminalCommand,
} from './terminal-commands'
import {
  managementUnavailable,
  type ManagementField,
} from './terminal-management'
import { quotaProbeNotice } from './terminal-quota'
import type { TerminalSlot } from './terminal-slots'
import { terminalRow } from './terminal-vm'

/** 无法刷新时给出原因，与详情页 refreshBlocked 文案一致。 */
export function refreshBlockedReason(vm: Vm): string {
  if (canRefreshCredential(vm)) return ''
  return credTypeOf(vm) === 'apikey'
    ? 'Console API Key 不能刷新'
    : '没有 refresh 令牌，无法刷新'
}

export type SlotMenuItem = {
  key: string
  label: string
  icon: LucideIcon
  iconClass?: string
  /** `trigger` 是关闭确认框后要还焦点的按钮。 */
  run: (trigger: HTMLElement | null) => void
  disabled?: boolean
  title?: string
  destructive?: boolean
}

function ownerItems(
  vm: Vm,
  actions: VmActions,
  admin: boolean
): (SlotMenuItem | null)[] {
  if (!admin) return []
  const { openAssignOwner, openSupplierTag, openSubscriptionExpiry } = actions
  return [
    openAssignOwner
      ? {
          key: 'assign',
          label: '分配给租户',
          icon: UserRoundPlus,
          disabled: actions.ownerBusyId === vm.id,
          run: () => openAssignOwner(vm),
        }
      : null,
    openSupplierTag
      ? {
          key: 'supplier',
          label: '标记供应商',
          icon: Tag,
          run: () => openSupplierTag(vm),
        }
      : null,
    openSubscriptionExpiry
      ? {
          key: 'expiry',
          label: '设置订阅到期',
          icon: CalendarClock,
          run: () => openSubscriptionExpiry(vm),
        }
      : null,
    actions.reclaimOwner && canReclaimVm(vm)
      ? {
          key: 'reclaim',
          label: '收回',
          icon: Undo2,
          disabled: actions.ownerBusyId === vm.id,
          run: () => actions.reclaimOwner?.(vm),
        }
      : null,
  ]
}

/**
 * 一台槽的全部操作，按分隔线分组，破坏性操作在最后一组。
 * 行尾菜单和运维抽屉共用，每项什么时候能点只写在这里。
 */
export function slotMenuGroups(
  vm: Vm,
  actions: VmActions,
  perms: VmPerms,
  command?: TerminalCommand | null
): SlotMenuItem[][] {
  const admin = actions.isAdmin ?? perms.admin
  const terminal = terminalRow(vm)
  if (terminal)
    return admin && !actions.readOnly && command
      ? terminalMenuGroups(terminal.slot, command)
      : []
  const restricted = restrictionTitle(vm)
  const test: SlotMenuItem = {
    key: 'test',
    label: '连通性测试',
    icon: Play,
    iconClass: 'text-[color:var(--status-ok)]',
    run: () => actions.openTest(vm),
  }
  const stats: SlotMenuItem = {
    key: 'stats',
    label: '查看统计',
    icon: BarChart3,
    iconClass: 'text-[color:var(--tier-pro-solid)]',
    run: () => actions.openStats(vm),
  }
  const reauth: SlotMenuItem = {
    key: 'reauth',
    label: '重新授权',
    icon: Link2,
    run: () => actions.openReauth(vm),
  }
  const pack: SlotMenuItem | null =
    admin && actions.openPackage
      ? {
          key: 'package',
          label: '打包 JSON',
          icon: Download,
          run: () => actions.openPackage?.(vm),
        }
      : null
  const recover: SlotMenuItem = {
    key: 'recover',
    label: '恢复状态',
    icon: RotateCcw,
    destructive: true,
    disabled: !restricted || actions.recoveringId === vm.id,
    title:
      restricted ||
      vm.restriction_text?.trim() ||
      (vm.restriction_reason === 'kernel_faulted'
        ? '内核故障：自动恢复预算已耗尽'
        : '当前没有冷却或熔断'),
    run: (trigger) => actions.recover(vm, trigger),
  }
  const remove: SlotMenuItem | null = actions.remove
    ? {
        key: 'remove',
        label: '删除',
        icon: Trash2,
        destructive: true,
        run: (trigger) => actions.remove?.(vm, trigger),
      }
    : null

  let groups: (SlotMenuItem | null)[][]
  if (vm.gemini) {
    const env = vm.gemini
    const oauth = env.auth_method !== 'api_key'
    const proxyReady = env.proxy_ready !== false
    const authorized = env.auth_state === 'authorized'
    groups = [
      [
        oauth ? test : null,
        stats,
        {
          key: 'detail',
          label: '管理详情',
          icon: SlidersHorizontal,
          run: () => actions.openDetail(vm),
        },
        actions.openProxy
          ? {
              key: 'proxy',
              label: '代理配置',
              icon: Globe,
              run: () => actions.openProxy?.(vm),
            }
          : null,
      ],
      [
        oauth ? reauth : null,
        admin && oauth && actions.downloadGeminiJson
          ? {
              key: 'json',
              label: '下载原始 JSON',
              icon: Download,
              disabled: actions.downloadingJsonId === vm.id,
              run: () => actions.downloadGeminiJson?.(vm),
            }
          : null,
        pack,
        oauth && actions.probeGeminiUsage
          ? {
              key: 'usage',
              label: '探测额度 (agy /usage)',
              icon: Gauge,
              disabled:
                env.auth_method !== 'oauth' ||
                !authorized ||
                !proxyReady ||
                actions.probingUsageId === vm.id,
              run: () => actions.probeGeminiUsage?.(vm),
            }
          : null,
        oauth
          ? {
              key: 'refresh',
              label: '刷新数据',
              icon: RefreshCw,
              disabled:
                !(authorized || env.auth_state === 'reauth_required') ||
                !proxyReady ||
                actions.refreshingId === vm.id,
              run: () => actions.refreshToken(vm),
            }
          : null,
        oauth && actions.pullModels
          ? {
              key: 'models',
              label: '拉取模型',
              icon: Download,
              disabled:
                !authorized || !proxyReady || actions.pullingModelsId === vm.id,
              run: () => actions.pullModels?.(vm),
            }
          : null,
        ...ownerItems(vm, actions, admin),
      ],
      [
        oauth && actions.enableGemini && env.auth_state === 'disabled'
          ? {
              key: 'enable',
              label: '启用',
              icon: Play,
              iconClass: 'text-[color:var(--status-ok)]',
              disabled: actions.enablingId === vm.id,
              run: () => actions.enableGemini?.(vm),
            }
          : null,
        recover,
        actions.disableGemini
          ? {
              key: 'disable',
              label: '停用',
              icon: Ban,
              destructive: true,
              disabled:
                env.auth_state === 'disabled' || actions.disablingId === vm.id,
              run: (trigger) => actions.disableGemini?.(vm, trigger),
            }
          : null,
        remove,
      ],
    ]
  } else {
    const blocked = refreshBlockedReason(vm)
    const active = isActiveVmPointer(vm)
    groups = [
      [
        perms.test ? test : null,
        stats,
        perms.credential ? reauth : null,
        perms.credential
          ? {
              key: 'refresh',
              label: '刷新令牌',
              icon: RefreshCw,
              disabled: Boolean(blocked) || actions.refreshingId === vm.id,
              title: blocked || undefined,
              run: () => actions.refreshToken(vm),
            }
          : null,
        pack,
        ...ownerItems(vm, actions, admin),
        actions.activate
          ? {
              key: 'active',
              label: active ? '取消活跃' : '设为活跃',
              icon: Star,
              disabled:
                actions.activatingId === vm.id ||
                (active && !actions.deactivate),
              title: active
                ? '清空面板默认实例，不影响调度'
                : '写入 vms/active.json，面板默认接口指向当前实例',
              run: () =>
                active ? actions.deactivate?.(vm) : actions.activate?.(vm),
            }
          : null,
      ],
      [
        perms.power
          ? {
              key: 'service',
              label: '恢复服务',
              icon: LifeBuoy,
              run: () => actions.openRecovery(vm),
            }
          : null,
      ],
      [
        recover,
        actions.reset
          ? {
              key: 'reset',
              label: '重置实例',
              icon: RotateCcw,
              destructive: true,
              run: (trigger) => actions.reset?.(vm, trigger),
            }
          : null,
        remove,
      ],
    ]
  }
  return groups
    .map((items) => items.filter((item) => item != null))
    .filter((items) => items.length > 0)
}

// Shared layout and ordering. A native slot never inherits credential,
// kernel or ownership actions from a VM with the same public identifier.
export function terminalMenuGroups(
  slot: TerminalSlot,
  command: TerminalCommand
): SlotMenuItem[][] {
  const ready = slot.state === 'ready'
  const start = slot.state === 'stopped' || slot.state === 'error'
  const power = start ? 'start' : 'stop'
  const login =
    slot.mode === 'native' &&
    (slot.platform === 'docker' || slot.platform === 'kvm')
  const busy = slot.active ? '仍有活动连接，请先结束会话' : undefined
  function unavailable(
    key: string,
    label: string,
    icon: LucideIcon,
    title: string,
    destructive = false
  ): SlotMenuItem {
    return {
      key,
      label,
      icon,
      title,
      disabled: true,
      destructive,
      run: () => undefined,
    }
  }
  function note(
    key: ManagementField,
    label: string,
    icon: LucideIcon
  ): SlotMenuItem {
    const reason = managementUnavailable(slot)
    return reason
      ? unavailable(key, label, icon, reason)
      : {
          key,
          label,
          icon,
          run: () => command(key, [slot]),
        }
  }
  const off =
    slot.state === 'stopping'
      ? '槽位正在停止，请稍后再试'
      : slot.state === 'booting'
        ? '请等待槽位启动完成'
        : '请先启动槽位'
  const runtime: SlotMenuItem[] = [
    {
      key: 'terminal',
      label: '终端',
      icon: SquareTerminal,
      disabled: !ready,
      title: ready ? undefined : off,
      run: () => command('terminal', [slot]),
    },
  ]
  if (slot.platform === 'docker' || slot.platform === 'kvm')
    runtime.push({
      key: 'proxy',
      label: '代理配置',
      icon: Globe,
      run: () => command('proxy', [slot]),
    })
  runtime.push(
    {
      key: power,
      label: start ? '启动' : '停止',
      icon: start ? Power : PowerOff,
      disabled: !canRun(slot, power),
      title: busy || (!canRun(slot, power) ? off : undefined),
      run: () => command(power, [slot]),
    },
    {
      key: 'restart',
      label: '重启',
      icon: RotateCcw,
      disabled: !canRun(slot, 'restart'),
      title:
        busy ||
        (slot.mode === 'deepseek'
          ? '需先停止，再提供密钥启动'
          : !ready
            ? off
            : undefined),
      run: () => command('restart', [slot]),
    }
  )
  return [
    [
      {
        key: 'test',
        label: ready ? '连通性测试' : '接口信息',
        icon: Play,
        iconClass: 'text-[color:var(--status-ok)]',
        run: () => command('api', [slot]),
      },
      {
        key: 'stats',
        label: '查看统计',
        icon: BarChart3,
        iconClass: 'text-[color:var(--tier-pro-solid)]',
        run: () => command('usage', [slot]),
      },
      ...(slot.mode === 'native'
        ? [
            {
              key: 'quota',
              label: '探测用量',
              icon: Gauge,
              disabled: !ready,
              title: ready ? quotaProbeNotice : off,
              run: () => command('quota', [slot]),
            },
            {
              key: 'telemetry',
              label: '遥测设置',
              icon: RadioTower,
              disabled: !ready,
              title: ready ? '管理本槽的 Claude Code 遥测' : off,
              run: () => command('telemetry', [slot]),
            },
          ]
        : []),
      {
        key: 'reauth',
        label: '重新授权',
        icon: Link2,
        disabled: !login || !ready,
        title: !login ? '此运行模式未提供授权入口' : !ready ? off : undefined,
        run: () => command('login', [slot]),
      },
      unavailable(
        'refresh',
        '刷新令牌',
        RefreshCw,
        '凭证由槽内客户端管理，面板不能刷新'
      ),
      unavailable('package', '打包 JSON', Download, '原生槽不提供凭证导出'),
      unavailable(
        'assign',
        '分配给租户',
        UserRoundPlus,
        '原生槽不支持租户分配'
      ),
      note('supplier', '标记供应商', Tag),
      note('expiry', '设置订阅到期', CalendarClock),
      unavailable(
        'active',
        '设为活跃',
        Star,
        '原生槽按 API Key 绑定，不能设为面板默认实例'
      ),
    ],
    [
      {
        key: 'service',
        label: '恢复服务',
        icon: LifeBuoy,
        run: () => command('service', [slot]),
      },
    ],
    runtime,
    [
      {
        key: 'recover',
        label: '恢复状态',
        icon: RotateCcw,
        disabled: !ready,
        title: ready ? '重新检查当前槽的出口和授权' : off,
        run: () => command('recover', [slot]),
      },
      unavailable('reset', '重置实例', RotateCcw, '原生槽不支持重置实例', true),
      {
        key: 'remove',
        label: lifecycle.delete,
        icon: Trash2,
        destructive: true,
        disabled: !canRun(slot, 'delete'),
        title:
          busy ||
          (!canRun(slot, 'delete')
            ? '仅可移除已停止、无连接且节点允许移除的槽位'
            : undefined),
        run: () => command('delete', [slot]),
      },
    ],
  ]
}

/** 行尾扩展菜单；破坏性操作收在最后一条分隔线之后。 */
export function VmActionMenu({
  vm,
  className,
}: {
  vm: Vm
  className?: string
}) {
  const actions = useVmActions()
  const perms = useVmPerms(actions.perms)
  const moreBtnRef = useRef<HTMLButtonElement>(null)
  if (actions.readOnly === true) return null
  const native = terminalRow(vm)
  if (native)
    return (actions.isAdmin ?? perms.admin) ? (
      <TerminalActionMenu slot={native.slot} className={className} />
    ) : null
  return renderSlotMenu({
    groups: slotMenuGroups(vm, actions, perms),
    label: vm.gemini ? vm.name || vm.id : vm.id,
    className,
    moreBtnRef,
  })
}

export function TerminalActionMenu({
  slot,
  className,
}: {
  slot: TerminalSlot
  className?: string
}) {
  const command = useTerminalCommand()
  const moreBtnRef = useRef<HTMLButtonElement>(null)
  if (!command) return null
  return renderSlotMenu({
    groups: terminalMenuGroups(slot, command),
    label: slot.id,
    className,
    moreBtnRef,
  })
}

function renderSlotMenu({
  moreBtnRef,
  groups,
  label,
  className,
}: {
  moreBtnRef: RefObject<HTMLButtonElement | null>
  groups: SlotMenuItem[][]
  label: string
  className?: string
}) {
  if (!groups.length) return null
  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <Button
              ref={moreBtnRef}
              type='button'
              size='icon'
              variant='ghost'
              className={cn(
                'relative size-7 text-muted-foreground pointer-coarse:size-9 pointer-coarse:after:min-h-11 pointer-coarse:after:min-w-11',
                className
              )}
              aria-label={`更多操作 ${label}`}
              onClick={(e) => e.stopPropagation()}
            >
              <MoreHorizontal className='size-4' />
            </Button>
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent>更多操作</TooltipContent>
      </Tooltip>
      <DropdownMenuContent
        align='end'
        className='w-44'
        onClick={(e) => e.stopPropagation()}
      >
        {groups.map((items, i) => (
          <Fragment key={items[0].key}>
            {i ? <DropdownMenuSeparator /> : null}
            {items.map((item) => (
              <DropdownMenuItem
                key={item.key}
                variant={item.destructive ? 'destructive' : 'default'}
                disabled={item.disabled}
                title={item.title}
                aria-description={item.title}
                className={
                  item.disabled && item.title
                    ? 'data-disabled:pointer-events-auto data-disabled:cursor-not-allowed'
                    : undefined
                }
                onSelect={() => item.run(moreBtnRef.current)}
              >
                <item.icon className={item.iconClass} />
                {item.label}
              </DropdownMenuItem>
            ))}
          </Fragment>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
