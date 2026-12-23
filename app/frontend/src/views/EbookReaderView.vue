<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import ePub from 'epubjs'
import * as pdfjsLib from 'pdfjs-dist'
import type { PDFDocumentProxy, RenderTask } from 'pdfjs-dist'
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import BaseSheet from '../components/BaseSheet.vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import { fetchEbookFile, isEbookApiError } from '../api/ebooks'
import { showToast } from '../toast'
import {
  formatEbookKind,
  formatFileSize,
  normalizeFormat,
  type EbookFileKind,
  type EbookFilePayload,
} from '../types/ebooks'
import { readStorage, writeStorage } from '../utils'

/**
 * 在线阅读器（/ebooks/:ebookId/read）。
 * - 通过鉴权接口 GET /api/ebooks/{id}/file 取 ArrayBuffer（不依赖 iframe / 静态目录）；
 * - PDF 使用 pdfjs-dist（独立 worker，Canvas 渲染；翻页 / 页码跳转 / 缩放 / 适应页面 / 方向键）；
 * - EPUB 使用 epubjs（分页、目录、字号、浅色 / 护眼 / 夜间主题）；
 * - 加载 / 错误 / 返回详情齐备；移动端与桌面端均可用。
 */
type EpubBook = ReturnType<typeof ePub>
type EpubRendition = ReturnType<EpubBook['renderTo']>

const route = useRoute()

function queryText(key: string): string {
  const raw = route.query[key]
  return typeof raw === 'string' ? raw : ''
}

const ebookId = computed(() => {
  const raw = Array.isArray(route.params.ebookId) ? route.params.ebookId[0] : route.params.ebookId
  const id = Number(raw)
  return Number.isFinite(id) && id > 0 ? Math.floor(id) : 0
})

const editionId = computed(() => {
  const id = Number(queryText('edition'))
  return Number.isFinite(id) && id > 0 ? Math.floor(id) : 0
})

const queryTitle = computed(() => queryText('title').trim())
const queryName = computed(() => queryText('name').trim())
const queryFormat = computed(() => normalizeFormat(queryText('format')))

/* ------------------------------ 通用状态 ------------------------------ */

type ReaderFailureKind = 'auth' | 'notfound' | 'forbidden' | 'unsupported' | 'invalid' | 'parse' | 'load'

interface ReaderFailure {
  kind: ReaderFailureKind
  title: string
  desc: string
  detail?: string
}

const loading = ref(true)
const loadingText = ref('正在读取电子书文件…')
const failure = ref<ReaderFailure | null>(null)
const format = ref<EbookFileKind>(queryFormat.value)
const responseFileName = ref('')
const fileSize = ref(0)

const displayTitle = computed(
  () => queryTitle.value || queryName.value || responseFileName.value || `电子书 #${ebookId.value || ''}`,
)
const displayFileName = computed(() => queryName.value || responseFileName.value || '')
const formatLabel = computed(() => (format.value === 'unknown' ? '电子书' : formatEbookKind(format.value)))
const backTarget = computed(() => (editionId.value ? `/books/${editionId.value}` : '/ebooks'))
const backLabel = computed(() => (editionId.value ? '返回详情' : '返回清单'))

let loadSeq = 0
let currentAbort: AbortController | null = null

function extractDetail(error: unknown): string {
  if (error instanceof Error && error.message) {
    return error.message.length > 180 ? `${error.message.slice(0, 180)}…` : error.message
  }
  return ''
}

/** 给可能永不 settle 的第三方 Promise 加超时（EPUB.js 打开失败时 display 可能一直挂起）。 */
function withTimeout<T>(promise: Promise<T>, ms: number, message: string): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(() => reject(new Error(message)), ms)
    promise.then(
      (value) => {
        window.clearTimeout(timer)
        resolve(value)
      },
      (error) => {
        window.clearTimeout(timer)
        reject(error)
      },
    )
  })
}

function failureFromError(error: unknown): ReaderFailure {
  if (isEbookApiError(error)) {
    if (error.status === 401) {
      return {
        kind: 'auth',
        title: '登录已过期，请重新登录',
        desc: '登录状态已失效，请重新登录后再打开电子书。',
        detail: error.message,
      }
    }
    if (error.status === 404) {
      return {
        kind: 'notfound',
        title: '电子书文件不存在或已被删除',
        desc: '文件可能已被其他成员删除，或书目已更新。请返回清单刷新后再试。',
        detail: error.message,
      }
    }
    if (error.status === 403) {
      return {
        kind: 'forbidden',
        title: '没有权限阅读该电子书',
        desc: '当前账号无权读取该文件；如需协助请联系管理员。',
        detail: error.message,
      }
    }
    return {
      kind: 'load',
      title: '电子书加载失败',
      desc: '请检查网络连接后重试；如仍失败，请联系管理员。',
      detail: error.message,
    }
  }
  return {
    kind: 'parse',
    title: '电子书解析失败',
    desc:
      format.value === 'epub'
        ? 'EPUB 文件可能已损坏、受加密保护或格式不受支持。请确认文件可正常打开后重新上传。'
        : 'PDF 文件可能已损坏、受密码保护或格式不受支持。请确认文件可正常打开后重新上传。',
    detail: extractDetail(error),
  }
}

/* ------------------------------ 清理 ------------------------------ */

const pdfScrollRef = ref<HTMLDivElement | null>(null)
const epubHostRef = ref<HTMLDivElement | null>(null)

let pdfDoc: PDFDocumentProxy | null = null
let pdfLoadingTask: ReturnType<typeof pdfjsLib.getDocument> | null = null
let renderSeq = 0
let currentTask: RenderTask | null = null
let currentPromise: Promise<void> | null = null
let pdfResizeObserver: ResizeObserver | null = null
let pdfResizeTimer = 0

let epubBook: EpubBook | null = null
let epubRendition: EpubRendition | null = null

function teardownPdfObserver(): void {
  if (pdfResizeObserver) {
    pdfResizeObserver.disconnect()
    pdfResizeObserver = null
  }
  if (pdfResizeTimer) {
    window.clearTimeout(pdfResizeTimer)
    pdfResizeTimer = 0
  }
}

