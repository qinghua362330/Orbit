import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { api } from '@/lib/api'
import {
  loginMode,
  manualUrl,
  TerminalLoginSession,
  validAddress,
  waitingFor,
  type TerminalLoginState,
} from './terminal-login-session'

vi.mock('@/lib/api', () => ({ api: vi.fn() }))

const endpoint = '/api/panel/terminal-slots/slot5000/login'
const id = 'a'.repeat(32)
const email = 'owner@example.invalid'
const entry = 'https://claude.ai/oauth/authorize?state=a'
const magic =
  'https://claude.ai/magic-link#' + 'X'.repeat(40) + ':' + 'Y'.repeat(64)
const idle: TerminalLoginState = {
  state: 'idle',
  active: false,
  loggedIn: false,
  url: null,
  browserAvailable: true,
}
const mail: TerminalLoginState = {
  ...idle,
  state: 'awaiting_mail',
  active: true,
  attempt: id,
  browser: true,
}
const manual: TerminalLoginState = {
  ...mail,
  state: 'awaiting_code',
  browser: false,
  url: entry,
}
const done: TerminalLoginState = { ...idle, state: 'done', loggedIn: true }
const mock = vi.mocked(api)
const posts = () =>
  mock.mock.calls.flatMap(([path, options]) =>
    options?.method === 'POST' ? [[path, JSON.parse(String(options.body))]] : []
  )

