/**
 * 「一架书」前后端接口类型。
 * 严格对应 app/docs/API-CONTRACT.md；服务端可能返回契约之外的扩展字段，前端一律按可选/冗余处理。
 */
import type { EbookItem } from './types/ebooks'

/* ------------------------------ 通用 ------------------------------ */

export interface ApiErrorPayload {
  code: string
  message: string
  details?: Record<string, unknown>
}

export interface User {
  id: number
  username: string
  display_name: string
  active: boolean
  created_at: string
}

export interface AuthUser {
  id: number
  username: string
  display_name: string
}

export interface Author {
  name: string
  role?: string | null
}

export interface TocItem {
  level: number
  title: string
}

export type InfoStatus = 'querying' | 'complete' | 'needs_review' | 'pending_info' | 'not_found'
export type EbookStatus = 'have' | 'missing' | 'wanted' | 'other_edition' | 'not_needed'
export type CopyStatus = 'on_shelf' | 'sold' | 'uncollected' | 'pending_location'
export type StatusSummary = 'on_shelf' | 'sold' | 'uncollected' | 'pending_location'
export type JobStatus = 'queued' | 'running' | 'succeeded' | 'needs_review' | 'failed' | 'canceled'
export type ScanMode = 'continuous' | 'add' | 'p0'
export type P0SampleStatus = 'pending' | 'ready' | 'failed' | 'verified'
export type SourceType =
  | 'publisher_official'
  | 'library_catalog'
  | 'authoritative_bibliography'
  | 'bookseller'
  | 'other_public'

/* ------------------------------ 元信息 / 登录 ------------------------------ */

export interface DevCredential {
  username: string
  display_name: string
  password: string
}

export interface PublicMeta {
  app_name: string
  version: string
  environment: string
  dev_credentials?: DevCredential[]
}

export interface TaxonomyItem {
  id: number
  name: string
  children?: TaxonomyItem[]
}

export interface SampleTypeMeta {
  key: string
  label: string
  target: number
}

export interface ActiveP0Batch {
  id: number
  name: string
  status: string
  mode?: 'category' | 'shelf' | string
  shelf_level_code?: string | null
  verified_count: number
  total_samples?: number
  target_total: number
}

export interface AiMeta {
  provider: string
  model: string
  lookup_mode: string
  configured: boolean
}

export interface Stats {
  on_shelf_copies: number
  key_editions: number
  ebook_editions: number
  total_editions: number
  total_copies: number
}

export interface StatsOverview extends Stats {
  p0?: ActiveP0Batch | null
}

export interface MetaResponse {
  app_name: string
  version: string
  user: AuthUser
  taxonomy: TaxonomyItem[]
  sample_types: SampleTypeMeta[]
  p0: { active_batch: ActiveP0Batch | null }
  ai: AiMeta
  stats: Stats
}

export interface MembersResponse {
  items: User[]
}

/* ------------------------------ 书架 ------------------------------ */

export interface ShelfLevel {
  id: number
  code: string
  level_no: number
  book_count: number
  photo_url?: string | null
}

export interface Shelf {
  id: number
  code: string
  name: string
  sort_order: number
  levels: ShelfLevel[]
}

export interface ShelvesResponse {
  items: Shelf[]
}

export interface ShelfBook {
  copy_id: number
  shelf_order: number | null
  edition_id: number
  title: string
  authors: Author[]
  edition_statement: string | null
  cover_url: string | null
  info_status: InfoStatus
  /** 实体册分册标签（V1.0 补齐；服务端可能返回） */
  volume_label?: string | null
}

export interface ShelfLevelDetail {
  code: string
  shelf_code: string
  level_no: number
  label: string
  book_count: number
  /** V1.1 层位实拍照片 URL（需登录；无照片为 null） */
  photo_url: string | null
  books: ShelfBook[]
}

/* ------------------------------ 实体册 / 书目 ------------------------------ */

export interface Copy {
  id: number
  edition_id: number
  volume_label: string | null
  status: CopyStatus
  shelf_level_code: string | null
  shelf_order: number | null
  location_label: string | null
  last_location_code: string | null
  sold_at: string | null
  sold_note: string | null
  acquired_at: string
  created_at: string
  /** 在架副本：整层内位置/总数（供详情页上移/下移按整层判断） */
  layer_position?: number | null
  layer_count?: number | null
}

export interface EditionSource {
  field: string
  url: string
  source_type: SourceType | string
  retrieved_at: string | null
  quote: string | null
}

export interface SearchEvidence {
  url: string
  title?: string | null
  source_type?: string | null
  supports?: string[]
}

export interface Conflict {
  field: string
  values: string[]
  sources?: string[]
}

