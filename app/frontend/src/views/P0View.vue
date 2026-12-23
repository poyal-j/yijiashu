<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import BaseSheet from '../components/BaseSheet.vue'
import BookCover from '../components/BookCover.vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatusPill from '../components/StatusPill.vue'
import {
  ApiError,
  addP0Sample,
  createP0Batch,
  deleteP0Sample,
  downloadP0Export,
  getP0Batch,
  getP0Batches,
  getEdition,
  patchP0Sample,
  syncP0ShelfBatch,
} from '../api'
import {
  EBOOK_STATUS_LABEL,
  FIELD_LABEL,
  ISBN_API_LABEL,
  P0_CONCLUSION_STATUS_LABEL,
  SAMPLE_STATUS_LABEL,
  SAMPLE_STATUS_TONE,
  SOURCE_TYPE_LABEL,
} from '../constants'
import type { PillTone } from '../constants'
import { showToast, toastError } from '../toast'
import type {
  CoverBook,
  EditionDetail,
  P0BatchDetail,
  P0BatchListItem,
  P0Criterion,
  P0SampleListItem,
  P0SamplePatchPayload,
  P0TypeProgress,
} from '../types'
import {
  formatAuthors,
  formatBeijingDateTime,
  formatCny,
  formatDuration,
  formatMonth,
  formatNumber,
  formatPercent,
  isHttpUrl,
  triggerDownload,
} from '../utils'

const route = useRoute()
const router = useRouter()

type SampleFilter = 'all' | 'ready' | 'verified' | 'pending' | 'intervention' | 'failed'

interface SampleStatusView {
  label: string
  tone: PillTone
  spinner?: boolean
  pulse?: boolean
}

interface MetricCardView {
  key: string
  label: string
  target: string
  display: string
  met: boolean
}

/* ------------------------------ 批次 / 详情 ------------------------------ */

const batches = ref<P0BatchListItem[]>([])
const selectedBatchId = ref<number | null>(null)
const detail = ref<P0BatchDetail | null>(null)
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')
const creatingBatch = ref(false)
const createError = ref('')

const samples = computed<P0SampleListItem[]>(() => detail.value?.samples ?? [])
const types = computed<P0TypeProgress[]>(() => detail.value?.types ?? [])
const counts = computed(() => detail.value?.counts ?? null)
const metrics = computed(() => detail.value?.metrics ?? null)
const conclusion = computed(() => detail.value?.conclusion ?? null)
const batchInfo = computed(() => detail.value?.batch ?? null)
const batchMode = computed(() => detail.value?.mode ?? detail.value?.batch?.mode ?? 'category')
const isShelfMode = computed(() => batchMode.value === 'shelf')
const shelfLevelCode = computed(
  () => detail.value?.shelf_level_code ?? detail.value?.batch?.shelf_level_code ?? 'A01',
)
const pageTitle = computed(() => (isShelfMode.value ? `${shelfLevelCode.value} 入库验证` : 'P0 验证'))
const shelfCopiesCount = computed(() => detail.value?.shelf_copies_count ?? null)

const targetTotal = computed(() => {
  if (detail.value?.target_total !== undefined && detail.value?.target_total !== null) {
    return detail.value.target_total
  }
  const sum = types.value.reduce((total, type) => total + (type.target || 0), 0)
  return sum || (isShelfMode.value ? 0 : 50)
})
const verifiedCount = computed(() => counts.value?.verified ?? 0)
const scannedCount = computed(() => counts.value?.total_scanned ?? 0)
const pendingCount = computed(() => counts.value?.pending_lookup ?? 0)
const failedCount = computed(() => counts.value?.failed ?? 0)
const scopeDescription = computed(() => {
  if (isShelfMode.value) {
    return `${shelfLevelCode.value} 全部入库书籍 · 共 ${targetTotal.value} 本 · 按书架位置顺序验证；不重扫、不重排`
  }
  return `7 类样本 · 共 ${targetTotal.value} 本 · 样本来自真实藏书，自动查询后逐本人工核对`
})
const scopeHint = computed(() => {
  if (isShelfMode.value) {
    return '按层内位置顺序生成；不重扫、不重排'
  }
  return '扫码或手动添加；样本不创建实体册、不占架位'
})
const progressPercent = computed(() =>
  targetTotal.value > 0 ? Math.min(100, Math.round((verifiedCount.value / targetTotal.value) * 100)) : 0,
)

const conclusionStatus = computed(() => conclusion.value?.status ?? 'in_progress')
const conclusionEligible = computed(() => Boolean(conclusion.value?.eligible))
const conclusionStatusLabel = computed(
  () => P0_CONCLUSION_STATUS_LABEL[conclusionStatus.value] ?? conclusionStatus.value,
)
const conclusionStatusTone = computed<PillTone>(() => {
  if (conclusionStatus.value === 'pass') return 'green'
  if (conclusionStatus.value === 'fail') return 'danger'
  return 'warn'
})

const statusDistribution = computed(() => {
  const dist = metrics.value?.status_distribution
  if (!dist) return []
  return [
    { key: 'complete', label: '已完善', value: dist.complete ?? 0 },
    { key: 'needs_review', label: '待核对', value: dist.needs_review ?? 0 },
    { key: 'pending_info', label: '待补充', value: dist.pending_info ?? 0 },
    { key: 'not_found', label: '未匹配', value: dist.not_found ?? 0 },
    { key: 'querying', label: '查询中', value: dist.querying ?? 0 },
    { key: 'failed', label: '失败', value: dist.failed ?? 0 },
  ]
})

function errorMessageOf(err: unknown, fallback = '操作失败，请稍后重试'): string {
  if (err instanceof ApiError && err.message) return err.message
  if (err instanceof Error && err.message) return err.message
  if (err && typeof err === 'object' && 'message' in err) {
    const message = String((err as { message?: unknown }).message ?? '')
    if (message) return message
  }
  return fallback
}

/* ------------------------------ 加载 / 轮询 ------------------------------ */

let pollTimer: number | undefined
let pollingActive = false

function hasPendingWork(): boolean {
  const data = detail.value
  if (!data) return false
  return (data.counts?.pending_lookup ?? 0) > 0 || (data.samples ?? []).some((sample) => sample.status === 'pending')
}

function stopPolling(): void {
  pollingActive = false
  if (pollTimer) {
    window.clearTimeout(pollTimer)
    pollTimer = undefined
  }
}

function ensurePolling(delay = 1800): void {
  if (pollingActive || !hasPendingWork()) return
  pollingActive = true
  pollTimer = window.setTimeout(() => {
    void pollTick()
  }, delay)
}

async function pollTick(): Promise<void> {
  pollingActive = false
  const id = selectedBatchId.value
  if (!id) return
  try {
    const data = await getP0Batch(id)
    if (selectedBatchId.value !== id) return
    detail.value = data
    syncBatchesFromDetail(data)
  } catch {
    /* 网络异常：下一轮重试 */
  }
  if (hasPendingWork()) ensurePolling(1800)
}

function syncBatchesFromDetail(data: P0BatchDetail): void {
  const batch = data.batch
  if (!batch) return
  const index = batches.value.findIndex((item) => item.id === batch.id)
  const verified = data.counts?.verified ?? 0
  const total = data.counts?.total_scanned ?? 0
  if (index >= 0) {
    batches.value[index] = {
      ...batches.value[index],
      name: batch.name,
      status: batch.status,
      completed_at: batch.completed_at ?? batches.value[index].completed_at,
      total_samples: total,
      verified_count: verified,
    }
  }
}

async function loadBatch(id: number, silent = false): Promise<void> {
  if (!silent) {
    loading.value = true
    error.value = ''
  }
  try {
    const data = await getP0Batch(id)
    if (selectedBatchId.value !== id) return
    detail.value = data
    syncBatchesFromDetail(data)
    ensurePolling(1800)
  } catch (err) {
    if (!silent) error.value = errorMessageOf(err, 'P0 批次加载失败，请稍后重试')
    else toastError(err, '刷新 P0 数据失败')
  } finally {
    if (!silent) loading.value = false
  }
}

async function init(): Promise<void> {
  loading.value = true
  error.value = ''
  stopPolling()
  try {
    const list = await getP0Batches()
    batches.value = list.items ?? []
    let id = Number(route.query.batch) || null
    if (!id || !batches.value.some((item) => item.id === id)) {
      const active = batches.value.find((item) => item.status === 'active') ?? batches.value[0]
      id = active?.id ?? null
    }
    if (!id) {
      selectedBatchId.value = null
      detail.value = null
      return
    }
    selectedBatchId.value = id
    const data = await getP0Batch(id)
    if (selectedBatchId.value !== id) return
    detail.value = data
    syncBatchesFromDetail(data)
    ensurePolling(1800)

    const sampleQuery = Number(route.query.sample)
    if (sampleQuery) {
      const found = (data.samples ?? []).find((sample) => sample.id === sampleQuery)
      if (found) openReview(found, true)
      else syncP0Query()
    } else {
      syncP0Query()
    }
  } catch (err) {
    error.value = errorMessageOf(err, 'P0 验证数据加载失败，请稍后重试')
  } finally {
    loading.value = false
  }
}

async function refreshAll(): Promise<void> {
  if (refreshing.value || loading.value) return
  if (!selectedBatchId.value) {
    await init()
    return
  }
  refreshing.value = true
  try {
    await loadBatch(selectedBatchId.value, true)
  } finally {
    refreshing.value = false
  }
}

const syncingShelf = ref(false)

async function syncShelf(): Promise<void> {
  if (!selectedBatchId.value || syncingShelf.value) return
  syncingShelf.value = true
  try {
    const data = await syncP0ShelfBatch(selectedBatchId.value)
    if (selectedBatchId.value !== data.batch.id) return
    detail.value = data
    syncBatchesFromDetail(data)
    ensurePolling(1800)
    const added = data.sync?.new_samples ?? 0
    showToast(added > 0 ? `已同步 ${shelfLevelCode.value} 新增入库 ${added} 本` : `已同步：${shelfLevelCode.value} 暂无新增入库`, 'success')
  } catch (err) {
    toastError(err, '同步 A01 新增入库失败')
  } finally {
    syncingShelf.value = false
  }
}

function goShelfScan(): void {
  void router.push({ path: '/scan', query: { mode: 'continuous', level: shelfLevelCode.value } })
}

async function switchBatch(id: number): Promise<void> {
  if (id === selectedBatchId.value && detail.value) return
  stopPolling()
  reviewOpen.value = false
  reviewSampleId.value = null
  selectedBatchId.value = id
  detail.value = null
  sampleFilter.value = 'all'
  syncP0Query()
  await loadBatch(id)
}

function onBatchSelect(event: Event): void {
  const value = Number((event.target as HTMLSelectElement).value)
  if (Number.isFinite(value) && value > 0) void switchBatch(value)
}

async function createBatch(): Promise<void> {
  if (creatingBatch.value) return
  creatingBatch.value = true
  createError.value = ''
  try {
    const response = await createP0Batch('V1.0 P0 真实验证')
    await init()
    if (response.batch?.id) selectedBatchId.value = response.batch.id
    showToast('已创建 P0 验证批次', 'success')
  } catch (err) {
    createError.value = errorMessageOf(err, '创建批次失败，请稍后重试')
    toastError(err, '创建批次失败，请稍后重试')
  } finally {
    creatingBatch.value = false
  }
}

function syncP0Query(): void {
  const query: Record<string, string> = {}
  if (selectedBatchId.value) query.batch = String(selectedBatchId.value)
  if (reviewOpen.value && reviewSampleId.value) query.sample = String(reviewSampleId.value)
  void router.replace({ path: '/p0', query })
}

/* ------------------------------ 指标 / 结论展示 ------------------------------ */

const criteriaMap = computed<Record<string, P0Criterion>>(() => {
  const map: Record<string, P0Criterion> = {}
  for (const criterion of conclusion.value?.criteria ?? []) {
    map[criterion.key] = criterion
  }
  return map
})

const metricCards = computed<MetricCardView[]>(() => {
  const data = metrics.value
  if (!data) return []
  const criteria = criteriaMap.value
  const pick = (key: string, fallbackLabel: string, fallbackTarget: string) => ({
    label: criteria[key]?.label ?? fallbackLabel,
    target: criteria[key]?.target ?? fallbackTarget,
    met: Boolean(criteria[key]?.met),
  })
  const correct = pick('correct_version_rate', '正确匹配版本', '≥ 95%')
  const wrong = pick('wrong_auto_accepted_count', '自动入库的错误版本', '= 0')
  const intervention = pick('intervention_rate', '人工干预比例', '≤ 10%')
  const cost = pick('avg_cost_cny', '平均单本资料查询费用', '≤ ¥0.10')
  return [
    {
      key: 'correct_version_rate',
      label: correct.label,
      target: correct.target,
      display: formatPercent(data.correct_version_rate),
      met: correct.met,
    },
    {
      key: 'wrong_auto_accepted_count',
      label: wrong.label,
      target: wrong.target,
      display: `${data.wrong_auto_accepted_count ?? 0} 本`,
      met: wrong.met,
    },
    {
      key: 'intervention_rate',
      label: intervention.label,
      target: intervention.target,
      display: formatPercent(data.intervention_rate),
      met: intervention.met,
    },
    {
      key: 'avg_cost_cny',
      label: cost.label,
      target: cost.target,
      display: data.avg_cost_cny === null || data.avg_cost_cny === undefined ? '—' : `${formatCny(data.avg_cost_cny, 4)}（估算）`,
      met: cost.met,
    },
  ]
})

