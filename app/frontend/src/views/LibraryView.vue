<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { RouterLink, onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import BaseSheet from '../components/BaseSheet.vue'
import BookCover from '../components/BookCover.vue'
import BrandMark from '../components/BrandMark.vue'
import Icon from '../components/Icon.vue'
import ManualBookSheet from '../components/ManualBookSheet.vue'
import { exportEditions, getEditions, getShelves } from '../api'
import { auth, loadMeta } from '../auth'
import { COPY_STATUS_LABEL, INFO_STATUS_LABEL } from '../constants'
import { P0_ENABLED } from '../features'
import { getLibraryView, isP0BannerEnabled, setLibraryView, setP0BannerEnabled, type LibraryView } from '../prefs'
import {
  clearLibraryScroll,
  saveLibraryScroll,
  takeLibraryScroll,
  type LibraryScrollSnapshot,
} from '../libraryScroll'
import { showToast, toastError } from '../toast'
import type {
  BookListItem,
  Copy,
  EditionDetail,
  EditionFilter,
  EditionListParams,
  ExportFormat,
  ExportParams,
  Shelf,
} from '../types'
import { formatMonth, infoStatusLabel, triggerDownload, truncate } from '../utils'

const route = useRoute()
const router = useRouter()

const manualBookOpen = ref(false)

function onManualBookCreated(edition: EditionDetail, copy: Copy | null): void {
  manualBookOpen.value = false
  if (copy) {
    showToast(`已入库到 ${copy.shelf_level_code || '所选层'} 第 ${copy.shelf_order ?? '末'} 位`, 'success')
  } else {
    showToast('已保存为未收藏书目（不占架位）', 'success')
  }
  void router.push(`/books/${edition.id}`)
}

const PAGE_SIZE = 24

interface Criteria {
  q: string
  filter: EditionFilter
  statuses: string[]
  category: string
  shelf: string
  key: boolean
  ebook: boolean
}

const QUICK_TABS: { value: EditionFilter; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'on_shelf', label: '在书架' },
  { value: 'sold', label: '已卖出' },
  { value: 'uncollected', label: '未收藏' },
  { value: 'key', label: '重点' },
  { value: 'ebook', label: '电子书' },
]

const STATUS_OPTIONS = [
  { value: 'on_shelf', label: '在书架' },
  { value: 'sold', label: '已卖出' },
  { value: 'uncollected', label: '未收藏' },
]

function queryText(value: unknown): string {
  if (typeof value === 'string') return value.trim()
  if (Array.isArray(value) && typeof value[0] === 'string') return value[0].trim()
  return ''
}

function parseCriteria(): Criteria {
  const rawFilter = queryText(route.query.filter)
  const filter: EditionFilter = ['all', 'on_shelf', 'sold', 'uncollected', 'key', 'ebook'].includes(rawFilter)
    ? (rawFilter as EditionFilter)
    : 'all'
  const rawStatus = queryText(route.query.status)
  const statuses = rawStatus
    .split(',')
    .map((s) => s.trim())
    .filter((s) => ['on_shelf', 'sold', 'uncollected'].includes(s))
  const keyRaw = route.query.key ?? route.query.key_flag
  const ebookRaw = route.query.ebook ?? route.query.has_ebook
  return {
    q: queryText(route.query.q),
    filter,
    statuses: Array.from(new Set(statuses)),
    category: queryText(route.query.category) || queryText(route.query.category_l1),
    shelf: queryText(route.query.shelf).toUpperCase().slice(0, 1),
    key: keyRaw === '1' || keyRaw === 'true',
    ebook: ebookRaw === '1' || ebookRaw === 'true',
  }
}

const criteria = computed<Criteria>(() => parseCriteria())
const criteriaKey = computed(() => JSON.stringify(criteria.value))

const qInput = ref(criteria.value.q)
const loading = ref(true)
const loadingMore = ref(false)
const error = ref('')
const items = ref<BookListItem[]>([])
const total = ref(0)
const page = ref(1)
const view = ref<LibraryView>(getLibraryView())

const filterOpen = ref(false)
const draft = reactive({
  statuses: [] as string[],
  category: '',
  shelf: '',
  key: false,
  ebook: false,
})

const metaError = ref(false)
const shelves = ref<Shelf[]>([])
const shelvesError = ref(false)

const p0BannerEnabled = ref(isP0BannerEnabled())
const p0BannerDismissed = ref(false)

let requestSeq = 0
let qTimer: number | undefined
let firstCriteriaRun = true
/** 从图书详情返回书库时的滚动记忆；读取即清空（不持久化）。 */
let pendingRestore: LibraryScrollSnapshot | null = takeLibraryScroll(route.fullPath)

const quickTabs = QUICK_TABS
const statusOptions = STATUS_OPTIONS

const taxonomy = computed(() => auth.meta?.taxonomy ?? [])
const shelfOptions = computed(() =>
  shelves.value.map((shelf) => ({
    code: shelf.code,
    name: shelf.name,
    count: shelf.levels.reduce((sum, level) => sum + (level.book_count || 0), 0),
  })),
)

const activeBatch = computed(() => auth.meta?.p0?.active_batch ?? null)
const p0BannerLabel = computed(() =>
  activeBatch.value?.mode === 'shelf'
    ? `${activeBatch.value.shelf_level_code || 'A01'} 入库验证进行中`
    : 'P0 验证进行中',
)
const p0ViewLabel = computed(() => (activeBatch.value?.mode === 'shelf' ? '查看入库验证' : '查看 P0 验证'))
const verifiedCount = computed(() => activeBatch.value?.verified_count ?? 0)
const targetTotal = computed(() => activeBatch.value?.target_total ?? 0)
const p0Percent = computed(() =>
  targetTotal.value > 0 ? Math.min(100, Math.round((verifiedCount.value / targetTotal.value) * 100)) : 0,
)
const showP0Banner = computed(() => {
  if (!P0_ENABLED) return false
  if (!p0BannerEnabled.value || p0BannerDismissed.value) return false
  const batch = activeBatch.value
  if (!batch) return false
  if (batch.status && batch.status !== 'active') return false
  if (targetTotal.value <= 0) return false
  return verifiedCount.value < targetTotal.value
})

const filterCount = computed(() => {
  const c = criteria.value
  return (
    c.statuses.length +
    (c.category ? 1 : 0) +
    (c.shelf ? 1 : 0) +
    (c.key ? 1 : 0) +
    (c.ebook ? 1 : 0)
  )
})

interface FilterChip {
  key: string
  label: string
  remove: () => void
}

