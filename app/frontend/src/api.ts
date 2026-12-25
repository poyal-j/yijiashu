/**
 * 同源 API 客户端。
 * - 所有写请求自动附带 `X-Yijiashu-Request: 1`；
 * - 使用 Cookie 会话（同源 fetch，credentials: 'same-origin'）；
 * - 401 交由全局处理器跳转登录页（登录/会话探测等显式跳过）；
 * - 不在前端保存任何 API Key。
 */
import type {
  AddCopyPayload,
  AddCopyResponse,
  AiSettings,
  AiSettingsPatch,
  AuthUser,
  BackupRunResponse,
  BackupStatus,
  CopyOperationResponse,
  CopyReorderResponse,
  CreateEditionVolumePayload,
  CreateEditionVolumeResponse,
  DeleteEditionResponse,
  DiscoverKeyCandidate,
  DiscoverOverview,
  EditionDetail,
  EditionListParams,
  EditionListResponse,
  EditionPatchPayload,
  ExportFormat,
  ExportParams,
  FinishScanResponse,
  HistoryListResponse,
  HistoryQuery,
  ImportCommitResponse,
  ImportPreviewResponse,
  JobSummary,
  KeyCandidateListResponse,
  ManualEditionCreatePayload,
  ManualEditionCreateResponse,
  MembersResponse,
  MetaResponse,
  P0BatchCreateResponse,
  P0BatchDetail,
  P0BatchListResponse,
  P0SampleCreatePayload,
  P0SampleCreateResponse,
  P0SampleListItem,
  P0SamplePatchPayload,
  P0SamplePatchResponse,
  PublicMeta,
  RearrangeCrop,
  RearrangeScopePreview,
  RearrangeSearchResponse,
  RearrangeStatus,
  RearrangeTaskDetail,
  RearrangeTaskListResponse,
  ResearchReportDetail,
  ScanCheckResult,
  ScanEntryPayload,
  ScanEntryResponse,
  ScanSession,
  ShelfCreatePayload,
  ShelfDeleteResponse,
  ShelfLevelDetail,
  ShelfResponse,
  ShelvesResponse,
  SplitCopyPayload,
  SplitCopyResponse,
  StatsOverview,
  UndoScanResponse,
  User,
  WishlistConvertResponse,
  WishlistCreatePayload,
  WishlistItem,
  WishlistListResponse,
  WishlistUpdatePayload,
} from './types'

const API_BASE = '/api'

export class ApiError extends Error {
  readonly status: number
  readonly code: string
  readonly details?: Record<string, unknown>

  constructor(status: number, code: string, message: string, details?: Record<string, unknown>) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.details = details
  }
}

type UnauthorizedHandler = () => void
let unauthorizedHandler: UnauthorizedHandler | null = null
let unauthorizedNotifiedAt = 0

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  unauthorizedHandler = handler
}

function notifyUnauthorized(): void {
  const now = Date.now()
  // 多个并发请求同时 401 时只通知一次，避免连弹提示。
  if (now - unauthorizedNotifiedAt < 1500) return
  unauthorizedNotifiedAt = now
  unauthorizedHandler?.()
}

function statusFallbackMessage(status: number): string {
  if (status === 400) return '请求有误，请检查后重试'
  if (status === 401) return '登录已过期，请重新登录'
  if (status === 403) return '没有权限执行此操作'
  if (status === 404) return '请求的内容不存在或已被移除'
  if (status === 409) return '操作发生冲突，请刷新后重试'
  if (status === 422) return '提交的内容有误，请检查后重试'
  if (status === 429) return '操作过于频繁，请稍后再试'
  if (status >= 500) return '服务暂时不可用，请稍后重试'
  return '请求失败，请稍后重试'
}

function buildError(status: number, code: string, message: string, details?: Record<string, unknown>): ApiError {
  return new ApiError(status, code, message || statusFallbackMessage(status), details)
}

async function parseErrorResponse(response: Response): Promise<ApiError> {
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
        const code = typeof data.code === 'string' ? data.code : fallbackCode
        let message = typeof data.message === 'string' ? data.message : ''
        if (!message && typeof data.detail === 'string') message = data.detail
        if (!message && Array.isArray(data.detail)) {
          const parts = data.detail
            .map((item) =>
              item && typeof item === 'object' && 'msg' in item ? String((item as { msg: unknown }).msg) : '',
            )
            .filter(Boolean)
          if (parts.length) message = `提交的内容有误：${parts.join('；')}`
        }
        const details =
          data.details && typeof data.details === 'object'
            ? (data.details as Record<string, unknown>)
            : undefined
        return buildError(response.status, code, message, details)
      }
    } catch {
      /* 非 JSON 错误体，走兜底文案 */
    }
  }
  return buildError(response.status, fallbackCode, statusFallbackMessage(response.status))
}