const miniMetrics = computed(() => {
  const data = metrics.value
  if (!data) return []
  return [
    { label: '自动完善率', value: formatPercent(data.auto_complete_rate) },
    { label: '来源证据率', value: formatPercent(data.evidence_rate) },
    { label: '核心字段来源率', value: formatPercent(data.core_source_rate) },
    { label: '封面获取率', value: formatPercent(data.cover_rate) },
    { label: '目录获取率', value: formatPercent(data.toc_rate) },
    { label: '平均查询耗时', value: formatDuration(data.avg_duration_ms) },
    { label: '总费用（估算）', value: data.total_cost_cny != null ? formatCny(data.total_cost_cny, 4) : '—' },
    { label: '平均单本费用（估算）', value: data.avg_cost_cny != null ? formatCny(data.avg_cost_cny, 4) : '—' },
    { label: '已出结果样本', value: `${data.lookup_done_count ?? 0} 本` },
    { label: '已核对样本', value: `${data.verified_count ?? 0} 本` },
  ]
})

const isbnApiText = computed(() => {
  const value = conclusion.value?.isbn_api
  if (!value) return '待定'
  return ISBN_API_LABEL[value] ?? value
})

function criterionActualText(criterion: P0Criterion): string {
  const actual = criterion.actual
  if (actual === null || actual === undefined) return '—'
  if (criterion.key === 'correct_version_rate' || criterion.key === 'intervention_rate') {
    return typeof actual === 'number' ? formatPercent(actual) : String(actual)
  }
  if (criterion.key === 'wrong_auto_accepted_count') {
    return typeof actual === 'number' ? `${actual} 本` : String(actual)
  }
  if (criterion.key === 'avg_cost_cny') {
    return typeof actual === 'number' ? `${formatCny(actual, 4)}（估算）` : `¥${actual}（估算）`
  }
  return String(actual)
}

function criterionState(criterion: P0Criterion): { label: string; tone: PillTone } {
  if (!conclusionEligible.value) return { label: '进行中', tone: 'muted' }
  return criterion.met ? { label: '达标', tone: 'green' } : { label: '未达标', tone: 'danger' }
}

/* ------------------------------ 样本筛选 / 行展示 ------------------------------ */

const sampleFilter = ref<SampleFilter>('all')

const filterTabs = computed(() => {
  const list = samples.value
  return [
    { value: 'all' as SampleFilter, label: '全部', count: list.length },
    { value: 'ready' as SampleFilter, label: '待核对', count: list.filter((s) => s.status === 'ready').length },
    { value: 'verified' as SampleFilter, label: '已核对', count: list.filter((s) => s.status === 'verified').length },
    { value: 'pending' as SampleFilter, label: '查询中', count: list.filter((s) => s.status === 'pending').length },
    {
      value: 'intervention' as SampleFilter,
      label: '需人工干预',
      count: list.filter((s) => s.intervention_required).length,
    },
    { value: 'failed' as SampleFilter, label: '查询失败', count: list.filter((s) => s.status === 'failed').length },
  ]
})

const filteredSamples = computed<P0SampleListItem[]>(() => {
  const list = samples.value
  switch (sampleFilter.value) {
    case 'ready':
      return list.filter((s) => s.status === 'ready')
    case 'verified':
      return list.filter((s) => s.status === 'verified')
    case 'pending':
      return list.filter((s) => s.status === 'pending')
    case 'intervention':
      return list.filter((s) => s.intervention_required)
    case 'failed':
      return list.filter((s) => s.status === 'failed')
    default:
      return list
  }
})

function sampleStatusView(sample: P0SampleListItem): SampleStatusView {
  if (sample.status === 'verified') return { label: '已核对', tone: 'green', pulse: false }
  if (sample.status === 'failed') return { label: '查询失败', tone: 'danger' }
  if (sample.status === 'ready') return { label: '待核对', tone: 'warn' }
  return { label: '查询中', tone: 'muted', spinner: true, pulse: true }
}

function sampleTitle(sample: P0SampleListItem): string {
  if (sample.ai_title) return sample.ai_title
  if (sample.status === 'pending') return '正在查询书名…'
  return '书名待补充'
}

function sampleCover(sample: P0SampleListItem): CoverBook {
  return {
    title: sample.ai_title || sample.isbn13,
    authors: sample.ai_authors ?? [],
    cover_url: sample.cover_url,
    edition_statement: sample.ai_edition_statement,
    isbn13: sample.isbn13,
    category_l1: sample.sample_type_label,
  }
}

function sampleVerifyText(sample: P0SampleListItem): string {
  if (sample.correct_version === true) return '版本正确'
  if (sample.correct_version === false) return '版本错误或未找到'
  return ''
}

function sampleCostText(sample: P0SampleListItem): string {
  if (sample.cost_estimate === null || sample.cost_estimate === undefined) return '费用待统计'
  return `≈ ${formatCny(sample.cost_estimate, 4)}（估算）`
}

function sampleMetaLine(sample: P0SampleListItem): string {
  const parts: string[] = []
  if (sample.ai_edition_statement) parts.push(sample.ai_edition_statement)
  if (sample.ai_publisher) parts.push(sample.ai_publisher)
  if (sample.ai_publish_date) parts.push(sample.ai_publish_date)
  return parts.join(' · ')
}

function toggleSampleFilter(value: SampleFilter): void {
  sampleFilter.value = value
}

function clearSampleFilter(): void {
  sampleFilter.value = 'all'
}

/* ------------------------------ 逐本核对弹层 ------------------------------ */

const reviewOpen = ref(false)
const reviewSampleId = ref<number | null>(null)
const reviewEdition = ref<EditionDetail | null>(null)
const reviewEditionLoading = ref(false)
const reviewEditionError = ref('')
const reviewSaving = ref(false)
const reviewError = ref('')
const reviewDeleteConfirm = ref(false)
const reviewDeleting = ref(false)
const reviewShowAllSources = ref(false)
const reviewShowAllToc = ref(false)
let reviewEditionSeq = 0

const reviewForm = reactive({
  correctVersion: null as boolean | null,
  interventionMode: 'auto' as 'auto' | 'on' | 'off',
  note: '',
  expectedTitle: '',
  expectedAuthor: '',
  expectedPublisher: '',
  expectedEdition: '',
  expectedPublishDate: '',
  coverObtained: true,
  tocObtained: true,
  sourcesOk: true,
})

const liveSample = computed<P0SampleListItem | null>(
  () => samples.value.find((sample) => sample.id === reviewSampleId.value) ?? reviewSample.value,
)

const reviewSample = ref<P0SampleListItem | null>(null)

const reviewBookCover = computed<CoverBook>(() => {
  const sample = liveSample.value
  const edition = reviewEdition.value
  return {
    title: sample?.ai_title || edition?.title || sample?.isbn13 || '书名待补充',
    authors: sample?.ai_authors?.length ? sample.ai_authors : edition?.authors,
    cover_url: sample?.cover_url ?? edition?.cover_url ?? null,
    edition_statement: sample?.ai_edition_statement ?? edition?.edition_statement ?? null,
    isbn13: sample?.isbn13 ?? edition?.isbn13 ?? null,
    category_l1: edition?.category_l1 ?? sample?.sample_type_label ?? null,
  }
})

const reviewMissingLabels = computed(() => {
  const edition = reviewEdition.value
  if (!edition) return []
  return Array.from(
    new Set([...(edition.missing_fields ?? []).map((field) => FIELD_LABEL[field] ?? field), ...(edition.cover_url ? [] : ['封面'])]),
  )
})

const reviewConflicts = computed(() => reviewEdition.value?.conflicts ?? [])
const reviewSources = computed(() => reviewEdition.value?.sources ?? [])
const visibleSources = computed(() =>
  reviewShowAllSources.value ? reviewSources.value : reviewSources.value.slice(0, 3),
)
const reviewToc = computed(() => reviewEdition.value?.toc ?? [])
const visibleToc = computed(() => (reviewShowAllToc.value ? reviewToc.value : reviewToc.value.slice(0, 5)))

const effectiveIntervention = computed(() => {
  if (reviewForm.interventionMode === 'auto') return Boolean(liveSample.value?.intervention_required)
  return reviewForm.interventionMode === 'on'
})

const interventionHint = computed(() => {
  if (reviewForm.interventionMode === 'auto') return '跟随自动判断（未人工覆盖）'
  return effectiveIntervention.value ? '已人工标记：需人工干预' : '已人工标记：无需人工干预'
})

function initReview(sample: P0SampleListItem): void {
  reviewForm.correctVersion = sample.correct_version
  reviewForm.interventionMode =
    sample.intervention_override === true ? 'on' : sample.intervention_override === false ? 'off' : 'auto'
  reviewForm.note = sample.verification_note ?? ''
  reviewForm.expectedTitle = sample.expected_title ?? ''
  reviewForm.expectedAuthor = sample.expected_author ?? ''
  reviewForm.expectedPublisher = sample.expected_publisher ?? ''
  reviewForm.expectedEdition = sample.expected_edition ?? ''
  reviewForm.expectedPublishDate = sample.expected_publish_date ?? ''
  reviewForm.coverObtained = Boolean(sample.cover_obtained)
  reviewForm.tocObtained = Boolean(sample.toc_obtained)
  reviewForm.sourcesOk = Boolean(sample.sources_ok ?? sample.evidence_ok)
}

async function loadReviewEdition(sample: P0SampleListItem): Promise<void> {
  const seq = ++reviewEditionSeq
  reviewEdition.value = null
  reviewEditionError.value = ''
  if (!sample.edition_id) {
    reviewEditionLoading.value = false
    return
  }
  if (sample.status === 'pending') {
    reviewEditionLoading.value = false
    return
  }
  reviewEditionLoading.value = true
  try {
    const edition = await getEdition(sample.edition_id)
    if (seq === reviewEditionSeq) reviewEdition.value = edition
  } catch (err) {
    if (seq === reviewEditionSeq) reviewEditionError.value = errorMessageOf(err, '书目资料加载失败，请稍后重试')
  } finally {
    if (seq === reviewEditionSeq) reviewEditionLoading.value = false
  }
}

function openReview(sample: P0SampleListItem, fromQuery = false): void {
  reviewSample.value = sample
  reviewSampleId.value = sample.id
  initReview(sample)
  reviewError.value = ''
  reviewDeleteConfirm.value = false
  reviewShowAllSources.value = false
  reviewShowAllToc.value = false
  reviewOpen.value = true
  if (!fromQuery) syncP0Query()
  void loadReviewEdition(sample)
}

function closeReview(): void {
  if (reviewSaving.value || reviewDeleting.value) return
  reviewOpen.value = false
  reviewSampleId.value = null
  reviewSample.value = null
  reviewEdition.value = null
  reviewEditionError.value = ''
  reviewError.value = ''
  reviewDeleteConfirm.value = false
  syncP0Query()
}

function setCorrect(value: boolean): void {
  if (reviewSaving.value || reviewDeleting.value) return
  reviewForm.correctVersion = reviewForm.correctVersion === value ? null : value
}

function setIntervention(next: boolean): void {
  if (reviewSaving.value || reviewDeleting.value) return
  reviewForm.interventionMode = next ? 'on' : 'off'
}

function resetInterventionAuto(): void {
  if (reviewSaving.value || reviewDeleting.value) return
  reviewForm.interventionMode = 'auto'
}

function buildReviewPatch(sample: P0SampleListItem): P0SamplePatchPayload | null {
  const patch: P0SamplePatchPayload = {}
  let changed = false

  if (reviewForm.correctVersion !== sample.correct_version) {
    patch.correct_version = reviewForm.correctVersion
    changed = true
  }

  if (reviewForm.interventionMode === 'auto') {
    if (sample.intervention_override !== null && sample.intervention_override !== undefined) {
      patch.intervention_required = null
      changed = true
    }
  } else {
    const value = reviewForm.interventionMode === 'on'
    if (sample.intervention_override !== value) {
      patch.intervention_required = value
      changed = true
    }
  }

  const note = reviewForm.note.trim()
  if (note !== (sample.verification_note ?? '').trim()) {
    patch.verification_note = note || null
    changed = true
  }

  const expected: {
    key: 'expected_title' | 'expected_author' | 'expected_publisher' | 'expected_edition' | 'expected_publish_date'
    value: string
    original: string | null
  }[] = [
    { key: 'expected_title', value: reviewForm.expectedTitle, original: sample.expected_title },
    { key: 'expected_author', value: reviewForm.expectedAuthor, original: sample.expected_author },
    { key: 'expected_publisher', value: reviewForm.expectedPublisher, original: sample.expected_publisher },
    { key: 'expected_edition', value: reviewForm.expectedEdition, original: sample.expected_edition },
    { key: 'expected_publish_date', value: reviewForm.expectedPublishDate, original: sample.expected_publish_date },
  ]
  for (const field of expected) {
    const next = field.value.trim()
    const original = (field.original ?? '').trim()
    if (next !== original) {
      patch[field.key] = next || null
      changed = true
    }
  }

  if (reviewForm.coverObtained !== Boolean(sample.cover_obtained)) {
    patch.cover_obtained = reviewForm.coverObtained
    changed = true
  }
  if (reviewForm.tocObtained !== Boolean(sample.toc_obtained)) {
    patch.toc_obtained = reviewForm.tocObtained
    changed = true
  }
  const originalSourcesOk = Boolean(sample.sources_ok ?? sample.evidence_ok)
  if (reviewForm.sourcesOk !== originalSourcesOk) {
    patch.sources_ok = reviewForm.sourcesOk
    changed = true
  }

  return changed ? patch : null
}

