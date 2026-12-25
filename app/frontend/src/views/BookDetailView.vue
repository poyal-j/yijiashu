<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import BaseSheet from '../components/BaseSheet.vue'
import BookCover from '../components/BookCover.vue'
import CopyOperationSheet from '../components/CopyOperationSheet.vue'
import CoverEditorSheet from '../components/CoverEditorSheet.vue'
import DeleteBookSheet from '../components/DeleteBookSheet.vue'
import EbookPanel from '../components/EbookPanel.vue'
import HistoryTimeline from '../components/HistoryTimeline.vue'
import Icon from '../components/Icon.vue'
import LevelPhotoPanel from '../components/LevelPhotoPanel.vue'
import PageHeader from '../components/PageHeader.vue'
import RolePicker from '../components/RolePicker.vue'
import SpineRow from '../components/SpineRow.vue'
import SplitVolumeSheet from '../components/SplitVolumeSheet.vue'
import StatusPill from '../components/StatusPill.vue'
import {
  ApiError,
  getEdition,
  getEditionHistory,
  getJob,
  getShelfLevel,
  getShelves,
  patchEdition,
  refreshEdition,
  reorderCopy,
  setEditionKey,
} from '../api'
import { auth, loadMeta } from '../auth'
import { P0_ENABLED } from '../features'
import {
  COPY_STATUS_LABEL,
  COPY_STATUS_TONE,
  FIELD_LABEL,
  INFO_STATUS_LABEL,
  INFO_STATUS_TONE,
} from '../constants'
import type { PillTone } from '../constants'
import { showToast, toastError } from '../toast'
import type {
  Author,
  Copy,
  CopyOperationMode,
  CopyOperationTarget,
  DeleteEditionResponse,
  EditionDetail,
  EditionPatchPayload,
  HistoryItem,
  JobStatus,
  JobSummary,
  SetVolumeItem,
  Shelf,
  ShelfLevelDetail,
  SplitCopyResponse,
  TocItem,
} from '../types'
import {
  displayPublishDate,
  formatAuthors,
  formatDateTime,
  formatMonth,
  isHttpUrl,
  sourceTypeLabel,
} from '../utils'

const route = useRoute()
const router = useRouter()

const bookId = computed(() => Number(route.params.id))

const edition = ref<EditionDetail | null>(null)
const loading = ref(true)
const error = ref('')
const notFound = ref(false)

type DetailTab = 'intro' | 'toc' | 'publish' | 'history'
const activeTab = ref<DetailTab>('intro')
const TABS: { key: DetailTab; label: string }[] = [
  { key: 'intro', label: '图书简介' },
  { key: 'toc', label: '目录' },
  { key: 'publish', label: '出版信息' },
  { key: 'history', label: '操作记录' },
]

const starBusy = ref(false)
const refreshing = ref(false)
const refreshConfirmOpen = ref(false)
const budgetNotice = ref('')
const coverOpen = ref(false)
const deleteOpen = ref(false)

const canDeleteBook = computed(() => edition.value?.can_delete !== false)
const deleteBlockReason = computed(() => edition.value?.delete_block_reason || '')

function onBookDeleted(result: DeleteEditionResponse): void {
  deleteOpen.value = false
  showToast(result.message || '已彻底删除', 'success')
  // 用 replace 避免返回到已删除的详情页
  void router.replace('/')
}

/* ------------------------------ 轮询 ------------------------------ */

const TERMINAL_JOB_STATUS: JobStatus[] = ['succeeded', 'needs_review', 'failed', 'canceled']
function isTerminal(status: JobStatus | undefined | null): boolean {
  return Boolean(status && TERMINAL_JOB_STATUS.includes(status))
}

const polling = {
  active: false,
  timer: 0 as number | undefined,
  kind: 'job' as 'job' | 'edition',
  attempts: 0,
}

function stopPolling(): void {
  polling.active = false
  if (polling.timer) {
    window.clearTimeout(polling.timer)
    polling.timer = undefined
  }
}

const isQuerying = computed(() => {
  const current = edition.value
  if (!current) return false
  if (current.active_job && !isTerminal(current.active_job.status)) return true
  return current.info_status === 'querying'
})

const lastJobFailed = computed(() => {
  const current = edition.value
  if (!current || isQuerying.value) return false
  return current.last_job?.status === 'failed'
})

// 无 ISBN 图书：手动录入，不参与联网查询；展示与操作需区别于扫码书目
const isNoIsbn = computed(() => Boolean(edition.value) && !edition.value?.isbn13)
// V1.1 杂志支持：977 期刊/杂志条码可直接入库，但不自动联网查询（需手动完善资料）
const isSerialIsbn = computed(() => Boolean(edition.value?.isbn13?.startsWith('977')))
const canLookup = computed(() => !isNoIsbn.value && !isSerialIsbn.value)
const isbnFieldLabel = computed(() => (isSerialIsbn.value ? '期刊条码' : 'ISBN'))

async function settleAfterJob(job: JobSummary): Promise<void> {
  stopPolling()
  const id = bookId.value
  try {
    const fresh = await getEdition(id)
    if (bookId.value !== id) return
    edition.value = fresh
    refreshHistoryIfLoaded()
    if (job.status === 'failed') {
      showToast(`资料查询失败${job.error ? `：${job.error}` : ''}，可稍后重新获取`, 'error')
    } else if (job.status === 'needs_review') {
      showToast('资料查询完成，存在待核对项', 'info')
    } else if (job.status === 'succeeded') {
      showToast('资料已更新', 'success')
    }
    resumePollingIfNeeded()
  } catch (err) {
    toastError(err, '资料状态刷新失败，请稍后重试')
  }
}

function startJobPolling(jobId: number): void {
  stopPolling()
  polling.active = true
  polling.kind = 'job'
  const tick = async (): Promise<void> => {
    if (!polling.active) return
    try {
      const { job } = await getJob(jobId)
      if (!polling.active) return
      const current = edition.value
      if (current) {
        current.active_job = isTerminal(job.status) ? null : job
        if (isTerminal(job.status)) current.last_job = job
      }
      if (isTerminal(job.status)) {
        await settleAfterJob(job)
        return
      }
    } catch (err) {
      if (!polling.active) return
      if (err instanceof ApiError && err.status === 401) {
        polling.active = false
        return
      }
    }
    if (polling.active) polling.timer = window.setTimeout(tick, 1800)
  }
  polling.timer = window.setTimeout(tick, 1000)
}

function startEditionPolling(): void {
  stopPolling()
  polling.active = true
  polling.kind = 'edition'
  polling.attempts = 0
  const tick = async (): Promise<void> => {
    if (!polling.active) return
    polling.attempts += 1
    const id = bookId.value
    try {
      const fresh = await getEdition(id)
      if (!polling.active || bookId.value !== id) return
      edition.value = fresh
      if (fresh.active_job && !isTerminal(fresh.active_job.status)) {
        startJobPolling(fresh.active_job.id)
        return
      }
      if (fresh.info_status !== 'querying') {
        stopPolling()
        if (fresh.info_status === 'not_found') showToast('未检索到可靠的公开资料，可手动补充', 'info')
        else showToast('资料状态已更新', 'success')
        return
      }
    } catch (err) {
      if (!polling.active) return
      if (err instanceof ApiError && err.status === 401) {
        polling.active = false
        return
      }
    }
    if (polling.active && polling.attempts < 40) {
      polling.timer = window.setTimeout(tick, 1800)
    } else {
      polling.active = false
    }
  }
  polling.timer = window.setTimeout(tick, 1500)
}

function resumePollingIfNeeded(): void {
  const current = edition.value
  if (!current) return
  if (current.active_job && !isTerminal(current.active_job.status)) {
    startJobPolling(current.active_job.id)
  } else if (current.info_status === 'querying') {
    startEditionPolling()
  }
}

/* ------------------------------ 加载 ------------------------------ */

function errorMessageOf(err: unknown, fallback = '加载失败，请稍后重试'): string {
  if (err && typeof err === 'object' && 'message' in err) {
    const message = String((err as { message?: unknown }).message ?? '')
    if (message) return message
  }
  return fallback
}

function resetTransient(): void {
  stopPolling()
  activeTab.value = 'intro'
  editOpen.value = false
  shelfOpen.value = false
  refreshConfirmOpen.value = false
  coverOpen.value = false
  budgetNotice.value = ''
  editError.value = ''
  versionConflict.value = false
  refreshError.value = ''
  copySheetOpen.value = false
  copySheetMode.value = null
  copySheetTarget.value = null
  copyReorderBusy.value = null
  splitOpen.value = false
  splitTargetCopy.value = null
  historySeq += 1
  historyItems.value = []
  historyTotal.value = 0
  historyLoading.value = false
  historyError.value = ''
  historyLoaded.value = false
  historyLimit.value = 20
}

async function loadEdition(): Promise<void> {
  const id = bookId.value
  resetTransient()
  if (!Number.isFinite(id) || id <= 0) {
    loading.value = false
    error.value = '无效的图书编号'
    edition.value = null
    return
  }
  loading.value = true
  error.value = ''
  notFound.value = false
  edition.value = null
  try {
    const fresh = await getEdition(id)
    if (bookId.value !== id) return
    edition.value = fresh
    loading.value = false
    resumePollingIfNeeded()
    if (fresh.title) document.title = `${fresh.title} · 一架书`
    if (!auth.meta) void loadMeta().catch(() => undefined)
  } catch (err) {
    if (bookId.value !== id) return
    loading.value = false
    const is404 = err instanceof ApiError && (err.status === 404 || err.code === 'NOT_FOUND')
    notFound.value = is404
    error.value = is404 ? '这本书可能已被移除，或链接有误。' : errorMessageOf(err)
  }
}

function onCoverUpdated(updated: EditionDetail): void {
  edition.value = updated
  refreshHistoryIfLoaded()
}

/** EbookPanel 上传 / 删除 / 状态变更后：刷新详情（title/ebooks/ebook_status）与操作记录。 */
function onEbookUpdated(): void {
  void refreshEditionQuiet()
  void refreshHistoryIfLoaded()
}

/* ------------------------------ 星标 / 重新获取 ------------------------------ */

async function toggleKey(): Promise<void> {
  const current = edition.value
  if (!current || starBusy.value) return
  starBusy.value = true
  try {
    const response = await setEditionKey(current.id, !current.key_flag)
    edition.value = response.edition
    showToast(response.edition.key_flag ? '已设为重点图书' : '已取消重点标记', 'success')
    refreshHistoryIfLoaded()
  } catch (err) {
    toastError(err, '重点标记更新失败，请稍后重试')
  } finally {
    starBusy.value = false
  }
}

const refreshError = ref('')

function openRefreshConfirm(): void {
  if (!edition.value || isQuerying.value || refreshing.value) return
  if (isNoIsbn.value) {
    showToast('无 ISBN 图书不支持联网查询，请直接编辑资料', 'info')
    return
  }
  if (isSerialIsbn.value) {
    showToast('期刊/杂志条码（977）不支持自动联网查询，请直接编辑资料', 'info')
    return
  }
  refreshError.value = ''
  budgetNotice.value = ''
  refreshConfirmOpen.value = true
}

async function doRefresh(): Promise<void> {
  if (!edition.value || refreshing.value) return
  refreshing.value = true
  refreshError.value = ''
  budgetNotice.value = ''
  try {
    const response = await refreshEdition(bookId.value)
    const merged: EditionDetail = {
      ...response.edition,
      active_job: response.edition.active_job ?? (isTerminal(response.job?.status) ? null : (response.job ?? null)),
    }
    edition.value = merged
    refreshConfirmOpen.value = false
    refreshHistoryIfLoaded()
    if (response.job && !isTerminal(response.job.status)) {
      showToast('已加入查询队列，正在后台获取资料', 'info')
      startJobPolling(response.job.id)
    } else {
      showToast('查询任务已提交', 'info')
      await loadEdition()
    }
  } catch (err) {
    refreshConfirmOpen.value = false
    if (err instanceof ApiError && err.code === 'BUDGET_EXHAUSTED') {
      budgetNotice.value = err.message || '预算已用尽，新的自动资料查询已暂停。'
      showToast(budgetNotice.value, 'error')
    } else {
      toastError(err, '重新获取失败，请稍后重试')
    }
  } finally {
    refreshing.value = false
  }
}

/* ------------------------------ 实体册 / 书架抽屉 ------------------------------ */

const primaryCopy = computed<Copy | null>(() => {
  const copies = edition.value?.copies ?? []
  return (
    copies.find((c) => c.status === 'on_shelf' && c.shelf_level_code) ??
    copies.find((c) => c.status === 'on_shelf') ??
    null
  )
})

const soldCopy = computed<Copy | null>(() => {
  const copies = edition.value?.copies ?? []
  return copies.find((c) => c.status === 'sold') ?? null
})

/** 收藏状态摘要：在架 x 册 / 已卖出 x 册 / 未收藏（无实体册时为未收藏）。 */
const copySummary = computed(() => {
  const current = edition.value
  const copies = current?.copies ?? []
  const onShelf = copies.filter((copy) => copy.status === 'on_shelf').length
  const sold = copies.filter((copy) => copy.status === 'sold').length
  const uncollected = copies.filter((copy) => copy.status === 'uncollected').length
  const pending = copies.filter((copy) => copy.status === 'pending_location').length
  return {
    onShelf,
    sold,
    uncollected,
    pending,
    hasCopies: copies.length > 0,
    isUncollected: current?.status_summary === 'uncollected',
  }
})

