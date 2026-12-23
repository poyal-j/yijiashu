<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { RouterLink } from 'vue-router'
import BaseSheet from '../components/BaseSheet.vue'
import BookCover from '../components/BookCover.vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatusPill from '../components/StatusPill.vue'
import {
  ApiError,
  convertWishlistItem,
  createWishlistItem,
  decideKeyCandidate,
  deleteWishlistItem,
  feedbackRecommendation,
  generateResearchReport,
  getAiSettings,
  getDiscoverOverview,
  getKeyCandidates,
  getResearchReport,
  getShelves,
  getWishlist,
  updateWishlistItem,
} from '../api'
import type {
  AiSettings,
  DiscoverKeyCandidate,
  DiscoverOverview,
  DiscoverRecommendation,
  ResearchReportDetail,
  ResearchReportSummary,
  Shelf,
  WishlistConvertResponse,
  WishlistItem,
} from '../types'
import { formatDate, formatDateTime } from '../utils'
import { showToast, toastError } from '../toast'

/**
 * V1.1 发现页：
 * - 月度调研（手动生成 + 自动月报历史；失败/空结果明确展示；不编造推荐）；
 * - 推荐反馈（想买 / 忽略）与想买清单；
 * - AI 重点候选（只提案，人工确认后才设为重点）。
 */

const loading = ref(true)
const loadError = ref('')
const overview = ref<DiscoverOverview | null>(null)
const ai = ref<AiSettings | null>(null)
const report = ref<ResearchReportDetail | null>(null)
const selectedReportId = ref<number | null>(null)
const reportLoading = ref(false)
const activeTab = ref<'report' | 'candidates' | 'wishlist'>('report')
const typeFilter = ref('all')
const wishFilter = ref<'all' | 'wanted' | 'purchased'>('all')

const wishlist = ref<WishlistItem[]>([])
const wishlistCounts = ref<Record<string, number>>({ wanted: 0, purchased: 0 })
const candidates = ref<DiscoverKeyCandidate[]>([])
const candidateCounts = ref<Record<string, number>>({ pending: 0, keyed: 0, dismissed: 0 })

const busyRec = ref<number | null>(null)
const busyCandidate = ref<number | null>(null)
const busyWish = ref<number | null>(null)

const TYPE_FILTERS: { key: string; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'new_edition', label: '新版 / 修订版' },
  { key: 'author_new_work', label: '作者新作' },
  { key: 'subject_new_book', label: '主题新书' },
  { key: 'series_new_volume', label: '丛书补全' },
  { key: 'ebook_available', label: '电子版线索' },
]

const DROP_LABELS: Record<string, string> = {
  missing_source: '缺少来源',
  invalid_source: '来源链接无效',
  already_in_catalog: '已在馆藏',
  duplicate_in_report: '报告内重复',
  already_recommended: '近 6 个月已推荐',
  in_wishlist: '已在想买清单',
  ebook_already_have: '已有电子版',
  ebook_no_related_edition: '未关联馆藏',
  missing_reason: '缺少推荐理由',
  missing_title: '缺少书名',
  invalid_type: '推荐类型无效',
  invalid_item: '条目格式无效',
  over_limit: '超出条数上限',
  candidate_already_key: '候选已是重点',
  candidate_not_in_shortlist: '候选不在重点关联池',
  candidate_edition_not_found: '候选书目不存在',
  candidate_duplicate_candidate: '候选重复',
  candidate_missing_source: '候选缺少来源',
  candidate_invalid_source: '候选来源无效',
  candidate_missing_reason: '候选缺少理由',
  candidate_over_limit: '候选超出上限',
}

const currentSummary = computed<ResearchReportSummary | null>(() => report.value?.report ?? null)
const recs = computed<DiscoverRecommendation[]>(() => report.value?.recommendations ?? [])
const recCount = computed(() => recs.value.length)
const wantedCount = computed(() => Number(wishlistCounts.value.wanted ?? 0))
const purchasedCount = computed(() => Number(wishlistCounts.value.purchased ?? 0))
const pendingCandidateCount = computed(() =>
  Number(candidateCounts.value.pending ?? overview.value?.pending_key_candidates ?? 0),
)
const totalWishCount = computed(() => wantedCount.value + purchasedCount.value)
const monthly = computed(() => overview.value?.monthly ?? null)
const monthlyBudget = computed(() => Number(ai.value?.monthly_budget_cny ?? monthly.value?.monthly_budget_cny ?? 0))
const monthlySpent = computed(() => Number(ai.value?.monthly_spent_cny ?? monthly.value?.monthly_spent_cny ?? 0))
const monthlyPaused = computed(() => Boolean(ai.value?.budget_paused.monthly ?? monthly.value?.budget_paused))
const monthlyPercent = computed(() => {
  if (monthlyBudget.value <= 0) return monthlySpent.value > 0 ? 100 : 0
  return Math.min(100, (monthlySpent.value / monthlyBudget.value) * 100)
})
const researchEnabled = computed(() => ai.value?.research_enabled ?? monthly.value?.research_enabled ?? true)
const researchDay = computed(() => ai.value?.research_day ?? monthly.value?.research_day ?? 1)
const researchHour = computed(() => ai.value?.research_hour ?? monthly.value?.research_hour ?? 2)
const researchFocuses = computed(() => ai.value?.research_focuses ?? monthly.value?.research_focuses ?? [])
const nextAutoText = computed(() => {
  if (!researchEnabled.value) return '自动月报已关闭'
  return `每月 ${researchDay.value} 日 ${String(researchHour.value).padStart(2, '0')}:00 自动生成`
})

const filteredRecs = computed(() =>
  typeFilter.value === 'all' ? recs.value : recs.value.filter((item) => item.type === typeFilter.value),
)
const typeCounts = computed<Record<string, number>>(() => {
  const counts: Record<string, number> = { all: recs.value.length }
  for (const item of recs.value) counts[item.type] = (counts[item.type] ?? 0) + 1
  return counts
})
const droppedEntries = computed<{ key: string; label: string; count: number }[]>(() => {
  const dropped = currentSummary.value?.counts?.dropped ?? {}
  return Object.entries(dropped)
    .filter(([, count]) => Number(count) > 0)
    .map(([key, count]) => ({ key, label: DROP_LABELS[key] ?? key, count: Number(count) }))
    .sort((a, b) => b.count - a.count)
})
const failedMessage = computed(() => currentSummary.value?.error || '月报生成失败，请稍后重试')
const retryHint = computed(() => {
  const summary = currentSummary.value
  if (!summary || summary.status !== 'failed') return ''
  const attempts = summary.attempt_count ?? 1
  const maxAttempts = summary.max_attempts ?? 1
  if (attempts < maxAttempts) {
    return summary.next_retry_at
      ? `已失败 ${attempts}/${maxAttempts} 次；将于 ${formatDateTime(summary.next_retry_at)} 自动重试（最多尝试 ${maxAttempts} 次，重试不受配置日期限制）。`
      : `已失败 ${attempts}/${maxAttempts} 次，等待自动重试。`
  }
  if (summary.failure_notified_at) {
    if (summary.notify_error) {
      return `已连续失败 ${attempts} 次（达到上限），已停止自动重试；邮件通知未发送：${summary.notify_error}。请到「我的 → AI 服务与用量」检查 SMTP 配置后手动重试。`
    }
    return `已连续失败 ${attempts} 次（达到上限），已停止自动重试；已发送邮件通知，请排查后手动重试。`
  }
  return `已连续失败 ${attempts} 次（达到上限），已停止自动重试；请排查后手动重试。`
})
const reportPeriodLabel = computed(() => {
  const period = currentSummary.value?.period
  if (!period) return '本月'
  const [year, month] = period.split('-')
  return `${year} 年 ${Number(month)} 月`
})

const filteredWishlist = computed(() => {
  if (wishFilter.value === 'all') return wishlist.value
  return wishlist.value.filter((item) => item.status === wishFilter.value)
})
const pendingCandidates = computed(() => candidates.value.filter((item) => item.status === 'pending'))
const decidedCandidates = computed(() => candidates.value.filter((item) => item.status !== 'pending'))

const canGenerate = computed(
  () => Boolean(ai.value?.api_key_configured) && !monthlyPaused.value && !generating.value,
)
const generateBlockReason = computed(() => {
  if (!ai.value) return '正在读取 AI 配置，请稍候'
  if (!ai.value.api_key_configured) return '尚未配置图书工具独立 API Key，请先到「我的 → AI 服务与用量」配置。'
  if (monthlyPaused.value) return '月度预算已用尽，请到「我的 → AI 服务与用量」提高月度预算，或等待下月重置。'
  return ''
})

/* ------------------------------ 生成月报 ------------------------------ */
const genOpen = ref(false)
const generating = ref(false)
const genError = ref('')

async function openGenerate(): Promise<void> {
  if (generating.value) return
  genError.value = ''
  genOpen.value = true
  try {
    const latest = await getAiSettings()
    ai.value = latest
  } catch {
    // 已有 ai 时忽略刷新失败；确认时会由后端再次校验
  }
}

function onGenClose(): void {
  if (generating.value) return
  genOpen.value = false
  genError.value = ''
}

async function confirmGenerate(): Promise<void> {
  if (generating.value || !canGenerate.value) return
  generating.value = true
  genError.value = ''
  try {
    const detail = await generateResearchReport(true)
    report.value = detail
    selectedReportId.value = detail.report.id
    activeTab.value = 'report'
    typeFilter.value = 'all'
    genOpen.value = false
    await refreshAll(true)
    if (detail.report.status === 'failed') {
      showToast(detail.report.error || '月报生成失败，请查看原因', 'error')
    } else if (detail.report.status === 'empty') {
      showToast('月报已生成，本期没有可靠的新增推荐', 'info')
    } else {
      showToast(`月报已生成：${detail.recommendations.length} 条推荐、${detail.key_candidates.length} 个重点候选`, 'success')
    }
  } catch (err) {
    genError.value = errorMessageOf(err, '生成月报失败，请稍后重试')
    if (err instanceof ApiError && ['RESEARCH_RUNNING', 'RESEARCH_ALREADY_DONE'].includes(err.code)) {
      await refreshAll(true)
    }
  } finally {
    generating.value = false
  }
}