function updateLocalSample(updated: P0SampleListItem): void {
  if (!detail.value) return
  const list = detail.value.samples ?? []
  const index = list.findIndex((sample) => sample.id === updated.id)
  if (index >= 0) list[index] = updated
  else list.push(updated)
}

function removeLocalSample(id: number): void {
  if (!detail.value) return
  detail.value.samples = (detail.value.samples ?? []).filter((sample) => sample.id !== id)
}

async function refreshBatchSilent(): Promise<void> {
  const id = selectedBatchId.value
  if (!id) return
  try {
    const data = await getP0Batch(id)
    if (selectedBatchId.value !== id) return
    detail.value = data
    syncBatchesFromDetail(data)
    ensurePolling(1800)
  } catch {
    /* 静默刷新失败：本地已更新样本，指标稍后可手动刷新 */
  }
}

async function saveReview(): Promise<void> {
  const sample = liveSample.value
  if (!sample || reviewSaving.value || reviewDeleting.value) return
  if (sample.status === 'pending') {
    showToast('资料仍在查询中，完成后才能核对', 'info')
    return
  }
  reviewError.value = ''
  const patch = buildReviewPatch(sample)
  if (!patch) {
    showToast('没有需要保存的修改', 'info')
    closeReview()
    return
  }
  reviewSaving.value = true
  try {
    const response = await patchP0Sample(sample.id, patch)
    updateLocalSample(response.sample)
    await refreshBatchSilent()
    if (patch.correct_version === true) showToast('已保存核对结果：版本正确', 'success')
    else if (patch.correct_version === false) showToast('已保存核对结果：版本错误或未找到', 'success')
    else showToast('核对信息已保存', 'success')
    reviewOpen.value = false
    reviewSampleId.value = null
    reviewSample.value = null
    reviewEdition.value = null
    syncP0Query()
  } catch (err) {
    reviewError.value = errorMessageOf(err, '保存失败，请稍后重试')
  } finally {
    reviewSaving.value = false
  }
}

async function undoVerify(): Promise<void> {
  const sample = liveSample.value
  if (!sample || reviewSaving.value || reviewDeleting.value || sample.correct_version === null) return
  reviewSaving.value = true
  reviewError.value = ''
  try {
    const response = await patchP0Sample(sample.id, { correct_version: null })
    reviewForm.correctVersion = null
    updateLocalSample(response.sample)
    await refreshBatchSilent()
    showToast('已撤销核对标记', 'info')
  } catch (err) {
    reviewError.value = errorMessageOf(err, '撤销核对失败，请稍后重试')
  } finally {
    reviewSaving.value = false
  }
}

/* ------------------------------ 删除误扫 ------------------------------ */

const deleteOpen = ref(false)
const deleteTarget = ref<P0SampleListItem | null>(null)
const deleteBusy = ref(false)
const deleteError = ref('')

function openRowDelete(sample: P0SampleListItem): void {
  deleteTarget.value = sample
  deleteError.value = ''
  deleteOpen.value = true
}

function closeRowDelete(): void {
  if (deleteBusy.value) return
  deleteOpen.value = false
  deleteTarget.value = null
  deleteError.value = ''
}

async function performDelete(sample: P0SampleListItem): Promise<boolean> {
  try {
    await deleteP0Sample(sample.id)
    removeLocalSample(sample.id)
    await refreshBatchSilent()
    return true
  } catch (err) {
    throw err
  }
}

async function confirmRowDelete(): Promise<void> {
  const sample = deleteTarget.value
  if (!sample || deleteBusy.value) return
  deleteBusy.value = true
  deleteError.value = ''
  try {
    await performDelete(sample)
    deleteOpen.value = false
    deleteTarget.value = null
    showToast('已删除误扫样本，书目与查询任务保留', 'success')
    if (reviewSampleId.value === sample.id) {
      reviewOpen.value = false
      reviewSampleId.value = null
      syncP0Query()
    }
  } catch (err) {
    deleteError.value = errorMessageOf(err, '删除失败，请稍后重试')
  } finally {
    deleteBusy.value = false
  }
}

async function deleteFromReview(): Promise<void> {
  const sample = liveSample.value
  if (!sample || reviewDeleting.value || reviewSaving.value) return
  reviewDeleting.value = true
  reviewError.value = ''
  try {
    await performDelete(sample)
    reviewOpen.value = false
    reviewSampleId.value = null
    reviewSample.value = null
    reviewEdition.value = null
    reviewDeleteConfirm.value = false
    showToast('已删除误扫样本，书目与查询任务保留', 'success')
    syncP0Query()
  } catch (err) {
    reviewError.value = errorMessageOf(err, '删除失败，请稍后重试')
  } finally {
    reviewDeleting.value = false
  }
}

/* ------------------------------ 手动添加样本 ------------------------------ */

const manualAddOpen = ref(false)
const manualAddType = ref('')
const manualAddIsbn = ref('')
const manualAddError = ref('')
const manualAddBusy = ref(false)
const manualAddDuplicate = ref<P0SampleListItem | null>(null)

function openManualAdd(typeKey?: string): void {
  if (!selectedBatchId.value) return
  manualAddType.value = typeKey || typeKeyForManual()
  manualAddIsbn.value = ''
  manualAddError.value = ''
  manualAddDuplicate.value = null
  manualAddBusy.value = false
  manualAddOpen.value = true
}

function typeKeyForManual(): string {
  const list = types.value
  if (!list.length) return ''
  return (list.find((type) => type.scanned < type.target) ?? list[0]).key
}

function closeManualAdd(): void {
  if (manualAddBusy.value) return
  manualAddOpen.value = false
  manualAddError.value = ''
  manualAddDuplicate.value = null
}

async function submitManualAdd(): Promise<void> {
  const batchId = selectedBatchId.value
  if (!batchId || manualAddBusy.value) return
  const isbn = manualAddIsbn.value.trim()
  if (!manualAddType.value) {
    manualAddError.value = '请选择样本类型'
    return
  }
  if (!isbn) {
    manualAddError.value = '请输入 ISBN 或书背条码'
    return
  }
  manualAddBusy.value = true
  manualAddError.value = ''
  manualAddDuplicate.value = null
  try {
    const response = await addP0Sample(batchId, {
      isbn,
      sample_type: manualAddType.value,
      raw_barcode: isbn,
    })
    await refreshBatchSilent()
    if (response.duplicate) {
      manualAddDuplicate.value = response.sample
      return
    }
    manualAddOpen.value = false
    manualAddIsbn.value = ''
    if (response.budget_paused) {
      showToast('样本已添加；首次建库预算已用尽，暂未开始查询。可在「我的」中提高预算后到书目详情页重新获取资料。', 'info', 4200)
    } else {
      showToast('样本已添加，资料查询已开始', 'success')
    }
    ensurePolling(1200)
  } catch (err) {
    manualAddError.value = errorMessageOf(err, '添加样本失败，请稍后重试')
  } finally {
    manualAddBusy.value = false
  }
}

async function reviewFromManualDuplicate(): Promise<void> {
  const sample = manualAddDuplicate.value
  if (!sample) return
  closeManualAdd()
  await refreshBatchSilent()
  const latest = samples.value.find((item) => item.id === sample.id) ?? sample
  openReview(latest)
}

/* ------------------------------ 导出 ------------------------------ */

const exporting = ref<'xlsx' | 'csv' | null>(null)

async function exportReport(format: 'xlsx' | 'csv'): Promise<void> {
  const batchId = selectedBatchId.value
  if (!batchId || exporting.value) return
  exporting.value = format
  try {
    const { blob, filename } = await downloadP0Export(batchId, format)
    triggerDownload(blob, filename)
    showToast(`${format === 'xlsx' ? 'Excel' : 'CSV'} 已开始下载`, 'success')
  } catch (err) {
    toastError(err, '导出失败，请稍后重试')
  } finally {
    exporting.value = null
  }
}

/* ------------------------------ 审核弹层联动 ------------------------------ */

watch(
  () => liveSample.value?.status,
  (status, previous) => {
    if (!reviewOpen.value) return
    if (!liveSample.value) {
      reviewOpen.value = false
      reviewSampleId.value = null
      reviewSample.value = null
      syncP0Query()
      return
    }
    if (previous === 'pending' && status && status !== 'pending' && liveSample.value) {
      initReview(liveSample.value)
      void loadReviewEdition(liveSample.value)
    }
  },
)

// 当 review 打开时，若样本内容随轮询更新（例如已核对状态/字段），保持 reviewSample 同步
watch(
  () => liveSample.value,
  (sample) => {
    if (reviewOpen.value && sample) reviewSample.value = sample
  },
)

onMounted(() => {
  void init()
})

onBeforeUnmount(() => {
  stopPolling()
  reviewEditionSeq += 1
})
</script>

