import type { ElementType } from 'react'
import type * as JsxDevRuntime from 'react/jsx-dev-runtime'
import type * as JsxRuntime from 'react/jsx-runtime'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { linuxTerminals, panelPrefix } from '@/lib/deployment'
import { vmCreateOptionsQueryOptions } from '@/features/vm/queries'
import { VmPackageImportCard } from './vm-package-card'

/**
 * 组件级：按实际构建配置渲染导入卡片，核对拒绝提交和 /api/panel/vms/package 请求体。
 * 没有 jsdom：SSR 渲染 + 记录 JSX props 调用真实回调。
 * 全部为合成数据。
 */
const ui = vi.hoisted(() => ({
  active: false,
  values: [] as unknown[],
  cursor: 0,
  nodes: [] as Array<{ type: unknown; props: Record<string, unknown> }>,
}))

function capture<Rest extends unknown[], Result>(
  jsx: (type: ElementType, props: unknown, ...rest: Rest) => Result
) {
  return (type: ElementType, props: unknown, ...rest: Rest) => {
    if (ui.active && props && typeof props === 'object')
      ui.nodes.push({ type, props: props as Record<string, unknown> })
    return jsx(type, props, ...rest)
  }
}

vi.mock('react/jsx-runtime', async (importOriginal) => {
  const actual = await importOriginal<typeof JsxRuntime>()
  return { ...actual, jsx: capture(actual.jsx), jsxs: capture(actual.jsxs) }
})
vi.mock('react/jsx-dev-runtime', async (importOriginal) => {
  const actual = await importOriginal<typeof JsxDevRuntime>()
  return { ...actual, jsxDEV: capture(actual.jsxDEV) }
})
vi.mock('react', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react')>()
  return {
    ...actual,
    useState: (initial: unknown) => {
      if (!ui.active) return actual.useState(initial)
      const idx = ui.cursor++
      if (idx >= ui.values.length)
        ui.values[idx] =
          typeof initial === 'function' ? (initial as () => unknown)() : initial
      return [
        ui.values[idx],
        (next: unknown) => {
          ui.values[idx] =
            typeof next === 'function'
              ? (next as (prev: unknown) => unknown)(ui.values[idx])
              : next
        },
      ]
    },
  }
})

const apiMock = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: apiMock,
}))

let qc: QueryClient
function render() {
  ui.cursor = 0
  ui.nodes = []
  return renderToStaticMarkup(
    <QueryClientProvider client={qc}>
      <VmPackageImportCard />
    </QueryClientProvider>
  )
}
function textOf(children: unknown): string {
  if (children == null || typeof children === 'boolean') return ''
  if (Array.isArray(children)) return children.map(textOf).join('')
  if (typeof children === 'object')
    return textOf(
      (children as { props?: { children?: unknown } }).props?.children
    )
  return String(children)
}
function find(pred: (p: Record<string, unknown>) => boolean) {
  const hit = ui.nodes.find((n) => pred(n.props))
  if (!hit) throw new Error('element not found')
  return hit.props
}
const osPicker = (p: Record<string, unknown>) =>
  p.label === '导入包模拟计算机系统' && typeof p.onChange === 'function'
const runtimePicker = (p: Record<string, unknown>) =>
  p.label === '导入包运行形态' && typeof p.onChange === 'function'
const createButton = (p: Record<string, unknown>) =>
  typeof p.onClick === 'function' &&
  /创建槽位|导入并创建/.test(textOf(p.children))

function paste(doc: unknown) {
  render()
  const textarea = find(
    (p) => p.placeholder === '把 vm2api-vm-package 贴在这里'
  )
  ;(textarea.onChange as (e: unknown) => void)({
    target: { value: JSON.stringify(doc) },
  })
  return render()
}
async function submitted() {
  const button = find(createButton)
  expect(button.disabled).toBe(false)
  ;(button.onClick as () => void)()
  await vi.waitFor(() => expect(apiMock).toHaveBeenCalledTimes(1))
  const [url, init] = apiMock.mock.calls[0] as [
    string,
    { method: string; body: string },
  ]
  expect(url).toBe('/api/panel/vms/package')
  expect(init.method).toBe('POST')
  return JSON.parse(init.body)
}

async function expectNoSubmission() {
  // 即使绕过按钮的 disabled，真实回调也不能发请求。等 mutation 的微任务执行完。
  ;(find(createButton).onClick as () => void)()
  await new Promise((resolve) => setTimeout(resolve, 0))
  expect(apiMock).not.toHaveBeenCalled()
}

const claudePkg = (vm: Record<string, unknown> = {}, extra = {}) => ({
  type: 'vm2api-vm-package',
  version: 2,
  vm: { platform: 'anthropic', ...vm },
  ...extra,
})

const codexPkg = {
  type: 'vm2api-vm-package',
  version: 1,
  vm: { id: 'vm-c-01', platform: 'openai', family: 'codex' },
  credential: { platform: 'openai', accounts: [] },
}

beforeEach(() => {
  apiMock.mockReset()
  apiMock.mockResolvedValue({ vm: { id: 'vm-a-01' } })
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(vmCreateOptionsQueryOptions().queryKey, {
    vm: {},
    kvm: { ok: true, accel: 'kvm', error: null },
    crag_supported: true,
  } as never)
  ui.active = true
  ui.values = []
})
afterEach(() => {
  ui.active = false
  vi.unstubAllGlobals()
})