/** 实体册排序：在架按架位/层内顺序，其次已卖出，最后未收藏。 */
const sortedCopies = computed<Copy[]>(() => {
  const statusWeight: Record<string, number> = { on_shelf: 0, pending_location: 1, sold: 2, uncollected: 3 }
  return [...(edition.value?.copies ?? [])].sort((a, b) => {
    const wa = statusWeight[a.status] ?? 9
    const wb = statusWeight[b.status] ?? 9
    if (wa !== wb) return wa - wb
    if (a.status === 'on_shelf') {
      const levelCompare = (a.shelf_level_code ?? '').localeCompare(b.shelf_level_code ?? '')
      if (levelCompare !== 0) return levelCompare
      return (a.shelf_order ?? 0) - (b.shelf_order ?? 0)
    }
    if (a.status === 'sold') {
      return (b.sold_at ?? '').localeCompare(a.sold_at ?? '')
    }
    return a.id - b.id
  })
})

function onShelfSiblings(copy: Copy): Copy[] {
  return sortedCopies.value.filter(
    (item) => item.status === 'on_shelf' && item.shelf_level_code === copy.shelf_level_code,
  )
}

function canCopyReorder(copy: Copy, direction: 'up' | 'down'): boolean {
  if (copy.status !== 'on_shelf' || !copy.shelf_level_code) return false
  // 后端返回整层位置/总数时，按整层判断（上移/下移是跨书目的层内排序）
  if (typeof copy.layer_position === 'number' && typeof copy.layer_count === 'number') {
    return direction === 'up' ? copy.layer_position > 1 : copy.layer_position < copy.layer_count
  }
  const list = onShelfSiblings(copy)
  const index = list.findIndex((item) => item.id === copy.id)
  if (index < 0) return false
  return direction === 'up' ? index > 0 : index < list.length - 1
}

const shelfOpen = ref(false)
const shelfCode = ref('')
const shelfDetail = ref<ShelfLevelDetail | null>(null)
const shelfLoading = ref(false)
const shelfError = ref('')

const shelfTitle = computed(() =>
  shelfDetail.value ? `${shelfDetail.value.code} · ${shelfDetail.value.book_count} 册` : `${shelfCode.value || '本层'} · 层位书单`,
)

async function openShelf(code?: string): Promise<void> {
  const target = code || primaryCopy.value?.shelf_level_code || ''
  if (!target) return
  shelfCode.value = target
  shelfDetail.value = null
  shelfError.value = ''
  shelfOpen.value = true
  shelfLoading.value = true
  try {
    const detail = await getShelfLevel(target)
    if (shelfCode.value === target) shelfDetail.value = detail
  } catch (err) {
    if (shelfCode.value === target) shelfError.value = errorMessageOf(err, '本层书单加载失败')
  } finally {
    if (shelfCode.value === target) shelfLoading.value = false
  }
}

function retryShelf(): void {
  void openShelf(shelfCode.value)
}

function onShelfPhotoUpdated(url: string | null): void {
  if (shelfDetail.value) shelfDetail.value.photo_url = url
}

function goScanFromShelf(): void {
  const code = shelfCode.value
  shelfOpen.value = false
  void router.push({ path: '/scan', query: { mode: 'continuous', level: code } })
}

function goBookFromShelf(editionId: number): void {
  shelfOpen.value = false
  if (editionId !== bookId.value) void router.push(`/books/${editionId}`)
}

/* ------------------------------ 实体册操作（移动/排序/卖出/上架/分册标签，V1.0 补齐） ------------------------------ */

const copySheetOpen = ref(false)
const copySheetMode = ref<CopyOperationMode | null>(null)
const copySheetTarget = ref<CopyOperationTarget | null>(null)
const copyReorderBusy = ref<number | null>(null)
const detailShelves = ref<Shelf[]>([])
const detailShelvesLoading = ref(false)
const detailShelvesError = ref('')

async function loadDetailShelves(): Promise<void> {
  if (detailShelvesLoading.value) return
  detailShelvesLoading.value = true
  detailShelvesError.value = ''
  try {
    const response = await getShelves()
    detailShelves.value = response.items ?? []
  } catch (err) {
    detailShelvesError.value = errorMessageOf(err, '层位列表加载失败，请重试')
  } finally {
    detailShelvesLoading.value = false
  }
}

/** 静默刷新详情（实体册操作/电子书等局部更新后），不清空当前 Tab 与表单。 */
async function refreshEditionQuiet(): Promise<void> {
  const id = bookId.value
  try {
    const fresh = await getEdition(id)
    if (bookId.value !== id) return
    edition.value = fresh
    if (fresh.title) document.title = `${fresh.title} · 一架书`
  } catch (err) {
    toastError(err, '详情刷新失败，请重新加载页面')
  }
}

async function copyReorder(copy: Copy, direction: 'up' | 'down'): Promise<void> {
  if (copyReorderBusy.value !== null || !canCopyReorder(copy, direction)) return
  copyReorderBusy.value = copy.id
  try {
    await reorderCopy(copy.id, direction)
    showToast(direction === 'up' ? '已上移一位' : '已下移一位', 'success')
    await refreshEditionQuiet()
    void refreshHistoryIfLoaded()
  } catch (err) {
    toastError(err, direction === 'up' ? '上移失败，请稍后重试' : '下移失败，请稍后重试')
    await refreshEditionQuiet()
  } finally {
    copyReorderBusy.value = null
  }
}

function openCopyOp(copy: Copy, mode: CopyOperationMode): void {
  if (copyReorderBusy.value !== null) return
  copySheetTarget.value = copy
  copySheetMode.value = mode
  copySheetOpen.value = true
  if (mode === 'move' || mode === 'reshelve') {
    void loadDetailShelves()
  }
}

function closeCopyOp(): void {
  copySheetOpen.value = false
  copySheetMode.value = null
  copySheetTarget.value = null
}

async function onCopyOpDone(payload: {
  mode: CopyOperationMode
  copy: Copy
  edition?: EditionDetail
}): Promise<void> {
  const { mode, copy } = payload
  closeCopyOp()
  if (mode === 'move') {
    showToast(`已移动到 ${copy.shelf_level_code || '目标层'} 末尾`, 'success')
  } else if (mode === 'reshelve') {
    showToast(`已重新上架到 ${copy.shelf_level_code || '目标层'}`, 'success')
  } else if (mode === 'sell') {
    showToast(`已标记为已卖出${copy.last_location_code ? `（原位置 ${copy.last_location_code}）` : ''}`, 'success')
  } else {
    showToast(copy.volume_label ? `已保存分册标签「${copy.volume_label}」` : '已清除分册标签', 'success')
  }
  if (payload.edition) {
    edition.value = payload.edition
  } else {
    await refreshEditionQuiet()
  }
  void refreshHistoryIfLoaded()
}

/* ------------------------------ 分册独立书目（方案 B，2026-12-18） ------------------------------ */

const splitOpen = ref(false)
const splitTargetCopy = ref<Copy | null>(null)

const copyTotal = computed(() => edition.value?.copy_count ?? edition.value?.copies?.length ?? 0)
const showSplitAction = computed(() => copyTotal.value > 1)
const splitBlocked = computed(() => edition.value?.can_split === false)
const splitBlockedReason = computed(
  () => edition.value?.split_block_reason || '当前状态不能拆为分册（如关联 P0 冻结样本或资料查询中）。',
)
const splitButtonTitle = computed(() =>
  splitBlocked.value ? splitBlockedReason.value : '将这一册拆为独立分册书目（同 ISBN、同套装，不继承电子书）',
)

const setVolumes = computed<SetVolumeItem[]>(() => edition.value?.set_volumes ?? [])
const setTotalVolumes = computed<number | null>(() => {
  const total = edition.value?.set_total_volumes
  return typeof total === 'number' && total > 0 ? total : null
})
const setHeldCount = computed(() => setVolumes.value.length)
const setMissingCount = computed(() =>
  setTotalVolumes.value ? Math.max(0, setTotalVolumes.value - setHeldCount.value) : 0,
)
const missingVolumeNumbers = computed<number[]>(() => {
  const total = setTotalVolumes.value
  if (!total || setMissingCount.value <= 0) return []
  const used = new Set<number>()
  for (const volume of setVolumes.value) {
    if (typeof volume.volume_index === 'number' && volume.volume_index >= 1 && volume.volume_index <= total) {
      used.add(volume.volume_index)
    }
  }
  // 只有全部已登记分册都带有效序号时才尝试推断缺哪几册，避免在部分分册未标序号时给出误导性的册号。
  if (used.size === 0 || used.size !== setVolumes.value.length) return []
  const missing: number[] = []
  for (let i = 1; i <= total; i += 1) {
    if (!used.has(i)) missing.push(i)
  }
  return missing
})
const missingVolumeText = computed(() => {
  if (setMissingCount.value <= 0) return ''
  const nums = missingVolumeNumbers.value
  if (nums.length > 0 && nums.length <= 9) return `缺第 ${nums.join('、')} 册`
  return `缺 ${setMissingCount.value} 册`
})

function isCurrentVolume(volume: SetVolumeItem): boolean {
  return Boolean(volume.is_current) || volume.id === edition.value?.id
}

function volumeStatusLabel(volume: SetVolumeItem): string {
  return COPY_STATUS_LABEL[volume.status_summary] ?? volume.status_summary ?? '—'
}

function volumeStatusTone(volume: SetVolumeItem): PillTone {
  return COPY_STATUS_TONE[volume.status_summary] ?? 'muted'
}

function openSplit(copy: Copy): void {
  if (copyReorderBusy.value !== null || splitBlocked.value) return
  splitTargetCopy.value = copy
  splitOpen.value = true
}

function closeSplit(): void {
  splitOpen.value = false
  splitTargetCopy.value = null
}

async function onSplitDone(result: SplitCopyResponse): Promise<void> {
  splitOpen.value = false
  splitTargetCopy.value = null
  const newEdition = result.edition
  const label = newEdition?.volume_label ? `（${newEdition.volume_label}）` : ''
  showToast(result.message || `已拆分出分册《${newEdition?.title || '新分册'}》${label}`, 'success')
  if (newEdition?.id) void router.push(`/books/${newEdition.id}`)
}

function onSplitStale(): void {
  // 409（源书目已变化/被冻结/查询中）：静默刷新详情，让按钮禁用原因与册数保持最新。
  void refreshEditionQuiet()
}

/* ------------------------------ 操作记录（V1.0 补齐） ------------------------------ */

const historyItems = ref<HistoryItem[]>([])
const historyTotal = ref(0)
const historyLoading = ref(false)
const historyError = ref('')
const historyLoaded = ref(false)
const historyLimit = ref(20)
let historySeq = 0

const visibleHistory = computed(() => historyItems.value.slice(0, historyLimit.value))

async function loadEditionHistory(silent = false): Promise<void> {
  if (historyLoading.value) return
  const id = bookId.value
  const seq = ++historySeq
  if (!silent) {
    historyLoading.value = true
    historyError.value = ''
  }
  try {
    const response = await getEditionHistory(id, { limit: 50 })
    if (seq !== historySeq || bookId.value !== id) return
    historyItems.value = response.items ?? []
    historyTotal.value = typeof response.total === 'number' ? response.total : historyItems.value.length
    historyLoaded.value = true
    historyError.value = ''
  } catch (err) {
    if (seq !== historySeq || bookId.value !== id) return
    if (!silent) historyError.value = errorMessageOf(err, '操作记录加载失败，请稍后重试')
  } finally {
    if (seq === historySeq && !silent) historyLoading.value = false
  }
}

/** 所有修改入口保存后：若操作记录已加载或正在查看，则静默刷新。 */
function refreshHistoryIfLoaded(): void {
  if (historyLoaded.value || activeTab.value === 'history') {
    void loadEditionHistory(true)
  }
}

/* ------------------------------ 编辑资料 ------------------------------ */

const editOpen = ref(false)
const editSaving = ref(false)
const editError = ref('')
const versionConflict = ref(false)
const origin = ref<EditionDetail | null>(null)

const form = reactive({
  title: '',
  subtitle: '',
  original_title: '',
  edition_statement: '',
  publisher: '',
  publish_date: '',
  binding: '',
  pages: '',
  price: '',
  language: '',
  set_name: '',
  volume_label: '',
  volume_index: '',
  volume_total: '',
  category_l1: '',
  category_l2: '',
  tagsText: '',
  description: '',
  author_bio: '',
})

interface AuthorRow {
  name: string
  role: string
}

interface TocRow {
  level: number
  title: string
}

const authorRows = ref<AuthorRow[]>([])
const tocRows = ref<TocRow[]>([])

const taxonomyList = computed(() => auth.meta?.taxonomy ?? [])

const l1Options = computed(() => {
  const names = taxonomyList.value.map((item) => item.name)
  if (form.category_l1 && !names.includes(form.category_l1)) names.push(form.category_l1)
  return names
})

