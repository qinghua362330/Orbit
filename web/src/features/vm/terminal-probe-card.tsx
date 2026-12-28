import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { panelPrefix } from '@/lib/deployment'
import { Button } from '@/components/ui/button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { ConfirmDialog } from '@/components/confirm-dialog'
import { CopyButton } from '@/components/copy-chip'
import type { ProbeSelections, ProbeTarget } from './terminal-history'
import { ProbeStreamFailure, probeTerminal } from './terminal-probe'
import { ProbeAttachments } from './terminal-probe-attachments'
import { ProbeFailure } from './terminal-probe-errors'
import {
  maxProbeCharacters,
  planProbeFiles,
  ProbeInputError,
} from './terminal-probe-files'
import {
  checkProbeUsage,
  probeProtocols,
  protocolByPath,
  type ProbeProtocol,
} from './terminal-probe-protocol'
import { canCheckQuota, quotaKey } from './terminal-quota'
import { receiptOptions } from './terminal-receipt'
import { terminalPath, type TerminalSlot } from './terminal-slots'
import { TestChatResultCard } from './test-chat-result-card'
import type { TestChatResult } from './test-chat-types'

type ProbeProps = {
  vm: TerminalSlot
  active?: boolean
  protocol?: ProbeProtocol
  selections?: ProbeSelections
  onDraft?: (protocol: ProbeProtocol, dirty: boolean) => void
  onSending?: (busy: boolean) => void
  onReset?: (protocol: ProbeProtocol) => void
}

export function TerminalProbeCard({
  vm,
  active = true,
  protocol = 'messages',
  selections = {},
  onDraft,
  onSending,
  onReset,
}: ProbeProps) {
  const [open, setOpen] = useState(vm.mode === 'demo')
  if (
    !open &&
    !Object.values(selections).some((selection) => selection?.version)
  ) {
    if (!vm.model) return null
    return (
      <div className='flex flex-wrap items-center gap-2'>
        <Button size='sm' variant='outline' onClick={() => setOpen(true)}>
          打开测试对话
        </Button>
        <p className='text-xs text-muted-foreground'>
          发送消息会调用上游模型，可能产生费用。
        </p>
      </div>
    )
  }
  // 切换历史只替换所属协议的输入组件，其余会话和结果保留在内存。
  return probeProtocols.map(([path]) => {
    const { version = 0, target } = selections[path] ?? {}
    return (
      <ProbeConversation
        key={vm.id + ':' + vm.mode + ':' + path + ':' + version}
        vm={vm}
        active={active}
        protocol={path}
        selected={protocol === path}
        resume={protocolByPath(target?.path)?.[0] === path ? target : undefined}
        onSending={onSending}
        onDraft={onDraft}
        onReset={onReset}
      />
    )
  })
}