function cleanupReaders(): void {
  renderSeq += 1
  if (currentTask) {
    try {
      currentTask.cancel()
    } catch {
      /* 忽略取消失败 */
    }
    currentTask = null
  }
  currentPromise = null
  pdfRendering.value = false
  teardownPdfObserver()

  pdfDoc = null
  if (pdfLoadingTask) {
    // PDF.js 6.x：文档与 worker 的销毁统一通过 loadingTask.destroy()。
    const task = pdfLoadingTask
    pdfLoadingTask = null
    void task.destroy().catch(() => undefined)
  }
  pdfTotal.value = 0
  pdfPage.value = 1
  pdfZoom.value = 1

  if (epubRendition) {
    try {
      epubRendition.off('relocated', handleRelocated)
      epubRendition.off('rendered', handleEpubRendered)
    } catch {
      /* 忽略解绑失败 */
    }
    try {
      epubRendition.destroy()
    } catch {
      /* 忽略销毁失败 */
    }
    epubRendition = null
  }
  if (epubBook) {
    const book = epubBook
    epubBook = null
    try {
      book.destroy()
    } catch {
      /* 忽略销毁失败 */
    }
  }
  epubToc.value = []
  tocOpen.value = false
  currentHref.value = ''
  currentCfi = ''
  relocatedPercentage.value = null
  epubLocationsReady.value = false
  epubIndex.value = 0
  epubSpineCount.value = 0
  epubPage.value = 1
  epubPageTotal.value = 1
  epubAtStart.value = true
  epubAtEnd.value = false

  try {
    pdfScrollRef.value?.replaceChildren()
    epubHostRef.value?.replaceChildren()
  } catch {
    /* 忽略 DOM 清理失败 */
  }
}

/* ------------------------------ PDF ------------------------------ */

const pdfTotal = ref(0)
const pdfPage = ref(1)
const pdfZoom = ref(1)
const pdfRendering = ref(false)
const PDF_ZOOM_MIN = 0.5
const PDF_ZOOM_MAX = 3
const PDF_ZOOM_STEPS = [0.5, 0.67, 0.8, 1, 1.25, 1.5, 1.75, 2, 2.5, 3]
const pdfZoomPercent = computed(() => Math.round(pdfZoom.value * 100))

function isCancelledRender(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false
  const name = (error as { name?: unknown }).name
  return name === 'RenderingCancelledException' || name === 'AbortException'
}

async function renderPdfPage(
  pageNumber: number,
  options: { preserveCenter?: boolean } = {},
): Promise<void> {
  const doc = pdfDoc
  const scroll = pdfScrollRef.value
  if (!doc || !scroll) return
  const seq = ++renderSeq
  pdfRendering.value = true

  // 取消上一帧渲染并等待其结束，避免同一 Canvas / 任务竞争。
  if (currentTask) {
    try {
      currentTask.cancel()
    } catch {
      /* 忽略 */
    }
  }
  if (currentPromise) {
    try {
      await currentPromise
    } catch {
      /* 上一帧被取消 */
    }
  }
  if (seq !== renderSeq) return

  const previous = scroll.querySelector<HTMLCanvasElement>('canvas.pdf-canvas')
  let ratioX = 0.5
  let ratioY = 0.5
  if (options.preserveCenter && previous && previous.offsetWidth > 0 && previous.offsetHeight > 0) {
    ratioX = (scroll.scrollLeft + scroll.clientWidth / 2) / previous.offsetWidth
    ratioY = (scroll.scrollTop + scroll.clientHeight / 2) / previous.offsetHeight
  }

  try {
    const page = await doc.getPage(pageNumber)
    if (seq !== renderSeq) return

    const base = page.getViewport({ scale: 1 })
    const availW = Math.max(scroll.clientWidth - 20, 120)
    const availH = Math.max(scroll.clientHeight - 20, 120)
    // zoom=1 时整页适应阅读区；放大 / 缩小后允许滚动。
    const fitScale = Math.min(availW / base.width, availH / base.height)
    const cssScale = Math.max(fitScale * pdfZoom.value, 0.05)
    const dpr = Math.min(Math.max(window.devicePixelRatio || 1, 1), 2)
    const viewport = page.getViewport({ scale: cssScale * dpr })

    const canvas = document.createElement('canvas')
    canvas.className = 'pdf-canvas'
    canvas.width = Math.max(1, Math.floor(viewport.width))
    canvas.height = Math.max(1, Math.floor(viewport.height))
    canvas.style.width = `${Math.max(1, Math.floor(viewport.width / dpr))}px`
    canvas.style.height = `${Math.max(1, Math.floor(viewport.height / dpr))}px`
    canvas.setAttribute('role', 'img')
    canvas.setAttribute('aria-label', `PDF 第 ${pageNumber} 页 / 共 ${pdfTotal.value} 页`)

    const task = page.render({ canvas, viewport })
    currentTask = task
    const promise = task.promise.then(() => undefined)
    currentPromise = promise
    try {
      await promise
    } finally {
      if (currentTask === task) {
        currentTask = null
        currentPromise = null
      }
    }
    if (seq !== renderSeq) return

    scroll.replaceChildren(canvas)
    pdfPage.value = pageNumber
    if (options.preserveCenter) {
      scroll.scrollLeft = Math.max(0, ratioX * canvas.offsetWidth - scroll.clientWidth / 2)
      scroll.scrollTop = Math.max(0, ratioY * canvas.offsetHeight - scroll.clientHeight / 2)
    } else {
      scroll.scrollLeft = 0
      scroll.scrollTop = 0
    }
  } catch (error) {
    if (isCancelledRender(error) || seq !== renderSeq) return
    failure.value = {
      kind: 'parse',
      title: '页面渲染失败',
      desc: 'PDF 页面渲染失败，文件可能已损坏或不受支持。可尝试重新加载，或返回清单删除后重新上传。',
      detail: extractDetail(error),
    }
  } finally {
    if (seq === renderSeq) pdfRendering.value = false
  }
}

