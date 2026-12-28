import type { OrbitTiming, UsageLogRow } from '@/types/panel-usage-logs'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { PerformanceTab } from './performance-tab'

function render(
  timings: OrbitTiming[] = [],
  ttftMs: number | null = null,
  request: Partial<Pick<UsageLogRow, 'stream' | 'endpoint' | 'protocol'>> = {}
) {
  const row = {
    ...request,
    durationMs: ttftMs == null ? null : 9000,
    firstByteMs: null,
    generationMs: null,
    outputTokens: 1,
    ttftMs,
    providerChain: timings.map((orbitTiming, i) => ({
      attemptNumber: i + 1,
      downstreamCommitted: i === timings.length - 1,
      orbitTiming,
      waitMs: null,
      queueWaitMs: null,
      schedulingMs: null,
    })),
  } as UsageLogRow
  return renderToStaticMarkup(<PerformanceTab row={row} />)
}

describe('请求日志的原生槽计时', () => {
  const messages = {
    stream: true,
    endpoint: '/v1/messages',
    protocol: 'anthropic.messages',
  }
  const timing = {
    workerMs: 6000,
    slotIntakeMs: 9,
    slotStartMs: 5900,
    slotFirstMs: 8200,
    firstEventMs: 6036,
    firstTextMs: 8400,
  }

  it('把网关阶段、网关累计和槽内时间分开展示，只对同一时钟的相邻事件求差', () => {
    const html = render(
      [
        {
          bodyMs: 11,
          admissionMs: 5,
          queueMs: 0,
          policyMs: 8,
          egressMs: 2,
          reserveMs: 4,
          workerMs: 6000,
          headersMs: 6030,
          firstEventMs: 6036,
          firstTextMs: 8400,
          completeMs: 9000,
          slotIntakeMs: 9,
          slotStartMs: 5900,
          slotFirstMs: 8200,
          requestBytes: 4138,
        },
      ],
      8200
    )
    expect(html).toContain('网关收到首字')
    expect(html).toContain('8.40s')
    expect(html).toContain('网关排队')
    expect(html).toContain('>0ms<')
    expect(html).toContain('槽往返至响应头')
    expect(html).toContain('6.00s')
    expect(html).toContain('响应头至首事件')
    expect(html).toContain('>6ms<')
    expect(html).toContain('首事件至首字')
    expect(html).toContain('title="2364ms"')
    expect(html).toContain('槽内计时')
    expect(html).toContain('8.20s')
    expect(html).toContain('完整上传')
    expect(html).toContain('解压后请求体')
    expect(html).not.toContain('未观测')
    expect(html).not.toContain('首 Token 等待')
  })

  it('工具和非流式请求没有正文时，不用槽内时间或旧 TTFT 补出网关首字', () => {
    const html = render([{ slotFirstMs: 3198 }], 3198)
    expect(html).toContain('未观测')
    expect(html).not.toContain('网关收到首字')
    expect(html).not.toContain('首事件至首字')
    expect(html).not.toContain('>0ms<')
    expect(html.match(/3\.20s/g)).toHaveLength(1)
  })

  it('分开展示出口实际等待和最近后台检查，后台耗时不计入对话', () => {
    const html = render(
      [
        {
          ...timing,
          egressMs: 2,
          egressCached: 0,
          egressBindingMs: 1,
          egressProxyMs: 124,
          egressHostMs: 57,
          slotDispatchMs: 3,
          slotCliInitMs: 320,
          slotBlockMs: 5999,
        },
      ],
      null,
      messages
    )
    expect(html).toContain('凭证初检与读取请求体')
    expect(html).toMatch(/出口检查等待（后台首次就绪）<\/dt><dd[^>]*>2ms/)
    expect(html).toContain('本机读取槽绑定')
    expect(html).toContain('代理出口 IP 查询')
    expect(html).toContain('宿主出口 IP 查询')
    expect(html).toContain('最近后台出口检查')
    expect(html).toContain('耗时不计入本次对话')
    expect(html).toContain('分配后至派发')
    expect(html).toContain('分配后至 CLI 初始化')
    expect(html).toContain('分配后至首个内容块')
    expect(html).toContain('槽往返剩余约 91ms')
    expect(html).toContain('含控制器、转发、传输和缓冲')
  })

  it('仅命中缓存时不暗示发起了出口查询，复用进程时不补 CLI 初始化', () => {
    const html = render(
      [{ ...timing, egressMs: 0, egressCached: 1 }],
      null,
      messages
    )
    expect(html).toContain('出口检查等待（复用已就绪结果）')
    expect(html).not.toMatch(/最近后台出口检查|出口 IP 查询|CLI 初始化/)
  })

  it('非流式、其他协议、结构化暂存和负值均不推算槽往返剩余时间', () => {
    const noEstimate = '槽往返剩余约'
    expect(
      render([timing], null, { ...messages, stream: false })
    ).not.toContain(noEstimate)
    expect(
      render([timing], null, { ...messages, protocol: 'openai.chat' })
    ).not.toContain(noEstimate)
    expect(
      render([{ ...timing, slotFirstMs: undefined }], null, messages)
    ).not.toContain(noEstimate)
    expect(
      render([{ ...timing, workerMs: 5901 }], null, messages)
    ).not.toContain(noEstimate)
  })

  it('丢弃无效测量和反向差值，按尝试分别显示', () => {
    const html = render([
      { firstEventMs: 1400, firstTextMs: 900, queueMs: -1 },
      { queueMs: 7, firstTextMs: NaN, requestBytes: Infinity },
    ])
    expect(html).toContain('第 1 次尝试')
    expect(html).toContain('第 2 次尝试')
    expect(html).toContain('>7ms<')
    expect(html).not.toContain('首事件至首字')
    expect(html).not.toMatch(/NaN|Infinity|-[0-9]+ms|网关收到首字/)
  })

  it('无原生计时的托管槽和旧日志保留原有性能视图', () => {
    const legacy = render([], 1640)
    expect(legacy).toContain('首 Token 时间')
    expect(legacy).toContain('延迟分解')
    expect(legacy).not.toContain('原生槽')
    expect(render()).toContain('暂无性能数据')
  })
})