<template>
  <div class="page page--p0 p0-page">
    <PageHeader :title="pageTitle" back fallback="/me">
      <template #right>
        <button
          type="button"
          class="icon-btn"
          aria-label="刷新 P0 数据"
          title="刷新 P0 数据"
          :disabled="loading || refreshing"
          @click="refreshAll"
        >
          <span v-if="refreshing" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="refresh" :size="19" />
        </button>
      </template>
    </PageHeader>

    <!-- 加载中 -->
    <div v-if="loading" class="p0-loading" aria-hidden="true">
      <div class="skeleton" style="height: 122px; border-radius: 16px" />
      <div class="skeleton" style="height: 16px; width: 36%; margin-top: 24px" />
      <div class="p0-loading__grid">
        <div v-for="n in 4" :key="n" class="skeleton" style="height: 78px; border-radius: 12px" />
      </div>
      <div class="skeleton" style="height: 16px; width: 30%; margin-top: 24px" />
      <div class="p0-loading__grid p0-loading__grid--4">
        <div v-for="n in 4" :key="n" class="skeleton" style="height: 96px; border-radius: 12px" />
      </div>
      <div class="skeleton" style="height: 130px; border-radius: 14px; margin-top: 24px" />
    </div>

    <!-- 加载失败 -->
    <div v-else-if="error" class="empty">
      <span class="empty__icon"><Icon name="alert" :size="24" /></span>
      <p class="empty__title">P0 验证数据加载失败</p>
      <p class="empty__desc">{{ error }}</p>
      <div class="empty__actions">
        <button type="button" class="btn btn--primary btn--sm" @click="init">重新加载</button>
        <RouterLink to="/me" class="btn btn--outline btn--sm">返回我的</RouterLink>
      </div>
    </div>

    <!-- 无批次 -->
    <div v-else-if="!detail" class="empty p0-empty-batch">
      <span class="empty__icon"><Icon name="shield" :size="24" /></span>
      <p class="empty__title">还没有验证批次</p>
      <p class="empty__desc">
        当前计划为 A01 按书架顺序入库验证：请先完成 A01 连续录入，系统会按入库记录生成 A01 入库验证批次。也可创建 7 类抽样批次（原 P0 方案）。
      </p>
      <div v-if="createError" class="form-error" style="max-width: 360px; margin-top: 6px" role="alert">
        <Icon name="alert" :size="15" class="form-error__icon" />
        <span>{{ createError }}</span>
      </div>
      <div class="empty__actions">
        <button type="button" class="btn btn--primary btn--sm" :disabled="creatingBatch" @click="createBatch">
          <span v-if="creatingBatch" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ creatingBatch ? '创建中…' : '创建验证批次' }}
        </button>
        <RouterLink to="/me" class="btn btn--outline btn--sm">返回我的</RouterLink>
      </div>
    </div>

    <template v-else>
      <!-- 批次与进度 -->
      <section class="p0-hero" aria-label="P0 批次进度">
        <div class="p0-hero__head">
          <div class="p0-hero__title-wrap">
            <span class="p0-hero__icon"><Icon name="shield" :size="19" /></span>
            <div class="p0-hero__title-text">
              <h2>{{ batchInfo?.name || (isShelfMode ? `${shelfLevelCode} 入库验证` : 'P0 真实验证') }}</h2>
              <p>
                {{ scopeDescription }}
              </p>
            </div>
          </div>
          <div class="p0-hero__head-right">
            <select
              v-if="batches.length > 1 && !isShelfMode"
              class="form-select p0-batch-select"
              :value="selectedBatchId ?? undefined"
              aria-label="选择 P0 批次"
              @change="onBatchSelect"
            >
              <option v-for="item in batches" :key="item.id" :value="item.id">
                {{ item.name }}{{ item.status === 'active' ? '（进行中）' : '（已结束）' }}
              </option>
            </select>
            <StatusPill
              :label="conclusionStatusLabel"
              :tone="conclusionStatusTone"
              :dot="true"
              :pulse="conclusionStatus === 'in_progress'"
            />
          </div>
        </div>

        <div class="p0-hero__progress-row">
          <div class="p0-hero__big">
            <span class="p0-hero__big-label">已核对</span>
            <b class="mono">{{ verifiedCount }}</b>
            <span class="p0-hero__big-total mono">/ {{ targetTotal }}</span>
            <span class="p0-hero__big-unit">本</span>
          </div>
          <div class="p0-hero__chips">
            <span class="p0-chip">已录入 <b class="mono">{{ scannedCount }}</b></span>
            <span class="p0-chip">待查询 <b class="mono">{{ pendingCount }}</b></span>
            <span class="p0-chip">待核对 <b class="mono">{{ counts?.ready ?? 0 }}</b></span>
            <span class="p0-chip">查询失败 <b class="mono">{{ failedCount }}</b></span>
            <span class="p0-chip">距目标 <b class="mono">{{ counts?.remaining_to_target ?? Math.max(0, targetTotal - verifiedCount) }}</b></span>
          </div>
        </div>
        <div
          class="p0-progress"
          role="progressbar"
          :aria-valuenow="verifiedCount"
          aria-valuemin="0"
          :aria-valuemax="targetTotal"
          aria-label="P0 已核对进度"
        >
          <i :style="{ width: `${progressPercent}%` }" />
        </div>
        <p class="p0-hero__hint">
          <Icon name="info" :size="13" />
          <span v-if="isShelfMode">
            请逐本对照实物核对 A01 入库书籍；资料查询在后台进行，本页每约 2 秒自动刷新一次（有待查询样本时）。新增入库后可点“同步 {{ shelfLevelCode }} 新增入库”，无需重扫或重排。
            <template v-if="conclusionStatus === 'in_progress'">完成全部核对前，结论保持“进行中”，不会提前宣告通过。</template>
          </span>
          <span v-else>
            建议先完成 7 类样本扫码录入，再逐本对照实物核对；资料查询在后台进行，本页每约 2 秒自动刷新一次（有待查询样本时）。
            <template v-if="conclusionStatus === 'in_progress'">完成全部核对前，结论保持“进行中”，不会提前宣告通过。</template>
          </span>
        </p>
      </section>

      <!-- 验证范围：7 类抽样 / 按架层入库验证 -->
      <section class="p0-section" :aria-label="isShelfMode ? `${shelfLevelCode} 入库验证范围` : '7 类样本目标'">
        <div class="section-head">
          <h2 class="section-title">{{ isShelfMode ? '验证范围' : '7 类样本目标' }}</h2>
          <span class="section-hint">{{ scopeHint }}</span>
        </div>
        <div v-if="!isShelfMode" class="p0-types">
          <article
            v-for="(type, index) in types"
            :key="type.key"
            class="p0-type"
            :class="{ 'is-done': type.verified >= type.target && type.target > 0 }"
          >
            <div class="p0-type__head">
              <span class="p0-type__index mono">{{ String(index + 1).padStart(2, '0') }}</span>
              <h3 class="p0-type__label">{{ type.label }}</h3>
              <span v-if="type.verified >= type.target && type.target > 0" class="tag tag--green">
                <Icon name="check" :size="11" />已达标
              </span>
            </div>
            <div class="p0-type__counts">
              <span>已扫 <b class="mono">{{ type.scanned }}</b>/{{ type.target }}</span>
              <span>已核对 <b class="mono">{{ type.verified }}</b>/{{ type.target }}</span>
            </div>
            <div class="p0-type__bar" aria-hidden="true">
              <i :style="{ width: `${Math.min(100, type.target > 0 ? (type.verified / type.target) * 100 : 0)}%` }" />
            </div>
            <div class="p0-type__actions">
              <RouterLink
                :to="{ path: '/scan', query: { mode: 'p0', batch: String(selectedBatchId), type: type.key } }"
                class="btn btn--soft btn--xs"
              >
                <Icon name="scan" :size="14" />扫码
              </RouterLink>
              <button type="button" class="btn btn--outline btn--xs" @click="openManualAdd(type.key)">
                <Icon name="key" :size="13" />手动添加
              </button>
            </div>
          </article>
        </div>
        <template v-else>
          <div class="p0-types">
            <article
              class="p0-type"
              :class="{ 'is-done': targetTotal > 0 && verifiedCount >= targetTotal }"
            >
              <div class="p0-type__head">
                <span class="p0-type__index mono">01</span>
                <h3 class="p0-type__label">{{ shelfLevelCode }} 入库验证</h3>
                <span v-if="targetTotal > 0 && verifiedCount >= targetTotal" class="tag tag--green">
                  <Icon name="check" :size="11" />已达标
                </span>
                <span v-else class="tag">进行中</span>
              </div>
              <div class="p0-type__counts">
                <span>{{ shelfLevelCode }} 实体册 <b class="mono">{{ shelfCopiesCount ?? '—' }}</b></span>
                <span>唯一书目/验证样本 <b class="mono">{{ targetTotal }}</b></span>
                <span>已核对 <b class="mono">{{ verifiedCount }}</b>/{{ targetTotal }}</span>
                <span>待核对 <b class="mono">{{ counts?.ready ?? 0 }}</b></span>
              </div>
              <div class="p0-type__bar" aria-hidden="true">
                <i :style="{ width: `${progressPercent}%` }" />
              </div>
              <div class="p0-type__actions" style="flex-wrap: wrap">
                <button type="button" class="btn btn--soft btn--xs" @click="goShelfScan">
                  <Icon name="scan" :size="14" />去 {{ shelfLevelCode }} 继续扫码
                </button>
                <button
                  type="button"
                  class="btn btn--outline btn--xs"
                  :disabled="syncingShelf"
                  @click="syncShelf"
                >
                  <span v-if="syncingShelf" class="spinner spinner--sm" aria-hidden="true" />
                  <Icon v-else name="refresh" :size="13" />同步 {{ shelfLevelCode }} 新增入库
                </button>
              </div>
            </article>
          </div>
          <p class="p0-section__note">
            <Icon name="info" :size="13" />
            <span>
              验证清单直接由 {{ shelfLevelCode }} 实体册按层内位置顺序生成（唯一 ISBN；同书多册只保留一个样本）；同步只补新增书目，不重排、不改实体册与架位。
            </span>
          </p>
        </template>
        <p v-if="!isShelfMode" class="p0-section__note">
          <Icon name="info" :size="13" />
          <span>
            手机摄像头不可用时，可使用「手动添加」直接输入 ISBN；同一批次同一 ISBN 只保留一条样本，重复扫描不会重复查询或计费。
          </span>
        </p>
      </section>

      <!-- 验收指标 -->
      <section class="p0-section" aria-label="验收指标">
        <div class="section-head">
          <h2 class="section-title">验收指标</h2>
          <span class="section-hint">四项指标由服务端按已核对样本自动计算；金额为估算</span>
        </div>
        <div class="p0-metrics">
          <article
            v-for="card in metricCards"
            :key="card.key"
            class="metric-card"
            :class="{
              'is-met': conclusionEligible && card.met,
              'is-unmet': conclusionEligible && !card.met,
            }"
          >
            <div class="metric-card__head">
              <span class="metric-card__label">{{ card.label }}</span>
              <StatusPill
                v-if="conclusionEligible"
                :label="card.met ? '达标' : '未达标'"
                :tone="card.met ? 'green' : 'danger'"
                :dot="true"
              />
              <StatusPill v-else label="进行中" tone="muted" :dot="true" :pulse="true" />
            </div>
            <div class="metric-card__value">{{ card.display }}</div>
            <div class="metric-card__target">目标 {{ card.target }}</div>
          </article>
        </div>

        <div class="p0-mini">
          <div v-for="item in miniMetrics" :key="item.label" class="p0-mini__item">
            <span class="p0-mini__label">{{ item.label }}</span>
            <b class="p0-mini__value mono">{{ item.value }}</b>
          </div>
        </div>

        <div v-if="statusDistribution.length" class="p0-dist">
          <span class="p0-dist__label">书目状态分布</span>
          <span
            v-for="item in statusDistribution"
            :key="item.key"
            class="p0-dist__item"
            :class="{ 'is-zero': item.value === 0 }"
          >
            {{ item.label }} <b class="mono">{{ item.value }}</b>
          </span>
        </div>
        <p class="p0-section__note">
          <Icon name="info" :size="13" />
          <span>
            口径：正确版本率 = 版本正确数 / 已核对数；人工干预率 = 已核对中需人工干预数 / 已核对数；错误自动入库 = 版本错误且自动写入事实的数量；平均费用 = 全部样本估算费用 / 已录入样本数。所有费用均为估算，以服务商账单为准。
          </span>
        </p>
      </section>

      <!-- 结论 -->
      <section
        class="p0-conclusion"
        :class="{
          'p0-conclusion--pass': conclusionStatus === 'pass',
          'p0-conclusion--fail': conclusionStatus === 'fail',
          'p0-conclusion--progress': conclusionStatus === 'in_progress',
        }"
        aria-label="P0 采购结论"
      >
        <div class="p0-conclusion__head">
          <div class="p0-conclusion__title-wrap">
            <span class="p0-conclusion__icon">
              <Icon
                :name="conclusionStatus === 'pass' ? 'checkCircle' : conclusionStatus === 'fail' ? 'alert' : 'shield'"
                :size="22"
              />
            </span>
            <div>
              <div class="p0-conclusion__eyebrow">采购结论</div>
              <h2 class="p0-conclusion__title">{{ conclusion?.title || 'P0 验证进行中' }}</h2>
            </div>
          </div>
          <StatusPill
            :label="conclusionStatusLabel"
            :tone="conclusionStatusTone"
            :dot="true"
            :pulse="conclusionStatus === 'in_progress'"
          />
        </div>

        <p class="p0-conclusion__summary">{{ conclusion?.summary || (isShelfMode ? `完成 ${shelfLevelCode} 全部入库样本核对后生成采购结论。` : '完成全部 50 本样本核对后生成采购结论。') }}</p>

        <ul class="p0-criteria">
          <li v-for="criterion in conclusion?.criteria ?? []" :key="criterion.key" class="p0-criterion">
            <span class="p0-criterion__check" :class="`is-${criterionState(criterion).tone}`">
              <Icon
                :name="criterionState(criterion).tone === 'green' ? 'check' : criterionState(criterion).tone === 'danger' ? 'close' : 'minus'"
                :size="13"
              />
            </span>
            <span class="p0-criterion__label">{{ criterion.label }}</span>
            <span class="p0-criterion__target">目标 {{ criterion.target }}</span>
            <span class="p0-criterion__actual mono">{{ criterionActualText(criterion) }}</span>
            <StatusPill :label="criterionState(criterion).label" :tone="criterionState(criterion).tone" />
          </li>
        </ul>

        <div class="p0-conclusion__isbn">
          <span class="p0-conclusion__isbn-label">ISBN 接口建议</span>
          <span class="p0-conclusion__isbn-value">{{ isbnApiText }}</span>
        </div>
        <p class="p0-conclusion__recommend">{{ conclusion?.recommendation || (isShelfMode ? `完成 ${shelfLevelCode} 全部入库样本核对后生成结论。` : '完成全部 50 本样本核对后生成结论。') }}</p>
        <p class="p0-conclusion__note">
          <Icon name="info" :size="13" />
          <span v-if="isShelfMode">结论规则由服务端严格执行：{{ shelfLevelCode }} 全部入库样本核对完成前，结论保持“进行中”，不会提前宣告通过；四项验收指标未全部达标时不会采购 ISBN 接口。</span>
          <span v-else>结论规则由服务端严格执行：7 类样本均达到目标且已核对 ≥ 50 本前，结论保持“进行中”，不会提前宣告通过；未达标时不会立即采购 ISBN 接口。</span>
        </p>

        <div class="p0-export">
          <div class="p0-export__text">
            <span class="p0-export__title">导出验证记录</span>
            <span class="hint">
              Excel 含「概览」与「样本明细」两个 sheet；CSV 为 UTF-8 BOM 样本明细。未核对样本也可导出，结论按当前状态标记；费用均为估算。
            </span>
          </div>
          <div class="p0-export__actions">
            <button
              type="button"
              class="btn btn--primary btn--sm"
              :disabled="Boolean(exporting)"
              @click="exportReport('xlsx')"
            >
              <span v-if="exporting === 'xlsx'" class="spinner spinner--light spinner--sm" aria-hidden="true" />
              <Icon v-else name="download" :size="15" />
              {{ exporting === 'xlsx' ? '导出中…' : '导出 Excel' }}
            </button>
            <button
              type="button"
              class="btn btn--outline btn--sm"
              :disabled="Boolean(exporting)"
              @click="exportReport('csv')"
            >
              <span v-if="exporting === 'csv'" class="spinner spinner--sm" aria-hidden="true" />
              <Icon v-else name="download" :size="15" />
              {{ exporting === 'csv' ? '导出中…' : '导出 CSV' }}
            </button>
          </div>
        </div>
      </section>

      <!-- 逐本核对列表 -->
      <section class="p0-section p0-samples" aria-label="逐本核对">
        <div class="section-head">
          <h2 class="section-title">逐本核对</h2>
          <span class="section-hint">
            已核对 {{ verifiedCount }}/{{ targetTotal }} 本 · 点击样本对照实物核对
          </span>
        </div>

        <div class="p0-filter-tabs" role="tablist" aria-label="按状态筛选样本">
          <button
            v-for="tab in filterTabs"
            :key="tab.value"
            type="button"
            role="tab"
            class="p0-filter-tab"
            :class="{ 'is-active': sampleFilter === tab.value }"
            :aria-selected="sampleFilter === tab.value"
            @click="toggleSampleFilter(tab.value)"
          >
            {{ tab.label }}
            <span class="p0-filter-tab__count mono">{{ tab.count }}</span>
          </button>
        </div>

        <div v-if="filteredSamples.length" class="sample-list">
          <article
            v-for="sample in filteredSamples"
            :key="sample.id"
            class="sample-row"
            :class="{
              'is-verified': sample.status === 'verified',
              'is-pending': sample.status === 'pending',
              'is-failed': sample.status === 'failed',
            }"
            @click="openReview(sample)"
          >
            <BookCover :book="sampleCover(sample)" small />
            <div class="sample-row__main">
              <div class="sample-row__title-line">
                <h3 class="sample-row__title clamp-1">{{ sampleTitle(sample) }}</h3>
                <span v-if="sample.correct_version === true" class="sample-badge sample-badge--ok">
                  <Icon name="check" :size="11" />版本正确
                </span>
                <span v-else-if="sample.correct_version === false" class="sample-badge sample-badge--bad">
                  <Icon name="close" :size="11" />版本错误
                </span>
                <span v-if="sample.intervention_required" class="sample-badge sample-badge--warn">需干预</span>
              </div>
              <div class="sample-row__meta">
                <span class="mono">{{ sample.isbn13 }}</span>
                <span class="sample-row__dot">·</span>
                <span>{{ sample.sample_type_label }}</span>
                <template v-if="sampleMetaLine(sample)">
                  <span class="sample-row__dot">·</span>
                  <span class="clamp-1">{{ sampleMetaLine(sample) }}</span>
                </template>
              </div>
              <div class="sample-row__foot">
                <span v-if="sample.verified_at" class="sample-row__verified">
                  <Icon name="checkCircle" :size="12" />
                  {{ sample.verified_by_name || '成员' }} · {{ formatBeijingDateTime(sample.verified_at) }}
                </span>
                <span v-else-if="sample.status === 'pending'" class="sample-row__waiting">等待查询结果…</span>
                <span v-else-if="sample.status === 'failed'" class="sample-row__failed">
                  {{ sample.error || '查询失败，可到详情页重新获取' }}
                </span>
                <span v-else class="sample-row__waiting">尚未人工核对</span>
                <span class="sample-row__cost">{{ sampleCostText(sample) }}</span>
              </div>
            </div>
            <div class="sample-row__side">
              <StatusPill
                :label="sampleStatusView(sample).label"
                :tone="sampleStatusView(sample).tone"
                :spinner="sampleStatusView(sample).spinner"
                :dot="!sampleStatusView(sample).spinner"
                :pulse="sampleStatusView(sample).pulse"
              />
              <div class="sample-row__actions">
                <button
                  type="button"
                  class="btn btn--soft btn--xs sample-review-btn"
                  @click.stop="openReview(sample)"
                >
                  {{ sample.status === 'verified' || sample.status === 'pending' ? '查看' : '核对' }}
                </button>
                <button
                  type="button"
                  class="icon-btn icon-btn--sm icon-btn--muted sample-delete-btn"
                  :aria-label="`${isShelfMode ? '从验证中移除样本' : '删除误扫样本'} ${sampleTitle(sample)}`"
                  :title="isShelfMode ? '从验证中移除样本' : '删除误扫样本'"
                  @click.stop="openRowDelete(sample)"
                >
                  <Icon name="trash" :size="15" />
                </button>
              </div>
            </div>
          </article>
        </div>

        <div v-else-if="samples.length" class="empty" style="padding: 34px 16px">
          <span class="empty__icon"><Icon name="search" :size="22" /></span>
          <p class="empty__title">当前筛选下没有样本</p>
          <p class="empty__desc">切换筛选条件查看其他样本。</p>
          <div class="empty__actions">
            <button type="button" class="btn btn--outline btn--sm" @click="clearSampleFilter">查看全部样本</button>
          </div>
        </div>

        <div v-else class="empty" style="padding: 38px 16px">
          <span class="empty__icon"><Icon name="shield" :size="24" /></span>
          <p class="empty__title">{{ isShelfMode ? '还没有入库验证样本' : '还没有 P0 样本' }}</p>
          <p class="empty__desc">
            {{ isShelfMode
              ? `请先在 ${shelfLevelCode} 用「连续录入」按书架顺序入库，然后点上方“同步 ${shelfLevelCode} 新增入库”。`
              : '从上方 7 类样本目标中选择一类开始扫码，或手动输入 ISBN 添加样本。' }}
          </p>
          <div class="empty__actions">
            <template v-if="isShelfMode">
              <button type="button" class="btn btn--primary btn--sm" @click="goShelfScan">
                <Icon name="scan" :size="15" />去 {{ shelfLevelCode }} 扫码入库
              </button>
              <button type="button" class="btn btn--outline btn--sm" :disabled="syncingShelf" @click="syncShelf">
                <span v-if="syncingShelf" class="spinner spinner--sm" aria-hidden="true" />
                <Icon v-else name="refresh" :size="14" />同步 {{ shelfLevelCode }} 新增入库
              </button>
            </template>
            <template v-else>
              <RouterLink
                v-if="selectedBatchId"
                :to="{ path: '/scan', query: { mode: 'p0', batch: String(selectedBatchId), type: typeKeyForManual() } }"
                class="btn btn--primary btn--sm"
              >
                <Icon name="scan" :size="15" />开始 P0 扫码
              </RouterLink>
              <button type="button" class="btn btn--outline btn--sm" @click="openManualAdd()">
                <Icon name="key" :size="14" />手动添加样本
              </button>
            </template>
          </div>
        </div>

        <p class="p0-foot-note">
          <template v-if="isShelfMode">
            所有时间按北京时间展示；验证样本由 {{ shelfLevelCode }} 实体册按层内位置顺序生成。删除/移除样本仅从验证清单移除，不删除 {{ shelfLevelCode }} 实体册、摆放顺序、书目、AI 任务与用量记录。
          </template>
          <template v-else>
            所有时间按北京时间展示；样本只关联书目与查询任务，不创建实体册。删除样本仅移除样本关系，不删除书目、AI 任务与用量记录。
          </template>
        </p>
      </section>
    </template>

    <!-- 手动添加样本 -->
    <BaseSheet
      :open="manualAddOpen"
      title="手动添加样本"
      subtitle="摄像头不可用时的备用入口；不创建实体册、不占架位"
      size="md"
      :dismissible="!manualAddBusy"
      @close="closeManualAdd"
    >
      <form class="manual-add" novalidate @submit.prevent="submitManualAdd">
        <label class="form-field">
          <span class="form-label">样本类型</span>
          <select v-model="manualAddType" class="form-select" :disabled="manualAddBusy">
            <option v-for="type in types" :key="type.key" :value="type.key">
              {{ type.label }}（已扫 {{ type.scanned }}/{{ type.target }}）
            </option>
          </select>
        </label>
        <label class="form-field">
          <span class="form-label">ISBN / 书背条码 <span class="form-label__opt">支持 10 位或 13 位，连字符会自动忽略</span></span>
          <input
            v-model="manualAddIsbn"
            class="form-input mono manual-add__input"
            type="text"
            inputmode="text"
            autocapitalize="characters"
            autocomplete="off"
            spellcheck="false"
            placeholder="如 9787117363310"
            :disabled="manualAddBusy"
          />
        </label>
        <p class="form-hint">
          将创建（或复用）书目并入队联网查询资料；同一批次同一 ISBN 只保留一条样本，不重复查询。费用计入首次建库预算（估算，以服务商账单为准）。
        </p>
        <div v-if="manualAddDuplicate" class="notice notice--warn" style="margin-top: 12px">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            该 ISBN 已在本批次中（样本 #{{ manualAddDuplicate.id }} · {{ manualAddDuplicate.sample_type_label }}），未重复创建样本或查询任务。
            <button type="button" class="link link-btn" @click="reviewFromManualDuplicate">去核对已有样本</button>
          </div>
        </div>
        <div v-if="manualAddError" class="form-error" role="alert" style="margin-top: 12px">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <span>{{ manualAddError }}</span>
        </div>
      </form>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="manualAddBusy" @click="closeManualAdd">取消</button>
        <button
          type="button"
          class="btn btn--primary"
          :disabled="manualAddBusy || !manualAddType || !manualAddIsbn.trim()"
          @click="submitManualAdd"
        >
          <span v-if="manualAddBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ manualAddBusy ? '添加中…' : '添加样本' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 逐本核对弹层 -->
    <BaseSheet
      :open="reviewOpen"
      :title="liveSample ? `核对样本 #${liveSample.id}` : '核对样本'"
      :subtitle="liveSample ? `${liveSample.sample_type_label} · ${liveSample.isbn13}` : ''"
      size="lg"
      :dismissible="!reviewSaving && !reviewDeleting"
      @close="closeReview"
    >
      <div v-if="!liveSample" class="loading-block">
        <span class="spinner" aria-hidden="true" />正在读取样本…
      </div>

      <!-- 查询中：等待，不可核对 -->
      <template v-else-if="liveSample.status === 'pending'">
        <div class="review-wait">
          <span class="spinner" aria-hidden="true" />
          <p class="review-wait__title">资料仍在查询中，暂不能核对</p>
          <p class="hint">
            本页每约 2 秒自动刷新一次；查询完成后会自动切换为可核对状态。也可以先关闭弹层，稍后再来。
          </p>
          <div class="info-list review-wait__info">
            <div class="info-row">
              <span class="info-row__label">样本类型</span>
              <span class="info-row__value">{{ liveSample.sample_type_label }}</span>
            </div>
            <div class="info-row">
              <span class="info-row__label">ISBN</span>
              <span class="info-row__value mono">{{ liveSample.isbn13 }}</span>
            </div>
            <div class="info-row">
              <span class="info-row__label">状态</span>
              <span class="info-row__value"><StatusPill label="查询中" tone="muted" spinner /></span>
            </div>
            <div class="info-row">
              <span class="info-row__label">任务</span>
              <span class="info-row__value mono">{{ liveSample.job_id ? `#${liveSample.job_id}` : '—' }}</span>
            </div>
            <div class="info-row">
              <span class="info-row__label">创建时间</span>
              <span class="info-row__value mono">{{ formatBeijingDateTime(liveSample.created_at) }}</span>
            </div>
          </div>
          <div class="review-danger-zone" style="margin-top: 16px; width: 100%">
            <template v-if="!reviewDeleteConfirm">
              <button
                type="button"
                class="btn btn--danger-outline btn--xs"
                :disabled="reviewDeleting"
                @click="reviewDeleteConfirm = true"
              >
                <Icon name="trash" :size="13" />{{ isShelfMode ? '从验证中移除样本' : '删除误扫样本' }}
              </button>
              <span class="hint">{{ isShelfMode ? '仅从验证清单移除，不删除 A01 实体册与顺序' : '仅从批次移除样本，不删除书目与查询任务' }}</span>
            </template>
            <template v-else>
              <div class="review-delete-confirm">
                <p>确认删除这条误扫样本？仅移除样本关系，不删除书目与查询任务。</p>
                <div class="review-delete-confirm__actions">
                  <button type="button" class="btn btn--outline btn--xs" :disabled="reviewDeleting" @click="reviewDeleteConfirm = false">
                    取消
                  </button>
                  <button type="button" class="btn btn--danger btn--xs" :disabled="reviewDeleting" @click="deleteFromReview">
                    <span v-if="reviewDeleting" class="spinner spinner--light spinner--sm" aria-hidden="true" />
                    确认删除
                  </button>
                </div>
              </div>
            </template>
          </div>
        </div>
      </template>

      <!-- 可核对 / 已核对 / 失败 -->
      <template v-else>
        <!-- 失败提示 -->
        <div v-if="liveSample.status === 'failed'" class="notice notice--danger" style="margin-bottom: 14px">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">资料查询失败</span>
            <template v-if="liveSample.error">：{{ liveSample.error }}</template>
            。可对照实物手动判断版本是否正确，或到书目详情页重新获取资料后再核对。
          </div>
        </div>

        <!-- AI 结果对照 -->
        <section class="review-section">
          <div class="review-section__head">
            <h3 class="review-section__title">AI 自动填写结果</h3>
            <span class="hint">请对照实物核对书名、版次、作者、出版社、出版日期与 ISBN</span>
          </div>
          <div class="review-book">
            <div class="review-book__cover">
              <BookCover :book="reviewBookCover" />
            </div>
            <div class="review-book__fields">
              <div class="review-field">
                <span class="review-field__label">书名</span>
                <span class="review-field__value">{{ liveSample.ai_title || '—' }}</span>
              </div>
              <div class="review-field">
                <span class="review-field__label">版次</span>
                <span class="review-field__value">{{ liveSample.ai_edition_statement || '—' }}</span>
              </div>
              <div class="review-field">
                <span class="review-field__label">作者</span>
                <span class="review-field__value">{{ liveSample.ai_authors?.length ? formatAuthors(liveSample.ai_authors) : '—' }}</span>
              </div>
              <div class="review-field">
                <span class="review-field__label">出版社</span>
                <span class="review-field__value">{{ liveSample.ai_publisher || '—' }}</span>
              </div>
              <div class="review-field">
                <span class="review-field__label">出版日期</span>
                <span class="review-field__value mono">{{ liveSample.ai_publish_date || '—' }}</span>
              </div>
              <div class="review-field">
                <span class="review-field__label">ISBN</span>
                <span class="review-field__value mono">{{ liveSample.isbn13 }}</span>
              </div>
            </div>
          </div>
          <RouterLink
            v-if="liveSample.edition_id"
            :to="`/books/${liveSample.edition_id}`"
            class="review-detail-link"
            @click="closeReview"
          >
            <Icon name="camera" :size="14" />去图书详情更换封面 / 编辑资料
          </RouterLink>
          <div class="review-tags">
            <span class="tag" :class="liveSample.evidence_ok ? 'tag--green' : 'tag--warn'">
              {{ liveSample.evidence_ok ? '已检索到可追溯来源' : '未检索到可追溯来源' }}
            </span>
            <span class="tag" :class="liveSample.core_sources_ok ? 'tag--green' : 'tag--warn'">
              {{ liveSample.core_sources_ok ? '核心字段有来源' : '核心字段来源不足' }}
            </span>
            <span class="tag tag--outline">来源 {{ liveSample.source_count ?? 0 }} 条</span>
            <span class="tag tag--outline">自动写入事实：{{ liveSample.auto_filled ? '是' : '否' }}</span>
            <span class="tag tag--outline">查询耗时 {{ formatDuration(liveSample.duration_ms) }}</span>
            <span class="tag tag--outline">费用 {{ sampleCostText(liveSample) }}</span>
          </div>
          <div v-if="!liveSample.auto_filled" class="notice notice--mist" style="margin-top: 10px">
            <Icon name="info" :size="15" class="notice__icon" />
            <div class="notice__body">本次未自动写入事实字段（未匹配、存在歧义或查询失败）；请对照实物核对，必要时标记“版本错误或未找到”。</div>
          </div>
        </section>

        <!-- 冲突 / 缺项 -->
        <section class="review-section">
          <div class="review-section__head">
            <h3 class="review-section__title">冲突与缺项</h3>
            <span class="hint">来自服务端校验后的存储结果</span>
          </div>
          <div v-if="reviewEditionLoading" class="loading-block" style="padding: 18px 8px">
            <span class="spinner spinner--sm" aria-hidden="true" />正在读取出处与冲突信息…
          </div>
          <div v-else-if="reviewEditionError" class="notice notice--warn">
            <Icon name="alert" :size="15" class="notice__icon" />
            <div class="notice__body">
              {{ reviewEditionError }}
              <button type="button" class="link link-btn" @click="loadReviewEdition(liveSample)">重新加载</button>
            </div>
          </div>
          <template v-else>
            <div v-if="reviewConflicts.length" class="notice notice--warn" style="margin-bottom: 8px">
              <Icon name="alert" :size="15" class="notice__icon" />
              <div class="notice__body">
                <div class="notice__title">存在 {{ reviewConflicts.length }} 项资料冲突</div>
                <div v-for="(conflict, index) in reviewConflicts" :key="`${conflict.field}-${index}`" class="review-conflict">
                  <b>{{ FIELD_LABEL[conflict.field] ?? conflict.field }}</b>：
                  <span class="mono">{{ (conflict.values ?? []).join(' / ') }}</span>
                  <template v-if="conflict.sources?.length">
                    <span class="review-conflict__sources">
                      （来源：
                      <template v-for="(src, sIndex) in conflict.sources" :key="`${src}-${sIndex}`">
                        <a v-if="isHttpUrl(src)" :href="src" target="_blank" rel="noopener noreferrer" class="link">{{ src.replace(/^https?:\/\//, '').slice(0, 40) }}</a>
                        <span v-else>{{ src }}</span>
                        <span v-if="sIndex < conflict.sources.length - 1">、</span>
                      </template>
                      ）
                    </span>
                  </template>
                </div>
              </div>
            </div>
            <div v-if="reviewMissingLabels.length" class="notice notice--mist" style="margin-bottom: 8px">
              <Icon name="info" :size="15" class="notice__icon" />
              <div class="notice__body">
                <span class="notice__title">缺项：</span>{{ reviewMissingLabels.join('、') }}
              </div>
            </div>
            <div v-if="!reviewConflicts.length && !reviewMissingLabels.length" class="review-ok-line">
              <Icon name="checkCircle" :size="15" />
              <span>未发现资料冲突或核心缺项</span>
            </div>
          </template>
        </section>

        <!-- 来源 -->
        <section class="review-section">
          <div class="review-section__head">
            <h3 class="review-section__title">来源链接</h3>
            <span class="hint">{{ reviewSources.length ? `${reviewSources.length} 条真实检索来源` : '暂无可追溯来源' }}</span>
          </div>
          <div v-if="reviewEditionLoading" class="loading-block" style="padding: 14px 8px">
            <span class="spinner spinner--sm" aria-hidden="true" />正在读取来源…
          </div>
          <div v-else-if="reviewSources.length" class="review-sources">
            <div v-for="(src, index) in visibleSources" :key="`${src.field}-${index}-${src.url}`" class="review-source">
              <div class="review-source__head">
                <span class="tag tag--outline">{{ FIELD_LABEL[src.field] ?? src.field }}</span>
                <span class="tag">{{ SOURCE_TYPE_LABEL[src.source_type] ?? '公开来源' }}</span>
                <a
                  v-if="isHttpUrl(src.url)"
                  :href="src.url"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="link review-source__link"
                  :title="src.url"
                >
                  {{ src.url.replace(/^https?:\/\//, '').slice(0, 52) }}
                  <Icon name="external" :size="12" />
                </a>
              </div>
              <p v-if="src.quote" class="review-source__quote">{{ src.quote }}</p>
            </div>
            <button
              v-if="reviewSources.length > 3"
              type="button"
              class="btn btn--ghost btn--xs"
              @click="reviewShowAllSources = !reviewShowAllSources"
            >
              {{ reviewShowAllSources ? '收起来源' : `展开全部 ${reviewSources.length} 条来源` }}
            </button>
          </div>
          <div v-else class="notice notice--mist">
            <Icon name="info" :size="15" class="notice__icon" />
            <div class="notice__body">暂无来源记录；未匹配或来源校验未通过的书目不会展示可引用来源，请谨慎核对。</div>
          </div>
          <button
            v-if="!reviewEditionLoading && !reviewEditionError"
            type="button"
            class="check-toggle"
            :class="{ 'is-on': reviewForm.sourcesOk }"
            role="switch"
            :aria-checked="reviewForm.sourcesOk"
            :disabled="reviewSaving || reviewDeleting"
            @click="reviewForm.sourcesOk = !reviewForm.sourcesOk"
          >
            <span class="check-toggle__box"><Icon v-if="reviewForm.sourcesOk" name="check" :size="11" /></span>
            来源可追溯（人工核对）
          </button>
        </section>

        <!-- 封面 / 目录获取情况 -->
        <section class="review-section">
          <div class="review-section__head">
            <h3 class="review-section__title">封面与目录</h3>
            <span class="hint">系统快照可由人工覆盖，随核对结果一并保存</span>
          </div>
          <div class="review-assets">
            <div class="review-asset">
              <div class="review-asset__head">
                <span class="review-asset__label">封面</span>
                <span class="tag" :class="liveSample.cover_obtained ? 'tag--green' : 'tag--warn'">
                  {{ liveSample.cover_obtained ? '已获取' : '未获取' }}
                </span>
              </div>
              <p class="hint">{{ liveSample.cover_obtained && liveSample.cover_url ? '已下载真实封面；展示见上方缩略图。' : '未获取到真实封面，页面使用按书名生成的文字封面。' }}</p>
              <button
                type="button"
                class="check-toggle"
                :class="{ 'is-on': reviewForm.coverObtained }"
                role="switch"
                :aria-checked="reviewForm.coverObtained"
                :disabled="reviewSaving"
                @click="reviewForm.coverObtained = !reviewForm.coverObtained"
              >
                <span class="check-toggle__box"><Icon v-if="reviewForm.coverObtained" name="check" :size="11" /></span>
                封面已获取（人工核对）
              </button>
            </div>
            <div class="review-asset">
              <div class="review-asset__head">
                <span class="review-asset__label">目录</span>
                <span class="tag" :class="liveSample.toc_obtained ? 'tag--green' : 'tag--warn'">
                  {{ liveSample.toc_obtained ? '已获取' : '未获取' }}
                </span>
              </div>
              <template v-if="reviewToc.length">
                <ol class="review-toc">
                  <li v-for="(item, index) in visibleToc" :key="`${index}-${item.title}`" :class="{ 'is-l2': item.level >= 2 }">
                    {{ item.title }}
                  </li>
                </ol>
                <button
                  v-if="reviewToc.length > 5"
                  type="button"
                  class="btn btn--ghost btn--xs"
                  @click="reviewShowAllToc = !reviewShowAllToc"
                >
                  {{ reviewShowAllToc ? '收起目录' : `展开全部 ${reviewToc.length} 条目录` }}
                </button>
              </template>
              <p v-else class="hint">未获取到目录或目录为空。</p>
              <button
                type="button"
                class="check-toggle"
                :class="{ 'is-on': reviewForm.tocObtained }"
                role="switch"
                :aria-checked="reviewForm.tocObtained"
                :disabled="reviewSaving"
                @click="reviewForm.tocObtained = !reviewForm.tocObtained"
              >
                <span class="check-toggle__box"><Icon v-if="reviewForm.tocObtained" name="check" :size="11" /></span>
                目录已获取（人工核对）
              </button>
            </div>
          </div>
        </section>

        <!-- 人工核对 -->
        <section class="review-section review-verify">
          <div class="review-section__head">
            <h3 class="review-section__title">人工核对</h3>
            <span v-if="liveSample.verified_at" class="hint">
              已核对：{{ liveSample.verified_by_name || '成员' }} · {{ formatBeijingDateTime(liveSample.verified_at) }}
            </span>
          </div>

          <div class="verify-choices" role="group" aria-label="版本核对结论">
            <button
              type="button"
              class="verify-choice verify-choice--ok"
              :class="{ 'is-on': reviewForm.correctVersion === true }"
              :aria-pressed="reviewForm.correctVersion === true"
              :disabled="reviewSaving || reviewDeleting"
              @click="setCorrect(true)"
            >
              <Icon name="checkCircle" :size="19" />
              <span class="verify-choice__text">
                <b>版本正确</b>
                <small>书名、版次、作者、出版社与实物一致</small>
              </span>
            </button>
            <button
              type="button"
              class="verify-choice verify-choice--bad"
              :class="{ 'is-on': reviewForm.correctVersion === false }"
              :aria-pressed="reviewForm.correctVersion === false"
              :disabled="reviewSaving || reviewDeleting"
              @click="setCorrect(false)"
            >
              <Icon name="xCircle" :size="19" />
              <span class="verify-choice__text">
                <b>版本错误或未找到</b>
                <small>信息与实物不符，或未匹配到正确版本</small>
              </span>
            </button>
          </div>
          <p class="review-verify__hint">
            选中的判定会随「保存核对」写入；再次点击可取消选择（不改变核对状态）。
            <template v-if="liveSample.correct_version !== null">
              当前已标记：
              <b :class="liveSample.correct_version ? 'green' : 'danger'">{{ liveSample.correct_version ? '版本正确' : '版本错误或未找到' }}</b>。
              <button type="button" class="link link-btn" :disabled="reviewSaving || reviewDeleting" @click="undoVerify">
                撤销核对标记
              </button>
            </template>
            <template v-else>当前尚未核对。</template>
          </p>

          <div class="review-intervention">
            <div class="review-intervention__text">
              <span class="review-intervention__label">需人工干预</span>
              <span class="hint">{{ interventionHint }}</span>
            </div>
            <button
              type="button"
              class="switch-btn"
              role="switch"
              :aria-checked="effectiveIntervention"
              :aria-label="effectiveIntervention ? '无需人工干预' : '需人工干预'"
              :class="{ 'is-on': effectiveIntervention }"
              :disabled="reviewSaving || reviewDeleting"
              @click="setIntervention(!effectiveIntervention)"
            >
              <span class="switch-btn__thumb" />
            </button>
          </div>
          <p class="review-intervention__auto">
            自动判断：{{ liveSample.auto_completed ? '无需人工干预（已自动完善）' : '需人工干预（未自动完善）' }}。
            <template v-if="liveSample.intervention_override !== null && liveSample.intervention_override !== undefined">
              当前为人工覆盖。
            </template>
            <button
              v-if="liveSample.intervention_override !== null || reviewForm.interventionMode !== 'auto'"
              type="button"
              class="link link-btn"
              :disabled="reviewSaving || reviewDeleting"
              @click="resetInterventionAuto"
            >
              恢复自动判断
            </button>
          </p>
          <p class="review-intervention__auto" style="margin-top: 4px">
            口径：正常逐本核对不计为干预；若你核对时未额外改字段/查证，可关闭；若做了额外处理，保持开启。
          </p>

          <label class="form-field" style="margin-top: 14px">
            <span class="form-label">核对备注 <span class="form-label__opt">可选</span></span>
            <textarea
              v-model="reviewForm.note"
              class="form-textarea"
              rows="2"
              placeholder="如：封面、版次与实物一致；或记录不一致之处"
              :disabled="reviewSaving || reviewDeleting"
            />
          </label>

          <div class="review-expected">
            <div class="review-expected__head">
              <span class="form-label">实物预期值 <span class="form-label__opt">可选，记录实物上的信息便于后续对照</span></span>
            </div>
            <div class="form-grid">
              <label class="form-field">
                <span class="form-label">预期书名</span>
                <input v-model="reviewForm.expectedTitle" class="form-input" type="text" placeholder="实物书名" :disabled="reviewSaving || reviewDeleting" />
              </label>
              <label class="form-field">
                <span class="form-label">预期作者</span>
                <input v-model="reviewForm.expectedAuthor" class="form-input" type="text" placeholder="如 李康、贺佳" :disabled="reviewSaving || reviewDeleting" />
              </label>
              <label class="form-field">
                <span class="form-label">预期出版社</span>
                <input v-model="reviewForm.expectedPublisher" class="form-input" type="text" placeholder="实物出版社" :disabled="reviewSaving || reviewDeleting" />
              </label>
              <label class="form-field">
                <span class="form-label">预期版次</span>
                <input v-model="reviewForm.expectedEdition" class="form-input" type="text" placeholder="如 第8版" :disabled="reviewSaving || reviewDeleting" />
              </label>
              <label class="form-field">
                <span class="form-label">预期出版日期</span>
                <input v-model="reviewForm.expectedPublishDate" class="form-input" type="text" placeholder="如 2024-05" :disabled="reviewSaving || reviewDeleting" />
              </label>
            </div>
          </div>

          <div v-if="reviewError" class="form-error" role="alert" style="margin-top: 12px">
            <Icon name="alert" :size="15" class="form-error__icon" />
            <span>{{ reviewError }}</span>
          </div>

          <div class="review-danger-zone">
            <template v-if="!reviewDeleteConfirm">
              <button
                type="button"
                class="btn btn--danger-outline btn--xs"
                :disabled="reviewSaving || reviewDeleting"
                @click="reviewDeleteConfirm = true"
              >
                <Icon name="trash" :size="13" />{{ isShelfMode ? '从验证中移除样本' : '删除误扫样本' }}
              </button>
              <span class="hint">{{ isShelfMode ? '仅从验证清单移除，不删除 A01 实体册与顺序' : '仅从批次移除样本，不删除书目与查询任务' }}</span>
            </template>
            <template v-else>
              <div class="review-delete-confirm">
                <p>
                  {{ liveSample.correct_version !== null ? '该样本已核对，删除后核对记录将一并移除且不可恢复。' : '确认删除这条误扫样本？' }}
                  仅移除样本关系，不删除书目、查询任务与 AI 用量记录。
                </p>
                <div class="review-delete-confirm__actions">
                  <button type="button" class="btn btn--outline btn--xs" :disabled="reviewDeleting" @click="reviewDeleteConfirm = false">
                    取消
                  </button>
                  <button type="button" class="btn btn--danger btn--xs" :disabled="reviewDeleting" @click="deleteFromReview">
                    <span v-if="reviewDeleting" class="spinner spinner--light spinner--sm" aria-hidden="true" />
                    确认删除
                  </button>
                </div>
              </div>
            </template>
          </div>
        </section>
      </template>

      <template #footer>
        <template v-if="liveSample && liveSample.status === 'pending'">
          <button type="button" class="btn btn--outline" @click="closeReview">关闭</button>
        </template>
        <template v-else>
          <button type="button" class="btn btn--outline" :disabled="reviewSaving || reviewDeleting" @click="closeReview">
            取消
          </button>
          <button
            type="button"
            class="btn btn--primary"
            :disabled="reviewSaving || reviewDeleting || !liveSample"
            @click="saveReview"
          >
            <span v-if="reviewSaving" class="spinner spinner--light spinner--sm" aria-hidden="true" />
            {{ reviewSaving ? '保存中…' : '保存核对' }}
          </button>
        </template>
      </template>
    </BaseSheet>

    <!-- 行内删除确认 -->
    <BaseSheet
      :open="deleteOpen"
      :title="isShelfMode ? '从验证中移除样本' : '删除误扫样本'"
      size="sm"
      :dismissible="!deleteBusy"
      @close="closeRowDelete"
    >
      <div v-if="deleteTarget" class="delete-body">
        <p class="delete-body__text">
          确认从本批次{{ isShelfMode ? '验证清单中移除样本' : '移除样本' }}
          <b>{{ deleteTarget.ai_title || deleteTarget.isbn13 }}</b>（{{ deleteTarget.sample_type_label }}）？
        </p>
        <p v-if="deleteTarget.correct_version !== null" class="notice notice--warn" style="margin-top: 10px">
          <Icon name="alert" :size="15" class="notice__icon" />
          <span>该样本已核对，删除后核对记录将一并移除且不可恢复。</span>
        </p>
        <p class="hint" style="margin-top: 8px">
          {{ isShelfMode
            ? '仅从验证清单移除，不删除 A01 实体册、摆放顺序、书目、查询任务与 AI 用量记录。'
            : '仅删除样本关系，不删除书目、查询任务与 AI 用量记录；对应书目仍保留在书库中。' }}
        </p>
        <div v-if="deleteError" class="form-error" role="alert" style="margin-top: 12px">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <span>{{ deleteError }}</span>
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="deleteBusy" @click="closeRowDelete">取消</button>
        <button type="button" class="btn btn--danger" :disabled="deleteBusy" @click="confirmRowDelete">
          <span v-if="deleteBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ deleteBusy ? '删除中…' : '确认删除' }}
        </button>
      </template>
    </BaseSheet>
  </div>
</template>

<style scoped>
.p0-page {
  padding-bottom: 40px;
}

.p0-loading__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 10px;
  margin-top: 10px;
}

.p0-loading__grid--4 {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.p0-empty-batch {
  padding-top: 58px;
}

/* Hero */
.p0-hero {
  padding: 15px;
  border-radius: 16px;
  background: #f4faf7;
  border: 1px solid #dcefe6;
}

.p0-hero__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.p0-hero__title-wrap {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
  /* 设置 flex-basis，避免右侧批次下拉+状态标签把标题挤成竖排 */
  flex: 1 1 240px;
}

.p0-hero__icon {
  width: 36px;
  height: 36px;
  border-radius: 10px;
  background: #e2f2eb;
  color: var(--color-green);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.p0-hero__title-text {
  min-width: 0;
}

.p0-hero__title-text h2 {
  font-size: 17px;
  font-weight: 750;
  line-height: 1.4;
  color: #143c30;
  letter-spacing: 0.1px;
}

.p0-hero__title-text p {
  margin-top: 2px;
  font-size: 11.5px;
  line-height: 1.55;
  color: #5b7c71;
}

.p0-hero__head-right {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-shrink: 0;
  flex-wrap: wrap;
}

.p0-batch-select {
  min-height: 32px;
  height: 32px;
  padding: 0 28px 0 9px;
  font-size: 12px;
  border-radius: 9px;
  border-color: #cfe3db;
  background-color: #fff;
  max-width: 190px;
  background-position: right 7px center;
}

.p0-hero__progress-row {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 14px;
}

.p0-hero__big {
  display: flex;
  align-items: baseline;
  gap: 4px;
  color: #45675b;
}

.p0-hero__big-label {
  font-size: 12px;
  margin-right: 2px;
}

.p0-hero__big b {
  font-family: var(--font-sans);
  font-size: 34px;
  font-weight: 750;
  color: var(--color-green);
  line-height: 1;
  letter-spacing: -0.5px;
}

.p0-hero__big-total {
  font-size: 14px;
  color: #5f8077;
  font-weight: 500;
}

.p0-hero__big-unit {
  font-size: 11.5px;
  color: #5f8077;
  margin-left: 1px;
}

.p0-hero__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  justify-content: flex-end;
}

.p0-chip {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 24px;
  padding: 0 7px;
  border-radius: 7px;
  background: rgba(255, 255, 255, 0.75);
  color: #4f7065;
  font-size: 11px;
  line-height: 1;
  white-space: nowrap;
}

.p0-chip b {
  color: #1f5545;
  font-weight: 650;
  font-size: 11.5px;
}

.p0-progress {
  margin-top: 10px;
  height: 8px;
  border-radius: 4px;
  background: #d9ebe3;
  overflow: hidden;
}

.p0-progress i {
  display: block;
  height: 100%;
  border-radius: 4px;
  background: var(--color-green);
  transition: width 0.35s ease;
}

.p0-hero__hint {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin-top: 9px;
  font-size: 11px;
  line-height: 1.65;
  color: #64857a;
}

.p0-hero__hint .icon {
  flex-shrink: 0;
  margin-top: 2px;
}

/* 分区 */
.p0-section {
  margin-top: 24px;
}

/* 标题不参与压缩；长提示可换行，避免中文标题被挤成竖排 */
.p0-section .section-head {
  flex-wrap: wrap;
  align-items: baseline;
}

.p0-section .section-title {
  flex-shrink: 0;
}

.p0-section .section-hint {
  flex: 1 1 200px;
  min-width: 0;
  text-align: right;
}

.p0-section__note {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin-top: 10px;
  font-size: 11px;
  line-height: 1.7;
  color: #8b948f;
}

.p0-section__note .icon {
  flex-shrink: 0;
  margin-top: 2px;
}

/* 7 类样本 */
.p0-types {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 8px;
}

.p0-type {
  padding: 11px 12px;
  border-radius: 12px;
  border: 1px solid var(--color-line);
  background: #fff;
  transition: border-color 0.16s ease, background 0.16s ease;
}

.p0-type.is-done {
  background: #f7fbf9;
  border-color: #cfe6dc;
}

.p0-type__head {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}

.p0-type__index {
  font-size: 10px;
  color: #a4aca8;
  letter-spacing: 0.4px;
  flex-shrink: 0;
}

.p0-type__label {
  flex: 1;
  min-width: 0;
  font-size: 13.5px;
  font-weight: 650;
  line-height: 1.45;
  color: var(--color-ink);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.p0-type__counts {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 12px;
  margin-top: 6px;
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.5;
}

.p0-type__counts b {
  color: var(--color-ink);
  font-weight: 650;
}

.p0-type__bar {
  margin-top: 7px;
  height: 4px;
  border-radius: 2px;
  background: var(--color-mist);
  overflow: hidden;
}

.p0-type__bar i {
  display: block;
  height: 100%;
  border-radius: 2px;
  background: var(--color-green);
  transition: width 0.35s ease;
}

.p0-type__actions {
  display: flex;
  gap: 6px;
  margin-top: 9px;
}

/* 指标 */
.p0-metrics {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.metric-card {
  padding: 12px;
  border-radius: 13px;
  border: 1px solid var(--color-line);
  background: #fff;
}

.metric-card.is-met {
  background: #f5fbf8;
  border-color: #cfe6dc;
}

.metric-card.is-unmet {
  background: #fef8f7;
  border-color: #f2d6d2;
}

.metric-card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 6px;
  min-height: 22px;
}

.metric-card__label {
  font-size: 12px;
  font-weight: 550;
  line-height: 1.45;
  color: #4f5a55;
}

.metric-card__value {
  margin-top: 8px;
  font-size: 23px;
  font-weight: 750;
  line-height: 1.25;
  letter-spacing: -0.3px;
  color: var(--color-ink);
  font-variant-numeric: tabular-nums;
  word-break: break-word;
}

.metric-card__target {
  margin-top: 4px;
  font-size: 11px;
  color: var(--color-muted);
  font-family: var(--font-mono);
}

.p0-mini {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 0 14px;
  margin-top: 12px;
  padding: 4px 12px;
  border-radius: 12px;
  background: var(--color-mist);
}

.p0-mini__item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-height: 36px;
  border-bottom: 1px solid #e4e9e7;
  font-size: 11.5px;
  line-height: 1.45;
}

.p0-mini__label {
  color: #5b6560;
}

.p0-mini__value {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--color-ink);
  white-space: nowrap;
}

.p0-dist {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px 7px;
  margin-top: 10px;
}

.p0-dist__label {
  font-size: 11px;
  color: var(--color-muted);
  margin-right: 2px;
}

.p0-dist__item {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 3px 7px;
  border-radius: 6px;
  background: var(--color-mist);
  color: #4d5852;
  font-size: 11px;
  line-height: 1.3;
}

.p0-dist__item.is-zero {
  opacity: 0.48;
}

.p0-dist__item b {
  font-weight: 650;
  color: var(--color-ink);
}

/* 结论 */
.p0-conclusion {
  margin-top: 24px;
  padding: 16px;
  border-radius: 16px;
  border: 1px solid var(--color-line);
  background: #fff;
}

.p0-conclusion--pass {
  background: #f3faf6;
  border-color: #c9e4d8;
}

.p0-conclusion--fail {
  background: #fef9f3;
  border-color: #f0e0c6;
}

.p0-conclusion--progress {
  background: var(--color-mist);
  border-color: transparent;
}

.p0-conclusion__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
}

.p0-conclusion__title-wrap {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  min-width: 0;
}

.p0-conclusion__icon {
  width: 38px;
  height: 38px;
  border-radius: 11px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  background: #fff;
  color: var(--color-green);
  border: 1px solid rgba(9, 115, 79, 0.14);
}

.p0-conclusion--progress .p0-conclusion__icon {
  color: #4f5a55;
  border-color: var(--color-line);
}

.p0-conclusion--fail .p0-conclusion__icon {
  color: var(--color-warn);
  border-color: #eeddbf;
}

.p0-conclusion__eyebrow {
  font-size: 10px;
  letter-spacing: 1.4px;
  color: #7c8983;
  font-weight: 600;
}

.p0-conclusion__title {
  margin-top: 2px;
  font-size: 18px;
  font-weight: 750;
  line-height: 1.4;
  letter-spacing: 0.05px;
  color: var(--color-ink);
  text-wrap: balance;
}

.p0-conclusion__summary {
  margin-top: 10px;
  font-size: 13.5px;
  line-height: 1.75;
  color: #3e4843;
}

.p0-criteria {
  margin-top: 12px;
  border-top: 1px solid rgba(23, 27, 25, 0.08);
}

.p0-criterion {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px 8px;
  min-height: 44px;
  padding: 8px 0;
  border-bottom: 1px solid rgba(23, 27, 25, 0.07);
  font-size: 12.5px;
  line-height: 1.5;
}

.p0-criterion:last-child {
  border-bottom: 0;
}

.p0-criterion__check {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  background: #e9edeb;
  color: #7c8681;
}

.p0-criterion__check.is-green {
  background: var(--color-green-soft);
  color: var(--color-green);
}

.p0-criterion__check.is-danger {
  background: var(--color-danger-soft);
  color: var(--color-danger);
}

.p0-criterion__label {
  font-weight: 600;
  color: var(--color-ink);
  min-width: 96px;
}

.p0-criterion__target {
  font-size: 11.5px;
  color: var(--color-muted);
  font-family: var(--font-mono);
}

.p0-criterion__actual {
  margin-left: auto;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--color-ink);
  white-space: nowrap;
}

.p0-conclusion__isbn {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 12px;
  padding: 9px 11px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.74);
  border: 1px solid rgba(23, 27, 25, 0.06);
  font-size: 12.5px;
}

.p0-conclusion--progress .p0-conclusion__isbn {
  background: #fff;
}

.p0-conclusion__isbn-label {
  color: var(--color-muted);
  font-size: 11.5px;
}

.p0-conclusion__isbn-value {
  font-weight: 650;
  color: var(--color-ink);
}

.p0-conclusion__recommend {
  margin-top: 10px;
  font-size: 13px;
  line-height: 1.75;
  color: #3f4a45;
}

.p0-conclusion__note {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin-top: 10px;
  font-size: 11px;
  line-height: 1.65;
  color: #7d8782;
}

.p0-conclusion__note .icon {
  flex-shrink: 0;
  margin-top: 2px;
}

.p0-export {
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px dashed rgba(23, 27, 25, 0.12);
}

.p0-export__text {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.p0-export__title {
  font-size: 13px;
  font-weight: 650;
  color: var(--color-ink);
}

.p0-export__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

/* 样本列表 */
.p0-filter-tabs {
  display: flex;
  gap: 6px;
  overflow-x: auto;
  padding-bottom: 4px;
  margin-bottom: 8px;
  scrollbar-width: none;
}

.p0-filter-tabs::-webkit-scrollbar {
  display: none;
}

.p0-filter-tab {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 34px;
  padding: 0 10px;
  border-radius: 9px;
  background: var(--color-mist);
  color: #535954;
  font-size: 12.5px;
  transition: background 0.16s ease, color 0.16s ease;
}

.p0-filter-tab:hover {
  color: var(--color-ink);
}

.p0-filter-tab.is-active {
  background: var(--color-green-soft);
  color: var(--color-green);
  font-weight: 650;
}

.p0-filter-tab__count {
  font-size: 10.5px;
  opacity: 0.72;
}

.sample-list {
  display: flex;
  flex-direction: column;
  border-top: 1px solid var(--color-line);
}

.sample-row {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  padding: 12px 4px;
  margin: 0 -4px;
  border-bottom: 1px solid var(--color-line);
  border-radius: 8px;
  cursor: pointer;
  transition: background 0.16s ease;
}

.sample-row:hover {
  background: #fafbfa;
}

.sample-row.is-pending {
  background: #fcfdfc;
}

.sample-row__main {
  flex: 1;
  min-width: 0;
}

.sample-row__title-line {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  min-width: 0;
}

.sample-row__title {
  font-size: 14px;
  font-weight: 650;
  line-height: 1.45;
  letter-spacing: 0.05px;
  color: var(--color-ink);
  max-width: 100%;
}

.sample-badge {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  height: 20px;
  padding: 0 5px;
  border-radius: 5px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1;
  flex-shrink: 0;
}

.sample-badge--ok {
  background: var(--color-green-soft);
  color: var(--color-green);
}

.sample-badge--bad {
  background: var(--color-danger-soft);
  color: var(--color-danger);
}

.sample-badge--warn {
  background: var(--color-warn-soft);
  color: var(--color-warn);
}

.sample-row__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 2px 5px;
  margin-top: 3px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--color-muted);
}

.sample-row__meta .mono {
  font-size: 10.5px;
  color: #5b6560;
}

.sample-row__dot {
  color: #c2c9c5;
}

.sample-row__foot {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 3px 9px;
  margin-top: 5px;
  font-size: 10.5px;
  line-height: 1.5;
  color: #8f9893;
}

.sample-row__verified {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  color: var(--color-green);
}

.sample-row__waiting {
  color: #8f9893;
}

.sample-row__failed {
  color: var(--color-danger);
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.sample-row__cost {
  color: #9aa39e;
  font-family: var(--font-mono);
  font-size: 10px;
}

.sample-row__side {
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 7px;
}

.sample-row__actions {
  display: flex;
  align-items: center;
  gap: 2px;
}

.sample-review-btn {
  min-height: 30px;
  padding: 0 10px;
}

.sample-delete-btn {
  width: 30px;
  height: 30px;
  color: #9aa39e;
}

.sample-delete-btn:hover {
  color: var(--color-danger);
  background: var(--color-danger-soft);
}

.p0-foot-note {
  margin-top: 14px;
  font-size: 10.5px;
  line-height: 1.7;
  color: #98a19c;
}

/* 手动添加 */
.manual-add__input {
  font-size: 16px;
  letter-spacing: 0.4px;
}

/* 核对弹层 */
.review-wait {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 7px;
  padding: 18px 2px 6px;
}

.review-wait__title {
  font-size: 15px;
  font-weight: 650;
  color: var(--color-ink);
  margin-top: 4px;
}

.review-wait__info {
  width: 100%;
  margin-top: 10px;
  text-align: left;
  border-top: 1px solid var(--color-line);
}

.review-section {
  padding: 14px 0;
  border-bottom: 1px solid var(--color-line);
}

.review-section:first-of-type {
  padding-top: 2px;
}

.review-section:last-of-type {
  border-bottom: 0;
}

.review-section__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 9px;
}

.review-section__title {
  font-size: 14px;
  font-weight: 700;
  line-height: 1.4;
  color: var(--color-ink);
}

.review-book {
  display: flex;
  align-items: flex-start;
  gap: 13px;
}

.review-book__cover {
  flex: 0 0 82px;
  width: 82px;
}

.review-detail-link {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-top: 9px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--color-green, #09734f);
  text-decoration: none;
}

.review-detail-link:hover {
  text-decoration: underline;
}

.review-book__fields {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 0;
}

.review-field {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 4px 0;
  border-bottom: 1px dashed var(--color-line);
  font-size: 13px;
  line-height: 1.55;
}

.review-field:last-child {
  border-bottom: 0;
}

.review-field__label {
  flex: 0 0 56px;
  color: var(--color-muted);
  font-size: 12px;
  line-height: 1.65;
}

.review-field__value {
  flex: 1;
  min-width: 0;
  color: var(--color-ink);
  font-weight: 550;
  word-break: break-word;
}

.review-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 10px;
}

