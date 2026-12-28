import { afterEach, describe, expect, it, vi } from 'vitest'
import { logoutRequest } from './api'
import {
  LS_BASE,
  LS_TOKEN,
  LS_USER,
  apiBase,
  hasSession,
  setApiBase,
  setSession,
} from './session'

const mount = vi.hoisted(() => {
  const path = (import.meta.env.VITE_PANEL_BASE || '').replace(/\/$/, '')
  if (path) vi.stubEnv('BASE_URL', path + '/')
  return path
})
const fixed = !!mount || import.meta.env.VITE_TERMINAL_PLATFORM === 'linux'

function installBrowser(hostname: string) {
  const values = new Map<string, string>()
  vi.stubGlobal('location', {
    hostname,
    protocol: 'https:',
    origin: 'https://' + hostname,
  })
  vi.stubGlobal('document', { cookie: '' })
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  })
  return values
}

afterEach(() => vi.unstubAllGlobals())

describe('panel session storage', () => {
  it('stores the bearer token even on same-origin deployments', () => {
    const values = installBrowser('console.example')

    setSession('secret-token', 'admin')

    expect(values.get(LS_TOKEN)).toBe('secret-token')
    expect(values.get(LS_USER)).toBe('admin')
    expect(hasSession()).toBe(true)
  })

  it('stores the bearer token when apiBase is empty (HTTP IP install)', () => {
    const values = installBrowser('203.0.113.10')

    setSession('secret-token', 'admin')

    expect(values.get(LS_TOKEN)).toBe('secret-token')
    expect(hasSession()).toBe(true)
  })

  it('does not treat a leftover username as a session', () => {
    const values = installBrowser('203.0.113.10')
    values.set(LS_USER, 'admin')

    expect(hasSession()).toBe(false)
  })

  it('only accepts a separate API origin on configurable deployments', () => {
    const values = installBrowser('localhost')
    setApiBase('http://127.0.0.1:8787')

    setSession('secret-token', 'admin')

    if (fixed) {
      expect(values.has(LS_BASE)).toBe(false)
      expect(apiBase()).toBe('https://localhost' + mount)
    } else {
      expect(values.get(LS_BASE)).toBe('http://127.0.0.1:8787')
      expect(apiBase()).toBe('http://127.0.0.1:8787')
    }
    expect(values.get(LS_TOKEN)).toBe('secret-token')
  })

  it('calls the server logout endpoint on the current panel', async () => {
    installBrowser('console.example')
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response('{}', { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    setSession('secret-token', 'admin')

    logoutRequest()

    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledOnce())
    expect(fetchMock.mock.calls[0]?.[0]).toBe(
      (fixed ? location.origin + mount : '') + '/api/panel/logout'
    )
    if (fixed)
      expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({
        mode: 'same-origin',
        redirect: 'error',
      })
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({
      method: 'POST',
      credentials: 'include',
    })
  })
})