export interface EditionDetail {
  id: number
  /** 无 ISBN 图书为 null（手动录入，不伪造 ISBN） */
  isbn13: string | null
  isbn10: string | null
  raw_isbn: string | null
  title: string
  subtitle: string | null
  original_title: string | null
  edition_statement: string | null
  authors: Author[]
  publisher: string | null
  publish_date: string | null
  binding: string | null
  /** 契约示例为数字，实际服务端可能返回字符串（如 "204"）；前端统一按字符串展示与编辑。 */
  pages: number | string | null
  price: string | null
  language: string | null
  /** 套装（BookSet）id / 名称（方案 B 增补） */
  set_id?: number | null
  set_name: string | null
  volume_label: string | null
  volume_index: number | null
  volume_total: number | null
  category_l1: string | null
  category_l2: string | null
  tags: string[]
  info_status: InfoStatus
  ebook_status: EbookStatus
  key_flag: boolean
  key_source: string | null
  cover_url: string | null
  cover_source_url: string | null
  description: string | null
  author_bio: string | null
  ai_summary: string | null
  toc: TocItem[]
  missing_fields: string[]
  conflicts: Conflict[]
  sources: EditionSource[]
  search_evidence: SearchEvidence[]
  candidates: unknown[]
  last_fetched_at: string | null
  created_at: string
  updated_at: string
  version: number
  copies: Copy[]
  copy_count: number
  status_summary: StatusSummary
  on_shelf_count: number
  sold_count: number
  uncollected_count: number
  active_job: JobSummary | null
  last_job: JobSummary | null
  manual_fields: string[]
  p0_sample_ids: number[]
  /** 是否可彻底删除（P0 冻结样本/资料查询中时不可删除；V1.0 增补） */
  can_delete?: boolean
  delete_block_reason?: string | null
  /** 关联电子书文件（V1.0 补齐；按 id 升序；无文件时为空数组） */
  ebooks?: EbookItem[]
  /** ---- 分册独立书目（方案 B，2026-12-18 增补） ---- */
  /** 套装总册数（来自 BookSet.total_volumes / 分册填写） */
  set_total_volumes?: number | null
  /** 同套分册（含当前书目；按 volume_index 空值在后、再按 id 排序；无套装时为 []） */
  set_volumes?: SetVolumeItem[]
  /** 是否允许新增分册（P0 冻结 / 查询中时 false） */
  can_volume_create?: boolean
  volume_create_block_reason?: string | null
  /** 是否允许把现有复本拆为分册（copy_count < 2 或 P0 冻结 / 查询中时 false） */
  can_split?: boolean
  split_block_reason?: string | null
}

/** 同套分册条目（EditionDetail.set_volumes 元素） */
export interface SetVolumeItem {
  id: number
  title: string
  volume_label: string | null
  volume_index: number | null
  volume_total: number | null
  status_summary: StatusSummary
  copy_count: number
  cover_url: string | null
  info_status: InfoStatus | string
  ebook_status: EbookStatus | string
  is_current: boolean
}

/** 新增独立分册（扫码重复面板 → POST /api/editions/{id}/volumes） */
export interface CreateEditionVolumePayload {
  volume_label: string
  volume_index?: number | null
  volume_total?: number | null
  shelf_level_code: string
}

export interface CreateEditionVolumeResponse {
  edition: EditionDetail
  copy: Copy
  source_edition: EditionDetail
  message?: string
}

/** 把现有复本拆为独立分册（POST /api/copies/{id}/split） */
export interface SplitCopyPayload {
  volume_label: string
  volume_index?: number | null
  volume_total?: number | null
  /** 传 null 表示清空源书目该字段；不传表示保持源书目原值 */
  source_volume_label?: string | null
  source_volume_index?: number | null
  source_volume_total?: number | null
}

export interface SplitCopyResponse {
  edition: EditionDetail
  source_edition: EditionDetail
  copy: Copy
  message?: string
}

export interface DeleteEditionResponse {
  ok: boolean
  deleted: {
    edition_id: number
    title: string
    isbn13: string | null
    copies: number
    on_shelf: number
    sold: number
    uncollected: number
    ebooks: number
    cover_removed: boolean
    lookup_results: number
    jobs: number
    levels_reordered: string[]
    sets_deleted: boolean
  }
  files: { removed: string[]; failed: string[] }
  message: string
}