const chips = computed<FilterChip[]>(() => {
  const c = criteria.value
  const list: FilterChip[] = []
  for (const status of c.statuses) {
    list.push({
      key: `status:${status}`,
      label: COPY_STATUS_LABEL[status] ?? status,
      remove: () =>
        updateQuery({
          status: c.statuses.filter((s) => s !== status).join(',') || undefined,
        }),
    })
  }
  if (c.category) {
    list.push({ key: 'category', label: `分类：${c.category}`, remove: () => updateQuery({ category: undefined }) })
  }
  if (c.shelf) {
    list.push({ key: 'shelf', label: `书架：${c.shelf} 架`, remove: () => updateQuery({ shelf: undefined }) })
  }
  if (c.key && c.filter !== 'key') {
    list.push({ key: 'key', label: '仅重点', remove: () => updateQuery({ key: undefined }) })
  }
  if (c.ebook && c.filter !== 'ebook') {
    list.push({ key: 'ebook', label: '有电子版', remove: () => updateQuery({ ebook: undefined }) })
  }
  return list
})

const hasAnyCriteria = computed(() => {
  const c = criteria.value
  return (
    Boolean(c.q) ||
    c.filter !== 'all' ||
    c.statuses.length > 0 ||
    Boolean(c.category) ||
    Boolean(c.shelf) ||
    c.key ||
    c.ebook
  )
})

const hasMore = computed(() => items.value.length < total.value)
const remaining = computed(() => Math.max(0, total.value - items.value.length))

/* ------------------------------ 路由 query 同步 ------------------------------ */

function updateQuery(partial: Record<string, string | undefined>): void {
  const next: Record<string, string> = {}
  for (const [key, value] of Object.entries(route.query)) {
    if (typeof value === 'string' && value && key !== 'q') next[key] = value
  }
  const qValue = 'q' in partial ? partial.q : qInput.value.trim() || criteria.value.q || undefined
  if (qValue) next.q = qValue
  for (const [key, value] of Object.entries(partial)) {
    if (key === 'q') continue
    if (value === undefined || value === '') delete next[key]
    else next[key] = value
  }
  void router.replace({ path: '/', query: next })
}

function setQuickFilter(value: EditionFilter): void {
  updateQuery({ filter: value === 'all' ? undefined : value })
}

function clearFilters(): void {
  updateQuery({ status: undefined, category: undefined, shelf: undefined, key: undefined, ebook: undefined })
}

function clearAll(): void {
  window.clearTimeout(qTimer)
  qInput.value = ''
  void router.replace({ path: '/', query: {} })
}

/* ------------------------------ 导出当前筛选 ------------------------------ */

const exportOpen = ref(false)
const exporting = ref<ExportFormat | ''>('')
const exportError = ref('')
const tabsList = ref<HTMLElement | null>(null)

const quickFilterLabel = computed(
  () => QUICK_TABS.find((tab) => tab.value === criteria.value.filter)?.label ?? '全部',
)

const exportConditions = computed<string[]>(() => {
  const c = criteria.value
  const list: string[] = []
  if (c.q) list.push(`搜索「${c.q}」`)
  if (c.filter !== 'all') list.push(`快捷筛选：${quickFilterLabel.value}`)
  for (const status of c.statuses) list.push(`状态：${COPY_STATUS_LABEL[status] ?? status}`)
  if (c.category) list.push(`分类：${c.category}`)
  if (c.shelf) list.push(`书架：${c.shelf} 架`)
  if (c.key && c.filter !== 'key') list.push('仅重点')
  if (c.ebook && c.filter !== 'ebook') list.push('有电子版')
  return list
})

const exportSubtitle = computed(() =>
  exportConditions.value.length ? `按当前条件导出：${exportConditions.value.join('、')}` : '未设置搜索与筛选，将导出全部藏书',
)

function currentExportParams(): ExportParams {
  const c = criteria.value
  const params: ExportParams = {}
  if (c.q) params.q = c.q
  if (c.filter !== 'all') params.filter = c.filter
  if (c.statuses.length) params.status = c.statuses.join(',')
  if (c.category) params.category_l1 = c.category
  if (c.shelf) params.shelf = c.shelf
  if (c.key) params.key_flag = 'true'
  if (c.ebook) params.has_ebook = 'true'
  return params
}

function openExport(): void {
  exportError.value = ''
  exportOpen.value = true
}

async function doExport(format: ExportFormat): Promise<void> {
  if (exporting.value) return
  exporting.value = format
  exportError.value = ''
  try {
    const { blob, filename } = await exportEditions(format, currentExportParams())
    triggerDownload(blob, filename)
    showToast(`已开始下载${format === 'xlsx' ? ' Excel' : ' CSV'} 藏书清单`, 'success')
    exportOpen.value = false
  } catch (err) {
    exportError.value = errorMessageOf(err).replace('书库加载失败，请稍后重试', '导出失败，请稍后重试')
  } finally {
    exporting.value = ''
  }
}

function scrollActiveTab(): void {
  const container = tabsList.value
  if (!container) return
  const active = container.querySelector<HTMLElement>('.tab.is-active')
  if (!active) return
  const box = container.getBoundingClientRect()
  const tab = active.getBoundingClientRect()
  const delta = tab.left - box.left - (box.width - tab.width) / 2
  if (Math.abs(delta) < 4) return
  container.scrollTo({ left: Math.max(0, container.scrollLeft + delta), behavior: 'smooth' })
}

/* ------------------------------ 请求 ------------------------------ */

function buildParams(targetPage: number): EditionListParams {
  const c = criteria.value
  const params: EditionListParams = {
    page: targetPage,
    page_size: PAGE_SIZE,
  }
  if (c.q) params.q = c.q
  if (c.filter !== 'all') params.filter = c.filter
  if (c.statuses.length) params.status = c.statuses.join(',')
  if (c.category) params.category_l1 = c.category
  if (c.shelf) params.shelf = c.shelf
  if (c.key) params.key_flag = 'true'
  if (c.ebook) params.has_ebook = 'true'
  return params
}

function errorMessageOf(err: unknown): string {
  if (err && typeof err === 'object' && 'message' in err) {
    const message = String((err as { message?: unknown }).message ?? '')
    if (message) return message
  }
  return '书库加载失败，请稍后重试'
}

async function loadPage(reset: boolean): Promise<void> {
  const seq = ++requestSeq
  if (reset) {
    loading.value = true
    loadingMore.value = false
    error.value = ''
    items.value = []
    total.value = 0
    page.value = 1
  } else {
    loadingMore.value = true
  }
  const targetPage = reset ? 1 : page.value + 1
  try {
    const response = await getEditions(buildParams(targetPage))
    if (seq !== requestSeq) return
    if (reset) {
      items.value = response.items ?? []
      page.value = response.page || 1
    } else {
      const seen = new Set(items.value.map((item) => item.id))
      const fresh = (response.items ?? []).filter((item) => !seen.has(item.id))
      items.value = [...items.value, ...fresh]
      page.value = response.page || targetPage
    }
    total.value = response.total ?? items.value.length
    error.value = ''
  } catch (err) {
    if (seq !== requestSeq) return
    if (reset) {
      error.value = errorMessageOf(err)
      items.value = []
      total.value = 0
    } else {
      toastError(err, '加载更多失败，请稍后重试')
    }
  } finally {
    if (seq === requestSeq) {
      loading.value = false
      loadingMore.value = false
    } else if (!reset) {
      loadingMore.value = false
    }
  }
}

function loadMore(): void {
  if (loading.value || loadingMore.value || !hasMore.value) return
  void loadPage(false)
}

