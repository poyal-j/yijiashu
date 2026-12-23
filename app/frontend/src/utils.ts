import { COVER_ACCENT_PALETTE, COVER_BG_PALETTE, INFO_STATUS_LABEL, SOURCE_TYPE_LABEL } from './constants'
import type { Author, CoverBook, InfoStatus } from './types'

/* ------------------------------ 基础工具 ------------------------------ */

export function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

/** 稳定字符串哈希（djb2），同一书名/ISBN 永远得到同一套封面配色。 */
export function hashString(input: string): number {
  let hash = 5381
  for (let i = 0; i < input.length; i += 1) {
    hash = (hash * 33) ^ input.charCodeAt(i)
  }
  return hash >>> 0
}

export function uuid(): string {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID()
    }
  } catch {
    /* 忽略，走降级 */
  }
  const bytes = new Uint8Array(16)
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes)
  } else {
    for (let i = 0; i < 16; i += 1) bytes[i] = Math.floor(Math.random() * 256)
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

export function readStorage(key: string): string | null {
  try {
    return window.localStorage.getItem(key)
  } catch {
    return null
  }
}

export function writeStorage(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value)
  } catch {
    /* 隐私模式/配额不足时静默忽略 */
  }
}

export function removeStorage(key: string): void {
  try {
    window.localStorage.removeItem(key)
  } catch {
    /* 忽略 */
  }
}

/** 同一设备稳定标识（扫码会话用），仅存本地，不含个人信息。 */
export function getDeviceId(): string {
  const key = 'yjs:device-id'
  let id = readStorage(key)
  if (!id) {
    id = uuid()
    writeStorage(key, id)
  }
  return id
}

/** 登录后跳转地址只接受站内路径，避免开放重定向。 */
export function safeRedirect(raw: unknown): string | null {
  if (typeof raw !== 'string') return null
  const value = raw.trim()
  if (!value.startsWith('/') || value.startsWith('//')) return null
  if (value.startsWith('/login')) return null
  return value
}

/* ------------------------------ 文字封面 ------------------------------ */

export interface CoverTheme {
  bg: string
  accent: string
}

export function coverTheme(book: Pick<CoverBook, 'title' | 'isbn13'>): CoverTheme {
  const seed = hashString(`${book.title ?? ''}|${book.isbn13 ?? ''}`)
  return {
    bg: COVER_BG_PALETTE[seed % COVER_BG_PALETTE.length],
    accent: COVER_ACCENT_PALETTE[(seed >>> 5) % COVER_ACCENT_PALETTE.length],
  }
}

/* ------------------------------ 时间 / 金额 ------------------------------ */

function dateParts(iso: string | null | undefined, timeZone?: string): Record<string, string> | null {
  if (!iso) return null
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return null
  try {
    const formatter = new Intl.DateTimeFormat('zh-CN', {
      timeZone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    })
    const parts: Record<string, string> = {}
    for (const part of formatter.formatToParts(date)) {
      if (part.type !== 'literal') parts[part.type] = part.value
    }
    return parts
  } catch {
    return {
      year: String(date.getFullYear()),
      month: String(date.getMonth() + 1).padStart(2, '0'),
      day: String(date.getDate()).padStart(2, '0'),
      hour: String(date.getHours()).padStart(2, '0'),
      minute: String(date.getMinutes()).padStart(2, '0'),
    }
  }
}

/** 浏览器本地时区显示，如 2026-12-17 10:10。 */
export function formatDateTime(iso: string | null | undefined, timeZone?: string): string {
  const p = dateParts(iso, timeZone)
  if (!p) return '—'
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`
}

/** P0 报告统一按北京时间展示。 */
export function formatBeijingDateTime(iso: string | null | undefined): string {
  return formatDateTime(iso, 'Asia/Shanghai')
}

export function formatDate(iso: string | null | undefined, timeZone?: string): string {
  const p = dateParts(iso, timeZone)
  if (!p) return '—'
  return `${p.year}-${p.month}-${p.day}`
}

export function formatMonth(iso: string | null | undefined): string {
  const p = dateParts(iso)
  if (!p) return '—'
  return `${p.year}-${p.month}`
}

export function formatCny(value: number | null | undefined, digits = 4): string {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '—'
  return `¥${Number(value).toFixed(digits)}`
}

export function formatPercent(value: number | null | undefined, digits = 1): string {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '—'
  return `${(Number(value) * 100).toFixed(digits)}%`
}

export function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return '—'
  const value = Number(ms)
  if (value < 1000) return `${Math.round(value)} ms`
  return `${(value / 1000).toFixed(1)} s`
}

export function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '—'
  return Number(value).toLocaleString('zh-CN')
}

/* ------------------------------ 书目字段展示 ------------------------------ */

/** 按角色合并作者，如“李康、贺佳 主编；王五 著”。 */
export function formatAuthors(authors?: Author[] | null): string {
  const list = (authors ?? []).filter((a) => a && a.name)
  if (!list.length) return '作者待补充'
  const groups: { role: string; names: string[] }[] = []
  for (const author of list) {
    const role = (author.role ?? '').trim()
    const found = groups.find((g) => g.role === role)
    if (found) found.names.push(author.name)
    else groups.push({ role, names: [author.name] })
  }
  return groups.map((g) => (g.role ? `${g.names.join('、')} ${g.role}` : g.names.join('、'))).join('；')
}

export function infoStatusLabel(status?: InfoStatus | string | null): string {
  if (!status) return '—'
  return INFO_STATUS_LABEL[status] ?? status
}

export function sourceTypeLabel(type?: string | null): string {
  if (!type) return '公开来源'
  return SOURCE_TYPE_LABEL[type] ?? '公开来源'
}

export function isHttpUrl(url: string | null | undefined): url is string {
  return typeof url === 'string' && /^https?:\/\//i.test(url)
}

/** 去掉 ISBN / 条码中的连字符与空白。 */
export function cleanBarcode(raw: string): string {
  return raw.replace(/[\s-]/g, '')
}

export function formatIsbn(isbn: string | null | undefined): string {
  if (!isbn) return '—'
  return isbn
}

/** 展示出版日期原始精度（YYYY / YYYY-MM / YYYY-MM-DD）。 */
export function displayPublishDate(value: string | null | undefined): string {
  return value && value.trim() ? value : '—'
}

export function truncate(text: string, max: number): string {
  if (text.length <= max) return text
  return `${text.slice(0, max - 1)}…`
}

/* ------------------------------ 下载 ------------------------------ */

export function triggerDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.rel = 'noopener'
  anchor.style.display = 'none'
  document.body.appendChild(anchor)
  anchor.click()
  anchor.remove()
  setTimeout(() => URL.revokeObjectURL(url), 4000)
}

export function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError'
}
