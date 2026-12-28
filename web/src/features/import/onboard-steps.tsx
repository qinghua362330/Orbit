import type { ReactNode } from 'react'
import { Check } from 'lucide-react'
import { cn } from '@/lib/utils'
import { SpecSheet, type SpecRow } from '@/features/vm/create-vm-form'

const STEPS = [
  { n: 1, label: '槽位' },
  { n: 2, label: '出口' },
  { n: 3, label: '账号' },
  { n: 4, label: '上线' },
] as const

/**
 * 步骤点。done = 已过，current = 正在做；能回去的步骤是按钮。
 * rail（桌面右栏）竖排带说明，inline（窄屏）横排只留名称。
 */
function Stepper({
  current,
  natural,
  captions,
  onGo,
  layout,
}: {
  current: number
  natural: number
  captions: Record<number, ReactNode>
  onGo: (n: number) => void
  layout: 'rail' | 'inline'
}) {
  return (
    <ol
      aria-label={`上线流程，共 ${STEPS.length} 步，当前第 ${current} 步`}
      className={
        layout === 'rail'
          ? 'relative space-y-0'
          : 'flex flex-wrap items-center gap-x-4 gap-y-1'
      }
    >
      {STEPS.map((s, i) => {
        const done = s.n < natural && s.n !== current
        const active = s.n === current
        const canGo = s.n < natural || (s.n === natural && current !== natural)
        const mark = (
          <span
            aria-hidden='true'
            className={cn(
              'relative z-10 inline-flex size-5 shrink-0 items-center justify-center rounded-full border text-[11px] font-semibold tabular-nums transition-colors duration-150',
              active &&
                'border-select-solid bg-select-solid text-select-solid-fg max-md:border-select-fg max-md:bg-select-fg',
              done && 'border-select-border bg-background text-select-fg',
              !active && !done && 'bg-background text-muted-foreground'
            )}
          >
            {done ? <Check className='size-3' strokeWidth={3} /> : s.n}
          </span>
        )
        const text = (
          <span className='min-w-0'>
            <span
              className={cn(
                'block text-sm leading-5',
                active
                  ? 'font-semibold text-foreground'
                  : 'text-muted-foreground',
                done && 'text-foreground'
              )}
            >
              {s.label}
            </span>
            {layout === 'rail' && captions[s.n] ? (
              <span className='block truncate text-xs text-muted-foreground'>
                {captions[s.n]}
              </span>
            ) : null}
            <span className='sr-only'>
              {done ? '（已完成）' : active ? '（当前步）' : '（未开始）'}
            </span>
          </span>
        )
        const body = (
          <>
            {mark}
            {text}
          </>
        )
        const cls = cn(
          'relative flex min-h-6 min-w-0 items-start gap-2.5 rounded-md text-left pointer-coarse:after:absolute pointer-coarse:after:top-1/2 pointer-coarse:after:left-1/2 pointer-coarse:after:size-full pointer-coarse:after:min-h-11 pointer-coarse:after:min-w-11 pointer-coarse:after:-translate-x-1/2 pointer-coarse:after:-translate-y-1/2',
          layout === 'rail' && 'w-full py-2',
          canGo && 'hover:[&>span:last-child>span:first-child]:text-foreground'
        )
        return (
          <li
            key={s.n}
            aria-current={active ? 'step' : undefined}
            className='relative'
          >
            {layout === 'rail' && i < STEPS.length - 1 ? (
              <span
                aria-hidden='true'
                className={cn(
                  'absolute top-7 bottom-0 left-[9.5px] w-px',
                  s.n < natural ? 'bg-select-border/70' : 'bg-border'
                )}
              />
            ) : null}
            {canGo ? (
              <button type='button' className={cls} onClick={() => onGo(s.n)}>
                {body}
              </button>
            ) : (
              <span className={cls}>{body}</span>
            )}
          </li>
        )
      })}
    </ol>
  )
}

/**
 * 流程里的一节。过了的步骤不折叠成看不见：留一行回执，
 * 能回头改出口而不必倒退整个流程。
 */
export function Step({
  n,
  title,
  lead,
  step,
  done,
  children,
}: {
  n: number
  title: string
  lead?: ReactNode
  step: number
  done: boolean
  children?: ReactNode
}) {
  const cur = step === n
  return (
    <section
      aria-labelledby={`onboard-step-${n}`}
      className='border-t py-6 first:border-t-0 first:pt-0 last:pb-0'
    >
      <div className='mb-1 flex items-center gap-2.5'>
        <span
          aria-hidden='true'
          className={cn(
            'inline-flex size-5 shrink-0 items-center justify-center rounded-full border text-[11px] font-semibold tabular-nums',
            cur &&
              'border-select-solid bg-select-solid text-select-solid-fg max-md:border-select-fg max-md:bg-select-fg',
            done && !cur && 'border-select-border text-select-fg',
            !cur && !done && 'text-muted-foreground'
          )}
        >
          {done && !cur ? <Check className='size-3' strokeWidth={3} /> : n}
        </span>
        <h2
          id={`onboard-step-${n}`}
          className={cn(
            'text-base',
            cur || done
              ? 'font-semibold text-foreground'
              : 'font-medium text-muted-foreground'
          )}
        >
          {title}
        </h2>
      </div>
      {lead ? (
        <p className='mb-4 ml-[30px] max-w-[60ch] text-xs leading-relaxed text-muted-foreground'>
          {lead}
        </p>
      ) : null}
      {children ? <div className='sm:ml-[30px]'>{children}</div> : null}
    </section>
  )
}

export function OnboardSteps({
  step,
  natural = step,
  captions,
  onGo,
  rows,
  draft,
  children,
}: {
  step: number
  natural?: number
  captions: Record<number, ReactNode>
  onGo: (n: number) => void
  rows?: SpecRow[] | null
  draft?: boolean
  children: ReactNode
}) {
  const progress = { current: step, natural, captions, onGo }
  return (
    <div className='grid items-start gap-x-10 gap-y-6 lg:grid-cols-[minmax(0,1fr)_17rem]'>
      <div className='min-w-0'>
        <div className='mb-6 lg:hidden'>
          <Stepper layout='inline' {...progress} />
        </div>
        {children}
      </div>
      <aside
        aria-label='进度与规格'
        className='sticky top-20 hidden space-y-6 lg:block'
      >
        <Stepper layout='rail' {...progress} />
        {rows?.length ? (
          <div className='space-y-3 border-t pt-5'>
            <h2 className='text-xs font-medium text-muted-foreground'>
              {draft ? '将要创建' : '这台槽'}
            </h2>
            <SpecSheet rows={rows} />
          </div>
        ) : null}
      </aside>
    </div>
  )
}
