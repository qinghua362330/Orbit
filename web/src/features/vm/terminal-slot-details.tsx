import { lazy, Suspense, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { Copy, RefreshCw } from 'lucide-react'
import { toast } from 'sonner'
import { api } from '@/lib/api'
import { copyText } from '@/lib/clipboard'
import { linuxTerminals, publicApiBase } from '@/lib/deployment'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetTitle,
} from '@/components/ui/sheet'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { CopyButton, CopyChip } from '@/components/copy-chip'
import { WsTerminal } from '@/components/ws-terminal-lazy'
import { Field } from './detail-section-primitives'
import {
  updateSelection,
  type ProbeSelections,
  type ProbeTarget,
} from './terminal-history'
import { TerminalIntegrity } from './terminal-integrity'
import { TerminalLoginField } from './terminal-login-field'
import { terminalCliModel, terminalModelOptions } from './terminal-models'
import {
  isProbeProtocol,
  probeBody,
  probeProtocols,
  protocolByPath,
  type ProbeProtocol,
} from './terminal-probe-protocol'
import { TerminalProxyBinding } from './terminal-proxy-field'
import { terminalQuotaBoundary } from './terminal-quota'
import { TerminalQuotaCard } from './terminal-quota-card'
import { useTerminalReadings } from './terminal-readings'
import { TerminalSlotUsage } from './terminal-slot-usage'
import {
  terminalModes,
  terminalPath,
  terminalStates,
  terminalStatus,
  type TerminalSlot,
} from './terminal-slots'
import {
  canReadSubscription,
  refreshTerminalSubscription,
} from './terminal-subscription'
import { TerminalTelemetryEditor } from './terminal-telemetry-editor'
import { terminalVm } from './terminal-vm'
import { TierBadge } from './vm-brief-parts'
import { useCloseGuard } from './vm-write-guard'

export type TerminalSection = 'terminal' | 'api' | 'usage' | 'telemetry'

const TerminalProbeCard = lazy(() =>
  import('./terminal-probe-card').then((m) => ({
    default: m.TerminalProbeCard,
  }))
)