function setupPdfObserver(): void {
  teardownPdfObserver()
  if (typeof ResizeObserver === 'undefined' || !pdfScrollRef.value) return
  pdfResizeObserver = new ResizeObserver(() => {
    if (pdfResizeTimer) window.clearTimeout(pdfResizeTimer)
    pdfResizeTimer = window.setTimeout(() => {
      pdfResizeTimer = 0
      if (format.value !== 'pdf' || !pdfDoc || loading.value || failure.value) return
      void renderPdfPage(pdfPage.value, { preserveCenter: false })
    }, 140)
  })
  pdfResizeObserver.observe(pdfScrollRef.value)
}

async function initPdf(payload: EbookFilePayload, seq: number): Promise<void> {
  pdfjsLib.GlobalWorkerOptions.workerSrc = pdfWorkerUrl
  const loadingTask = pdfjsLib.getDocument({ data: new Uint8Array(payload.arrayBuffer) })
  pdfLoadingTask = loadingTask
  let doc: PDFDocumentProxy
  try {
    doc = await loadingTask.promise
  } catch (error) {
    if (pdfLoadingTask === loadingTask) pdfLoadingTask = null
    void loadingTask.destroy().catch(() => undefined)
    throw error
  }
  if (seq !== loadSeq) {
    if (pdfLoadingTask === loadingTask) pdfLoadingTask = null
    void loadingTask.destroy().catch(() => undefined)
    return
  }
  pdfDoc = doc
  pdfTotal.value = doc.numPages
  pdfPage.value = 1
  pdfZoom.value = 1
  await nextTick()
  if (seq !== loadSeq || !pdfScrollRef.value) return
  await renderPdfPage(1)
  if (seq !== loadSeq) return
  if (!failure.value) setupPdfObserver()
}

function goPdfPage(next: number): void {
  if (!pdfDoc) return
  const total = pdfTotal.value || 1
  const target = Math.min(Math.max(1, Math.floor(next)), total)
  if (target === pdfPage.value && !pdfRendering.value) return
  pdfPage.value = target
  void renderPdfPage(target)
}

function prevPdfPage(): void {
  if (pdfPage.value > 1) goPdfPage(pdfPage.value - 1)
}

function nextPdfPage(): void {
  if (pdfPage.value < pdfTotal.value) goPdfPage(pdfPage.value + 1)
}

function onPageInput(event: Event): void {
  const input = event.target as HTMLInputElement
  const value = Number(input.value)
  if (!Number.isFinite(value) || value < 1 || value > (pdfTotal.value || 1)) {
    input.value = String(pdfPage.value)
    return
  }
  const target = Math.floor(value)
  if (target !== pdfPage.value) goPdfPage(target)
  else input.value = String(pdfPage.value)
}

function setPdfZoom(next: number): void {
  const clamped = Math.min(PDF_ZOOM_MAX, Math.max(PDF_ZOOM_MIN, next))
  if (Math.abs(clamped - pdfZoom.value) < 0.001) return
  pdfZoom.value = Math.round(clamped * 100) / 100
  if (pdfDoc && !loading.value && !failure.value) {
    void renderPdfPage(pdfPage.value, { preserveCenter: true })
  }
}

function zoomInPdf(): void {
  const next = PDF_ZOOM_STEPS.find((step) => step > pdfZoom.value + 0.001) ?? PDF_ZOOM_MAX
  setPdfZoom(next)
}

function zoomOutPdf(): void {
  const next = [...PDF_ZOOM_STEPS].reverse().find((step) => step < pdfZoom.value - 0.001) ?? PDF_ZOOM_MIN
  setPdfZoom(next)
}

function resetPdfZoom(): void {
  setPdfZoom(1)
}

/* ------------------------------ EPUB ------------------------------ */

type EpubThemeName = 'light' | 'sepia' | 'dark'
interface EpubTheme {
  label: string
  bg: string
  fg: string
}

const EPUB_THEMES: Record<EpubThemeName, EpubTheme> = {
  light: { label: '浅色', bg: '#ffffff', fg: '#1f2622' },
  sepia: { label: '护眼', bg: '#f6efe0', fg: '#3b3223' },
  dark: { label: '夜间', bg: '#1c211f', fg: '#d9dedb' },
}
const EPUB_THEME_ORDER: EpubThemeName[] = ['light', 'sepia', 'dark']
const EPUB_FONT_MIN = 80
const EPUB_FONT_MAX = 160
const EPUB_FONT_STEP = 10
const EPUB_THEME_STORAGE_KEY = 'yjs:ebook-theme'
const EPUB_FONT_STORAGE_KEY = 'yjs:ebook-font'

function initialEpubTheme(): EpubThemeName {
  const stored = readStorage(EPUB_THEME_STORAGE_KEY)
  return stored === 'sepia' || stored === 'dark' || stored === 'light' ? stored : 'light'
}

function initialEpubFont(): number {
  const stored = Number(readStorage(EPUB_FONT_STORAGE_KEY))
  if (Number.isFinite(stored) && stored >= EPUB_FONT_MIN && stored <= EPUB_FONT_MAX) {
    return Math.round(stored / EPUB_FONT_STEP) * EPUB_FONT_STEP
  }
  return 100
}

const epubTheme = ref<EpubThemeName>(initialEpubTheme())
const epubFontSize = ref<number>(initialEpubFont())
const epubThemeLabel = computed(() => EPUB_THEMES[epubTheme.value].label)

interface TocEntry {
  href: string
  label: string
  level: number
}

interface RawNavItem {
  href?: string
  label?: string
  subitems?: RawNavItem[]
}

const epubToc = ref<TocEntry[]>([])
const tocOpen = ref(false)
const currentHref = ref('')
let currentCfi = ''
const relocatedPercentage = ref<number | null>(null)
const epubLocationsReady = ref(false)
const epubIndex = ref(0)
const epubSpineCount = ref(0)
const epubPage = ref(1)
const epubPageTotal = ref(1)
const epubAtStart = ref(true)
const epubAtEnd = ref(false)

const epubStageBg = computed(() => EPUB_THEMES[epubTheme.value].bg)