function ProbeConversation({
  vm,
  active,
  protocol,
  selected,
  resume,
  onDraft,
  onSending,
  onReset,
}: ProbeProps & {
  selected: boolean
  protocol: ProbeProtocol
  resume?: ProbeTarget
}) {
  const client = useQueryClient()
  const demo = vm.mode === 'demo'
  const [prompt, setPrompt] = useState('')
  const [files, setFiles] = useState<File[]>([])
  const [inputError, setInputError] = useState('')
  const [confirmReset, setConfirmReset] = useState(false)
  // A refresh or selecting a different model for the next conversation must
  // never change the launch profile of a continuation, including hidden tabs.
  const [conversation, setConversation] = useState(
    resume ? { id: resume.id, model: resume.model } : null
  )
  const session = conversation?.id ?? ''
  const model = conversation?.model ?? vm.model
  const [uncertain, setUncertain] = useState(false)
  const [first, setFirst] = useState<number | null>(null)
  const [live, setLive] = useState('')
  const [result, setResult] = useState<TestChatResult | null>(null)
  const [running, setRunning] = useState(false)
  const [allowTemporary, setAllowTemporary] = useState(false)
  const controller = useRef<AbortController | null>(null)
  const input = useRef<HTMLTextAreaElement>(null)
  const keyInput = useRef<HTMLInputElement>(null)
  useEffect(() => {
    const field = keyInput.current
    if (!field) return
    if (
      typeof CSS === 'undefined' ||
      !CSS.supports?.('-webkit-text-security', 'disc')
    ) {
      field.type = 'password'
    }
    const clear = () => {
      field.value = ''
    }
    const hide = () => {
      if (document.visibilityState === 'hidden') clear()
    }
    window.addEventListener('pagehide', clear)
    document.addEventListener('visibilitychange', hide)
    return () => {
      clear()
      window.removeEventListener('pagehide', clear)
      document.removeEventListener('visibilitychange', hide)
    }
  }, [active, allowTemporary, selected, vm.since])
  useEffect(() => {
    if (selected && resume) input.current?.focus()
  }, [selected, resume])
  useEffect(() => () => controller.current?.abort(), [])

  if (!selected) return null

  const empty = !prompt.trim() && !files.length

  function updateFiles(next: File[]) {
    if (controller.current) return
    try {
      planProbeFiles(next)
      setInputError('')
      setFiles(next)
      onDraft?.(protocol, !!prompt || !!next.length)
    } catch (error) {
      setInputError(
        error instanceof ProbeInputError ? error.message : '附件未添加。'
      )
    }
  }

  function newChat() {
    if (controller.current || !vm.model) return
    setConfirmReset(false)
    if (keyInput.current) keyInput.current.value = ''
    onDraft?.(protocol, false)
    setConversation(null)
    setUncertain(false)
    setPrompt('')
    setFiles([])
    setInputError('')
    setResult(null)
    setFirst(null)
    setLive('')
    onReset?.(protocol)
    input.current?.focus()
  }

  async function send() {
    if (controller.current || uncertain || empty || !vm.model) return
    // Never copy this field into React state, a mutation cache or a draft.
    const temporaryKey = keyInput.current?.value || undefined
    if (keyInput.current) keyInput.current.value = ''
    const request = new AbortController()
    let refreshUsage = true
    const start = performance.now()
    controller.current = request
    setRunning(true)
    setInputError('')
    onSending?.(true)
    setFirst(null)
    setLive('')
    setResult(null)
    try {
      const reply = await probeTerminal(
        resume && session
          ? {
              id: vm.id,
              mode: vm.mode,
              model: resume.model,
              max_tokens: resume.max_tokens,
            }
          : { ...vm, model },
        prompt.trim(),
        session,
        request.signal,
        (text, ms) => {
          setFirst(ms)
          setLive(text)
        },
        protocol,
        files,
        temporaryKey
      )
      if (request.signal.aborted) return
      setConversation({ id: reply.session, model })
      setResult(reply.result)
      setFirst(reply.first)
      setPrompt('')
      setFiles([])
      onDraft?.(protocol, false)
      if (reply.result.ok && canCheckQuota(vm)) {
        void client.invalidateQueries(
          { queryKey: quotaKey(vm), exact: true },
          { cancelRefetch: false }
        )
      }
    } catch (error) {
      if (request.signal.aborted) return
      if (error instanceof ProbeInputError) {
        refreshUsage = false
        setInputError(error.message)
        return
      }
      const failure = error instanceof ProbeFailure ? error : null
      if (failure && failure.stage !== 'message') refreshUsage = false
      if (failure?.stage === 'key' && failure.status === 404)
        setAllowTemporary(true)
      const interrupted = error instanceof ProbeStreamFailure ? error : null
      if (interrupted) setConversation({ id: interrupted.session, model })
      const unknown = failure?.uncertain ?? true
      setUncertain(unknown)
      setResult({
        ok: false,
        log: [],
        status: failure?.status || undefined,
        duration_ms: Math.round(performance.now() - start),
        error: {
          code: failure?.code ?? interrupted?.diagnostic?.code,
          request_id: interrupted?.receipt ?? failure?.receipt,
          message:
            (failure?.message ??
              interrupted?.diagnostic?.message ??
              '发送消息 · 响应中断。') +
            (unknown
              ? '本轮结果未确认，请先在用量页核对，勿重复发送。'
              : refreshUsage
                ? ''
                : '消息未发送。') +
            (failure?.status === 413 ? '' : '草稿已保留。') +
            '未自动重试。',
        },
      })
    } finally {
      setRunning(false)
      onSending?.(false)
      controller.current = null
      if (refreshUsage)
        void client.invalidateQueries({
          queryKey: ['panel', 'terminal-usage', terminalPath(vm.id)],
        })
    }
  }

  return (
    <div className='space-y-3'>
      <Card className={session ? 'border-primary/40' : undefined}>
        <CardHeader className='pb-2'>
          <CardTitle className='flex flex-wrap items-center gap-2 text-sm'>
            {session ? '接续会话' : '测试对话'}
            {session ? (
              <>
                <span className='min-w-0 flex-1 truncate font-medium text-primary'>
                  {resume?.name || 'cc-' + session.slice(0, 8)}
                </span>
                <Button
                  size='sm'
                  variant='ghost'
                  disabled={running || !vm.model}
                  onClick={() =>
                    prompt || files.length ? setConfirmReset(true) : newChat()
                  }
                >
                  新对话
                </Button>
              </>
            ) : null}
          </CardTitle>
          {session ? (
            <div className='flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground'>
              <span className='wrap-anywhere'>{model}</span>
              {resume ? <span>输出上限 {resume.max_tokens} Token</span> : null}
              <code className='min-w-0 break-all max-[360px]:text-[10.5px]'>
                {session}
              </code>
              <CopyButton text={session} label='复制测试会话 ID' />
            </div>
          ) : null}
        </CardHeader>
        <CardContent className='space-y-3'>
          {active && allowTemporary ? (
            <label className='block space-y-1 text-xs'>
              <span>本槽临时 API Key（可选）</span>
              <Input
                ref={keyInput}
                type='password'
                aria-label='本槽临时 API Key'
                autoComplete='off'
                autoCapitalize='none'
                autoCorrect='off'
                spellCheck={false}
                data-1p-ignore='true'
                data-lpignore='true'
                data-bwignore='true'
                disabled={running}
                placeholder='留空时尝试从当前面板账号读取'
              />
              <span className='block text-muted-foreground'>
                仅用于本次测试，点击发送即清空。先核对槽号，匹配且就绪后才会发送消息。
              </span>
            </label>
          ) : null}
          <Textarea
            ref={input}
            aria-label='测试消息'
            rows={2}
            value={prompt}
            disabled={running}
            onChange={(e) => {
              if (e.target.value.length > maxProbeCharacters) {
                setInputError('测试消息过长，超出限制的编辑未保存。')
                return
              }
              setInputError('')
              setPrompt(e.target.value)
              onDraft?.(protocol, !!e.target.value || !!files.length)
            }}
            placeholder={
              session
                ? '输入下一条消息'
                : demo
                  ? '先发送一句话，再发送 history? 检查上下文'
                  : '输入测试消息'
            }
          />
          {vm.mode !== 'deepseek' ? (
            <ProbeAttachments
              demo={demo}
              files={files}
              disabled={running}
              onChange={updateFiles}
            />
          ) : null}
          {inputError ? (
            <p role='alert' className='text-xs text-destructive'>
              {inputError}
            </p>
          ) : null}
          <div className='flex flex-wrap items-center justify-between gap-2'>
            <p className='text-xs text-muted-foreground'>
              {demo ? '离线演示，无模型费用。' : '按上游模型实际用量计费。'}
              通过{' '}
              <code>
                {panelPrefix}/v1/{protocol}
              </code>{' '}
              调用。
            </p>
            <Button
              size='sm'
              disabled={running || uncertain || empty || !vm.model}
              onClick={() => void send()}
            >
              {running ? '发送中…' : demo ? '发送' : '发送（可能计费）'}
            </Button>
          </div>
          {first != null ? (
            <p className='text-xs text-muted-foreground'>
              浏览器首字 {first} ms
            </p>
          ) : null}
          {running ? (
            <p
              role='status'
              className='text-sm wrap-anywhere whitespace-pre-wrap'
            >
              {live || '等待首字…'}
            </p>
          ) : null}
        </CardContent>
      </Card>
      {result ? <TestChatResultCard result={result} running={false} /> : null}
      {uncertain ? (
        <Button
          type='button'
          size='sm'
          variant='outline'
          onClick={() => setUncertain(false)}
        >
          已核对用量，恢复手动发送
        </Button>
      ) : null}
      {result?.ok ? (
        <ProbeReceipt vm={vm} protocol={protocol} result={result} />
      ) : null}
      <ConfirmDialog
        open={confirmReset}
        onOpenChange={setConfirmReset}
        title='开始新对话？'
        desc='会清空当前协议的草稿、附件和测试结果。已有会话仍可在用量页查看。'
        confirmText='清空并新建'
        handleConfirm={newChat}
      />
    </div>
  )
}

function ProbeReceipt({
  vm,
  protocol,
  result,
}: {
  vm: TerminalSlot
  protocol: ProbeProtocol
  result: TestChatResult
}) {
  const receipt = result.request_id
  const query = useQuery(receiptOptions(terminalPath(vm.id), receipt ?? null))
  const status = !receipt
    ? '本次未返回有效请求 ID，无法核对单笔用量。'
    : query.isError || (query.data?.errors ?? 0) > 0
      ? '用量核对异常，请在用量页检查，勿重发请求。'
      : query.isPending
        ? '正在核对单笔用量…'
        : checkProbeUsage(protocol, receipt, result.usage, query.data.row)
  return (
    <p role='status' className='text-xs text-muted-foreground'>
      {status}
      {protocol === 'messages'
        ? ' · 输入不含缓存读写。'
        : ' · 输入已包含缓存读写。'}
    </p>
  )
}