.review-conflict {
  margin-top: 5px;
  font-size: 12px;
  line-height: 1.65;
  word-break: break-word;
}

.review-conflict__sources {
  color: #7a5b1e;
}

.review-ok-line {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--color-green);
  line-height: 1.5;
}

.review-sources {
  display: flex;
  flex-direction: column;
  gap: 7px;
  align-items: flex-start;
}

.review-source {
  width: 100%;
  padding: 9px 10px;
  border-radius: 10px;
  background: var(--color-mist);
}

.review-source__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
}

.review-source__link {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  margin-left: auto;
  font-size: 11.5px;
  min-width: 0;
  overflow-wrap: anywhere;
}

.review-source__quote {
  margin: 6px 0 0;
  padding-left: 8px;
  border-left: 2px solid #d5ddd8;
  font-size: 11.5px;
  line-height: 1.65;
  color: #4e5954;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
}

.review-assets {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 9px;
}

.review-asset {
  padding: 10px 11px;
  border-radius: 11px;
  background: var(--color-mist);
}

.review-asset__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 5px;
}

.review-asset__label {
  font-size: 12.5px;
  font-weight: 650;
  color: var(--color-ink);
}

.review-toc {
  margin: 4px 0 6px;
  padding-left: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.review-toc li {
  font-size: 11.5px;
  line-height: 1.55;
  color: #4e5954;
}

.review-toc li.is-l2 {
  padding-left: 12px;
  color: #6a746f;
}

.check-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 30px;
  padding: 3px 4px;
  margin-top: 4px;
  font-size: 11.5px;
  color: #4f5a55;
  line-height: 1.4;
  text-align: left;
}