function retry(): void {
  if (metaError.value) void loadFilterMeta(true)
  if (shelvesError.value) void loadFilterShelves()
  void loadPage(true)
}

async function loadFilterMeta(force = false): Promise<void> {
  try {
    await loadMeta(force)
    metaError.value = false
  } catch {
    metaError.value = true
  }
}

async function loadFilterShelves(): Promise<void> {
  try {
    const response = await getShelves()
    shelves.value = response.items ?? []
    shelvesError.value = false
  } catch {
    shelvesError.value = true
  }
}

/* ------------------------------ 搜索 ------------------------------ */

function submitSearch(): void {
  window.clearTimeout(qTimer)
  const trimmed = qInput.value.trim()
  if (trimmed !== criteria.value.q) {
    updateQuery({ q: trimmed || undefined })
  } else if (error.value) {
    retry()
  }
  if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
}

function clearSearch(): void {
  window.clearTimeout(qTimer)
  qInput.value = ''
  if (criteria.value.q) {
    updateQuery({ q: undefined })
  } else {
    void loadPage(true)
  }
}

watch(qInput, () => {
  window.clearTimeout(qTimer)
  qTimer = window.setTimeout(() => {
    const trimmed = qInput.value.trim()
    if (trimmed !== criteria.value.q) {
      updateQuery({ q: trimmed || undefined })
    }
  }, 280)
})

watch(
  () => criteria.value.q,
  (q) => {
    if (qInput.value.trim() !== q) qInput.value = q
  },
)

/* ------------------------------ 返回书库时恢复滚动位置 ------------------------------ */

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

/** 等列表把滚动高度撑到目标位置（或超时，取当前可达最大值）。 */
function waitForScrollable(targetY: number): Promise<void> {
  return new Promise((resolve) => {
    const started = performance.now()
    const step = (): void => {
      const max = Math.max(0, document.documentElement.scrollHeight - window.innerHeight)
      if (max >= targetY - 2 || performance.now() - started > 1800) {
        resolve()
        return
      }
      window.requestAnimationFrame(step)
    }
    window.requestAnimationFrame(step)
  })
}

function applyRestoreScroll(targetY: number): void {
  const max = Math.max(0, document.documentElement.scrollHeight - window.innerHeight)
  window.scrollTo({ top: Math.min(targetY, max), behavior: 'auto' })
}

/**
 * 恢复“书库→详情→返回”前的滚动位置：
 * 1) 先补加载到离开时的页数（用户点过“加载更多”也能回到原位置）；
 * 2) 等列表/卡片渲染出足够高度后滚到目标位置；
 * 3) 稍后再校正一次，抵消封面懒加载/布局微调造成的偏移。
 */
async function restorePendingScroll(): Promise<void> {
  const target = pendingRestore
  if (!target) return
  pendingRestore = null
  if (route.fullPath !== target.path) return
  let guard = 0
  while (page.value < target.pages && hasMore.value && !error.value && guard < 20) {
    guard += 1
    await loadPage(false)
  }
  if (route.fullPath !== target.path) return
  await nextTick()
  await waitForScrollable(target.scrollY)
  if (route.fullPath !== target.path) return
  applyRestoreScroll(target.scrollY)
  await sleep(90)
  await nextTick()
  if (route.fullPath === target.path) applyRestoreScroll(target.scrollY)
  await sleep(220)
  await nextTick()
  if (route.fullPath === target.path) applyRestoreScroll(target.scrollY)
}

watch(
  criteriaKey,
  async () => {
    const shouldScroll = !firstCriteriaRun
    firstCriteriaRun = false
    if (shouldScroll && typeof window !== 'undefined' && window.scrollY > 120) {
      window.scrollTo({ top: 0, behavior: 'auto' })
    }
    await loadPage(true)
    if (pendingRestore) await restorePendingScroll()
  },
  { immediate: true },
)

// 离开书库：进入图书详情时记录当前滚动位置/已加载页数；去其他页面则清除，避免误恢复。
onBeforeRouteLeave((to) => {
  if (to.name === 'book-detail') {
    saveLibraryScroll({
      path: route.fullPath,
      scrollY: window.scrollY,
      pages: page.value,
      items: items.value.length,
    })
  } else {
    clearLibraryScroll()
  }
})

watch(
  () => criteria.value.filter,
  () => {
    void nextTick(scrollActiveTab)
  },
  { immediate: true },
)

/* ------------------------------ 视图 / P0 提示 ------------------------------ */

function switchView(next: LibraryView): void {
  view.value = next
  setLibraryView(next)
}

function dismissP0Banner(): void {
  p0BannerDismissed.value = true
  p0BannerEnabled.value = false
  setP0BannerEnabled(false)
  showToast('已隐藏 P0 提示，可在“我的”页重新开启', 'info')
}

/* ------------------------------ 筛选弹层 ------------------------------ */

function openFilters(): void {
  const c = criteria.value
  draft.statuses = [...c.statuses]
  draft.category = c.category
  draft.shelf = c.shelf
  draft.key = c.key || c.filter === 'key'
  draft.ebook = c.ebook || c.filter === 'ebook'
  filterOpen.value = true
  if (metaError.value || (!auth.meta && !taxonomy.value.length)) void loadFilterMeta(true)
  if (shelvesError.value || !shelves.value.length) void loadFilterShelves()
}

function toggleDraftStatus(value: string): void {
  const index = draft.statuses.indexOf(value)
  if (index >= 0) draft.statuses.splice(index, 1)
  else draft.statuses.push(value)
}

function clearDraft(): void {
  draft.statuses = []
  draft.category = ''
  draft.shelf = ''
  draft.key = false
  draft.ebook = false
}

function applyFilters(): void {
  const currentFilter = criteria.value.filter
  let nextFilter: string | undefined = currentFilter === 'all' ? undefined : currentFilter
  if (currentFilter === 'key' && !draft.key) nextFilter = undefined
  if (currentFilter === 'ebook' && !draft.ebook) nextFilter = undefined
  updateQuery({
    filter: nextFilter,
    status: draft.statuses.join(',') || undefined,
    category: draft.category || undefined,
    shelf: draft.shelf || undefined,
    key: draft.key && currentFilter !== 'key' ? '1' : undefined,
    ebook: draft.ebook && currentFilter !== 'ebook' ? '1' : undefined,
  })
  filterOpen.value = false
}

onMounted(() => {
  void loadFilterMeta(true)
  void loadFilterShelves()
})

onBeforeUnmount(() => {
  window.clearTimeout(qTimer)
})

// 模板辅助
function statusSummaryLabel(book: BookListItem): string {
  if (book.status_summary === 'on_shelf') return '在书架'
  if (book.status_summary === 'sold') return '已卖出'
  return '未收藏'
}

function infoLabel(status: string): string {
  return INFO_STATUS_LABEL[status] ?? infoStatusLabel(status)
}

function infoTagClass(status: string): string {
  if (status === 'needs_review' || status === 'pending_info') return 'tag--warn'
  return 'tag--outline'
}