const l2Options = computed(() => {
  const parent = taxonomyList.value.find((item) => item.name === form.category_l1)
  const names = (parent?.children ?? []).map((item) => item.name)
  if (form.category_l2 && !names.includes(form.category_l2)) names.push(form.category_l2)
  return names
})

const showL2Select = computed(() => l2Options.value.length > 0)

function initEditForm(ed: EditionDetail): void {
  form.title = ed.title ?? ''
  form.subtitle = ed.subtitle ?? ''
  form.original_title = ed.original_title ?? ''
  form.edition_statement = ed.edition_statement ?? ''
  form.publisher = ed.publisher ?? ''
  form.publish_date = ed.publish_date ?? ''
  form.binding = ed.binding ?? ''
  form.pages = ed.pages !== null && ed.pages !== undefined ? String(ed.pages) : ''
  form.price = ed.price ?? ''
  form.language = ed.language ?? ''
  form.set_name = ed.set_name ?? ''
  form.volume_label = ed.volume_label ?? ''
  form.volume_index = ed.volume_index !== null && ed.volume_index !== undefined ? String(ed.volume_index) : ''
  form.volume_total = ed.volume_total !== null && ed.volume_total !== undefined ? String(ed.volume_total) : ''
  form.category_l1 = ed.category_l1 ?? ''
  form.category_l2 = ed.category_l2 ?? ''
  form.tagsText = (ed.tags ?? []).join('、')
  form.description = ed.description ?? ''
  form.author_bio = ed.author_bio ?? ''
  authorRows.value = (ed.authors ?? []).length
    ? ed.authors.map((author) => ({ name: author.name ?? '', role: author.role ?? '' }))
    : [{ name: '', role: '主编' }]
  tocRows.value = (ed.toc ?? []).map((item) => ({ level: item.level === 2 ? 2 : 1, title: item.title ?? '' }))
}

function openEdit(): void {
  const current = edition.value
  if (!current) return
  stopPolling()
  origin.value = current
  initEditForm(current)
  editError.value = ''
  versionConflict.value = false
  editOpen.value = true
  if (!auth.meta) void loadMeta().catch(() => undefined)
}

function closeEdit(): void {
  if (editSaving.value) return
  editOpen.value = false
  editError.value = ''
  versionConflict.value = false
  resumePollingIfNeeded()
}

function addAuthor(): void {
  authorRows.value.push({ name: '', role: '' })
}

function removeAuthor(index: number): void {
  authorRows.value.splice(index, 1)
}

function addToc(): void {
  tocRows.value.push({ level: 1, title: '' })
}

function removeToc(index: number): void {
  tocRows.value.splice(index, 1)
}

watch(
  () => form.category_l1,
  (next, prev) => {
    if (!editOpen.value || prev === undefined || next === prev) return
    const parent = taxonomyList.value.find((item) => item.name === next)
    const names = (parent?.children ?? []).map((item) => item.name)
    if (form.category_l2 && !names.includes(form.category_l2)) form.category_l2 = ''
  },
)

function buildPatch(): { patch: EditionPatchPayload | null; error: string } {
  const base = origin.value
  if (!base) return { patch: null, error: '资料尚未加载完成，请稍后重试' }
  const title = form.title.trim()
  if (!title) return { patch: null, error: '请填写书名' }

  const changes: Record<string, unknown> = {}
  let changed = false

  function applyText(key: string, value: string, original: string | null | undefined): void {
    const next = value.trim()
    if (next !== (original ?? '').trim()) {
      changes[key] = next || null
      changed = true
    }
  }

  function applyInt(key: string, label: string, value: string, original: number | null | undefined): string | null {
    const raw = value.trim()
    let next: number | null = null
    if (raw) {
      if (!/^\d+$/.test(raw)) return `${label}需填写非负整数`
      next = Number(raw)
    }
    if (next !== (original ?? null)) {
      changes[key] = next
      changed = true
    }
    return null
  }

  // 书名必填，单独处理
  if (title !== (base.title ?? '').trim()) {
    changes.title = title
    changed = true
  }
  applyText('subtitle', form.subtitle, base.subtitle)
  applyText('original_title', form.original_title, base.original_title)
  applyText('edition_statement', form.edition_statement, base.edition_statement)
  applyText('publisher', form.publisher, base.publisher)
  applyText('publish_date', form.publish_date, base.publish_date)
  applyText('binding', form.binding, base.binding)
  // 服务端 pages 为字符串（如 "204"）；按文本提交，避免 422。
  applyText('pages', form.pages, base.pages !== null && base.pages !== undefined ? String(base.pages) : null)
  applyText('price', form.price, base.price)
  applyText('language', form.language, base.language)
  applyText('set_name', form.set_name, base.set_name)
  applyText('volume_label', form.volume_label, base.volume_label)
  applyText('category_l1', form.category_l1, base.category_l1)
  applyText('category_l2', form.category_l2, base.category_l2)
  applyText('description', form.description, base.description)
  applyText('author_bio', form.author_bio, base.author_bio)

  const intError =
    applyInt('volume_index', '分册序号', form.volume_index, base.volume_index) ??
    applyInt('volume_total', '分册总数', form.volume_total, base.volume_total)
  if (intError) return { patch: null, error: intError }

  const nextAuthors: Author[] = authorRows.value
    .map((row) => ({ name: row.name.trim(), role: row.role.trim() || null }))
    .filter((row) => row.name)
  const originAuthors: Author[] = (base.authors ?? []).map((author) => ({
    name: (author.name ?? '').trim(),
    role: (author.role ?? '').trim() || null,
  }))
  if (JSON.stringify(nextAuthors) !== JSON.stringify(originAuthors)) {
    changes.authors = nextAuthors
    changed = true
  }

  const nextToc: TocItem[] = tocRows.value
    .map((row) => ({ level: row.level === 2 ? 2 : 1, title: row.title.trim() }))
    .filter((row) => row.title)
  const originToc: TocItem[] = (base.toc ?? [])
    .map((item) => ({ level: item.level === 2 ? 2 : 1, title: (item.title ?? '').trim() }))
    .filter((item) => item.title)
  if (JSON.stringify(nextToc) !== JSON.stringify(originToc)) {
    changes.toc = nextToc
    changed = true
  }

  const nextTags = Array.from(
    new Set(
      form.tagsText
        .split(/[、,，;；]+/)
        .map((tag) => tag.trim())
        .filter(Boolean),
    ),
  )
  const originTags = (base.tags ?? []).map((tag) => (tag ?? '').trim()).filter(Boolean)
  if (JSON.stringify(nextTags) !== JSON.stringify(originTags)) {
    changes.tags = nextTags
    changed = true
  }

  if (!changed) return { patch: null, error: '' }
  return { patch: { version: base.version, ...changes } as EditionPatchPayload, error: '' }
}

async function saveEdit(): Promise<void> {
  if (editSaving.value) return
  editError.value = ''
  versionConflict.value = false
  const { patch, error: validationError } = buildPatch()
  if (validationError) {
    editError.value = validationError
    return
  }
  if (!patch) {
    editOpen.value = false
    showToast('没有修改任何内容', 'info')
    resumePollingIfNeeded()
    return
  }
  editSaving.value = true
  try {
    const updated = await patchEdition(bookId.value, patch)
    edition.value = updated
    editOpen.value = false
    showToast(
      P0_ENABLED && updated.p0_sample_ids?.length ? '资料已保存；关联 P0 样本已标记为需人工干预' : '资料已保存',
      'success',
    )
    refreshHistoryIfLoaded()
    resumePollingIfNeeded()
  } catch (err) {
    if (err instanceof ApiError) {
      if (err.code === 'VERSION_CONFLICT' || err.status === 409) {
        versionConflict.value = err.code === 'VERSION_CONFLICT'
        editError.value = err.message || '资料已被其他成员修改，请刷新后重试'
      } else {
        editError.value = err.message || '保存失败，请稍后重试'
      }
    } else {
      editError.value = '保存失败，请检查网络后重试'
    }
  } finally {
    editSaving.value = false
  }
}

async function reloadLatest(): Promise<void> {
  editError.value = ''
  versionConflict.value = false
  try {
    const fresh = await getEdition(bookId.value)
    edition.value = fresh
    origin.value = fresh
    initEditForm(fresh)
    showToast('已载入最新资料，请在此基础上重新修改', 'info')
  } catch (err) {
    toastError(err, '刷新最新资料失败，请稍后重试')
  }
}

/* ------------------------------ 文案辅助 ------------------------------ */

const infoLabel = computed(() => (edition.value ? INFO_STATUS_LABEL[edition.value.info_status] ?? edition.value.info_status : ''))
const infoTone = computed(() => (edition.value ? INFO_STATUS_TONE[edition.value.info_status] ?? 'muted' : 'muted'))

const heroTags = computed(() => {
  const current = edition.value
  if (!current) return []
  const list = [current.category_l1, current.category_l2, ...(current.tags ?? [])]
    .map((tag) => (tag ?? '').trim())
    .filter(Boolean)
  return Array.from(new Set(list))
})

const missingLabels = computed(() => {
  const current = edition.value
  if (!current) return []
  return (current.missing_fields ?? []).map((field) => FIELD_LABEL[field] ?? field)
})

const manualLabels = computed(() => {
  const current = edition.value
  if (!current) return []
  return (current.manual_fields ?? []).map((field) => FIELD_LABEL[field] ?? field)
})

const primaryLocationLabel = computed(() => {
  const copy = primaryCopy.value
  if (!copy) return ''
  return copy.location_label || (copy.shelf_level_code ? `${copy.shelf_level_code} 层` : '位置待确认')
})

const copyStatusLabel = (copy: Copy): string => COPY_STATUS_LABEL[copy.status] ?? copy.status
const copyStatusTone = (copy: Copy) => COPY_STATUS_TONE[copy.status] ?? 'muted'

const introText = computed(() => edition.value?.description?.trim() ?? '')
const aiSummary = computed(() => edition.value?.ai_summary?.trim() ?? '')
const authorBio = computed(() => edition.value?.author_bio?.trim() ?? '')

function hostOf(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, '')
  } catch {
    return url
  }
}

function fieldLabel(field: string): string {
  return FIELD_LABEL[field] ?? field
}

function focusTab(tab: DetailTab): void {
  activeTab.value = tab
  if (tab === 'history') {
    if (!historyLoaded.value) void loadEditionHistory()
    else void loadEditionHistory(true)
  }
}

/* ------------------------------ 生命周期 ------------------------------ */

watch(
  bookId,
  () => {
    void loadEdition()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  stopPolling()
})
</script>

