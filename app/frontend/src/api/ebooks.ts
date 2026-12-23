/**
 * 电子书 API 客户端（V1.0 补齐）。
 *
 * 自包含实现（不改共享 src/api.ts）：
 * - 同源 Cookie 会话：fetch(credentials: 'same-origin')；
 * - 写请求自动附带 `X-Yijiashu-Request: 1`（后端 CSRF 校验）；
 * - 统一解析 `{ code, message, details? }` 错误体，并保留服务端中文文案；
 * - 401 默认跳转登录页（保留当前地址以便登录后返回），可用 setEbookUnauthorizedHandler 覆盖；
 * - 上传使用 multipart（字段名 file，不手动设置 Content-Type，交由浏览器带 boundary）。
 */
import type { EbookStatus } from '../types'
import type {
  EbookBlobPayload,
  EbookCompletionItem,
  EbookCompletionResponse,
  EbookCounts,
  EbookEditionResponse,
  EbookFileKind,
  EbookFilePayload,
  EbookItem,
  EbookStatusValue,
  EbookUploadResponse,
} from '../types/ebooks'

const API_BASE = '/api'
const CSRF_HEADER = 'X-Yijiashu-Request'
const CSRF_VALUE = '1'

/** 允许上传的扩展名（客户端只做提前提示，最终以后端校验为准）。 */
export const EBOOK_ACCEPT = '.pdf,.epub,application/pdf,application/epub+zip'

/** 与后端 EBOOK_MAX_BYTES 默认值一致（300MB），用于上传前提示。 */
export const EBOOK_MAX_BYTES = 300 * 1024 * 1024

/**
 * 上传前的前端预检（仅提示；扩展名 / 文件头 / 大小最终以后端校验为准）。
 * 返回空字符串表示通过，否则返回可直接提示用户的中文原因。
 */
export function validateEbookFile(file: File | null | undefined): string {
  if (!file) return '请选择要上传的 PDF / EPUB 文件'
  const name = (file.name || '').toLowerCase()
  const isPdf = name.endsWith('.pdf') || file.type === 'application/pdf'
  const isEpub = name.endsWith('.epub') || file.type === 'application/epub+zip'
  if (!isPdf && !isEpub) return '仅支持 PDF / EPUB 文件，请重新选择'
  if (!name.endsWith('.pdf') && !name.endsWith('.epub')) return '文件扩展名须为 .pdf 或 .epub'
  if (file.size > EBOOK_MAX_BYTES) return '文件超过 300MB 上限，请压缩后再上传'
  if (file.size === 0) return '文件内容为空，请重新选择'
  return ''
}

/** 与 EbookApiError 结构兼容的判定，方便视图统一处理错误。 */
export class EbookApiError extends Error {
  readonly status: number
  readonly code: string
  readonly details?: Record<string, unknown>

  constructor(status: number, code: string, message: string, details?: Record<string, unknown>) {
    super(message)
    this.name = 'EbookApiError'
    this.status = status
    this.code = code
    this.details = details
  }
}

export function isEbookApiError(error: unknown): error is EbookApiError {
  return error instanceof EbookApiError
}

export function isEbookUnauthorized(error: unknown): boolean {
  return isEbookApiError(error) && error.status === 401
}

export function ebookErrorMessage(error: unknown, fallback = '操作失败，请稍后重试'): string {
  if (error instanceof EbookApiError) {
    return error.message || fallback
  }
  if (error instanceof Error && error.message) {
    return error.message
  }
  return fallback
}

/* ------------------------------ 401 处理 ------------------------------ */

type UnauthorizedHandler = () => void
let unauthorizedHandler: UnauthorizedHandler | null = null
let unauthorizedNotifiedAt = 0

/**
 * 覆盖 401 行为（可选）。不设置时：跳转 /login?redirect=当前地址（已登录页不重复跳）。
 */
export function setEbookUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  unauthorizedHandler = handler
}

function defaultUnauthorizedRedirect(): void {
  if (typeof window === 'undefined') return
  if (window.location.pathname === '/login') return
  const current = `${window.location.pathname}${window.location.search}`
  const redirect = current && current !== '/' ? `?redirect=${encodeURIComponent(current)}` : ''
  window.location.assign(`/login${redirect}`)
}