/** 已卖出：原位置 + 售出月份（由 BookListItem 扩展字段提供）。 */
function soldMeta(book: BookListItem): string {
  const parts: string[] = []
  if (book.last_location_code) parts.push(`原 ${book.last_location_code}`)
  if (book.sold_at) parts.push(formatMonth(book.sold_at))
  return parts.join(' · ')
}

/** 分册/套装标签（方案 B）：优先显示分册标签（含序号/总数），否则显示套装名；无则空。 */
function volumeTagFull(book: BookListItem): string {
  const label = book.volume_label?.trim()
  if (label) {
    const index = book.volume_index
    const total = book.volume_total
    const seq = index && total ? ` ${index}/${total}` : index ? ` 第${index}册` : ''
    return `分册：${label}${seq}`
  }
  const setName = book.set_name?.trim()
  return setName ? `套装：${setName}` : ''
}

function volumeTag(book: BookListItem): string {
  const full = volumeTagFull(book)
  if (!full) return ''
  return full.length > 16 ? truncate(full, 16) : full
}

function bookAria(book: BookListItem): string {
  const parts = [book.title || '书名待补充', statusSummaryLabel(book)]
  if (volumeTagFull(book)) parts.push(volumeTagFull(book))
  if (book.status_summary === 'sold' && soldMeta(book)) parts.push(soldMeta(book))
  if (book.status_summary === 'on_shelf' && book.location) parts.push(book.location)
  if (book.info_status !== 'complete') parts.push(`资料${infoLabel(book.info_status)}`)
  return parts.join('，')
}
</script>