describe('one login session per mounted slot', () => {
  let guest: TerminalLoginState
  let session: TerminalLoginSession
  let unwatch: () => void
  beforeEach(() => {
    vi.useFakeTimers()
    mock.mockReset()
    guest = idle
    mock.mockImplementation(async () => guest)
    session = new TerminalLoginSession(endpoint)
  })
  async function open(state = idle) {
    guest = state
    unwatch = session.watch(vi.fn())
    await vi.advanceTimersByTimeAsync(0)
    session.open()
    await vi.advanceTimersByTimeAsync(0)
  }
  afterEach(() => {
    unwatch?.()
    vi.useRealTimers()
  })

  it('uses only the explicit send action and never posts pasted prose', async () => {
    await open()
    expect(loginMode(idle)).toBe('mail')
    expect(loginMode({ ...idle, browserAvailable: false })).toBe('manual')
    for (const invalid of [
      '',
      'foo',
      'tag@example',
      'to@a\ncc@example.invalid',
      'a@@b.c',
    ]) {
      expect(validAddress(invalid)).toBe(false)
      await session.start(invalid)
    }
    expect(posts()).toEqual([])
    mock.mockResolvedValueOnce(idle).mockResolvedValueOnce(mail)
    await session.start('  ' + email + ' ')
    expect(posts()).toEqual([[endpoint, { email, browser: true }]])
    await session.submit('code#state')
    await session.submit('https://example.invalid/redirect')
    expect(posts()).toHaveLength(1)
    guest = { ...mail, state: 'verifying' }
    await session.submit('Private message text\n' + magic)
    expect(posts()[1]).toEqual([
      endpoint + '/code',
      { code: magic, attempt: id },
    ])
    expect(JSON.stringify(session.view)).not.toContain(magic)
    expect(JSON.stringify(mock.mock.calls)).not.toContain(
      'Private message text'
    )
    for (const [, options] of mock.mock.calls)
      expect(options).toMatchObject({
        cache: 'no-store',
        redirect: 'error',
        mode: 'same-origin',
      })
    guest = done
    await vi.advanceTimersByTimeAsync(1500)
    expect(session.view.current).toEqual(done)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('never accepts manual callbacks while waiting for email, or mail after a challenge', async () => {
    await open(mail)
    expect(manualUrl({ ...mail, url: entry })).toBe('')
    expect(waitingFor({ ...mail, state: 'starting' })).toBeUndefined()
    expect(waitingFor({ ...mail, state: 'verifying' })).toBeUndefined()
    expect(waitingFor({ ...mail, state: 'awaiting_code' })).toBeUndefined()
    guest = { ...mail, state: 'needs_user', url: entry }
    await vi.advanceTimersByTimeAsync(3000)
    expect(loginMode(guest)).toBe('manual')
    expect(waitingFor(guest)).toBe('manual')
    expect(manualUrl(guest)).toBe(entry)
    expect(manualUrl({ ...guest, url: 'javascript:alert(1)' })).toBe('')
    await session.submit(magic)
    await session.submit('123456')
    expect(posts()).toHaveLength(0)
    guest = done
    await session.submit(
      'https://platform.claude.com/oauth/code/callback?state=a&code=abc'
    )
    expect(posts()).toEqual([
      [endpoint + '/code', { code: 'abc#a', attempt: id }],
    ])
  })

  it('continues to support a legacy manual-only guest with no attempt field', async () => {
    const legacy: TerminalLoginState = {
      state: 'idle',
      active: false,
      loggedIn: false,
      url: null,
    }
    await open(legacy)
    expect(loginMode(legacy)).toBe('manual')
    const awaiting = {
      ...legacy,
      state: 'awaiting_code',
      active: true,
      url: entry,
    }
    mock.mockResolvedValueOnce(legacy).mockResolvedValueOnce(awaiting)
    await session.start()
    guest = done
    await session.submit('abc#a')
    expect(posts()).toEqual([
      [endpoint, { email: '' }],
      [endpoint + '/code', { code: 'abc#a' }],
    ])
  })

  it('switching methods explicitly cancels the active attempt before generating another', async () => {
    await open(mail)
    guest = idle
    await session.change('manual')
    expect(posts()).toEqual([[endpoint + '/cancel', { attempt: id }]])
    expect(loginMode(idle, session.view.selected)).toBe('manual')
    mock.mockResolvedValueOnce(idle).mockResolvedValueOnce(manual)
    await session.start()
    expect(posts()[1]).toEqual([endpoint, { email: '' }])
    await session.change()
    expect(posts()[2]).toEqual([endpoint + '/cancel', { attempt: id }])
    expect(session.view.expanded).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('does not claim cancellation or switch when cancellation failed', async () => {
    await open(mail)
    mock.mockRejectedValueOnce(new Error(magic))
    await session.change('manual')
    expect(session.view.expanded).toBe(true)
    expect(session.view.selected).toBeUndefined()
    expect(session.view.error).toContain('取消')
    expect(JSON.stringify(session.view)).not.toContain(magic)
    expect(posts()).toHaveLength(1)
  })

  it('protects existing login and never starts over an active attempt', async () => {
    await open()
    guest = { ...idle, loggedIn: true }
    await session.start(email)
    await session.start(email)
    expect(posts()).toHaveLength(0)
    guest = mail
    await session.read()
    expect(session.view.expanded).toBe(false)
    expect(waitingFor({ ...mail, loggedIn: true })).toBeUndefined()
    session.open()
    await session.start(email)
    expect(posts()).toHaveLength(0)
  })

  it('aborts a stale poll and releases the original attempt when switching slots', async () => {
    await open(mail)
    let resolve!: (data: TerminalLoginState) => void
    mock.mockImplementationOnce(
      () =>
        new Promise<TerminalLoginState>((r) => {
          resolve = r
        })
    )
    const poll = session.read()
    unwatch()
    resolve(done)
    await poll
    expect(session.view.current).toEqual(mail)
    expect(posts()).toEqual([[endpoint + '/cancel', { attempt: id }]])
    expect(vi.getTimerCount()).toBe(0)
    unwatch = vi.fn()
  })

  it('never cancels a different attempt observed from another tab', async () => {
    await open(mail)
    guest = { ...mail, attempt: '0'.repeat(32) }
    await session.read()
    expect(session.view.expanded).toBe(false)
    await session.submit('123456')
    unwatch()
    expect(posts()).toHaveLength(0)
  })

  it('cancels only an owned late start, never a preflight result', async () => {
    await open()
    let resolve!: (data: TerminalLoginState) => void
    mock.mockResolvedValueOnce(idle).mockImplementationOnce(
      () =>
        new Promise<TerminalLoginState>((r) => {
          resolve = r
        })
    )
    const start = session.start(email)
    await vi.advanceTimersByTimeAsync(0)
    unwatch()
    resolve(mail)
    await start
    expect(posts()).toEqual([
      [endpoint, { email, browser: true }],
      [endpoint + '/cancel', { attempt: id }],
    ])
  })

  it('probes every 1.5 seconds before opening and keeps manual login available', async () => {
    guest = { ...idle, browserAvailable: false, probing: true }
    unwatch = session.watch(vi.fn())
    await vi.advanceTimersByTimeAsync(0)
    expect(loginMode(guest)).toBe('manual')
    guest = idle
    await vi.advanceTimersByTimeAsync(1499)
    expect(session.view.current?.probing).toBe(true)
    await vi.advanceTimersByTimeAsync(1)
    expect(session.view.current).toEqual(idle)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('never reauthorizes during identity review, even without an active credential', async () => {
    await open({ ...idle, needsReview: true, state: 'error' })
    await session.start(email)
    expect(posts()).toHaveLength(0)
    guest = idle
    await session.read()
    guest = { ...idle, needsReview: true }
    await session.start(email)
    expect(posts()).toHaveLength(0)
    expect(waitingFor({ ...mail, needsReview: true })).toBeUndefined()
  })

  it('keeps polling after closing an irreversible verification without cancelling it', async () => {
    await open({ ...mail, state: 'verifying', canCancel: false })
    await session.change('manual')
    expect(session.view.expanded).toBe(true)
    await session.change()
    expect(session.view.expanded).toBe(false)
    expect(posts()).toHaveLength(0)
    guest = done
    await vi.advanceTimersByTimeAsync(1500)
    expect(session.view.current).toEqual(done)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('can cancel verification before the guest has committed the callback', async () => {
    await open({ ...mail, state: 'verifying', canCancel: true })
    guest = idle
    await session.change()
    expect(posts()).toEqual([[endpoint + '/cancel', { attempt: id }]])
    expect(session.view.expanded).toBe(false)
  })

  it('does not resend while pending or accept malformed attempts', async () => {
    await open(mail)
    for (const attempt of [
      undefined,
      '',
      'A'.repeat(32),
      'x'.repeat(32),
      'a'.repeat(33),
    ]) {
      expect(waitingFor({ ...mail, attempt })).toBeUndefined()
    }
    guest = done
    await Promise.all([session.submit('001234'), session.submit('001234')])
    expect(posts()).toEqual([
      [endpoint + '/code', { code: '001234', attempt: id }],
    ])
  })
})
