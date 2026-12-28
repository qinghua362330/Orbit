// Vite emits this same path for assets. A mounted panel must never send a
// saved session, password or WebSocket ticket to a previously configured host.
export const panelPrefix = import.meta.env.BASE_URL.replace(/\/$/, '')
export const linuxTerminals = import.meta.env.VITE_TERMINAL_PLATFORM === 'linux'
export const terminalKvm =
  linuxTerminals && import.meta.env.VITE_TERMINAL_KVM === '1'
export const fixedPanel = linuxTerminals || !!panelPrefix

// Mounted Linux panels share an origin with older installations. Never
// migrate, overwrite or clear a sibling panel's login or root cookies.
const mountPath = linuxTerminals ? panelPrefix : ''
export const panelCookiePath = mountPath + '/'
export const panelStorageSuffix = mountPath ? ':' + mountPath : ''

export function publicApiBase(hint?: string | null): string {
  if (!fixedPanel && hint) return hint.replace(/\/$/, '')
  return location.origin + panelPrefix
}

/** API 地址可能来自同域路径、已带挂载前缀的地址或自定义完整 URL。 */
export function publicEndpoint(value: string): string {
  if (typeof window === 'undefined' || !value.startsWith('/')) return value
  if (
    panelPrefix &&
    (value === panelPrefix || value.startsWith(panelPrefix + '/'))
  ) {
    return window.location.origin + value
  }
  return window.location.origin + panelPrefix + value
}

export function panelSocketUrl(base: string, path: string): URL {
  const url = new URL(base)
  url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
  url.pathname = url.pathname.replace(/\/$/, '') + path
  url.search = ''
  url.hash = ''
  return url
}
