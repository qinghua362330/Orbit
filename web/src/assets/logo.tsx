import { type SVGProps } from 'react'
import { cn } from '@/lib/utils'

export function Logo({ className, ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg
      viewBox='0 0 48 48'
      xmlns='http://www.w3.org/2000/svg'
      fill='none'
      className={cn('size-6', className)}
      {...props}
    >
      <title>Orbit</title>
      <circle cx='24' cy='24' r='13.5' stroke='#60a5fa' strokeWidth='4.25' />
      <ellipse
        cx='24'
        cy='24'
        rx='23'
        ry='7.5'
        transform='rotate(-36 24 24)'
        stroke='#67e8f9'
        strokeWidth='3'
      />
      <circle
        cx='40.5'
        cy='10.2'
        r='4.2'
        fill='#e0f2fe'
        stroke='#0f172a'
        strokeWidth='1.6'
      />
    </svg>
  )
}