export function TerminalSlotDetails({
  vm,
  section,
  login = false,
  allowDispatch,
  close,
}: {
  vm: TerminalSlot
  section: TerminalSection
  login?: boolean
  allowDispatch?: boolean
  close: () => void
}) {
  const client = useQueryClient()
  const guard = useCloseGuard((open) => {
    if (!open) close()
  })
  const [quotaBoundary] = useState(() => terminalQuotaBoundary(client, vm))
  const [visited, setVisited] = useState(section === 'terminal')
  const [openedApi, setOpenedApi] = useState(section === 'api')
  const [openedUsage, setOpenedUsage] = useState(section === 'usage')
  const [tab, setTab] = useState<TerminalSection>(section)
  const terminalTab = useRef<HTMLButtonElement>(null)
  function showTerminal() {
    quotaBoundary.enter()
    setVisited(true)
    setTab('terminal')
    // 授权表单收起、终端标签可见后再滚动，不重建已经打开的会话。
    requestAnimationFrame(() => {
      terminalTab.current?.focus({ preventScroll: true })
      terminalTab.current?.scrollIntoView({ block: 'start' })
    })
  }
  const [sending, setSending] = useState(false)
  const [route, setRoute] = useState<ProbeProtocol>('messages')
  // 只在选择历史时读取草稿标记。消息正文始终留在各自的输入组件。
  const drafts = useRef<Partial<Record<ProbeProtocol, boolean>>>({})
  const [pending, setPending] = useState<ProbeTarget>()
  const pendingLabel = protocolByPath(pending?.path)?.[1]
  const [selections, setSelections] = useState<ProbeSelections>({})
  const root = terminalPath(vm.id)
  const [reading] = useTerminalReadings([vm])
  const catalog = useQuery(terminalModelOptions(vm, tab === 'api'))
  const [choice, setChoice] = useState('')
  const readingModel =
    vm.mode === 'native' && vm.state === 'ready' && catalog.isPending
  const { choices = [], preferred = readingModel ? '' : vm.model } =
    catalog.data ?? {}
  const model = choices.includes(choice) ? choice : preferred
  function resume(target: ProbeTarget, discard = false) {
    const protocol = protocolByPath(target.path)?.[0]
    if (!protocol || sending || vm.state !== 'ready') return
    if (drafts.current[protocol] && !discard) {
      setPending(target)
      return
    }
    setPending(undefined)
    drafts.current[protocol] = false
    setRoute(protocol)
    setSelections((current) => updateSelection(current, protocol, target))
    setOpenedApi(true)
    setTab('api')
  }
  return (
    <Sheet open onOpenChange={guard}>
      <SheetContent
        className='vm-ed ve-drawer overflow-y-auto sm:max-w-none [&>*]:shrink-0'
        style={{ width: 'min(920px, 100vw)' }}
        onEscapeKeyDown={(e) => {
          if ((e.target as Element)?.closest?.('.xterm')) e.preventDefault()
        }}
      >
        <header>
          <div className='flex items-center gap-2'>
            <SheetTitle className='ve-ell text-lg'>{vm.name}</SheetTitle>
            {vm.mode === 'native' ? (
              <TierBadge
                vm={terminalVm(vm, undefined, undefined, reading.subscription)}
              />
            ) : null}
            {canReadSubscription(vm) ? (
              <Button
                type='button'
                variant='ghost'
                size='icon'
                className='size-6'
                aria-label='刷新套餐'
                title='刷新套餐'
                loading={reading.fetching}
                onClick={() => refreshTerminalSubscription(client, vm)}
              >
                <RefreshCw className='size-3.5' />
              </Button>
            ) : null}
          </div>
          <SheetDescription className='mt-1 text-xs'>
            {terminalStatus(vm)} · {terminalModes[vm.mode]} ·{' '}
            {vm.platform === 'kvm' && vm.state === 'booting'
              ? '虚拟机启动可能需要几分钟。'
              : vm.mode === 'native' && tab === 'terminal'
                ? linuxTerminals
                  ? '首次使用请展开「Claude Code 授权」，也可以直接在终端登录。'
                  : '工具权限由官方客户端管理'
                : tab === 'api'
                  ? model || '接口'
                  : vm.model}
          </SheetDescription>
        </header>
        <TerminalProxyBinding vm={vm} />
        {vm.mode === 'native' ? (
          <TerminalLoginField
            vm={vm}
            initialOpen={login}
            onShowTerminal={showTerminal}
          />
        ) : null}
        <Tabs
          value={tab}
          className='min-h-[22rem] flex-1 gap-4 p-4 sm:p-6'
          onValueChange={(value) => {
            if (tab === 'terminal' && value !== 'terminal')
              quotaBoundary.leave()
            if (value === 'terminal') quotaBoundary.enter()
            setTab(value as TerminalSection)
            if (value === 'terminal') setVisited(true)
            if (value === 'api') setOpenedApi(true)
            if (value === 'usage') setOpenedUsage(true)
          }}
        >
          <TabsList aria-label='终端槽位详情'>
            <TabsTrigger ref={terminalTab} value='terminal'>
              终端
            </TabsTrigger>
            <TabsTrigger value='usage'>用量</TabsTrigger>
            <TabsTrigger value='api'>接口</TabsTrigger>
            {vm.mode === 'native' && (
              <TabsTrigger value='telemetry'>遥测</TabsTrigger>
            )}
          </TabsList>
          {/* 查看用量和接口时保留已经打开的 PTY；查询额度不启动交互式终端。 */}
          <TabsContent
            value='terminal'
            forceMount={visited || undefined}
            className='min-h-0 data-[state=inactive]:hidden'
          >
            {vm.state === 'ready' ? (
              <WsTerminal
                ticketPath={root + '/ticket'}
                socketPath={root + '/ws'}
                onConnectionChange={(open) =>
                  quotaBoundary.connection(open, tab === 'terminal')
                }
              />
            ) : (
              <p className='text-sm text-muted-foreground'>
                {vm.detail || terminalStates[vm.state]}，启动完成后可使用终端。
              </p>
            )}
          </TabsContent>
          <TabsContent
            value='usage'
            forceMount={openedUsage || undefined}
            className='min-h-0 overflow-y-auto data-[state=inactive]:hidden'
          >
            {vm.mode === 'native' ? (
              <div className='mb-4'>
                <TerminalQuotaCard
                  slot={vm}
                  active={tab === 'usage'}
                  reading={reading}
                />
              </div>
            ) : null}
            <TerminalSlotUsage
              vm={vm}
              allowDispatch={allowDispatch}
              onResume={resume}
              busy={sending}
              active={tab === 'usage'}
            />
          </TabsContent>
          {vm.mode === 'native' ? (
            <TabsContent value='telemetry' className='min-h-0 overflow-y-auto'>
              <TerminalTelemetryEditor slot={vm} expanded />
              <Link
                to='/settings/$tab'
                params={{ tab: 'anthropic-telemetry' }}
                className='mt-3 inline-flex text-sm text-primary underline underline-offset-4'
              >
                管理所有原生槽的遥测
              </Link>
            </TabsContent>
          ) : null}
          <TabsContent
            value='api'
            forceMount={openedApi || undefined}
            className='min-h-0 overflow-y-auto data-[state=inactive]:hidden'
          >
            <TerminalApi
              vm={{ ...vm, model }}
              active={tab === 'api'}
              models={catalog.data?.choices}
              modelError={catalog.isError}
              onModel={setChoice}
              refreshing={catalog.isFetching}
              onRefresh={() => void catalog.refetch()}
              route={route}
              onRoute={setRoute}
              sending={sending}
              onDraft={(protocol, dirty) => {
                drafts.current[protocol] = dirty
              }}
              selections={selections}
              onSending={setSending}
              onReset={(protocol) =>
                setSelections((current) => updateSelection(current, protocol))
              }
            />
          </TabsContent>
        </Tabs>
        <ConfirmDialog
          open={!!pending}
          onOpenChange={(open) => {
            if (!open) setPending(undefined)
          }}
          title={'切换 ' + pendingLabel + ' 会话？'}
          desc='切换会清空该协议未发送的草稿和附件。其他协议的草稿会保留。'
          confirmText='清空并切换'
          disabled={sending || vm.state !== 'ready'}
          handleConfirm={() => {
            if (pending) resume(pending, true)
          }}
        />
      </SheetContent>
    </Sheet>
  )
}

