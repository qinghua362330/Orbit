import { useCallback, useEffect, useMemo, useState } from 'react'
import type { Vm } from '@/types/panel-vm'
import {
  ArrowLeft,
  ArrowRight,
  LayoutGrid,
  LayoutList,
  Plus,
  Search,
  SlidersHorizontal,
  X,
} from 'lucide-react'
import { linuxTerminals } from '@/lib/deployment'
import { slotCodeOf } from '@/lib/vm-kind'
import { Button } from '@/components/ui/button'
import { Main } from '@/components/layout/main'
import { QueryGate } from '@/components/query-gate'
import {
  buildSupplierFilterOptions,
  matchesSupplierFilter,
} from '@/features/afo/types'
import { capabilitiesFor } from '@/features/auth/capabilities'
import { GeminiListNotice } from '@/features/vm/gemini-list-notice'
import { VmListSkeleton } from '@/features/vm/list-skeleton'
import { TerminalCommands } from '@/features/vm/terminal-commands'
import { useTerminalInventory } from '@/features/vm/terminal-slot-list'
import {
  terminalClusterWarning,
  useTerminalSlots,
} from '@/features/vm/terminal-slots'
import { terminalRow } from '@/features/vm/terminal-vm'
import { useVmSlots } from '@/features/vm/use-vm-slots'
import { useVmBatch, VmBatchToolbar } from '@/features/vm/vm-batch'
import { canUseVmBatch } from '@/features/vm/vm-batch-selection'
import { fleetSummary, groupSlots } from '@/features/vm/vm-brief-model'
import { StateMark } from '@/features/vm/vm-brief-parts'
import { VmInventoryNotice } from '@/features/vm/vm-inventory-notice'
import { useVmListDialogs } from '@/features/vm/vm-list-dialogs'
import {
  PLATFORM_LABELS,
  VM_PLATFORMS,
  type VmPlatform,
} from '@/features/vm/vm-platform'
import { POOLS } from '@/features/vm/vm-posture'
import { VM_STATES, type VmListState } from '@/features/vm/vm-rack-model'
import { filterVms, matchesKind, sortVms } from '@/features/vm/vm-table'
import {
  applyTreeMove,
  buildTree,
  treeIds,
  useTreePrefs,
  type TreeMove,
} from '@/features/vm/vm-tree-model'
import { VendorIcon } from '@/features/vm/vm-vendor-icon'
import { HeaderActions } from './header-slot'
import {
  BOARD_METRICS,
  MOBILE_VM_DEFAULTS,
  useMobileVmPrefs,
} from './mobile-prefs'
import { SlotStage } from './slot-stage'
import { VmBoard } from './vm-board'
import { VmOptions } from './vm-options'
import { MobileVmRows } from './vm-rows'
import type { OpenedSlot } from './vm-sheet'

const STATES = Object.keys(VM_STATES) as VmListState[]

/**
 * 手机版虚拟机页：列表和全景图。选择存在手机自己的偏好里；分支方式、自定义顺序和
 * 收起记录和电脑版方格树共用一份。
 */