function notifyUnauthorized(): void {
  const now = Date.now()
  // 并发请求同时 401 时只触发一次，避免重复跳转 / 提示。
  if (now - unauthorizedNotifiedAt < 1500) return
  unauthorizedNotifiedAt = now
  if (unauthorizedHandler) unauthorizedHandler()
  else defaultUnauthorizedRedirect()
}

/* ------------------------------ 错误解析 ------------------------------ */

const CODE_FALLBACK: Record<string, string> = {
  UNAUTHENTICATED: '登录已过期，请重新登录',
  FORBIDDEN: '没有权限执行此操作',
  NOT_FOUND: '电子书不存在或已被删除',
  DUPLICATE_EBOOK: '该电子书文件已上传过，请勿重复上传',
  INVALID_EBOOK_FILE: '仅支持 PDF / EPUB 文件，请检查文件后重试',
  EBOOK_TOO_LARGE: '文件超过 300MB 上限，请压缩后重试',
  CSRF_FAILED: '请求校验失败，请刷新页面后重试',
  STATE_CONFLICT: '操作发生冲突，请刷新后重试',
}

function statusFallbackMessage(status: number): string {
  if (status === 400) return '请求有误，请检查后重试'
  if (status === 401) return '登录已过期，请重新登录'
  if (status === 403) return '没有权限执行此操作'
  if (status === 404) return '电子书不存在或已被删除'
  if (status === 409) return '操作发生冲突，请刷新后重试'
  if (status === 413) return '文件过大，超出上传限制'
  if (status === 422) return '提交的内容有误，请检查后重试'
  if (status === 429) return '操作过于频繁，请稍后再试'
  if (status >= 500) return '服务暂时不可用，请稍后重试'
  return '请求失败，请稍后重试'
}

async function parseErrorResponse(response: Response): Promise<EbookApiError> {
  const fallbackCode = response.status === 401 ? 'UNAUTHENTICATED' : `HTTP_${response.status}`
  let text = ''
  try {
    text = await response.text()
  } catch {
    /* 忽略读取失败 */
  }
  if (text) {
    try {
      const data = JSON.parse(text) as Record<string, unknown>
      if (data && typeof data === 'object') {
        const code = typeof data.code === 'string' && data.code ? data.code : fallbackCode
        let message = typeof data.message === 'string' ? data.message.trim() : ''
        if (!message && typeof data.detail === 'string') message = data.detail.trim()
        if (!message && Array.isArray(data.detail)) {
          const parts = data.detail
            .map((item) =>
              item && typeof item === 'object' && 'msg' in item ? String((item as { msg: unknown }).msg) : '',
            )
            .filter(Boolean)
          if (parts.length) message = `提交的内容有误：${parts.join('；')}`
        }
        if (!message) message = CODE_FALLBACK[code] ?? statusFallbackMessage(response.status)
        const details =
          data.details && typeof data.details === 'object'
            ? (data.details as Record<string, unknown>)
            : undefined
        return new EbookApiError(response.status, code, message, details)
      }
    } catch {
      /* 非 JSON 错误体（如代理错误页），走兜底文案 */
    }
  }
  return new EbookApiError(
    response.status,
    fallbackCode,
    CODE_FALLBACK[fallbackCode] ?? statusFallbackMessage(response.status),
  )
}

/* ------------------------------ 基础请求 ------------------------------ */

interface EbookRequestOptions {
  method?: string
  body?: BodyInit | null
  headers?: HeadersInit
  timeoutMs?: number
  signal?: AbortSignal
  skipAuthNotify?: boolean
}

function isAbortError(error: unknown): boolean {
  return typeof DOMException !== 'undefined' && error instanceof DOMException && error.name === 'AbortError'
}