.check-toggle__box {
  width: 16px;
  height: 16px;
  border-radius: 5px;
  border: 1px solid var(--color-outline);
  background: #fff;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: #fff;
  flex-shrink: 0;
  transition: background 0.16s ease, border-color 0.16s ease;
}

.check-toggle.is-on .check-toggle__box {
  background: var(--color-green);
  border-color: var(--color-green);
}

.review-verify {
  padding-bottom: 4px;
}

.verify-choices {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 8px;
}

.verify-choice {
  display: flex;
  align-items: flex-start;
  gap: 9px;
  padding: 11px 12px;
  border-radius: 12px;
  border: 1px solid var(--color-outline);
  background: #fff;
  text-align: left;
  transition: border-color 0.16s ease, background 0.16s ease, box-shadow 0.16s ease;
}

.verify-choice:hover:not(:disabled) {
  background: var(--color-mist);
}

.verify-choice .icon {
  flex-shrink: 0;
  margin-top: 1px;
  color: #8a938e;
}

.verify-choice__text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.verify-choice__text b {
  font-size: 13.5px;
  font-weight: 650;
  line-height: 1.4;
  color: var(--color-ink);
}

.verify-choice__text small {
  font-size: 11px;
  line-height: 1.5;
  color: var(--color-muted);
}