export interface BookListItem {
  id: number
  isbn13: string | null
  title: string
  subtitle: string | null
  edition_statement: string | null
  authors: Author[]
  publisher: string | null
  publish_date: string | null
  category_l1: string | null
  category_l2: string | null
  tags: string[]
  info_status: InfoStatus
  ebook_status: EbookStatus
  key_flag: boolean
  cover_url: string | null
  location: string | null
  location_label: string | null
  status_summary: StatusSummary
  copy_count: number
  on_shelf_count: number
  sold_count: number
  uncollected_count: number
  /** 已卖出：最近一次售出的原位置与售出时间（V1.0 补齐，服务端 BookListItem 扩展） */
  last_location_code?: string | null
  sold_at?: string | null
  sold_note?: string | null
  info_status_label?: string | null
  /** 分册独立书目（方案 B）：套装名与分册标签/序号/总数（书库卡片可选展示） */
  set_name?: string | null
  volume_label?: string | null
  volume_index?: number | null
  volume_total?: number | null
  updated_at: string
}

export interface EditionListResponse {
  items: BookListItem[]
  total: number
  page: number
  page_size: number
}

export type EditionFilter = 'all' | 'on_shelf' | 'sold' | 'uncollected' | 'key' | 'ebook'

export interface EditionListParams {
  q?: string
  filter?: EditionFilter
  status?: string
  category_l1?: string
  shelf?: string
  key_flag?: string
  has_ebook?: string
  page?: number
  page_size?: number
}

export interface EditionPatchPayload {
  version: number
  title?: string | null
  subtitle?: string | null
  original_title?: string | null
  edition_statement?: string | null
  authors?: Author[]
  publisher?: string | null
  publish_date?: string | null
  binding?: string | null
  pages?: string | null
  price?: string | null
  language?: string | null
  set_name?: string | null
  volume_label?: string | null
  volume_index?: number | null
  volume_total?: number | null
  description?: string | null
  author_bio?: string | null
  toc?: TocItem[]
  category_l1?: string | null
  category_l2?: string | null
  tags?: string[]
}

/** 无 ISBN 图书手动入库（不联网查询、不伪造 ISBN） */
export interface ManualEditionCreatePayload {
  title: string
  subtitle?: string | null
  original_title?: string | null
  edition_statement?: string | null
  authors?: Author[]
  publisher?: string | null
  publish_date?: string | null
  binding?: string | null
  pages?: string | null
  price?: string | null
  language?: string | null
  description?: string | null
  author_bio?: string | null
  toc?: TocItem[]
  category_l1?: string | null
  category_l2?: string | null
  tags?: string[]
  /** null/空 = 暂不入架，保存为“未收藏”书目（不创建实体册） */
  shelf_level_code?: string | null
  client_uuid?: string
}

export interface ManualEditionCreateResponse {
  edition: EditionDetail
  copy: Copy | null
  duplicate: boolean
}

/* ------------------------------ 任务 ------------------------------ */

export interface JobSummary {
  id: number
  type: string
  status: JobStatus
  target_type: string
  target_id: number
  attempts: number
  max_attempts: number
  error: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  result: unknown
}

/* ------------------------------ 扫码 ------------------------------ */

export interface ScanCheckResult {
  valid: boolean
  isbn13: string | null
  isbn10: string | null
  raw_isbn: string | null
  error: { code: string; message: string } | null
  exists: boolean
  message: string
  on_shelf_count: number
  sold_count: number
  uncollected_count: number
  editions: EditionDetail[]
  other_versions: EditionDetail[]
}

export interface ScanSession {
  id: number
  mode: ScanMode
  target_level_code: string | null
  p0_batch_id: number | null
  device_id: string
  created_by: number
  started_at: string
  finished_at: string | null
  scanned_count: number
}

export interface ScanEntry {
  id: number
  client_uuid: string
  raw_barcode: string
  isbn13: string | null
  result: 'created' | 'duplicate'
  edition_id: number | null
  copy_id: number | null
  p0_sample_id: number | null
  scanned_at: string
  error: string | null
}

export interface ScanEntryPayload {
  session_id: number
  client_uuid: string
  raw_barcode: string
  p0_sample_type?: string | null
}

export interface ScanEntryResponse {
  entry: ScanEntry
  action: 'created' | 'duplicate'
  duplicate: boolean
  isbn: { isbn13: string | null; isbn10: string | null; raw_isbn: string | null }
  edition: EditionDetail | null
  copy: Copy | null
  job: JobSummary | null
  p0_sample: P0SampleListItem | null
  budget_paused: boolean
  /** V1.1 杂志支持：977 期刊条码（入库但不自动发起 AI 查询） */
  serial_barcode?: boolean
  lookup_skipped?: boolean
}

export interface AddCopyPayload {
  client_uuid: string
  shelf_level_code: string
  volume_label?: string | null
  scan_session_id?: number | null
}

export interface AddCopyResponse {
  copy: Copy
  edition: EditionDetail
}

export interface FinishScanResponse {
  session: {
    id: number
    finished_at: string | null
    scanned_count: number
  }
  summary: {
    scanned_count: number
    created_count: number
    duplicate_count: number
    p0_sample_count: number
  }
}