const epubChapter = computed(() => {
  const href = currentHref.value.split('#')[0]
  if (!href) return ''
  const found = epubToc.value.find((entry) => entry.href.split('#')[0] === href)
  return found?.label ?? ''
})

const epubProgress = computed(() => {
  if (epubAtEnd.value) return 100
  if (epubLocationsReady.value && relocatedPercentage.value !== null) {
    const percent = Math.round(relocatedPercentage.value * 100)
    return Math.min(100, Math.max(0, Number.isFinite(percent) ? percent : 0))
  }
  const spineTotal = epubSpineCount.value
  if (!spineTotal) return 0
  const within = epubPageTotal.value > 0 ? (epubPage.value - 1) / epubPageTotal.value : 0
  const fraction = (epubIndex.value + Math.min(Math.max(within, 0), 1)) / spineTotal
  return Math.min(100, Math.max(0, Math.round(fraction * 100)))
})

function applyEpubAppearance(): void {
  const rendition = epubRendition
  if (!rendition) return
  const theme = EPUB_THEMES[epubTheme.value]
  try {
    // 用 override（内联样式 + 新章节自动套用）实现主题，避免 EPUB.js 多主题 CSS 注入顺序
    // 导致“夜间 → 浅色”切回时旧主题规则仍然压过新规则的问题。
    rendition.themes.override('background-color', theme.bg)
    rendition.themes.override('color', theme.fg)
    rendition.themes.fontSize(`${epubFontSize.value}%`)
  } catch {
    /* 主题 / 字号应用失败不阻塞阅读 */
  }
}

function handleEpubRendered(): void {
  applyEpubAppearance()
}

interface EpubLocationLike {
  start?: {
    href?: string
    cfi?: string
    index?: number
    percentage?: number
    displayed?: { page?: number; total?: number }
  }
  atStart?: boolean
  atEnd?: boolean
}

function handleRelocated(location: unknown): void {
  const loc = (location ?? {}) as EpubLocationLike
  const start = loc.start ?? {}
  if (typeof start.href === 'string') currentHref.value = start.href
  if (typeof start.cfi === 'string' && start.cfi) currentCfi = start.cfi
  if (typeof start.index === 'number' && Number.isFinite(start.index)) epubIndex.value = start.index
  if (start.displayed) {
    const page = Number(start.displayed.page)
    const total = Number(start.displayed.total)
    epubPage.value = Number.isFinite(page) && page > 0 ? page : 1
    epubPageTotal.value = Number.isFinite(total) && total > 0 ? total : 1
  }
  if (typeof start.percentage === 'number' && Number.isFinite(start.percentage)) {
    relocatedPercentage.value = start.percentage
  }
  epubAtStart.value = Boolean(loc.atStart)
  epubAtEnd.value = Boolean(loc.atEnd)
}

function flattenToc(items: RawNavItem[], level = 0, out: TocEntry[] = []): TocEntry[] {
  for (const item of items) {
    if (!item || typeof item !== 'object') continue
    const label = String(item.label ?? '').replace(/\s+/g, ' ').trim()
    const href = String(item.href ?? '').trim()
    if (label && href) out.push({ href, label, level })
    if (Array.isArray(item.subitems) && item.subitems.length && level < 6) {
      flattenToc(item.subitems, level + 1, out)
    }
  }
  return out
}

async function generateEpubLocations(book: EpubBook, seq: number): Promise<void> {
  try {
    await book.locations.generate(1600)
    if (seq !== loadSeq || epubBook !== book) return
    epubLocationsReady.value = true
    const cfi = currentCfi
    if (cfi) {
      const percent = book.locations.percentageFromCfi(cfi)
      if (typeof percent === 'number' && Number.isFinite(percent)) relocatedPercentage.value = percent
    }
  } catch {
    /* 全书进度生成失败时，退回按章节估算；不影响阅读 */
  }
}

async function initEpub(payload: EbookFilePayload, seq: number): Promise<void> {
  await nextTick()
  if (seq !== loadSeq) return
  const host = epubHostRef.value
  if (!host) throw new Error('阅读区域尚未就绪')

  const book = ePub(payload.arrayBuffer)
  epubBook = book
  const rendition = book.renderTo(host, {
    width: '100%',
    height: '100%',
    flow: 'paginated',
    spread: 'none',
    minSpreadWidth: 2000,
    allowScriptedContent: false,
  })
  epubRendition = rendition

  // 主题背景 / 文字色 / 字号统一走 override（注册在 content hooks 上，新章节自动套用）。
  applyEpubAppearance()
  rendition.on('relocated', handleRelocated)
  rendition.on('rendered', handleEpubRendered)

  // EPUB.js 在压缩包损坏 / 非 EPUB 时不会 reject book.opened / display，而是触发 openFailed；
  // 这里监听该事件并加超时，避免阅读器永远停在“正在加载”。
  const openFailed = new Promise<never>((_, reject) => {
    book.on('openFailed', (reason: unknown) => {
      reject(reason instanceof Error ? reason : new Error('EPUB 文件无法打开'))
    })
  })
  openFailed.catch(() => undefined)

  try {
    await withTimeout(Promise.race([openFailed, rendition.display()]), 30000, 'EPUB 打开超时')
  } catch (error) {
    if (seq !== loadSeq) return
    throw error instanceof Error ? error : new Error('EPUB 文件无法打开')
  }
  if (seq !== loadSeq) return

  // 记录当前 CFI 供全书进度使用；同时设置 spine 数量用于未生成 locations 时的估算。
  try {
    const spine = book.spine as unknown as { length?: number; spineItems?: unknown[] }
    epubSpineCount.value = Number(spine.length ?? spine.spineItems?.length ?? 0) || 0
  } catch {
    epubSpineCount.value = 0
  }
  try {
    const navigation = await withTimeout(book.loaded.navigation, 8000, '目录加载超时')
    const rawToc = (navigation.toc ?? []) as unknown as RawNavItem[]
    epubToc.value = flattenToc(rawToc)
  } catch {
    epubToc.value = []
  }
  if (seq !== loadSeq) return

  applyEpubAppearance()
  void generateEpubLocations(book, seq)
}