.verify-choice--ok.is-on {
  background: #f2faf6;
  border-color: var(--color-green);
  box-shadow: 0 0 0 2px rgba(9, 115, 79, 0.1);
}

.verify-choice--ok.is-on .icon,
.verify-choice--ok.is-on .verify-choice__text b {
  color: var(--color-green);
}

.verify-choice--bad.is-on {
  background: var(--color-danger-soft);
  border-color: var(--color-danger);
  box-shadow: 0 0 0 2px rgba(180, 35, 24, 0.08);
}

.verify-choice--bad.is-on .icon,
.verify-choice--bad.is-on .verify-choice__text b {
  color: var(--color-danger);
}

.review-verify__hint {
  margin-top: 8px;
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--color-muted);
}

.review-intervention {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 11px;
  background: var(--color-mist);
}

.review-intervention__text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.review-intervention__label {
  font-size: 13px;
  font-weight: 600;
  color: var(--color-ink);
  line-height: 1.45;
}

.review-intervention__auto {
  margin-top: 6px;
  font-size: 11px;
  line-height: 1.65;
  color: var(--color-muted);
}

.review-expected {
  margin-top: 12px;
  padding: 11px 12px;
  border-radius: 11px;
  background: var(--color-mist);
}

.review-expected__head {
  margin-bottom: 8px;
}

