import { api } from '@/lib/api'
import {
  loginAuthCode,
  loginAuthUrl,
  loginMailCode,
} from '@/lib/login-terminal'

export type TerminalLoginPhase =
  | 'idle'
  | 'starting'
  | 'awaiting_mail'
  | 'needs_user'
  | 'awaiting_code'
  | 'verifying'
  | 'done'
  | 'error'

export type TerminalLoginState = {
  state: TerminalLoginPhase
  active: boolean
  url: string | null
  loggedIn: boolean
  browserAvailable?: boolean
  browser?: boolean
  probing?: boolean
  needsReview?: boolean
  canCancel?: boolean
  attempt?: string
  email?: string
  hint?: string
  message?: string
}

export type LoginMode = 'mail' | 'manual'
type Action = 'start' | 'submit' | 'cancel'
type View = {
  current?: TerminalLoginState
  expanded: boolean
  selected?: LoginMode
  pending?: Action
  error?: string
  unavailable?: boolean
}

const options: RequestInit = {
  cache: 'no-store',
  mode: 'same-origin',
  redirect: 'error',
}
const attemptPattern = /^[0-9a-f]{32}$/

function attemptOf(current?: TerminalLoginState) {
  const id = current?.attempt
  return current?.active && typeof id === 'string' && attemptPattern.test(id)
    ? id
    : undefined
}

export function cancellableAttempt(current?: TerminalLoginState) {
  if (current?.state === 'verifying' && current.canCancel !== true) return
  return attemptOf(current)
}

export function loginMode(
  state: TerminalLoginState,
  selected?: LoginMode
): LoginMode {
  if (state.browserAvailable !== true || state.state === 'needs_user')
    return 'manual'
  if (state.active) return state.browser === true ? 'mail' : 'manual'
  return selected ?? 'mail'
}

export function waitingFor(state: TerminalLoginState): LoginMode | undefined {
  if (!state.active || state.loggedIn || state.needsReview) return
  const legacy =
    state.browserAvailable === undefined && state.attempt === undefined
  if (!legacy && !attemptOf(state)) return
  if (
    state.state === 'awaiting_mail' &&
    state.browser === true &&
    state.browserAvailable === true
  )
    return 'mail'
  if (
    state.state === 'needs_user' ||
    (state.state === 'awaiting_code' && state.browser !== true)
  )
    return 'manual'
}

export function validAddress(raw: string) {
  const email = raw.trim()
  return (
    email.length <= 320 &&
    /^[^<>"'\s@\p{C}]+@[^<>"'\s@\p{C}]+\.[^<>"'\s@\p{C}]+$/u.test(email)
  )
}

export function manualUrl(current: TerminalLoginState) {
  const url = current.url
  return waitingFor(current) === 'manual' && url && loginAuthUrl(url) === url
    ? url
    : ''
}

function pollMs(current: TerminalLoginState) {
  if (current.probing) return 1500
  if (!current.active) return 0
  if (current.state === 'starting' || current.state === 'verifying') return 1500
  return current.state === 'awaiting_mail' ? 3000 : 5000
}

async function cancel(root: string, attempt: string) {
  return api<TerminalLoginState>(root + '/cancel', {
    ...options,
    method: 'POST',
    body: JSON.stringify({ attempt }),
    keepalive: true,
  })
}

// Deliberately local to the mounted slot. No address, callback, clipboard,
// error response or login URL is published to a shared query/mutation cache.
export class TerminalLoginSession {
  view: View = { expanded: false }
  private notify?: (value: View) => void
  private timer?: ReturnType<typeof setTimeout>
  private reader?: AbortController
  private readonly root: string

  private readonly onIdentityChange?: () => void

  constructor(root: string, onIdentityChange?: () => void) {
    this.root = root
    this.onIdentityChange = onIdentityChange
  }

  watch(notify: (value: View) => void) {
    this.notify = notify
    void this.read()
    return () => {
      this.notify = undefined
      this.stopReading()
      const { current, expanded, pending } = this.view
      const id = cancellableAttempt(current)
      if (expanded && id && pending !== 'cancel')
        void cancel(this.root, id).catch(() => {})
    }
  }

  private update(patch: Partial<View>) {
    // A manual switch can go directly from logged-in A to logged-in B.
    // Compare the two existing responses here. Never export an identifier.
    const before = this.view.current
    const after = patch.current
    if (
      before &&
      after &&
      (before.loggedIn !== after.loggedIn ||
        before.active !== after.active ||
        !!before.needsReview !== !!after.needsReview ||
        (after.loggedIn &&
          before.email?.trim().toLowerCase() !==
            after.email?.trim().toLowerCase()))
    )
      this.onIdentityChange?.()
    this.view = { ...this.view, ...patch }
    this.notify?.(this.view)
  }