<template>
  <div class="page page--library">
    <!-- 顶栏：移动端品牌 / 桌面端标题 + 视图切换 -->
    <header class="lib-head">
      <div class="lib-head__left">
        <RouterLink to="/" class="lib-brand" aria-label="一架书 书库">
          <BrandMark :size="28" />
          <span>一架书</span>
        </RouterLink>
        <div class="lib-heading">
          <h1>书库</h1>
          <p v-if="!loading && !error" class="lib-heading__count">共 {{ total }} 种图书</p>
        </div>
      </div>
      <div class="lib-head__right">
        <button
          type="button"
          class="lib-manual-btn"
          aria-label="手动录入无 ISBN 图书"
          title="手动录入无 ISBN 图书"
          @click="manualBookOpen = true"
        >
          <Icon name="plus" :size="15" /><span>无 ISBN</span>
        </button>
        <div class="view-toggle" role="group" aria-label="视图切换">
        <button
          type="button"
          :class="{ 'is-active': view === 'grid' }"
          :aria-pressed="view === 'grid'"
          aria-label="封面视图"
          title="封面视图"
          @click="switchView('grid')"
        >
          <Icon name="grid" :size="17" />
        </button>
          <button
            type="button"
            :class="{ 'is-active': view === 'list' }"
            :aria-pressed="view === 'list'"
            aria-label="列表视图"
            title="列表视图"
            @click="switchView('list')"
          >
            <Icon name="list" :size="17" />
          </button>
        </div>
      </div>
    </header>

    <!-- P0 进行中的轻量入口 -->
    <div v-if="showP0Banner" class="p0-banner">
      <RouterLink to="/p0" class="p0-banner__main">
        <span class="p0-banner__dot" aria-hidden="true" />
        <span class="p0-banner__text">
          <strong>{{ p0BannerLabel }}</strong>
          <span class="p0-banner__sub">已核对 {{ verifiedCount }}/{{ targetTotal }}</span>
        </span>
        <span class="p0-banner__progress" aria-hidden="true"><i :style="{ width: `${p0Percent}%` }" /></span>
        <span class="p0-banner__go">查看<Icon name="go" :size="13" /></span>
      </RouterLink>
      <button
        type="button"
        class="p0-banner__close"
        aria-label="关闭 P0 提示，可在“我的”页重新开启"
        @click="dismissP0Banner"
      >
        <Icon name="close" :size="14" />
      </button>
    </div>

    <!-- 搜索 -->
    <form class="lib-search" role="search" @submit.prevent="submitSearch">
      <Icon name="search" :size="19" class="lib-search__icon" />
      <input
        v-model="qInput"
        class="lib-search__input"
        type="text"
        inputmode="search"
        enterkeyhint="search"
        placeholder="搜索书名、作者或 ISBN"
        aria-label="搜索书名、作者或 ISBN"
        autocomplete="off"
        autocapitalize="none"
        spellcheck="false"
      />
      <button
        v-if="qInput"
        type="button"
        class="lib-search__clear"
        aria-label="清空搜索"
        @click="clearSearch"
      >
        <Icon name="close" :size="14" />
      </button>
    </form>

    <!-- 快捷筛选 + 更多筛选 + 导出当前筛选 -->
    <div class="lib-tabs">
      <div ref="tabsList" class="tabs lib-tabs__list" role="tablist" aria-label="快捷筛选">
        <button
          v-for="tab in quickTabs"
          :key="tab.value"
          type="button"
          role="tab"
          class="tab"
          :class="{ 'is-active': criteria.filter === tab.value }"
          :aria-selected="criteria.filter === tab.value"
          @click="setQuickFilter(tab.value)"
        >
          {{ tab.label }}
        </button>
      </div>
      <button
        type="button"
        class="lib-filter-btn"
        :class="{ 'is-active': filterCount > 0 }"
        aria-label="进一步筛选"
        aria-haspopup="dialog"
        @click="openFilters"
      >
        <Icon name="tune" :size="16" />
        <span>筛选</span>
        <span v-if="filterCount" class="lib-filter-btn__count">{{ filterCount }}</span>
      </button>
      <button
        type="button"
        class="lib-export-btn"
        aria-label="导出当前筛选"
        title="导出当前筛选（Excel / CSV）"
        aria-haspopup="dialog"
        @click="openExport"
      >
        <Icon name="download" :size="16" />
      </button>
    </div>

    <!-- 已应用的进一步筛选 -->
    <div v-if="chips.length" class="lib-chips">
      <button
        v-for="chip in chips"
        :key="chip.key"
        type="button"
        class="filter-chip"
        :aria-label="`移除筛选：${chip.label}`"
        @click="chip.remove()"
      >
        <span>{{ chip.label }}</span>
        <Icon name="close" :size="12" />
      </button>
      <button type="button" class="lib-chips__clear" @click="clearFilters">清除筛选</button>
    </div>

    <!-- 结果信息 -->
    <div v-if="!loading && !error && items.length" class="lib-meta">
      <span>
        <template v-if="criteria.q">搜索「{{ criteria.q }}」 · </template>共 <b>{{ total }}</b> 种
      </span>
      <span class="lib-meta__hint">按相关度排序</span>
    </div>

    <!-- 加载中骨架 -->
    <div v-if="loading" :class="view === 'grid' ? 'books-grid' : 'book-list'" aria-hidden="true">
      <template v-if="view === 'grid'">
        <div v-for="n in 6" :key="n" class="book-skeleton">
          <div class="skeleton book-skeleton__cover" />
          <div class="skeleton book-skeleton__line" />
          <div class="skeleton book-skeleton__line book-skeleton__line--short" />
        </div>
      </template>
      <template v-else>
        <div v-for="n in 5" :key="n" class="row-skeleton">
          <div class="skeleton row-skeleton__cover" />
          <div class="row-skeleton__lines">
            <div class="skeleton book-skeleton__line" style="width: 62%; margin-top: 0" />
            <div class="skeleton book-skeleton__line book-skeleton__line--short" style="width: 38%" />
          </div>
        </div>
      </template>
    </div>

    <!-- 加载失败 -->
    <div v-else-if="error" class="empty">
      <span class="empty__icon"><Icon name="alert" :size="24" /></span>
      <p class="empty__title">书库加载失败</p>
      <p class="empty__desc">{{ error }}</p>
      <div class="empty__actions">
        <button type="button" class="btn btn--primary btn--sm" @click="retry">重新加载</button>
      </div>
    </div>

    <!-- 空状态 -->
    <div v-else-if="!items.length" class="empty lib-empty">
      <span class="empty__icon"><Icon :name="hasAnyCriteria ? 'search' : 'lib'" :size="24" /></span>
      <template v-if="!hasAnyCriteria">
        <p class="empty__title">书库还没有书，去扫码录入第一本</p>
        <p class="empty__desc">
          对准书背的 EAN-13 条码即可入库；A01 已按书架顺序完成入库与验证。
        </p>
        <div class="empty__actions">
          <RouterLink to="/scan" class="btn btn--primary btn--sm">
            <Icon name="scan" :size="16" />去扫码录入
          </RouterLink>
          <RouterLink v-if="P0_ENABLED && activeBatch" to="/p0" class="btn btn--outline btn--sm">
            {{ p0ViewLabel }}
          </RouterLink>
        </div>
      </template>
      <template v-else>
        <p class="empty__title">
          {{ criteria.q ? `没有找到与「${criteria.q}」匹配的书` : '书库中没有匹配的书' }}
        </p>
        <p class="empty__desc">换个关键词，或者调整筛选条件再试试。</p>
        <div class="empty__actions">
          <button type="button" class="btn btn--primary btn--sm" @click="clearAll">清除搜索与筛选</button>
          <RouterLink to="/scan" class="btn btn--outline btn--sm">去扫码录入</RouterLink>
        </div>
      </template>
    </div>

    <!-- 封面 / 列表 -->
    <template v-else>
      <div v-if="view === 'grid'" class="books-grid">
        <RouterLink
          v-for="book in items"
          :key="book.id"
          :to="`/books/${book.id}`"
          class="book-card"
          :aria-label="bookAria(book)"
        >
          <div class="book-card__cover">
            <BookCover :book="book" />
            <span v-if="book.key_flag" class="book-card__star" title="重点图书">
              <Icon name="star" :size="12" filled />
            </span>
          </div>
          <div class="book-card__title clamp-2">{{ book.title || '书名待补充' }}</div>
          <div class="book-card__meta">
            <template v-if="book.status_summary === 'on_shelf'">
              <span class="book-card__loc mono">{{ book.location || '在架' }}</span>
              <span class="book-card__status">在书架</span>
            </template>
            <template v-else>
              <span class="book-card__status">{{ statusSummaryLabel(book) }}</span>
            </template>
            <span
              v-if="volumeTag(book)"
              class="tag tag--outline book-card__volume-tag"
              :title="volumeTagFull(book)"
            >
              {{ volumeTag(book) }}
            </span>
            <span
              v-if="book.info_status !== 'complete'"
              class="tag book-card__info-tag"
              :class="infoTagClass(book.info_status)"
              :title="`资料状态：${infoLabel(book.info_status)}`"
            >
              {{ infoLabel(book.info_status) }}
            </span>
            <span v-if="book.ebook_status === 'have'" class="book-card__ebook">
              <Icon name="file" :size="11" />电子版
            </span>
            <span v-if="book.status_summary === 'sold' && soldMeta(book)" class="book-card__soldmeta">
              {{ soldMeta(book) }}
            </span>
            <span v-if="book.edition_statement" class="book-card__sub">{{ book.edition_statement }}</span>
          </div>
        </RouterLink>
      </div>

      <div v-else class="book-list">
        <RouterLink
          v-for="book in items"
          :key="book.id"
          :to="`/books/${book.id}`"
          class="book-row"
          :aria-label="bookAria(book)"
        >
          <BookCover :book="book" small />
          <div class="book-row__main">
            <div class="book-row__title">
              <span class="clamp-1">{{ book.title || '书名待补充' }}</span>
              <Icon v-if="book.key_flag" name="star" :size="13" filled class="book-row__star" />
            </div>
            <div class="book-row__sub">
              <span>{{ book.category_l1 || '未分类' }}</span>
              <template v-if="book.edition_statement">
                <span class="book-row__sep">/</span><span>{{ book.edition_statement }}</span>
              </template>
              <template v-if="volumeTag(book)">
                <span class="book-row__sep">/</span><span class="book-row__volume">{{ volumeTagFull(book) }}</span>
              </template>
              <template v-if="book.ebook_status === 'have'">
                <span class="book-row__sep">/</span><span>电子版</span>
              </template>
              <template v-if="book.info_status !== 'complete'">
                <span class="book-row__sep">/</span>
                <span class="book-row__info" :class="`is-${book.info_status}`">{{ infoLabel(book.info_status) }}</span>
              </template>
            </div>
          </div>
          <div class="book-row__side">
            <template v-if="book.status_summary === 'on_shelf'">
              <span class="book-row__loc mono">{{ book.location || '在架' }}</span>
              <span class="book-row__side-sub">在书架</span>
            </template>
            <template v-else-if="book.status_summary === 'sold'">
              <span class="book-row__status">已卖出</span>
              <span class="book-row__side-sub book-row__side-sub--sold">{{ soldMeta(book) || '原位置未知' }}</span>
            </template>
            <template v-else>
              <span class="book-row__status">未收藏</span>
              <span class="book-row__side-sub">暂无实体册</span>
            </template>
          </div>
        </RouterLink>
      </div>

      <div v-if="hasMore" class="lib-more">
        <button
          type="button"
          class="btn btn--outline btn--sm"
          :disabled="loadingMore"
          @click="loadMore"
        >
          <span v-if="loadingMore" class="spinner spinner--sm" aria-hidden="true" />
          {{ loadingMore ? '加载中…' : `加载更多（还有 ${remaining} 种）` }}
        </button>
      </div>
      <p v-else class="lib-end">已显示全部 {{ total }} 种</p>
    </template>

    <!-- 进一步筛选抽屉 -->
    <BaseSheet
      :open="filterOpen"
      title="进一步筛选"
      subtitle="状态可多选；分类、书架为单选，可与快捷筛选叠加"
      size="md"
      @close="filterOpen = false"
    >
      <div class="filter-section">
        <div class="filter-section__head">
          <h3>收藏状态</h3>
          <span class="hint">可多选</span>
        </div>
        <div class="chip-row">
          <button
            v-for="opt in statusOptions"
            :key="opt.value"
            type="button"
            class="choice-chip"
            :class="{ 'is-active': draft.statuses.includes(opt.value) }"
            :aria-pressed="draft.statuses.includes(opt.value)"
            @click="toggleDraftStatus(opt.value)"
          >
            <Icon v-if="draft.statuses.includes(opt.value)" name="check" :size="13" />
            {{ opt.label }}
          </button>
        </div>
        <p class="filter-hint">不选状态 = 同时包含在架、已卖出与未收藏。</p>
      </div>

      <div class="filter-section">
        <div class="filter-section__head">
          <h3>一级分类</h3>
          <button v-if="draft.category" type="button" class="filter-clear-inline" @click="draft.category = ''">
            不限
          </button>
        </div>
        <div v-if="taxonomy.length" class="chip-row">
          <button
            type="button"
            class="choice-chip"
            :class="{ 'is-active': !draft.category }"
            @click="draft.category = ''"
          >
            全部分类
          </button>
          <button
            v-for="cat in taxonomy"
            :key="cat.id ?? cat.name"
            type="button"
            class="choice-chip"
            :class="{ 'is-active': draft.category === cat.name }"
            :aria-pressed="draft.category === cat.name"
            @click="draft.category = cat.name"
          >
            {{ cat.name }}
          </button>
        </div>
        <div v-else class="filter-empty">
          <span>{{ metaError ? '分类加载失败' : '暂无分类数据' }}</span>
          <button type="button" class="link" @click="loadFilterMeta(true)">重新加载</button>
        </div>
      </div>

      <div class="filter-section">
        <div class="filter-section__head">
          <h3>书架</h3>
          <span class="hint">仅筛在架于该书架的书目</span>
        </div>
        <div v-if="shelfOptions.length" class="chip-row">
          <button
            type="button"
            class="choice-chip"
            :class="{ 'is-active': !draft.shelf }"
            @click="draft.shelf = ''"
          >
            全部书架
          </button>
          <button
            v-for="shelf in shelfOptions"
            :key="shelf.code"
            type="button"
            class="choice-chip"
            :class="{ 'is-active': draft.shelf === shelf.code }"
            :aria-pressed="draft.shelf === shelf.code"
            @click="draft.shelf = shelf.code"
          >
            {{ shelf.code }} 架
            <span class="choice-chip__count">{{ shelf.count }}</span>
          </button>
        </div>
        <div v-else class="filter-empty">
          <span>{{ shelvesError ? '书架加载失败' : '暂无书架数据' }}</span>
          <button type="button" class="link" @click="loadFilterShelves">重新加载</button>
        </div>
      </div>

      <div class="filter-section">
        <div class="filter-section__head">
          <h3>其他条件</h3>
        </div>
        <div class="filter-switches">
          <button
            type="button"
            class="filter-switch"
            :class="{ 'is-active': draft.key }"
            role="switch"
            :aria-checked="draft.key"
            @click="draft.key = !draft.key"
          >
            <span class="filter-switch__text">
              <Icon name="star" :size="16" :filled="draft.key" />仅重点图书
            </span>
            <span class="switch" aria-hidden="true"><span class="switch__thumb" /></span>
          </button>
          <button
            type="button"
            class="filter-switch"
            :class="{ 'is-active': draft.ebook }"
            role="switch"
            :aria-checked="draft.ebook"
            @click="draft.ebook = !draft.ebook"
          >
            <span class="filter-switch__text">
              <Icon name="file" :size="16" />有电子版
            </span>
            <span class="switch" aria-hidden="true"><span class="switch__thumb" /></span>
          </button>
        </div>
        <p class="filter-hint">“有电子版”按电子书状态为「已有电子版」筛选；补全电子书请到「我的 → 电子书补全」。</p>
      </div>

      <template #footer>
        <button type="button" class="btn btn--outline" @click="clearDraft">清空条件</button>
        <button type="button" class="btn btn--primary" @click="applyFilters">查看结果</button>
      </template>
    </BaseSheet>

    <!-- 导出当前筛选 -->
    <BaseSheet
      :open="exportOpen"
      title="导出当前筛选"
      :subtitle="exportSubtitle"
      size="sm"
      :dismissible="!exporting"
      @close="exportOpen = false"
    >
      <div class="export-sheet">
        <div class="export-sheet__summary">
          <span class="export-sheet__label">当前结果</span>
          <b class="export-sheet__count">{{ total }} 种</b>
        </div>
        <div v-if="exportConditions.length" class="export-sheet__chips">
          <span v-for="item in exportConditions" :key="item" class="tag tag--outline">{{ item }}</span>
        </div>
        <p v-else class="hint">当前没有搜索与筛选条件，将导出全部藏书。</p>
        <div class="notice notice--mist">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            导出将沿用当前搜索词、快捷筛选与进一步筛选条件；包含书名、作者、ISBN、架位、收藏状态、重点、电子版状态、复本数与分册标签等 22 列，不包含电子书文件本体。
          </div>
        </div>
        <p v-if="exportError" class="form-error" role="alert">
          <Icon name="alert" :size="14" class="form-error__icon" /><span>{{ exportError }}</span>
        </p>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="Boolean(exporting)" @click="doExport('csv')">
          <span v-if="exporting === 'csv'" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="file" :size="15" />导出 CSV
        </button>
        <button type="button" class="btn btn--primary" :disabled="Boolean(exporting)" @click="doExport('xlsx')">
          <span v-if="exporting === 'xlsx'" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="file" :size="15" />导出 Excel
        </button>
      </template>
    </BaseSheet>

    <ManualBookSheet
      :open="manualBookOpen"
      @close="manualBookOpen = false"
      @created="onManualBookCreated"
    />
  </div>
