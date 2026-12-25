import { useRef } from 'react'
import { FileText, ImageIcon, Paperclip, X } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { maxProbeFiles, probeFileAccept } from './terminal-probe-files'

export function ProbeAttachments({
  demo,
  files,
  disabled,
  onChange,
}: {
  demo: boolean
  files: readonly File[]
  disabled: boolean
  onChange: (files: File[]) => void
}) {
  const input = useRef<HTMLInputElement>(null)
  const full = files.length >= maxProbeFiles
  return (
    <div className='min-w-0 space-y-2'>
      <input
        ref={input}
        type='file'
        multiple
        accept={probeFileAccept}
        aria-label='选择附件'
        className='hidden'
        disabled={disabled || full}
        onChange={(event) => {
          // 限制一次选择的引用数。清空 input 后可再次选择同名文件。
          const selected = event.currentTarget.files
          const added: File[] = []
          if (selected)
            for (let i = 0; i < selected.length && i <= maxProbeFiles; i++)
              added.push(selected[i])
          event.currentTarget.value = ''
          if (added.length) onChange([...files, ...added])
        }}
      />
      <div className='flex min-w-0 flex-wrap items-center gap-2'>
        <Button
          type='button'
          variant='outline'
          size='sm'
          disabled={disabled || full}
          onClick={() => input.current?.click()}
        >
          <Paperclip aria-hidden />
          添加附件
        </Button>
        <p className='min-w-0 flex-1 basis-44 text-xs text-muted-foreground'>
          图片或 PDF，点发送才读取。
          {demo ? '演示只核对传输，无法识别内容。' : '识别能力取决于模型。'}
        </p>
      </div>
      {files.length ? (
        <>
          <ul
            aria-label='待发送附件'
            className='grid min-w-0 grid-cols-1 gap-1.5 sm:grid-cols-2'
          >
            {files.map((file, index) => {
              const Icon =
                file.type === 'application/pdf' || /\.pdf$/i.test(file.name)
                  ? FileText
                  : ImageIcon
              return (
                <li
                  key={index}
                  className='flex min-w-0 items-center gap-2 rounded-md border bg-muted/40 py-1 ps-2 pe-1 text-xs'
                >
                  <Icon className='size-4 shrink-0' aria-hidden />
                  <bdi className='min-w-0 flex-1 truncate' title={file.name}>
                    {file.name}
                  </bdi>
                  <span className='shrink-0 text-muted-foreground tabular-nums'>
                    {file.size < 1024 * 1024
                      ? Math.ceil(file.size / 1024) + ' KiB'
                      : (file.size / 1024 / 1024).toFixed(1) + ' MiB'}
                  </span>
                  <Button
                    type='button'
                    variant='ghost'
                    size='icon'
                    className='size-8'
                    disabled={disabled}
                    aria-label={'移除附件 ' + file.name}
                    onClick={() =>
                      onChange(files.filter((_, i) => i !== index))
                    }
                  >
                    <X aria-hidden />
                  </Button>
                </li>
              )
            })}
          </ul>
          <p className='text-xs text-muted-foreground'>
            已选 {files.length}/{maxProbeFiles} · 单张图片最多 7.5 MB ·
            编码后请求最多 32 MiB
          </p>
        </>
      ) : null}
    </div>
  )
}