export function MobileVmPage({ platform }: { platform?: VmPlatform }) {
  const data = useVmSlots()
  const { me, vmsQ, gemini, isAdmin, readOnly, slots: regular, loaded } = data
  const [prefs, patch] = useMobileVmPrefs()
  const [tree, setTree] = useTreePrefs()
  const [q, setQ] = useState('')
  const [finding, setFinding] = useState(false)
  const [optionsOpen, setOptionsOpen] = useState(false)
  const [opened, setOpened] = useState<OpenedSlot | null>(null)
  const [ordering, setOrdering] = useState(false)
  const [orderingId, setOrderingId] = useState<string | null>(null)
  const {
    slots: allTerminals,
    failed: terminalFailed,
    pending: terminalPending,
    clusterUnavailable,
  } = useTerminalSlots()
  const role = me.data?.role
  const board = prefs.view === 'board'
  const { metric, filter, sort, dir, supplier, pin, showCode } = prefs
  // Google 只对管理员开放。
  const kind = prefs.platform === 'gemini' && !isAdmin ? 'all' : prefs.platform
  const dialogs = useVmListDialogs(kind, (next) => patch({ platform: next }))
  const showTerminals = kind === 'all' || kind === 'claude'
  const {
    slots,
    act,
    watch: watchTerminals,
    dialogs: terminalDialogs,
  } = useTerminalInventory(regular, readOnly ? undefined : allTerminals)
  useEffect(() => {
    document.title = '虚拟机 · Orbit'
  }, [])
  // 别的页面带着平台链过来时按它看。
  useEffect(() => {
    if (platform) patch({ platform })
  }, [platform, patch])
  // 等所有清单完整加载再清除失效筛选，避免节点离线时丢失偏好。
  const inventoryIncomplete =
    terminalPending || (isAdmin && terminalFailed) || clusterUnavailable
  useEffect(() => {
    if (!loaded || gemini.isError || inventoryIncomplete) return
    if (supplier === 'all' || supplier === 'untagged') return
    const known = buildSupplierFilterOptions(slots).options.some(
      (option) => option.id === supplier
    )
    if (!known) patch({ supplier: 'all' })
  }, [loaded, gemini.isError, inventoryIncomplete, supplier, slots, patch])

  const canCreate =
    role === 'admin' || (role === 'user' && (me.data?.vm_create_quota || 0) > 0)
  const canBatch = canUseVmBatch(role)
  const canGroupByNode =
    me.data != null && capabilitiesFor(me.data).revealNode === true
  const sorted = useMemo(() => sortVms(slots, sort, dir), [slots, sort, dir])
  const scoped = useMemo(
    () =>
      readOnly
        ? sorted
        : sorted.filter((vm) => matchesSupplierFilter(vm, supplier)),
    [readOnly, sorted, supplier]
  )
  const counts = useMemo(
    () => fleetSummary(scoped.filter((vm) => matchesKind(vm, kind))).counts,
    [scoped, kind]
  )
  const list = useMemo(
    () => filterVms(scoped, q, filter, kind),
    [scoped, q, filter, kind]
  )
  // 三套数据源独立加载。VM 清单较慢或失败时，仍可操作先返回的原生槽。
  const showIndependentFirst =
    (kind === 'all' && list.some((vm) => vm.gemini)) ||
    (showTerminals && !readOnly && !!allTerminals?.length)
  const waitingForTerminal =
    showTerminals && !readOnly && terminalPending && !slots.length
  const rows = useMemo(
    () => (board ? [] : groupSlots(list, pin).flatMap((group) => group.vms)),
    [board, list, pin]
  )
  // 整张图都画出来，不符合筛选的变淡：位置不动才认得出是哪台。
  const branches = useMemo(
    () =>
      board
        ? buildTree(
            sorted,
            {
              groupBy: canGroupByNode ? tree.groupBy : 'platform',
              manual: tree.manual,
              order: tree.order,
              branches: tree.branches,
            },
            pin
          )
        : [],
    [board, sorted, canGroupByNode, tree, pin]
  )
  const hits = useMemo(() => new Set(list.map((vm) => vm.id)), [list])
  const orderedIds = useMemo(
    () =>
      board
        ? treeIds(branches, tree.collapsed).filter((id) => hits.has(id))
        : rows.map((vm) => vm.id),
    [board, branches, tree.collapsed, hits, rows]
  )
  const slotById = useMemo(
    () => new Map(slots.map((vm) => [vm.id, vm])),
    [slots]
  )
  // 列表和方格共用只读快照。筛掉或折叠的槽不轮询。
  useEffect(() => {
    watchTerminals(
      showTerminals
        ? orderedIds.filter((id) => terminalRow(slotById.get(id)))
        : []
    )
  }, [watchTerminals, showTerminals, orderedIds, slotById])
  const batch = useVmBatch({
    enabled: canBatch,
    slotById,
    visible: list,
    orderedIds,
  })
  const { selection, clear: clearSelection } = batch
  // 换了筛选就是换了一批目标，已选要清掉，免得误伤看不见的槽位。
  const changeRange = (next: Parameters<typeof patch>[0]) => {
    patch(next)
    clearSelection()
  }
  const reset = () => {
    setQ('')
    setFinding(false)
    changeRange({
      filter: MOBILE_VM_DEFAULTS.filter,
      platform: MOBILE_VM_DEFAULTS.platform,
      supplier: MOBILE_VM_DEFAULTS.supplier,
    })
  }
  const openSlot = useCallback(
    (vm: Vm) => {
      const native = terminalRow(vm)?.slot
      if (native)
        return act(native.state === 'ready' ? 'terminal' : 'usage', [native])
      setOpened({ id: vm.id })
    },
    [act]
  )
  const toggle = selection?.onToggle
  const tapTile = useCallback(
    (vm: Vm) => {
      if (ordering) setOrderingId(vm.id)
      else if (toggle) toggle(vm.id)
      else openSlot(vm)
    },
    [ordering, toggle, openSlot]
  )
  const move = (next: TreeMove) => setTree(applyTreeMove(branches, tree, next))
  /** 不拖也能调：把选中的那格和同组的前一格或后一格换位置。 */
  const group = branches
    .flatMap((branch) => branch.groups)
    .find((item) => item.vms.some((vm) => vm.id === orderingId))
  const at = group?.vms.findIndex((vm) => vm.id === orderingId) ?? -1
  const nudge = (side: TreeMove['side']) => {
    const to = group?.vms[side === 'before' ? at - 1 : at + 1]
    if (orderingId && to)
      move({ kind: 'tile', from: orderingId, to: to.id, side })
  }
  const orderingVm = orderingId ? slotById.get(orderingId) : undefined

  const platforms = (
    <div role='group' aria-label='平台' className='m-pfs'>
      {(['all', ...VM_PLATFORMS] as const)
        .filter((key) => key !== 'gemini' || isAdmin)
        .map((key) => {
          const count = scoped.filter((vm) => matchesKind(vm, key)).length
          return (
            <button
              key={key}
              type='button'
              aria-pressed={kind === key}
              aria-label={`${key === 'all' ? '全部' : PLATFORM_LABELS[key]}，${count} 台`}
              onClick={() => changeRange({ platform: key })}
            >
              {key === 'all' ? '全部' : <VendorIcon pool={POOLS[key]} />}
              <b>{count}</b>
            </button>
          )
        })}
    </div>
  )
  const find = (autoFocus: boolean) => (
    <label className='m-find'>
      <Search aria-hidden />
      <input
        type='search'
        value={q}
        autoFocus={autoFocus}
        autoComplete='off'
        data-1p-ignore
        data-lpignore='true'
        aria-label='搜索虚拟机'
        placeholder={readOnly ? '编号、邮箱、名称' : '编号、邮箱、供应商、代理'}
        onChange={(e) => setQ(e.target.value)}
      />
    </label>
  )
  const state = (key: VmListState | 'all') => ({
    type: 'button' as const,
    'aria-pressed': filter === key,
    onClick: () => changeRange({ filter: filter === key ? 'all' : key }),
  })

  const views = (
    <div role='group' aria-label='视图' className='m-view'>
      {(
        [
          ['list', '列表', LayoutList],
          ['board', '全景图', LayoutGrid],
        ] as const
      ).map(([key, label, Icon]) => (
        <button
          key={key}
          type='button'
          aria-label={label}
          aria-pressed={prefs.view === key}
          onClick={() => {
            if (prefs.view === key) return
            patch({ view: key })
            setOpened(null)
            setOrdering(false)
            window.scrollTo(0, 0)
          }}
        >
          <Icon aria-hidden />
        </button>
      ))}
    </div>
  )
  return (
    <TerminalCommands.Provider value={act}>
      <Main fluid className='vm-ed ve-page m-page m-vms grow'>
        <h1 className='sr-only'>虚拟机</h1>
        <HeaderActions>
          {views}
          {linuxTerminals && canCreate && !readOnly && (
            <button
              type='button'
              className='m-x'
              aria-label='创建槽位'
              onClick={dialogs.openCreate}
            >
              <Plus aria-hidden />
            </button>
          )}
          <button
            type='button'
            className='m-x'
            aria-label='显示和操作'
            onClick={() => setOptionsOpen(true)}
          >
            <SlidersHorizontal aria-hidden />
          </button>
        </HeaderActions>
        {showTerminals && clusterUnavailable && (
          <p role='alert' className='px-4 py-2 text-sm text-destructive'>
            {terminalClusterWarning}
          </p>
        )}
        {linuxTerminals && isAdmin && showTerminals && terminalFailed && (
          <p className='px-4 py-2 text-sm text-destructive' role='alert'>
            Claude Code 终端服务暂时不可用，请稍后重试。
          </p>
        )}
        {showIndependentFirst && (
          <VmInventoryNotice
            loading={vmsQ.isLoading}
            error={vmsQ.error}
            onRetry={() => void vmsQ.refetch()}
          />
        )}
        <QueryGate
          loading={
            kind === 'gemini'
              ? gemini.isLoading
              : waitingForTerminal || (vmsQ.isLoading && !showIndependentFirst)
          }
          error={kind === 'gemini' || showIndependentFirst ? null : vmsQ.error}
          onRetry={() => void vmsQ.refetch()}
          skeleton={<VmListSkeleton />}
        >
          <search aria-label='筛选槽位' className='m-stick'>
            {board ? (
              <>
                <div role='group' aria-label='状态' className='m-counts'>
                  {STATES.map((key) => (
                    <button key={key} {...state(key)}>
                      <b data-state={key}>{counts[key]}</b>
                      <span>
                        <StateMark state={key} />
                        {VM_STATES[key].label}
                      </span>
                    </button>
                  ))}
                </div>
                <div className='flex items-center gap-1'>
                  {finding ? find(true) : platforms}
                  <button
                    type='button'
                    className='m-x'
                    aria-label={finding ? '关闭搜索' : '搜索虚拟机'}
                    onClick={() => {
                      setFinding(!finding)
                      setQ('')
                    }}
                  >
                    {finding ? <X aria-hidden /> : <Search aria-hidden />}
                  </button>
                </div>
              </>
            ) : (
              <>
                {find(false)}
                {platforms}
                <div role='group' aria-label='状态' className='m-seg'>
                  <button {...state('all')}>全部</button>
                  {STATES.map((key) => (
                    <button key={key} {...state(key)}>
                      {VM_STATES[key].label}
                      <small>{counts[key]}</small>
                    </button>
                  ))}
                </div>
              </>
            )}
            {!readOnly && supplier !== 'all' ? (
              <button
                type='button'
                className='m-chip'
                onClick={() => changeRange({ supplier: 'all' })}
              >
                正在按供应商筛选
                <X aria-hidden />
                <span className='sr-only'>取消</span>
              </button>
            ) : null}
          </search>
          <GeminiListNotice
            kind={kind}
            isAdmin={isAdmin}
            failed={gemini.isError}
            inventory={data.geminiInventory}
            needsMaintenance={Boolean(data.geminiNeedsMaintenance)}
          />
          <SlotStage
            data={data}
            dialogs={dialogs}
            batch={batch}
            showSlotCode={showCode}
            order={orderedIds.filter((id) => !terminalRow(slotById.get(id)))}
            peek={board}
            opened={opened}
            onOpen={setOpened}
          >
            {list.length || (board && ordering) ? null : (
              <div className='m-empty'>
                <p>
                  {slots.length ? '没有符合条件的虚拟机。' : '还没有虚拟机。'}
                </p>
                {slots.length ? (
                  <Button type='button' variant='outline' onClick={reset}>
                    清除筛选条件
                  </Button>
                ) : canCreate ? (
                  <Button type='button' onClick={dialogs.openCreate}>
                    创建槽位
                  </Button>
                ) : null}
              </div>
            )}
            {board ? (
              <VmBoard
                tree={branches}
                hits={hits}
                metric={metric}
                showCode={showCode}
                collapsed={tree.collapsed}
                openId={opened?.id ?? null}
                selection={selection}
                ordering={ordering}
                orderingId={orderingId}
                onTap={tapTile}
                onCollapse={(key) =>
                  setTree(({ collapsed }) => ({
                    collapsed: collapsed.includes(key)
                      ? collapsed.filter((item) => item !== key)
                      : [...collapsed, key],
                  }))
                }
                onMove={move}
              />
            ) : (
              <MobileVmRows
                vms={rows}
                showCode={showCode}
                openId={opened?.id ?? null}
                selection={selection}
                onOpen={openSlot}
              />
            )}
          </SlotStage>
          {selection ? (
            <div className='m-dock m-batch'>
              <VmBatchToolbar batch={batch} visible={list} role={role} />
            </div>
          ) : ordering ? (
            <div className='m-dock m-order'>
              <p role='status'>
                {orderingVm
                  ? `已选 ${slotCodeOf(orderingVm) || orderingVm.id}`
                  : '先点选一台，再按住它拖动，或用箭头移动。只在同一状态里换位置。'}
              </p>
              <Button
                type='button'
                variant='outline'
                aria-label='前移一格'
                disabled={at <= 0}
                onClick={() => nudge('before')}
              >
                <ArrowLeft aria-hidden />
              </Button>
              <Button
                type='button'
                variant='outline'
                aria-label='后移一格'
                disabled={at < 0 || at >= (group?.vms.length ?? 0) - 1}
                onClick={() => nudge('after')}
              >
                <ArrowRight aria-hidden />
              </Button>
              <Button type='button' onClick={() => setOrdering(false)}>
                完成
              </Button>
            </div>
          ) : board ? (
            <div className='m-dock'>
              <div role='group' aria-label='方格显示' className='m-seg'>
                {BOARD_METRICS.map(([key, label]) => (
                  <button
                    key={key}
                    type='button'
                    aria-pressed={metric === key}
                    onClick={() => patch({ metric: key })}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
          ) : null}
          <VmOptions
            open={optionsOpen}
            onOpenChange={setOptionsOpen}
            prefs={prefs}
            onPrefs={(next) =>
              'supplier' in next ? changeRange(next) : patch(next)
            }
            tree={tree}
            onTree={setTree}
            slots={slots}
            isAfoMode={
              me.data?.backend_mode === 'afo' ||
              me.data?.afo_mode?.enabled === true
            }
            isAdmin={isAdmin}
            terminalMode={!!allTerminals && !linuxTerminals}
            readOnly={readOnly}
            canCreate={canCreate}
            canBatch={canBatch}
            canGroupByNode={canGroupByNode}
            onCreate={() => dialogs.openCreate()}
            onBatch={() => {
              setOrdering(false)
              setOpened(null)
              batch.enter()
            }}
            onOrder={() => {
              batch.exit()
              setOpened(null)
              setOrderingId(null)
              setOrdering(true)
            }}
          />
        </QueryGate>
      </Main>
      {terminalDialogs}
    </TerminalCommands.Provider>
  )
}