interface RequestOptions extends Omit<RequestInit, 'body'> {
  body?: unknown
  /** 登录、会话探测、登出等接口不触发全局 401 跳转。 */
  skipAuthRedirect?: boolean
  timeoutMs?: number
}

function buildHeaders(method: string, body: unknown, base?: HeadersInit): Headers {
  const headers = new Headers(base)
  headers.set('Accept', 'application/json')
  const upper = method.toUpperCase()
  if (body !== undefined) {
    headers.set('Content-Type', 'application/json')
  }
  if (['POST', 'PATCH', 'PUT', 'DELETE'].includes(upper)) {
    headers.set('X-Yijiashu-Request', '1')
  }
  return headers
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { body, skipAuthRedirect = false, timeoutMs = 30000, headers: rawHeaders, ...init } = options
  const method = (init.method ?? 'GET').toUpperCase()
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeoutMs)

  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      ...init,
      method,
      headers: buildHeaders(method, body, rawHeaders),
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: 'same-origin',
      signal: controller.signal,
    })
  } catch (error) {
    window.clearTimeout(timer)
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(0, 'TIMEOUT', '请求超时，请稍后重试')
    }
    throw new ApiError(0, 'NETWORK_ERROR', '网络连接失败，请检查网络后重试')
  }
  window.clearTimeout(timer)

  if (!response.ok) {
    const apiError = await parseErrorResponse(response)
    if (response.status === 401 && !skipAuthRedirect) {
      notifyUnauthorized()
    }
    throw apiError
  }

  if (response.status === 204) return undefined as T
  const contentType = response.headers.get('content-type') ?? ''
  if (contentType.includes('application/json')) {
    return (await response.json()) as T
  }
  const text = await response.text()
  return (text ? (JSON.parse(text) as T) : (undefined as T))
}

function queryString(params: Record<string, string | number | boolean | null | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === '') continue
    search.set(key, String(value))
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

/* ------------------------------ 认证 / 元信息 ------------------------------ */

export async function getPublicMeta(): Promise<PublicMeta> {
  return request<PublicMeta>('/meta/public', { skipAuthRedirect: true })
}

export async function login(username: string, password: string): Promise<{ user: User }> {
  return request<{ user: User }>('/auth/login', {
    method: 'POST',
    body: { username, password },
    skipAuthRedirect: true,
  })
}

export async function logout(): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>('/auth/logout', { method: 'POST', skipAuthRedirect: true })
}

export async function getMe(): Promise<{ user: User }> {
  return request<{ user: User }>('/auth/me', { skipAuthRedirect: true })
}

export async function changePassword(currentPassword: string, newPassword: string): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>('/auth/change-password', {
    method: 'POST',
    body: { current_password: currentPassword, new_password: newPassword },
  })
}

export async function getMembers(): Promise<MembersResponse> {
  return request<MembersResponse>('/members')
}

export async function getMeta(): Promise<MetaResponse> {
  return request<MetaResponse>('/meta')
}

/** 契约写明“返回 stats 同结构（可含 P0 进度）”；兼容可能的 { stats } 包裹。 */
export async function getStatsOverview(): Promise<StatsOverview> {
  const data = await request<StatsOverview | { stats: StatsOverview }>('/stats/overview')
  if (data && typeof data === 'object' && 'stats' in data && data.stats && typeof data.stats === 'object') {
    return data.stats
  }
  return data as StatsOverview
}

/* ------------------------------ 书架 ------------------------------ */

export async function getShelves(): Promise<ShelvesResponse> {
  return request<ShelvesResponse>('/shelves')
}

export async function getShelfLevel(code: string): Promise<ShelfLevelDetail> {
  return request<ShelfLevelDetail>(`/shelves/levels/${encodeURIComponent(code)}`)
}

/** 新增书架（V1.0）：code 为单个大写字母 A–Z，levels 默认 3（1–5）。 */
export async function createShelf(payload: ShelfCreatePayload): Promise<ShelfResponse> {
  return request<ShelfResponse>('/shelves', { method: 'POST', body: payload })
}

/** 重命名书架（V1.0）。 */
export async function renameShelf(code: string, name: string): Promise<ShelfResponse> {
  return request<ShelfResponse>(`/shelves/${encodeURIComponent(code)}`, { method: 'PATCH', body: { name } })
}

/** 删除空书架（V1.0）：任一层有在架实体册时后端返回 409 SHELF_NOT_EMPTY。 */
export async function deleteShelf(code: string): Promise<ShelfDeleteResponse> {
  return request<ShelfDeleteResponse>(`/shelves/${encodeURIComponent(code)}`, { method: 'DELETE' })
}