  private stopReading() {
    clearTimeout(this.timer)
    this.reader?.abort()
  }

  private schedule(delay?: number) {
    const { current, expanded } = this.view
    const wait = delay ?? (current ? pollMs(current) : 0)
    const background = current?.probing || current?.state === 'verifying'
    if (this.notify && (expanded || background) && wait)
      this.timer = setTimeout(() => void this.read(), wait)
  }

  async read() {
    if (this.view.pending) return
    this.stopReading()
    const reader = new AbortController()
    this.reader = reader
    try {
      const data = await api<TerminalLoginState>(this.root, {
        ...options,
        signal: reader.signal,
      })
      if (reader.signal.aborted) return
      const { current, expanded } = this.view
      // A second tab may have started a different login. Never transfer an
      // entered credential or cancel that second attempt when closing this one.
      if (
        expanded &&
        data.active &&
        (!current?.active || data.attempt !== current.attempt)
      ) {
        this.update({
          expanded: false,
          selected: undefined,
          error: '授权已在其他页面更新，请重新展开查看。',
        })
      }
      this.update({
        current: data,
        unavailable: false,
        ...(data.state === 'done' && { error: undefined }),
      })
      this.schedule()
    } catch {
      if (reader.signal.aborted) return
      this.update({ unavailable: true })
      this.schedule(5000)
    }
  }

  open() {
    const { current, pending } = this.view
    if (!current || pending) return
    this.update({ expanded: true, selected: undefined, error: undefined })
    void this.read()
  }

  async change(next?: LoginMode) {
    const { current, pending } = this.view
    if (
      pending ||
      !current ||
      (next === 'mail' && current.browserAvailable !== true)
    )
      return
    const id = cancellableAttempt(current)
    if (id && !(await this.post('cancel', () => cancel(this.root, id)))) return
    if (next && this.view.current?.active) return
    this.update({ expanded: !!next, selected: next, error: undefined })
    if (!next) {
      this.stopReading()
      this.schedule()
    }
  }

  async start(rawEmail = '') {
    const { current, selected, expanded, unavailable } = this.view
    if (
      !expanded ||
      unavailable ||
      !current ||
      current.active ||
      current.needsReview ||
      current.loggedIn
    )
      return
    const mail = loginMode(current, selected) === 'mail'
    if (mail && !validAddress(rawEmail)) return
    const body = mail
      ? { email: rawEmail.trim(), browser: true }
      : { email: '' }
    await this.post('start', async () => {
      // Older guests don't reject replacement logins. Refresh immediately
      // before starting too, in case the owner logged in via the terminal.
      const latest = await api<TerminalLoginState>(this.root, options)
      if (!this.notify) return
      if (latest.active) {
        this.update({
          expanded: false,
          selected: undefined,
          current: latest,
          error: '检测到已有授权，请重新展开查看。',
        })
        return
      }
      if (
        latest.needsReview ||
        latest.loggedIn ||
        (mail && latest.browserAvailable !== true)
      )
        return latest
      return api<TerminalLoginState>(this.root, {
        ...options,
        method: 'POST',
        body: JSON.stringify(body),
      })
    })
  }

  async submit(value: string) {
    const { current, expanded, unavailable } = this.view
    if (!expanded || unavailable || !current) return
    const mode = waitingFor(current)
    if (!mode) return
    const code = mode === 'mail' ? loginMailCode(value) : loginAuthCode(value)
    if (!code || code.length > 4000) return
    const attempt = attemptOf(current)
    await this.post('submit', () =>
      api<TerminalLoginState>(this.root + '/code', {
        ...options,
        method: 'POST',
        body: JSON.stringify({ code, ...(attempt && { attempt }) }),
      })
    )
  }

  private async post(
    action: Action,
    request: () => Promise<TerminalLoginState | undefined>
  ) {
    if (!this.notify || this.view.pending) return false
    this.stopReading()
    this.update({ pending: action, error: undefined })
    try {
      const current = await request()
      if (!current) return false
      if (!this.notify) {
        const id = cancellableAttempt(current)
        if (action === 'start' && id) void cancel(this.root, id).catch(() => {})
        return false
      }
      this.update({ current, unavailable: false })
      return true
    } catch {
      if (!this.notify) return false
      const error =
        action === 'submit'
          ? '未能确认登录。请检查授权信息是否属于本次登录，过期后请重新开始。'
          : action === 'cancel'
            ? '取消未确认，请先刷新授权状态。'
            : '未能启动登录，请检查槽位及出口连接后重试。'
      this.update({ error })
      this.schedule(1)
      return false
    } finally {
      this.update({ pending: undefined })
      if (!this.view.error) this.schedule()
    }
  }
}