</template>

<style scoped>
.lib-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 44px;
  margin-bottom: 14px;
}

@media (min-width: 1024px) {
  .lib-search {
    max-width: 680px;
  }
}

.lib-head__left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.lib-brand {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 24px;
  font-weight: 750;
  letter-spacing: 0.3px;
  line-height: 1.2;
}

.lib-heading {
  display: none;
  align-items: baseline;
  gap: 10px;
  min-width: 0;
}

.lib-heading h1 {
  font-size: 24px;
  font-weight: 750;
  letter-spacing: -0.2px;
  line-height: 1.25;
}

.lib-heading__count {
  font-size: 12px;
  color: var(--color-muted);
  white-space: nowrap;
}

@media (min-width: 1024px) {
  .lib-brand {
    display: none;
  }

  .lib-heading {
    display: flex;
  }
}

.lib-head__right {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-shrink: 0;
}

.lib-manual-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 3px;
  height: 38px;
  padding: 0 9px;
  border: 1px solid var(--color-line, #e2e7e2);
  border-radius: 10px;
  background: var(--color-paper, #fff);
  color: var(--color-green, #09734f);
  font-size: 12.5px;
  font-weight: 650;
  white-space: nowrap;
  transition: background 0.16s ease, border-color 0.16s ease;
}

.lib-manual-btn:hover {
  background: var(--color-mist);
  border-color: var(--color-green, #09734f);
}

@media (max-width: 359px) {
  .lib-manual-btn span {
    display: none;
  }
}

.view-toggle {
  display: flex;
  gap: 2px;
  padding: 3px;
  border-radius: 10px;
  background: var(--color-mist);
  flex-shrink: 0;
}

.view-toggle button {
  width: 34px;
  height: 32px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 7px;
  color: #7a847e;
  transition: background 0.16s ease, color 0.16s ease, box-shadow 0.16s ease;
}

.view-toggle button:hover {
  color: var(--color-ink);
}

.view-toggle button.is-active {
  background: #fff;
  color: var(--color-green);
  box-shadow: 0 1px 4px rgba(20, 41, 28, 0.1);
}

/* P0 轻提示 */
.p0-banner {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 6px 6px 6px 12px;
  margin-bottom: 12px;
  border-radius: 12px;
  background: #f2f8f5;
  border: 1px solid #dcefe6;
}

.p0-banner__main {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 34px;
}

.p0-banner__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--color-green);
  flex-shrink: 0;
  animation: pulse-dot 1.8s ease-in-out infinite;
}

.p0-banner__text {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  flex: 1;
  overflow: hidden;
}

.p0-banner__text strong {
  font-size: 12.5px;
  font-weight: 650;
  color: #1f5545;
  white-space: nowrap;
}

.p0-banner__sub {
  font-size: 11.5px;
  color: #4c7568;
  white-space: nowrap;
  font-family: var(--font-mono);
}

.p0-banner__progress {
  width: 44px;
  height: 4px;
  border-radius: 2px;
  background: #d9ebe3;
  overflow: hidden;
  flex-shrink: 0;
}

.p0-banner__progress i {
  display: block;
  height: 100%;
  border-radius: 2px;
  background: var(--color-green);
  transition: width 0.3s ease;
}

.p0-banner__go {
  display: inline-flex;
  align-items: center;
  gap: 1px;
  font-size: 12px;
  font-weight: 600;
  color: var(--color-green);
  white-space: nowrap;
  flex-shrink: 0;
}

.p0-banner__close {
  width: 30px;
  height: 30px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  color: #7a928a;
  flex-shrink: 0;
  transition: background 0.16s ease, color 0.16s ease;
}

.p0-banner__close:hover {
  background: #e3f1eb;
  color: var(--color-ink);
}

/* 搜索 */
.lib-search {
  display: flex;
  align-items: center;
  gap: 9px;
  height: 44px;
  padding: 0 10px 0 12px;
  margin-bottom: 4px;
  border-radius: 12px;
  background: var(--color-mist);
  border: 1px solid transparent;
  transition: border-color 0.16s ease, background 0.16s ease, box-shadow 0.16s ease;
}

.lib-search:focus-within {
  background: #fff;
  border-color: var(--color-green);
  box-shadow: 0 0 0 3px rgba(9, 115, 79, 0.1);
}

.lib-search__icon {
  color: #7c8681;
  flex-shrink: 0;
}

.lib-search:focus-within .lib-search__icon {
  color: var(--color-green);
}

.lib-search__input {
  flex: 1;
  min-width: 0;
  height: 100%;
  font-size: 14px;
  color: var(--color-ink);
}

.lib-search__input::placeholder {
  color: #8d9792;
}

.lib-search__clear {
  width: 28px;
  height: 28px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  color: #7c8681;
  background: #e9edeb;
  flex-shrink: 0;
  transition: background 0.16s ease, color 0.16s ease;
}

.lib-search__clear:hover {
  color: var(--color-ink);
  background: #e0e5e3;
}

/* 快捷筛选 */
.lib-tabs {
  display: flex;
  align-items: center;
  gap: 8px;
  border-bottom: 1px solid var(--color-line);
  margin-bottom: 14px;
}

.lib-tabs__list {
  flex: 1;
  min-width: 0;
  height: 50px;
  border-bottom: 0;
  gap: 22px;
  overflow-x: auto;
  overflow-y: hidden;
  scrollbar-width: none;
  -webkit-overflow-scrolling: touch;
}

.lib-tabs__list::-webkit-scrollbar {
  display: none;
}

.lib-export-btn {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 9px;
  color: var(--color-muted);
  transition: background 0.16s ease, color 0.16s ease;
}

.lib-export-btn:hover {
  background: var(--color-mist);
  color: var(--color-ink);
}

.lib-filter-btn {
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  height: 34px;
  padding: 0 10px;
  border-radius: 9px;
  color: var(--color-muted);
  font-size: 13px;
  transition: background 0.16s ease, color 0.16s ease;
}

.lib-filter-btn:hover {
  background: var(--color-mist);
  color: var(--color-ink);
}

.lib-filter-btn.is-active {
  color: var(--color-green);
  background: var(--color-green-soft);
  font-weight: 600;
}

.lib-filter-btn__count {
  min-width: 16px;
  height: 16px;
  padding: 0 4px;
  border-radius: 8px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--color-green);
  color: #fff;
  font-size: 10px;
  font-family: var(--font-mono);
}