/** 在书架末尾追加一层（V1.0）：最多 5 层，超出返回 409 MAX_LEVELS。 */
export async function addShelfLevel(code: string): Promise<ShelfResponse> {
  return request<ShelfResponse>(`/shelves/${encodeURIComponent(code)}/levels`, { method: 'POST' })
}

/** 删除空层（V1.0）：有在架册 409 LEVEL_NOT_EMPTY；少于 3 层 409 MIN_LEVELS；后续层自动重新编号。 */
export async function deleteShelfLevel(shelfCode: string, levelCode: string): Promise<ShelfResponse> {
  return request<ShelfResponse>(
    `/shelves/${encodeURIComponent(shelfCode)}/levels/${encodeURIComponent(levelCode)}`,
    { method: 'DELETE' },
  )
}

/* ------------------------------ 书目 / 书库 ------------------------------ */

export async function getEditions(params: EditionListParams = {}): Promise<EditionListResponse> {
  return request<EditionListResponse>(`/editions${queryString({ ...params })}`)
}

export async function getEdition(id: number): Promise<EditionDetail> {
  return request<EditionDetail>(`/editions/${id}`)
}

export async function patchEdition(id: number, payload: EditionPatchPayload): Promise<EditionDetail> {
  return request<EditionDetail>(`/editions/${id}`, { method: 'PATCH', body: payload })
}

/**
 * 彻底删除书目（含全部实体册/电子书/封面/查询记录）；需输入确认词「删除」；不可恢复。
 * 使用 POST 别名：部分手机 WebView（如微信内置浏览器）或隧道代理会拒绝带 JSON body 的 DELETE
 * （实测经隧道返回 400 Invalid HTTP request received）。后端同时保留 DELETE /editions/{id}。
 */
export async function deleteEdition(id: number, confirm: string): Promise<DeleteEditionResponse> {
  return request<DeleteEditionResponse>(`/editions/${id}/delete`, {
    method: 'POST',
    body: { confirm },
    timeoutMs: 60000,
  })
}

/** 无 ISBN 图书手动入库：直接创建书目 + 在架实体册，不创建查询任务。 */
export async function createManualEdition(
  payload: ManualEditionCreatePayload,
): Promise<ManualEditionCreateResponse> {
  return request<ManualEditionCreateResponse>('/editions/manual', { method: 'POST', body: payload, timeoutMs: 30000 })
}

export async function refreshEdition(id: number): Promise<{ job: JobSummary; edition: EditionDetail }> {
  return request<{ job: JobSummary; edition: EditionDetail }>(`/editions/${id}/refresh`, { method: 'POST' })
}

export async function setEditionKey(id: number, keyFlag: boolean): Promise<{ edition: EditionDetail }> {
  return request<{ edition: EditionDetail }>(`/editions/${id}/key`, {
    method: 'POST',
    body: { key_flag: keyFlag },
  })
}

/** 用户上传/拍摄封面（multipart，不设置 Content-Type，让浏览器带 boundary）。 */
export async function uploadEditionCover(id: number, file: File): Promise<{ edition: EditionDetail }> {
  const body = new FormData()
  body.append('file', file, file.name || 'cover.jpg')
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 60000)
  let response: Response
  try {
    response = await fetch(`${API_BASE}/editions/${id}/cover`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { Accept: 'application/json', 'X-Yijiashu-Request': '1' },
      body,
      signal: controller.signal,
    })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(0, 'TIMEOUT', '封面上传超时，请检查网络后重试')
    }
    throw new ApiError(0, 'NETWORK_ERROR', '网络连接失败，请检查网络后重试')
  } finally {
    window.clearTimeout(timer)
  }
  if (!response.ok) {
    const apiError = await parseErrorResponse(response)
    if (response.status === 401) notifyUnauthorized()
    throw apiError
  }
  return (await response.json()) as { edition: EditionDetail }
}

export async function deleteEditionCover(id: number): Promise<{ edition: EditionDetail }> {
  return request<{ edition: EditionDetail }>(`/editions/${id}/cover`, { method: 'DELETE' })
}

/* ------------------------------ V1.1 层位实拍照片 ------------------------------ */

/** 上传/更换层位照片（multipart；服务端压缩并去 EXIF）。 */
export async function uploadLevelPhoto(
  code: string,
  file: File,
): Promise<{ level: ShelfLevelDetail; photo_url: string | null }> {
  const body = new FormData()
  body.append('file', file, file.name || 'level.jpg')
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 60000)
  let response: Response
  try {
    response = await fetch(`${API_BASE}/shelves/levels/${encodeURIComponent(code)}/photo`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { Accept: 'application/json', 'X-Yijiashu-Request': '1' },
      body,
      signal: controller.signal,
    })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(0, 'TIMEOUT', '层位照片上传超时，请检查网络后重试')
    }
    throw new ApiError(0, 'NETWORK_ERROR', '网络连接失败，请检查网络后重试')
  } finally {
    window.clearTimeout(timer)
  }
  if (!response.ok) {
    const apiError = await parseErrorResponse(response)
    if (response.status === 401) notifyUnauthorized()
    throw apiError
  }
  return (await response.json()) as { level: ShelfLevelDetail; photo_url: string | null }
}

