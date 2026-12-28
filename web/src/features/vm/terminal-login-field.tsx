import { useEffect, useId, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Copy, ExternalLink, SquareTerminal } from 'lucide-react'
import { toast } from 'sonner'
import { copyText } from '@/lib/clipboard'
import { loginAuthCode, loginMailCode } from '@/lib/login-terminal'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import {
  cancellableAttempt,
  loginMode,
  manualUrl,
  TerminalLoginSession,
  validAddress,
  waitingFor,
  type LoginMode,
  type TerminalLoginState,
} from './terminal-login-session'
import { discardTerminalQuota } from './terminal-quota'
import { terminalPath, type TerminalSlot } from './terminal-slots'

export type {
  TerminalLoginPhase,
  TerminalLoginState,
} from './terminal-login-session'

function LoginStart({
  session,
  mail,
  disabled,
}: {
  session: TerminalLoginSession
  mail: boolean
  disabled: boolean
}) {
  const [email, setEmail] = useState('')
  const id = useId()
  if (!mail)
    return (
      <Button
        type='button'
        size='sm'
        disabled={disabled}
        onClick={() => void session.start()}
      >
        生成授权链接
      </Button>
    )
  return (
    <form
      className='min-w-0 space-y-2'
      autoComplete='off'
      onSubmit={(event) => {
        event.preventDefault()
        if (disabled || !validAddress(email)) return
        void session.start(email)
        setEmail('')
      }}
    >
      <Label htmlFor={id}>Claude 登录邮箱</Label>
      <div className='flex min-w-0 flex-wrap gap-2'>
        <Input
          id={id}
          type='email'
          value={email}
          onChange={(event) => setEmail(event.target.value)}
          placeholder='请输入本人的邮箱地址'
          maxLength={320}
          required
          autoComplete='off'
          spellCheck={false}
          disabled={disabled}
          className='min-w-0 flex-[1_1_13rem] text-base md:text-sm'
        />
        <Button
          type='submit'
          size='sm'
          disabled={disabled || !validAddress(email)}
        >
          发送登录邮件
        </Button>
      </div>
      <p className='text-xs text-muted-foreground'>
        发送后，从收件箱复制 Claude 的登录邮件或验证码。无需提供邮箱密码。
      </p>
    </form>
  )
}

function LoginCode({
  mode,
  session,
  disabled,
}: {
  mode: LoginMode
  session: TerminalLoginSession
  disabled: boolean
}) {
  const [value, setValue] = useState('')
  const [invalidPaste, setInvalidPaste] = useState(false)
  const id = useId()
  const mail = mode === 'mail'
  const code = mail ? loginMailCode(value) : loginAuthCode(value)
  const invalid = invalidPaste || (!!value && !code)
  function paste(plain: string, html?: string) {
    const parsed = mail ? loginMailCode(plain, html) : loginAuthCode(plain)
    setValue(parsed)
    setInvalidPaste(!parsed)
  }
  return (
    <form
      autoComplete='off'
      className='min-w-0 space-y-2'
      onSubmit={(event) => {
        event.preventDefault()
        if (disabled || !code) return
        setValue('')
        setInvalidPaste(false)
        void session.submit(code)
      }}
    >
      <Label htmlFor={id}>
        {mail ? '登录邮件、登录链接或六位验证码' : '授权码或回调链接'}
      </Label>
      <Input
        id={id}
        type='password'
        value={value}
        onPaste={(event) => {
          event.preventDefault()
          event.stopPropagation()
          const data = event.clipboardData
          paste(
            data.getData('text/plain'),
            mail ? data.getData('text/html') : ''
          )
        }}
        onDrop={(event) => event.preventDefault()}
        onChange={(event) => {
          const raw = event.target.value
          if (mail && !/^\d{0,6}$/.test(raw)) return paste(raw)
          setValue(raw)
          setInvalidPaste(false)
        }}
        placeholder={
          mail ? '粘贴登录邮件，或输入六位验证码' : '完整 code#state 或回调链接'
        }
        autoComplete='off'
        autoCapitalize='none'
        spellCheck={false}
        disabled={disabled}
        aria-invalid={invalid}
        aria-describedby={id + '-help'}
        className='h-10 min-w-0 font-mono text-base md:text-sm'
      />
      <Button type='submit' size='sm' disabled={disabled || !code}>
        {mail ? '确认登录' : '提交授权码'}
      </Button>
      <p
        id={id + '-help'}
        role='status'
        className='text-xs text-muted-foreground'
      >
        {mail
          ? invalidPaste
            ? '没有识别出唯一的登录信息，请只复制官方登录链接或六位验证码。'
            : code
              ? code.length === 6
                ? '已识别六位验证码，确认后仅提交验证码。'
                : '已识别 Claude 登录链接，确认后仅提交该链接。'
              : '邮件只在本机解析，整封邮件不会上传。'
          : invalid
            ? '请使用完整的 code#state 或官方回调链接。'
            : '完成官方授权后再提交，邮箱中的登录链接不能作为回调。'}
      </p>
    </form>
  )
}