async function ebookFetch(path: string, options: EbookRequestOptions = {}): Promise<Response> {
  const {
    method = 'GET',
    body,
    headers: extraHeaders,
    timeoutMs = 30000,
    signal: externalSignal,
    skipAuthNotify = false,
  } = options
  const upper = method.toUpperCase()
  const headers = new Headers(extraHeaders)
  if (!headers.has('Accept')) headers.set('Accept', 'application/json')
  if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(upper)) {
    headers.set(CSRF_HEADER, CSRF_VALUE)
  }

  const controller = new AbortController()
  let timedOut = false
  const timer =
    timeoutMs > 0
      ? window.setTimeout(() => {
          timedOut = true
          controller.abort()
        }, timeoutMs)
      : 0
  const onExternalAbort = (): void => controller.abort()
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort()
    else externalSignal.addEventListener('abort', onExternalAbort, { once: true })
  }

  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method: upper,
      headers,
      body: body ?? undefined,
      credentials: 'same-origin',
      signal: controller.signal,
    })
  } catch (error) {
    if (externalSignal?.aborted) throw new EbookApiError(0, 'ABORTED', '请求已取消')
    if (isAbortError(error)) {
      if (timedOut) throw new EbookApiError(0, 'TIMEOUT', '请求超时，请稍后重试')
      throw new EbookApiError(0, 'ABORTED', '请求已取消')
    }
    throw new EbookApiError(0, 'NETWORK_ERROR', '网络连接失败，请检查网络后重试')
  } finally {
    if (timer) window.clearTimeout(timer)
    externalSignal?.removeEventListener('abort', onExternalAbort)
  }

  if (!response.ok) {
    const apiError = await parseErrorResponse(response)
    if (response.status === 401 && !skipAuthNotify) notifyUnauthorized()
    throw apiError
  }
  return response
}

async function readJson<T>(response: Response): Promise<T> {
  let text = ''
  try {
    text = await response.text()
  } catch {
    throw new EbookApiError(response.status, 'BAD_RESPONSE', '服务返回数据读取失败，请稍后重试')
  }
  if (!text) return undefined as T
  try {
    return JSON.parse(text) as T
  } catch {
    throw new EbookApiError(response.status, 'BAD_RESPONSE', '服务返回数据格式异常，请稍后重试')
  }
}

function assertPositiveId(value: number, label: string): number {
  const id = Number(value)
  if (!Number.isInteger(id) || id <= 0) {
    throw new EbookApiError(0, 'INVALID_ID', `${label}无效`)
  }
  return id
}

/* ------------------------------ 补全清单 ------------------------------ */

const EMPTY_COUNTS: EbookCounts = { have: 0, missing: 0, wanted: 0, other_edition: 0, not_needed: 0 }

function toCount(value: unknown): number {
  const num = Number(value)
  return Number.isFinite(num) && num > 0 ? Math.floor(num) : 0
}

function normalizeEbookItem(raw: unknown): EbookItem | null {
  if (!raw || typeof raw !== 'object') return null
  const data = raw as Record<string, unknown>
  const id = Number(data.id)
  if (!Number.isFinite(id) || id <= 0) return null
  return {
    id,
    edition_id: Number(data.edition_id) || 0,
    filename: typeof data.filename === 'string' && data.filename ? data.filename : `电子书 #${id}`,
    format: typeof data.format === 'string' ? data.format.toLowerCase() : '',
    mime: typeof data.mime === 'string' ? data.mime : '',
    size_bytes: Number(data.size_bytes) || 0,
    created_at: typeof data.created_at === 'string' ? data.created_at : '',
    uploaded_by_name:
      typeof data.uploaded_by_name === 'string' && data.uploaded_by_name ? data.uploaded_by_name : null,
    file_url:
      typeof data.file_url === 'string' && data.file_url ? data.file_url : `/api/ebooks/${id}/file`,
  }
}