function epubPrevPage(): void {
  if (!epubRendition || epubAtStart.value) return
  void epubRendition.prev().catch(() => showToast('上一页加载失败，请重试', 'error'))
}

function epubNextPage(): void {
  if (!epubRendition || epubAtEnd.value) return
  void epubRendition.next().catch(() => showToast('下一页加载失败，请重试', 'error'))
}

function changeEpubFont(delta: number): void {
  const next = Math.min(EPUB_FONT_MAX, Math.max(EPUB_FONT_MIN, epubFontSize.value + delta))
  if (next === epubFontSize.value) return
  epubFontSize.value = next
  writeStorage(EPUB_FONT_STORAGE_KEY, String(next))
  applyEpubAppearance()
}

function cycleEpubTheme(): void {
  const index = EPUB_THEME_ORDER.indexOf(epubTheme.value)
  const next = EPUB_THEME_ORDER[(index + 1) % EPUB_THEME_ORDER.length]
  epubTheme.value = next
  writeStorage(EPUB_THEME_STORAGE_KEY, next)
  applyEpubAppearance()
}

function isCurrentToc(entry: TocEntry): boolean {
  const href = currentHref.value.split('#')[0]
  return Boolean(href) && entry.href.split('#')[0] === href
}

function goToToc(entry: TocEntry): void {
  tocOpen.value = false
  const rendition = epubRendition
  if (!rendition) return
  void rendition.display(entry.href).catch(() => showToast('章节跳转失败，请重试', 'error'))
}

/* ------------------------------ 加载 ------------------------------ */

async function loadBook(): Promise<void> {
  const seq = ++loadSeq
  currentAbort?.abort()
  currentAbort = null
  cleanupReaders()
  failure.value = null
  loading.value = true
  loadingText.value = '正在读取电子书文件…'
  format.value = queryFormat.value
  responseFileName.value = ''
  fileSize.value = 0

  if (!ebookId.value) {
    failure.value = {
      kind: 'invalid',
      title: '链接无效',
      desc: '电子书编号不正确，请返回电子书补全清单重新打开。',
    }
    loading.value = false
    return
  }

  const controller = new AbortController()
  currentAbort = controller
  try {
    const payload = await fetchEbookFile(ebookId.value, {
      signal: controller.signal,
      formatHint: queryFormat.value === 'unknown' ? null : queryFormat.value,
    })
    if (seq !== loadSeq) return
    responseFileName.value = payload.filename || ''
    fileSize.value = payload.sizeBytes || 0
    format.value = payload.format

    if (payload.format === 'unknown') {
      failure.value = {
        kind: 'unsupported',
        title: '暂不支持在线预览该格式',
        desc: '在线阅读目前仅支持 PDF 与 EPUB。可返回图书详情查看文件信息，或联系上传人确认文件格式。',
      }
      loading.value = false
      return
    }

    loadingText.value = payload.format === 'pdf' ? '正在解析 PDF 文件…' : '正在加载 EPUB 阅读器…'
    await nextTick()
    if (seq !== loadSeq) return

    if (payload.format === 'pdf') await initPdf(payload, seq)
    else await initEpub(payload, seq)
    if (seq !== loadSeq) return
    if (failure.value) {
      cleanupReaders()
      loading.value = false
      return
    }
    loading.value = false
  } catch (error) {
    if (seq !== loadSeq) return
    // 切换 / 卸载导致的取消：不显示错误。
    if (isEbookApiError(error) && error.code === 'ABORTED' && controller.signal.aborted) return
    cleanupReaders()
    failure.value = failureFromError(error)
    loading.value = false
  }
}

/* ------------------------------ 键盘 ------------------------------ */

function onKeydown(event: KeyboardEvent): void {
  if (loading.value || failure.value || tocOpen.value) return
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return
  const target = event.target as HTMLElement | null
  if (
    target &&
    (target.tagName === 'INPUT' ||
      target.tagName === 'TEXTAREA' ||
      target.tagName === 'SELECT' ||
      target.isContentEditable)
  ) {
    return
  }
  if (format.value === 'pdf') {
    if (event.key === 'ArrowLeft' || event.key === 'PageUp') {
      event.preventDefault()
      prevPdfPage()
    } else if (event.key === 'ArrowRight' || event.key === 'PageDown') {
      event.preventDefault()
      nextPdfPage()
    } else if (event.key === '+' || event.key === '=') {
      event.preventDefault()
      zoomInPdf()
    } else if (event.key === '-' || event.key === '_') {
      event.preventDefault()
      zoomOutPdf()
    }
  } else if (format.value === 'epub') {
    if (event.key === 'ArrowLeft' || event.key === 'PageUp') {
      event.preventDefault()
      epubPrevPage()
    } else if (event.key === 'ArrowRight' || event.key === 'PageDown') {
      event.preventDefault()
      epubNextPage()
    }
  }
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  void loadBook()
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  loadSeq += 1
  currentAbort?.abort()
  currentAbort = null
  cleanupReaders()
})
</script>

