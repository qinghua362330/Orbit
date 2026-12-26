import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Copy, ExternalLink } from 'lucide-react'
import { toast } from 'sonner'
import { api } from '@/lib/api'
import { apiBase, sessionToken } from '@/lib/session'
import { copyText } from '@/lib/clipboard'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { terminalPath, type TerminalSlot } from './terminal-slots'

/** 槽内浏览器登录的阶段。`awaiting_code` 表示等在等邮件里的链接或验证码。 */
export type TerminalLoginPhase =
  | 'idle'
  | 'starting'
  | 'awaiting_code'
  | 'verifying'
  | 'done'
  | 'error'

/** 槽内 `claude auth login` + 槽内浏览器完成授权的状态。 */
export type TerminalLoginState = {
  state: TerminalLoginPhase
  active: boolean
  url: string | null
  loggedIn: boolean
  email?: string
  hint?: string
  message?: string
}

const phaseLabel: Record<TerminalLoginPhase, string> = {
  idle: '未登录',
  starting: '正在打开登录页…',
  awaiting_code: '等待邮件里的链接或验证码',
  verifying: '正在完成授权…',
  done: '已登录',
  error: '登录未完成',
}

function loginKey(id: string) {
  return ['panel', 'terminal-slot-login', id] as const
}

/**
 * 槽位详情里的 Claude 自动登录：只填邮箱，槽自己出授权链接并用槽内浏览器打开，
 * 之后把邮件里的链接或验证码粘贴回来即可。整个流程（授权请求与授权完成）都走该槽
 * 绑定的出口，时区和语言与槽内一致，凭证只写进槽的 guest HOME。
 *
 * 授权链接也会显示出来：槽内浏览器被打断时，可以自己打开链接完成授权，
 * 再把回调链接或授权码粘贴回来提交。
 */
/**
 * 槽内浏览器的实时画面（PNG）。登录停在等待/出错时，这里每 2 秒刷新一次，
 * 方便直接看到槽里浏览器现在停在哪一步、页面长什么样。
 */