.review-expected .form-field {
  margin-bottom: 10px;
}

.review-expected .form-input {
  min-height: 40px;
  padding: 8px 10px;
  font-size: 13px;
  background: #fff;
}

.review-danger-zone {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 9px;
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px dashed var(--color-line);
}

.review-delete-confirm {
  width: 100%;
  padding: 10px 11px;
  border-radius: 10px;
  background: var(--color-danger-soft);
  color: #8f1d14;
  font-size: 12px;
  line-height: 1.65;
}

.review-delete-confirm__actions {
  display: flex;
  gap: 7px;
  margin-top: 8px;
}

.delete-body__text {
  font-size: 14px;
  line-height: 1.7;
  color: var(--color-ink);
}

/* 通用：开关（与 Me 页一致的视觉） */
.switch-btn {
  position: relative;
  width: 40px;
  height: 24px;
  border-radius: 12px;
  background: #d9dfdc;
  flex-shrink: 0;
  transition: background 0.16s ease;
}

.switch-btn.is-on {
  background: var(--color-green);
}

.switch-btn__thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 1px 3px rgba(8, 26, 19, 0.22);
  transition: transform 0.16s ease;
}

.switch-btn.is-on .switch-btn__thumb {
  transform: translateX(16px);
}

@media (min-width: 640px) {
  .p0-types {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 9px;
  }

  .p0-metrics {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }

  .p0-mini {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  .p0-export {
    flex-direction: row;
    align-items: center;
    justify-content: space-between;
  }

  .verify-choices {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .review-assets {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (min-width: 768px) {
  .p0-hero {
    padding: 18px 20px;
  }

  .p0-conclusion {
    padding: 20px;
  }

  .p0-mini {
    grid-template-columns: repeat(5, minmax(0, 1fr));
  }
}

@media (min-width: 1024px) {
  .p0-hero__title-text h2 {
    font-size: 18px;
  }
}
</style>