describe('导入页组件：Claude 包按部署方式处理', () => {
  if (linuxTerminals) {
    it.each([
      { kind: '旧版 v1', doc: { ...claudePkg({ id: 'vm-a-01' }), version: 1 } },
      { kind: '无状态 v2', doc: claudePkg() },
      {
        kind: '内层包指定模拟系统',
        doc: { package: claudePkg({ target_computer_os: 'macos' }) },
      },
      {
        kind: '自带指纹',
        doc: claudePkg(
          {},
          { environment: { fingerprint: { hostname: 'synthetic-host' } } }
        ),
      },
      {
        kind: '凭证标注 OpenAI 但槽位明确为 Claude',
        doc: claudePkg({}, { credential: { platform: 'openai' } }),
      },
    ])('Linux 终端槽拒绝旧 Claude 包（$kind）', async ({ doc }) => {
      const html = paste(doc)
      expect(html).toContain('旧 Claude 包不能创建终端槽')
      expect(html).toContain('上线一台')
      expect(ui.nodes.some((n) => osPicker(n.props))).toBe(false)
      expect(ui.nodes.some((n) => runtimePicker(n.props))).toBe(false)
      expect(find(createButton).disabled).toBe(true)
      await expectNoSubmission()
    })

    it('Codex 包换成平台冲突的包后不能继续提交', async () => {
      paste(codexPkg)
      expect(find(createButton).disabled).toBe(false)
      const html = paste(claudePkg({ family: 'codex' }))
      expect(html).toContain('vm.platform 与 vm.family 冲突')
      await expectNoSubmission()
    })
    return
  }

  if (!panelPrefix) {
    it('本机独立终端面板没有旧包导入入口', () => {
      vi.stubGlobal('location', new URL('http://127.0.0.1:8787'))
      vi.stubGlobal('localStorage', { getItem: () => null })
      expect(render()).toContain('无法从旧槽包创建')
      expect(ui.nodes.some((n) => createButton(n.props))).toBe(false)
      expect(apiMock).not.toHaveBeenCalled()
    })
  }

  it('在页面上选 macOS 后点创建：请求体 vm.computer_os / target_computer_os = macos', async () => {
    const html = paste(claudePkg())
    expect(html).toContain('模拟计算机系统')
    expect(html).toContain('槽位本身仍是 Linux 容器 / 虚拟机')
    expect(html).not.toContain('真机')
    ;(find(osPicker).onChange as (v: string) => void)('macos')
    const after = render()
    expect(after).toContain('模拟 macOS')
    expect(after).toContain('不是真实 Apple 硬件或 macOS 主机')
    expect(after).not.toContain('真机')
    const body = await submitted()
    expect(body.vm.computer_os).toBe('macos')
    expect(body.vm.target_computer_os).toBe('macos')
    expect(body.vm.platform).toBe('anthropic')
  })

  it('不选：请求体与粘贴的包完全一致（非 macOS 回归）', async () => {
    const doc = claudePkg({ name: '合成槽' })
    paste(doc)
    expect(await submitted()).toEqual(doc)
  })

  it('改选 Linux 覆盖包里的 macOS', async () => {
    paste(claudePkg({ computer_os: 'macos', target_computer_os: 'macos' }))
    ;(find(osPicker).onChange as (v: string) => void)('linux')
    render()
    const body = await submitted()
    expect(body.vm.computer_os).toBe('linux')
    expect(body.vm.target_computer_os).toBe('linux')
  })

  it('换了包内容后之前的选择失效，不会带到新包', async () => {
    paste(claudePkg())
    ;(find(osPicker).onChange as (v: string) => void)('macos')
    render()
    const doc = claudePkg({ name: '另一个' })
    paste(doc)
    expect(await submitted()).toEqual(doc)
  })

  it('自带指纹的包：不显示系统选择，请求体原样', async () => {
    const doc = claudePkg(
      {},
      { environment: { fingerprint: { hostname: 'synthetic-host' } } }
    )
    paste(doc)
    expect(ui.nodes.some((n) => osPicker(n.props))).toBe(false)
    expect(await submitted()).toEqual(doc)
  })
})

describe('导入页组件：Codex 和 Gemini 单槽包', () => {
  it('GPT 包：不显示系统选择，请求只带原有运行形态', async () => {
    const html = paste(codexPkg)
    expect(html).not.toContain('导入包模拟计算机系统')
    expect(ui.nodes.some((n) => osPicker(n.props))).toBe(false)
    const body = await submitted()
    expect(body).toEqual({
      ...codexPkg,
      runtime_type: 'host',
      vm: { ...codexPkg.vm, runtime_type: 'host' },
    })
  })

  it('切换到 Gemini 包后不沿用 Codex 的运行形态，保留完整外层包', async () => {
    paste(codexPkg)
    ;(find(runtimePicker).onChange as (v: string) => void)('docker')
    render()
    expect(find(runtimePicker).value).toBe('docker')
    const doc = {
      package: {
        type: 'vm2api-vm-package',
        version: 2,
        vm: { platform: 'gemini', family: 'gemini' },
        credential: { platform: 'gemini', auth_method: 'oauth' },
      },
      start: false,
    }
    apiMock.mockResolvedValueOnce({
      platform: 'gemini',
      environment: { id: 'gemini-synthetic' },
    })
    expect(paste(doc)).toContain('导入并创建 Gemini 环境')
    expect(ui.nodes.some((n) => osPicker(n.props))).toBe(false)
    expect(ui.nodes.some((n) => runtimePicker(n.props))).toBe(false)
    expect(await submitted()).toEqual(doc)
  })

  it('校验失败：非法 JSON 不发请求', async () => {
    render()
    ;(
      find((p) => p.placeholder === '把 vm2api-vm-package 贴在这里')
        .onChange as (e: unknown) => void
    )({ target: { value: '{"type": "vm2api-vm-package",' } })
    const html = render()
    expect(html).toContain('JSON 还不是一份完整的包')
    expect(ui.nodes.some((n) => osPicker(n.props))).toBe(false)
    await expectNoSubmission()
  })
})