<template>
  <div class="page page--detail">
    <PageHeader title="图书详情" back center fallback="/">
      <template #right>
        <button
          v-if="edition"
          type="button"
          class="icon-btn star-btn"
          :class="{ 'is-on': edition.key_flag }"
          :aria-label="edition.key_flag ? '取消重点标记' : '设为重点图书'"
          :aria-pressed="edition.key_flag"
          :title="edition.key_flag ? '取消重点标记' : '设为重点图书'"
          :disabled="starBusy"
          @click="toggleKey"
        >
          <span v-if="starBusy" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="star" :size="22" :filled="edition.key_flag" />
        </button>
      </template>
    </PageHeader>

    <!-- 加载中 -->
    <div v-if="loading" class="detail-loading" aria-hidden="true">
      <div class="detail-loading__hero">
        <div class="skeleton detail-loading__cover" />
        <div class="detail-loading__lines">
          <div class="skeleton" style="height: 14px; width: 32%" />
          <div class="skeleton" style="height: 24px; width: 82%; margin-top: 12px" />
          <div class="skeleton" style="height: 13px; width: 56%; margin-top: 12px" />
          <div class="skeleton" style="height: 13px; width: 44%; margin-top: 8px" />
        </div>
      </div>
      <div class="skeleton" style="height: 66px; border-radius: 14px; margin-top: 18px" />
      <div class="skeleton" style="height: 44px; width: 70%; margin-top: 26px" />
      <div class="skeleton" style="height: 13px; width: 100%; margin-top: 18px" />
      <div class="skeleton" style="height: 13px; width: 92%; margin-top: 10px" />
      <div class="skeleton" style="height: 13px; width: 64%; margin-top: 10px" />
    </div>

    <!-- 加载失败 -->
    <div v-else-if="error || !edition" class="empty detail-error">
      <span class="empty__icon"><Icon :name="notFound ? 'lib' : 'alert'" :size="24" /></span>
      <p class="empty__title">{{ notFound ? '没有找到这本书' : '图书详情加载失败' }}</p>
      <p class="empty__desc">{{ error }}</p>
      <div class="empty__actions">
        <button v-if="!notFound" type="button" class="btn btn--primary btn--sm" @click="loadEdition">
          重新加载
        </button>
        <RouterLink to="/" class="btn btn--outline btn--sm">返回书库</RouterLink>
      </div>
    </div>

    <template v-else>
      <!-- 书目头图 -->
      <section class="detail-hero" aria-label="书目信息">
        <div class="detail-cover">
          <BookCover :book="edition" eager />
          <button type="button" class="cover-edit-btn" @click="coverOpen = true">
            <Icon name="camera" :size="14" />更换封面
          </button>
        </div>
        <div class="detail-info">
          <div class="detail-pills">
            <StatusPill
              :label="infoLabel"
              :tone="infoTone"
              :spinner="isQuerying"
              :dot="!isQuerying"
              :pulse="isQuerying"
            />
            <span v-if="edition.key_flag" class="tag tag--green">
              <Icon name="star" :size="11" filled />重点图书
            </span>
            <span v-if="isNoIsbn" class="tag tag--outline">无 ISBN · 手动录入</span>
            <span v-if="isSerialIsbn" class="tag tag--outline">期刊 / 杂志（977）</span>
            <span v-if="edition.manual_fields?.length" class="tag tag--outline">含人工修改</span>
          </div>
          <h2 class="detail-title">{{ edition.title || '书名待补充' }}</h2>
          <p v-if="edition.subtitle" class="detail-subtitle">{{ edition.subtitle }}</p>
          <p v-if="edition.original_title" class="detail-original">原书名：{{ edition.original_title }}</p>
          <p class="detail-meta-line">
            <template v-if="edition.edition_statement">{{ edition.edition_statement }}</template>
            <template v-if="edition.edition_statement && (edition.publisher || edition.publish_date)"> · </template>
            <template v-if="edition.publisher">{{ edition.publisher }}</template>
            <template v-if="edition.publisher && edition.publish_date"> · </template>
            <template v-if="edition.publish_date">{{ displayPublishDate(edition.publish_date) }}</template>
            <template v-if="!edition.edition_statement && !edition.publisher && !edition.publish_date">出版信息待补充</template>
          </p>
          <p class="detail-authors" :class="{ 'is-empty': !edition.authors?.length }">
            {{ formatAuthors(edition.authors) }}
          </p>
          <div v-if="heroTags.length" class="detail-tags">
            <span v-for="tag in heroTags" :key="tag" class="tag">{{ tag }}</span>
          </div>
        </div>
      </section>

      <!-- 地址卡 / 收藏状态 -->
      <button
        v-if="primaryCopy"
        type="button"
        class="address-card"
        :disabled="!primaryCopy.shelf_level_code"
        :aria-label="`查看书架层位 ${primaryCopy.shelf_level_code || ''}`"
        @click="openShelf()"
      >
        <span class="address-card__icon"><Icon name="case" :size="26" /></span>
        <span class="address-card__main">
          <b class="mono">{{ primaryCopy.shelf_level_code || '在架' }}</b>
          <span class="address-card__label">{{ primaryLocationLabel }}</span>
        </span>
        <span class="address-card__more">
          {{ primaryCopy.shelf_level_code ? '查看书架' : '位置待确认' }}
          <Icon v-if="primaryCopy.shelf_level_code" name="go" :size="15" />
        </span>
      </button>
      <div v-else class="address-card address-card--muted">
        <span class="address-card__icon">
          <Icon :name="soldCopy ? 'mark' : 'lock'" :size="24" />
        </span>
        <span class="address-card__main">
          <b>{{ soldCopy ? '已卖出' : '未收藏' }}</b>
          <span class="address-card__label">
            <template v-if="soldCopy">
              原位置 {{ soldCopy.last_location_code || '—' }}<template v-if="soldCopy.sold_at"> · 售出 {{ formatMonth(soldCopy.sold_at) }}</template>；保留书目资料。
            </template>
            <template v-else>有书目记录，暂无在架实体册。</template>
          </span>
        </span>
      </div>

      <!-- 提示区 -->
      <div class="detail-alerts">
        <div v-if="isQuerying" class="notice notice--green">
          <span class="spinner spinner--sm notice__icon" aria-hidden="true" />
          <div class="notice__body">
            <span class="notice__title">正在联网查询资料</span> · 通常需要十几秒；完成后本页会自动更新，期间可以继续浏览或编辑。
          </div>
        </div>
        <div v-else-if="budgetNotice" class="notice notice--warn">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            {{ budgetNotice }}
            <RouterLink to="/me" class="link">前往 AI 设置提高预算</RouterLink>
          </div>
        </div>
        <div v-else-if="lastJobFailed" class="notice notice--danger">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">上次资料查询失败</span>
            <template v-if="edition.last_job?.error">：{{ edition.last_job.error }}</template>
            。已有资料不会被清空，可稍后重新获取。
          </div>
        </div>

        <div v-if="isNoIsbn" class="notice notice--mist">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">无 ISBN 图书（手动录入）</span>：不参与联网查询；可点击「编辑资料」补充信息，或点击封面下方「更换封面」拍照/上传封面。
          </div>
        </div>
        <div v-if="isSerialIsbn" class="notice notice--mist" data-serial-notice>
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">期刊 / 杂志条码（977）</span>：可正常入库与查重，但不自动联网查询；请点击「编辑资料」补充刊名、期号、出版信息，或上传封面。
          </div>
        </div>
        <div v-if="edition.info_status === 'needs_review'" class="notice notice--warn">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">资料待核对</span>：存在冲突或关键字段缺少可靠来源，请对照实物确认后编辑资料。
          </div>
        </div>
        <div v-else-if="edition.info_status === 'pending_info'" class="notice notice--warn">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">资料待补充</span>：仍有缺项未填写，可手动编辑补充{{ canLookup ? '，或重新获取资料' : '' }}。
          </div>
        </div>
        <div v-else-if="edition.info_status === 'not_found'" class="notice notice--mist">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">未匹配到可靠的公开资料</span>：系统没有自动填写任何事实字段；可对照实物手动编辑，或稍后重新获取。
          </div>
        </div>

        <!-- 冲突 -->
        <div v-if="edition.conflicts?.length" class="notice notice--warn conflict-box">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            <div class="notice__title">资料存在 {{ edition.conflicts.length }} 项冲突</div>
            <div v-for="(conflict, index) in edition.conflicts" :key="`${conflict.field}-${index}`" class="conflict-item">
              <div class="conflict-item__head">
                <span class="conflict-item__field">{{ fieldLabel(conflict.field) }}</span>
                <span class="conflict-item__values">{{ (conflict.values ?? []).join(' / ') }}</span>
              </div>
              <div v-if="conflict.sources?.length" class="conflict-item__sources">
                来源：
                <template v-for="(src, sIndex) in conflict.sources" :key="`${src}-${sIndex}`">
                  <a
                    v-if="isHttpUrl(src)"
                    :href="src"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="link"
                  >{{ hostOf(src) }}</a>
                  <span v-else class="muted">{{ hostOf(src) }}</span>
                  <span v-if="sIndex < conflict.sources.length - 1" class="muted">、</span>
                </template>
              </div>
            </div>
            <p class="conflict-hint">修改冲突字段并保存后，该字段冲突将视为已人工确认。</p>
          </div>
        </div>

        <!-- 缺项 -->
        <div v-if="missingLabels.length" class="notice notice--mist">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">资料缺项</span>：{{ missingLabels.join('、') }}。可手动补充{{ canLookup ? '或重新获取资料' : '' }}。
          </div>
        </div>

        <!-- P0 关联提示 -->
        <div v-if="P0_ENABLED && edition.p0_sample_ids?.length" class="notice notice--green">
          <Icon name="shield" :size="16" class="notice__icon" />
          <div class="notice__body p0-hint">
            <span>
              <span class="notice__title">已纳入入库验证</span>
              <template v-if="edition.p0_sample_ids.length === 1">（样本 #{{ edition.p0_sample_ids[0] }}）</template>
              <template v-else>（样本 {{ edition.p0_sample_ids.map((id) => `#${id}`).join('、') }}）</template>
              ：请对照实物核对版本、作者与出版社。
            </span>
            <RouterLink
              :to="{ path: '/p0', query: { sample: edition.p0_sample_ids[0] } }"
              class="btn btn--soft btn--xs"
            >
              去核对<Icon name="go" :size="13" />
            </RouterLink>
          </div>
        </div>
      </div>

      <!-- 桌面端操作按钮 -->
      <div class="detail-actions">
        <button type="button" class="btn btn--outline btn--sm" @click="openEdit">
          <Icon name="pen" :size="15" />编辑资料
        </button>
        <button
          v-if="canLookup"
          type="button"
          class="btn btn--primary btn--sm"
          :disabled="isQuerying || refreshing"
          @click="openRefreshConfirm"
        >
          <span v-if="refreshing" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="refresh" :size="15" />
          {{ isQuerying ? '资料查询中…' : '重新获取资料' }}
        </button>
      </div>

      <!-- 实体册位置与操作（V1.0：收藏状态摘要 + 移动/排序/卖出/重新上架/分册标签） -->
      <section v-if="edition" class="detail-section" aria-label="实体册位置">
        <div class="section-head">
          <h3 class="section-title">实体册位置</h3>
          <span class="section-hint">共 {{ edition.copies.length }} 册 · 按架位排序</span>
        </div>

        <!-- 收藏状态摘要 -->
        <div class="copy-summary" data-copy-summary>
          <span class="copy-summary__item" :class="{ 'is-on': copySummary.onShelf > 0 }">
            <span class="copy-summary__dot" aria-hidden="true" />在书架 <b>{{ copySummary.onShelf }}</b> 册
          </span>
          <span class="copy-summary__item" :class="{ 'is-sold': copySummary.sold > 0 }">
            <span class="copy-summary__dot" aria-hidden="true" />已卖出 <b>{{ copySummary.sold }}</b> 册
          </span>
          <span v-if="copySummary.pending > 0" class="copy-summary__item is-pending" data-copy-summary-pending>
            <span class="copy-summary__dot" aria-hidden="true" />待定位 <b>{{ copySummary.pending }}</b> 册
          </span>
          <span class="copy-summary__item" :class="{ 'is-uncollected': copySummary.isUncollected }">
            <span class="copy-summary__dot" aria-hidden="true" />未收藏<template v-if="copySummary.hasCopies"> <b>{{ copySummary.uncollected }}</b> 册</template>
          </span>
        </div>

        <div v-if="sortedCopies.length" class="copy-list">
          <div
            v-for="copy in sortedCopies"
            :key="copy.id"
            class="copy-row"
            :data-copy-id="copy.id"
            :data-copy-status="copy.status"
          >
            <span class="copy-row__dot" :class="`is-${copy.status}`" aria-hidden="true" />
            <div class="copy-row__main">
              <div class="copy-row__title">
                <span>{{ copy.volume_label ? `分册「${copy.volume_label}」` : '普通本' }}</span>
                <StatusPill :label="copyStatusLabel(copy)" :tone="copyStatusTone(copy)" :dot="copy.status === 'on_shelf'" />
              </div>
              <div class="copy-row__sub">
                <template v-if="copy.status === 'on_shelf'">
                  {{ copy.location_label || copy.shelf_level_code || '位置待确认' }}
                </template>
                <template v-else-if="copy.status === 'sold'">
                  原位置 {{ copy.last_location_code || '—' }}<template v-if="copy.sold_at"> · 售出 {{ formatMonth(copy.sold_at) }}</template>
                  <template v-if="copy.sold_note"> · {{ copy.sold_note }}</template>
                </template>
                <template v-else-if="copy.status === 'pending_location'">
                  暂不上架（待定位）<template v-if="copy.last_location_code"> · 原位置 {{ copy.last_location_code }}</template> · 可在下方「重新上架」放回书架
                </template>
                <template v-else>未收藏实体册</template>
              </div>
              <div class="copy-row__ops">
                <template v-if="copy.status === 'on_shelf'">
                  <button
                    type="button"
                    class="btn btn--outline btn--xs"
                    :disabled="copyReorderBusy !== null || !canCopyReorder(copy, 'up')"
                    :title="canCopyReorder(copy, 'up') ? '上移一位' : '已在本层最前面'"
                    @click="copyReorder(copy, 'up')"
                  >
                    <span v-if="copyReorderBusy === copy.id" class="spinner spinner--sm" aria-hidden="true" />
                    <Icon v-else name="up" :size="13" />上移
                  </button>
                  <button
                    type="button"
                    class="btn btn--outline btn--xs"
                    :disabled="copyReorderBusy !== null || !canCopyReorder(copy, 'down')"
                    :title="canCopyReorder(copy, 'down') ? '下移一位' : '已在本层最后面'"
                    @click="copyReorder(copy, 'down')"
                  >
                    <Icon name="down" :size="13" />下移
                  </button>
                  <button
                    type="button"
                    class="btn btn--outline btn--xs"
                    :disabled="copyReorderBusy !== null"
                    title="选择目标层，移动到该层末尾"
                    @click="openCopyOp(copy, 'move')"
                  >
                    <Icon name="swap" :size="13" />移动位置
                  </button>
                  <button
                    type="button"
                    class="btn btn--outline btn--xs"
                    :disabled="copyReorderBusy !== null"
                    title="标记已卖出（二次确认）"
                    @click="openCopyOp(copy, 'sell')"
                  >
                    <Icon name="mark" :size="13" />标记已卖出
                  </button>
                  <button
                    type="button"
                    class="btn btn--outline btn--xs"
                    :disabled="copyReorderBusy !== null"
                    title="编辑分册标签"
                    @click="openCopyOp(copy, 'volume')"
                  >
                    <Icon name="tags" :size="13" />分册标签
                  </button>
                  <button
                    v-if="copy.shelf_level_code"
                    type="button"
                    class="btn btn--ghost btn--xs"
                    @click="openShelf(copy.shelf_level_code)"
                  >
                    <Icon name="case" :size="13" />查看书架
                  </button>
                </template>
                <template v-else-if="copy.status === 'sold' || copy.status === 'pending_location'">
                  <button type="button" class="btn btn--primary btn--xs" @click="openCopyOp(copy, 'reshelve')">
                    <Icon name="case" :size="13" />重新上架
                  </button>
                  <button type="button" class="btn btn--outline btn--xs" title="编辑分册标签" @click="openCopyOp(copy, 'volume')">
                    <Icon name="tags" :size="13" />分册标签
                  </button>
                </template>
                <template v-else>
                  <button type="button" class="btn btn--outline btn--xs" title="编辑分册标签" @click="openCopyOp(copy, 'volume')">
                    <Icon name="tags" :size="13" />分册标签
                  </button>
                  <span class="copy-row__ops-note">未收藏实体册，暂无架位可移动</span>
                </template>
                <!-- 分册独立书目：仅当本书目有 ≥2 册实体册时提供拆分 -->
                <button
                  v-if="showSplitAction"
                  type="button"
                  class="btn btn--outline btn--xs copy-row__split-btn"
                  :disabled="splitBlocked || copyReorderBusy !== null"
                  :title="splitButtonTitle"
                  :aria-label="`拆为分册：${copy.volume_label ? '分册 ' + copy.volume_label : '普通本'}`"
                  @click="openSplit(copy)"
                >
                  <Icon name="layers" :size="13" />拆为分册
                </button>
              </div>
            </div>
          </div>
        </div>
        <div v-else class="copy-empty">
          <span class="copy-empty__icon"><Icon name="case" :size="20" /></span>
          <div>
            <p class="copy-empty__title">未收藏 · 暂无实体册</p>
            <p class="copy-empty__desc">有实体册后可在此移动、卖出或重新上架；实体册可通过扫码入库或「新增复本」加入。</p>
          </div>
        </div>
        <p v-if="!copySummary.onShelf && sortedCopies.length" class="hint copy-hint">
          当前没有在架实体册；已卖出的分册可在上方「重新上架」（必须选择目标层）。
        </p>
        <p v-else-if="sortedCopies.length" class="hint copy-hint">
          同一 ISBN 的多个实体册可分别设置分册标签、独立移动、卖出与重新上架；上移/下移只调整本层顺序，「移动位置」可改到任意层末尾。「拆为分册」会把其中一册升级为独立书目（同套装）。操作后自动刷新本页与操作记录。
        </p>
        <p v-if="showSplitAction && splitBlocked" class="hint copy-hint copy-hint--warn">
          <Icon name="lock" :size="12" />暂不能拆为分册：{{ splitBlockedReason }}
        </p>
      </section>

      <!-- 同套分册（方案 B：分册独立书目） -->
      <section v-if="setVolumes.length" class="detail-section set-volumes" aria-label="同套分册" data-set-volumes>
        <div class="section-head">
          <h3 class="section-title">同套分册</h3>
          <span class="section-hint">
            馆藏 {{ setHeldCount }} 册<template v-if="setTotalVolumes"> / 共 {{ setTotalVolumes }} 册</template> · 各自独立书目
          </span>
        </div>
        <div class="set-summary">
          <span class="set-summary__name">
            <Icon name="layers" :size="16" />
            <span>{{ edition.set_name || '同套分册' }}</span>
          </span>
          <div class="set-summary__chips">
            <span class="tag tag--green">馆藏 {{ setHeldCount }} 册</span>
            <span v-if="setTotalVolumes" class="tag tag--outline">共 {{ setTotalVolumes }} 册</span>
            <span v-if="setMissingCount" class="tag tag--warn" data-set-missing>{{ missingVolumeText || `缺 ${setMissingCount} 册` }}</span>
            <span v-else-if="setTotalVolumes" class="tag tag--green">已集齐</span>
            <span v-else class="tag tag--outline">未设置总册数</span>
          </div>
        </div>
        <div class="set-list">
          <RouterLink
            v-for="vol in setVolumes"
            :key="vol.id"
            :to="`/books/${vol.id}`"
            class="set-item"
            :class="{ 'is-current': isCurrentVolume(vol) }"
            :aria-current="isCurrentVolume(vol) ? 'page' : undefined"
            :aria-label="`${vol.volume_label || '未标分册'}，${vol.title || '书名待补充'}，${volumeStatusLabel(vol)}，${vol.copy_count} 册${isCurrentVolume(vol) ? '，当前书目' : ''}`"
          >
            <BookCover :book="{ title: vol.title, cover_url: vol.cover_url }" small />
            <span class="set-item__main">
              <span class="set-item__title">
                <span class="set-item__label">{{ vol.volume_label || '未标分册' }}</span>
                <span class="clamp-1">{{ vol.title || '书名待补充' }}</span>
              </span>
              <span class="set-item__meta">
                <StatusPill :label="volumeStatusLabel(vol)" :tone="volumeStatusTone(vol)" :dot="vol.status_summary === 'on_shelf'" />
                <span>{{ vol.copy_count }} 册</span>
                <span v-if="vol.volume_index && vol.volume_total" class="mono">{{ vol.volume_index }} / {{ vol.volume_total }}</span>
                <span v-else-if="vol.volume_index" class="mono">第 {{ vol.volume_index }} 册</span>
              </span>
            </span>
            <span v-if="isCurrentVolume(vol)" class="tag tag--green set-item__current">当前</span>
            <Icon v-else name="go" :size="15" class="set-item__arrow" />
          </RouterLink>
        </div>
        <p class="hint set-foot">
          同一套装的分册共用 ISBN 与套装名，但题名、封面、电子书、重点与架位各自独立；点击其他分册可切换查看。缺册提示按套装总册数与当前馆藏分册数计算。
        </p>
      </section>
      <!-- 无套装但多册：提示拆分自动建套装 -->
      <div v-else-if="showSplitAction" class="set-hint" data-set-empty-hint>
        <span class="set-hint__icon"><Icon name="layers" :size="18" /></span>
        <div class="set-hint__text">
          <b>尚未建立套装</b>
          <span>
            当前有 {{ copyTotal }} 册同 ISBN 实体册；使用实体册行的「拆为分册」会自动建立套装，源书目与新分册都会归入同一套装，之后可在此查看同套分册与缺册情况。
          </span>
        </div>
      </div>

      <!-- 电子书区块（V1.0 补齐，由 frontend-ebook 提供 EbookPanel；实体册区之后、内容 Tabs 之前） -->
      <EbookPanel
        :edition-id="edition.id"
        :ebooks="edition.ebooks ?? []"
        :ebook-status="edition.ebook_status"
        @updated="onEbookUpdated"
      />

      <!-- 内容标签 -->
      <div class="tabs detail-tabs" role="tablist" aria-label="图书资料">
        <button
          v-for="tab in TABS"
          :key="tab.key"
          type="button"
          role="tab"
          class="tab"
          :class="{ 'is-active': activeTab === tab.key }"
          :aria-selected="activeTab === tab.key"
          @click="focusTab(tab.key)"
        >
          {{ tab.label }}
          <span v-if="tab.key === 'toc' && edition.toc?.length" class="tab__count">{{ edition.toc.length }}</span>
          <span v-if="tab.key === 'history' && historyLoaded && historyTotal" class="tab__count">{{ historyTotal }}</span>
        </button>
      </div>

      <!-- 图书简介 -->
      <section v-if="activeTab === 'intro'" class="detail-panel" role="tabpanel" aria-label="图书简介">
        <template v-if="introText || aiSummary">
          <div v-if="introText" class="prose intro-text">{{ introText }}</div>
          <div v-if="aiSummary" class="ai-summary">
            <div class="ai-summary__head">
              <span class="tag tag--outline"><Icon name="spark" :size="11" />AI 摘要</span>
              <span class="hint">由模型生成，仅供参考，请以实物与来源为准</span>
            </div>
            <p class="prose">{{ aiSummary }}</p>
          </div>
        </template>
        <div v-else class="inline-empty">
          <Icon name="open" :size="22" />
          <p class="inline-empty__title">暂无内容简介</p>
          <p class="inline-empty__desc">可以点击「编辑资料」手动补充{{ canLookup ? '，或「重新获取资料」联网查找。' : '。' }}</p>
        </div>

        <div class="info-list intro-info">
          <div class="info-row">
            <span class="info-row__label">{{ isbnFieldLabel }}</span>
            <span class="info-row__value mono">{{ edition.isbn13 || '无 ISBN（手动录入）' }}</span>
          </div>
          <div v-if="edition.isbn10" class="info-row">
            <span class="info-row__label">ISBN-10</span>
            <span class="info-row__value mono">{{ edition.isbn10 }}</span>
          </div>
          <div v-if="edition.category_l1 || edition.category_l2" class="info-row">
            <span class="info-row__label">分类</span>
            <span class="info-row__value">
              {{ [edition.category_l1, edition.category_l2].filter(Boolean).join(' / ') }}
            </span>
          </div>
          <div v-if="edition.tags?.length" class="info-row">
            <span class="info-row__label">标签</span>
            <span class="info-row__value detail-tags detail-tags--right">
              <span v-for="tag in edition.tags" :key="tag" class="tag">{{ tag }}</span>
            </span>
          </div>
          <div class="info-row">
            <span class="info-row__label">原始条码</span>
            <span class="info-row__value mono">{{ edition.raw_isbn || edition.isbn13 || (isNoIsbn ? '无（手动录入）' : '—') }}</span>
          </div>
        </div>
      </section>

      <!-- 目录 -->
      <section v-else-if="activeTab === 'toc'" class="detail-panel" role="tabpanel" aria-label="目录">
        <template v-if="edition.toc?.length">
          <p class="section-hint toc-hint">共 {{ edition.toc.length }} 个章节条目；目录来自公开来源或人工整理，请以实物为准。</p>
          <ol class="toc-list">
            <li
              v-for="(item, index) in edition.toc"
              :key="`${index}-${item.title}`"
              class="toc-item"
              :class="{ 'is-level-2': item.level >= 2 }"
            >
              <span class="toc-item__title">{{ item.title }}</span>
            </li>
          </ol>
        </template>
        <div v-else class="inline-empty">
          <Icon name="file" :size="22" />
          <p class="inline-empty__title">暂无目录</p>
          <p class="inline-empty__desc">可点击「编辑资料」手动补充章节{{ canLookup ? '，或在「出版信息」中查看来源，然后重新获取资料。' : '。' }}</p>
        </div>
      </section>

      <!-- 出版信息 -->
      <section v-else-if="activeTab === 'publish'" class="detail-panel" role="tabpanel" aria-label="出版信息">
        <div class="info-list">
          <div class="info-row">
            <span class="info-row__label">出版社</span>
            <span class="info-row__value">{{ edition.publisher || '—' }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">出版日期</span>
            <span class="info-row__value mono">{{ displayPublishDate(edition.publish_date) }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">版次</span>
            <span class="info-row__value">{{ edition.edition_statement || '—' }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">装帧</span>
            <span class="info-row__value">{{ edition.binding || '—' }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">页数</span>
            <span class="info-row__value mono">{{ edition.pages ?? '—' }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">定价</span>
            <span class="info-row__value mono">{{ edition.price ? `¥${edition.price}` : '—' }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">语言</span>
            <span class="info-row__value">{{ edition.language || '—' }}</span>
          </div>
          <div v-if="edition.set_name" class="info-row">
            <span class="info-row__label">丛书 / 套装</span>
            <span class="info-row__value">{{ edition.set_name }}</span>
          </div>
          <div v-if="edition.volume_label || edition.volume_index || edition.volume_total" class="info-row">
            <span class="info-row__label">分册</span>
            <span class="info-row__value">
              {{ edition.volume_label || '—' }}
              <template v-if="edition.volume_index || edition.volume_total">
                （{{ edition.volume_index ?? '?' }} / {{ edition.volume_total ?? '?' }}）
              </template>
            </span>
          </div>
          <div class="info-row">
            <span class="info-row__label">最后更新</span>
            <span class="info-row__value mono">{{ formatDateTime(edition.updated_at) }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">资料获取</span>
            <span class="info-row__value mono">{{ edition.last_fetched_at ? formatDateTime(edition.last_fetched_at) : '尚未获取' }}</span>
          </div>
          <div v-if="manualLabels.length" class="info-row">
            <span class="info-row__label">人工修改</span>
            <span class="info-row__value detail-tags detail-tags--right">
              <span v-for="field in manualLabels" :key="field" class="tag tag--outline">{{ field }}</span>
            </span>
          </div>
        </div>

        <div v-if="authorBio" class="bio-block">
          <h3 class="section-title">作者简介</h3>
          <p class="prose">{{ authorBio }}</p>
        </div>

        <div class="sources-block">
          <div class="section-head">
            <h3 class="section-title">资料来源</h3>
            <span class="section-hint">
              {{ edition.sources?.length ? `${edition.sources.length} 条可追溯来源` : '暂无来源' }}
            </span>
          </div>
          <ul v-if="edition.sources?.length" class="source-list">
            <li v-for="(src, index) in edition.sources" :key="`${src.field}-${index}-${src.url}`" class="source-item">
              <div class="source-item__head">
                <span class="tag tag--outline">{{ fieldLabel(src.field) }}</span>
                <span class="tag">{{ sourceTypeLabel(src.source_type) }}</span>
                <a
                  v-if="isHttpUrl(src.url)"
                  :href="src.url"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="link source-item__link"
                  :title="src.url"
                >
                  {{ hostOf(src.url) }}
                  <Icon name="external" :size="12" />
                </a>
                <span v-else class="muted source-item__link">{{ hostOf(src.url ?? '') }}</span>
              </div>
              <blockquote v-if="src.quote" class="source-item__quote">{{ src.quote }}</blockquote>
              <div class="source-item__meta">
                <span v-if="src.retrieved_at">获取于 {{ formatDateTime(src.retrieved_at) }}</span>
              </div>
            </li>
          </ul>
          <div v-else class="notice notice--mist">
            <Icon name="info" :size="16" class="notice__icon" />
            <div class="notice__body">
              {{ isSerialIsbn ? '期刊/杂志条码（977）不自动联网查询，因此没有来源记录；可点击「编辑资料」补充。' : isNoIsbn ? '无 ISBN 图书为手动录入，不进行联网检索，因此没有来源记录；可点击「编辑资料」补充。' : '暂无来源记录。未匹配或查询中的书目不会展示来源；重新获取资料后，服务端会写入真实检索来源。' }}
            </div>
          </div>

          <details v-if="edition.search_evidence?.length" class="evidence">
            <summary class="evidence__summary">
              检索证据（{{ edition.search_evidence.length }} 条）
              <Icon name="down" :size="14" />
            </summary>
            <ul class="evidence__list">
              <li v-for="(item, index) in edition.search_evidence" :key="`${item.url}-${index}`" class="evidence__item">
                <a
                  v-if="isHttpUrl(item.url)"
                  :href="item.url"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="link"
                  :title="item.url"
                >
                  {{ item.title || hostOf(item.url) }}
                  <Icon name="external" :size="12" />
                </a>
                <span v-else>{{ item.title || item.url }}</span>
                <span v-if="item.source_type" class="tag tag--outline">{{ sourceTypeLabel(item.source_type) }}</span>
                <span v-if="item.supports?.length" class="hint">支持字段：{{ item.supports.map((f) => fieldLabel(f)).join('、') }}</span>
              </li>
            </ul>
          </details>
        </div>
      </section>

      <!-- 操作记录（V1.0 补齐）：该书目、复本、电子书、导入等审计记录 -->
      <section v-else-if="activeTab === 'history'" class="detail-panel detail-history-panel" role="tabpanel" aria-label="操作记录">
        <div class="detail-history-panel__head">
          <p class="section-hint">
            共 {{ historyTotal }} 条 · 按时间倒序，包含该书目、全部复本、电子书、导入与书架位置变更；操作人、时间与摘要由服务端审计生成。
          </p>
          <button
            type="button"
            class="btn btn--ghost btn--xs detail-history-panel__refresh"
            :disabled="historyLoading"
            @click="loadEditionHistory()"
          >
            <span v-if="historyLoading" class="spinner spinner--sm" aria-hidden="true" />
            <Icon v-else name="refresh" :size="13" />刷新
          </button>
        </div>
        <HistoryTimeline
          :items="visibleHistory"
          :loading="historyLoading"
          :error="historyError"
          compact
          empty-title="这本书还没有操作记录"
          empty-desc="编辑资料、移动/卖出/重新上架、重排、电子书、导入等操作都会在这里留下操作人与时间。"
          @retry="loadEditionHistory()"
        />
        <div v-if="historyItems.length > historyLimit" class="detail-history-panel__more">
          <button type="button" class="btn btn--outline btn--sm" @click="historyLimit += 20">
            展开更多（还有 {{ historyItems.length - historyLimit }} 条）
          </button>
        </div>
        <p v-if="historyLoaded && historyItems.length" class="hint detail-history-panel__foot">
          仅显示最近 {{ Math.min(historyItems.length, 50) }} 条；全部历史可在「我的 → 入库与卖出记录」按类型筛选查看。
        </p>
      </section>

      <!-- 危险操作：彻底删除（用于 ISBN 扫错等录入错误；不可恢复，保留操作审计） -->
      <section class="detail-section danger-zone" aria-label="彻底删除书籍">
        <div class="danger-zone__head">
          <h3 class="section-title">彻底删除</h3>
          <span class="tag danger-zone__tag">不可恢复</span>
        </div>
        <p class="danger-zone__desc">
          用于清理录入错误（如 ISBN 扫错、重复录入）的书目：会连同<strong>全部实体册、电子书文件、封面、查询任务与结果</strong>一起删除，
          并从书库/书架/电子书清单中消失。操作记录会保留操作人、时间与删除前快照；若只是卖出/买错，请使用上方的「标记已卖出」。
        </p>
        <button
          type="button"
          class="btn btn--danger-outline danger-zone__btn"
          :disabled="!canDeleteBook"
          data-delete-open
          @click="deleteOpen = true"
        >
          <Icon name="trash" :size="15" />彻底删除这本书
        </button>
        <p v-if="!canDeleteBook" class="hint danger-zone__why">
          <Icon name="lock" :size="13" />{{ deleteBlockReason || '当前状态下不能删除这本书。' }}
        </p>
      </section>

      <!-- 移动端固定操作栏 -->
      <div class="detail-toolbar">
        <button type="button" class="btn btn--outline" @click="openEdit">
          <Icon name="pen" :size="16" />编辑资料
        </button>
        <button
          v-if="canLookup"
          type="button"
          class="btn btn--primary"
          :disabled="isQuerying || refreshing"
          @click="openRefreshConfirm"
        >
          <span v-if="refreshing" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="refresh" :size="16" />
          {{ isQuerying ? '资料查询中…' : '重新获取资料' }}
        </button>
      </div>
    </template>

    <!-- 层位书单抽屉 -->
    <BaseSheet
      :open="shelfOpen"
      :title="shelfTitle"
      :subtitle="shelfDetail ? `${shelfDetail.label} · 按从左到右排列` : '本层藏书'"
      size="md"
      @close="shelfOpen = false"
    >
      <div v-if="shelfLoading" class="loading-block">
        <span class="spinner" aria-hidden="true" />正在读取本层书单…
      </div>
      <div v-else-if="shelfError" class="empty" style="padding: 28px 12px">
        <p class="empty__title">本层书单加载失败</p>
        <p class="empty__desc">{{ shelfError }}</p>
        <div class="empty__actions">
          <button type="button" class="btn btn--primary btn--sm" @click="retryShelf">重新加载</button>
        </div>
      </div>
      <template v-else-if="shelfDetail">
        <LevelPhotoPanel
          :level-code="shelfDetail.code"
          :photo-url="shelfDetail.photo_url"
          @updated="onShelfPhotoUpdated"
        />
        <SpineRow
          :count="shelfDetail.book_count"
          :seed="shelfDetail.code"
          :max="24"
          style="margin-bottom: 14px"
        />
        <div class="section-head" style="margin-top: 6px">
          <h3 class="section-title">本层图书</h3>
          <span class="section-hint">{{ shelfDetail.book_count }} 册 · 按从左到右排列</span>
        </div>
        <div v-if="shelfDetail.books?.length" class="shelf-books">
          <button
            v-for="book in shelfDetail.books"
            :key="book.copy_id"
            type="button"
            class="shelf-book"
            :class="{ 'is-current': book.edition_id === edition?.id }"
            @click="goBookFromShelf(book.edition_id)"
          >
            <BookCover
              :book="{ title: book.title, authors: book.authors, cover_url: book.cover_url, edition_statement: book.edition_statement }"
              small
            />
            <span class="shelf-book__main">
              <span class="shelf-book__title clamp-1">{{ book.title || '书名待补充' }}</span>
              <span class="shelf-book__sub">
                左起第 {{ book.shelf_order ?? '—' }} 本
                <template v-if="book.edition_statement"> · {{ book.edition_statement }}</template>
              </span>
            </span>
            <span v-if="book.edition_id === edition?.id" class="tag tag--green">当前</span>
            <Icon v-else name="go" :size="15" class="shelf-book__arrow" />
          </button>
        </div>
        <div v-else class="inline-empty" style="padding: 26px 10px">
          <Icon name="case" :size="22" />
          <p class="inline-empty__title">此层暂无藏书</p>
          <p class="inline-empty__desc">空层不影响层号；可以扫描新书录入到本层。</p>
        </div>
      </template>
      <template #footer>
        <button type="button" class="btn btn--primary" @click="goScanFromShelf">
          <Icon name="scan" :size="17" />向本层扫码录入
        </button>
      </template>
    </BaseSheet>

    <!-- 重新获取确认 -->
    <BaseSheet
      :open="refreshConfirmOpen"
      title="重新获取资料"
      size="sm"
      :dismissible="!refreshing"
      @close="refreshConfirmOpen = false"
    >
      <div class="refresh-confirm">
        <div class="notice notice--mist">
          <Icon name="spark" :size="16" class="notice__icon" />
          <div class="notice__body">
            将调用 DeepSeek 联网检索并做结构化核对，产生一次 AI 调用，费用计入<strong>首次建库预算</strong>。
            <strong>所有金额均为估算，以服务商账单为准。</strong>
          </div>
        </div>
        <ul class="refresh-facts">
          <li><Icon name="shield" :size="15" /><span>人工修改过的字段（{{ manualLabels.length ? manualLabels.join('、') : '无' }}）不会被覆盖。</span></li>
          <li><Icon name="info" :size="15" /><span>已有资料不会先被清空；若已有排队/进行中的任务，不会重复入队。</span></li>
          <li><Icon name="clock" :size="15" /><span>查询在后台进行，通常需要十几秒，本页会自动更新状态。</span></li>
        </ul>
        <p v-if="isQuerying" class="hint">当前已有查询任务进行中。</p>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="refreshing" @click="refreshConfirmOpen = false">
          取消
        </button>
        <button type="button" class="btn btn--primary" :disabled="refreshing" @click="doRefresh">
          <span v-if="refreshing" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ refreshing ? '提交中…' : '确认重新获取' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 编辑资料 -->
    <BaseSheet
      :open="editOpen"
      title="编辑资料"
      :subtitle="edition?.isbn13 ? (isSerialIsbn ? `期刊条码 ${edition.isbn13} 不可修改；977 期刊条码不自动联网查询，保存后仅更新本馆书目资料` : `ISBN ${edition.isbn13} 不可修改；人工修改的字段不会被后续 AI 回填覆盖`) : '无 ISBN · 手动录入；暂无联网回填，保存后仅更新本馆书目资料'"
      size="lg"
      :dismissible="!editSaving"
      @close="closeEdit"
    >
      <form class="edit-form" novalidate @submit.prevent="saveEdit">
        <div v-if="isQuerying" class="notice notice--green" style="margin-bottom: 14px">
          <span class="spinner spinner--sm notice__icon" aria-hidden="true" />
          <div class="notice__body">
            资料仍在后台查询中。查询完成时版本号会变化，保存时可能提示冲突；建议查询完成后再编辑。
          </div>
        </div>
        <div v-if="edition?.conflicts?.length" class="notice notice--warn" style="margin-bottom: 14px">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            当前有 {{ edition.conflicts.length }} 项资料冲突（{{ edition.conflicts.map((c) => fieldLabel(c.field)).join('、') }}）。修改对应字段并保存后，将视为人工确认。
          </div>
        </div>

        <!-- 基本信息 -->
        <section class="form-section">
          <h3 class="form-section__title">基本信息</h3>
          <div class="form-grid">
            <label class="form-field form-field--full">
              <span class="form-label">书名 <span class="form-label__opt">必填</span></span>
              <input v-model="form.title" class="form-input" type="text" placeholder="输入书名" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">副标题 <span class="form-label__opt">可选</span></span>
              <input v-model="form.subtitle" class="form-input" type="text" placeholder="副标题" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">原书名 <span class="form-label__opt">可选</span></span>
              <input v-model="form.original_title" class="form-input" type="text" placeholder="外文原书名" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">版次</span>
              <input v-model="form.edition_statement" class="form-input" type="text" placeholder="如 第8版" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">出版社</span>
              <input v-model="form.publisher" class="form-input" type="text" placeholder="如 人民卫生出版社" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">出版日期</span>
              <input
                v-model="form.publish_date"
                class="form-input"
                type="text"
                placeholder="如 2024-05 / 2024"
                :disabled="editSaving"
              />
            </label>
            <label class="form-field">
              <span class="form-label">装帧</span>
              <input v-model="form.binding" class="form-input" type="text" placeholder="如 平装 / 精装" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">页数</span>
              <input v-model="form.pages" class="form-input" type="text" inputmode="numeric" placeholder="如 204" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">定价</span>
              <input v-model="form.price" class="form-input" type="text" inputmode="decimal" placeholder="如 58.00" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">语言</span>
              <input v-model="form.language" class="form-input" type="text" placeholder="如 zh-CN" :disabled="editSaving" />
            </label>
            <label class="form-field form-field--full">
              <span class="form-label">丛书 / 套装</span>
              <input v-model="form.set_name" class="form-input" type="text" placeholder="如 全国高等学校五年制本科临床医学专业第十轮规划教材" :disabled="editSaving" />
            </label>
            <label class="form-field">
              <span class="form-label">分册标签</span>
              <input v-model="form.volume_label" class="form-input" type="text" placeholder="如 上册 / 第2分册" :disabled="editSaving" />
            </label>
            <div class="form-field">
              <span class="form-label">分册序号 / 总数</span>
              <div class="form-pair">
                <input v-model="form.volume_index" class="form-input" type="text" inputmode="numeric" placeholder="序号" aria-label="分册序号" :disabled="editSaving" />
                <span class="form-pair__sep">/</span>
                <input v-model="form.volume_total" class="form-input" type="text" inputmode="numeric" placeholder="总数" aria-label="分册总数" :disabled="editSaving" />
              </div>
            </div>
          </div>
        </section>

        <!-- 作者 -->
        <section class="form-section">
          <div class="form-section__head">
            <h3 class="form-section__title">作者 / 编者</h3>
            <button type="button" class="btn btn--ghost btn--xs" :disabled="editSaving" @click="addAuthor">
              <Icon name="plus" :size="14" />添加作者
            </button>
          </div>
          <div v-if="authorRows.length" class="author-rows">
            <div v-for="(row, index) in authorRows" :key="index" class="author-row">
              <input
                v-model="row.name"
                class="form-input"
                type="text"
                placeholder="姓名"
                :aria-label="`第 ${index + 1} 位作者姓名`"
                :disabled="editSaving"
              />
              <RolePicker
                v-model="row.role"
                wrapper-class="author-row__role"
                placeholder="角色，如 主编"
                :aria-label="`第 ${index + 1} 位作者角色`"
                :disabled="editSaving"
              />
              <button
                type="button"
                class="icon-btn icon-btn--sm icon-btn--muted"
                :aria-label="`移除第 ${index + 1} 位作者`"
                :disabled="editSaving"
                @click="removeAuthor(index)"
              >
                <Icon name="close" :size="16" />
              </button>
            </div>
          </div>
          <p v-else class="form-hint">暂无作者信息；可点击“添加作者”。</p>
          <p class="form-hint">角色可点选预设（主编/著/编/译等），也可直接输入自定义角色；同角色的作者会合并显示，如“李康、贺佳 主编”。</p>
        </section>

        <!-- 分类与标签 -->
        <section class="form-section">
          <h3 class="form-section__title">分类与标签</h3>
          <div class="form-grid">
            <label class="form-field">
              <span class="form-label">一级分类</span>
              <select v-model="form.category_l1" class="form-select" :disabled="editSaving">
                <option value="">未分类</option>
                <option v-for="name in l1Options" :key="name" :value="name">{{ name }}</option>
              </select>
            </label>
            <label v-if="showL2Select" class="form-field">
              <span class="form-label">二级分类</span>
              <select v-model="form.category_l2" class="form-select" :disabled="editSaving">
                <option value="">未分类</option>
                <option v-for="name in l2Options" :key="name" :value="name">{{ name }}</option>
              </select>
            </label>
            <label v-else class="form-field">
              <span class="form-label">二级分类</span>
              <input v-model="form.category_l2" class="form-input" type="text" placeholder="先选择一级分类，或手动填写" :disabled="editSaving" />
            </label>
            <label class="form-field form-field--full">
              <span class="form-label">标签 <span class="form-label__opt">多个标签用顿号或逗号分隔</span></span>
              <input v-model="form.tagsText" class="form-input" type="text" placeholder="如 医学统计、医学教材" :disabled="editSaving" />
            </label>
          </div>
          <p v-if="!taxonomyList.length" class="form-hint">分类数据尚未加载，可稍后重新打开编辑或手动填写二级分类。</p>
        </section>

        <!-- 内容 -->
        <section class="form-section">
          <h3 class="form-section__title">内容简介与作者简介</h3>
          <label class="form-field">
            <span class="form-label">内容简介</span>
            <textarea
              v-model="form.description"
              class="form-textarea"
              rows="5"
              placeholder="对照实物或可靠来源填写内容简介"
              :disabled="editSaving"
            />
          </label>
          <label class="form-field">
            <span class="form-label">作者简介</span>
            <textarea
              v-model="form.author_bio"
              class="form-textarea"
              rows="3"
              placeholder="作者 / 编者简介"
              :disabled="editSaving"
            />
          </label>
        </section>

        <!-- 目录 -->
        <section class="form-section">
          <div class="form-section__head">
            <h3 class="form-section__title">目录</h3>
            <button type="button" class="btn btn--ghost btn--xs" :disabled="editSaving" @click="addToc">
              <Icon name="plus" :size="14" />添加章节
            </button>
          </div>
          <div v-if="tocRows.length" class="toc-rows">
            <div v-for="(row, index) in tocRows" :key="index" class="toc-row">
              <select v-model.number="row.level" class="form-select toc-row__level" :aria-label="`第 ${index + 1} 条目录层级`" :disabled="editSaving">
                <option :value="1">一级</option>
                <option :value="2">二级</option>
              </select>
              <input
                v-model="row.title"
                class="form-input"
                type="text"
                placeholder="章节标题"
                :aria-label="`第 ${index + 1} 条目录标题`"
                :disabled="editSaving"
              />
              <button
                type="button"
                class="icon-btn icon-btn--sm icon-btn--muted"
                :aria-label="`移除第 ${index + 1} 条目录`"
                :disabled="editSaving"
                @click="removeToc(index)"
              >
                <Icon name="close" :size="16" />
              </button>
            </div>
          </div>
          <p v-else class="form-hint">暂无目录；可点击“添加章节”手动录入。</p>
        </section>

        <div v-if="editError" class="form-error edit-error" role="alert">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <div class="edit-error__body">
            <span>{{ editError }}</span>
            <button
              v-if="versionConflict"
              type="button"
              class="btn btn--danger-outline btn--xs"
              :disabled="editSaving"
              @click="reloadLatest"
            >
              <Icon name="refresh" :size="13" />载入最新资料
            </button>
          </div>
        </div>
        <p v-if="versionConflict" class="form-hint">
          载入最新资料会替换当前表单内容（未保存的修改将丢失），请在新版本上重新修改。
        </p>
      </form>

      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="editSaving" @click="closeEdit">取消</button>
        <button type="button" class="btn btn--primary" :disabled="editSaving" @click="saveEdit">
          <span v-if="editSaving" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ editSaving ? '保存中…' : '保存资料' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 实体册操作（移动位置 / 重新上架 / 标记已卖出 / 编辑分册标签） -->
    <CopyOperationSheet
      :open="copySheetOpen"
      :mode="copySheetMode"
      :target="copySheetTarget"
      :shelves="detailShelves"
      :book-title="edition?.title || ''"
      :shelves-loading="detailShelvesLoading"
      :shelves-error="detailShelvesError"
      @close="closeCopyOp"
      @done="onCopyOpDone"
      @retry-shelves="loadDetailShelves"
    />

    <!-- 拆为分册（方案 B：把一册实体册拆成独立分册书目） -->
    <SplitVolumeSheet
      :open="splitOpen"
      :edition="edition"
      :copy="splitTargetCopy"
      @close="closeSplit"
      @done="onSplitDone"
      @stale="onSplitStale"
    />

    <!-- 更换封面（拍照 / 相册） -->
    <CoverEditorSheet
      :open="coverOpen"
      :edition-id="edition?.id ?? null"
      :current="edition"
      @close="coverOpen = false"
      @updated="onCoverUpdated"
    />

    <!-- 彻底删除确认（不可恢复；保留操作审计） -->
    <DeleteBookSheet
      :open="deleteOpen"
      :edition="edition"
      @close="deleteOpen = false"
      @deleted="onBookDeleted"
    />
  </div>
</template>

<style scoped>
.page--detail {
  padding-bottom: 40px;
}

@media (max-width: 1023px) {
  .page--detail {
    padding-bottom: calc(92px + var(--safe-bottom));
  }
}

.star-btn {
  color: var(--color-ink);
  transition: color 0.16s ease, background 0.16s ease, transform 0.16s ease;
}

.star-btn:hover {
  background: var(--color-mist);
}

.star-btn.is-on {
  color: var(--color-green);
}

.star-btn:active {
  transform: scale(0.94);
}

/* 加载 */
.detail-loading__hero {
  display: flex;
  gap: 18px;
  align-items: flex-start;
  margin: 4px 0 18px;
}

.detail-loading__cover {
  flex: 0 0 34%;
  max-width: 150px;
  aspect-ratio: 0.718;
  border-radius: 3px 5px 5px 3px;
}

.detail-loading__lines {
  flex: 1;
  padding-top: 4px;
}

.detail-error {
  padding-top: 64px;
}

/* 头部 */
.detail-hero {
  display: flex;
  align-items: flex-start;
  gap: 18px;
  margin: 2px 0 18px;
}

.detail-cover {
  flex: 0 0 34%;
  max-width: 150px;
  min-width: 0;
}

.cover-edit-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  width: 100%;
  min-height: 34px;
  margin-top: 7px;
  padding: 5px 8px;
  border: 1px solid var(--color-line);
  border-radius: 10px;
  background: var(--color-paper, #fff);
  color: var(--color-green, #09734f);
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.2;
  cursor: pointer;
  transition: background 0.16s ease, border-color 0.16s ease;
}

.cover-edit-btn:hover {
  background: var(--color-mist);
  border-color: var(--color-green, #09734f);
}

.cover-edit-btn:active {
  transform: scale(0.985);
}

.detail-info {
  flex: 1;
  min-width: 0;
  padding-top: 2px;
}

.detail-pills {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-bottom: 8px;
}

.detail-title {
  font-size: clamp(18px, 5.8vw, 23px);
  font-weight: 750;
  line-height: 1.32;
  letter-spacing: 0.1px;
  color: var(--color-ink);
  text-wrap: balance;
}

.detail-subtitle {
  margin-top: 4px;
  font-size: 13.5px;
  line-height: 1.5;
  color: #4e5954;
}

.detail-original {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--color-muted);
}

.detail-meta-line {
  margin-top: 8px;
  font-size: 12.5px;
  line-height: 1.55;
  color: #4f5a55;
}

.detail-authors {
  margin-top: 5px;
  font-size: 13px;
  line-height: 1.55;
  color: #3f4a45;
}

.detail-authors.is-empty {
  color: var(--color-muted);
}

.detail-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 10px;
}

.detail-tags--right {
  justify-content: flex-end;
  margin-top: 0;
}

/* 地址卡 */
.address-card {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 13px 14px;
  border-radius: 14px;
  background: var(--color-green-soft);
  color: var(--color-green);
  text-align: left;
  transition: background 0.16s ease;
}

.address-card:hover:not(:disabled) {
  background: #e1f2ea;
}

.address-card:disabled {
  cursor: default;
}

.address-card__icon {
  flex-shrink: 0;
  display: inline-flex;
}

.address-card__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.address-card__main b {
  font-size: 24px;
  font-weight: 750;
  line-height: 1.2;
  letter-spacing: 0.2px;
}

.address-card__label {
  font-size: 12px;
  line-height: 1.45;
  color: #45675b;
}

.address-card__more {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
}

.address-card--muted {
  background: var(--color-mist);
  color: var(--color-muted);
}

.address-card--muted .address-card__main b {
  color: #454f4a;
  font-size: 20px;
  font-weight: 700;
}

.address-card--muted .address-card__label {
  color: var(--color-muted);
}

/* 提示 */
.detail-alerts {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 12px;
}

.detail-alerts:empty {
  display: none;
}

.p0-hint {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.conflict-item {
  padding: 7px 0 0;
}

.conflict-item + .conflict-item {
  margin-top: 6px;
  border-top: 1px dashed rgba(138, 90, 0, 0.22);
}

.conflict-item__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 8px;
}

.conflict-item__field {
  font-weight: 650;
}

.conflict-item__values {
  font-family: var(--font-mono);
  font-size: 12px;
  color: #6b4800;
  word-break: break-all;
}

.conflict-item__sources {
  margin-top: 3px;
  font-size: 11.5px;
  color: #7a5b1e;
  line-height: 1.6;
  word-break: break-all;
}

.conflict-item__sources .link {
  color: #6b4800;
  text-decoration-color: rgba(107, 72, 0, 0.35);
}

.conflict-hint {
  margin-top: 8px;
  font-size: 11.5px;
  color: #7a5b1e;
}

/* 桌面操作 */
.detail-actions {
  display: none;
  align-items: center;
  gap: 10px;
  margin-top: 14px;
}

@media (min-width: 1024px) {
  .detail-actions {
    display: flex;
  }
}

/* 实体册 */
.detail-section {
  margin-top: 20px;
}

/* 彻底删除（危险操作） */
.danger-zone {
  padding: 15px 15px 14px;
  border: 1px solid #efc9c4;
  border-radius: 14px;
  background: #fffafa;
}

.danger-zone__head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.danger-zone__tag {
  background: #fbe9e7;
  color: #a33327;
  border-color: #f2c5bf;
}

.danger-zone__desc {
  margin: 7px 0 11px;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--color-muted, #6b7670);
}

.danger-zone__desc strong {
  color: #8f2f25;
  font-weight: 650;
}

.danger-zone__btn {
  min-height: 38px;
}

.danger-zone__why {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin: 9px 0 0;
  color: #8f2f25;
}

.danger-zone__why :deep(svg) {
  flex-shrink: 0;
  margin-top: 2px;
}

.copy-list {
  border-top: 1px solid var(--color-line);
}

.copy-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 11px 0;
  border-bottom: 1px solid var(--color-line);
}

.copy-row__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
  background: #b9c1bd;
}

.copy-row__dot.is-on_shelf {
  background: var(--color-green);
}

.copy-row__dot.is-pending_location {
  background: #c78a18;
}
.copy-row__dot.is-sold {
  background: #aab2ae;
}

.copy-row__main {
  flex: 1;
  min-width: 0;
}

.copy-row__title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.45;
}

.copy-row__sub {
  margin-top: 2px;
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.5;
}

/* 收藏状态摘要（V1.0） */
.copy-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-bottom: 10px;
}

.copy-summary__item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 9px;
  border-radius: 8px;
  background: var(--color-mist);
  color: #66736d;
  font-size: 11.5px;
  line-height: 1.5;
  white-space: nowrap;
}

.copy-summary__item b {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 700;
  color: #4a5751;
}

.copy-summary__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #aab3ae;
  flex-shrink: 0;
}

.copy-summary__item.is-on {
  background: var(--color-green-soft);
  color: #1b5a44;
}

.copy-summary__item.is-on b {
  color: var(--color-green);
}

.copy-summary__item.is-on .copy-summary__dot {
  background: var(--color-green);
}

.copy-summary__item.is-sold {
  background: #fbf3e2;
  color: #77500b;
}

.copy-summary__item.is-sold .copy-summary__dot {
  background: #c08a1e;
}

.copy-summary__item.is-uncollected {
  background: #f0f2f1;
  color: #4e5b55;
  border: 1px dashed #c9d0cc;
}

.copy-row {
  align-items: flex-start;
}

.copy-row__dot {
  margin-top: 7px;
}

.copy-row__ops {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  margin-top: 8px;
}

.copy-row__ops .btn {
  gap: 3px;
  min-height: 30px;
  padding: 0 8px;
  font-size: 11.5px;
  color: #58655f;
}

.copy-row__ops .btn:hover:not(:disabled) {
  color: var(--color-green);
  border-color: #b9cdc4;
}

.copy-row__ops .btn--ghost {
  border-color: transparent;
  color: #6c7872;
}

.copy-row__ops-note {
  font-size: 10.5px;
  color: #8b948f;
  line-height: 1.5;
}

.copy-empty {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 13px 12px;
  border: 1px dashed var(--color-outline);
  border-radius: 13px;
  background: #fbfcfb;
}

.copy-empty__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: var(--color-mist);
  color: #8a948f;
  flex-shrink: 0;
}