export async function deleteLevelPhoto(
  code: string,
): Promise<{ level: ShelfLevelDetail; photo_url: string | null }> {
  return request<{ level: ShelfLevelDetail; photo_url: string | null }>(
    `/shelves/levels/${encodeURIComponent(code)}/photo`,
    { method: 'DELETE' },
  )
}

/* ------------------------------ 任务 ------------------------------ */

export async function getJob(id: number): Promise<{ job: JobSummary }> {
  return request<{ job: JobSummary }>(`/jobs/${id}`)
}

export async function getJobs(ids: number[]): Promise<{ items: JobSummary[] }> {
  if (!ids.length) return { items: [] }
  return request<{ items: JobSummary[] }>(`/jobs${queryString({ ids: ids.join(',') })}`)
}

/* ------------------------------ 扫码 ------------------------------ */

export async function scanCheck(raw: string): Promise<ScanCheckResult> {
  return request<ScanCheckResult>(`/scan/check${queryString({ isbn: raw })}`)
}

export async function createScanSession(payload: {
  mode: 'continuous' | 'add' | 'p0'
  target_level_code?: string | null
  p0_batch_id?: number | null
  device_id: string
}): Promise<{ session: ScanSession }> {
  return request<{ session: ScanSession }>('/scan/sessions', { method: 'POST', body: payload })
}

export async function submitScanEntry(payload: ScanEntryPayload): Promise<ScanEntryResponse> {
  return request<ScanEntryResponse>('/scan/entries', { method: 'POST', body: payload, timeoutMs: 45000 })
}

export async function undoScan(sessionId: number): Promise<UndoScanResponse> {
  return request<UndoScanResponse>(`/scan/sessions/${sessionId}/undo`, { method: 'POST' })
}

export async function finishScan(sessionId: number): Promise<FinishScanResponse> {
  return request<FinishScanResponse>(`/scan/sessions/${sessionId}/finish`, { method: 'POST' })
}

export async function addCopy(editionId: number, payload: AddCopyPayload): Promise<AddCopyResponse> {
  return request<AddCopyResponse>(`/editions/${editionId}/copies`, { method: 'POST', body: payload })
}

/* ------------------------------ 实体册操作（V1.0 补齐） ------------------------------ */

/** 移动在架实体册到目标层末尾；目标层可为当前层（移到本层末尾）。 */
export async function moveCopy(copyId: number, shelfLevelCode: string): Promise<CopyOperationResponse> {
  return request<CopyOperationResponse>(`/copies/${copyId}/move`, {
    method: 'POST',
    body: { shelf_level_code: shelfLevelCode },
  })
}

/** 层内上移/下移一位；到顶/到底返回 409 STATE_CONFLICT。 */
export async function reorderCopy(copyId: number, direction: 'up' | 'down'): Promise<CopyReorderResponse> {
  return request<CopyReorderResponse>(`/copies/${copyId}/reorder`, {
    method: 'POST',
    body: { direction },
  })
}

/** 标记已卖出（仅 on_shelf）；可附备注（≤500 字）；保留书目、重点、电子书与历史。 */
export async function sellCopy(copyId: number, note?: string | null): Promise<CopyOperationResponse> {
  const body = note && note.trim() ? { note: note.trim() } : {}
  return request<CopyOperationResponse>(`/copies/${copyId}/sell`, { method: 'POST', body })
}

/** 重新上架已卖出实体册（仅 sold）；必须选择已存在的目标层。 */
export async function reshelveCopy(copyId: number, shelfLevelCode: string): Promise<CopyOperationResponse> {
  return request<CopyOperationResponse>(`/copies/${copyId}/reshelve`, {
    method: 'POST',
    body: { shelf_level_code: shelfLevelCode },
  })
}

/** 编辑分册标签（V1.0）：传 null/空串清空；≤64 字；对 on_shelf/sold/uncollected 均可。 */
export async function patchCopyVolumeLabel(copyId: number, volumeLabel: string | null): Promise<CopyOperationResponse> {
  return request<CopyOperationResponse>(`/copies/${copyId}`, {
    method: 'PATCH',
    body: { volume_label: volumeLabel },
  })
}

/* ------------------------------ 分册独立书目（方案 B，2026-12-18 增补） ------------------------------ */

/**
 * 新增独立分册书目（扫码重复面板）：同一 ISBN、同套装，继承资料/封面，不继承电子书/查询；
 * 同时在目标层末尾新增一册实体册（volume_label = 分册标签）。
 */
