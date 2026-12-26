import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Copy, ExternalLink, SquareTerminal } from 'lucide-react'
import { toast } from 'sonner'
import { api } from '@/lib/api'
import { copyText } from '@/lib/clipboard'
import { loginAuthCode } from '@/lib/login-terminal'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { terminalPath, type TerminalSlot } from './terminal-slots'

/** 槽内 Claude Code 登录的阶段。`awaiting_code` 表示在等管理员粘贴授权码。 */
export type TerminalLoginPhase =
  | 'idle'
  | 'starting'
  | 'awaiting_code'
  | 'verifying'
  | 'done'
  | 'error'

/** 槽内 `claude auth login` 的状态。 */
export type TerminalLoginState = {
  state: TerminalLoginPhase
  active: boolean
  url: string | null
  loggedIn: boolean
  email?: string
  hint?: string
  message?: string
}

function loginKey(id: string) {
  return ['panel', 'terminal-slot-login', id] as const
}

/**
 * 槽位详情里的 Claude Code 授权面板：与 vm2api 原版的「Claude Code 授权」一致 —
 * 点「生成授权链接」，槽里跑官方 `claude auth login` 给出授权链接；在浏览器打开
 * 并完成授权后，把授权码（code#state 或回调链接）粘贴回来提交。
 *
 * 登录在槽内自己的 Claude Code 里跑，走该槽绑定的出口，凭证只写进槽的 guest HOME。
 */