.copy-empty__title {
  margin: 0 0 2px;
  font-size: 13px;
  font-weight: 650;
  color: var(--color-ink);
  line-height: 1.45;
}

.copy-empty__desc {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-muted);
}

.copy-hint {
  display: block;
  margin-top: 9px;
  font-size: 11px;
  line-height: 1.65;
}

.copy-hint--warn {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  color: #8a5a00;
}

.copy-hint--warn :deep(svg) {
  flex-shrink: 0;
  margin-top: 2px;
}

.copy-row__split-btn {
  color: var(--color-green) !important;
  border-color: #cfe0d8 !important;
}

.copy-row__split-btn:hover:not(:disabled) {
  background: var(--color-green-soft) !important;
  border-color: var(--color-green) !important;
}

.copy-row__split-btn:disabled {
  color: #aab3ae !important;
  border-color: var(--color-line) !important;
}

/* 同套分册（方案 B） */
.set-volumes {
  scroll-margin-top: 12px;
}

.set-summary {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 9px;
  padding: 10px 12px;
  border: 1px solid #dbe9e2;
  border-radius: 13px;
  background: linear-gradient(165deg, #fbfdfc 0%, #f4f9f6 100%);
}

.set-summary__name {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 13px;
  font-weight: 650;
  line-height: 1.45;
  color: var(--color-ink);
}

.set-summary__name span {
  overflow-wrap: anywhere;
}

.set-summary__name :deep(svg) {
  color: var(--color-green);
  flex-shrink: 0;
}

.set-summary__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.set-list {
  display: flex;
  flex-direction: column;
  border-top: 1px solid var(--color-line);
}

.set-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 8px;
  margin: 0 -8px;
  border-bottom: 1px solid var(--color-line);
  border-radius: 10px;
  color: inherit;
  text-decoration: none;
  transition: background 0.16s ease;
}

