// 草稿只保留浏览器的 File 引用。读取和编码都在手动发送后进行。
export const maxProbeFiles = 8
export const maxProbeCharacters = 1024 * 1024
const maxRequestBytes = 32 * 1024 * 1024
const maxImageBase64 = 10_000_000

const types = new Map([
  ['png', 'image/png'],
  ['jpg', 'image/jpeg'],
  ['jpeg', 'image/jpeg'],
  ['gif', 'image/gif'],
  ['webp', 'image/webp'],
  ['pdf', 'application/pdf'],
])
const allowed = new Set(types.values())
export const probeFileAccept = Array.from(allowed).join(',')

export class ProbeInputError extends Error {}

export type ProbeFileData = {
  mime: string
  name: string
  data: string
}

function descriptor(file: File): ProbeFileData {
  const suffix = /\.([a-z]+)$/i.exec(file.name)?.[1].toLowerCase()
  const inferred = suffix && types.get(suffix)
  const declared = file.type === 'image/jpg' ? 'image/jpeg' : file.type
  const mime =
    !declared || declared === 'application/octet-stream' ? inferred : declared
  if (!mime || !allowed.has(mime) || (inferred && inferred !== mime))
    throw new ProbeInputError('请添加 PNG、JPEG、GIF、WebP 图片或 PDF 文件。')
  if (
    !file.name ||
    file.name.length > 1024 ||
    /[/\\:]/.test(file.name) ||
    Array.from(file.name).some((c) => c.charCodeAt(0) < 32 || c === '\x7f')
  )
    throw new ProbeInputError('文件名无效，请重命名后再选。')
  if (!Number.isSafeInteger(file.size) || file.size < 1)
    throw new ProbeInputError('不能添加空文件。')
  if (mime !== 'application/pdf' && encodedLength(file) > maxImageBase64)
    throw new ProbeInputError('单张图片不能超过 7.5 MB。')
  return { mime, name: file.name, data: '' }
}

function encodedLength(file: File) {
  return Math.ceil(file.size / 3) * 4
}

/** 先用空数据块计算 JSON 固定开销，Base64 正文仅包含无需转义的 ASCII。 */
export function planProbeFiles(files: readonly File[]) {
  if (files.length > maxProbeFiles)
    throw new ProbeInputError('每轮最多添加 8 个附件。')
  const entries = files.map(descriptor)
  const bytes = files.reduce((n, file) => n + encodedLength(file), 0)
  if (bytes >= maxRequestBytes)
    throw new ProbeInputError('附件过大，编码后的整条请求不能超过 32 MiB。')
  return { entries, bytes }
}

function hasSignature(data: Uint8Array, mime: string) {
  const head = String.fromCharCode(...data.subarray(0, 16))
  switch (mime) {
    case 'application/pdf':
      return head.startsWith('%PDF-')
    case 'image/png':
      return head.startsWith('\x89PNG\r\n\x1a\n')
    case 'image/jpeg':
      return head.startsWith('\xff\xd8\xff')
    case 'image/gif':
      return /^GIF8[79]a/.test(head)
    case 'image/webp':
      return head.startsWith('RIFF') && head.slice(8, 12) === 'WEBP'
    default:
      return false
  }
}

function base64(data: Uint8Array) {
  const bytes = data as Uint8Array & { toBase64?: () => string }
  if (bytes.toBase64) return bytes.toBase64()
  const chunks = []
  // 旧浏览器逐段转换，长度取 3 的倍数，只有末段允许补齐。
  for (let i = 0; i < data.length; i += 0x6000)
    chunks.push(btoa(String.fromCharCode(...data.subarray(i, i + 0x6000))))
  return chunks.join('')
}

async function readBase64(file: File, mime: string, signal: AbortSignal) {
  const chunks = []
  const step = 384 * 1024
  for (let i = 0; i < file.size; i += step) {
    signal.throwIfAborted()
    const end = Math.min(file.size, i + step)
    const data = new Uint8Array(await file.slice(i, end).arrayBuffer())
    signal.throwIfAborted()
    if (data.length !== end - i)
      throw new ProbeInputError('文件读取不完整，请重新选择。')
    if (!i && !hasSignature(data, mime))
      throw new ProbeInputError('附件内容与文件类型不符，请检查后重新选择。')
    chunks.push(base64(data))
  }
  return chunks.join('')
}

/** 保留选择顺序。任何一个文件失败，整批不取 Key 也不提交。 */
export async function serializeProbeFiles(
  files: readonly File[],
  signal: AbortSignal,
  stringify: (items: ProbeFileData[]) => string
) {
  const { entries, bytes } = planProbeFiles(files)
  const envelope = new TextEncoder().encode(stringify(entries)).byteLength
  if (bytes + envelope > maxRequestBytes)
    throw new ProbeInputError('编码后的整条请求不能超过 32 MiB，请精简内容。')
  try {
    for (const [i, item] of entries.entries())
      item.data = await readBase64(files[i], item.mime, signal)
    signal.throwIfAborted()
    return stringify(entries)
  } catch (error) {
    if (signal.aborted || error instanceof ProbeInputError) throw error
    throw new ProbeInputError('无法读取附件，请重新选择本机文件。')
  }
}
