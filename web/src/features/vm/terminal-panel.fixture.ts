import { vi } from 'vitest'

// Vitest normally serves at /. Load this fixture before deployment.ts so the
// tests exercise the same mount as the Vite build, including prefixed sessions.
export const mount = (import.meta.env.VITE_PANEL_BASE || '').replace(/\/$/, '')
export const linux = import.meta.env.VITE_TERMINAL_PLATFORM === 'linux'
if (mount) vi.stubEnv('BASE_URL', mount + '/')

export const tokenKey =
  'kin_console_token' + (linux && mount ? ':' + mount : '')

export function panelUrl(path: string) {
  return (linux || mount ? location.origin + mount : '') + path
}