.set-item:hover {
  background: #f8faf9;
}

.set-item:last-child {
  border-bottom: 0;
}

.set-item.is-current {
  background: var(--color-green-soft);
  border-bottom-color: transparent;
}

.set-item.is-current:hover {
  background: var(--color-green-soft);
}

.set-item__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.set-item__title {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.45;
  color: var(--color-ink);
}

.set-item__label {
  flex-shrink: 0;
  padding: 1px 6px;
  border-radius: 6px;
  border: 1px solid var(--color-outline);
  background: #fff;
  color: #4f5c56;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.5;
}

.set-item.is-current .set-item__label {
  border-color: #b9d8ca;
  color: var(--color-green);
}

.set-item__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 11px;
  line-height: 1.5;
  color: var(--color-muted);
}

.set-item__current {
  flex-shrink: 0;
}

.set-item__arrow {
  color: #97a19c;
  flex-shrink: 0;
}

.set-foot {
  display: block;
  margin-top: 9px;
  font-size: 11px;
  line-height: 1.65;
  color: #98a19c;
}

.set-hint {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-top: 14px;
  padding: 11px 12px;
  border: 1px dashed var(--color-outline);
  border-radius: 13px;
  background: #fbfcfb;
}

.set-hint__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: var(--color-green-soft);
  color: var(--color-green);
  flex-shrink: 0;
}