function ManualLink({ current }: { current: TerminalLoginState }) {
  const url = manualUrl(current)
  const id = useId()
  return (
    <div className='min-w-0 space-y-2'>
      <Label htmlFor={id}>授权链接</Label>
      <Input
        id={id}
        readOnly
        value={url}
        placeholder='未取得有效的官方链接'
        className='h-10 min-w-0 font-mono text-base md:text-sm'
      />
      <div className='flex flex-wrap items-center gap-2'>
        <Button
          type='button'
          size='sm'
          variant='outline'
          disabled={!url}
          onClick={async () => {
            if (await copyText(url)) toast.success('已复制授权链接')
            else toast.error('复制失败，请选中输入框中的链接手动复制')
          }}
        >
          <Copy className='size-4' aria-hidden='true' />
          复制链接
        </Button>
        {url ? (
          <Button asChild size='sm' variant='outline'>
            <a href={url} target='_blank' rel='noreferrer'>
              <ExternalLink className='size-4' aria-hidden='true' />
              打开授权页
            </a>
          </Button>
        ) : null}
      </div>
      <p className='text-xs text-muted-foreground'>
        请在使用当前槽位出口的浏览器中打开链接。
      </p>
    </div>
  )
}

type LoginPanelProps = {
  vm: TerminalSlot
  initialOpen?: boolean
  onShowTerminal: () => void
  /** 仅向上线步骤报告就绪状态。账号、授权链接和回调不离开当前面板。 */
  onReadyChange?: (ready: boolean) => void
  /** 终端可更换登录账号。返回向导时只重新读取状态，保留现有登录流程。 */
  detailsOpen?: boolean
}

