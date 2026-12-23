/**
 * 电子书（V1.0 补齐）前端模型与共享展示辅助。
 * 字段口径对齐 app/docs/V1.0-补齐-接口与页面契约.md 第 3 节：
 * - 上传：POST /api/editions/{id}/ebooks → { ebook, edition }
 * - 补全清单：GET /api/ebooks/completion?status= → { counts, total, items }
 * - 状态：PATCH /api/editions/{id}/ebook-status → { edition }
 * - 删除：DELETE /api/ebooks/{id} → { edition }
 * 独立于共享 src/types.ts，避免改动公共类型文件。
 */
import type { PillTone } from '../constants'
import type { Author, EbookStatus, EditionDetail } from '../types'

export type { EbookStatus }

/** 电子书状态（与后端 ebook_status 枚举一致）。 */
export type EbookStatusValue = 'have' | 'missing' | 'wanted' | 'other_edition' | 'not_needed'

/** 单个电子书文件（PDF / EPUB）。 */
export interface EbookItem {
  id: number
  edition_id: number
  filename: string
  /** 小写格式标识：pdf / epub（兼容后端返回大写）。 */
  format: string
  mime: string
  size_bytes: number
  created_at: string
  uploaded_by_name?: string | null
  /** 鉴权读取地址：/api/ebooks/{id}/file */
  file_url?: string
}

/** 补全清单行（GET /api/ebooks/completion 的 items 元素）。 */
export interface EbookCompletionItem {
  edition_id: number
  title: string
  authors: Author[]
  cover_url: string | null
  ebook_status: EbookStatus | EbookStatusValue | string
  key_flag: boolean
  /** 架层码，如 A01；可能为空（未在架 / 未定位）。 */
  location: string | null
  /** 中文位置标签，如“A 架第 1 层”；后端可选返回。 */
  location_label?: string | null
  files: EbookItem[]
  updated_at: string | null
  /** 以下为兼容扩展字段（后端不一定返回）。 */
  edition_statement?: string | null
  subtitle?: string | null
}

export interface EbookCounts {
  have: number
  missing: number
  wanted: number
  other_edition: number
  not_needed: number
}

export interface EbookCompletionResponse {
  /** 全量统计（不随 status 筛选变化）。 */
  counts: EbookCounts
  /** 当前筛选下的条数；全部时为总条数。 */
  total: number
  items: EbookCompletionItem[]
}

/**
 * 后端 edition 响应（edition_detail）在契约中新增了 `ebooks` 字段；
 * 共享 EditionDetail 尚未声明该字段，这里做兼容扩展，不修改共享类型。
 */
export interface EbookEdition extends EditionDetail {
  ebooks?: EbookItem[]
}

export interface EbookUploadResponse {
  ebook: EbookItem
  edition: EbookEdition
}

export interface EbookEditionResponse {
  edition: EbookEdition
}

/** 阅读器取到的文件内容（由鉴权接口 GET /api/ebooks/{id}/file 返回）。 */
export type EbookFileKind = 'pdf' | 'epub' | 'unknown'

export interface EbookBlobPayload {
  blob: Blob
  mime: string
  filename: string
  format: EbookFileKind
  sizeBytes: number
}

export interface EbookFilePayload extends EbookBlobPayload {
  arrayBuffer: ArrayBuffer
}

/** EbookPanel 操作成功后 `updated` 事件携带的摘要。 */
export type EbookUpdateReason = 'upload' | 'delete' | 'status'

export interface EbookUpdatePayload {
  reason: EbookUpdateReason
  edition?: EbookEdition
  ebooks?: EbookItem[]
  ebook_status?: EbookStatus | EbookStatusValue | string
}

/* ------------------------------ 展示辅助（共享） ------------------------------ */

export const EBOOK_STATUS_VALUES: EbookStatusValue[] = [
  'have',
  'missing',
  'wanted',
  'other_edition',
  'not_needed',
]

/** 统计卡 / 筛选用的短标签（完整标签见 constants.EBOOK_STATUS_LABEL）。 */
export const EBOOK_STATUS_SHORT: Record<EbookStatusValue, string> = {
  have: '已有',
  missing: '暂无',
  wanted: '待补充',
  other_edition: '其他版本',
  not_needed: '无需补充',
}