.set-hint__text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-muted);
}

.set-hint__text b {
  font-size: 12.5px;
  font-weight: 650;
  color: var(--color-ink);
}

/* 操作记录 Tab */
.detail-history-panel__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 4px;
}

.detail-history-panel__head .section-hint {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.65;
  color: var(--color-muted);
}

.detail-history-panel__refresh {
  flex-shrink: 0;
  gap: 3px;
  min-height: 30px;
  font-size: 11.5px;
  color: #5d6a64;
}

.detail-history-panel__more {
  margin-top: 12px;
  display: flex;
  justify-content: center;
}

.detail-history-panel__foot {
  display: block;
  margin-top: 12px;
  font-size: 10.5px;
  line-height: 1.65;
  color: #98a19c;
}

/* 标签页 */
.detail-tabs {
  margin-top: 22px;
}

.detail-panel {
  padding-top: 16px;
}

.prose {
  font-size: 14px;
  line-height: 1.88;
  color: #414a45;
  text-align: justify;
  white-space: pre-wrap;
  word-break: break-word;
}

.intro-text {
  margin-bottom: 14px;
}

.ai-summary {
  margin-top: 14px;
  padding: 12px 14px;
  border-radius: 12px;
  background: var(--color-mist);
}

.ai-summary__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 7px;
  margin-bottom: 7px;
}