function LoginPanel({
  vm,
  initialOpen,
  onShowTerminal,
  onReadyChange,
  detailsOpen,
}: LoginPanelProps) {
  const client = useQueryClient()
  const [session] = useState(
    () =>
      new TerminalLoginSession(terminalPath(vm.id) + '/login', () =>
        discardTerminalQuota(client, vm)
      )
  )
  const [view, setView] = useState(session.view)
  const { expanded, pending, current, selected, error, unavailable } = view
  const ready = vm.state === 'ready'
  useEffect(() => {
    if (ready) return session.watch(setView)
  }, [ready, session])

  const wasOpen = useRef(detailsOpen)
  useEffect(() => {
    if (wasOpen.current && !detailsOpen && ready) void session.read()
    wasOpen.current = detailsOpen
  }, [detailsOpen, ready, session])

  const openOnce = useRef(initialOpen)
  useEffect(() => {
    if (!openOnce.current || !ready || !current) return
    openOnce.current = false
    if (!current.active) session.open()
  }, [ready, current, session])
  const mailEnabled = current?.browserAvailable === true
  const mode = current ? loginMode(current, selected) : 'manual'
  const waiting = current && waitingFor(current)
  const review = current?.needsReview === true
  const locked = review || current?.loggedIn === true
  const canCancel = !!cancellableAttempt(current)
  const irreversible =
    current?.active && current.state === 'verifying' && !canCancel
  const active = current?.active === true
  const disabled = !!pending || unavailable === true
  const completed = current?.state === 'done' && !active && locked && !review
  const canShowTerminal =
    ready &&
    current?.loggedIn &&
    !active &&
    !review &&
    current.state !== 'error' &&
    !unavailable
  useEffect(() => {
    onReadyChange?.(!!canShowTerminal && !pending)
  }, [canShowTerminal, onReadyChange, pending])
  const summary = !ready
    ? '请先启动槽位。'
    : unavailable
      ? '暂时无法获取授权状态。'
      : !current
        ? '正在读取授权状态…'
        : review || (current.state === 'error' && locked)
          ? '请核对槽内登录状态。'
          : irreversible
            ? '已提交至 Claude Code，正在确认登录。'
            : locked && !active
              ? '此槽已登录。更换账号前请先在槽内退出。'
              : active
                ? '此槽有进行中的授权。'
                : mailEnabled
                  ? '使用邮箱登录，或在官方页面手动授权。'
                  : '在官方页面完成授权后，粘贴授权码。'
  return (
    <div className='space-y-2 px-4 py-2 sm:px-6'>
      <div className='flex flex-wrap items-center gap-2'>
        <Button
          type='button'
          size='sm'
          disabled={!ready || !current || !!pending}
          aria-expanded={expanded}
          onClick={() => (expanded ? void session.change() : session.open())}
        >
          <SquareTerminal className='size-4' aria-hidden='true' />
          {expanded
            ? canCancel
              ? '收起并取消授权'
              : '收起授权面板'
            : 'Claude Code 授权'}
        </Button>
        <p className='min-w-0 flex-1 basis-40 text-xs text-muted-foreground'>
          {summary}
        </p>
        {canShowTerminal ? (
          <Button
            type='button'
            size='sm'
            variant='outline'
            disabled={!!pending}
            onClick={() => {
              if (session.view.current?.active) return
              if (expanded) void session.change()
              onShowTerminal()
            }}
          >
            查看终端
          </Button>
        ) : null}
        {ready && (unavailable || locked) ? (
          <Button
            type='button'
            size='sm'
            variant='ghost'
            disabled={!!pending}
            onClick={() => void session.read()}
          >
            刷新状态
          </Button>
        ) : null}
      </div>
      {review ? (
        <p role='alert' className='text-xs font-medium text-destructive'>
          请在槽内终端核对账号并退出错误账号，新请求已暂停。
        </p>
      ) : null}
      {current?.state === 'error' ? (
        <p role='alert' className='text-xs wrap-anywhere text-destructive'>
          {current.message || '登录未完成，请在槽内终端检查账号。'}
        </p>
      ) : error ? (
        <p role='alert' className='text-xs text-destructive'>
          {error}
        </p>
      ) : null}
      {current?.probing && !locked ? (
        <p role='status' className='text-xs text-muted-foreground'>
          正在检查邮箱登录支持，仍可使用手动授权。
        </p>
      ) : null}
      {expanded && current ? (
        <section
          aria-label='Claude Code 授权'
          className='min-w-0 overflow-hidden rounded-lg border'
        >
          <header className='flex flex-wrap items-center justify-between gap-2 border-b px-4 py-3'>
            <h3 className='min-w-0 text-sm font-semibold wrap-anywhere'>
              {vm.name || vm.id} · Claude Code 授权
            </h3>
            {mailEnabled && !locked ? (
              <Tabs
                activationMode='manual'
                value={mode}
                onValueChange={(value) =>
                  void session.change(value as LoginMode)
                }
              >
                <TabsList aria-label='登录方式'>
                  <TabsTrigger
                    value='mail'
                    disabled={!!pending || irreversible}
                  >
                    邮箱快捷登录
                  </TabsTrigger>
                  <TabsTrigger
                    value='manual'
                    disabled={!!pending || irreversible}
                  >
                    手动授权
                  </TabsTrigger>
                </TabsList>
              </Tabs>
            ) : null}
          </header>
          <div className='min-w-0 space-y-3 px-4 py-3'>
            {locked ? (
              <p role='status' className='text-sm font-medium'>
                {review || current.state === 'error'
                  ? '请先在槽内终端检查账号，面板不会替换已有凭证。'
                  : completed
                    ? 'Claude Code 已确认登录。点击「查看终端」继续，若已断开请点击「重新打开」。'
                    : active
                      ? '检测到已有登录凭证。请等待本次状态确认，或取消本次授权。'
                      : '当前账号已登录。为保护已有凭证，无法直接替换账号。'}
              </p>
            ) : pending ? (
              <p role='status' className='text-sm'>
                {pending === 'start'
                  ? '正在启动槽内 Claude Code…'
                  : pending === 'cancel'
                    ? '正在取消本次授权…'
                    : '正在提交登录信息…'}
              </p>
            ) : !active ? (
              <LoginStart
                key={mode}
                session={session}
                mail={mode === 'mail'}
                disabled={disabled}
              />
            ) : (
              <>
                {current.state === 'needs_user' ? (
                  <p role='status' className='text-sm font-medium'>
                    请本人打开官方授权页，按提示完成验证或授权，再提交回调。
                  </p>
                ) : null}
                {waiting ? (
                  <div
                    className={
                      waiting === 'manual'
                        ? 'grid min-w-0 gap-4 md:grid-cols-2'
                        : 'min-w-0'
                    }
                  >
                    {waiting === 'manual' ? (
                      <ManualLink current={current} />
                    ) : null}
                    <LoginCode
                      key={(current.attempt ?? 'legacy') + waiting}
                      mode={waiting}
                      session={session}
                      disabled={disabled}
                    />
                  </div>
                ) : (
                  <p role='status' className='text-sm'>
                    {current.state === 'verifying'
                      ? '正在等待官方登录确认…'
                      : current.state === 'starting'
                        ? '正在准备登录…'
                        : '正在等待登录状态更新…'}
                  </p>
                )}
                {current.hint && waiting && current.state !== 'needs_user' ? (
                  <p className='text-xs wrap-anywhere text-muted-foreground'>
                    {current.hint}
                  </p>
                ) : null}
                {irreversible ? (
                  <p className='text-xs text-muted-foreground'>
                    已提交至 Claude Code，无法撤销。收起面板后仍会继续确认。
                  </p>
                ) : canCancel && mailEnabled ? (
                  <p className='text-xs text-muted-foreground'>
                    切换登录方式或收起面板会取消本次授权。
                  </p>
                ) : null}
              </>
            )}
          </div>
        </section>
      ) : null}
    </div>
  )
}

export function TerminalLoginField({
  vm,
  initialOpen,
  onShowTerminal,
  onReadyChange,
  detailsOpen,
}: LoginPanelProps) {
  if (
    vm.mode !== 'native' ||
    (vm.platform !== 'kvm' && vm.platform !== 'docker')
  )
    return null
  return (
    <LoginPanel
      key={vm.id + ':' + vm.state}
      vm={vm}
      initialOpen={initialOpen}
      onShowTerminal={onShowTerminal}
      onReadyChange={onReadyChange}
      detailsOpen={detailsOpen}
    />
  )
}