export interface UndoScanResponse {
  ok: boolean
  undone_entry_id: number
  message: string
}

/* ------------------------------ P0 ------------------------------ */

export interface P0TypeProgress {
  key: string
  label: string
  target: number
  scanned: number
  verified: number
  description?: string
}

export interface P0Counts {
  total_scanned: number
  pending_lookup: number
  ready: number
  failed: number
  verified: number
  remaining_to_target: number
}

export interface P0StatusDistribution {
  complete: number
  needs_review: number
  pending_info: number
  not_found: number
  querying: number
  failed: number
}

export interface P0Metrics {
  total_samples: number
  target_total?: number
  mode?: 'category' | 'shelf' | string
  scanned_count: number
  lookup_done_count: number
  verified_count: number
  correct_version_count: number
  correct_version_rate: number | null
  wrong_version_count: number
  wrong_auto_accepted_count: number
  intervention_count: number
  intervention_rate: number | null
  avg_cost_cny: number | null
  total_cost_cny: number
  avg_duration_ms: number | null
  auto_complete_rate: number | null
  evidence_rate: number | null
  core_source_rate: number | null
  cover_rate: number | null
  toc_rate: number | null
  status_distribution: P0StatusDistribution
  categories_complete: boolean
}

export interface P0Criterion {
  key: string
  label: string
  target: string
  actual: number | string | null
  met: boolean
}

export interface P0Conclusion {
  eligible: boolean
  status: 'in_progress' | 'pass' | 'fail'
  title: string
  summary: string
  criteria: P0Criterion[]
  isbn_api: 'undecided' | 'not_needed' | 'optimize_first' | string
  recommendation: string
}

export interface P0SampleListItem {
  id: number
  batch_id: number
  sample_type: string
  sample_type_label: string
  isbn13: string
  raw_barcode: string
  edition_id: number | null
  job_id: number | null
  status: P0SampleStatus
  info_status: InfoStatus | null
  ai_title: string | null
  ai_edition_statement: string | null
  ai_authors: Author[]
  ai_publisher: string | null
  ai_publish_date: string | null
  cover_url: string | null
  source_count: number
  evidence_ok: boolean
  core_sources_ok: boolean
  auto_filled: boolean
  auto_completed: boolean
  intervention_required: boolean
  intervention_override: boolean | null
  correct_version: boolean | null
  verified_at: string | null
  verified_by_name: string | null
  expected_title: string | null
  expected_author: string | null
  expected_publisher: string | null
  expected_edition: string | null
  expected_publish_date: string | null
  verification_note: string | null
  cost_estimate: number | null
  duration_ms: number | null
  cover_obtained: boolean
  toc_obtained: boolean
  created_at: string
  error: string | null
  /** 契约 7.4 允许人工核对 sources_ok；列表项字段以服务端实际返回为准。 */
  sources_ok?: boolean | null
}

export interface P0BatchSummary {
  id: number
  name: string
  status: string
  note?: string | null
  mode?: 'category' | 'shelf' | string
  shelf_level_code?: string | null
  created_at: string
  completed_at: string | null
}

export interface P0BatchListItem {
  id: number
  name: string
  status: string
  mode?: 'category' | 'shelf' | string
  shelf_level_code?: string | null
  target_total?: number
  created_at: string
  completed_at: string | null
  total_samples: number
  verified_count: number
}

export interface P0BatchDetail {
  batch: P0BatchSummary
  mode?: 'category' | 'shelf' | string
  shelf_level_code?: string | null
  target_total?: number
  shelf_copies_count?: number | null
  types: P0TypeProgress[]
  counts: P0Counts
  metrics: P0Metrics
  conclusion: P0Conclusion
  samples: P0SampleListItem[]
  sync?: {
    created: boolean
    level_code: string
    copies: number
    unique_editions: number
    new_samples: number
  }
}

export interface P0BatchListResponse {
  items: P0BatchListItem[]
}

export interface P0BatchCreateResponse {
  batch: P0BatchSummary
}

export interface P0SampleCreatePayload {
  isbn: string
  sample_type: string
  raw_barcode?: string
}

export interface P0SampleCreateResponse {
  sample: P0SampleListItem
  edition: EditionDetail
  job: JobSummary | null
  duplicate: boolean
  budget_paused: boolean
}

export interface P0SamplePatchPayload {
  correct_version?: boolean | null
  intervention_required?: boolean | null
  verification_note?: string | null
  expected_title?: string | null
  expected_author?: string | null
  expected_publisher?: string | null
  expected_edition?: string | null
  expected_publish_date?: string | null
  cover_obtained?: boolean
  toc_obtained?: boolean
  sources_ok?: boolean
}

export interface P0SamplePatchResponse {
  sample: P0SampleListItem
}