function LoginScreen({ vm }: { vm: TerminalSlot }) {
  const [frame, setFrame] = useState('')
  const [shown, setShown] = useState(false)
  const token = sessionToken()
  const url = `${apiBase() || ''}${terminalPath(vm.id)}/login/screenshot`
  useEffect(() => {
    let alive = true
    let objectUrl = ''
    const load = async () => {
      try {
        const res = await fetch(url, {
          headers: token ? { Authorization: `Bearer ${token}` } : undefined,
          credentials: 'include',
          cache: 'no-store',
        })
        if (!res.ok || !res.headers.get('content-type')?.startsWith('image/png')) {
          setShown(false)
          return
        }
        const blob = await res.blob()
        const next = URL.createObjectURL(blob)
        if (!alive) {
          URL.revokeObjectURL(next)
          return
        }
        if (objectUrl) URL.revokeObjectURL(objectUrl)
        objectUrl = next
        setFrame(next)
        setShown(true)
      } catch {
        setShown(false)
      }
    }
    void load()
    const timer = window.setInterval(load, 2000)
    return () => {
      alive = false
      window.clearInterval(timer)
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
  }, [url, token])
  if (!shown) return null
  return (
    <div className='space-y-1'>
      <Label>槽内浏览器画面</Label>
      <img
        src={frame}
        alt='槽内浏览器画面'
        className='w-full rounded-md border'
      />
    </div>
  )
}

export function TerminalLoginField({ vm }: { vm: TerminalSlot }) {
  const client = useQueryClient()
  const [email, setEmail] = useState('')
  const [code, setCode] = useState('')
  const root = terminalPath(vm.id) + '/login'
  const ready = vm.state === 'ready'
  const mailbox = vm.platform === 'kvm'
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
    // 浏览器在槽内打开登录页、以及提交后的授权，都在后台推进，这里跟进度。
    refetchInterval: ({ state }) =>
      state.data?.state === 'starting' || state.data?.state === 'verifying'
        ? 1500
        : false,
  })
  const start = useMutation({
    mutationFn: () =>
      api<TerminalLoginState>(root, {
        method: 'POST',
        body: JSON.stringify({ email }),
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
        body: JSON.stringify({ code }),
        cache: 'no-store',
        mode: 'same-origin',
        redirect: 'error',
      }),
    onSuccess: (data) => {
      // 邮件链接和验证码都不留在页面状态里。
      setCode('')
      client.setQueryData(loginKey(vm.id), data)
      void client.invalidateQueries({ queryKey: loginKey(vm.id) })
      if (data.state === 'done') toast.success('已完成 Claude 登录')
    },
    onError: (error) => {
      setCode('')
      toast.error(error.message)
    },
  })
  if (!mailbox) return null
  const current = info.data
  const phase = current?.state ?? 'idle'
  const url = current?.active ? (current.url ?? '') : ''
  const busy = start.isPending || submit.isPending
  const loggedIn = current?.loggedIn === true
  // 只要槽内还等着一个授权码，链接或验证码就还可以提交。
  const waiting = current?.active === true && phase !== 'verifying'
  return (
    <section className='space-y-3 rounded-lg border p-3'>
      <div className='text-sm font-medium'>
        槽内自动登录：
        {loggedIn ? (
          <span>{current?.email ? current.email : '已登录'}</span>
        ) : (
          <span className='text-muted-foreground'>{phaseLabel[phase]}</span>
        )}
      </div>
      <form
        autoComplete='off'
        className='space-y-1'
        onSubmit={(event) => {
          event.preventDefault()
          if (email.trim() && ready && !busy) start.mutate()
        }}
      >
        <Label htmlFor='terminal-login-email'>账号邮箱</Label>
        <div className='flex flex-wrap items-center gap-2'>
          <Input
            id='terminal-login-email'
            type='email'
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            placeholder='you@example.com'
            autoComplete='off'
            spellCheck={false}
            disabled={!ready || busy}
            className='h-10 min-w-0 flex-1 font-mono text-base md:text-sm'
          />
          <Button
            type='submit'
            size='sm'
            variant='outline'
            disabled={!ready || busy || !email.trim()}
          >
            {start.isPending ? '正在生成授权链接…' : '生成授权链接'}
          </Button>
        </div>
      </form>
      {current && phase !== 'idle' ? (
        <div className='space-y-3'>
          <div className='space-y-1'>
            <Label htmlFor='terminal-login-url'>授权链接（槽内浏览器已打开）</Label>
            <Input
              id='terminal-login-url'
              readOnly
              value={url}
              placeholder={
                current.active ? '正在等待槽内 Claude Code 返回授权链接…' : '授权链接已失效'
              }
              className='h-10 min-w-0 font-mono text-base md:text-sm'
            />
            <div className='flex flex-wrap items-center gap-2'>
              <Button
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
          </div>
          {waiting ? (
            <form
              autoComplete='off'
              className='space-y-1'
              onSubmit={(event) => {
                event.preventDefault()
                if (code.trim() && !busy) submit.mutate()
              }}
            >
              <Label htmlFor='terminal-login-code'>邮件里的链接或验证码</Label>
              <Input
                id='terminal-login-code'
                type='password'
                value={code}
                onChange={(event) => setCode(event.target.value)}
                placeholder='登录链接、验证码，或完整 code#state'
                autoComplete='off'
                spellCheck={false}
                disabled={busy}
                className='h-10 min-w-0 font-mono text-base md:text-sm'
              />
              <Button type='submit' size='sm' disabled={busy || !code.trim()}>
                {submit.isPending ? '正在完成登录…' : '提交'}
              </Button>
            </form>
          ) : null}
          {current.hint ? (
            <p className='text-xs text-muted-foreground'>{current.hint}</p>
          ) : null}
          {current.message ? (
            <p className='text-xs text-destructive'>{current.message}</p>
          ) : null}
          {phase === 'awaiting_code' || phase === 'error' || phase === 'verifying' ? (
            <LoginScreen vm={vm} />
          ) : null}
        </div>
      ) : null}
      <p className='text-xs text-muted-foreground'>
        {ready
          ? '授权在槽自己的浏览器里完成：出口、时区、语言都与槽内 Claude Code 相同，凭证只写入槽位。'
          : '请先启动槽位，再开始登录。'}
      </p>
    </section>
  )
}