export async function createEditionVolume(
  editionId: number,
  payload: CreateEditionVolumePayload,
): Promise<CreateEditionVolumeResponse> {
  return request<CreateEditionVolumeResponse>(`/editions/${editionId}/volumes`, {
    method: 'POST',
    body: payload,
    timeoutMs: 45000,
  })
}

/**
 * 把现有复本拆为独立分册书目：实体册 id/状态/架位/层内顺序保持不变，源书目至少保留 1 册；
 * source_volume_* 显式传 null 表示清空源书目字段，不传表示保持原值。
 */
export async function splitCopy(copyId: number, payload: SplitCopyPayload): Promise<SplitCopyResponse> {
  return request<SplitCopyResponse>(`/copies/${copyId}/split`, {
    method: 'POST',
    body: payload,
    timeoutMs: 45000,
  })
}

/* ------------------------------ P0 验证 ------------------------------ */

export async function getP0Batches(): Promise<P0BatchListResponse> {
  return request<P0BatchListResponse>('/p0/batches')
}

export async function createP0Batch(name: string): Promise<P0BatchCreateResponse> {
  return request<P0BatchCreateResponse>('/p0/batches', { method: 'POST', body: { name } })
}

export async function getP0Batch(id: number): Promise<P0BatchDetail> {
  return request<P0BatchDetail>(`/p0/batches/${id}`)
}

/** 按 A01 真实入库记录同步验证样本（只补新增书目，不改实体册与顺序）。 */
export async function syncP0ShelfBatch(batchId: number): Promise<P0BatchDetail> {
  return request<P0BatchDetail>(`/p0/batches/${batchId}/sync-shelf`, { method: 'POST' })
}

export async function addP0Sample(batchId: number, payload: P0SampleCreatePayload): Promise<P0SampleCreateResponse> {
  return request<P0SampleCreateResponse>(`/p0/batches/${batchId}/samples`, {
    method: 'POST',
    body: payload,
    timeoutMs: 45000,
  })
}

export async function patchP0Sample(sampleId: number, payload: P0SamplePatchPayload): Promise<P0SamplePatchResponse> {
  return request<P0SamplePatchResponse>(`/p0/samples/${sampleId}`, { method: 'PATCH', body: payload })
}

export async function deleteP0Sample(sampleId: number): Promise<{ ok: boolean }> {
  return request<{ ok: boolean }>(`/p0/samples/${sampleId}`, { method: 'DELETE' })
}

function parseDownloadFilename(header: string | null, fallback: string): string {
  if (!header) return fallback
  const utf8 = /filename\*=UTF-8''([^;]+)/i.exec(header)
  if (utf8 && utf8[1]) {
    try {
      return decodeURIComponent(utf8[1].trim().replace(/^"|"$/g, ''))
    } catch {
      /* 继续尝试普通 filename */
    }
  }
  const plain = /filename="?([^";]+)"?/i.exec(header)
  if (plain && plain[1]) {
    try {
      return decodeURIComponent(plain[1].trim())
    } catch {
      return plain[1].trim()
    }
  }
  return fallback
}

/** 导出 P0 Excel/CSV：以登录 Cookie 下载，失败时解析服务端错误信息。 */
export async function downloadP0Export(
  batchId: number,
  format: 'xlsx' | 'csv',
): Promise<{ blob: Blob; filename: string }> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 120000)
  let response: Response
  try {
    response = await fetch(`${API_BASE}/p0/batches/${batchId}/export.${format}`, {
      method: 'GET',
      headers: { Accept: format === 'xlsx' ? 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' : 'text/csv' },
      credentials: 'same-origin',
      signal: controller.signal,
    })
  } catch (error) {
    window.clearTimeout(timer)
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(0, 'TIMEOUT', '导出超时，请稍后重试')
    }
    throw new ApiError(0, 'NETWORK_ERROR', '网络连接失败，请检查网络后重试')
  }
  window.clearTimeout(timer)

  if (!response.ok) {
    const apiError = await parseErrorResponse(response)
    if (response.status === 401) notifyUnauthorized()
    throw apiError
  }
  const blob = await response.blob()
  const filename = parseDownloadFilename(response.headers.get('content-disposition'), `p0-验证记录-${batchId}.${format}`)
  return { blob, filename }
}

/* ------------------------------ 通用下载 / 上传（V1.0 补齐） ------------------------------ */