/* ------------------------------ AI 设置 ------------------------------ */

export interface AiPricingTier {
  input_cache_miss_per_m: number
  input_cache_hit_per_m: number
  output_per_m: number
  search_per_request: number
}

export interface AiPricing {
  note: string
  peak: AiPricingTier
  off_peak: AiPricingTier
}

export interface AiUsage {
  id: number
  purpose: string
  model: string
  input_tokens: number
  output_tokens: number
  cached_tokens: number
  search_requests: number
  cost_estimate: number
  job_id: number | null
  created_at: string
}

export interface AiLookupMode {
  value: string
  label: string
}

export interface AiSettings {
  provider: string
  base_url: string
  model: string
  lookup_mode: string
  lookup_modes: AiLookupMode[]
  api_key_configured: boolean
  api_key_masked: string | null
  /** 当前独立 Key 来源：settings（界面配置）/ env（专用环境变量）/ none */
  api_key_source: string
  api_key_source_label: string
  api_key_env_name: string
  api_key_shared_env_ignored: boolean
  total_spent_cny: number
  total_calls: number
  monthly_budget_cny: number
  first_build_budget_cny: number
  monthly_spent_cny: number
  first_build_spent_cny: number
  monthly_calls: number
  first_build_calls: number
  budget_paused: { monthly: boolean; first_build: boolean }
  peak_pricing: boolean
  pricing: AiPricing
  recent_usage: AiUsage[]
  /** V1.1 月度调研自动生成设置（北京时间） */
  research_enabled: boolean
  research_day: number
  research_hour: number
  research_focuses: string[]
  /** 自动月报失败重试：含首次共 max_attempts 次；连续失败达到上限后发邮件通知 */
  research_max_attempts: number
  research_retry_delay_minutes: number
  /** 邮件通知状态（SMTP 配置来自 .env；只返回状态与收件人，不返回密码） */
  notify_email_enabled: boolean
  notify_email_configured: boolean
  notify_email_to: string[]
  notify_email_from: string
  smtp_host: string
  smtp_port: number
}

export interface AiSettingsPatch {
  monthly_budget_cny?: number
  first_build_budget_cny?: number
  lookup_mode?: string
  /** 独立 DeepSeek API Key：非空=保存；空字符串=清除；省略=不修改 */
  api_key?: string
  research_enabled?: boolean
  research_day?: number
  research_hour?: number
  research_focuses?: string[]
  research_max_attempts?: number
  research_retry_delay_minutes?: number
}

/* ------------------------------ 书架 / 层管理（V1.0 补齐） ------------------------------ */

export interface ShelfCreatePayload {
  code: string
  name?: string
  levels?: number
}

export interface ShelfResponse {
  shelf: Shelf
}

export interface ShelfDeleteResponse {
  ok: boolean
  deleted_levels: string[]
}

/* ------------------------------ 实体册操作（V1.0 补齐） ------------------------------ */

/** 实体册操作的最小目标信息（Copy 与层书单条目均可适配）。 */
export interface CopyOperationTarget {
  id: number
  edition_id?: number
  volume_label?: string | null
  status: CopyStatus
  shelf_level_code?: string | null
  shelf_order?: number | null
  location_label?: string | null
  last_location_code?: string | null
  sold_at?: string | null
  sold_note?: string | null
}

export type CopyOperationMode = 'move' | 'sell' | 'reshelve' | 'volume'

export interface CopyOperationResponse {
  copy: Copy
  edition?: EditionDetail
}

export interface CopyReorderResponse {
  copy: Copy
  level?: {
    code: string
    level_no?: number
    label?: string
    book_count?: number
    books?: ShelfBook[]
  }
}

/* ------------------------------ 操作记录（V1.0 补齐） ------------------------------ */

export interface HistoryItem {
  id: number
  action: string
  action_label?: string | null
  actor_id?: number | null
  actor_name?: string | null
  created_at: string
  entity_type?: string | null
  entity_id?: number | null
  summary?: string | null
  details?: { before?: unknown; after?: unknown } | Record<string, unknown> | null
  edition_id?: number | null
  edition_title?: string | null
}

export interface HistoryListResponse {
  items: HistoryItem[]
  /** 全局历史可能不返回 total（按游标分页）；书目历史返回 total。 */
  total?: number
}

export interface HistoryQuery {
  limit?: number
  before_id?: number
  /** 类别（scan/move/sell/reshelve/reorder/edit/ebook/import/shelf/backup/other）或精确 action；不传=全部 */
  action?: string
}

/* ------------------------------ 导入 / 导出（V1.0 补齐） ------------------------------ */

export type ExportFormat = 'xlsx' | 'csv'

export type ExportParams = Omit<EditionListParams, 'page' | 'page_size'>