export function TerminalLoginField({ vm }: { vm: TerminalSlot }) {
  const client = useQueryClient()
  const [expanded, setExpanded] = useState(false)
  const [callback, setCallback] = useState('')
  const root = terminalPath(vm.id) + '/login'
  const ready = vm.state === 'ready'
  const mailbox = vm.platform === 'kvm' || vm.platform === 'docker'
  const info = useQuery({
    queryKey: loginKey(vm.id),
    enabled: ready && mailbox,
    retry: false,
    gcTime: 0,
    queryFn: ({ signal }) =>
      api<TerminalLoginState>(root, {
        signal,
        cache: 'no-store',
        mode: 'same-origin',
        redirect: 'error',
      }),
    // 槽内 Claude Code 启动出链接、提交授权码后的确认都在后台推进，这里跟进度。
    refetchInterval: ({ state }) =>
      state.data?.state === 'starting' || state.data?.state === 'verifying'
        ? 1500
        : false,
  })
  const start = useMutation({
    mutationFn: () =>
      api<TerminalLoginState>(root, {
        method: 'POST',
        body: JSON.stringify({ email: '' }),
        cache: 'no-store',
        mode: 'same-origin',
        redirect: 'error',
      }),
    onSuccess: (data) => {
      client.setQueryData(loginKey(vm.id), data)
      void client.invalidateQueries({ queryKey: loginKey(vm.id) })
    },
    onError: (error) => toast.error(error.message),
  })
  const submit = useMutation({
    mutationFn: () =>
      api<TerminalLoginState>(root + '/code', {
        method: 'POST',
        body: JSON.stringify({ code: callback }),
        cache: 'no-store',
        mode: 'same-origin',
        redirect: 'error',
      }),
    onSuccess: (data) => {
      // 授权码不留在页面状态里。
      setCallback('')
      client.setQueryData(loginKey(vm.id), data)
      void client.invalidateQueries({ queryKey: loginKey(vm.id) })
      if (data.state === 'done') toast.success('已完成 Claude 登录')
    },
    onError: (error) => {
      setCallback('')
      toast.error(error.message)
    },
  })
  if (!mailbox) return null
  const current = info.data
  const phase = current?.state ?? 'idle'
  const committed = phase === 'done' || current?.loggedIn === true
  const waiting = current?.active === true && phase !== 'verifying'
  const url = current?.active ? (current.url ?? '') : ''
  const code = loginAuthCode(callback)
  const busy = start.isPending || submit.isPending
  const submitted = submit.isPending || phase === 'verifying'

  function expand(next: boolean) {
    setExpanded(next)
    setCallback('')
    if (next) start.mutate()
  }

  return (
    <div className='space-y-2'>
      <p className='text-xs text-muted-foreground'>
        使用官方 Claude Code 登录：生成链接后在浏览器完成授权，再把授权码粘贴回来。
        登录走当前槽位绑定的出口，凭证保存在槽内 HOME。
      </p>
      <Button
        type='button'
        size='sm'
        disabled={!ready || busy}
        onClick={() => expand(!expanded)}
      >
        <SquareTerminal className='size-4' aria-hidden='true' />
        {expanded ? '收起授权面板（放弃本次授权）' : '生成授权链接'}
      </Button>
      {expanded ? (
        <section
          aria-label='Claude Code 授权'
          className='flex flex-col gap-0 overflow-hidden rounded-lg border'
        >
          <header className='flex shrink-0 flex-col gap-2 border-b px-4 py-3'>
            <div className='flex items-center justify-between gap-2'>
              <h3 className='text-sm font-semibold'>Claude Code 授权</h3>
              <Button
                type='button'
                size='sm'
                variant='ghost'
                onClick={() => expand(false)}
              >
                {committed ? '完成收起' : '收起（放弃本次授权）'}
              </Button>
            </div>
            <p className='text-xs wrap-anywhere text-muted-foreground'>
              {vm.name || vm.id}：打开链接完成授权，然后将授权码粘贴回来。
            </p>
            {committed ? (
              <p role='status' className='text-sm font-medium text-primary'>
                凭证已保存到槽内，可以收起此面板。
              </p>
            ) : null}
          </header>
          <div className='grid min-w-0 shrink-0 gap-4 px-4 py-4 md:grid-cols-2'>
            <div className='min-w-0 space-y-2'>
              <Label htmlFor='terminal-auth-url'>授权链接</Label>
              <Input
                id='terminal-auth-url'
                readOnly
                value={url}
                placeholder={
                  committed
                    ? '授权已完成'
                    : '正在启动 Claude Code 生成授权链接…'
                }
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
                请在使用当前槽位所绑出口的浏览器中打开链接。
              </p>
            </div>
            <form
              autoComplete='off'
              className='min-w-0 space-y-2'
              onSubmit={(event) => {
                event.preventDefault()
                if (waiting && code && !busy) submit.mutate()
              }}
            >
              <Label htmlFor='terminal-auth-code'>授权码或回调链接</Label>
              <Input
                id='terminal-auth-code'
                type='password'
                value={callback}
                onChange={(event) => setCallback(event.target.value)}
                placeholder='完整 code#state 或回调链接'
                autoComplete='off'
                spellCheck={false}
                disabled={submitted || committed}
                aria-invalid={!!callback.trim() && !code}
                aria-describedby='terminal-auth-code-help'
                className='h-10 min-w-0 font-mono text-base md:text-sm'
              />
              <Button
                type='submit'
                size='sm'
                disabled={!waiting || !code || submitted}
              >
                {submitted ? '正在等待凭证确认…' : '提交授权码'}
              </Button>
              <p
                id='terminal-auth-code-help'
                role='status'
                className='text-xs text-muted-foreground'
              >
                {callback.trim() && !code
                  ? '需要包含 state 的完整授权码，或 Claude 授权页返回的回调链接。'
                  : submitted
                    ? '正在把授权码交给槽内 Claude Code…'
                    : '可按 Enter 提交。'}
              </p>
            </form>
          </div>
          {current?.message ? (
            <p
              role='alert'
              className='px-4 pb-4 text-xs wrap-anywhere text-destructive'
            >
              {current.message}
            </p>
          ) : null}
          {current?.hint ? (
            <p className='px-4 pb-4 text-xs text-muted-foreground'>
              {current.hint}
            </p>
          ) : null}
        </section>
      ) : null}
    </div>
  )
}