function fileDateStamp(): string {
  const now = new Date()
  const pad = (value: number): string => String(value).padStart(2, '0')
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}`
}

/** 以登录 Cookie 下载二进制（导出/模板/备份）；失败时解析服务端错误信息。 */
async function downloadViaApi(
  path: string,
  fallbackFilename: string,
  options: { timeoutMs?: number } = {},
): Promise<{ blob: Blob; filename: string }> {
  const timeoutMs = options.timeoutMs ?? 180000
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeoutMs)
  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method: 'GET',
      headers: { Accept: 'application/octet-stream, */*' },
      credentials: 'same-origin',
      signal: controller.signal,
    })
  } catch (error) {
    window.clearTimeout(timer)
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(0, 'TIMEOUT', '下载超时，请稍后重试')
    }
    throw new ApiError(0, 'NETWORK_ERROR', '网络连接失败，请检查网络后重试')
  }
  window.clearTimeout(timer)
  if (!response.ok) {
    const apiError = await parseErrorResponse(response)
    if (response.status === 401) notifyUnauthorized()
    throw apiError
  }
  const blob = await response.blob()
  const filename = parseDownloadFilename(response.headers.get('content-disposition'), fallbackFilename)
  return { blob, filename }
}

/** multipart 上传（不设置 Content-Type，让浏览器带 boundary）；用于导入预览/提交。 */
async function uploadViaApi<T>(path: string, formData: FormData, timeoutMs = 120000): Promise<T> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeoutMs)
  let response: Response
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { Accept: 'application/json', 'X-Yijiashu-Request': '1' },
      body: formData,
      signal: controller.signal,
    })
  } catch (error) {
    window.clearTimeout(timer)
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(0, 'TIMEOUT', '上传处理超时，请稍后重试')
    }
    throw new ApiError(0, 'NETWORK_ERROR', '网络连接失败，请检查网络后重试')
  }
  window.clearTimeout(timer)
  if (!response.ok) {
    const apiError = await parseErrorResponse(response)
    if (response.status === 401) notifyUnauthorized()
    throw apiError
  }
  return (await response.json()) as T
}

/* ------------------------------ 操作记录（V1.0 补齐） ------------------------------ */

/** 全局操作记录（不含登录等事件）；action 支持类别（scan/move/sell/...）或精确 action。 */
export async function getHistory(params: HistoryQuery = {}): Promise<HistoryListResponse> {
  return request<HistoryListResponse>(
    `/history${queryString({
      limit: params.limit,
      before_id: params.before_id,
      action: params.action && params.action !== 'all' ? params.action : undefined,
    })}`,
  )
}

/** 单本书目操作记录（含该书目、复本、电子书、导入等审计）。 */
export async function getEditionHistory(
  editionId: number,
  params: { limit?: number } = {},
): Promise<HistoryListResponse> {
  return request<HistoryListResponse>(
    `/editions/${editionId}/history${queryString({ limit: params.limit })}`,
  )
}

/* ------------------------------ 导出 / 导入（V1.0 补齐） ------------------------------ */

/** 导出藏书清单：支持与 GET /api/editions 相同的筛选参数；不传 = 全部。 */
export async function exportEditions(
  format: ExportFormat,
  params: ExportParams = {},
): Promise<{ blob: Blob; filename: string }> {
  const query = queryString({
    format,
    q: params.q,
    filter: params.filter && params.filter !== 'all' ? params.filter : undefined,
    status: params.status,
    category_l1: params.category_l1,
    shelf: params.shelf,
    key_flag: params.key_flag,
    has_ebook: params.has_ebook,
  })
  return downloadViaApi(`/export${query}`, `一架书-藏书清单-${fileDateStamp()}.${format}`, { timeoutMs: 180000 })
}

export async function downloadImportTemplate(): Promise<{ blob: Blob; filename: string }> {
  return downloadViaApi('/import/template', '一架书-导入模板.xlsx', { timeoutMs: 60000 })
}

/** 导入预览（只校验不落库）；defaultShelfCode 作为行内未填架位时的默认层位。 */
export async function previewImport(file: File, defaultShelfCode?: string): Promise<ImportPreviewResponse> {
  const body = new FormData()
  body.append('file', file, file.name || 'import.xlsx')
  if (defaultShelfCode) body.append('default_shelf_code', defaultShelfCode)
  return uploadViaApi<ImportPreviewResponse>('/import/preview', body, 120000)
}

/** 确认导入：只处理通过校验的行；错误行不落库，返回结果与错误行供下载。 */
export async function commitImport(file: File, defaultShelfCode?: string): Promise<ImportCommitResponse> {
  const body = new FormData()
  body.append('file', file, file.name || 'import.xlsx')
  if (defaultShelfCode) body.append('default_shelf_code', defaultShelfCode)
  return uploadViaApi<ImportCommitResponse>('/import/commit', body, 300000)
}

/* ------------------------------ 备份与恢复（V1.0 补齐） ------------------------------ */

export async function getBackupStatus(): Promise<BackupStatus> {
  return request<BackupStatus>('/backup/status')
}

/** 立即执行一次手动备份（后端写审计 backup.create）。 */
export async function runBackup(): Promise<BackupRunResponse> {
  return request<BackupRunResponse>('/backup/run', { method: 'POST', timeoutMs: 180000 })
}

/** 下载指定备份 zip（仅白名单文件名；网页端不提供恢复覆盖入口）。 */
export async function downloadBackup(filename: string): Promise<{ blob: Blob; filename: string }> {
  return downloadViaApi(`/backup/download/${encodeURIComponent(filename)}`, filename, { timeoutMs: 300000 })
}

/* ------------------------------ AI 设置 ------------------------------ */

export async function getAiSettings(): Promise<AiSettings> {
  return request<AiSettings>('/settings/ai')
}

export async function patchAiSettings(payload: AiSettingsPatch): Promise<AiSettings> {
  return request<AiSettings>('/settings/ai', { method: 'PATCH', body: payload })
}

export interface NotifyTestResult {
  sent: boolean
  skipped: boolean
  error: string | null
  to: string[]
  from: string
}

/** 发送自动月报失败通知的测试邮件（SMTP 配置来自 .env；不返回密码）。 */
export async function sendNotifyTestEmail(): Promise<NotifyTestResult> {
  return request<NotifyTestResult>('/settings/notify/test', { method: 'POST', timeoutMs: 30000 })
}

/* ------------------------------ V1.1 发现 / 月报 / 想买 ------------------------------ */

export async function getDiscoverOverview(): Promise<DiscoverOverview> {
  return request<DiscoverOverview>('/discover')
}

export async function getResearchReport(reportId: number): Promise<ResearchReportDetail> {
  return request<ResearchReportDetail>(`/discover/reports/${reportId}`)
}

/** 手动生成当月月报（同步；AI 可能耗时数十秒，使用月度预算）。 */
export async function generateResearchReport(confirm: boolean): Promise<ResearchReportDetail> {
  return request<ResearchReportDetail>('/discover/reports', {
    method: 'POST',
    body: { confirm },
    timeoutMs: 300000,
  })
}

export async function feedbackRecommendation(
  recommendationId: number,
  decision: 'want' | 'ignore',
): Promise<{ report: ResearchReportDetail; wishlist_counts: Record<string, number> }> {
  return request<{ report: ResearchReportDetail; wishlist_counts: Record<string, number> }>(
    `/discover/recommendations/${recommendationId}/feedback`,
    { method: 'POST', body: { decision } },
  )
}

export async function getWishlist(): Promise<WishlistListResponse> {
  return request<WishlistListResponse>('/discover/wishlist')
}

export async function createWishlistItem(payload: WishlistCreatePayload): Promise<{ item: WishlistItem; created: boolean }> {
  return request<{ item: WishlistItem; created: boolean }>('/discover/wishlist', { method: 'POST', body: payload })
}

export async function updateWishlistItem(
  itemId: number,
  payload: WishlistUpdatePayload,
): Promise<{ item: WishlistItem }> {
  return request<{ item: WishlistItem }>(`/discover/wishlist/${itemId}`, { method: 'PATCH', body: payload })
}

export async function deleteWishlistItem(itemId: number): Promise<{ deleted: boolean; id: number }> {
  return request<{ deleted: boolean; id: number }>(`/discover/wishlist/${itemId}`, { method: 'DELETE' })
}

/** 已购想买条目转馆藏（幂等；shelf_level_code 为空=暂不入架）。 */
export async function convertWishlistItem(
  itemId: number,
  shelfLevelCode: string | null,
): Promise<WishlistConvertResponse> {
  return request<WishlistConvertResponse>(`/discover/wishlist/${itemId}/convert`, {
    method: 'POST',
    body: { shelf_level_code: shelfLevelCode },
    timeoutMs: 30000,
  })
}

export async function getKeyCandidates(status?: string): Promise<KeyCandidateListResponse> {
  const qs = status ? `?status=${encodeURIComponent(status)}` : ''
  return request<KeyCandidateListResponse>(`/discover/key-candidates${qs}`)
}

export async function decideKeyCandidate(
  candidateId: number,
  decision: 'key' | 'dismiss',
): Promise<{ candidate: DiscoverKeyCandidate; edition: unknown; pending_count: number }> {
  return request<{ candidate: DiscoverKeyCandidate; edition: unknown; pending_count: number }>(
    `/discover/key-candidates/${candidateId}/decide`,
    { method: 'POST', body: { decision } },
  )
}

/* ------------------------------ V1.2 书架拍照整理 ------------------------------ */

export async function getRearrangeStatus(): Promise<RearrangeStatus> {
  return request<RearrangeStatus>('/rearrange/status')
}

export async function previewRearrangeScope(payload: {
  scope_type: 'all' | 'shelves' | 'levels'
  scope?: Record<string, string[]>
}): Promise<RearrangeScopePreview> {
  return request<RearrangeScopePreview>('/rearrange/scope-preview', { method: 'POST', body: payload })
}

export async function getRearrangeTasks(): Promise<RearrangeTaskListResponse> {
  return request<RearrangeTaskListResponse>('/rearrange/tasks')
}

export async function createRearrangeTask(payload: {
  scope_type: 'all' | 'shelves' | 'levels'
  scope?: Record<string, string[]>
}): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>('/rearrange/tasks', { method: 'POST', body: payload, timeoutMs: 60000 })
}

export async function getRearrangeTask(id: number): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${id}`)
}