function normalizeCompletionItem(raw: unknown): EbookCompletionItem | null {
  if (!raw || typeof raw !== 'object') return null
  const data = raw as Record<string, unknown>
  const editionId = Number(data.edition_id)
  if (!Number.isFinite(editionId) || editionId <= 0) return null
  const files = Array.isArray(data.files)
    ? data.files.map(normalizeEbookItem).filter((item): item is EbookItem => Boolean(item))
    : []
  const authors = Array.isArray(data.authors)
    ? data.authors
        .map((author) => {
          if (typeof author === 'string') return { name: author }
          if (author && typeof author === 'object' && 'name' in author) {
            const a = author as { name?: unknown; role?: unknown }
            return {
              name: typeof a.name === 'string' ? a.name : '',
              role: typeof a.role === 'string' ? a.role : null,
            }
          }
          return null
        })
        .filter((author): author is { name: string; role?: string | null } => Boolean(author && author.name))
    : []
  return {
    edition_id: editionId,
    title: typeof data.title === 'string' && data.title.trim() ? data.title : '书名待补充',
    authors,
    cover_url: typeof data.cover_url === 'string' && data.cover_url ? data.cover_url : null,
    ebook_status: typeof data.ebook_status === 'string' ? data.ebook_status : 'missing',
    key_flag: Boolean(data.key_flag),
    location: typeof data.location === 'string' && data.location ? data.location : null,
    location_label:
      typeof data.location_label === 'string' && data.location_label ? data.location_label : null,
    files,
    updated_at: typeof data.updated_at === 'string' ? data.updated_at : null,
    edition_statement:
      typeof data.edition_statement === 'string' ? data.edition_statement : null,
    subtitle: typeof data.subtitle === 'string' ? data.subtitle : null,
  }
}

function normalizeCompletion(raw: unknown): EbookCompletionResponse {
  const data = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const rawCounts = data.counts && typeof data.counts === 'object' ? (data.counts as Record<string, unknown>) : {}
  const counts: EbookCounts = {
    have: toCount(rawCounts.have),
    missing: toCount(rawCounts.missing),
    wanted: toCount(rawCounts.wanted),
    other_edition: toCount(rawCounts.other_edition),
    not_needed: toCount(rawCounts.not_needed),
  }
  const items = Array.isArray(data.items)
    ? data.items.map(normalizeCompletionItem).filter((item): item is EbookCompletionItem => Boolean(item))
    : []
  const totalRaw = Number(data.total)
  return {
    counts,
    total: Number.isFinite(totalRaw) && totalRaw >= 0 ? Math.floor(totalRaw) : items.length,
    items,
  }
}

/** 电子书补全清单；不传 status 或传 all 时返回全部（不携带 status 参数）。 */
export async function getEbookCompletion(
  status?: EbookStatus | EbookStatusValue | 'all' | '' | null,
): Promise<EbookCompletionResponse> {
  const search = new URLSearchParams()
  if (status && status !== 'all') search.set('status', status)
  const query = search.toString()
  const response = await ebookFetch(`/ebooks/completion${query ? `?${query}` : ''}`)
  return normalizeCompletion(await readJson<unknown>(response))
}

/* ------------------------------ 上传 / 删除 / 状态 ------------------------------ */

/** 上传 PDF / EPUB 到指定书目（multipart 字段名 file）。 */
export async function uploadEditionEbook(editionId: number, file: File): Promise<EbookUploadResponse> {
  const id = assertPositiveId(editionId, '书目编号')
  if (!file) throw new EbookApiError(0, 'INVALID_FILE', '请选择要上传的 PDF / EPUB 文件')
  const form = new FormData()
  form.append('file', file, file.name || 'ebook')
  const response = await ebookFetch(`/editions/${id}/ebooks`, {
    method: 'POST',
    body: form,
    timeoutMs: 600000,
  })
  const data = await readJson<Record<string, unknown>>(response)
  const ebook = normalizeEbookItem(data?.ebook)
  if (!data || !ebook) {
    throw new EbookApiError(response.status, 'BAD_RESPONSE', '上传成功但服务返回数据异常，请刷新页面确认')
  }
  return {
    ebook,
    edition: (data.edition ?? {}) as EbookUploadResponse['edition'],
  }
}

/** 删除电子书文件；返回更新后的 edition（含 ebook_status / ebooks）。 */
export async function deleteEbook(ebookId: number): Promise<EbookEditionResponse> {
  const id = assertPositiveId(ebookId, '电子书编号')
  const response = await ebookFetch(`/ebooks/${id}`, { method: 'DELETE' })
  const data = await readJson<Record<string, unknown>>(response)
  return { edition: (data?.edition ?? {}) as EbookEditionResponse['edition'] }
}

