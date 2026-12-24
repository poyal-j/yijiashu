/** 文案与枚举字典。字段/状态口径严格对齐 API-CONTRACT.md。 */

export const INFO_STATUS_LABEL: Record<string, string> = {
  querying: '查询中',
  complete: '已完善',
  needs_review: '待核对',
  pending_info: '待补充',
  not_found: '未匹配',
}

export type PillTone = 'green' | 'muted' | 'warn' | 'danger' | 'ink'

export const INFO_STATUS_TONE: Record<string, PillTone> = {
  querying: 'muted',
  complete: 'green',
  needs_review: 'warn',
  pending_info: 'warn',
  not_found: 'muted',
}

export const COPY_STATUS_LABEL: Record<string, string> = {
  on_shelf: '在书架',
  sold: '已卖出',
  uncollected: '未收藏',
  pending_location: '暂不上架（待定位）',
}

export const COPY_STATUS_TONE: Record<string, PillTone> = {
  on_shelf: 'green',
  sold: 'muted',
  uncollected: 'muted',
  pending_location: 'warn',
}

export const SAMPLE_STATUS_TONE: Record<string, PillTone> = {
  pending: 'muted',
  ready: 'warn',
  failed: 'danger',
  verified: 'green',
}

export const EBOOK_STATUS_LABEL: Record<string, string> = {
  have: '已有电子版',
  missing: '暂无电子版',
  wanted: '待补充电子版',
  other_edition: '仅有其他版本电子版',
  not_needed: '无需补充',
}

export const SOURCE_TYPE_LABEL: Record<string, string> = {
  publisher_official: '出版社官网',
  library_catalog: '图书馆书目',
  authoritative_bibliography: '权威书目',
  bookseller: '正规销售平台',
  other_public: '其他公开资料',
}

export const FIELD_LABEL: Record<string, string> = {
  title: '书名',
  subtitle: '副标题',
  original_title: '原书名',
  edition_statement: '版次',
  authors: '作者',
  publisher: '出版社',
  publish_date: '出版日期',
  binding: '装帧',
  pages: '页数',
  price: '定价',
  language: '语言',
  set_name: '丛书 / 套装',
  volume_label: '分册',
  volume_index: '分册序号',
  volume_total: '分册总数',
  category_l1: '一级分类',
  category_l2: '二级分类',
  tags: '标签',
  description: '内容简介',
  author_bio: '作者简介',
  toc: '目录',
  isbn13: 'ISBN',
  isbn10: 'ISBN-10',
  raw_isbn: '原始条码',
  cover_url: '封面',
  cover_source_url: '封面来源',
  ai_summary: 'AI 摘要',
  key_flag: '重点标记',
  ebook_status: '电子版',
  language_code: '语言',
  publish_place: '出版地',
}

export const JOB_STATUS_LABEL: Record<string, string> = {
  queued: '排队中',
  running: '查询中',
  succeeded: '已完成',
  needs_review: '待核对',
  failed: '查询失败',
  canceled: '已取消',
}

export const SAMPLE_STATUS_LABEL: Record<string, string> = {
  pending: '查询中',
  ready: '待核对',
  failed: '查询失败',
  verified: '已核对',
}

/** 7 类样本的展示文案兜底；目标数量与顺序以服务端 types 为准。 */
export const SAMPLE_TYPE_FALLBACK_LABEL: Record<string, string> = {
  general_management: '普通管理类图书',
  medical_textbook: '医学教材',
  hospital_management: '医院管理专业图书',
  old_edition: '出版年代较早的图书',
  same_title_editions: '不同版次的同名书籍',
  sets_volumes: '套装及分册',
  rare_specialist: '相对冷门的专业书',
}

export const USAGE_PURPOSE_LABEL: Record<string, string> = {
  lookup_search: 'Search API 检索',
  lookup_extract: '结构化核对',
  lookup_web: '联网工具检索',
  monthly_research: '月度调研',
  manual_research: '手动调研',
  classify: '分类整理',
}

export const ISBN_API_LABEL: Record<string, string> = {
  undecided: '待定',
  not_needed: '不需要单独购买 ISBN 接口',
  optimize_first: '先优化复测，暂不采购',
}

export const P0_CONCLUSION_STATUS_LABEL: Record<string, string> = {
  in_progress: '进行中',
  pass: '达到验收指标',
  fail: '未达验收指标',
}

export const AUTHOR_ROLE_OPTIONS = ['主编', '著', '编', '译', '编者', '作者', '主译', '审校', '其他']

export const SHELF_FILTER_ALL = 'all'

/** 文字封面浅色底（低饱和、统一构图）。 */
export const COVER_BG_PALETTE = [
  '#EAF2ED',
  '#F3EFE5',
  '#EDF1F4',
  '#F4EEE9',
  '#EAF1F0',
  '#F1F0E7',
  '#F0EEF3',
  '#EEF3EA',
]

/** 文字封面细节点缀色（深色低饱和，少量使用）。 */
export const COVER_ACCENT_PALETTE = [
  '#09734F',
  '#3A4E45',
  '#44546A',
  '#6B5340',
  '#2F5D62',
  '#5B5140',
  '#4B4460',
  '#3F5A3C',
]

export const AI_BUDGET_NOTE = '所有金额均为估算，实际以服务商账单为准。'