export async function uploadRearrangePhoto(
  taskId: number,
  levelCode: string,
  file: File,
  crop?: RearrangeCrop | null,
): Promise<RearrangeTaskDetail> {
  const body = new FormData()
  body.append('target_level_code', levelCode)
  if (crop) body.append('crop', JSON.stringify(crop))
  body.append('file', file, file.name || 'level.jpg')
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), 120000)
  let response: Response
  try {
    response = await fetch(`${API_BASE}/rearrange/tasks/${taskId}/photos`, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { Accept: 'application/json', 'X-Yijiashu-Request': '1' },
      body,
      signal: controller.signal,
    })
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') {
      throw new ApiError(0, 'TIMEOUT', '照片上传超时，请稍后重试')
    }
    throw new ApiError(0, 'NETWORK_ERROR', '网络连接失败，请检查网络后重试')
  } finally {
    window.clearTimeout(timer)
  }
  if (!response.ok) {
    const apiError = await parseErrorResponse(response)
    if (response.status === 401) notifyUnauthorized()
    throw apiError
  }
  return (await response.json()) as RearrangeTaskDetail
}

export async function updateRearrangePhoto(
  taskId: number,
  photoId: number,
  payload: { crop?: RearrangeCrop | null; sequence?: number },
): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/photos/${photoId}`, {
    method: 'PATCH',
    body: payload,
    timeoutMs: 60000,
  })
}

export async function deleteRearrangePhoto(taskId: number, photoId: number): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/photos/${photoId}`, { method: 'DELETE' })
}