export interface ImportPreviewRow {
  row_number: number
  isbn?: string | null
  isbn13?: string | null
  isbn10?: string | null
  title?: string | null
  authors?: Author[] | string | string[] | null
  authors_text?: string | null
  publisher?: string | null
  publish_date?: string | null
  edition_statement?: string | null
  category?: string | null
  tags?: string[] | null
  shelf_level_code?: string | null
  shelf_order?: number | null
  volume_label?: string | null
  copies?: number | null
  note?: string | null
  errors?: string[] | null
}

export interface ImportErrorRow {
  row_number?: number | null
  isbn?: string | null
  title?: string | null
  shelf_level_code?: string | null
  message?: string | null
  messages?: string[] | null
  errors?: string[] | null
  raw?: Record<string, unknown> | null
}

export interface ImportPreviewResponse {
  filename?: string
  format?: string
  default_shelf_code?: string | null
  total_rows: number
  valid_rows: number
  error_count: number
  columns?: string[]
  rows?: ImportPreviewRow[]
  errors?: ImportErrorRow[]
  summary?: Record<string, unknown>
}

export interface ImportCommitSummary {
  total_rows?: number
  success_rows?: number
  error_count?: number
  created_editions?: number
  added_copies?: number
  manual_editions?: number
  lookup_jobs_queued?: number
  existing_edition_rows?: number
  budget_paused_rows?: number
  budget_paused?: boolean
  [key: string]: unknown
}

export interface ImportCommitResultRow {
  row_number?: number | null
  isbn?: string | null
  isbn13?: string | null
  title?: string | null
  /** created=新建书目 | appended_copies=追加复本 | manual_created=无 ISBN 手动书目 */
  action?: string | null
  edition_id?: number | null
  copy_ids?: number[] | null
  copies?: number | null
  shelf_level_code?: string | null
  shelf_order_start?: number | null
  lookup_job_id?: number | null
  budget_paused?: boolean | null
  note?: string | null
  message?: string | null
  [key: string]: unknown
}

export interface ImportCommitResponse {
  summary: ImportCommitSummary
  results?: ImportCommitResultRow[]
  errors?: ImportErrorRow[]
}

/* ------------------------------ 备份与恢复（V1.0 补齐） ------------------------------ */

export interface BackupFileStat {
  count?: number
  size_bytes?: number
}

export interface BackupContents {
  database?: string | null
  db_sha256?: string | null
  counts?: Record<string, number>
  covers?: number | boolean | string | BackupFileStat | null
  ebooks?: number | boolean | string | BackupFileStat | null
  includes?: string[]
  [key: string]: unknown
}

export interface BackupRecord {
  filename: string
  created_at?: string | null
  created_at_local?: string | null
  size_bytes?: number | null
  kind?: 'auto' | 'manual' | string | null
  actor_id?: number | null
  actor_name?: string | null
  reason?: string | null
  app_version?: string | null
  files_count?: number | null
  download_url?: string | null
  exists?: boolean | null
  removed?: string[] | null
  contents?: BackupContents | null
  message?: string | null
  [key: string]: unknown
}

export interface RestoreDrillRecord {
  at?: string | null
  at_local?: string | null
  performed_at?: string | null
  created_at?: string | null
  filename?: string | null
  backup_filename?: string | null
  ok?: boolean | null
  success?: boolean | null
  target_dir?: string | null
  integrity_check?: string | boolean | null
  counts_match?: boolean | null
  covers?: { expected?: number | null; actual?: number | null; match?: boolean | null } | null
  ebooks?: { expected?: number | null; actual?: number | null; match?: boolean | null } | null
  db_sha256_match?: boolean | null
  files_verified?: number | null
  error?: string | null
  message?: string | null
  note?: string | null
  [key: string]: unknown
}

export interface BackupSchedule {
  hour: number
  keep_days: number
  timezone: string
  enabled?: boolean
  label?: string
  next_run_at?: string | null
}

export interface BackupStatus {
  enabled: boolean
  schedule: BackupSchedule
  backup_dir: string
  backup_dir_exists?: boolean
  last_backup?: BackupRecord | null
  last_restore_drill?: RestoreDrillRecord | null
  recent?: BackupRecord[]
  contents?: BackupContents | null
  server_time?: string | null
}

export interface BackupRunResponse {
  backup: BackupRecord
  message?: string
}

/* ------------------------------ 前端辅助模型 ------------------------------ */

export interface CoverBook {
  title?: string | null
  subtitle?: string | null
  authors?: Author[]
  edition_statement?: string | null
  cover_url?: string | null
  isbn13?: string | null
  category_l1?: string | null
}

/* ------------------------------ V1.1 发现 / 月度调研 / 想买清单 ------------------------------ */