<template>
  <div class="page page--reader">
    <PageHeader :title="displayTitle" back :fallback="backTarget">
      <template #right>
        <button
          v-if="format === 'epub' && !loading && !failure"
          type="button"
          class="icon-btn"
          aria-label="目录"
          title="目录"
          @click="tocOpen = true"
        >
          <Icon name="list" :size="20" />
        </button>
        <RouterLink v-if="editionId" :to="`/books/${editionId}`" class="btn btn--ghost btn--sm reader-head-link">
          详情
        </RouterLink>
        <RouterLink v-else to="/ebooks" class="btn btn--ghost btn--sm reader-head-link">清单</RouterLink>
      </template>
    </PageHeader>

    <!-- 文件信息条 -->
    <div v-if="!failure" class="reader-meta">
      <span class="tag reader-meta__format" :class="format === 'epub' ? 'tag--outline' : 'tag--green'">
        {{ formatLabel }}
      </span>
      <span class="reader-meta__name clamp-1" :title="displayFileName">
        {{ displayFileName || '电子书文件' }}
      </span>
      <span v-if="fileSize > 0" class="reader-meta__size mono">{{ formatFileSize(fileSize) }}</span>
      <span v-if="format === 'epub' && epubChapter && !loading" class="reader-meta__chapter clamp-1">
        · {{ epubChapter }}
      </span>
    </div>

    <!-- 错误态 -->
    <div v-if="failure" class="reader-error" role="alert">
      <span class="reader-error__icon" :class="{ 'is-auth': failure.kind === 'auth' }">
        <Icon :name="failure.kind === 'auth' ? 'lock' : 'alert'" :size="26" />
      </span>
      <h2 class="reader-error__title">{{ failure.title }}</h2>
      <p class="reader-error__desc">{{ failure.desc }}</p>
      <p v-if="failure.detail" class="reader-error__detail">{{ failure.detail }}</p>
      <div class="reader-error__actions">
        <RouterLink
          v-if="failure.kind === 'auth'"
          :to="{ path: '/login', query: { redirect: route.fullPath } }"
          class="btn btn--primary btn--sm"
        >
          <Icon name="lock" :size="15" />重新登录
        </RouterLink>
        <button
          v-else-if="failure.kind !== 'unsupported' && failure.kind !== 'invalid'"
          type="button"
          class="btn btn--primary btn--sm"
          @click="loadBook"
        >
          <Icon name="refresh" :size="15" />重新加载
        </button>
        <RouterLink v-if="editionId" :to="`/books/${editionId}`" class="btn btn--outline btn--sm">
          <Icon name="open" :size="15" />{{ backLabel }}
        </RouterLink>
        <RouterLink to="/ebooks" class="btn btn--outline btn--sm">
          <Icon name="list" :size="15" />返回电子书清单
        </RouterLink>
      </div>
      <p class="reader-error__hint">
        如文件已损坏，可返回图书详情或电子书补全清单删除后重新上传；电子书文件仅登录后可读。
      </p>
    </div>

    <!-- 阅读区：加载中 / 就绪均保留 DOM，供 PDF.js / EPUB.js 挂载 -->
    <template v-else>
      <div class="reader-stage" :class="{ 'is-epub': format === 'epub', 'is-pdf': format === 'pdf' }">
        <div v-show="format === 'pdf'" ref="pdfScrollRef" class="pdf-scroll" />

        <div
          v-show="format === 'epub'"
          ref="epubHostRef"
          class="epub-host"
          :style="{ backgroundColor: epubStageBg }"
        />

        <!-- 初始加载遮罩 -->
        <div v-if="loading" class="stage-overlay" role="status" aria-live="polite">
          <span class="spinner" aria-hidden="true" />
          <span class="stage-overlay__text">{{ loadingText }}</span>
        </div>
        <!-- PDF 翻页 / 缩放渲染提示（保留上一帧画面，轻量提示） -->
        <div v-else-if="format === 'pdf' && pdfRendering" class="stage-badge" role="status" aria-live="polite">
          <span class="spinner spinner--sm" aria-hidden="true" />
          <span>正在渲染…</span>
        </div>
      </div>

      <!-- EPUB 全书进度 -->
      <div
        v-if="format === 'epub' && !loading"
        class="reader-progress"
        role="progressbar"
        :aria-valuenow="epubProgress"
        aria-valuemin="0"
        aria-valuemax="100"
        aria-label="阅读进度"
      >
        <i :style="{ width: `${epubProgress}%` }" />
      </div>

      <!-- 工具栏 -->
      <div v-if="!loading" class="reader-bar">
        <div class="reader-bar__nav">
          <button
            v-if="format === 'pdf'"
            type="button"
            class="btn btn--outline btn--sm reader-nav-btn"
            :disabled="pdfPage <= 1 || pdfRendering"
            aria-label="上一页"
            @click="prevPdfPage"
          >
            <Icon name="back" :size="15" />上一页
          </button>
          <button
            v-else
            type="button"
            class="btn btn--outline btn--sm reader-nav-btn"
            :disabled="epubAtStart"
            aria-label="上一页"
            @click="epubPrevPage"
          >
            <Icon name="back" :size="15" />上一页
          </button>

          <div v-if="format === 'pdf'" class="reader-page">
            <input
              class="reader-page__input mono"
              type="number"
              inputmode="numeric"
              min="1"
              :max="pdfTotal"
              :value="pdfPage"
              :disabled="pdfRendering || pdfTotal <= 0"
              aria-label="跳转到页码"
              @change="onPageInput"
            />
            <span class="reader-page__total">/ {{ pdfTotal }} 页</span>
          </div>
          <div v-else class="reader-page">
            <span class="reader-page__current mono">{{ epubPage }}</span>
            <span class="reader-page__total">/ {{ epubPageTotal }} 页 · {{ epubProgress }}%</span>
          </div>

          <button
            v-if="format === 'pdf'"
            type="button"
            class="btn btn--outline btn--sm reader-nav-btn"
            :disabled="pdfPage >= pdfTotal || pdfRendering"
            aria-label="下一页"
            @click="nextPdfPage"
          >
            下一页<Icon name="go" :size="15" />
          </button>
          <button
            v-else
            type="button"
            class="btn btn--outline btn--sm reader-nav-btn"
            :disabled="epubAtEnd"
            aria-label="下一页"
            @click="epubNextPage"
          >
            下一页<Icon name="go" :size="15" />
          </button>
        </div>

        <!-- PDF：缩放 -->
        <div v-if="format === 'pdf'" class="reader-bar__opts" role="group" aria-label="缩放">
          <button
            type="button"
            class="reader-opt-btn"
            :disabled="pdfZoom <= PDF_ZOOM_MIN || loading"
            aria-label="缩小"
            title="缩小"
            @click="zoomOutPdf"
          >
            <Icon name="minus" :size="16" />
          </button>
          <button
            type="button"
            class="reader-opt-btn reader-opt-btn--text mono"
            title="恢复适应页面"
            aria-label="当前缩放比例，点击恢复适应页面"
            @click="resetPdfZoom"
          >
            {{ pdfZoomPercent }}%
          </button>
          <button
            type="button"
            class="reader-opt-btn"
            :disabled="pdfZoom >= PDF_ZOOM_MAX || loading"
            aria-label="放大"
            title="放大"
            @click="zoomInPdf"
          >
            <Icon name="plus" :size="16" />
          </button>
        </div>

        <!-- EPUB：目录 / 字号 / 主题 -->
        <div v-else class="reader-bar__opts" role="group" aria-label="阅读设置">
          <button type="button" class="reader-opt-btn reader-opt-btn--text" aria-label="打开目录" @click="tocOpen = true">
            <Icon name="list" :size="15" />目录
          </button>
          <span class="reader-opt-sep" aria-hidden="true" />
          <button
            type="button"
            class="reader-opt-btn reader-opt-btn--text"
            :disabled="epubFontSize <= EPUB_FONT_MIN"
            aria-label="缩小字号"
            title="缩小字号"
            @click="changeEpubFont(-EPUB_FONT_STEP)"
          >
            A−
          </button>
          <span class="reader-opt-value mono">{{ epubFontSize }}%</span>
          <button
            type="button"
            class="reader-opt-btn reader-opt-btn--text"
            :disabled="epubFontSize >= EPUB_FONT_MAX"
            aria-label="放大字号"
            title="放大字号"
            @click="changeEpubFont(EPUB_FONT_STEP)"
          >
            A+
          </button>
          <span class="reader-opt-sep" aria-hidden="true" />
          <button
            type="button"
            class="reader-opt-btn reader-opt-btn--text"
            aria-label="切换阅读主题"
            title="切换主题（浅色 / 护眼 / 夜间）"
            @click="cycleEpubTheme"
          >
            <Icon name="eye" :size="15" />{{ epubThemeLabel }}
          </button>
        </div>
      </div>

      <!-- 阅读提示 -->
      <p v-if="!loading && !failure" class="reader-footnote">
        <template v-if="format === 'pdf'">
          方向键 ← → 或 PageUp / PageDown 翻页；+ / − 缩放；缩放仅改变显示，不修改原文件。文件经登录鉴权读取，请勿外传。
        </template>
        <template v-else>
          左右方向键可翻页；字号、主题仅影响本机阅读显示（自动记住）。文件经登录鉴权读取，请勿外传。
        </template>
      </p>
    </template>

    <!-- EPUB 目录 -->
    <BaseSheet
      :open="tocOpen"
      title="目录"
      :subtitle="epubToc.length ? `共 ${epubToc.length} 个章节 · 点击跳转` : '本书未提供可用目录'"
      size="md"
      @close="tocOpen = false"
    >
      <div v-if="epubToc.length" class="reader-toc" role="list">
        <button
          v-for="(entry, index) in epubToc"
          :key="`${entry.href}-${index}`"
          type="button"
          role="listitem"
          class="reader-toc__item"
          :class="{ 'is-sub': entry.level > 0, 'is-current': isCurrentToc(entry) }"
          :style="entry.level > 0 ? { paddingLeft: `${12 + Math.min(entry.level, 4) * 14}px` } : undefined"
          @click="goToToc(entry)"
        >
          <span class="reader-toc__label">{{ entry.label }}</span>
          <Icon v-if="isCurrentToc(entry)" name="check" :size="15" class="reader-toc__check" />
        </button>
      </div>
      <div v-else class="reader-toc-empty">
        <span class="empty__icon"><Icon name="list" :size="22" /></span>
        <p class="empty__title">本书未提供目录</p>
        <p class="empty__desc">可继续使用上一页 / 下一页阅读；部分 EPUB 未内嵌导航目录。</p>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" @click="tocOpen = false">关闭</button>
      </template>
    </BaseSheet>
  </div>