/* 已应用筛选 chips */
.lib-chips {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin-bottom: 12px;
}

.filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 28px;
  padding: 0 8px 0 10px;
  border-radius: 8px;
  background: var(--color-green-soft);
  color: var(--color-green);
  font-size: 12px;
  font-weight: 550;
  transition: background 0.16s ease;
}

.filter-chip:hover {
  background: #dcefe6;
}

.lib-chips__clear {
  font-size: 12px;
  color: var(--color-muted);
  padding: 5px 6px;
  border-radius: 6px;
  transition: background 0.16s ease, color 0.16s ease;
}

.lib-chips__clear:hover {
  color: var(--color-ink);
  background: var(--color-mist);
}

.lib-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 14px;
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.5;
}

.lib-meta b {
  color: var(--color-ink);
  font-weight: 650;
  font-family: var(--font-mono);
  font-size: 12.5px;
}

.lib-meta__hint {
  color: #98a19c;
  flex-shrink: 0;
}

/* 封面网格 */
.books-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  column-gap: 14px;
  row-gap: 24px;
}

.book-card {
  display: flex;
  flex-direction: column;
  min-width: 0;
  border-radius: 4px;
}

.book-card__cover {
  position: relative;
}

.book-card__cover .book-cover {
  transition: transform 0.18s ease, box-shadow 0.18s ease;
}

@media (hover: hover) {
  .book-card:hover .book-cover {
    transform: translateY(-2px);
    box-shadow: 2px 7px 12px rgba(20, 32, 27, 0.18);
  }

  .book-card:hover .book-card__title {
    color: var(--color-green);
  }
}

.book-card__star {
  position: absolute;
  top: 6px;
  right: 6px;
  z-index: 3;
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: rgba(255, 255, 255, 0.94);
  color: var(--color-green);
  box-shadow: 0 2px 6px rgba(8, 26, 19, 0.16);
}

.book-card__title {
  margin-top: 9px;
  min-height: 2.84em;
  font-size: 13.5px;
  font-weight: 650;
  line-height: 1.42;
  letter-spacing: 0.05px;
  color: var(--color-ink);
  text-wrap: balance;
  transition: color 0.16s ease;
}