export interface AiResearchSettings {
  research_enabled: boolean
  research_day: number
  research_hour: number
  research_focuses: string[]
}

export interface ResearchReportSummary {
  id: number
  period: string
  trigger: 'manual' | 'auto' | string
  trigger_label: string
  is_official: boolean
  status: 'running' | 'succeeded' | 'empty' | 'failed' | string
  status_label: string
  summary: string | null
  model: string | null
  prompt_version: string | null
  cost_estimate: number
  error: string | null
  counts: {
    items?: number
    by_type?: Record<string, number>
    key_candidates?: number
    key_candidate_pool?: number
    dropped?: Record<string, number>
    window_start?: string
    window_end?: string
  }
  attempt_count: number
  max_attempts: number
  next_retry_at: string | null
  failure_notified_at: string | null
  notify_error: string | null
  created_by: number | null
  created_by_name: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
  window_start: string | null
  window_end: string | null
}

export interface DiscoverEditionBrief {
  id: number
  isbn13: string | null
  title: string
  authors: string[]
  author_text: string
  edition_statement: string | null
  cover_url: string | null
  key_flag: boolean
}

export interface DiscoverRecommendation {
  id: number
  report_id: number
  type: string
  type_label: string
  title: string
  authors: string[]
  publisher: string | null
  publish_date: string | null
  edition: string | null
  isbn13: string | null
  source_urls: string[]
  source_hosts: string[]
  reason: string
  priority: number
  related_editions: DiscoverEditionBrief[]
  status: 'active' | 'wanted' | 'ignored' | string
  feedback: 'want' | 'ignore' | null
  wishlist_item_id: number | null
  wishlist_status: string | null
  created_at: string
}

export interface DiscoverKeyCandidate {
  id: number
  report_id: number
  edition_id: number
  reason: string
  source_urls: string[]
  status: 'pending' | 'keyed' | 'dismissed' | string
  status_label: string
  decided_by: number | null
  decided_at: string | null
  created_at: string
  edition: BookListItem | null
}

export interface ResearchReportDetail {
  report: ResearchReportSummary
  recommendations: DiscoverRecommendation[]
  key_candidates: DiscoverKeyCandidate[]
}

export interface DiscoverMonthly {
  monthly_budget_cny: number
  monthly_spent_cny: number
  monthly_calls: number
  budget_paused: boolean
  research_enabled: boolean
  research_day: number
  research_hour: number
  research_focuses: string[]
}

export interface DiscoverOverview {
  reports: ResearchReportSummary[]
  report: ResearchReportDetail | null
  monthly: DiscoverMonthly
  wishlist_counts: Record<string, number>
  pending_key_candidates: number
}

export interface WishlistItem {
  id: number
  source: 'monthly' | 'manual' | string
  source_label: string
  recommendation_id: number | null
  title: string
  authors: string[]
  publisher: string | null
  isbn13: string | null
  source_url: string | null
  note: string | null
  status: 'wanted' | 'purchased' | string
  status_label: string
  purchased_at: string | null
  purchased_by: number | null
  purchased_by_name: string | null
  /** V1.1 已购转馆藏：转换后关联的书目；为空表示尚未转换 */
  converted_edition_id: number | null
  converted_at: string | null
  converted_by: number | null
  converted_by_name: string | null
  created_by: number | null
  created_by_name: string | null
  created_at: string
  updated_at: string
}

export interface WishlistConvertResponse {
  item: WishlistItem
  edition: DiscoverEditionBrief
  created: boolean
  linked_existing: boolean
  duplicate: boolean
  copy: {
    id: number
    shelf_level_code: string | null
    shelf_order: number | null
    status: string
  } | null
}

export interface WishlistListResponse {
  items: WishlistItem[]
  counts: Record<string, number>
}

export interface WishlistCreatePayload {
  title: string
  authors?: string[]
  publisher?: string
  isbn13?: string
  source_url?: string
  note?: string
}

export interface WishlistUpdatePayload {
  status?: 'wanted' | 'purchased'
  note?: string | null
}

export interface KeyCandidateListResponse {
  items: DiscoverKeyCandidate[]
  counts: Record<string, number>
  pending_count: number
}

/* ------------------------------ V1.2 书架拍照整理 ------------------------------ */

export interface RearrangeLevelMeta {
  code: string
  shelf_code: string
  shelf_name: string
  level_no: number
  photo_url?: string | null
}

export interface RearrangeScopePreview {
  scope_type: 'all' | 'shelves' | 'levels'
  scope: Record<string, string[]>
  scope_label: string
  levels: RearrangeLevelMeta[]
  level_count: number
  expected_count: number
  edition_count: number
  nonempty_levels: string[]
  estimated_photos: number
}