/** 状态对应的胶囊色调。 */
export const EBOOK_STATUS_TONE: Record<EbookStatusValue, PillTone> = {
  have: 'green',
  missing: 'muted',
  wanted: 'warn',
  other_edition: 'ink',
  not_needed: 'muted',
}

export interface EbookStatusOption {
  value: EbookStatusValue
  label: string
  short: string
  desc: string
}

/** 状态设置弹层选项（顺序与补全清单统计卡一致）。 */
export const EBOOK_STATUS_OPTIONS: EbookStatusOption[] = [
  {
    value: 'have',
    label: '已有电子版',
    short: '已有',
    desc: '书库中已有可阅读的 PDF / EPUB 文件（上传文件后自动设为该状态）',
  },
  {
    value: 'missing',
    label: '暂无电子版',
    short: '暂无',
    desc: '目前还没有电子版文件，后续可补充',
  },
  {
    value: 'wanted',
    label: '待补充电子版',
    short: '待补充',
    desc: '计划补充电子版，列入待办优先寻找',
  },
  {
    value: 'other_edition',
    label: '仅有其他版本电子版',
    short: '其他版本',
    desc: '只找到其他版次 / 其他出版社的电子版，与馆藏实体册不完全一致',
  },
  {
    value: 'not_needed',
    label: '无需补充',
    short: '无需补充',
    desc: '不需要电子版，不再列入补全清单',
  },
]

export function normalizeEbookStatus(status: string | null | undefined): EbookStatusValue | '' {
  if (status === 'have' || status === 'missing' || status === 'wanted' || status === 'other_edition' || status === 'not_needed') {
    return status
  }
  return ''
}

export function ebookStatusTone(status: string | null | undefined): PillTone {
  const normalized = normalizeEbookStatus(status)
  return normalized ? EBOOK_STATUS_TONE[normalized] : 'muted'
}

export function normalizeFormat(format: string | null | undefined): EbookFileKind {
  const value = (format ?? '').trim().toLowerCase()
  if (value === 'pdf' || value === 'epub') return value
  return 'unknown'
}

export function formatEbookKind(format: string | null | undefined): string {
  const kind = normalizeFormat(format)
  if (kind === 'pdf') return 'PDF'
  if (kind === 'epub') return 'EPUB'
  return (format ?? '').trim().toUpperCase() || '文件'
}

/** 文件大小：B / KB / MB（电子书上限 300MB）。 */
export function formatFileSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) return '—'
  const value = Number(bytes)
  if (value < 0) return '—'
  if (value < 1024) return `${Math.round(value)} B`
  if (value < 1024 * 1024) {
    const kb = value / 1024
    return `${kb < 10 ? kb.toFixed(1) : Math.round(kb)} KB`
  }
  const mb = value / 1024 / 1024
  if (mb < 10) return `${mb.toFixed(1)} MB`
  if (mb < 1000) return `${Math.round(mb)} MB`
  return `${(mb / 1024).toFixed(2)} GB`
}

/**
 * 位置展示：优先使用后端中文 location_label；否则将架层码（如 A01）转成“A 架第 1 层”。
 */
export function ebookLocationText(location: string | null | undefined, label?: string | null): string {
  const text = (label ?? '').trim()
  if (text) return text
  const code = (location ?? '').trim()
  if (!code) return '未在架 / 未定位'
  const match = /^([A-Za-z])\s*0*(\d+)$/.exec(code)
  if (match) return `${match[1].toUpperCase()} 架第 ${Number(match[2])} 层`
  return code
}

export interface ReaderLinkOptions {
  editionId?: number | null
  title?: string | null
}

/**
 * 在线阅读路由：/ebooks/{ebookId}/read
 * 附带 edition/title/name/format 查询参数，便于阅读器显示标题与“返回详情”；
 * 即使不带参数直接访问，阅读器也可从文件响应头推断格式与文件名。
 */
export function buildReaderLink(
  ebook: Pick<EbookItem, 'id' | 'filename' | 'format'>,
  options: ReaderLinkOptions = {},
): { path: string; query: Record<string, string> } {
  const query: Record<string, string> = {}
  if (options.editionId) query.edition = String(options.editionId)
  if (options.title) query.title = options.title
  if (ebook.filename) query.name = ebook.filename
  if (ebook.format) query.format = ebook.format
  return { path: `/ebooks/${ebook.id}/read`, query }
}