export async function recognizeRearrangePhoto(taskId: number, photoId: number): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/photos/${photoId}/recognize`, {
    method: 'POST',
    timeoutMs: 240000,
  })
}

/** 按该层已识别照片重新拼接去重（不重新调用 AI；会覆盖本层手工校对）。 */
export async function rebuildRearrangeLevel(taskId: number, levelCode: string): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/levels/${encodeURIComponent(levelCode)}/rebuild`, {
    method: 'POST',
    timeoutMs: 60000,
  })
}

export async function searchRearrangeEditions(
  taskId: number,
  q: string,
  mode: 'task' | 'all' = 'all',
): Promise<RearrangeSearchResponse> {
  const qs = new URLSearchParams({ q, mode, limit: '25' }).toString()
  return request<RearrangeSearchResponse>(`/rearrange/tasks/${taskId}/search?${qs}`)
}

export async function insertRearrangeSlot(
  taskId: number,
  payload: { target_level_code: string; position?: number; edition_id?: number | null; copy_id?: number | null },
): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/slots`, { method: 'POST', body: payload })
}

export async function updateRearrangeSlot(
  taskId: number,
  slotId: number,
  payload: {
    action?: 'delete' | 'nonbook' | 'move'
    direction?: 'up' | 'down'
    edition_id?: number | null
    copy_id?: number | null
    note?: string
    spine_text?: string
  },
): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/slots/${slotId}`, { method: 'PATCH', body: payload })
}

export async function deleteRearrangeSlot(taskId: number, slotId: number): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/slots/${slotId}`, { method: 'DELETE' })
}

export async function reorderRearrangeSlots(
  taskId: number,
  targetLevelCode: string,
  slotIds: number[],
): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/order`, {
    method: 'POST',
    body: { target_level_code: targetLevelCode, slot_ids: slotIds },
  })
}

export async function resolveRearrangeMissing(
  taskId: number,
  copyId: number,
  payload:
    | { action: 'pending_location' | 'sold' | 'clear' }
    | { action: 'assign'; slot_id?: number; target_level_code?: string },
): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/missing/${copyId}/resolve`, {
    method: 'POST',
    body: payload,
  })
}

export async function applyRearrangeTask(
  taskId: number,
  payload: { update_level_photos?: boolean } = {},
): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/apply`, {
    method: 'POST',
    body: payload,
    timeoutMs: 120000,
  })
}

export async function undoRearrangeTask(taskId: number): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/undo`, { method: 'POST', timeoutMs: 60000 })
}

export async function cancelRearrangeTask(taskId: number): Promise<RearrangeTaskDetail> {
  return request<RearrangeTaskDetail>(`/rearrange/tasks/${taskId}/cancel`, { method: 'POST' })
}

/* ------------------------------ 便捷类型导出 ------------------------------ */

export type { AuthUser, P0SampleListItem }