export interface RearrangeStatus {
  enabled: boolean
  active_task: {
    id: number
    status: string
    scope_label: string
    expected_count: number
    created_by_name: string
    created_at: string
  } | null
}

export interface RearrangePhoto {
  id: number
  target_level_code: string
  sequence: number
  status: 'pending' | 'recognized' | 'failed' | string
  error: string | null
  width: number | null
  height: number | null
  cropped: boolean
  crop: RearrangeCrop | null
  image_url: string
  original_url: string
  books_count: number
  notes: string
}

export interface RearrangeSlotBook {
  id: number
  title: string
  author_text: string
  isbn13: string | null
  volume_label: string | null
}

export interface RearrangeSlotCopy {
  id: number
  volume_label: string | null
  status: string
  shelf_level_code: string | null
  shelf_order: number | null
  last_location_code: string | null
  location_label: string | null
}

export interface RearrangeSlot {
  id: number
  target_level_code: string
  position: number
  photo_id: number | null
  bbox: number[] | null
  spine_text: string
  confidence: string | null
  is_thin: boolean
  unknown_reason: string
  source: 'ai' | 'manual' | string
  note: string
  suggested_edition_id: number | null
  edition_id: number | null
  copy_id: number | null
  edition: RearrangeSlotBook | null
  copy: RearrangeSlotCopy | null
  current_location: string | null
  target_location: string
  issue: 'unresolved' | 'copy_shortage' | null
}

export interface RearrangeMissingItem {
  copy_id: number
  edition_id: number
  title: string | null
  authors: Array<{ name?: string; role?: string } | string>
  author_text: string
  isbn13: string | null
  volume_label: string | null
  old_level: string | null
  old_order: number | null
  resolution: 'pending_location' | 'sold' | null
  unresolved: boolean
}

export interface RearrangeBlocker {
  type: string
  message: string
  slot_id?: number
  copy_id?: number
  level_code?: string
  position?: number
}

export interface RearrangeLevel extends RearrangeLevelMeta {
  old_count: number
  photos: RearrangePhoto[]
  slots: RearrangeSlot[]
  slot_count: number
  unresolved_count: number
  has_photo: boolean
  has_recognized_photo: boolean
  is_target: boolean
}

export interface RearrangeUsage {
  prompt_tokens?: number
  completion_tokens?: number
  total_tokens?: number
  cost_cny?: number
  calls?: number
}

export interface RearrangeApplySummary {
  expected_count?: number
  target_levels?: string[]
  slot_count?: number
  moved_copies?: number
  cross_level_count?: number
  cross_shelf_count?: number
  pending_location_count?: number
  sold_count?: number
  update_level_photos?: boolean
  usage?: RearrangeUsage
}

export interface RearrangeTaskDetail {
  id: number
  status: 'draft' | 'reviewing' | 'ready' | 'applied' | 'canceled' | 'undone' | string
  scope_type: 'all' | 'shelves' | 'levels'
  scope: Record<string, string[]>
  scope_label: string
  expected_count: number
  expected_editions: number
  created_by_name: string
  created_at: string
  updated_at: string
  applied_by_name: string | null
  applied_at: string | null
  undone_at: string | null
  canceled_at: string | null
  can_apply: boolean
  can_edit: boolean
  is_active: boolean
  blockers: RearrangeBlocker[]
  blocker_count: number
  missing: RearrangeMissingItem[]
  missing_count: number
  unresolved_missing_count: number
  photos: RearrangePhoto[]
  slots: RearrangeSlot[]
  levels: RearrangeLevel[]
  slot_count: number
  photo_count: number
  unresolved_slot_count: number
  usage: RearrangeUsage
  cost_soft_cap_cny: number
  over_cost_soft_cap: boolean
  summary: RearrangeApplySummary
}

export interface RearrangeTaskListItem {
  id: number
  status: string
  scope_type: string
  scope_label: string
  expected_count: number
  created_by_name: string
  created_at: string
  applied_at: string | null
  undone_at: string | null
  summary: RearrangeApplySummary
}

export interface RearrangeTaskListResponse {
  items: RearrangeTaskListItem[]
  active_task_id: number | null
  enabled: boolean
}

export interface RearrangeSearchCopy {
  id: number
  volume_label: string | null
  shelf_level_code: string | null
  location_label: string | null
  status: string
}

export interface RearrangeSearchItem {
  id: number
  title: string
  author_text: string
  isbn13: string | null
  volume_label: string | null
  publisher: string | null
  in_task: boolean
  copies: RearrangeSearchCopy[]
}

export interface RearrangeSearchResponse {
  items: RearrangeSearchItem[]
  mode: string
  query?: string
}

export interface RearrangeCrop {
  x1: number
  y1: number
  x2: number
  y2: number
}