</template>

<style scoped>
.page--reader {
  max-width: 1040px;
  padding-bottom: 20px;
}

.reader-head-link {
  min-height: 36px;
  padding: 0 8px;
  font-size: 13px;
  flex-shrink: 0;
}

/* 文件信息条 */
.reader-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 28px;
  margin: -2px 0 8px;
  padding: 0 2px;
  font-size: 12px;
  color: var(--color-muted);
}

.reader-meta__format {
  flex-shrink: 0;
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.3px;
}

.reader-meta__name {
  min-width: 0;
  flex: 0 1 auto;
  font-weight: 550;
  color: #4a554f;
}

.reader-meta__size {
  flex-shrink: 0;
  font-size: 11px;
  color: #98a19c;
}

.reader-meta__chapter {
  min-width: 0;
  color: var(--color-green);
  font-weight: 550;
}

/* 阅读舞台 */
.reader-stage {
  position: relative;
  height: clamp(360px, 69vh, 860px);
  height: clamp(360px, 69dvh, 860px);
  border-radius: 14px;
  border: 1px solid var(--color-line);
  background: #e9edeb;
  overflow: hidden;
}

.reader-stage.is-epub {
  background: #fff;
}

.pdf-scroll {
  position: absolute;
  inset: 0;
  z-index: 1;
  display: flex;
  overflow: auto;
  padding: 10px;
  overscroll-behavior: contain;
  -webkit-overflow-scrolling: touch;
  scrollbar-width: thin;
}

.pdf-scroll :deep(.pdf-canvas) {
  display: block;
  flex-shrink: 0;
  margin: auto;
  background: #fff;
  border-radius: 2px;
  box-shadow: 0 2px 14px rgba(16, 36, 27, 0.16);
}

.epub-host {
  position: absolute;
  inset: 0;
  z-index: 1;
  overflow: hidden;
  transition: background-color 0.2s ease;
}

.epub-host :deep(.epub-container) {
  max-width: 760px;
  margin: 0 auto;
}

.stage-overlay {
  position: absolute;
  inset: 0;
  z-index: 3;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 20px;
  background: rgba(244, 246, 245, 0.94);
  color: #4a554f;
  text-align: center;
  font-size: 13px;
  line-height: 1.6;
}

.stage-overlay__text {
  max-width: 280px;
}

.stage-badge {
  position: absolute;
  top: 10px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 4;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  background: rgba(25, 41, 35, 0.82);
  color: #fff;
  font-size: 11.5px;
  line-height: 1.5;
  pointer-events: none;
  backdrop-filter: blur(6px);
}