.book-card__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 2px 6px;
  margin-top: 4px;
  min-height: 17px;
  font-size: 11.5px;
  line-height: 1.45;
}

.book-card__loc {
  color: var(--color-green);
  font-weight: 700;
  font-size: 12px;
  letter-spacing: 0.35px;
}

.book-card__status {
  color: #8a938e;
  font-weight: 550;
  font-size: 12px;
}

.book-card__sub {
  color: var(--color-muted);
}

.book-card__info {
  color: var(--color-warn);
  font-weight: 550;
}

.book-card__info.is-querying {
  color: var(--color-muted);
}

.book-card__info.is-not_found {
  color: #8a938e;
}

.book-card__volume-tag {
  height: auto;
  max-width: 100%;
  padding: 1px 5px;
  border-radius: 5px;
  font-size: 10px;
  line-height: 1.5;
  font-weight: 550;
  background: #f4f7fa;
  color: #47617a;
  border-color: #dfe7ee;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.book-card__info-tag {
  height: auto;
  padding: 1px 5px;
  border-radius: 5px;
  font-size: 10px;
  line-height: 1.5;
  font-weight: 550;
  background: #fff8ec;
}

.book-card__info-tag.tag--outline {
  background: #f5f6f6;
}

.book-card__soldmeta {
  flex-basis: 100%;
  color: #7d8782;
  font-size: 10.5px;
  line-height: 1.4;
  font-family: var(--font-mono);
  letter-spacing: -0.1px;
}

.book-card__ebook {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  color: var(--color-muted);
}

/* 列表 */
.book-list {
  display: flex;
  flex-direction: column;
}

.book-row {
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 72px;
  padding: 10px 8px;
  margin: 0 -8px;
  border-bottom: 1px solid var(--color-line);
  border-radius: 8px;
  transition: background 0.16s ease;
}

.book-row:last-child {
  border-bottom: 0;
}

.book-row:hover {
  background: #fafbfa;
}

.book-row__main {
  flex: 1;
  min-width: 0;
}

.book-row__title {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 14.5px;
  font-weight: 650;
  line-height: 1.4;
  letter-spacing: 0.05px;
}

.book-row__title > span {
  min-width: 0;
}

.book-row__star {
  color: var(--color-green);
  flex-shrink: 0;
}

.book-row__sub {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 3px;
  margin-top: 4px;
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.45;
}

.book-row__sep {
  color: #c2c9c5;
}

.book-row__volume {
  color: #47617a;
}

.book-row__info {
  color: var(--color-warn);
}

.book-row__info.is-querying {
  color: var(--color-muted);
}

.book-row__info.is-not_found {
  color: #8a938e;
}

.book-row__side {
  flex-shrink: 0;
  min-width: 46px;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 2px;
  text-align: right;
}

.book-row__loc {
  color: var(--color-green);
  font-size: 16px;
  font-weight: 700;
  letter-spacing: 0.5px;
  line-height: 1.25;
}

.book-row__side-sub {
  font-size: 11px;
  color: var(--color-muted);
}

.book-row__side-sub--sold {
  font-size: 10.5px;
  color: #7d8782;
  font-family: var(--font-mono);
  white-space: nowrap;
}

/* 导出弹层 */
.export-sheet {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.export-sheet__summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 12px;
  border-radius: 12px;
  background: var(--color-mist);
}

.export-sheet__label {
  font-size: 12.5px;
  color: var(--color-muted);
}

.export-sheet__count {
  font-size: 16px;
  font-weight: 700;
  color: var(--color-green);
  font-family: var(--font-mono);
}

.export-sheet__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.book-row__status {
  color: #8a938e;
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
}

/* 骨架 */
.book-skeleton__cover {
  aspect-ratio: 0.718;
  border-radius: 3px 5px 5px 3px;
}

.book-skeleton__line {
  height: 12px;
  width: 86%;
  margin-top: 10px;
}

.book-skeleton__line--short {
  width: 52%;
  height: 10px;
  margin-top: 7px;
}

.row-skeleton {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 0;
  border-bottom: 1px solid var(--color-line);
}

.row-skeleton__cover {
  width: 38px;
  height: 53px;
  border-radius: 3px;
  flex-shrink: 0;
}

.row-skeleton__lines {
  flex: 1;
}

/* 空 / 更多 */
.lib-empty {
  padding-top: 54px;
}

.lib-more {
  display: flex;
  justify-content: center;
  margin-top: 26px;
}

.lib-end {
  margin-top: 24px;
  text-align: center;
  font-size: 11.5px;
  color: #a0a9a4;
  letter-spacing: 0.3px;
}

/* 筛选抽屉内部 */
.filter-section + .filter-section {
  margin-top: 18px;
  padding-top: 16px;
  border-top: 1px solid var(--color-line);
}

.filter-section__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
}

.filter-section__head h3 {
  font-size: 14px;
  font-weight: 650;
  line-height: 1.4;
}

.filter-clear-inline {
  font-size: 12px;
  color: var(--color-green);
  font-weight: 550;
  padding: 2px 4px;
}

.filter-hint {
  margin-top: 9px;
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.55;
}

.filter-empty {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 40px;
  font-size: 12.5px;
  color: var(--color-muted);
}

.choice-chip__count {
  font-family: var(--font-mono);
  font-size: 10.5px;
  opacity: 0.65;
  margin-left: 1px;
}

.filter-switches {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.filter-switch {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  min-height: 46px;
  padding: 0 12px;
  border-radius: 11px;
  background: var(--color-mist);
  transition: background 0.16s ease;
}

.filter-switch.is-active {
  background: var(--color-green-soft);
}

.filter-switch__text {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 13.5px;
  font-weight: 550;
  color: var(--color-ink);
}

.filter-switch.is-active .filter-switch__text {
  color: var(--color-green);
}

.switch {
  position: relative;
  width: 38px;
  height: 22px;
  border-radius: 11px;
  background: #d9dfdc;
  flex-shrink: 0;
  transition: background 0.16s ease;
}

.filter-switch.is-active .switch {
  background: var(--color-green);
}

.switch__thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 18px;
  height: 18px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 1px 3px rgba(8, 26, 19, 0.22);
  transition: transform 0.16s ease;
}

.filter-switch.is-active .switch__thumb {
  transform: translateX(16px);
}

@media (min-width: 640px) {
  .books-grid {
    grid-template-columns: repeat(4, minmax(0, 1fr));
    column-gap: 22px;
    row-gap: 28px;
  }

  .book-card__title {
    font-size: 14px;
    margin-top: 10px;
  }

  .book-card__meta {
    font-size: 12px;
  }
}

@media (min-width: 1024px) {
  .books-grid {
    column-gap: 26px;
    row-gap: 32px;
  }

  .lib-meta {
    margin-bottom: 16px;
  }
}

@media (min-width: 1440px) {
  .books-grid {
    grid-template-columns: repeat(5, minmax(0, 1fr));
  }
}
</style>