/* ------------------------------ 数据加载 ------------------------------ */
function applyDiscoverData(
  ov: DiscoverOverview,
  wl: { items: WishlistItem[]; counts: Record<string, number> },
  kc: { items: DiscoverKeyCandidate[]; counts: Record<string, number> },
  aiData: AiSettings,
): void {
  overview.value = ov
  ai.value = aiData
  wishlist.value = wl.items
  wishlistCounts.value = { wanted: 0, purchased: 0, ...wl.counts }
  candidates.value = kc.items
  candidateCounts.value = { pending: 0, keyed: 0, dismissed: 0, ...kc.counts }
}

async function refreshAll(preserveReport = false): Promise<void> {
  const [ov, wl, kc, aiData] = await Promise.all([
    getDiscoverOverview(),
    getWishlist(),
    getKeyCandidates(),
    getAiSettings(),
  ])
  const previousId = selectedReportId.value
  applyDiscoverData(ov, wl, kc, aiData)
  if (preserveReport && previousId) {
    selectedReportId.value = previousId
    try {
      report.value = await getResearchReport(previousId)
    } catch {
      report.value = ov.report
      selectedReportId.value = ov.report?.report.id ?? null
    }
  } else {
    report.value = ov.report
    selectedReportId.value = ov.report?.report.id ?? null
    typeFilter.value = 'all'
  }
}

async function loadAll(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    await refreshAll(false)
  } catch (err) {
    loadError.value = errorMessageOf(err, '发现页加载失败，请稍后重试')
  } finally {
    loading.value = false
  }
}

async function selectReport(id: number): Promise<void> {
  if (reportLoading.value || selectedReportId.value === id) return
  reportLoading.value = true
  typeFilter.value = 'all'
  try {
    report.value = await getResearchReport(id)
    selectedReportId.value = id
  } catch (err) {
    toastError(err, '月报加载失败')
  } finally {
    reportLoading.value = false
  }
}

/* ------------------------------ 推荐反馈 ------------------------------ */
async function onFeedback(rec: DiscoverRecommendation, decision: 'want' | 'ignore'): Promise<void> {
  if (busyRec.value !== null) return
  busyRec.value = rec.id
  try {
    await feedbackRecommendation(rec.id, decision)
    await refreshAll(true)
    if (decision === 'want') {
      showToast(
        rec.status === 'active' ? '已加入想买清单' : '已重新加入想买清单',
        'success',
      )
    } else {
      showToast('已忽略该推荐', 'info')
    }
  } catch (err) {
    toastError(err, '操作失败，请稍后重试')
  } finally {
    busyRec.value = null
  }
}

/* ------------------------------ 重点候选 ------------------------------ */
async function onDecideCandidate(candidate: DiscoverKeyCandidate, decision: 'key' | 'dismiss'): Promise<void> {
  if (busyCandidate.value !== null) return
  busyCandidate.value = candidate.id
  try {
    await decideKeyCandidate(candidate.id, decision)
    await refreshAll(true)
    if (decision === 'key') {
      showToast(`已将《${candidate.edition?.title ?? '该书'}》设为重点（来源：AI 候选）`, 'success')
    } else {
      showToast('已忽略该重点候选', 'info')
    }
  } catch (err) {
    toastError(err, '处理候选失败，请稍后重试')
  } finally {
    busyCandidate.value = null
  }
}

/* ------------------------------ 想买清单 ------------------------------ */
const wishSheetOpen = ref(false)
const wishSaving = ref(false)
const wishError = ref('')
const wishForm = reactive({ title: '', authors: '', publisher: '', isbn13: '', sourceUrl: '', note: '' })

function openWishSheet(): void {
  wishError.value = ''
  wishForm.title = ''
  wishForm.authors = ''
  wishForm.publisher = ''
  wishForm.isbn13 = ''
  wishForm.sourceUrl = ''
  wishForm.note = ''
  wishSheetOpen.value = true
}

function onWishClose(): void {
  if (wishSaving.value) return
  wishSheetOpen.value = false
}

async function submitWish(): Promise<void> {
  if (wishSaving.value) return
  wishError.value = ''
  const title = wishForm.title.trim()
  if (!title) {
    wishError.value = '请填写想买的书名'
    return
  }
  const payload: {
    title: string
    authors?: string[]
    publisher?: string
    isbn13?: string
    source_url?: string
    note?: string
  } = { title }
  const authors = wishForm.authors
    .split(/[、,，;；\n]+/)
    .map((item) => item.trim())
    .filter(Boolean)
  if (authors.length) payload.authors = authors
  if (wishForm.publisher.trim()) payload.publisher = wishForm.publisher.trim()
  if (wishForm.isbn13.trim()) payload.isbn13 = wishForm.isbn13.trim()
  if (wishForm.sourceUrl.trim()) payload.source_url = wishForm.sourceUrl.trim()
  if (wishForm.note.trim()) payload.note = wishForm.note.trim()
  wishSaving.value = true
  try {
    const res = await createWishlistItem(payload)
    wishSheetOpen.value = false
    await refreshAll(true)
    activeTab.value = 'wishlist'
    wishFilter.value = 'all'
    showToast(res.created ? '已加入想买清单' : '该书已在想买清单中', res.created ? 'success' : 'info')
  } catch (err) {
    wishError.value = errorMessageOf(err, '保存失败，请稍后重试')
  } finally {
    wishSaving.value = false
  }
}

async function toggleWishStatus(item: WishlistItem): Promise<void> {
  if (busyWish.value !== null) return
  busyWish.value = item.id
  try {
    const next = item.status === 'purchased' ? 'wanted' : 'purchased'
    await updateWishlistItem(item.id, { status: next })
    await refreshAll(true)
    showToast(next === 'purchased' ? '已标记为已购买' : '已改回「想买」', 'success')
  } catch (err) {
    toastError(err, '更新失败，请稍后重试')
  } finally {
    busyWish.value = null
  }
}

const noteSheetOpen = ref(false)
const noteSaving = ref(false)
const noteError = ref('')
const noteEditing = ref<WishlistItem | null>(null)
const noteText = ref('')

function openNoteSheet(item: WishlistItem): void {
  noteEditing.value = item
  noteText.value = item.note ?? ''
  noteError.value = ''
  noteSheetOpen.value = true
}

function onNoteClose(): void {
  if (noteSaving.value) return
  noteSheetOpen.value = false
  noteEditing.value = null
}

async function saveNote(): Promise<void> {
  const target = noteEditing.value
  if (!target || noteSaving.value) return
  noteSaving.value = true
  noteError.value = ''
  try {
    await updateWishlistItem(target.id, { note: noteText.value.trim() })
    noteSheetOpen.value = false
    noteEditing.value = null
    await refreshAll(true)
    showToast('备注已保存', 'success')
  } catch (err) {
    noteError.value = errorMessageOf(err, '备注保存失败，请稍后重试')
  } finally {
    noteSaving.value = false
  }
}

/* ------------------------------ 已购转馆藏 ------------------------------ */
const convertOpen = ref(false)
const convertTarget = ref<WishlistItem | null>(null)
const convertShelves = ref<Shelf[]>([])
const convertShelf = ref('')
const convertLoading = ref(false)
const convertSaving = ref(false)
const convertError = ref('')
const convertResult = ref<WishlistConvertResponse | null>(null)

const convertLevels = computed(() => {
  const levels: { code: string; label: string; count: number }[] = []
  for (const shelf of convertShelves.value) {
    for (const level of shelf.levels ?? []) {
      levels.push({ code: level.code, label: `${level.code} 层 · ${shelf.name}（${level.book_count} 册）`, count: level.book_count })
    }
  }
  return levels
})

async function openConvertSheet(item: WishlistItem): Promise<void> {
  convertTarget.value = item
  convertResult.value = null
  convertError.value = ''
  convertShelf.value = ''
  convertOpen.value = true
  convertLoading.value = true
  try {
    const res = await getShelves()
    convertShelves.value = res.items
    if (res.items.length && res.items[0].levels?.length) {
      convertShelf.value = res.items[0].levels[0].code
    }
  } catch (err) {
    convertError.value = errorMessageOf(err, '架位加载失败，请稍后重试')
  } finally {
    convertLoading.value = false
  }
}

function onConvertClose(): void {
  if (convertSaving.value) return
  convertOpen.value = false
  convertTarget.value = null
  convertResult.value = null
  convertError.value = ''
}

async function confirmConvert(): Promise<void> {
  const target = convertTarget.value
  if (!target || convertSaving.value) return
  convertSaving.value = true
  convertError.value = ''
  try {
    const res = await convertWishlistItem(target.id, convertShelf.value || null)
    convertResult.value = res
    await refreshAll(true)
    if (res.duplicate) {
      showToast('该书已转过馆藏，已打开关联书目', 'info')
    } else if (res.linked_existing) {
      showToast(res.copy ? '已关联已有书目并追加一册到架位' : '已关联馆藏已有书目', 'success')
    } else {
      showToast(res.copy ? '已新建书目并入库到架位' : '已新建书目（暂不入架）', 'success')
    }
  } catch (err) {
    convertError.value = errorMessageOf(err, '转馆藏失败，请稍后重试')
  } finally {
    convertSaving.value = false
  }
}

const deleteTarget = ref<WishlistItem | null>(null)
const deleteSaving = ref(false)
const deleteError = ref('')

function askDeleteWish(item: WishlistItem): void {
  deleteTarget.value = item
  deleteError.value = ''
}

function onDeleteClose(): void {
  if (deleteSaving.value) return
  deleteTarget.value = null
  deleteError.value = ''
}

async function confirmDeleteWish(): Promise<void> {
  const target = deleteTarget.value
  if (!target || deleteSaving.value) return
  deleteSaving.value = true
  deleteError.value = ''
  try {
    await deleteWishlistItem(target.id)
    deleteTarget.value = null
    await refreshAll(true)
    showToast('已从想买清单移除', 'success')
  } catch (err) {
    deleteError.value = errorMessageOf(err, '移除失败，请稍后重试')
  } finally {
    deleteSaving.value = false
  }
}

/* ------------------------------ 小工具 ------------------------------ */
function errorMessageOf(err: unknown, fallback = '操作失败，请稍后重试'): string {
  if (err instanceof ApiError) return err.message || fallback
  if (err instanceof Error && err.message) return err.message
  return fallback
}

function formatCny(value: number | null | undefined, digits = 2): string {
  const n = Number(value ?? 0)
  if (!Number.isFinite(n)) return '¥0.00'
  return `¥${n.toFixed(digits)}`
}

function priorityLabel(priority: number): string {
  if (priority === 1) return '优先关注'
  if (priority === 3) return '普通'
  return '推荐'
}