/* 进度条 */
.reader-progress {
  height: 4px;
  margin-top: 8px;
  border-radius: 3px;
  background: #e9ecea;
  overflow: hidden;
}

.reader-progress > i {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: var(--color-green);
  transition: width 0.24s ease;
}

/* 工具栏 */
.reader-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
  margin-top: 10px;
}

.reader-bar__nav {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.reader-bar__opts {
  display: flex;
  align-items: center;
  gap: 3px;
  margin-left: auto;
}

.reader-nav-btn {
  min-height: 40px;
  padding: 0 10px;
  font-size: 13px;
  gap: 2px;
  flex-shrink: 0;
}

.reader-page {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-width: 92px;
  padding: 0 4px;
  font-size: 12px;
  color: var(--color-muted);
  white-space: nowrap;
}

.reader-page__input {
  width: 46px;
  height: 32px;
  padding: 0 4px;
  border: 1px solid var(--color-outline);
  border-radius: 8px;
  background: #fff;
  text-align: center;
  font-size: 13px;
  font-weight: 600;
  color: var(--color-ink);
  -moz-appearance: textfield;
  appearance: textfield;
}

.reader-page__input::-webkit-outer-spin-button,
.reader-page__input::-webkit-inner-spin-button {
  -webkit-appearance: none;
  margin: 0;
}

.reader-page__input:focus {
  outline: none;
  border-color: var(--color-green);
  box-shadow: 0 0 0 3px rgba(9, 115, 79, 0.12);
}

.reader-page__current {
  font-size: 14px;
  font-weight: 650;
  color: var(--color-ink);
}

.reader-page__total {
  font-size: 12px;
  color: var(--color-muted);
}

.reader-opt-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  min-width: 36px;
  height: 36px;
  padding: 0 8px;
  border-radius: 9px;
  color: #3c4641;
  font-size: 12.5px;
  font-weight: 550;
  line-height: 1;
  transition: background 0.16s ease, color 0.16s ease, opacity 0.16s ease;
}

.reader-opt-btn:hover:not(:disabled) {
  background: var(--color-mist);
  color: var(--color-ink);
}

.reader-opt-btn:active:not(:disabled) {
  background: #e9eeec;
}

.reader-opt-btn:disabled {
  opacity: 0.38;
}

.reader-opt-btn--text {
  padding: 0 9px;
}

.reader-opt-value {
  min-width: 40px;
  text-align: center;
  font-size: 11.5px;
  color: var(--color-muted);
}

.reader-opt-sep {
  width: 1px;
  height: 16px;
  margin: 0 2px;
  background: var(--color-line);
}

.reader-footnote {
  margin-top: 12px;
  font-size: 11.5px;
  line-height: 1.65;
  color: #98a19c;
}

/* 错误态 */
.reader-error {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 7px;
  padding: 46px 18px 36px;
  border: 1px solid var(--color-line);
  border-radius: 16px;
  background: #fff;
}

.reader-error__icon {
  width: 58px;
  height: 58px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: var(--color-warn-soft);
  color: var(--color-warn);
  margin-bottom: 3px;
}

.reader-error__icon.is-auth {
  background: var(--color-green-soft);
  color: var(--color-green);
}

.reader-error__title {
  font-size: 17px;
  font-weight: 700;
  line-height: 1.4;
  color: var(--color-ink);
}

.reader-error__desc {
  max-width: 420px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--color-muted);
}

.reader-error__detail {
  max-width: 460px;
  padding: 7px 11px;
  border-radius: 9px;
  background: var(--color-mist);
  font-size: 11.5px;
  line-height: 1.6;
  color: #6b7570;
  word-break: break-word;
}

.reader-error__actions {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 10px;
}

.reader-error__hint {
  margin-top: 5px;
  font-size: 11.5px;
  line-height: 1.65;
  color: #98a19c;
  max-width: 420px;
}

/* 目录 */
.reader-toc {
  display: flex;
  flex-direction: column;
  border-top: 1px solid var(--color-line);
}

.reader-toc__item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  min-height: 46px;
  padding: 9px 10px;
  border-bottom: 1px solid var(--color-line);
  text-align: left;
  font-size: 13.5px;
  line-height: 1.5;
  color: var(--color-ink);
  transition: background 0.16s ease, color 0.16s ease;
}

.reader-toc__item:hover {
  background: var(--color-mist);
}

.reader-toc__item.is-sub {
  font-size: 13px;
  color: #4c5752;
}

.reader-toc__item.is-current {
  color: var(--color-green);
  font-weight: 650;
  background: var(--color-green-soft);
}

.reader-toc__label {
  flex: 1;
  min-width: 0;
  word-break: break-word;
}

.reader-toc__check {
  flex-shrink: 0;
  color: var(--color-green);
}

.reader-toc-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 6px;
  padding: 30px 16px;
  color: var(--color-muted);
}

.reader-toc-empty .empty__icon {
  margin-bottom: 2px;
}

@media (max-width: 640px) {
  .page--reader {
    padding-left: 12px;
    padding-right: 12px;
    padding-bottom: 16px;
  }

  .reader-stage {
    height: clamp(340px, 66vh, 700px);
    height: clamp(340px, 66dvh, 700px);
    border-radius: 12px;
  }

  .reader-bar {
    gap: 6px;
  }

  .reader-bar__nav {
    flex: 1 1 auto;
    justify-content: space-between;
    gap: 4px;
  }

  .reader-bar__opts {
    flex: 1 1 100%;
    margin-left: 0;
    justify-content: flex-end;
    padding-top: 2px;
  }

  .reader-nav-btn {
    min-height: 38px;
    padding: 0 9px;
  }

  .reader-page {
    min-width: 0;
    font-size: 11.5px;
  }

  .reader-page__input {
    width: 40px;
    height: 30px;
  }

  .reader-meta {
    flex-wrap: wrap;
    gap: 4px 6px;
  }

  .reader-footnote {
    margin-top: 9px;
  }
}

@media (min-width: 1024px) {
  .reader-stage {
    height: clamp(440px, 70vh, 900px);
    height: clamp(440px, 70dvh, 900px);
  }
}
</style>