/** 设置书目电子版状态；有文件只允许 have，无文件不能设 have（后端校验）。 */
export async function updateEbookStatus(
  editionId: number,
  status: EbookStatus | EbookStatusValue,
): Promise<EbookEditionResponse> {
  const id = assertPositiveId(editionId, '书目编号')
  const response = await ebookFetch(`/editions/${id}/ebook-status`, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ebook_status: status }),
  })
  const data = await readJson<Record<string, unknown>>(response)
  return { edition: (data?.edition ?? {}) as EbookEditionResponse['edition'] }
}

/* ------------------------------ 鉴权读取文件 ------------------------------ */

function parseDownloadFilename(header: string | null, fallback: string): string {
  if (!header) return fallback
  const utf8 = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header)
  if (utf8 && utf8[1]) {
    try {
      return decodeURIComponent(utf8[1].trim().replace(/^"|"$/g, ''))
    } catch {
      /* 继续尝试普通 filename */
    }
  }
  const plain = /filename\s*=\s*"?([^";]+)"?/i.exec(header)
  if (plain && plain[1]) {
    const raw = plain[1].trim()
    try {
      return decodeURIComponent(raw)
    } catch {
      return raw
    }
  }
  return fallback
}

function detectFileKind(mime: string, filename: string, hinted?: string | null): EbookFileKind {
  const hint = (hinted ?? '').trim().toLowerCase()
  const lowerName = filename.toLowerCase()
  if (hint === 'pdf' || hint === 'epub') return hint
  if (mime.includes('epub') || lowerName.endsWith('.epub')) return 'epub'
  if (mime.includes('pdf') || lowerName.endsWith('.pdf')) return 'pdf'
  return 'unknown'
}

export interface EbookFileFetchOptions {
  signal?: AbortSignal
  timeoutMs?: number
  /** 仅用于在响应头缺失时兜底判断格式（来自页面 query）。 */
  formatHint?: string | null
  skipAuthNotify?: boolean
}

async function fetchEbookFileResource(
  ebookId: number,
  options: EbookFileFetchOptions = {},
): Promise<EbookBlobPayload> {
  const id = assertPositiveId(ebookId, '电子书编号')
  const response = await ebookFetch(`/ebooks/${id}/file`, {
    headers: { Accept: 'application/pdf, application/epub+zip, */*' },
    timeoutMs: options.timeoutMs ?? 600000,
    signal: options.signal,
    skipAuthNotify: options.skipAuthNotify,
  })
  const mime = (response.headers.get('content-type') ?? '').split(';')[0].trim().toLowerCase()
  const fallbackName = `ebook-${id}`
  const filename = parseDownloadFilename(response.headers.get('content-disposition'), fallbackName)
  const blob = await response.blob()
  return {
    blob,
    mime,
    filename: filename === fallbackName ? '' : filename,
    format: detectFileKind(mime, filename, options.formatHint),
    sizeBytes: blob.size,
  }
}

/** 取电子书文件（Blob，用于下载 / 直读）。 */
export async function fetchEbookBlob(
  ebookId: number,
  options: EbookFileFetchOptions = {},
): Promise<EbookBlobPayload> {
  return fetchEbookFileResource(ebookId, options)
}

/**
 * 取电子书文件（ArrayBuffer，供 PDF.js / EPUB.js 渲染）。
 * 走同源 Cookie 鉴权；401 会触发登录跳转（或由调用方按错误处理）。
 */
export async function fetchEbookFile(
  ebookId: number,
  options: EbookFileFetchOptions = {},
): Promise<EbookFilePayload> {
  const payload = await fetchEbookFileResource(ebookId, options)
  let arrayBuffer: ArrayBuffer
  try {
    arrayBuffer = await payload.blob.arrayBuffer()
  } catch {
    throw new EbookApiError(0, 'READ_FAILED', '电子书文件读取失败，请重试')
  }
  return { ...payload, arrayBuffer }
}

/** 便于视图直接生成文件读取地址（用于新窗口打开 / 调试；阅读器不直接使用）。 */
export function ebookFileUrl(ebookId: number): string {
  return `${API_BASE}/ebooks/${assertPositiveId(ebookId, '电子书编号')}/file`
}

export { EMPTY_COUNTS }