function priorityClass(priority: number): string {
  if (priority === 1) return 'is-high'
  if (priority === 3) return 'is-low'
  return 'is-normal'
}

function dateOnly(iso: string | null | undefined): string {
  if (!iso) return '—'
  return formatDate(iso)
}

function sourceHost(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return url
  }
}

function typeTone(type: string): 'green' | 'ink' | 'muted' | 'warn' {
  if (type === 'new_edition') return 'green'
  if (type === 'author_new_work') return 'ink'
  if (type === 'ebook_available') return 'warn'
  return 'muted'
}

function reportStatusTone(status: string): 'green' | 'muted' | 'warn' | 'danger' {
  if (status === 'succeeded') return 'green'
  if (status === 'empty') return 'muted'
  if (status === 'failed') return 'danger'
  return 'warn'
}

function candidateStatusTone(status: string): 'green' | 'muted' | 'warn' {
  if (status === 'keyed') return 'green'
  if (status === 'dismissed') return 'muted'
  return 'warn'
}

function setTab(tab: 'report' | 'candidates' | 'wishlist'): void {
  activeTab.value = tab
}

onMounted(() => {
  void loadAll()
})
</script>

<template>
  <div class="page discover-page">
    <PageHeader title="发现">
      <template #right>
        <button type="button" class="btn btn--primary btn--sm" data-generate-report @click="openGenerate">
          <Icon name="spark" :size="15" />生成月报
        </button>
      </template>
    </PageHeader>

    <!-- 首次加载 -->
    <div v-if="loading" class="loading-block discover-loading">
      <span class="spinner" aria-hidden="true" />正在读取月报与想买清单…
    </div>

    <!-- 加载失败 -->
    <section v-else-if="loadError" class="discover-error" role="alert">
      <Icon name="alert" :size="20" class="discover-error__icon" />
      <div>
        <p class="discover-error__title">发现页加载失败</p>
        <p class="discover-error__desc">{{ loadError }}</p>
      </div>
      <button type="button" class="btn btn--outline btn--sm" @click="loadAll">
        <Icon name="refresh" :size="14" />重试
      </button>
    </section>

    <template v-else>
      <!-- 概览 -->
      <section class="discover-hero" aria-label="本月发现概览">
        <div class="discover-hero__main">
          <span class="discover-hero__eyebrow">MONTHLY DISCOVERY</span>
          <h2 class="discover-hero__title">{{ reportPeriodLabel }} · 新书与馆藏线索</h2>
          <p class="discover-hero__desc">
            每月由 AI 联网检索、经来源与馆藏校验后生成；每条推荐都可追溯来源。
            AI 只提出重点候选，<b>不会自动改变星标</b>。
          </p>
          <div class="discover-hero__meta">
            <span><Icon name="clock" :size="14" />{{ nextAutoText }}</span>
            <RouterLink to="/me" class="discover-link">调研设置</RouterLink>
          </div>
        </div>
        <div class="discover-hero__stats">
          <div class="hero-stat">
            <span class="hero-stat__label">推荐</span>
            <strong class="hero-stat__value">{{ recCount }}</strong>
          </div>
          <div class="hero-stat">
            <span class="hero-stat__label">重点候选</span>
            <strong class="hero-stat__value">{{ pendingCandidateCount }}</strong>
          </div>
          <div class="hero-stat">
            <span class="hero-stat__label">想买</span>
            <strong class="hero-stat__value">{{ wantedCount }}</strong>
          </div>
        </div>
      </section>

      <section class="discover-budget" aria-label="月度预算">
        <div class="discover-budget__row">
          <span class="discover-budget__label">月度预算（估算）</span>
          <span class="discover-budget__value mono">{{ formatCny(monthlySpent, 4) }} / {{ formatCny(monthlyBudget, 2) }}</span>
          <StatusPill
            :label="monthlyPaused ? '已用尽' : '可用'"
            :tone="monthlyPaused ? 'warn' : 'green'"
            :dot="true"
          />
        </div>
        <div class="progress discover-budget__bar"><i :style="{ width: `${monthlyPercent}%` }" /></div>
        <p class="discover-budget__hint">
          月度预算用于月度调研等后续 AI 任务；资料查询使用首次建库预算。{{ monthlyPaused ? '预算已用尽，自动/手动月报将暂停并提示。' : '' }}
        </p>
      </section>

      <!-- 标签页 -->
      <nav class="discover-tabs" role="tablist" aria-label="发现内容">
        <button
          type="button"
          role="tab"
          class="discover-tab"
          :class="{ 'is-active': activeTab === 'report' }"
          :aria-selected="activeTab === 'report'"
          data-discover-tab="report"
          @click="setTab('report')"
        >
          <Icon name="spark" :size="16" />月报推荐
          <span v-if="recCount" class="discover-tab__count">{{ recCount }}</span>
        </button>
        <button
          type="button"
          role="tab"
          class="discover-tab"
          :class="{ 'is-active': activeTab === 'candidates' }"
          :aria-selected="activeTab === 'candidates'"
          data-discover-tab="candidates"
          @click="setTab('candidates')"
        >
          <Icon name="star" :size="16" />重点候选
          <span v-if="pendingCandidateCount" class="discover-tab__count">{{ pendingCandidateCount }}</span>
        </button>
        <button
          type="button"
          role="tab"
          class="discover-tab"
          :class="{ 'is-active': activeTab === 'wishlist' }"
          :aria-selected="activeTab === 'wishlist'"
          data-discover-tab="wishlist"
          @click="setTab('wishlist')"
        >
          <Icon name="mark" :size="16" />想买清单
          <span v-if="totalWishCount" class="discover-tab__count">{{ totalWishCount }}</span>
        </button>
      </nav>

      <!-- 月报推荐 -->
      <section v-show="activeTab === 'report'" class="discover-panel" role="tabpanel" aria-label="月报推荐">
        <!-- 报告历史 -->
        <div v-if="(overview?.reports?.length ?? 0) > 1" class="report-history">
          <div class="section-head" style="margin-bottom: 8px">
            <h3 class="section-title">历史月报</h3>
            <span class="section-hint">点击切换查看</span>
          </div>
          <div class="report-chips">
            <button
              v-for="item in overview?.reports ?? []"
              :key="item.id"
              type="button"
              class="report-chip"
              :class="{ 'is-active': selectedReportId === item.id }"
              :disabled="reportLoading"
              :data-report-id="item.id"
              @click="selectReport(item.id)"
            >
              <span class="report-chip__period">{{ item.period }}</span>
              <span class="report-chip__meta">{{ item.trigger_label }} · {{ item.status_label }}</span>
            </button>
          </div>
        </div>

        <div v-if="reportLoading" class="loading-block"><span class="spinner" aria-hidden="true" />正在读取月报…</div>

        <!-- 无月报 -->
        <div v-else-if="!report" class="empty discover-empty">
          <span class="discover-empty__icon"><Icon name="spark" :size="26" /></span>
          <p class="empty__title">还没有月报</p>
          <p class="empty__desc">
            点击右上角「生成月报」，AI 会围绕馆藏重点、作者、分类与关注方向，联网检索近期值得关注的新书、新版与电子版线索。
            没有可靠结果时不会编造推荐。
          </p>
          <div class="empty__actions">
            <button type="button" class="btn btn--primary btn--sm" data-empty-generate @click="openGenerate">
              <Icon name="spark" :size="14" />生成 {{ reportPeriodLabel }} 月报
            </button>
          </div>
        </div>

        <!-- 当前月报 -->
        <template v-else>
          <article class="report-card" :class="`report-card--${currentSummary?.status}`" data-report-card>
            <header class="report-card__head">
              <div class="report-card__title-row">
                <h2 class="report-card__title">{{ currentSummary?.period }} 月度调研</h2>
                <StatusPill
                  :label="currentSummary?.status_label ?? '—'"
                  :tone="reportStatusTone(currentSummary?.status ?? '')"
                  :dot="true"
                />
                <span class="tag tag--outline">{{ currentSummary?.trigger_label }}</span>
                <span v-if="currentSummary?.is_official" class="tag tag--outline">官方月报</span>
              </div>
              <p class="report-card__meta">
                <span v-if="currentSummary?.created_by_name">生成人：{{ currentSummary?.created_by_name }}</span>
                <span v-else>生成人：自动任务</span>
                <span v-if="currentSummary?.finished_at">完成：{{ formatDateTime(currentSummary?.finished_at) }}</span>
                <span v-if="currentSummary?.model">模型：{{ currentSummary?.model }}</span>
                <span v-if="(currentSummary?.cost_estimate ?? 0) > 0">本次估算：{{ formatCny(currentSummary?.cost_estimate, 4) }}</span>
                <span v-if="currentSummary?.window_start && currentSummary?.window_end">
                  检索窗口：{{ dateOnly(currentSummary?.window_start) }} 至 {{ dateOnly(currentSummary?.window_end) }}
                </span>
              </p>
            </header>

            <!-- 失败 -->
            <div v-if="currentSummary?.status === 'failed'" class="report-failure" role="alert" data-report-failed>
              <Icon name="alert" :size="18" class="report-failure__icon" />
              <div>
                <p class="report-failure__title">本次月报生成失败，未写入任何推荐</p>
                <p class="report-failure__desc">{{ failedMessage }}</p>
                <p class="report-failure__retry" data-report-retry-info>{{ retryHint }}</p>
              </div>
              <button type="button" class="btn btn--outline btn--sm" data-retry-report @click="openGenerate">
                <Icon name="refresh" :size="14" />手动重新生成
              </button>
            </div>

            <!-- 摘要 -->
            <p v-if="currentSummary?.summary && currentSummary?.status !== 'failed'" class="report-summary">
              {{ currentSummary?.summary }}
            </p>

            <!-- 空结果 -->
            <div v-if="currentSummary?.status === 'empty'" class="report-empty" data-report-empty>
              <Icon name="info" :size="18" class="report-empty__icon" />
              <div>
                <p class="report-empty__title">本期没有可靠的新增推荐</p>
                <p class="report-empty__desc">
                  AI 已联网检索，但未找到同时满足“有可追溯来源、与馆藏相关、不是已有/重复项”的线索。
                  系统按规则没有写入任何推荐；你可以稍后重新生成，或调整关注方向后再试。
                </p>
              </div>
            </div>

            <!-- 空结果/过滤统计 -->
            <div v-if="(currentSummary?.status === 'empty' || droppedEntries.length > 0)" class="report-filtered">
              <span class="report-filtered__label">
                <Icon name="shield" :size="14" />服务端校验
              </span>
              <template v-if="droppedEntries.length">
                <span class="report-filtered__summary">已过滤 {{ droppedEntries.reduce((sum, entry) => sum + entry.count, 0) }} 条：</span>
                <span v-for="entry in droppedEntries" :key="entry.key" class="filtered-chip">
                  {{ entry.label }} {{ entry.count }}
                </span>
              </template>
              <span v-else class="report-filtered__summary">未发现需要过滤的条目。</span>
              <span
                v-if="currentSummary?.counts?.key_candidate_pool !== undefined"
                class="filtered-chip"
                data-key-pool-count
              >
                重点候选候补池 {{ currentSummary?.counts?.key_candidate_pool }} 本
              </span>
            </div>

            <!-- 推荐列表 -->
            <template v-if="recs.length">
              <div class="rec-toolbar">
                <div class="rec-type-filter" role="tablist" aria-label="按推荐类型筛选">
                  <button
                    v-for="item in TYPE_FILTERS"
                    :key="item.key"
                    type="button"
                    class="rec-type-chip"
                    :class="{ 'is-active': typeFilter === item.key }"
                    :aria-selected="typeFilter === item.key"
                    role="tab"
                    :data-rec-type="item.key"
                    @click="typeFilter = item.key"
                  >
                    {{ item.label }}
                    <span v-if="(typeCounts[item.key] ?? 0) > 0" class="rec-type-chip__count">{{ typeCounts[item.key] }}</span>
                  </button>
                </div>
                <button type="button" class="btn btn--ghost btn--xs" @click="setTab('candidates')">
                  <Icon name="star" :size="13" />重点候选{{ report?.key_candidates?.length ? ` ${report.key_candidates.length}` : '' }}
                </button>
              </div>

              <div v-if="!filteredRecs.length" class="report-filter-empty">该类型下暂无推荐。</div>

              <div class="rec-list">
                <article
                  v-for="rec in filteredRecs"
                  :key="rec.id"
                  class="rec-card"
                  :class="{ 'is-wanted': rec.status === 'wanted', 'is-ignored': rec.status === 'ignored' }"
                  :data-rec-id="rec.id"
                  data-rec-card
                >
                  <div class="rec-card__top">
                    <div class="rec-card__badges">
                      <StatusPill :label="rec.type_label" :tone="typeTone(rec.type)" :dot="true" />
                      <span class="priority-badge" :class="priorityClass(rec.priority)">
                        {{ priorityLabel(rec.priority) }}
                      </span>
                    </div>
                    <span v-if="rec.status === 'wanted'" class="rec-state rec-state--wanted">
                      <Icon name="check" :size="13" />{{ rec.wishlist_status === 'purchased' ? '已购买' : '已在想买清单' }}
                    </span>
                    <span v-else-if="rec.status === 'ignored'" class="rec-state rec-state--ignored">
                      <Icon name="close" :size="13" />已忽略
                    </span>
                    <span v-else class="rec-state rec-state--active">待处理</span>
                  </div>

                  <h3 class="rec-card__title">{{ rec.title }}</h3>
                  <p class="rec-card__book-meta">
                    <span v-if="rec.authors.length">{{ rec.authors.join('、') }}</span>
                    <span v-if="rec.publisher">{{ rec.publisher }}</span>
                    <span v-if="rec.publish_date">{{ rec.publish_date }}</span>
                    <span v-if="rec.edition">{{ rec.edition }}</span>
                    <span v-if="rec.isbn13" class="mono">ISBN {{ rec.isbn13 }}</span>
                  </p>

                  <p class="rec-card__reason">{{ rec.reason }}</p>

                  <div v-if="rec.related_editions.length" class="rec-related">
                    <span class="rec-related__label">关联馆藏</span>
                    <RouterLink
                      v-for="edition in rec.related_editions"
                      :key="edition.id"
                      :to="`/books/${edition.id}`"
                      class="rec-related__item"
                    >
                      <Icon name="lib" :size="13" />《{{ edition.title }}》
                    </RouterLink>
                  </div>

                  <div class="rec-sources">
                    <span class="rec-sources__label"><Icon name="external" :size="13" />来源</span>
                    <a
                      v-for="url in rec.source_urls"
                      :key="url"
                      :href="url"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="rec-source-link"
                    >
                      {{ sourceHost(url) }}
                    </a>
                  </div>

                  <footer class="rec-card__actions">
                    <template v-if="rec.status === 'active'">
                      <button
                        type="button"
                        class="btn btn--primary btn--sm"
                        :disabled="busyRec !== null"
                        data-rec-want
                        @click="onFeedback(rec, 'want')"
                      >
                        <span v-if="busyRec === rec.id" class="spinner spinner--sm" aria-hidden="true" />
                        <Icon v-else name="mark" :size="14" />加入想买清单
                      </button>
                      <button
                        type="button"
                        class="btn btn--outline btn--sm"
                        :disabled="busyRec !== null"
                        data-rec-ignore
                        @click="onFeedback(rec, 'ignore')"
                      >
                        忽略
                      </button>
                    </template>
                    <template v-else-if="rec.status === 'wanted'">
                      <button
                        type="button"
                        class="btn btn--outline btn--sm"
                        :disabled="busyRec !== null"
                        data-rec-want
                        @click="setTab('wishlist')"
                      >
                        <Icon name="mark" :size="14" />查看想买清单
                      </button>
                      <button
                        v-if="rec.wishlist_status !== 'purchased'"
                        type="button"
                        class="btn btn--ghost btn--sm"
                        :disabled="busyRec !== null"
                        data-rec-ignore
                        @click="onFeedback(rec, 'ignore')"
                      >
                        忽略并移除
                      </button>
                    </template>
                    <template v-else>
                      <button
                        type="button"
                        class="btn btn--outline btn--sm"
                        :disabled="busyRec !== null"
                        data-rec-want
                        @click="onFeedback(rec, 'want')"
                      >
                        <Icon name="mark" :size="14" />重新加入想买
                      </button>
                    </template>
                    <RouterLink
                      v-if="rec.related_editions.length"
                      :to="`/books/${rec.related_editions[0].id}`"
                      class="btn btn--ghost btn--sm"
                    >
                      查看馆藏
                    </RouterLink>
                  </footer>
                </article>
              </div>
            </template>

            <!-- 成功但只有重点候选、无推荐 -->
            <div v-else-if="currentSummary?.status === 'succeeded'" class="report-empty">
              <Icon name="info" :size="18" class="report-empty__icon" />
              <div>
                <p class="report-empty__title">本期没有新增推荐</p>
                <p class="report-empty__desc">本次月报提出了重点候选，但没有满足条件的新书推荐；可在「重点候选」中查看。</p>
              </div>
            </div>
          </article>
        </template>
      </section>

      <!-- 重点候选 -->
      <section v-show="activeTab === 'candidates'" class="discover-panel" role="tabpanel" aria-label="重点候选">
        <div class="panel-intro">
          <div>
            <h2 class="panel-title">AI 重点候选</h2>
            <p class="panel-desc">
              候补池由服务端按你的<b>重点图书标注</b>（同作者 / 同丛书套装 / 同分类 / 同标签）与<b>关注方向</b>确定性预筛，
              AI 只能从候补池中挑选 0–5 本并给出理由与来源，<b>不会从全馆藏随机挑书</b>；候选<b>仅作提案</b>，只有你点击「设为重点」后才会修改星标。
              已设为重点的书目来源会记为“AI 候选”，随时可在图书详情取消。
            </p>
            <p v-if="currentSummary?.counts?.key_candidate_pool !== undefined" class="form-hint" style="margin-top: 4px">
              最近查看的月报（{{ currentSummary?.period }}）重点候选候补池：{{ currentSummary?.counts?.key_candidate_pool }} 本；本次提出 {{ report?.key_candidates?.length ?? 0 }} 个候选。
            </p>
          </div>
          <button type="button" class="btn btn--outline btn--sm" @click="openGenerate">
            <Icon name="spark" :size="14" />生成月报
          </button>
        </div>

        <div v-if="!candidates.length" class="empty discover-empty">
          <span class="discover-empty__icon"><Icon name="star" :size="26" /></span>
          <p class="empty__title">暂无重点候选</p>
          <p class="empty__desc">生成月报后，AI 会结合馆藏与关注方向提出 0–5 个重点候选；没有合适书目时不会硬凑。</p>
        </div>

        <template v-else>
          <div v-if="pendingCandidates.length" class="candidate-group">
            <div class="section-head">
              <h3 class="section-title">待确认</h3>
              <span class="section-hint">{{ pendingCandidates.length }} 个 · 不自动改星标</span>
            </div>
            <div class="candidate-list">
              <article
                v-for="candidate in pendingCandidates"
                :key="candidate.id"
                class="candidate-card"
                :data-candidate-id="candidate.id"
                data-candidate-card
              >
                <RouterLink
                  v-if="candidate.edition"
                  :to="`/books/${candidate.edition_id}`"
                  class="candidate-cover"
                  :aria-label="`查看《${candidate.edition.title}》`"
                >
                  <BookCover :book="candidate.edition" small />
                </RouterLink>
                <div class="candidate-body">
                  <div class="candidate-head">
                    <RouterLink
                      v-if="candidate.edition"
                      :to="`/books/${candidate.edition_id}`"
                      class="candidate-title"
                    >
                      《{{ candidate.edition.title }}》
                    </RouterLink>
                    <span v-else class="candidate-title">书目已不存在</span>
                    <StatusPill label="待确认" tone="warn" :dot="true" />
                  </div>
                  <p v-if="candidate.edition" class="candidate-meta">
                    <span v-if="candidate.edition.authors.length">{{ candidate.edition.authors.map((a) => a.name).join('、') }}</span>
                    <span v-if="candidate.edition.publisher">{{ candidate.edition.publisher }}</span>
                    <span v-if="candidate.edition.location_label">{{ candidate.edition.location_label }}</span>
                    <span v-if="candidate.edition.key_flag" class="candidate-key-tag">当前已是重点</span>
                  </p>
                  <p class="candidate-reason">{{ candidate.reason }}</p>
                  <div class="rec-sources">
                    <span class="rec-sources__label"><Icon name="external" :size="13" />来源</span>
                    <a
                      v-for="url in candidate.source_urls"
                      :key="url"
                      :href="url"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="rec-source-link"
                    >
                      {{ sourceHost(url) }}
                    </a>
                  </div>
                  <footer class="rec-card__actions">
                    <button
                      type="button"
                      class="btn btn--primary btn--sm"
                      :disabled="busyCandidate !== null || !candidate.edition"
                      data-candidate-key
                      @click="onDecideCandidate(candidate, 'key')"
                    >
                      <span v-if="busyCandidate === candidate.id" class="spinner spinner--sm" aria-hidden="true" />
                      <Icon v-else name="star" :size="14" />设为重点
                    </button>
                    <button
                      type="button"
                      class="btn btn--outline btn--sm"
                      :disabled="busyCandidate !== null"
                      data-candidate-dismiss
                      @click="onDecideCandidate(candidate, 'dismiss')"
                    >
                      忽略
                    </button>
                    <RouterLink
                      v-if="candidate.edition"
                      :to="`/books/${candidate.edition_id}`"
                      class="btn btn--ghost btn--sm"
                    >
                      查看详情
                    </RouterLink>
                  </footer>
                </div>
              </article>
            </div>
          </div>

          <div v-if="decidedCandidates.length" class="candidate-group candidate-group--decided">
            <div class="section-head">
              <h3 class="section-title">已处理</h3>
              <span class="section-hint">最近 {{ decidedCandidates.length }} 条</span>
            </div>
            <div class="candidate-list">
              <article
                v-for="candidate in decidedCandidates"
                :key="candidate.id"
                class="candidate-card candidate-card--decided"
                :data-candidate-id="candidate.id"
              >
                <RouterLink
                  v-if="candidate.edition"
                  :to="`/books/${candidate.edition_id}`"
                  class="candidate-cover"
                >
                  <BookCover :book="candidate.edition" small />
                </RouterLink>
                <div class="candidate-body">
                  <div class="candidate-head">
                    <RouterLink
                      v-if="candidate.edition"
                      :to="`/books/${candidate.edition_id}`"
                      class="candidate-title"
                    >
                      《{{ candidate.edition.title }}》
                    </RouterLink>
                    <span v-else class="candidate-title">书目已不存在</span>
                    <StatusPill
                      :label="candidate.status_label"
                      :tone="candidateStatusTone(candidate.status)"
                      :dot="true"
                    />
                  </div>
                  <p class="candidate-reason">{{ candidate.reason }}</p>
                  <p class="candidate-decided-meta">
                    处理时间：{{ formatDateTime(candidate.decided_at) }}
                    <template v-if="candidate.status === 'keyed'"> · 已设为重点</template>
                    <template v-else> · 未修改星标</template>
                  </p>
                </div>
              </article>
            </div>
          </div>
        </template>
      </section>

      <!-- 想买清单 -->
      <section v-show="activeTab === 'wishlist'" class="discover-panel" role="tabpanel" aria-label="想买清单">
        <div class="panel-intro">
          <div>
            <h2 class="panel-title">想买清单</h2>
            <p class="panel-desc">
              月报推荐加入的书与手动添加的书都在这里；购买后标记「已购买」，再点「转为馆藏」：可按 ISBN 关联已有书目或新建书目，并选择架位追加一册复本（也可暂不入架）。
              转馆藏不会自动调用 AI 查询（新书目可在详情页按需“重新获取资料”），也不会自动删除清单项。
            </p>
          </div>
          <button type="button" class="btn btn--primary btn--sm" data-wishlist-add @click="openWishSheet">
            <Icon name="plus" :size="14" />手动添加
          </button>
        </div>

        <div class="wish-toolbar">
          <div class="rec-type-filter" role="tablist" aria-label="按状态筛选想买清单">
            <button
              type="button"
              role="tab"
              class="rec-type-chip"
              :class="{ 'is-active': wishFilter === 'all' }"
              :aria-selected="wishFilter === 'all'"
              @click="wishFilter = 'all'"
            >
              全部 <span v-if="totalWishCount" class="rec-type-chip__count">{{ totalWishCount }}</span>
            </button>
            <button
              type="button"
              role="tab"
              class="rec-type-chip"
              :class="{ 'is-active': wishFilter === 'wanted' }"
              :aria-selected="wishFilter === 'wanted'"
              data-wish-filter="wanted"
              @click="wishFilter = 'wanted'"
            >
              想买中 <span v-if="wantedCount" class="rec-type-chip__count">{{ wantedCount }}</span>
            </button>
            <button
              type="button"
              role="tab"
              class="rec-type-chip"
              :class="{ 'is-active': wishFilter === 'purchased' }"
              :aria-selected="wishFilter === 'purchased'"
              data-wish-filter="purchased"
              @click="wishFilter = 'purchased'"
            >
              已购买 <span v-if="purchasedCount" class="rec-type-chip__count">{{ purchasedCount }}</span>
            </button>
          </div>
        </div>

        <div v-if="!wishlist.length" class="empty discover-empty">
          <span class="discover-empty__icon"><Icon name="mark" :size="26" /></span>
          <p class="empty__title">想买清单还是空的</p>
          <p class="empty__desc">可以在月报推荐里点「加入想买清单」，或手动记录一本想买的书。</p>
          <div class="empty__actions">
            <button type="button" class="btn btn--primary btn--sm" @click="openWishSheet">
              <Icon name="plus" :size="14" />手动添加
            </button>
            <button v-if="recs.length" type="button" class="btn btn--outline btn--sm" @click="setTab('report')">
              去看月报推荐
            </button>
          </div>
        </div>

        <div v-else-if="!filteredWishlist.length" class="report-filter-empty">该状态下暂无条目。</div>

        <div v-else class="wish-list">
          <article
            v-for="item in filteredWishlist"
            :key="item.id"
            class="wish-card"
            :class="{ 'is-purchased': item.status === 'purchased' }"
            :data-wish-id="item.id"
            data-wishlist-item
          >
            <div class="wish-card__head">
              <div class="wish-card__title-wrap">
                <h3 class="wish-card__title">{{ item.title }}</h3>
                <div class="wish-card__badges">
                  <StatusPill
                    :label="item.status_label"
                    :tone="item.status === 'purchased' ? 'green' : 'warn'"
                    :dot="true"
                  />
                  <span class="tag tag--outline">{{ item.source_label }}</span>
                </div>
              </div>
              <div class="wish-card__actions">
                <button
                  v-if="item.status === 'purchased' && !item.converted_edition_id"
                  type="button"
                  class="btn btn--primary btn--sm"
                  :disabled="busyWish !== null"
                  data-wishlist-convert
                  @click="openConvertSheet(item)"
                >
                  <Icon name="lib" :size="14" />转为馆藏
                </button>
                <button
                  v-if="!item.converted_edition_id"
                  type="button"
                  class="btn btn--outline btn--sm"
                  :disabled="busyWish !== null"
                  data-wishlist-purchase
                  @click="toggleWishStatus(item)"
                >
                  <span v-if="busyWish === item.id" class="spinner spinner--sm" aria-hidden="true" />
                  <Icon v-else :name="item.status === 'purchased' ? 'refresh' : 'check'" :size="14" />
                  {{ item.status === 'purchased' ? '改回想买' : '标记已购买' }}
                </button>
                <button
                  type="button"
                  class="icon-btn wish-icon-btn"
                  aria-label="编辑备注"
                  title="编辑备注"
                  data-wishlist-note
                  @click="openNoteSheet(item)"
                >
                  <Icon name="pen" :size="16" />
                </button>
                <button
                  type="button"
                  class="icon-btn wish-icon-btn wish-icon-btn--danger"
                  aria-label="移除想买条目"
                  title="移除"
                  data-wishlist-delete
                  @click="askDeleteWish(item)"
                >
                  <Icon name="trash" :size="16" />
                </button>
              </div>
            </div>
            <p class="wish-card__meta">
              <span v-if="item.authors.length">{{ item.authors.join('、') }}</span>
              <span v-if="item.publisher">{{ item.publisher }}</span>
              <span v-if="item.isbn13" class="mono">ISBN {{ item.isbn13 }}</span>
            </p>
            <p v-if="item.note" class="wish-card__note">
              <Icon name="pen" :size="13" />{{ item.note }}
            </p>
            <div class="wish-card__foot">
              <span>
                <Icon name="external" :size="13" />
                <a
                  v-if="item.source_url"
                  :href="item.source_url"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="rec-source-link"
                >{{ sourceHost(item.source_url) }}</a>
                <template v-else>无来源链接</template>
              </span>
              <span v-if="item.source === 'monthly' && item.recommendation_id">
                来自月报推荐
              </span>
              <span v-if="item.created_by_name">{{ item.created_by_name }} 添加于 {{ formatDateTime(item.created_at) }}</span>
              <span v-if="item.status === 'purchased'">
                已购买<template v-if="item.purchased_by_name"> · {{ item.purchased_by_name }}</template>
                <template v-if="item.purchased_at"> · {{ formatDateTime(item.purchased_at) }}</template>
              </span>
            </div>
            <div v-if="item.converted_edition_id" class="wish-card__converted" data-wishlist-converted>
              <span class="wish-card__converted-label">
                <Icon name="checkCircle" :size="15" />已转馆藏
                <template v-if="item.converted_by_name"> · {{ item.converted_by_name }}</template>
                <template v-if="item.converted_at"> · {{ formatDateTime(item.converted_at) }}</template>
              </span>
              <RouterLink :to="`/books/${item.converted_edition_id}`" class="btn btn--outline btn--sm" data-wishlist-converted-link>
                <Icon name="lib" :size="14" />查看馆藏
              </RouterLink>
            </div>
            <div v-else-if="item.status === 'purchased'" class="wish-card__purchased-actions">
              <button type="button" class="btn btn--primary btn--sm" data-wishlist-convert-secondary @click="openConvertSheet(item)">
                <Icon name="lib" :size="14" />转为馆藏
              </button>
              <RouterLink to="/scan" class="btn btn--ghost btn--sm">
                <Icon name="scan" :size="14" />去扫码入库
              </RouterLink>
              <span class="form-hint">
                点「转为馆藏」可按 ISBN 关联已有书目或新建书目，并选择架位追加复本；也可先去扫码/手动入库。转馆藏不会自动删除清单项。
              </span>
            </div>
          </article>
        </div>
      </section>

      <p class="discover-foot">
        来源链接由 AI 联网检索后经服务端校验（仅接受公开 http/https）；推荐不自动改馆藏、不改星标、不自动下单。
        费用为估算，以 DeepSeek 账单为准。
      </p>
    </template>

    <!-- 生成月报确认 -->
    <BaseSheet
      :open="genOpen"
      title="生成本月月报"
      :subtitle="`使用 AI 联网检索并写入 ${reportPeriodLabel} 的推荐与重点候选`"
      size="md"
      :dismissible="!generating"
      :close-on-overlay="!generating"
      @close="onGenClose"
    >
      <div class="gen-sheet">
        <div v-if="!ai" class="loading-block"><span class="spinner" aria-hidden="true" />正在读取 AI 配置…</div>
        <template v-else>
          <div class="gen-info-grid">
            <div class="gen-info">
              <span class="gen-info__label">报告月份</span>
              <strong>{{ reportPeriodLabel }}</strong>
            </div>
            <div class="gen-info">
              <span class="gen-info__label">使用预算</span>
              <strong class="mono">{{ formatCny(monthlySpent, 4) }} / {{ formatCny(monthlyBudget, 2) }}</strong>
            </div>
            <div class="gen-info">
              <span class="gen-info__label">自动月报</span>
              <strong>{{ nextAutoText }}</strong>
            </div>
            <div class="gen-info">
              <span class="gen-info__label">独立 API Key</span>
              <strong>{{ ai.api_key_configured ? `已配置（${ai.api_key_source_label}）` : '未配置' }}</strong>
            </div>
            <div class="gen-info">
              <span class="gen-info__label">自动月报失败重试</span>
              <strong>最多 {{ ai.research_max_attempts }} 次（含首次）· 间隔 {{ ai.research_retry_delay_minutes }} 分钟</strong>
            </div>
            <div class="gen-info">
              <span class="gen-info__label">连续失败邮件通知</span>
              <strong>{{ ai.notify_email_configured ? `已配置：${ai.notify_email_to.join('、')}` : '未配置（仅记录，不发送）' }}</strong>
            </div>
          </div>

          <div class="notice notice--mist">
            <Icon name="info" :size="16" class="notice__icon" />
            <div class="notice__body">
              本次会真实调用 DeepSeek 联网检索，预计耗时约 30–120 秒，费用按实际 token 与峰谷时段估算（通常约 <b>¥0.05–0.3</b>，首次全库上下文可能略高），从<b>月度预算</b>扣除。
              生成时会包含馆藏摘要、历史推荐与重点候选候补池（按重点标注/关注方向预筛）；没有可靠来源的结果会被过滤，不编造推荐。
              手动生成失败不自动重试；自动月报失败会按上方策略自动重跑，连续失败达到上限后发送邮件通知。
            </div>
          </div>

          <div v-if="researchFocuses.length" class="gen-focuses">
            <span class="gen-info__label">当前关注方向</span>
            <div class="gen-focuses__list">
              <span v-for="focus in researchFocuses" :key="focus" class="filtered-chip">{{ focus }}</span>
            </div>
          </div>
          <p v-else class="form-hint">尚未配置关注方向：将按馆藏重点图书、高频分类与标签自动推导。可在「我的 → AI 服务与用量 → 月度调研与自动月报」中修改。</p>

          <div v-if="generateBlockReason" class="report-failure" role="alert" data-generate-blocked>
            <Icon name="alert" :size="18" class="report-failure__icon" />
            <div>
              <p class="report-failure__title">暂时无法生成</p>
              <p class="report-failure__desc">{{ generateBlockReason }}</p>
            </div>
            <RouterLink to="/me" class="btn btn--outline btn--sm" @click="genOpen = false">去设置</RouterLink>
          </div>
          <div v-else class="form-hint">
            自动月报已按计划运行；手动生成会额外产生一条记录，不影响自动月报的唯一性。
          </div>

          <div v-if="genError" class="form-error" role="alert" data-generate-error>
            <Icon name="alert" :size="15" class="form-error__icon" />
            <span>{{ genError }}</span>
          </div>
          <p v-if="generating" class="form-hint gen-progress">
            <span class="spinner spinner--sm" aria-hidden="true" />正在联网检索与核对，请勿关闭页面；通常需要 30–120 秒…
          </p>
        </template>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="generating" @click="onGenClose">取消</button>
        <button
          type="button"
          class="btn btn--primary"
          :disabled="!canGenerate || !ai"
          data-confirm-generate
          @click="confirmGenerate"
        >
          <span v-if="generating" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="spark" :size="15" />
          {{ generating ? '正在生成…' : '确认生成（消耗月度预算）' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 手动添加想买 -->
    <BaseSheet
      :open="wishSheetOpen"
      title="手动添加想买"
      subtitle="记录想买的书；购买后请到扫码 / 无 ISBN 录入完成馆藏入库"
      size="md"
      :dismissible="!wishSaving"
      :close-on-overlay="!wishSaving"
      @close="onWishClose"
    >
      <div class="form-grid">
        <label class="form-field form-field--full">
          <span class="form-label">书名 <span class="required">*</span></span>
          <input
            v-model="wishForm.title"
            class="form-input"
            type="text"
            maxlength="300"
            placeholder="想买的书名"
            data-wish-title
            :disabled="wishSaving"
          />
        </label>
        <label class="form-field">
          <span class="form-label">作者（可选）</span>
          <input
            v-model="wishForm.authors"
            class="form-input"
            type="text"
            placeholder="多位用顿号或逗号分隔"
            :disabled="wishSaving"
          />
        </label>
        <label class="form-field">
          <span class="form-label">出版社（可选）</span>
          <input v-model="wishForm.publisher" class="form-input" type="text" maxlength="200" :disabled="wishSaving" />
        </label>
        <label class="form-field">
          <span class="form-label">ISBN（可选）</span>
          <input
            v-model="wishForm.isbn13"
            class="form-input mono"
            type="text"
            inputmode="numeric"
            placeholder="13 位或带连字符"
            :disabled="wishSaving"
          />
        </label>
        <label class="form-field">
          <span class="form-label">来源链接（可选）</span>
          <input
            v-model="wishForm.sourceUrl"
            class="form-input"
            type="url"
            placeholder="https://..."
            :disabled="wishSaving"
          />
          <span class="form-hint">仅接受公开 http/https 链接。</span>
        </label>
        <label class="form-field form-field--full">
          <span class="form-label">备注（可选）</span>
          <textarea v-model="wishForm.note" class="form-textarea" rows="2" maxlength="1000" placeholder="如：同事推荐 / 等新版" :disabled="wishSaving" />
        </label>
      </div>
      <div v-if="wishError" class="form-error" role="alert" data-wish-error>
        <Icon name="alert" :size="15" class="form-error__icon" /><span>{{ wishError }}</span>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="wishSaving" @click="onWishClose">取消</button>
        <button type="button" class="btn btn--primary" :disabled="wishSaving" data-wish-save @click="submitWish">
          <span v-if="wishSaving" class="spinner spinner--sm" aria-hidden="true" />加入想买清单
        </button>
      </template>
    </BaseSheet>

    <!-- 已购转馆藏 -->
    <BaseSheet
      :open="convertOpen"
      title="已购转馆藏"
      :subtitle="convertTarget ? `《${convertTarget.title}》` : ''"
      size="md"
      :dismissible="!convertSaving"
      :close-on-overlay="!convertSaving"
      @close="onConvertClose"
    >
      <div v-if="convertResult" class="convert-result" data-convert-result>
        <div class="notice notice--green">
          <Icon name="checkCircle" :size="18" class="notice__icon" />
          <div class="notice__body">
            <template v-if="convertResult.duplicate">该想买条目此前已转为馆藏，未重复创建。</template>
            <template v-else-if="convertResult.linked_existing">
              已关联馆藏中同 ISBN 的书目《{{ convertResult.edition.title }}》
              <template v-if="convertResult.copy">，并在架位 <b>{{ convertResult.copy.shelf_level_code }}</b> 追加一册复本。</template>
              <template v-else>；未选择架位，因此未新增复本。</template>
            </template>
            <template v-else>
              已新建书目《{{ convertResult.edition.title }}》
              <template v-if="convertResult.copy">，并在架位 <b>{{ convertResult.copy.shelf_level_code }}</b> 入库一册。</template>
              <template v-else>，暂不入架（保存为未收藏书目）。</template>
              <template v-if="convertResult.edition.isbn13"> ISBN {{ convertResult.edition.isbn13 }} 已写入</template>；
              系统未自动调用 AI，可到详情页按需“重新获取资料”。
            </template>
          </div>
        </div>
        <div class="convert-result__actions">
          <RouterLink :to="`/books/${convertResult.edition.id}`" class="btn btn--primary btn--sm" data-convert-view>
            <Icon name="lib" :size="14" />查看馆藏书目
          </RouterLink>
          <RouterLink to="/shelves" class="btn btn--outline btn--sm">
            <Icon name="case" :size="14" />去书架查看
          </RouterLink>
        </div>
      </div>
      <template v-else>
        <div class="notice notice--mist" style="margin-bottom: 10px">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            转换规则：有合法 ISBN 且馆藏已有同 ISBN 书目 → 关联已有书目（选择架位时追加一册复本，不新建重复书目）；
            否则按想买条目的书名/作者/出版社/ISBN 新建书目（不自动调用 AI 查询）。
            转换后可随时在书目详情补充资料或重新获取资料；想买条目会保留并标记“已转馆藏”。
          </div>
        </div>
        <div v-if="convertLoading" class="loading-block"><span class="spinner" aria-hidden="true" />正在读取架位…</div>
        <template v-else>
          <label class="form-field">
            <span class="form-label">入藏架位</span>
            <select v-model="convertShelf" class="form-select" data-convert-shelf :disabled="convertSaving">
              <option value="">暂不入架（保存为未收藏书目）</option>
              <option v-for="level in convertLevels" :key="level.code" :value="level.code">{{ level.label }}</option>
            </select>
            <span class="form-hint">
              默认选第一个架层；可改为任意层，或“暂不入架”。新建/追加的复本会排在所选层最右侧。
            </span>
          </label>
          <p v-if="convertTarget?.isbn13" class="form-hint" style="margin-top: 8px">
            该条目 ISBN：<span class="mono">{{ convertTarget.isbn13 }}</span>（若校验通过且馆藏已有同 ISBN 书目，将优先关联已有书目）。
          </p>
          <p v-else class="form-hint" style="margin-top: 8px">该条目没有 ISBN：将按当前书名/作者/出版社新建手动书目。</p>
          <div v-if="convertError" class="form-error" role="alert" data-convert-error style="margin-top: 8px">
            <Icon name="alert" :size="15" class="form-error__icon" /><span>{{ convertError }}</span>
          </div>
        </template>
      </template>
      <template #footer>
        <template v-if="convertResult">
          <button type="button" class="btn btn--outline" @click="onConvertClose">关闭</button>
        </template>
        <template v-else>
          <button type="button" class="btn btn--outline" :disabled="convertSaving" @click="onConvertClose">取消</button>
          <button
            type="button"
            class="btn btn--primary"
            :disabled="convertSaving || convertLoading"
            data-convert-confirm
            @click="confirmConvert"
          >
            <span v-if="convertSaving" class="spinner spinner--sm" aria-hidden="true" />
            <Icon v-else name="lib" :size="15" />确认转为馆藏
          </button>
        </template>
      </template>
    </BaseSheet>

    <!-- 编辑备注 -->
    <BaseSheet
      :open="noteSheetOpen"
      title="编辑想买备注"
      :subtitle="noteEditing ? `《${noteEditing.title}》` : ''"
      size="sm"
      :dismissible="!noteSaving"
      :close-on-overlay="!noteSaving"
      @close="onNoteClose"
    >
      <label class="form-field">
        <span class="form-label">备注</span>
        <textarea
          v-model="noteText"
          class="form-textarea"
          rows="4"
          maxlength="1000"
          placeholder="如：等新版 / 出版社 / 购买渠道…"
          data-wish-note-input
          :disabled="noteSaving"
        />
        <span class="form-hint">{{ noteText.length }} / 1000；留空保存可清除备注。</span>
      </label>
      <div v-if="noteError" class="form-error" role="alert">
        <Icon name="alert" :size="15" class="form-error__icon" /><span>{{ noteError }}</span>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="noteSaving" @click="onNoteClose">取消</button>
        <button type="button" class="btn btn--primary" :disabled="noteSaving" data-wish-note-save @click="saveNote">
          <span v-if="noteSaving" class="spinner spinner--sm" aria-hidden="true" />保存备注
        </button>
      </template>
    </BaseSheet>

    <!-- 移除确认 -->
    <BaseSheet
      :open="deleteTarget !== null"
      title="移除想买条目"
      :subtitle="deleteTarget ? `《${deleteTarget.title}》` : ''"
      size="sm"
      :dismissible="!deleteSaving"
      :close-on-overlay="!deleteSaving"
      @close="onDeleteClose"
    >
      <div class="notice notice--warn">
        <Icon name="alert" :size="16" class="notice__icon" />
        <div class="notice__body">
          移除后，该条目会从想买清单删除；如它来自月报推荐，对应推荐会恢复为「待处理」，可以重新加入。
          <template v-if="deleteTarget?.status === 'purchased'">已购买记录也会一并删除，但不会影响已入库的馆藏。</template>
        </div>
      </div>
      <div v-if="deleteError" class="form-error" role="alert">
        <Icon name="alert" :size="15" class="form-error__icon" /><span>{{ deleteError }}</span>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="deleteSaving" @click="onDeleteClose">取消</button>
        <button type="button" class="btn btn--danger" :disabled="deleteSaving" data-wish-delete-confirm @click="confirmDeleteWish">
          <span v-if="deleteSaving" class="spinner spinner--sm" aria-hidden="true" />确认移除
        </button>
      </template>
    </BaseSheet>
  </div>
</template>

<style scoped>
.discover-page {
  padding-bottom: 36px;
}

.discover-loading {
  padding: 48px 0;
}

.discover-error {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 16px;
  border: 1px solid var(--color-danger-soft, #fbe4e2);
  border-radius: 14px;
  background: #fff7f6;
  color: var(--color-danger, #b42318);
}

.discover-error__icon {
  flex-shrink: 0;
  margin-top: 2px;
}

.discover-error__title {
  margin: 0 0 2px;
  font-size: 14px;
  font-weight: 650;
}

.discover-error__desc {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--color-ink-soft, #52605a);
}

.discover-error .btn {
  margin-left: auto;
  flex-shrink: 0;
}

.discover-hero {
  position: relative;
  overflow: hidden;
  display: flex;
  align-items: stretch;
  justify-content: space-between;
  gap: 16px;
  padding: 20px 18px;
  border-radius: 18px;
  background:
    radial-gradient(circle at 92% 12%, rgba(111, 186, 150, 0.35), transparent 42%),
    linear-gradient(135deg, #f1f7f2 0%, #fbfcf6 58%, #eef5ee 100%);
  border: 1px solid rgba(18, 105, 77, 0.12);
}

.discover-hero__eyebrow {
  display: inline-block;
  margin-bottom: 6px;
  font-size: 10.5px;
  font-weight: 700;
  letter-spacing: 0.14em;
  color: var(--color-green, #12694d);
}

.discover-hero__title {
  margin: 0 0 6px;
  font-family: var(--font-display, inherit);
  font-size: 21px;
  line-height: 1.35;
  color: var(--color-ink, #1f2a24);
}

.discover-hero__desc {
  margin: 0 0 10px;
  max-width: 560px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--color-ink-soft, #52605a);
}

.discover-hero__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 12px;
  font-size: 12px;
  color: var(--color-muted, #6b756f);
}

.discover-hero__meta span {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.discover-link {
  color: var(--color-green, #12694d);
  font-weight: 600;
  text-decoration: underline;
  text-underline-offset: 2px;
}

.discover-hero__stats {
  display: flex;
  gap: 6px;
  flex-shrink: 0;
  align-self: center;
}

.hero-stat {
  min-width: 56px;
  padding: 8px 8px 7px;
  border-radius: 12px;
  background: rgba(255, 255, 255, 0.78);
  border: 1px solid rgba(18, 105, 77, 0.1);
  text-align: center;
}

.hero-stat__label {
  display: block;
  font-size: 11px;
  color: var(--color-muted, #6b756f);
}

.hero-stat__value {
  display: block;
  margin-top: 1px;
  font-size: 20px;
  line-height: 1.2;
  color: var(--color-green, #12694d);
}

.discover-budget {
  margin-top: 10px;
  padding: 12px 14px;
  border: 1px solid var(--color-line, #e7ece8);
  border-radius: 14px;
  background: #fff;
}

.discover-budget__row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 10px;
  font-size: 12.5px;
}

.discover-budget__label {
  font-weight: 650;
  color: var(--color-ink, #1f2a24);
}

.discover-budget__value {
  color: var(--color-ink-soft, #52605a);
}

.discover-budget__bar {
  margin: 8px 0 6px;
}

.discover-budget__hint {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-muted, #6b756f);
}

.discover-tabs {
  display: flex;
  gap: 6px;
  margin-top: 16px;
  padding: 4px;
  border-radius: 14px;
  background: var(--color-mist, #f2f6f3);
  overflow-x: auto;
}

.discover-tab {
  flex: 1;
  min-width: max-content;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  min-height: 38px;
  padding: 7px 10px;
  border: 0;
  border-radius: 11px;
  background: transparent;
  color: var(--color-ink-soft, #52605a);
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
}

.discover-tab.is-active {
  background: #fff;
  color: var(--color-green, #12694d);
  box-shadow: 0 2px 8px rgba(8, 26, 19, 0.08);
}

.discover-tab__count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: 9px;
  background: var(--color-green-soft, #e4f2e9);
  color: var(--color-green, #12694d);
  font-size: 11px;
  font-weight: 700;
}

.discover-panel {
  margin-top: 14px;
}

.report-history {
  margin-bottom: 12px;
}

.report-chips {
  display: flex;
  gap: 7px;
  overflow-x: auto;
  padding-bottom: 2px;
  -webkit-overflow-scrolling: touch;
}

.report-chip {
  flex: 0 0 auto;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 1px;
  padding: 8px 11px;
  border: 1px solid var(--color-line, #e7ece8);
  border-radius: 11px;
  background: #fff;
  color: var(--color-ink-soft, #52605a);
  text-align: left;
}

.report-chip.is-active {
  border-color: var(--color-green, #12694d);
  background: var(--color-green-soft, #e4f2e9);
  color: var(--color-green, #12694d);
}

.report-chip__period {
  font-size: 13px;
  font-weight: 700;
}

.report-chip__meta {
  font-size: 10.5px;
  opacity: 0.85;
}

.discover-empty {
  margin-top: 8px;
  padding: 34px 18px;
  border: 1px dashed var(--color-line, #e7ece8);
  border-radius: 16px;
  background: #fff;
}

.discover-empty__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 52px;
  height: 52px;
  margin-bottom: 10px;
  border-radius: 16px;
  background: var(--color-green-soft, #e4f2e9);
  color: var(--color-green, #12694d);
}

.report-card {
  padding: 16px 14px;
  border: 1px solid var(--color-line, #e7ece8);
  border-radius: 16px;
  background: #fff;
}

.report-card--failed {
  border-color: var(--color-danger-soft, #fbe4e2);
}

.report-card__head {
  margin-bottom: 10px;
}

.report-card__title-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
}

.report-card__title {
  margin: 0;
  font-family: var(--font-display, inherit);
  font-size: 18px;
  line-height: 1.4;
  color: var(--color-ink, #1f2a24);
}

.report-card__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 3px 12px;
  margin: 7px 0 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-muted, #6b756f);
}

.report-failure {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin: 10px 0;
  padding: 12px;
  border: 1px solid var(--color-danger-soft, #fbe4e2);
  border-radius: 12px;
  background: #fff7f6;
}

.report-failure__icon {
  flex-shrink: 0;
  margin-top: 1px;
  color: var(--color-danger, #b42318);
}

.report-failure__title {
  margin: 0 0 3px;
  font-size: 13px;
  font-weight: 650;
  color: var(--color-danger, #b42318);
}

.report-failure__desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.65;
  color: var(--color-ink-soft, #52605a);
  overflow-wrap: anywhere;
}

.report-failure__retry {
  margin: 5px 0 0;
  padding: 6px 8px;
  border-radius: 8px;
  background: rgba(180, 35, 24, 0.06);
  font-size: 12px;
  font-weight: 550;
  line-height: 1.65;
  color: var(--color-ink, #1f2a24);
  overflow-wrap: anywhere;
}

.report-failure .btn {
  margin-left: auto;
  flex-shrink: 0;
}

.report-summary {
  margin: 8px 0 12px;
  padding: 10px 12px;
  border-left: 3px solid var(--color-green, #12694d);
  border-radius: 0 10px 10px 0;
  background: var(--color-mist, #f2f6f3);
  font-size: 13px;
  line-height: 1.7;
  color: var(--color-ink, #1f2a24);
}

.report-empty {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin: 10px 0;
  padding: 14px;
  border-radius: 12px;
  background: var(--color-mist, #f2f6f3);
}

.report-empty__icon {
  flex-shrink: 0;
  margin-top: 1px;
  color: var(--color-green, #12694d);
}

.report-empty__title {
  margin: 0 0 3px;
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink, #1f2a24);
}

.report-empty__desc {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--color-ink-soft, #52605a);
}

.report-filtered {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin: 8px 0 12px;
  font-size: 11.5px;
  color: var(--color-muted, #6b756f);
}

.report-filtered__label {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-weight: 650;
  color: var(--color-ink-soft, #52605a);
}

.filtered-chip {
  display: inline-flex;
  align-items: center;
  padding: 2px 7px;
  border-radius: 7px;
  background: var(--color-mist, #f2f6f3);
  color: var(--color-ink-soft, #52605a);
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
}

.rec-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 10px 0 10px;
}

.rec-type-filter {
  display: flex;
  gap: 6px;
  overflow-x: auto;
  padding-bottom: 2px;
  -webkit-overflow-scrolling: touch;
}

.rec-type-chip {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-height: 32px;
  padding: 4px 9px;
  border: 1px solid var(--color-line, #e7ece8);
  border-radius: 9px;
  background: #fff;
  color: var(--color-ink-soft, #52605a);
  font-size: 12px;
  white-space: nowrap;
}

.rec-type-chip.is-active {
  border-color: var(--color-green, #12694d);
  background: var(--color-green-soft, #e4f2e9);
  color: var(--color-green, #12694d);
  font-weight: 650;
}

.rec-type-chip__count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 8px;
  background: rgba(18, 105, 77, 0.1);
  font-size: 10.5px;
  font-weight: 700;
}

.report-filter-empty {
  padding: 22px 12px;
  text-align: center;
  font-size: 12.5px;
  color: var(--color-muted, #6b756f);
  border: 1px dashed var(--color-line, #e7ece8);
  border-radius: 12px;
}

.rec-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.rec-card {
  padding: 13px 13px 11px;
  border: 1px solid var(--color-line, #e7ece8);
  border-radius: 14px;
  background: #fff;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.rec-card.is-wanted {
  border-color: rgba(18, 105, 77, 0.35);
  box-shadow: 0 0 0 2px rgba(18, 105, 77, 0.05);
}

.rec-card.is-ignored {
  background: #fbfcfb;
  opacity: 0.82;
}

.rec-card__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 7px;
}

.rec-card__badges {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
}

.priority-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 6px;
  border-radius: 6px;
  font-size: 10.5px;
  font-weight: 650;
  line-height: 1.5;
}

.priority-badge.is-high {
  background: #fdf1dc;
  color: #98630b;
}

.priority-badge.is-normal {
  background: var(--color-mist, #f2f6f3);
  color: var(--color-ink-soft, #52605a);
}

.priority-badge.is-low {
  background: transparent;
  color: var(--color-muted, #6b756f);
}

.rec-state {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 11.5px;
  font-weight: 600;
}

.rec-state--wanted {
  color: var(--color-green, #12694d);
}

.rec-state--ignored {
  color: var(--color-muted, #6b756f);
}

.rec-state--active {
  color: var(--color-muted, #6b756f);
  font-weight: 500;
}

.rec-card__title {
  margin: 0 0 4px;
  font-family: var(--font-display, inherit);
  font-size: 16.5px;
  line-height: 1.45;
  color: var(--color-ink, #1f2a24);
}

.rec-card__book-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 10px;
  margin: 0 0 8px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-ink-soft, #52605a);
}

.rec-card__reason {
  margin: 0 0 8px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--color-ink, #1f2a24);
  overflow-wrap: anywhere;
}

.rec-related {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin-bottom: 7px;
}

.rec-related__label {
  font-size: 11.5px;
  color: var(--color-muted, #6b756f);
}

.rec-related__item {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  max-width: 100%;
  padding: 3px 7px;
  border-radius: 7px;
  background: var(--color-mist, #f2f6f3);
  color: var(--color-green, #12694d);
  font-size: 11.5px;
  line-height: 1.5;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rec-sources {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
  margin-bottom: 8px;
  font-size: 11.5px;
}

.rec-sources__label {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  color: var(--color-muted, #6b756f);
}

.rec-source-link {
  display: inline-flex;
  align-items: center;
  max-width: 100%;
  padding: 2px 7px;
  border-radius: 6px;
  background: #f0f6f9;
  color: #1e5f7a;
  font-size: 11.5px;
  line-height: 1.5;
  text-decoration: none;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rec-source-link:hover {
  text-decoration: underline;
}

.rec-card__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 4px;
}

.rec-card__actions .btn {
  min-height: 34px;
}

.panel-intro {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
}

.panel-title {
  margin: 0 0 4px;
  font-family: var(--font-display, inherit);
  font-size: 17px;
  color: var(--color-ink, #1f2a24);
}

.panel-desc {
  margin: 0;
  max-width: 640px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--color-ink-soft, #52605a);
}

.panel-intro .btn {
  flex-shrink: 0;
}

.candidate-group {
  margin-top: 12px;
}

.candidate-group .section-head {
  margin-bottom: 7px;
}

.candidate-list {
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.candidate-card {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  padding: 12px;
  border: 1px solid var(--color-line, #e7ece8);
  border-radius: 14px;
  background: #fff;
}

.candidate-card--decided {
  background: #fbfcfb;
}

.candidate-cover {
  flex: 0 0 auto;
  width: 52px;
  border-radius: 7px;
  overflow: hidden;
  box-shadow: 0 2px 7px rgba(8, 26, 19, 0.12);
}

.candidate-body {
  flex: 1;
  min-width: 0;
}

.candidate-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 4px;
}

.candidate-title {
  font-family: var(--font-display, inherit);
  font-size: 15.5px;
  font-weight: 650;
  line-height: 1.45;
  color: var(--color-ink, #1f2a24);
}

.candidate-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 9px;
  margin: 0 0 6px;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-muted, #6b756f);
}

.candidate-key-tag {
  color: var(--color-green, #12694d);
  font-weight: 600;
}

.candidate-reason {
  margin: 0 0 7px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--color-ink, #1f2a24);
  overflow-wrap: anywhere;
}

.candidate-decided-meta {
  margin: 0;
  font-size: 11.5px;
  color: var(--color-muted, #6b756f);
}

.candidate-card .rec-card__actions {
  margin-top: 7px;
}

.wish-toolbar {
  margin-bottom: 9px;
}

.wish-list {
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.wish-card {
  padding: 12px;
  border: 1px solid var(--color-line, #e7ece8);
  border-radius: 14px;
  background: #fff;
}

.wish-card.is-purchased {
  border-color: rgba(18, 105, 77, 0.25);
}

.wish-card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
}

.wish-card__title-wrap {
  min-width: 0;
}

.wish-card__title {
  margin: 0 0 4px;
  font-family: var(--font-display, inherit);
  font-size: 16px;
  line-height: 1.45;
  color: var(--color-ink, #1f2a24);
  overflow-wrap: anywhere;
}

.wish-card__badges {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
}

.wish-card__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 4px;
  flex-shrink: 0;
}

.wish-card__actions .btn {
  min-height: 32px;
  padding-left: 8px;
  padding-right: 8px;
  font-size: 12px;
}

.wish-icon-btn {
  width: 32px;
  height: 32px;
  color: var(--color-ink-soft, #52605a);
}

.wish-icon-btn--danger {
  color: var(--color-danger, #b42318);
}

.wish-card__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 10px;
  margin: 5px 0 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-ink-soft, #52605a);
}

.wish-card__note {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  margin: 7px 0 0;
  padding: 7px 9px;
  border-radius: 9px;
  background: var(--color-mist, #f2f6f3);
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--color-ink, #1f2a24);
  overflow-wrap: anywhere;
}

.wish-card__note svg {
  flex-shrink: 0;
  margin-top: 2px;
  color: var(--color-muted, #6b756f);
}

.wish-card__foot {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin-top: 8px;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-muted, #6b756f);
}

.wish-card__foot > span {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex-wrap: wrap;
}

.wish-card__purchased-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 9px;
  padding-top: 9px;
  border-top: 1px dashed var(--color-line, #e7ece8);
}

.wish-card__purchased-actions .form-hint {
  flex-basis: 100%;
  margin: 0;
}

.wish-card__converted {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 7px;
  margin-top: 9px;
  padding: 8px 10px;
  border-radius: 10px;
  background: var(--color-green-soft, #e4f2e9);
}

.wish-card__converted-label {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  font-size: 12px;
  font-weight: 600;
  color: var(--color-green, #12694d);
}

.convert-result {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.convert-result__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
}

.discover-foot {
  margin: 18px 0 0;
  font-size: 11.5px;
  line-height: 1.7;
  color: var(--color-muted, #6b756f);
  text-align: center;
}

.gen-sheet {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.gen-info-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.gen-info {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 9px 10px;
  border-radius: 10px;
  background: var(--color-mist, #f2f6f3);
}

.gen-info__label {
  font-size: 11px;
  color: var(--color-muted, #6b756f);
}

.gen-info strong {
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--color-ink, #1f2a24);
  overflow-wrap: anywhere;
}

.gen-focuses {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.gen-focuses__list {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.gen-progress {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0;
}

.discover-page .required {
  color: var(--color-danger, #b42318);
}

@media (max-width: 520px) {
  .discover-hero {
    flex-direction: column;
    gap: 12px;
  }

  .discover-hero__stats {
    align-self: stretch;
  }

  .hero-stat {
    flex: 1;
  }

  .panel-intro {
    flex-direction: column;
  }

  .rec-toolbar {
    flex-direction: column;
    align-items: stretch;
  }

  .rec-toolbar > .btn {
    align-self: flex-end;
  }

  .gen-info-grid {
    grid-template-columns: 1fr;
  }

  .wish-card__head {
    flex-direction: column;
  }

  .wish-card__actions {
    justify-content: flex-start;
  }

  .candidate-card {
    gap: 9px;
    padding: 10px;
  }

  .candidate-cover {
    width: 44px;
  }
}

@media (max-width: 360px) {
  .discover-tabs {
    gap: 3px;
  }

  .discover-tab {
    font-size: 12px;
    padding-left: 6px;
    padding-right: 6px;
  }
}
</style>