.ai-summary .prose {
  font-size: 13px;
  line-height: 1.8;
  color: #4a544f;
}

.intro-info {
  margin-top: 14px;
  border-top: 1px solid var(--color-line);
}

.inline-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 5px;
  padding: 30px 16px;
  color: var(--color-muted);
}

.inline-empty > .icon {
  color: #a2aca6;
  margin-bottom: 3px;
}

.inline-empty__title {
  font-size: 14px;
  font-weight: 600;
  color: var(--color-ink);
}

.inline-empty__desc {
  font-size: 12.5px;
  line-height: 1.65;
  max-width: 320px;
}

/* 目录 */
.toc-hint {
  margin-bottom: 6px;
}

.toc-list {
  border-top: 1px solid var(--color-line);
}

.toc-item {
  padding: 11px 2px;
  border-bottom: 1px solid var(--color-line);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.6;
  color: var(--color-ink);
}

.toc-item.is-level-2 {
  padding-left: 20px;
  font-size: 13px;
  font-weight: 500;
  color: #4d5852;
}

.toc-item__title {
  word-break: break-word;
}

/* 出版信息 */
.bio-block {
  margin-top: 20px;
}

.bio-block .section-title {
  margin-bottom: 8px;
}

.sources-block {
  margin-top: 10px;
}

.source-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.source-item {
  padding: 11px 12px;
  border-radius: 11px;
  background: var(--color-mist);
}

.source-item__head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
}

.source-item__link {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  font-size: 12px;
  margin-left: auto;
  min-width: 0;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.source-item__quote {
  margin: 8px 0 0;
  padding-left: 9px;
  border-left: 2px solid #d5ddd8;
  font-size: 12.5px;
  line-height: 1.7;
  color: #4e5954;
  word-break: break-word;
}

.source-item__meta {
  margin-top: 6px;
  font-size: 11px;
  color: #8b948f;
  font-family: var(--font-mono);
}

.evidence {
  margin-top: 12px;
  border-top: 1px solid var(--color-line);
  padding-top: 10px;
}

.evidence__summary {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 12.5px;
  font-weight: 550;
  color: var(--color-muted);
  cursor: pointer;
  list-style: none;
  padding: 4px 0;
}

.evidence__summary::-webkit-details-marker {
  display: none;
}

.evidence[open] .evidence__summary .icon {
  transform: rotate(180deg);
}

.evidence__summary .icon {
  transition: transform 0.16s ease;
}

.evidence__list {
  display: flex;
  flex-direction: column;
  gap: 7px;
  padding-top: 6px;
}

.evidence__item {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px 8px;
  font-size: 12.5px;
  line-height: 1.6;
}

.evidence__item .link {
  display: inline-flex;
  align-items: center;
  gap: 2px;
}

/* 移动端底部操作栏 */
.detail-toolbar {
  position: fixed;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 30;
  display: flex;
  gap: 10px;
  padding: 10px 16px calc(12px + var(--safe-bottom));
  background: rgba(255, 255, 255, 0.96);
  border-top: 1px solid var(--color-line);
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
}

.detail-toolbar .btn {
  flex: 1;
}

@media (min-width: 1024px) {
  .detail-toolbar {
    display: none;
  }

  .detail-hero {
    gap: 28px;
    margin-top: 6px;
  }

  .detail-cover {
    flex: 0 0 190px;
    max-width: 190px;
  }

  .detail-title {
    font-size: 25px;
  }

  .detail-meta-line,
  .detail-authors {
    font-size: 13.5px;
  }

  .detail-tabs {
    margin-top: 26px;
  }

  .detail-panel {
    padding-top: 18px;
  }
}

/* 书架抽屉 */
.shelf-books {
  display: flex;
  flex-direction: column;
}

.shelf-book {
  display: flex;
  align-items: center;
  gap: 11px;
  width: 100%;
  padding: 9px 8px;
  margin: 0 -8px;
  border-radius: 10px;
  text-align: left;
  transition: background 0.16s ease;
}

.shelf-book:hover {
  background: var(--color-mist);
}

.shelf-book.is-current {
  background: #f3f9f6;
}

.shelf-book__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.shelf-book__title {
  font-size: 14px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--color-ink);
}

.shelf-book__sub {
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.45;
}

.shelf-book__arrow {
  color: #9aa39e;
  flex-shrink: 0;
}

/* 重新获取确认 */
.refresh-confirm {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.refresh-facts {
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.refresh-facts li {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 13px;
  line-height: 1.6;
  color: #444e49;
}

.refresh-facts .icon {
  color: var(--color-green);
  margin-top: 2px;
  flex-shrink: 0;
}

/* 编辑表单 */
.edit-form {
  padding-bottom: 4px;
}

.form-section + .form-section {
  margin-top: 18px;
  padding-top: 16px;
  border-top: 1px solid var(--color-line);
}

.form-section__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}

.form-section__title {
  margin-bottom: 10px;
  font-size: 14px;
  font-weight: 700;
  line-height: 1.4;
  letter-spacing: 0.1px;
}

.form-section__head .form-section__title {
  margin-bottom: 0;
}

.form-section .form-field:last-child {
  margin-bottom: 0;
}

.form-pair {
  display: flex;
  align-items: center;
  gap: 6px;
}

.form-pair .form-input {
  min-width: 0;
  flex: 1;
}

.form-pair__sep {
  color: #a8b0ac;
  flex-shrink: 0;
}

.author-rows,
.toc-rows {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 8px;
}

.author-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.author-row .form-input {
  flex: 1;
  min-width: 0;
}

.author-row__role {
  flex: 0 0 34%;
}

.toc-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.toc-row__level {
  flex: 0 0 76px;
  padding-left: 9px;
  padding-right: 24px;
  font-size: 12.5px;
  background-position: right 7px center;
}

.toc-row .form-input {
  flex: 1;
  min-width: 0;
}

.edit-error {
  margin-top: 14px;
}

.edit-error__body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 7px;
}
</style>