export function TerminalApi({
  vm,
  active = true,
  models,
  modelError,
  onModel,
  refreshing,
  onRefresh,
  route,
  onRoute,
  sending,
  onDraft,
  selections,
  onSending,
  onReset,
}: {
  vm: TerminalSlot
  active?: boolean
  models?: string[]
  modelError?: boolean
  onModel?: (model: string) => void
  refreshing?: boolean
  onRefresh?: () => void
  route: ProbeProtocol
  onRoute: (route: ProbeProtocol) => void
  sending: boolean
  onDraft: (protocol: ProbeProtocol, dirty: boolean) => void
  selections: ProbeSelections
  onSending: (busy: boolean) => void
  onReset: (protocol: ProbeProtocol) => void
}) {
  const [copying, setCopying] = useState(false)
  const base = publicApiBase()
  const endpoint = base + '/v1/' + route
  const anthropic = route === 'messages'
  const port = location.port || (location.protocol === 'https:' ? '443' : '80')
  const localClient = !vm.model
    ? ''
    : linuxTerminals
      ? [
          'env -u ANTHROPIC_API_KEY -u CLAUDE_CODE_OAUTH_TOKEN',
          '  -u CLAUDE_CODE_USE_BEDROCK -u CLAUDE_CODE_USE_VERTEX -u CLAUDE_CODE_USE_FOUNDRY',
          '  ANTHROPIC_BASE_URL="' + base + '"',
          '  ANTHROPIC_AUTH_TOKEN="${SLOT_API_KEY:?请先设置 SLOT_API_KEY}"',
          '  CLAUDE_CODE_MAX_RETRIES=0 ENABLE_TOOL_SEARCH=false claude --model ' +
            terminalCliModel(vm.model),
        ].join(' ' + String.fromCharCode(92) + '\n')
      : [
          'python3 -B terminal/local_client.py --port ' + port,
          vm.mode === 'demo' ? '--check' : '--project .',
        ].join(' ')
  const curl = !vm.model
    ? ''
    : [
        'curl -N ' + endpoint,
        '  -H "' +
          (anthropic ? 'x-api-key: ' : 'Authorization: Bearer ') +
          '$SLOT_API_KEY"',
        ...(anthropic ? ["  -H 'anthropic-version: 2023-06-01'"] : []),
        "  -H 'Content-Type: application/json'",
        "  -d '" +
          JSON.stringify(probeBody(route, vm.model, '你好')).replace(
            /'/g,
            "'\\''"
          ) +
          "'",
      ].join(' ' + String.fromCharCode(92) + '\n')

  async function copyKey() {
    setCopying(true)
    try {
      // 始终按点击取值，不写入 DOM、React 状态、查询缓存或示例命令。
      const value = api<{ key: string }>(terminalPath(vm.id) + '/key', {
        cache: 'no-store',
        mode: 'same-origin',
        redirect: 'error',
      }).then(({ key }) => {
        if (!key) throw new Error('未分配密钥')
        return key
      })
      if (typeof ClipboardItem !== 'undefined' && navigator.clipboard?.write) {
        await navigator.clipboard.write([
          new ClipboardItem({
            'text/plain': value.then(
              (key) => new Blob([key], { type: 'text/plain' })
            ),
          }),
        ])
      } else if (!(await copyText(await value))) {
        throw new Error('无法写入剪贴板')
      }
      toast.success('已复制 API Key')
    } catch {
      toast.error('复制失败，请检查密钥状态和剪贴板权限。')
    } finally {
      setCopying(false)
    }
  }
  const probe =
    vm.state === 'ready' ? (
      <Suspense
        fallback={
          <p role='status' className='text-sm'>
            正在打开测试对话…
          </p>
        }
      >
        <TerminalProbeCard
          vm={vm}
          active={active}
          protocol={route}
          selections={selections}
          onDraft={onDraft}
          onSending={onSending}
          onReset={onReset}
        />
      </Suspense>
    ) : null
  return (
    <div className='space-y-4'>
      <Tabs
        value={route}
        onValueChange={(value) => {
          if (!sending && isProbeProtocol(value)) onRoute(value)
        }}
      >
        <TabsList aria-label='接口协议'>
          {probeProtocols.map(([path, label]) => (
            <TabsTrigger
              key={path}
              value={path}
              disabled={sending}
              className='flex-none max-[360px]:px-1.5 max-[360px]:text-xs'
            >
              {label}
            </TabsTrigger>
          ))}
        </TabsList>
      </Tabs>
      {vm.mode === 'native' && vm.state === 'ready' && onModel && (
        <div className='flex min-w-0 flex-wrap items-center gap-2'>
          {vm.model ? (
            <>
              <Label htmlFor='terminal-api-model'>新对话模型</Label>
              <Select
                value={vm.model}
                disabled={sending || refreshing || !models || models.length < 2}
                onValueChange={onModel}
              >
                <SelectTrigger
                  id='terminal-api-model'
                  className='max-w-full min-w-0'
                  size='sm'
                >
                  <SelectValue>{vm.model}</SelectValue>
                </SelectTrigger>
                <SelectContent>
                  {models?.map((id) => (
                    <SelectItem key={id} value={id}>
                      {id}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </>
          ) : (
            <span role='status' className='text-sm text-muted-foreground'>
              {models
                ? '此 Key 暂无可用模型，请检查密钥的模型权限。'
                : '正在读取模型列表…'}
            </span>
          )}
          <Button
            type='button'
            variant='ghost'
            size='sm'
            aria-label='刷新模型列表'
            loading={refreshing}
            disabled={sending}
            onClick={onRefresh}
          >
            刷新列表
          </Button>
          {modelError && (
            <p role='status' className='text-xs text-muted-foreground'>
              {models
                ? '刷新失败，已保留上次结果。'
                : '暂时无法读取模型列表，先使用槽位默认模型。'}
            </p>
          )}
        </div>
      )}
      {probe}
      <TerminalIntegrity vm={vm} />
      {localClient &&
        vm.mode !== 'deepseek' &&
        (!linuxTerminals || vm.mode === 'native') && (
          <details className='rounded-lg border px-3 py-2 text-xs'>
            <summary className='cursor-pointer leading-6 font-medium'>
              {linuxTerminals
                ? '接入本地项目的 MCP 和 Skill'
                : vm.mode === 'demo'
                  ? '在 Mac 上自测 MCP 和 Skill'
                  : '接入 Mac 上的 MCP 和 Skill'}
            </summary>
            <div className='mt-2 space-y-2 leading-5 text-muted-foreground'>
              <p>
                {linuxTerminals
                  ? '在本地安装 Claude Code，把本槽 Key 设为 SLOT_API_KEY，再到受信任的项目目录运行下方命令。'
                  : '在 Mac 的 Orbit 项目目录运行下面的命令，按提示粘贴本槽 Key。需要已安装本机 Claude Code。'}
              </p>
              <div className='flex items-center gap-2 rounded-md bg-muted px-3 py-2'>
                <code className='min-w-0 flex-1 break-all text-foreground'>
                  {localClient}
                </code>
                <CopyButton text={localClient} label='复制本机接入命令' />
              </div>
              <p>
                {linuxTerminals
                  ? '工具和权限确认在本地执行。对话及工具结果会发送到此槽和上游模型。'
                  : vm.mode === 'demo'
                    ? '用临时 Skill 调用一次只读测试工具，核对随机值。不会加载你的个人 MCP 配置。'
                    : '把最后的点换成你信任的项目路径。工具由本机客户端按权限执行，相关指令和工具结果会发到槽内并可能发送给模型服务。'}
              </p>
            </div>
          </details>
        )}
      <div>
        <Field label='Base URL'>
          <CopyChip text={base + (anthropic ? '' : '/v1')} />
        </Field>
        <Field label='完整接口'>
          <CopyChip text={endpoint} />
        </Field>
        {vm.model && (
          <Field label='模型'>
            <CopyChip text={vm.model} />
          </Field>
        )}
        <Field label='API Key'>
          <Button
            size='sm'
            variant='outline'
            disabled={copying}
            onClick={() => void copyKey()}
          >
            <Copy />
            复制 API Key
          </Button>
          <p className='mt-2 text-xs text-muted-foreground'>
            本槽的 Key 由 Orbit 管理，可在
            <Link className='underline' to='/keys'>
              密钥列表
            </Link>
            停用。
          </p>
        </Field>
      </div>
      {curl && (
        <>
          <div className='flex items-center justify-between pointer-coarse:pe-1.5'>
            <h3 className='text-sm font-semibold'>请求示例 · 新对话</h3>
            <CopyButton text={curl} label='复制请求示例' />
          </div>
          <pre className='overflow-x-auto rounded-lg bg-muted p-4 text-xs leading-6'>
            {curl}
          </pre>
          <p className='text-xs text-muted-foreground'>
            运行前，将复制的 Key 放入 SLOT_API_KEY 环境变量。
            {vm.mode === 'demo'
              ? '当前连接本地模拟模型。'
              : '发送请求可能产生模型费用。'}
          </p>
        </>
      )}
    </div>
  )
}
