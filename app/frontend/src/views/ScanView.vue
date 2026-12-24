<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import BaseSheet from '../components/BaseSheet.vue'
import BookCover from '../components/BookCover.vue'
import Icon from '../components/Icon.vue'
import ManualBookSheet from '../components/ManualBookSheet.vue'
import PageHeader from '../components/PageHeader.vue'
import ScannerCamera from '../components/ScannerCamera.vue'
import StatusPill from '../components/StatusPill.vue'
import {
  ApiError,
  addCopy,
  createEditionVolume,
  createScanSession,
  finishScan,
  getEdition,
  getEditions,
  getJobs,
  getP0Batch,
  getP0Batches,
  getShelves,
  scanCheck,
  submitScanEntry,
  undoScan,
} from '../api'
import { auth } from '../auth'
import { EBOOK_STATUS_LABEL, SAMPLE_STATUS_LABEL, SAMPLE_TYPE_FALLBACK_LABEL } from '../constants'
import type { PillTone } from '../constants'
import { playScanFeedback, primeAudio } from '../feedback'
import { P0_ENABLED } from '../features'
import {
  addOfflineScan,
  offlineScansForUser,
  removeOfflineScan,
  type OfflineScanItem,
} from '../offlineScanQueue'
import { getLastLevel, setLastLevel } from '../prefs'
import { showToast, toastError } from '../toast'
import type {
  Author,
  Copy,
  CoverBook,
  CreateEditionVolumePayload,
  EditionDetail,
  FinishScanResponse,
  InfoStatus,
  JobStatus,
  P0BatchDetail,
  P0SampleListItem,
  P0SampleStatus,
  ScanCheckResult,
  ScanEntryResponse,
  ScanSession,
  Shelf,
} from '../types'
import { formatAuthors, formatMonth, getDeviceId, uuid } from '../utils'

const route = useRoute()
const router = useRouter()

type NormalTab = 'continuous' | 'quick' | 'add'
type ModeKey = 'continuous' | 'add' | 'p0'
type FlowSource = 'camera' | 'manual' | 'fallback'

interface ScanRecord {
  key: string
  clientUuid: string
  rawBarcode: string
  isbn13: string | null
  title: string
  authors: Author[]
  editionStatement: string | null
  coverUrl: string | null
  categoryL1: string | null
  editionId: number | null
  copyId: number | null
  p0SampleId: number | null
  jobId: number | null
  infoStatus: InfoStatus | null
  p0Status: P0SampleStatus | null
  jobStatus: JobStatus | null
  jobError: string | null
  result: 'created' | 'duplicate'
  duplicate: boolean
  copyAdded: boolean
  entryId: number | null
  scannedAt: string
  sampleType: string | null
  budgetPaused: boolean
  /** V1.1 离线队列：尚未同步到服务端的本地记录 */
  pendingSync?: boolean
  syncError?: string | null
  offlineTarget?: string | null
}

interface LevelOption {
  code: string
  shelfCode: string
  levelNo: number
  bookCount: number
}

interface ScanNotice {
  tone: 'danger' | 'warn' | 'info'
  message: string
}

interface RecordStatusView {
  label: string
  tone: PillTone
  spinner?: boolean
}

const NORMAL_TABS: { value: NormalTab; label: string }[] = [
  { value: 'continuous', label: '连续录入' },
  { value: 'quick', label: '快速查重' },
  { value: 'add', label: '新增图书' },
]
const TERMINAL_JOB_STATUS: JobStatus[] = ['succeeded', 'needs_review', 'failed', 'canceled']

// P0 验证已关闭时忽略 ?mode=p0，按普通连续录入处理（后端同时拒绝 P0 扫码）
const initialModeRaw = P0_ENABLED && typeof route.query.mode === 'string' ? route.query.mode : ''
const isP0 = ref(initialModeRaw === 'p0')
const activeNormalTab = ref<NormalTab>(
  initialModeRaw === 'quick' || initialModeRaw === 'add' ? initialModeRaw : 'continuous',
)
const targetLevel = ref<string>(
  typeof route.query.level === 'string' ? route.query.level.toUpperCase() : (getLastLevel() ?? ''),
)
const sampleType = ref<string>(typeof route.query.type === 'string' ? route.query.type : '')

const sessions = reactive<Record<ModeKey, ScanSession | null>>({
  continuous: null,
  add: null,
  p0: null,
})
const recordsByMode = reactive<Record<ModeKey, ScanRecord[]>>({
  continuous: [],
  add: [],
  p0: [],
})

const busy = ref(false)
const undoBusy = ref(false)
const scanNotice = ref<ScanNotice | null>(null)
const fallbackError = ref('')

/* ------------------------------ V1.1 离线扫码队列 ------------------------------ */
const online = ref(typeof navigator === 'undefined' ? true : navigator.onLine)
const offlineQueue = ref<OfflineScanItem[]>([])
const syncingOffline = ref(false)
const offlineSyncMessage = ref('')
let offlineSyncTimer: number | undefined

/* ------------------------------ 普通模式：书架 / 层位 / 会话 ------------------------------ */

const shelves = ref<Shelf[]>([])
const shelvesLoading = ref(false)
const shelvesError = ref('')
const shelvesLoaded = ref(false)
const sessionBusy = ref(false)
const sessionError = ref('')
const addSessionError = ref('')

const sortedShelves = computed(() =>
  [...shelves.value].sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0)),
)

const allLevels = computed<LevelOption[]>(() =>
  sortedShelves.value.flatMap((shelf) =>
    [...(shelf.levels ?? [])]
      .sort((a, b) => (a.level_no ?? 0) - (b.level_no ?? 0))
      .map((level) => ({
        code: level.code,
        shelfCode: shelf.code,
        levelNo: level.level_no,
        bookCount: level.book_count ?? 0,
      })),
  ),
)

const targetLevelInfo = computed<LevelOption | null>(
  () => allLevels.value.find((level) => level.code === targetLevel.value) ?? null,
)

/* ------------------------------ P0 模式 ------------------------------ */

const p0InitLoading = ref(false)
const p0InitError = ref('')
const p0Batch = ref<P0BatchDetail | null>(null)
const p0BatchId = ref<number | null>(null)
const p0SessionBusy = ref(false)
const p0SessionError = ref('')

const p0TypeOptions = computed(() => p0Batch.value?.types ?? [])
const selectedType = computed(() => p0TypeOptions.value.find((type) => type.key === sampleType.value) ?? null)
const p0TargetTotal = computed(() => p0TypeOptions.value.reduce((sum, type) => sum + type.target, 0) || 50)
const p0Verified = computed(() => p0Batch.value?.counts?.verified ?? 0)
const p0Scanned = computed(() => p0Batch.value?.counts?.total_scanned ?? 0)
const p0Pending = computed(() => p0Batch.value?.counts?.pending_lookup ?? 0)
const p0Percent = computed(() =>
  p0TargetTotal.value > 0 ? Math.min(100, Math.round((p0Verified.value / p0TargetTotal.value) * 100)) : 0,
)

/* ------------------------------ 当前模式 / 记录 / 相机门控 ------------------------------ */

const currentModeKey = computed<NormalTab | 'p0'>(() => (isP0.value ? 'p0' : activeNormalTab.value))
const currentSession = computed<ScanSession | null>(() => {
  const key = currentModeKey.value
  return key === 'quick' ? null : sessions[key]
})
const records = computed<ScanRecord[]>(() => {
  const key = currentModeKey.value
  return key === 'quick' ? [] : recordsByMode[key]
})

const manualOpen = ref(false)
const manualValue = ref('')
const manualError = ref('')
const manualInputRef = ref<HTMLInputElement | null>(null)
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

const duplicateOpen = ref(false)
const duplicateKind = ref<'normal' | 'p0'>('normal')
const duplicateEdition = ref<EditionDetail | null>(null)
const duplicateSample = ref<P0SampleListItem | null>(null)
const duplicateOtherVersions = ref<EditionDetail[]>([])
const duplicateMessage = ref('')
const duplicateRecordKey = ref<string | null>(null)
const duplicateRaw = ref('')
const duplicateError = ref('')
const duplicateCopyBusy = ref(false)
/* 分册独立书目（方案 B）：normal 重复面板内「新增分册（独立书目）」表单 */
const duplicateVolumeLabel = ref('')
const duplicateVolumeIndex = ref('')
const duplicateVolumeTotal = ref('')
const duplicateVolumeBusy = ref(false)
const duplicateVolumeError = ref('')
/* 同 ISBN 多分册（task-12）：重复面板打开时拉取同 ISBN 全部书目，供选择目标分册 */
const sameIsbnEditions = ref<EditionDetail[]>([])
const sameIsbnLoading = ref(false)
const sameIsbnError = ref('')
let sameIsbnSeq = 0

const addConfirmOpen = ref(false)
const addConfirmRaw = ref('')
const addConfirmResult = ref<ScanCheckResult | null>(null)
const addConfirmError = ref('')
const addConfirmBusy = ref(false)

const finishOpen = ref(false)
const finishMode = ref<ModeKey>('continuous')
const finishResult = ref<FinishScanResponse | null>(null)
const finishRecordsCount = ref(0)
const finishNextLevel = ref('')
const finishBusy = ref(false)
const finishError = ref('')

const levelPickerOpen = ref(false)
const levelSwitchOpen = ref(false)
const pendingLevel = ref('')
const levelSwitchBusy = ref(false)
const levelSwitchError = ref('')

const quickResult = ref<ScanCheckResult | null>(null)
const quickRaw = ref('')

const anySheetOpen = computed(
  () =>
    manualOpen.value ||
    duplicateOpen.value ||
    addConfirmOpen.value ||
    finishOpen.value ||
    levelPickerOpen.value ||
    levelSwitchOpen.value,
)

const readyForScan = computed(() => {
  if (isP0.value) {
    return Boolean(
      p0Batch.value &&
        sampleType.value &&
        sessions.p0 &&
        !sessions.p0.finished_at &&
        !p0InitError.value &&
        !p0SessionError.value,
    )
  }
  if (activeNormalTab.value === 'quick') return true
  if (!targetLevel.value) return false
  if (activeNormalTab.value === 'continuous') {
    // 离线时允许直接扫码入队（无需先建立服务端会话；同步时再按目标层位补建会话）
    if (!online.value) return true
    return Boolean(sessions.continuous && !sessions.continuous.finished_at)
  }
  return true
})

const canEmit = computed(() => !busy.value && !anySheetOpen.value && readyForScan.value)

const pausedHint = computed(() => {
  if (anySheetOpen.value || busy.value) return ''
  if (isP0.value) {
    if (p0InitError.value) return 'P0 批次加载失败，请重试'
    if (p0InitLoading.value || p0SessionBusy.value) return '正在准备 P0 扫码…'
    if (!sampleType.value) return '请先选择样本类型'
    if (p0SessionError.value) return 'P0 扫码会话未就绪，请重试'
    return ''
  }
  if (activeNormalTab.value === 'quick') return ''
  if (!online.value) {
    return targetLevel.value ? '' : '离线扫码需先选择目标层位（可联网加载一次架位后使用）'
  }
  if (shelvesLoading.value) return '正在加载书架…'
  if (shelvesError.value) return '书架加载失败，请重试'
  if (!targetLevel.value) return '请先选择录入位置'
  if (activeNormalTab.value === 'continuous') {
    if (sessionError.value) return '扫码会话未就绪，请重试'
    if (!sessions.continuous) return '正在准备扫码会话…'
  }
  return ''
})

const quickBusy = computed(() => busy.value && !isP0.value && activeNormalTab.value === 'quick')

const canFinish = computed(() => {
  if (activeNormalTab.value === 'quick' && !isP0.value) return false
  // 离线或有待同步记录时不允许封存会话：需先联网同步，避免把未入库记录当成已封存
  if (!isP0.value && (!online.value || offlineQueue.value.length > 0 || syncingOffline.value)) return false
  const session = currentSession.value
  return Boolean(session && !session.finished_at) || records.value.length > 0
})

const canUndo = computed(() => {
  if (!isP0.value && activeNormalTab.value === 'quick') return false
  const session = currentSession.value
  const list = records.value
  if (!session || session.finished_at || !list.length) return false
  const last = list[0]
  if (last.pendingSync) return false
  if (last.entryId == null) return false
  // P0 重复样本：后端会复用既有样本，撤销会误删已有样本（甚至已核对样本）→ 前端禁止撤销；
  // 误扫请到 P0 页面删除样本（仅移除样本关系，不删除书目与任务）。
  if (isP0.value && last.duplicate) return false
  // 已新增复本的记录：撤销扫码不会移除复本，避免“看起来撤销了但复本仍在”的误解。
  if (last.copyAdded) return false
  return true
})

const finishButtonLabel = computed(() =>
  isP0.value ? '完成 P0 扫码' : activeNormalTab.value === 'add' ? '完成录入' : '完成本层',
)

const finishTitle = computed(() =>
  isP0.value ? '完成 P0 扫码' : activeNormalTab.value === 'add' ? '完成本次录入' : '完成本层扫描',
)

const finishDoneTitle = computed(() =>
  finishMode.value === 'p0' ? 'P0 扫码已封存' : finishMode.value === 'add' ? '本次录入已封存' : '本层已封存',
)

const finishSheetTitle = computed(() => finishTitle.value)

const finishScopeLabel = computed(() => {
  if (finishMode.value === 'p0') return p0Batch.value?.batch.name || 'P0 验证批次'
  return targetLevel.value || '—'
})

const actionHint = computed(() => {
  if (isP0.value) return '识别成功会有提示音与轻震；样本不创建实体册'
  if (activeNormalTab.value === 'quick') return '查重不产生费用，不会自动调用 AI'
  if (activeNormalTab.value === 'add') return '先查重；未收藏时确认位置后入库'
  return '同一码停留只识别一次；查询在后台进行'
})

const manualSubtitle = computed(() => {
  if (isP0.value) return 'P0 样本扫码 · 手动输入 ISBN'
  if (activeNormalTab.value === 'quick') return '快速查重 · 手动输入 ISBN'
  if (activeNormalTab.value === 'add') return '新增图书 · 手动输入 ISBN'
  return '连续录入 · 手动输入 ISBN'
})

const manualModeHint = computed(() => {
  if (isP0.value) return '提交为 P0 样本：不创建实体册、不占架位；同一批次同一 ISBN 只保留一条样本。'
  if (activeNormalTab.value === 'quick') return '仅查询本地书库，不产生费用、不调用 AI；未命中时可转入新增图书。'
  if (activeNormalTab.value === 'add') return '先校验 ISBN / 期刊条码并本地查重；未命中时确认位置后创建书目与实体册；977 期刊条码入库后不自动查询资料。'
  return '支持 ISBN-13 / ISBN-10 与 977 开头的期刊/杂志条码，连字符与空格会自动忽略；图书 ISBN 入队查询资料，977 期刊条码直接入库待补充、不自动查询。'
})

const manualSubmitLabel = computed(() => {
  if (isP0.value) return '提交 P0 样本'
  if (activeNormalTab.value === 'quick') return '查询工作室藏书'
  if (activeNormalTab.value === 'add') return '校验 ISBN'
  return '提交录入'
})

const fallbackManualLabel = computed(() => {
  if (isP0.value) return '提交样本'
  if (activeNormalTab.value === 'quick') return '查重'
  if (activeNormalTab.value === 'add') return '校验'
  return '提交'
})

/* ------------------------------ 快速查重展示 ------------------------------ */

const quickPrimary = computed<EditionDetail | null>(() => quickResult.value?.editions?.[0] ?? null)

const quickOtherEditions = computed<EditionDetail[]>(() => {
  const result = quickResult.value
  if (!result) return []
  const list: EditionDetail[] = [...(result.other_versions ?? []), ...(result.editions ?? []).slice(1)]
  const seen = new Set<number>()
  return list.filter((edition) => {
    if (seen.has(edition.id)) return false
    seen.add(edition.id)
    return true
  })
})

const quickStatusLabel = computed(() => {
  const result = quickResult.value
  if (!result || !result.valid) return '—'
  if (result.on_shelf_count > 0) return '已收藏'
  if (result.sold_count > 0) return '曾经收藏'
  if (result.exists) return '有书目记录'
  return '未收藏'
})

const quickStatusTone = computed<PillTone>(() => {
  const result = quickResult.value
  if (!result || !result.valid) return 'muted'
  if (result.on_shelf_count > 0) return 'green'
  if (result.sold_count > 0) return 'warn'
  if (result.exists) return 'ink'
  return 'muted'
})

const quickStatusText = computed(() => {
  const result = quickResult.value
  if (!result) return '—'
  const parts: string[] = []
  if (result.on_shelf_count > 0) parts.push(`在架 ${result.on_shelf_count} 册`)
  if (result.sold_count > 0) parts.push(`已卖出 ${result.sold_count} 册`)
  if (result.uncollected_count > 0) parts.push(`未收藏 ${result.uncollected_count} 册`)
  if (!parts.length) return result.exists ? '有书目记录，暂无实体册' : '未收藏'
  return parts.join(' · ')
})

const quickLocationText = computed(() => {
  const edition = quickPrimary.value
  if (!edition) return '—'
  const onShelf = (edition.copies ?? []).filter((copy) => copy.status === 'on_shelf')
  if (onShelf.length) {
    return onShelf
      .map((copy) =>
        copy.shelf_level_code
          ? `${copy.shelf_level_code} · ${copy.location_label || ''}`.replace(/ · $/, '')
          : copy.location_label || '位置待确认',
      )
      .join('；')
  }
  const sold = (edition.copies ?? []).find((copy) => copy.status === 'sold')
  if (sold) {
    return `原位置 ${sold.last_location_code || '—'}${sold.sold_at ? ` · 售出 ${formatMonth(sold.sold_at)}` : ''}`
  }
  return '—'
})

const quickEbookText = computed(() => {
  const edition = quickPrimary.value
  if (!edition) return '—'
  return EBOOK_STATUS_LABEL[edition.ebook_status] ?? edition.ebook_status ?? '—'
})

/* ------------------------------ 重复版本面板展示 ------------------------------ */

const duplicateRecord = computed<ScanRecord | null>(() =>
  duplicateRecordKey.value ? findRecord(duplicateRecordKey.value) : null,
)

const duplicateTargetSampleId = computed<number | null>(
  () => duplicateSample.value?.id ?? duplicateRecord.value?.p0SampleId ?? null,
)

const duplicateMessageText = computed(() => {
  if (duplicateMessage.value) return duplicateMessage.value
  const edition = duplicateEdition.value
  if (!edition) return '已收藏此版本'
  if ((edition.on_shelf_count ?? 0) > 0) return '已收藏此版本'
  if ((edition.sold_count ?? 0) > 0) return '曾经收藏，当前无在架实体册'
  return '已有书目记录（未收藏）'
})

const duplicateStatusLabel = computed(() => {
  const edition = duplicateEdition.value
  if (!edition) return '—'
  if ((edition.on_shelf_count ?? 0) > 0) return '在书架'
  if ((edition.sold_count ?? 0) > 0) return '已卖出'
  return '未收藏'
})

const duplicateStatusTone = computed<PillTone>(() => {
  const edition = duplicateEdition.value
  if (!edition) return 'muted'
  if ((edition.on_shelf_count ?? 0) > 0) return 'green'
  return 'muted'
})

const duplicateStatusText = computed(() => {
  const edition = duplicateEdition.value
  if (!edition) return '—'
  const parts: string[] = []
  if ((edition.on_shelf_count ?? 0) > 0) parts.push(`在架 ${edition.on_shelf_count} 册`)
  if ((edition.sold_count ?? 0) > 0) parts.push(`已卖出 ${edition.sold_count} 册`)
  if ((edition.uncollected_count ?? 0) > 0) parts.push(`未收藏 ${edition.uncollected_count} 册`)
  return parts.length ? parts.join(' · ') : '暂无实体册'
})

const duplicateLocationText = computed(() => {
  const edition = duplicateEdition.value
  if (!edition) return '—'
  const onShelf = (edition.copies ?? []).filter((copy) => copy.status === 'on_shelf')
  if (onShelf.length) {
    return onShelf
      .map((copy) =>
        copy.shelf_level_code
          ? `${copy.shelf_level_code} · ${copy.location_label || ''}`.replace(/ · $/, '')
          : copy.location_label || '位置待确认',
      )
      .join('；')
  }
  const sold = (edition.copies ?? []).find((copy) => copy.status === 'sold')
  if (sold) {
    return `原位置 ${sold.last_location_code || '—'}${sold.sold_at ? ` · 售出 ${formatMonth(sold.sold_at)}` : ''}`
  }
  return '—'
})

const duplicateEbookText = computed(() => {
  const edition = duplicateEdition.value
  if (!edition) return '—'
  return EBOOK_STATUS_LABEL[edition.ebook_status] ?? edition.ebook_status ?? '—'
})

/* ------------------------------ 同 ISBN 多分册：目标分册选择（task-12） ------------------------------ */

/** 分册选择区展示文案：标签 + 序号/总数，如「上册 1/2」「中册」「未标分册」。 */
function editionVolumeSeqText(edition: EditionDetail): string {
  const label = edition.volume_label?.trim() || '未标分册'
  const index = edition.volume_index
  const total = edition.volume_total
  if (index && total) return `${label} ${index}/${total}`
  if (index) return `${label} 第${index}册`
  return label
}

function sameIsbnChoiceStatus(edition: EditionDetail): string {
  if ((edition.on_shelf_count ?? 0) > 0) return '在书架'
  if ((edition.sold_count ?? 0) > 0) return '已卖出'
  return '未收藏'
}

function sameIsbnChoiceLocation(edition: EditionDetail): string {
  const codes = new Set<string>()
  for (const copy of edition.copies ?? []) {
    if (copy.status === 'on_shelf' && copy.shelf_level_code) codes.add(copy.shelf_level_code)
  }
  return [...codes].join('/')
}

/** 与后端 set_volumes 排序一致：volume_index 升序、空值在后、再按 id。 */
function sortSameIsbnEditions(list: EditionDetail[]): EditionDetail[] {
  return [...list].sort((a, b) => {
    const ai = a.volume_index ?? 9999
    const bi = b.volume_index ?? 9999
    if (ai !== bi) return ai - bi
    return a.id - b.id
  })
}

/** “其他版本”行：同 ISBN 多分册时替换 V1.1 占位；仅 1 条时保持原逻辑。 */
const duplicateOtherVersionsText = computed(() => {
  if (sameIsbnEditions.value.length > 1) {
    return `同 ISBN 已有 ${sameIsbnEditions.value.length} 个分册/书目，可在上方选择目标分册`
  }
  return duplicateOtherVersions.value.length
    ? `${duplicateOtherVersions.value.length} 个（V1.1 支持查看）`
    : '暂无其他版本记录（V1.1 补全）'
})

function resetSameIsbnChoices(): void {
  sameIsbnSeq += 1
  sameIsbnEditions.value = []
  sameIsbnLoading.value = false
  sameIsbnError.value = ''
}

/**
 * 普通重复面板打开时，按 ISBN 拉取全部同 ISBN 书目并补全详情，供目标分册选择。
 * 仅 1 条 / 无 ISBN / 加载失败时回退为原单条行为，不阻塞面板；P0 模式不调用。
 */
async function loadSameIsbnEditions(edition: EditionDetail, kind: 'normal' | 'p0'): Promise<void> {
  const seq = ++sameIsbnSeq
  sameIsbnEditions.value = []
  sameIsbnError.value = ''
  sameIsbnLoading.value = false
  if (kind !== 'normal') return
  const isbn = (edition.isbn13 || duplicateRecord.value?.isbn13 || '').trim()
  if (!isbn) return
  sameIsbnLoading.value = true
  try {
    const response = await getEditions({ q: isbn, page_size: 20 })
    if (seq !== sameIsbnSeq || !duplicateOpen.value || duplicateKind.value !== 'normal') return
    const matched = (response.items ?? []).filter((item) => item.isbn13 === isbn)
    if (matched.length <= 1) {
      // 仅 1 条：保持原单条行为，不显示选择区，也不改写“其他版本”文案。
      sameIsbnEditions.value = []
      return
    }
    const otherIds = matched.map((item) => item.id).filter((id) => id !== edition.id)
    const settled = await Promise.allSettled(otherIds.map((id) => getEdition(id)))
    if (seq !== sameIsbnSeq || !duplicateOpen.value || duplicateKind.value !== 'normal') return
    const full: EditionDetail[] = [edition]
    for (const result of settled) {
      if (result.status === 'fulfilled' && result.value?.isbn13 === isbn) full.push(result.value)
    }
    const unique = [...new Map(full.map((item) => [item.id, item])).values()]
    if (unique.length <= 1) {
      sameIsbnEditions.value = []
      sameIsbnError.value = '同 ISBN 其他分册加载失败，已回退为当前书目；可重试。'
      return
    }
    sameIsbnEditions.value = sortSameIsbnEditions(unique)
  } catch {
    if (seq !== sameIsbnSeq) return
    sameIsbnEditions.value = []
    sameIsbnError.value = '同 ISBN 分册列表加载失败，已回退为当前书目；可重试。'
  } finally {
    if (seq === sameIsbnSeq) sameIsbnLoading.value = false
  }
}

function retrySameIsbnChoices(): void {
  const edition = duplicateEdition.value
  if (!edition || sameIsbnLoading.value) return
  void loadSameIsbnEditions(edition, duplicateKind.value)
}

/** 切换目标分册：摘要/新增复本/新增分册/查看馆藏/blocked 原因全部随 duplicateEdition 变化。 */
function selectSameIsbnEdition(choice: EditionDetail): void {
  if (duplicateSheetBusy.value || duplicateEdition.value?.id === choice.id) return
  duplicateEdition.value = choice
  duplicateError.value = ''
  duplicateVolumeError.value = ''
  duplicateMessage.value = ''
}

// 面板关闭后使进行中的拉取失效，避免回到扫码页后写入旧状态。
watch(duplicateOpen, (open) => {
  if (!open) {
    sameIsbnSeq += 1
    sameIsbnLoading.value = false
  }
})

/* 分册独立书目（方案 B）：normal 重复面板「新增分册」状态 */
const duplicateSheetBusy = computed(() => duplicateCopyBusy.value || duplicateVolumeBusy.value)

const duplicateVolumeBlockReason = computed(() => {
  const edition = duplicateEdition.value
  if (!edition) return '未找到已有书目，无法新增分册'
  if (edition.can_volume_create === false) {
    return edition.volume_create_block_reason || '当前状态不能新增分册（如关联 P0 冻结样本或资料查询中）。'
  }
  if (!targetLevel.value) return '尚未选择录入层位：请关闭面板，先在上方选择目标层后再新增分册。'
  return ''
})

const duplicateVolumeSubmitDisabled = computed(
  () =>
    duplicateVolumeBusy.value ||
    duplicateCopyBusy.value ||
    duplicateVolumeBlockReason.value !== '' ||
    !duplicateVolumeLabel.value.trim(),
)

const duplicateSampleStatusLabel = computed(() => {
  const sample = duplicateSample.value
  if (!sample) return '—'
  return SAMPLE_STATUS_LABEL[sample.status] ?? sample.status
})

const duplicateSampleStatusTone = computed<PillTone>(() => {
  const status = duplicateSample.value?.status
  if (status === 'verified') return 'green'
  if (status === 'failed') return 'danger'
  if (status === 'ready') return 'warn'
  return 'muted'
})

function duplicateSampleVerifyText(sample: P0SampleListItem): string {
  if (sample.correct_version === true) return '已核对 · 版本正确'
  if (sample.correct_version === false) return '已核对 · 版本错误或未找到'
  return '尚未核对'
}

/* ------------------------------ 基础工具函数 ------------------------------ */

function errorMessageOf(err: unknown, fallback = '操作失败，请稍后重试'): string {
  if (err instanceof ApiError && err.message) return err.message
  if (err instanceof Error && err.message) return err.message
  if (err && typeof err === 'object' && 'message' in err) {
    const message = String((err as { message?: unknown }).message ?? '')
    if (message) return message
  }
  return fallback
}

function isTerminal(status: JobStatus | null | undefined): boolean {
  return Boolean(status && TERMINAL_JOB_STATUS.includes(status))
}

function sampleTypeLabel(key: string | null): string {
  if (!key) return ''
  return (
    p0Batch.value?.types.find((type) => type.key === key)?.label ??
    SAMPLE_TYPE_FALLBACK_LABEL[key] ??
    key
  )
}

function findRecord(key: string): ScanRecord | null {
  for (const list of Object.values(recordsByMode)) {
    const found = list.find((record) => record.key === key)
    if (found) return found
  }
  return null
}

function allRecords(): ScanRecord[] {
  return [...recordsByMode.continuous, ...recordsByMode.add, ...recordsByMode.p0]
}

function nextLevelDefault(current: string): string {
  const levels = allLevels.value
  if (!levels.length) return current
  const index = levels.findIndex((level) => level.code === current)
  if (index < 0) return levels[0].code
  return levels[(index + 1) % levels.length].code
}

function pendingUuidFor(sessionId: number, raw: string): string {
  const key = `${sessionId}:${raw}`
  let id = pendingUuids.get(key)
  if (!id) {
    id = uuid()
    pendingUuids.set(key, id)
  }
  return id
}

const pendingUuids = new Map<string, string>()

/* ------------------------------ 轮询（约 1.8s，不空刷） ------------------------------ */

let pollTimer: number | undefined
let pollingActive = false
let pollRounds = 0
const MAX_POLL_ROUNDS = 160

function activeJobIds(): number[] {
  const ids = new Set<number>()
  for (const record of allRecords()) {
    if (!record.jobId || isTerminal(record.jobStatus)) continue
    if (record.jobStatus === 'queued' || record.jobStatus === 'running' || record.jobStatus === null) {
      ids.add(record.jobId)
    }
  }
  return Array.from(ids)
}

function hasActiveWork(): boolean {
  if (activeJobIds().length) return true
  if (isP0.value && p0Batch.value) {
    if ((p0Batch.value.counts?.pending_lookup ?? 0) > 0) return true
    if (recordsByMode.p0.some((record) => record.p0Status === 'pending' && !record.jobId)) return true
  }
  return false
}

function stopPolling(): void {
  pollingActive = false
  if (pollTimer) {
    window.clearTimeout(pollTimer)
    pollTimer = undefined
  }
}

function ensurePolling(delay = 1400): void {
  if (pollingActive || !hasActiveWork() || pollRounds >= MAX_POLL_ROUNDS) return
  pollingActive = true
  pollTimer = window.setTimeout(() => {
    void pollTick()
  }, delay)
}

function kickPolling(): void {
  pollRounds = 0
  ensurePolling(1200)
}

async function hydrateRecord(record: ScanRecord): Promise<void> {
  if (!record.editionId || record.jobStatus === 'failed') return
  try {
    const edition = await getEdition(record.editionId)
    record.title = edition.title || record.title
    record.authors = edition.authors?.length ? edition.authors : record.authors
    record.editionStatement = edition.edition_statement ?? record.editionStatement
    record.coverUrl = edition.cover_url ?? record.coverUrl
    record.categoryL1 = edition.category_l1 ?? record.categoryL1
    record.infoStatus = edition.info_status
    if (record.p0Status && record.p0Status !== 'failed') {
      record.p0Status = edition.info_status === 'querying' ? 'pending' : 'ready'
    }
  } catch {
    /* 单本刷新失败不影响其他记录；下一次轮询或批次刷新会补齐 */
  }
}

function applyBatchToRecords(detail: P0BatchDetail): void {
  for (const record of recordsByMode.p0) {
    if (!record.isbn13) continue
    const sample = detail.samples?.find((item) => item.isbn13 === record.isbn13)
    if (!sample) continue
    record.p0SampleId = sample.id
    record.p0Status = sample.status
    record.editionId = record.editionId ?? sample.edition_id
    record.infoStatus = sample.info_status ?? record.infoStatus
    record.title = sample.ai_title || record.title
    record.authors = sample.ai_authors?.length ? sample.ai_authors : record.authors
    record.editionStatement = sample.ai_edition_statement ?? record.editionStatement
    record.coverUrl = sample.cover_url ?? record.coverUrl
    record.jobId = record.jobId ?? sample.job_id
    if (sample.status === 'failed') {
      record.jobStatus = 'failed'
    } else if (sample.status === 'ready' || sample.status === 'verified') {
      if (!record.jobStatus || record.jobStatus === 'queued' || record.jobStatus === 'running') {
        record.jobStatus = sample.info_status === 'needs_review' ? 'needs_review' : 'succeeded'
      }
    }
  }
}

async function refreshP0Batch(silent = true): Promise<void> {
  const id = p0BatchId.value
  if (!id) return
  try {
    const detail = await getP0Batch(id)
    if (p0BatchId.value !== id) return
    p0Batch.value = detail
    applyBatchToRecords(detail)
    if (hasActiveWork()) ensurePolling(1600)
  } catch (err) {
    if (!silent) toastError(err, 'P0 进度刷新失败，请稍后重试')
  }
}

async function pollTick(): Promise<void> {
  pollingActive = false
  pollRounds += 1
  if (pollRounds > MAX_POLL_ROUNDS) return

  const ids = activeJobIds()
  let anyTerminal = false
  if (ids.length) {
    try {
      const { items } = await getJobs(ids)
      for (const job of items) {
        for (const record of allRecords()) {
          if (record.jobId !== job.id) continue
          record.jobStatus = job.status
          record.jobError = job.error
          if (isTerminal(job.status)) {
            anyTerminal = true
            if (job.status === 'failed' && record.p0Status) record.p0Status = 'failed'
            void hydrateRecord(record)
          }
        }
      }
    } catch {
      /* 网络异常：下一轮重试 */
    }
  }

  if (isP0.value && p0BatchId.value) {
    if (anyTerminal || (p0Batch.value?.counts?.pending_lookup ?? 0) > 0 || activeJobIds().length > 0) {
      await refreshP0Batch(true)
    }
  }

  if (hasActiveWork()) ensurePolling(1800)
}

/* ------------------------------ 普通模式：书架 / 会话 ------------------------------ */

async function ensureShelves(force = false): Promise<boolean> {
  if (shelvesLoaded.value && !force) return true
  if (shelvesLoading.value) return shelvesLoaded.value
  shelvesLoading.value = true
  shelvesError.value = ''
  try {
    const response = await getShelves()
    shelves.value = response.items ?? []
    shelvesLoaded.value = true
    return true
  } catch (err) {
    shelvesError.value = errorMessageOf(err, '书架加载失败，请稍后重试')
    return false
  } finally {
    shelvesLoading.value = false
  }
}

async function ensureShelvesAndTarget(force = false): Promise<boolean> {
  const ok = await ensureShelves(force)
  if (!ok) return false
  const codes = allLevels.value.map((level) => level.code)
  const queryLevel = typeof route.query.level === 'string' ? route.query.level.toUpperCase() : ''
  const lastLevel = getLastLevel() ?? ''
  let chosen = ''
  if (targetLevel.value && codes.includes(targetLevel.value)) chosen = targetLevel.value
  else if (queryLevel && codes.includes(queryLevel)) chosen = queryLevel
  else if (lastLevel && codes.includes(lastLevel)) chosen = lastLevel
  else chosen = codes[0] ?? ''
  if (chosen && chosen !== targetLevel.value) targetLevel.value = chosen
  if (chosen) setLastLevel(chosen)
  return true
}

async function ensureContinuousSession(): Promise<ScanSession | null> {
  if (!targetLevel.value) {
    sessionError.value = '请先选择录入位置'
    return null
  }
  const existing = sessions.continuous
  if (existing && !existing.finished_at && existing.target_level_code === targetLevel.value) {
    return existing
  }
  if (sessionBusy.value) return null
  sessionBusy.value = true
  sessionError.value = ''
  try {
    const { session } = await createScanSession({
      mode: 'continuous',
      target_level_code: targetLevel.value,
      p0_batch_id: null,
      device_id: getDeviceId(),
    })
    sessions.continuous = session
    return session
  } catch (err) {
    sessionError.value = errorMessageOf(err, '创建扫码会话失败，请稍后重试')
    return null
  } finally {
    sessionBusy.value = false
  }
}

async function ensureAddSession(): Promise<ScanSession | null> {
  if (!targetLevel.value) {
    addSessionError.value = '请先选择录入位置'
    return null
  }
  const existing = sessions.add
  if (existing && !existing.finished_at) {
    if (existing.target_level_code === targetLevel.value) return existing
    if (recordsByMode.add.length === 0) {
      try {
        await finishScan(existing.id)
      } catch {
        /* 空会话封存失败不阻塞 */
      }
      sessions.add = null
    } else {
      return existing
    }
  }
  if (sessionBusy.value) return null
  sessionBusy.value = true
  addSessionError.value = ''
  try {
    const { session } = await createScanSession({
      mode: 'add',
      target_level_code: targetLevel.value,
      p0_batch_id: null,
      device_id: getDeviceId(),
    })
    sessions.add = session
    return session
  } catch (err) {
    addSessionError.value = errorMessageOf(err, '创建扫码会话失败，请稍后重试')
    return null
  } finally {
    sessionBusy.value = false
  }
}

/* ------------------------------ P0 初始化 / 会话 ------------------------------ */

function syncP0Query(): void {
  if (!isP0.value) return
  const query: Record<string, string> = { mode: 'p0' }
  if (p0BatchId.value) query.batch = String(p0BatchId.value)
  if (sampleType.value) query.type = sampleType.value
  void router.replace({ path: '/scan', query })
}

async function ensureP0Session(): Promise<ScanSession | null> {
  const batchId = p0BatchId.value
  if (!batchId) return null
  const existing = sessions.p0
  if (existing && !existing.finished_at && existing.p0_batch_id === batchId) return existing
  if (p0SessionBusy.value) return null
  p0SessionBusy.value = true
  p0SessionError.value = ''
  try {
    const { session } = await createScanSession({
      mode: 'p0',
      target_level_code: null,
      p0_batch_id: batchId,
      device_id: getDeviceId(),
    })
    sessions.p0 = session
    return session
  } catch (err) {
    p0SessionError.value = errorMessageOf(err, '创建 P0 扫码会话失败，请稍后重试')
    return null
  } finally {
    p0SessionBusy.value = false
  }
}

async function initP0(): Promise<void> {
  if (p0InitLoading.value) return
  p0InitLoading.value = true
  p0InitError.value = ''
  p0SessionError.value = ''
  try {
    let batchId = Number(route.query.batch) || null
    if (!batchId) {
      const list = await getP0Batches()
      const active = list.items.find((batch) => batch.status === 'active') ?? list.items[0]
      if (!active) {
        p0InitError.value = '暂无 P0 验证批次，请先前往 P0 页面创建批次。'
        return
      }
      batchId = active.id
    }
    p0BatchId.value = batchId
    const detail = await getP0Batch(batchId)
    if (p0BatchId.value !== batchId) return
    p0Batch.value = detail
    const typeFromQuery = typeof route.query.type === 'string' ? route.query.type : ''
    const keys = (detail.types ?? []).map((type) => type.key)
    if (!keys.includes(sampleType.value)) {
      sampleType.value = keys.includes(typeFromQuery)
        ? typeFromQuery
        : ((detail.types ?? []).find((type) => type.scanned < type.target)?.key ?? keys[0] ?? '')
    }
    syncP0Query()
    await ensureP0Session()
    if ((detail.counts?.pending_lookup ?? 0) > 0) ensurePolling(1400)
  } catch (err) {
    p0InitError.value = errorMessageOf(err, 'P0 扫码初始化失败，请稍后重试')
  } finally {
    p0InitLoading.value = false
  }
}

async function retryP0(): Promise<void> {
  if (p0InitLoading.value || p0SessionBusy.value) return
  if (!p0Batch.value || !p0BatchId.value) {
    p0InitError.value = ''
    await initP0()
    return
  }
  p0SessionError.value = ''
  await ensureP0Session()
  if (p0BatchId.value) ensurePolling(1200)
}

function onSampleTypeChange(): void {
  scanNotice.value = null
  syncP0Query()
}

/* ------------------------------ 模式 / 层位切换 ------------------------------ */

function syncNormalQuery(): void {
  const query: Record<string, string> = { mode: activeNormalTab.value }
  if (activeNormalTab.value !== 'quick' && targetLevel.value) query.level = targetLevel.value
  void router.replace({ path: '/scan', query })
}

async function activateTab(tab: NormalTab, syncQuery = true): Promise<void> {
  activeNormalTab.value = tab
  if (tab !== 'quick') {
    const ok = await ensureShelvesAndTarget()
    if (syncQuery) syncNormalQuery()
    if (ok && tab === 'continuous') await ensureContinuousSession()
    return
  }
  if (syncQuery) syncNormalQuery()
}

function onTabClick(tab: NormalTab): void {
  if (busy.value || tab === activeNormalTab.value) return
  scanNotice.value = null
  fallbackError.value = ''
  void activateTab(tab, true)
}

async function retryNormalSetup(): Promise<void> {
  if (busy.value) return
  const ok = await ensureShelvesAndTarget(true)
  if (!ok) return
  if (activeNormalTab.value === 'continuous' && !sessions.continuous) {
    await ensureContinuousSession()
  }
}

function openLevelPicker(): void {
  if (busy.value) return
  levelPickerOpen.value = true
  if (!shelvesLoaded.value && !shelvesLoading.value) void ensureShelvesAndTarget()
}

async function chooseLevel(code: string): Promise<void> {
  if (busy.value) return
  if (code === targetLevel.value) {
    levelPickerOpen.value = false
    return
  }
  const mode: 'continuous' | 'add' = activeNormalTab.value === 'add' ? 'add' : 'continuous'
  const session = sessions[mode]
  levelSwitchError.value = ''
  if (session && !session.finished_at && recordsByMode[mode].length > 0) {
    pendingLevel.value = code
    levelPickerOpen.value = false
    levelSwitchOpen.value = true
    return
  }
  if (session && !session.finished_at) {
    try {
      await finishScan(session.id)
    } catch {
      /* 空会话封存失败也允许切换 */
    }
    sessions[mode] = null
  }
  targetLevel.value = code
  setLastLevel(code)
  levelPickerOpen.value = false
  if (mode === 'continuous') await ensureContinuousSession()
  syncNormalQuery()
  showToast(`已切换到 ${code}`, 'info')
}

async function confirmLevelSwitch(): Promise<void> {
  if (levelSwitchBusy.value) return
  const mode: 'continuous' | 'add' = activeNormalTab.value === 'add' ? 'add' : 'continuous'
  const session = sessions[mode]
  const next = pendingLevel.value
  if (!next) {
    levelSwitchOpen.value = false
    return
  }
  levelSwitchBusy.value = true
  levelSwitchError.value = ''
  try {
    if (session && !session.finished_at) await finishScan(session.id)
    sessions[mode] = null
    recordsByMode[mode] = []
    const previous = session?.target_level_code || targetLevel.value
    targetLevel.value = next
    setLastLevel(next)
    levelSwitchOpen.value = false
    pendingLevel.value = ''
    if (mode === 'continuous') await ensureContinuousSession()
    syncNormalQuery()
    showToast(`已封存 ${previous}，开始录入 ${next}`, 'success')
  } catch (err) {
    levelSwitchError.value = errorMessageOf(err, '切换失败，请稍后重试')
  } finally {
    levelSwitchBusy.value = false
  }
}

/* ------------------------------ 视觉记录辅助 ------------------------------ */

function recordTitle(record: ScanRecord): string {
  if (record.title.trim()) return record.title
  if (record.pendingSync) return '待联网同步'
  if (record.syncError) return '离线同步失败'
  if (record.duplicate && record.copyAdded) return '已新增复本'
  if (record.jobStatus === 'queued' || record.jobStatus === 'running' || record.p0Status === 'pending') {
    return '正在查询书名…'
  }
  if (record.infoStatus === 'querying') return '正在查询书名…'
  return '书名待补充'
}

function recordSub(record: ScanRecord): string {
  const parts: string[] = []
  if (record.pendingSync) {
    parts.push('离线扫码')
    if (record.offlineTarget) parts.push(`目标 ${record.offlineTarget}`)
    return parts.join(' · ')
  }
  if (record.syncError) {
    parts.push('同步失败')
    return parts.join(' · ')
  }
  if (record.sampleType) parts.push(sampleTypeLabel(record.sampleType))
  if (record.editionStatement) parts.push(record.editionStatement)
  if (record.duplicate && record.copyAdded && targetLevel.value) parts.push(`已加入 ${targetLevel.value}`)
  return parts.join(' · ')
}

function recordStatus(record: ScanRecord): RecordStatusView {
  if (record.pendingSync) return { label: '待同步', tone: 'warn' }
  if (record.syncError) return { label: '同步失败', tone: 'danger' }
  if (record.duplicate && record.copyAdded) return { label: '已新增复本', tone: 'green' }
  if (record.duplicate) return { label: record.p0SampleId ? '样本已存在' : '已有版本', tone: 'warn' }
  if (record.jobStatus === 'failed' || record.p0Status === 'failed') return { label: '查询失败', tone: 'danger' }
  if (record.jobId && (record.jobStatus === 'queued' || record.jobStatus === 'running')) {
    return { label: '查询中', tone: 'muted', spinner: true }
  }
  if (record.p0Status === 'pending' && !isTerminal(record.jobStatus)) {
    return { label: '查询中', tone: 'muted', spinner: true }
  }
  if (record.infoStatus === 'complete') return { label: '已完善', tone: 'green' }
  if (record.infoStatus === 'needs_review') return { label: '待核对', tone: 'warn' }
  if (record.infoStatus === 'pending_info') return { label: '待补充', tone: 'warn' }
  if (record.infoStatus === 'not_found') return { label: '未匹配', tone: 'muted' }
  if (record.infoStatus === 'querying') {
    if (record.jobStatus === 'succeeded') return { label: '已完善', tone: 'green' }
    if (record.jobStatus === 'needs_review') return { label: '待核对', tone: 'warn' }
    return { label: '查询中', tone: 'muted', spinner: true }
  }
  if (record.jobStatus === 'succeeded') return { label: '已完善', tone: 'green' }
  if (record.jobStatus === 'needs_review') return { label: '待核对', tone: 'warn' }
  return { label: '已识别', tone: 'ink' }
}

function recordCover(record: ScanRecord): CoverBook {
  return {
    title: record.title,
    authors: record.authors,
    cover_url: record.coverUrl,
    edition_statement: record.editionStatement,
    isbn13: record.isbn13 ?? record.rawBarcode,
    category_l1: record.categoryL1,
  }
}

function isRecordClickable(record: ScanRecord): boolean {
  if (record.pendingSync || record.syncError) return false
  return Boolean(record.editionId || record.p0SampleId)
}

function openRecord(record: ScanRecord): void {
  if (record.p0SampleId && (record.p0Status === 'ready' || record.p0Status === 'verified')) {
    void router.push({ path: '/p0', query: { sample: record.p0SampleId } })
    return
  }
  if (record.editionId) {
    void router.push(`/books/${record.editionId}`)
    return
  }
  if (record.p0SampleId) {
    void router.push({ path: '/p0', query: { sample: record.p0SampleId } })
  }
}

/* ------------------------------ 记录构造 / 轮询入口 ------------------------------ */

function makeRecord(
  response: ScanEntryResponse,
  mode: ModeKey,
  raw: string,
  clientUuid: string,
  typeKey: string | null,
): ScanRecord {
  const edition = response.edition
  return {
    key: clientUuid,
    clientUuid,
    rawBarcode: raw,
    isbn13: response.isbn?.isbn13 ?? edition?.isbn13 ?? null,
    title: edition?.title ?? '',
    authors: edition?.authors ?? [],
    editionStatement: edition?.edition_statement ?? null,
    coverUrl: edition?.cover_url ?? null,
    categoryL1: edition?.category_l1 ?? null,
    editionId: edition?.id ?? response.entry?.edition_id ?? null,
    copyId: response.copy?.id ?? null,
    p0SampleId: response.p0_sample?.id ?? response.entry?.p0_sample_id ?? null,
    jobId: response.job?.id ?? null,
    infoStatus: edition?.info_status ?? null,
    p0Status:
      mode === 'p0'
        ? (response.p0_sample?.status ?? (response.duplicate ? 'ready' : 'pending'))
        : null,
    jobStatus: response.job?.status ?? null,
    jobError: response.job?.error ?? null,
    result: response.action,
    duplicate: response.duplicate,
    copyAdded: false,
    entryId: response.entry?.id ?? null,
    scannedAt: response.entry?.scanned_at ?? new Date().toISOString(),
    sampleType: mode === 'p0' ? typeKey : null,
    budgetPaused: Boolean(response.budget_paused),
  }
}

/* ------------------------------ V1.1 离线扫码队列辅助 ------------------------------ */

function currentUserId(): number | null {
  return auth.user?.id ?? null
}

function refreshOfflineQueue(): void {
  offlineQueue.value = offlineScansForUser(currentUserId())
}

function isNetworkError(err: unknown): boolean {
  return (err instanceof ApiError && err.status === 0) || err instanceof TypeError
}

function pendingRecordFromQueue(item: OfflineScanItem): ScanRecord {
  return {
    key: item.client_uuid,
    clientUuid: item.client_uuid,
    rawBarcode: item.raw_barcode,
    isbn13: null,
    title: '',
    authors: [],
    editionStatement: null,
    coverUrl: null,
    categoryL1: null,
    editionId: null,
    copyId: null,
    p0SampleId: null,
    jobId: null,
    infoStatus: null,
    p0Status: null,
    jobStatus: null,
    jobError: null,
    result: 'created',
    duplicate: false,
    copyAdded: false,
    entryId: null,
    scannedAt: item.created_at,
    sampleType: null,
    budgetPaused: false,
    pendingSync: true,
    offlineTarget: item.target_level_code,
  }
}

function restorePendingRecords(): void {
  refreshOfflineQueue()
  for (const item of offlineQueue.value) {
    if (recordsByMode.continuous.some((record) => record.key === item.client_uuid)) continue
    recordsByMode.continuous.push(pendingRecordFromQueue(item))
  }
  if (offlineQueue.value.length) {
    recordsByMode.continuous.sort((a, b) => (a.scannedAt < b.scannedAt ? 1 : -1))
  }
}

function enqueueOfflineRecord(raw: string, clientUuid: string, source: FlowSource): boolean {
  const target = targetLevel.value
  if (!target) {
    setFlowError(source, '请先选择录入位置；离线扫码需要先确定目标层位')
    return false
  }
  const session =
    sessions.continuous &&
    !sessions.continuous.finished_at &&
    sessions.continuous.target_level_code === target
      ? sessions.continuous
      : null
  const item: OfflineScanItem = {
    client_uuid: clientUuid,
    raw_barcode: raw,
    session_id: session?.id ?? null,
    target_level_code: target,
    user_id: currentUserId(),
    created_at: new Date().toISOString(),
  }
  const existing = offlineQueue.value.some((entry) => entry.client_uuid === clientUuid)
  if (!existing) {
    const all = addOfflineScan(item)
    offlineQueue.value = all.filter((entry) => entry.user_id === currentUserId())
    recordsByMode.continuous = [
      pendingRecordFromQueue(item),
      ...recordsByMode.continuous.filter((record) => record.key !== clientUuid),
    ]
  }
  if (source === 'manual') {
    manualOpen.value = false
    manualValue.value = ''
    manualError.value = ''
  }
  scanNotice.value = {
    tone: 'warn',
    message: `当前处于离线状态：已将 ${raw} 暂存到本机离线队列（目标层位 ${target}）。联网后会自动同步；同一记录不会重复入库。`,
  }
  showToast('已加入离线队列，联网后自动同步', 'info', 3200)
  return true
}

function setOfflineSyncError(err: unknown, fallback: string): void {
  scanNotice.value = { tone: 'danger', message: `${fallback}：${errorMessageOf(err, '请稍后重试')}` }
}

async function syncOfflineQueue(manual = false): Promise<void> {
  if (syncingOffline.value) return
  if (busy.value) {
    if (manual) showToast('正在处理扫码，请稍候再同步', 'info')
    return
  }
  refreshOfflineQueue()
  const items = [...offlineQueue.value]
  if (!items.length) {
    if (manual) showToast('没有待同步的离线扫码记录', 'info')
    return
  }
  if (!online.value) {
    if (manual) showToast('当前仍处于离线状态，联网后再同步', 'info')
    return
  }
  syncingOffline.value = true
  offlineSyncMessage.value = ''
  let ok = 0
  let failed = 0
  let duplicates = 0
  let serials = 0
  const errors: string[] = []
  try {
    for (const item of items) {
      if (!online.value) break
      try {
        const response = await submitQueuedScan(item)
        removeOfflineScan(item.client_uuid)
        refreshOfflineQueue()
        recordsByMode.continuous = recordsByMode.continuous.filter((record) => record.key !== item.client_uuid)
        const record = makeRecord(response, 'continuous', item.raw_barcode, item.client_uuid, null)
        recordsByMode.continuous.unshift(record)
        if (response.duplicate) duplicates += 1
        if (response.serial_barcode) serials += 1
        for (const sid of [item.session_id, sessions.continuous?.id]) {
          if (sid) pendingUuids.delete(`${sid}:${item.raw_barcode}`)
        }
        if (response.job && (response.job.status === 'queued' || response.job.status === 'running')) {
          kickPolling()
        } else if (response.job && isTerminal(response.job.status)) {
          void hydrateRecord(record)
        }
        ok += 1
      } catch (err) {
        if (isNetworkError(err) || !online.value) {
          errors.push('网络中断，剩余离线记录将在恢复网络后继续同步')
          break
        }
        // 服务端明确拒绝（ISBN 无效、层位不存在等）：移出队列、保留失败记录供查看，不无限重试
        failed += 1
        const message = errorMessageOf(err, '同步失败')
        errors.push(`${item.raw_barcode}：${message}`)
        removeOfflineScan(item.client_uuid)
        refreshOfflineQueue()
        const existing = recordsByMode.continuous.find((record) => record.key === item.client_uuid)
        if (existing) {
          existing.pendingSync = false
          existing.syncError = message
        } else {
          recordsByMode.continuous.unshift({
            ...pendingRecordFromQueue(item),
            pendingSync: false,
            syncError: message,
          })
        }
      }
    }
  } finally {
    syncingOffline.value = false
    refreshOfflineQueue()
  }
  if (ok > 0) {
    offlineSyncMessage.value = `已同步 ${ok} 条${duplicates ? `（其中 ${duplicates} 条为已收藏重复提示）` : ''}${serials ? `（其中 ${serials} 条为期刊条码，未自动查询）` : ''}${failed ? `，失败 ${failed} 条` : ''}`
    scanNotice.value = {
      tone: errors.length && failed ? 'warn' : 'info',
      message: `离线扫码同步完成：成功 ${ok} 条${duplicates ? `（重复 ${duplicates} 条）` : ''}${serials ? `；${serials} 条为期刊/杂志条码（977），已入库但未自动查询，请手动完善资料` : ''}${failed ? `；失败 ${failed} 条（已保留失败记录，可手动重新扫码）` : ''}。`,
    }
    showToast(`离线记录已同步 ${ok} 条`, 'success')
  }
  if (errors.length && (failed > 0 || ok === 0)) {
    scanNotice.value = { tone: 'danger', message: `离线扫码同步：${errors.join('；')}` }
  }
  if (manual && !ok && !failed && !errors.length) showToast('没有可同步的记录', 'info')
}

async function submitQueuedScan(item: OfflineScanItem): Promise<ScanEntryResponse> {
  let session =
    sessions.continuous &&
    !sessions.continuous.finished_at &&
    sessions.continuous.target_level_code === item.target_level_code
      ? sessions.continuous
      : null
  let sessionId: number | null = item.session_id ?? session?.id ?? null
  if (sessionId) {
    try {
      return await submitScanEntry({
        session_id: sessionId,
        client_uuid: item.client_uuid,
        raw_barcode: item.raw_barcode,
        p0_sample_type: null,
      })
    } catch (err) {
      if (isNetworkError(err)) throw err
      // 原会话已封存/不存在：按目标层位重新建一个连续会话后重试（client_uuid 仍幂等）
      if (!(err instanceof ApiError && [404, 409].includes(err.status))) throw err
    }
  }
  if (!session) {
    const { session: created } = await createScanSession({
      mode: 'continuous',
      target_level_code: item.target_level_code,
      p0_batch_id: null,
      device_id: getDeviceId(),
    })
    sessions.continuous = created
    session = created
    sessionId = created.id
  }
  if (!session) throw new Error('扫码会话未就绪，请稍后重试')
  return await submitScanEntry({
    session_id: session.id,
    client_uuid: item.client_uuid,
    raw_barcode: item.raw_barcode,
    p0_sample_type: null,
  })
}

function handleOnline(): void {
  online.value = true
  refreshOfflineQueue()
  if (offlineQueue.value.length) {
    showToast('网络已恢复，正在同步离线记录…', 'info')
    void syncOfflineQueue()
    return
  }
  if (!isP0.value && activeNormalTab.value === 'continuous' && targetLevel.value && !sessions.continuous) {
    void ensureContinuousSession()
  }
}

function handleOffline(): void {
  online.value = false
  refreshOfflineQueue()
  if (isP0.value) return
  scanNotice.value = {
    tone: 'warn',
    message: '网络已断开：连续扫码会先保存到本机离线队列，恢复网络后自动同步；同一记录不会重复入库。',
  }
  if (activeNormalTab.value === 'continuous') {
    showToast('网络已断开，已进入离线扫码模式', 'info', 2800)
  }
}

function handleVisibilityChange(): void {
  if (document.visibilityState !== 'visible') return
  refreshOfflineQueue()
  if (online.value && offlineQueue.value.length && !syncingOffline.value) {
    void syncOfflineQueue()
  }
}

/* ------------------------------ 提交扫码（连续 / P0 / 新增确认） ------------------------------ */

async function submitEntryFlow(raw: string, source: FlowSource): Promise<boolean> {
  const mode: ModeKey = isP0.value ? 'p0' : 'continuous'
  let session: ScanSession | null
  if (mode === 'p0') {
    if (!sampleType.value) {
      setFlowError(source, '请先选择 P0 样本类型')
      return false
    }
    session =
      sessions.p0 && !sessions.p0.finished_at && sessions.p0.p0_batch_id === p0BatchId.value
        ? sessions.p0
        : await ensureP0Session()
    if (!session) {
      setFlowError(source, p0SessionError.value || p0InitError.value || 'P0 扫码会话未就绪，请重试')
      return false
    }
  } else {
    if (!targetLevel.value) {
      setFlowError(source, '请先选择录入位置')
      return false
    }
    // 离线：直接把本次扫码写入本机队列（无需先建立服务端会话）
    if (!online.value) {
      return enqueueOfflineRecord(raw, uuid(), source)
    }
    session = await ensureContinuousSession()
    if (!session) {
      if (!online.value) return enqueueOfflineRecord(raw, uuid(), source)
      setFlowError(source, sessionError.value || '扫码会话未就绪，请重试')
      return false
    }
  }

  const key = `${session.id}:${raw}`
  let clientUuid = pendingUuids.get(key)
  if (!clientUuid) {
    clientUuid = uuid()
    pendingUuids.set(key, clientUuid)
  }
  let response: ScanEntryResponse
  try {
    response = await submitScanEntry({
      session_id: session.id,
      client_uuid: clientUuid,
      raw_barcode: raw,
      p0_sample_type: mode === 'p0' ? sampleType.value : null,
    })
    pendingUuids.delete(key)
  } catch (err) {
    // 提交时网络中断/断网：保留同一 client_uuid 入队；服务端若已处理，恢复后重发会幂等返回原结果
    if (mode === 'continuous' && (isNetworkError(err) || !online.value)) {
      return enqueueOfflineRecord(raw, clientUuid, source)
    }
    if (err instanceof ApiError && err.status >= 400 && err.status < 500) pendingUuids.delete(key)
    throw err
  }

  const record = makeRecord(response, mode, raw, clientUuid, mode === 'p0' ? sampleType.value : null)
  recordsByMode[mode].unshift(record)
  session.scanned_count = (session.scanned_count ?? 0) + 1

  if (source === 'manual') {
    manualOpen.value = false
    manualValue.value = ''
    manualError.value = ''
  }

  if (mode === 'p0') {
    void refreshP0Batch(true)
    if (response.duplicate) openDuplicateP0(response.edition, record, response.p0_sample)
  } else if (response.duplicate) {
    openDuplicateNormal(response.edition, record)
  }

  if (response.serial_barcode) {
    scanNotice.value = {
      tone: 'info',
      message: response.duplicate
        ? '期刊/杂志条码（977）：书库已有记录，不自动联网查询；可在详情页手动完善刊名、期号、封面等资料。'
        : '期刊/杂志条码（977）：已入库但未自动联网查询；请在详情页手动完善刊名、期号、封面等资料。',
    }
    showToast(response.duplicate ? '已收藏的期刊条码（不自动查询）' : '已入库（期刊条码，不自动查询资料）', 'info', 3600)
  } else if (response.budget_paused) {
    scanNotice.value = {
      tone: 'warn',
      message: '首次建库预算已用尽：已入库但未开始资料查询；可在「我的」中提高预算后，到详情页重新获取资料。',
    }
    showToast('已入库；预算已用尽，暂未开始查询', 'info', 3600)
  }

  if (response.job && (response.job.status === 'queued' || response.job.status === 'running')) {
    kickPolling()
  } else if (response.job && isTerminal(response.job.status)) {
    void hydrateRecord(record)
  } else if (mode === 'p0') {
    kickPolling()
  }
  if (mode === 'p0') ensurePolling(1400)
  return true
}

async function confirmAddBook(): Promise<void> {
  if (addConfirmBusy.value) return
  const raw = addConfirmRaw.value
  if (!raw) return
  if (!targetLevel.value) {
    addConfirmError.value = '请先选择录入位置'
    return
  }
  addConfirmBusy.value = true
  addConfirmError.value = ''
  try {
    const session = await ensureAddSession()
    if (!session) {
      addConfirmError.value = addSessionError.value || '扫码会话未就绪，请稍后重试'
      return
    }
    const key = `${session.id}:${raw}`
    let clientUuid = pendingUuids.get(key)
    if (!clientUuid) {
      clientUuid = uuid()
      pendingUuids.set(key, clientUuid)
    }
    let response: ScanEntryResponse
    try {
      response = await submitScanEntry({
        session_id: session.id,
        client_uuid: clientUuid,
        raw_barcode: raw,
      })
      pendingUuids.delete(key)
    } catch (err) {
      if (err instanceof ApiError && err.status >= 400 && err.status < 500) pendingUuids.delete(key)
      throw err
    }
    const record = makeRecord(response, 'add', raw, clientUuid, null)
    recordsByMode.add.unshift(record)
    session.scanned_count = (session.scanned_count ?? 0) + 1
    addConfirmOpen.value = false
    addConfirmRaw.value = ''
    addConfirmResult.value = null
    addConfirmError.value = ''
    playScanFeedback()
    if (response.serial_barcode) {
      scanNotice.value = {
        tone: 'info',
        message: '期刊/杂志条码（977）：已入库但未自动联网查询；请在详情页手动完善刊名、期号、封面等资料。',
      }
      showToast('已入库（期刊条码，不自动查询资料）', 'info', 3600)
    } else if (response.budget_paused) {
      scanNotice.value = {
        tone: 'warn',
        message: '首次建库预算已用尽：已入库但未开始资料查询；可在「我的」中提高预算后，到详情页重新获取资料。',
      }
      showToast('已入库；预算已用尽，暂未开始查询', 'info', 3600)
    } else {
      showToast(`已入库到 ${targetLevel.value}，资料查询已开始`, 'success')
    }
    if (response.duplicate) openDuplicateNormal(response.edition, record)
    if (response.job && (response.job.status === 'queued' || response.job.status === 'running')) {
      kickPolling()
    } else if (response.job && isTerminal(response.job.status)) {
      void hydrateRecord(record)
    }
  } catch (err) {
    addConfirmError.value = errorMessageOf(err, '录入失败，请稍后重试')
  } finally {
    addConfirmBusy.value = false
  }
}

/* ------------------------------ 重复面板 / 新增复本 ------------------------------ */

function resetDuplicateVolumeForm(): void {
  duplicateVolumeLabel.value = ''
  duplicateVolumeIndex.value = ''
  duplicateVolumeTotal.value = ''
  duplicateVolumeError.value = ''
  duplicateVolumeBusy.value = false
}

function openDuplicateFromCheck(check: ScanCheckResult, raw: string): void {
  const edition = check.editions?.[0] ?? null
  if (!edition) {
    showToast(check.message || '书库中已有记录，请到书库查看', 'info')
    return
  }
  duplicateKind.value = 'normal'
  duplicateEdition.value = edition
  duplicateSample.value = null
  duplicateOtherVersions.value = [...(check.other_versions ?? []), ...(check.editions ?? []).slice(1)]
  duplicateMessage.value = check.message || ''
  duplicateRecordKey.value = null
  duplicateRaw.value = raw || edition.isbn13 || ''
  duplicateError.value = ''
  duplicateCopyBusy.value = false
  resetDuplicateVolumeForm()
  resetSameIsbnChoices()
  duplicateOpen.value = true
  void loadSameIsbnEditions(edition, 'normal')
}

function openDuplicateNormal(edition: EditionDetail | null, record: ScanRecord | null): void {
  if (!edition) {
    showToast('已收藏此版本', 'info')
    return
  }
  duplicateKind.value = 'normal'
  duplicateEdition.value = edition
  duplicateSample.value = null
  duplicateOtherVersions.value = []
  duplicateMessage.value = ''
  duplicateRecordKey.value = record?.key ?? null
  duplicateRaw.value = record?.rawBarcode ?? edition.isbn13 ?? ''
  duplicateError.value = ''
  duplicateCopyBusy.value = false
  resetDuplicateVolumeForm()
  resetSameIsbnChoices()
  duplicateOpen.value = true
  void loadSameIsbnEditions(edition, 'normal')
}

function openDuplicateP0(
  edition: EditionDetail | null,
  record: ScanRecord | null,
  sample: P0SampleListItem | null,
): void {
  duplicateKind.value = 'p0'
  duplicateEdition.value = edition
  duplicateSample.value = sample
  duplicateOtherVersions.value = []
  duplicateMessage.value = ''
  duplicateRecordKey.value = record?.key ?? null
  duplicateRaw.value = record?.rawBarcode ?? edition?.isbn13 ?? ''
  duplicateError.value = ''
  duplicateCopyBusy.value = false
  resetDuplicateVolumeForm()
  resetSameIsbnChoices()
  duplicateOpen.value = true
}

function goDuplicateDetail(): void {
  const edition = duplicateEdition.value
  duplicateOpen.value = false
  if (edition) void router.push(`/books/${edition.id}`)
}

function goP0SampleFromDuplicate(): void {
  const sampleId = duplicateTargetSampleId.value
  duplicateOpen.value = false
  if (sampleId) void router.push({ path: '/p0', query: { sample: sampleId } })
  else void router.push('/p0')
}

async function addCopyFromDuplicate(): Promise<void> {
  const edition = duplicateEdition.value
  if (!edition || duplicateCopyBusy.value) return
  if (!targetLevel.value) {
    duplicateError.value = '请先选择录入位置：关闭面板后点击上方层位选择，再重新操作。'
    return
  }
  duplicateCopyBusy.value = true
  duplicateError.value = ''
  try {
    const mode = isP0.value ? 'p0' : activeNormalTab.value
    let session: ScanSession | null = null
    if (mode === 'continuous') {
      session = await ensureContinuousSession()
      if (!session) throw new Error(sessionError.value || '扫码会话未就绪，请稍后重试')
    } else if (mode === 'add') {
      session = await ensureAddSession()
      if (!session) throw new Error(addSessionError.value || '扫码会话未就绪，请稍后重试')
    }
    const response = await addCopy(edition.id, {
      client_uuid: uuid(),
      shelf_level_code: targetLevel.value,
      volume_label: null,
      scan_session_id: session?.id ?? null,
    })
    if (duplicateRecordKey.value) {
      const record = findRecord(duplicateRecordKey.value)
      if (record) {
        record.copyId = response.copy.id
        record.copyAdded = true
        record.editionId = response.edition.id
        record.title = response.edition.title || record.title
        record.infoStatus = response.edition.info_status
        record.coverUrl = response.edition.cover_url ?? record.coverUrl
      }
    } else {
      const localUuid = uuid()
      const record: ScanRecord = {
        key: localUuid,
        clientUuid: localUuid,
        rawBarcode: duplicateRaw.value || response.edition.isbn13 || '',
        isbn13: response.edition.isbn13,
        title: response.edition.title || edition.title || '',
        authors: response.edition.authors ?? [],
        editionStatement: response.edition.edition_statement,
        coverUrl: response.edition.cover_url,
        categoryL1: response.edition.category_l1,
        editionId: response.edition.id,
        copyId: response.copy.id,
        p0SampleId: null,
        jobId: null,
        infoStatus: response.edition.info_status,
        p0Status: null,
        jobStatus: null,
        jobError: null,
        result: 'duplicate',
        duplicate: true,
        copyAdded: true,
        entryId: null,
        scannedAt: new Date().toISOString(),
        sampleType: null,
        budgetPaused: false,
      }
      recordsByMode.add.unshift(record)
    }
    duplicateOpen.value = false
    showToast(`已新增一本复本到 ${targetLevel.value}（目标分册：${editionVolumeSeqText(edition)}）`, 'success')
  } catch (err) {
    duplicateError.value = errorMessageOf(err, '新增复本失败，请稍后重试')
  } finally {
    duplicateCopyBusy.value = false
  }
}

/* ------------------------------ 分册独立书目：扫码重复面板「新增分册」 ------------------------------ */

function sanitizeDuplicateVolumeNumber(field: 'index' | 'total', event: Event): void {
  const input = event.target as HTMLInputElement
  const cleaned = input.value.replace(/\D/g, '').slice(0, 2)
  input.value = cleaned
  if (field === 'index') duplicateVolumeIndex.value = cleaned
  else duplicateVolumeTotal.value = cleaned
  duplicateVolumeError.value = ''
}

function validateDuplicateVolumeNumber(raw: string, label: string): string {
  const text = raw.trim()
  if (!text) return ''
  if (!/^\d{1,2}$/.test(text)) return `${label}须为 1–99 的整数`
  const value = Number(text)
  if (value < 1 || value > 99) return `${label}须为 1–99 的整数`
  return ''
}

async function createVolumeFromDuplicate(): Promise<void> {
  const edition = duplicateEdition.value
  if (!edition || duplicateVolumeBusy.value || duplicateCopyBusy.value) return
  duplicateVolumeError.value = ''
  if (edition.can_volume_create === false) {
    duplicateVolumeError.value =
      edition.volume_create_block_reason || '当前状态不能新增分册（如关联 P0 冻结样本或资料查询中）。'
    return
  }
  if (!targetLevel.value) {
    duplicateVolumeError.value = '请先选择分册入库的目标层：关闭面板后在上方选择录入位置，再重新操作。'
    return
  }
  const label = duplicateVolumeLabel.value.trim()
  if (!label) {
    duplicateVolumeError.value = '请填写分册标签（如 上册 / 下册 / 第2册）'
    return
  }
  if (label.length > 64) {
    duplicateVolumeError.value = '分册标签不能超过 64 个字'
    return
  }
  const numError =
    validateDuplicateVolumeNumber(duplicateVolumeIndex.value, '分册序号') ||
    validateDuplicateVolumeNumber(duplicateVolumeTotal.value, '分册总数')
  if (numError) {
    duplicateVolumeError.value = numError
    return
  }
  const index = duplicateVolumeIndex.value.trim() ? Number(duplicateVolumeIndex.value.trim()) : null
  const total = duplicateVolumeTotal.value.trim() ? Number(duplicateVolumeTotal.value.trim()) : null
  if (index !== null && total !== null && index > total) {
    duplicateVolumeError.value = `分册序号（${index}）不能大于分册总数（${total}）`
    return
  }
  duplicateVolumeBusy.value = true
  try {
    const payload: CreateEditionVolumePayload = {
      volume_label: label,
      shelf_level_code: targetLevel.value,
    }
    if (index !== null) payload.volume_index = index
    if (total !== null) payload.volume_total = total
    const response = await createEditionVolume(edition.id, payload)
    const newTitle = response.edition?.title || edition.title || '新分册'
    const newLabel = response.edition?.volume_label || label
    const dest = targetLevel.value
    duplicateOpen.value = false
    resetDuplicateVolumeForm()
    // 注意：这是“新增独立分册书目”，不是“新增一本复本”；不改写本次扫码记录的 copyAdded / 状态。
    showToast(
      `${response.message || `已新增分册《${newTitle}》`}（${newLabel}）已入库到 ${dest}（源分册：${editionVolumeSeqText(edition)}）；独立书目可在书库中继续编辑题名/封面/电子书`,
      'success',
    )
    // 层位册数已变化，后台刷新书架/层位计数，供后续选择层位时显示准确数值。
    void ensureShelves(true).catch(() => undefined)
  } catch (err) {
    duplicateVolumeError.value = errorMessageOf(err, '新增分册失败，请稍后重试')
    if (err instanceof ApiError && ['P0_FROZEN', 'ACTIVE_JOB'].includes(err.code)) {
      // 状态可能已变化（如查询被重新触发）：刷新重复书目字段，更新禁用原因。
      void getEdition(edition.id)
        .then((fresh) => {
          if (duplicateEdition.value?.id === fresh.id) duplicateEdition.value = fresh
        })
        .catch(() => undefined)
    }
  } finally {
    duplicateVolumeBusy.value = false
  }
}

/* ------------------------------ 快速查重 ------------------------------ */

async function quickFlow(raw: string, source: FlowSource): Promise<boolean> {
  quickResult.value = null
  const result = await scanCheck(raw)
  if (!result.valid) {
    setFlowError(source, result.error?.message || '无法识别为有效的图书 ISBN')
    return false
  }
  quickResult.value = result
  quickRaw.value = raw
  if (source === 'manual') {
    manualOpen.value = false
    manualValue.value = ''
    manualError.value = ''
  }
  return true
}

function quickContinue(): void {
  quickResult.value = null
  quickRaw.value = ''
  scanNotice.value = null
}

function viewQuickEdition(id: number): void {
  void router.push(`/books/${id}`)
}

async function quickGoAdd(): Promise<void> {
  const raw = (quickRaw.value || quickResult.value?.isbn13 || '').trim()
  if (!raw || busy.value) return
  quickResult.value = null
  await activateTab('add')
  if (shelvesError.value || !targetLevel.value) {
    showToast('书架加载失败，无法选择录入位置，请重试', 'error')
    return
  }
  await processCode(raw, 'camera')
}

async function addPrecheckFlow(raw: string, source: FlowSource): Promise<boolean> {
  const check = await scanCheck(raw)
  if (!check.valid) {
    setFlowError(source, check.error?.message || '无法识别为有效的图书 ISBN')
    return false
  }
  if (source === 'manual') {
    manualOpen.value = false
    manualValue.value = ''
    manualError.value = ''
  }
  if (check.exists && check.editions?.length) {
    openDuplicateFromCheck(check, raw)
    return true
  }
  if (check.exists) {
    setFlowError(source, check.message || '书库中已有记录，但未返回版本信息，请到书库查看')
    return false
  }
  addConfirmRaw.value = raw
  addConfirmResult.value = check
  addConfirmError.value = ''
  addConfirmOpen.value = true
  return true
}

/* ------------------------------ 撤销 / 完成封存 ------------------------------ */

async function undoLast(): Promise<void> {
  if (undoBusy.value || busy.value) return
  if (!isP0.value && activeNormalTab.value === 'quick') return
  const mode: ModeKey = isP0.value ? 'p0' : activeNormalTab.value === 'add' ? 'add' : 'continuous'
  const session = sessions[mode]
  const list = recordsByMode[mode]
  if (!session || !list.length || list[0].entryId == null) return
  if (mode === 'p0' && list[0].duplicate) return
  if (list[0].copyAdded) return
  undoBusy.value = true
  try {
    const response = await undoScan(session.id)
    list.shift()
    session.scanned_count = Math.max(0, (session.scanned_count ?? 1) - 1)
    showToast(response.message || '已撤销上一本', 'success')
    scanNotice.value = null
    if (mode === 'p0') {
      void refreshP0Batch(true)
      ensurePolling(1200)
    }
  } catch (err) {
    toastError(err, '撤销失败，请稍后重试')
  } finally {
    undoBusy.value = false
  }
}

function openFinish(): void {
  if (!canFinish.value || busy.value) return
  finishMode.value = isP0.value ? 'p0' : activeNormalTab.value === 'add' ? 'add' : 'continuous'
  finishResult.value = null
  finishRecordsCount.value = records.value.length
  finishNextLevel.value = nextLevelDefault(targetLevel.value)
  finishError.value = ''
  finishBusy.value = false
  finishOpen.value = true
}

async function confirmFinish(): Promise<void> {
  if (finishBusy.value) return
  const mode = finishMode.value
  const session = sessions[mode]
  if (!session) {
    finishError.value = '当前没有可封存的扫码会话'
    return
  }
  finishBusy.value = true
  finishError.value = ''
  try {
    const response = await finishScan(session.id)
    sessions[mode] = {
      ...session,
      finished_at: response.session.finished_at ?? new Date().toISOString(),
      scanned_count: response.session.scanned_count ?? session.scanned_count,
    }
    if (mode === 'p0') {
      recordsByMode.p0 = []
      sessions.p0 = null
      finishOpen.value = false
      finishResult.value = null
      showToast(`P0 扫码已封存（${response.summary.scanned_count} 条），返回 P0 验证页`, 'success')
      await router.push('/p0')
      return
    }
    recordsByMode[mode] = []
    sessions[mode] = null
    finishResult.value = response
    if (mode === 'continuous') {
      finishNextLevel.value = nextLevelDefault(targetLevel.value)
    }
  } catch (err) {
    finishError.value = errorMessageOf(err, '封存失败，请稍后重试')
    if (err instanceof ApiError && err.status === 409) showToast(finishError.value, 'error')
  } finally {
    finishBusy.value = false
  }
}

function closeFinish(): void {
  if (finishBusy.value) return
  const sealed = Boolean(finishResult.value)
  finishOpen.value = false
  finishError.value = ''
  finishResult.value = null
  if (sealed && !isP0.value && activeNormalTab.value === 'continuous' && !sessions.continuous) {
    void ensureContinuousSession()
  }
}

async function continueNextLevel(): Promise<void> {
  if (finishBusy.value) return
  const mode = finishMode.value
  if (mode === 'p0') {
    closeFinish()
    return
  }
  const next = finishNextLevel.value || targetLevel.value
  finishBusy.value = true
  try {
    targetLevel.value = next
    setLastLevel(next)
    sessions[mode] = null
    recordsByMode[mode] = []
    finishOpen.value = false
    finishResult.value = null
    finishError.value = ''
    if (activeNormalTab.value === 'continuous') await ensureContinuousSession()
    syncNormalQuery()
    showToast(`已切换到 ${next}，继续录入`, 'success')
  } finally {
    finishBusy.value = false
  }
}

function endFinishToShelves(): void {
  if (finishBusy.value) return
  finishOpen.value = false
  finishResult.value = null
  finishError.value = ''
  void router.push('/shelves')
}

/* ------------------------------ 手动输入 / 识别入口 ------------------------------ */

function clearFlowError(source: FlowSource): void {
  if (source === 'manual') manualError.value = ''
  else if (source === 'fallback') fallbackError.value = ''
  else scanNotice.value = null
}

function setFlowError(source: FlowSource, message: string): void {
  if (source === 'manual') {
    manualError.value = message
  } else if (source === 'fallback') {
    fallbackError.value = message
  } else {
    scanNotice.value = { tone: 'danger', message }
    showToast(message, 'error')
  }
}

async function processCode(rawInput: string, source: FlowSource): Promise<boolean> {
  const raw = rawInput.trim()
  if (!raw) {
    setFlowError(source, '请输入 ISBN 或书背条码')
    return false
  }
  if (busy.value) return false
  clearFlowError(source)
  busy.value = true
  try {
    if (isP0.value) return await submitEntryFlow(raw, source)
    const tab = activeNormalTab.value
    if (tab === 'quick') return await quickFlow(raw, source)
    if (tab === 'add') return await addPrecheckFlow(raw, source)
    return await submitEntryFlow(raw, source)
  } catch (err) {
    if (err instanceof ApiError && err.status === 401) return false
    setFlowError(source, errorMessageOf(err, '操作失败，请稍后重试'))
    return false
  } finally {
    busy.value = false
  }
}

function openManual(): void {
  if (busy.value) return
  manualError.value = ''
  manualValue.value = ''
  manualOpen.value = true
  window.setTimeout(() => {
    manualInputRef.value?.focus()
  }, 220)
}

function closeManual(): void {
  if (busy.value) return
  manualOpen.value = false
  manualError.value = ''
}

async function submitManual(): Promise<void> {
  if (busy.value) return
  const raw = manualValue.value.trim()
  if (!raw) {
    manualError.value = '请输入 ISBN 或书背条码'
    return
  }
  manualError.value = ''
  const ok = await processCode(raw, 'manual')
  if (ok) playScanFeedback()
}

async function handleFallbackManual(raw: string): Promise<void> {
  if (busy.value) return
  fallbackError.value = ''
  const ok = await processCode(raw, 'fallback')
  if (ok) playScanFeedback()
}

function handleDetectedCode(code: string): void {
  if (busy.value || anySheetOpen.value) return
  playScanFeedback()
  void processCode(code, 'camera')
}

/* ------------------------------ 路由 / 生命周期 ------------------------------ */

watch(
  () => route.query.mode,
  (mode) => {
    const value = typeof mode === 'string' ? mode : ''
    if (value === 'p0') {
      if (isP0.value) return
      isP0.value = true
      scanNotice.value = null
      fallbackError.value = ''
      manualOpen.value = false
      duplicateOpen.value = false
      addConfirmOpen.value = false
      finishOpen.value = false
      levelPickerOpen.value = false
      levelSwitchOpen.value = false
      void initP0()
      return
    }
    const nextTab: NormalTab = value === 'quick' || value === 'add' ? value : 'continuous'
    if (isP0.value) {
      isP0.value = false
      scanNotice.value = null
      fallbackError.value = ''
      void activateTab(nextTab, false)
    } else if (nextTab !== activeNormalTab.value) {
      scanNotice.value = null
      fallbackError.value = ''
      void activateTab(nextTab, false)
    }
  },
)

onMounted(() => {
  window.addEventListener('pointerdown', primeAudio, { passive: true })
  window.addEventListener('online', handleOnline)
  window.addEventListener('offline', handleOffline)
  document.addEventListener('visibilitychange', handleVisibilityChange)
  online.value = typeof navigator === 'undefined' ? true : navigator.onLine
  restorePendingRecords()
  if (isP0.value) void initP0()
  else void activateTab(activeNormalTab.value, true)
  // 启动后若已有待同步记录且在线，稍后自动同步（等待激活/登录态与架位就绪）
  offlineSyncTimer = window.setTimeout(() => {
    refreshOfflineQueue()
    if (online.value && offlineQueue.value.length) void syncOfflineQueue()
  }, 900)
})

onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', primeAudio)
  window.removeEventListener('online', handleOnline)
  window.removeEventListener('offline', handleOffline)
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  if (offlineSyncTimer) window.clearTimeout(offlineSyncTimer)
  stopPolling()
})
</script>

<template>
  <div class="page page--scan">
    <PageHeader
      :title="isP0 ? 'P0 验证扫码' : '扫码'"
      :back="isP0 ? '/p0' : false"
      :fallback="isP0 ? '/p0' : '/'"
    >
      <template #right>
        <button
          type="button"
          class="btn btn--ghost btn--sm manual-btn"
          :disabled="busy"
          aria-label="手动输入 ISBN"
          @click="openManual"
        >
          <Icon name="key" :size="17" />手动输入
        </button>
      </template>
    </PageHeader>

    <!-- P0 模式：批次 / 样本类型 / 进度 -->
    <section v-if="isP0" class="p0-scan" aria-label="P0 验证扫码">
      <div class="p0-scan__head">
        <div class="p0-scan__title">
          <span class="p0-scan__icon"><Icon name="shield" :size="18" /></span>
          <div class="p0-scan__title-text">
            <h2>P0 验证扫码</h2>
            <p>{{ p0Batch?.batch.name || 'V1.0 P0 真实验证' }}</p>
          </div>
        </div>
        <span v-if="p0Batch" class="p0-scan__count">
          <b class="mono">{{ p0Verified }}</b><span class="mono"> / {{ p0TargetTotal }}</span> 已核对
        </span>
      </div>

      <template v-if="p0InitError">
        <div class="notice notice--danger" style="margin-top: 10px" role="alert">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            {{ p0InitError }}
            <button type="button" class="link link-btn" @click="retryP0">重新加载</button>
          </div>
        </div>
      </template>
      <template v-else>
        <div class="progress p0-scan__progress" role="progressbar" :aria-valuenow="p0Verified" aria-valuemin="0" :aria-valuemax="p0TargetTotal" aria-label="P0 已核对进度">
          <i :style="{ width: `${p0Percent}%` }" />
        </div>
        <div class="p0-scan__meta">
          <span>已核对 {{ p0Verified }}/{{ p0TargetTotal }}</span>
          <span>已录入 {{ p0Scanned }}/{{ p0TargetTotal }}</span>
          <span>待查询 {{ p0Pending }}</span>
          <span>样本不占架位</span>
        </div>

        <div class="p0-scan__type-row">
          <label for="p0-sample-type" class="p0-scan__type-label">样本类型</label>
          <select
            id="p0-sample-type"
            v-model="sampleType"
            class="form-select p0-scan__select"
            :disabled="!p0Batch || busy || p0InitLoading"
            @change="onSampleTypeChange"
          >
            <option v-if="!p0TypeOptions.length" value="">加载中…</option>
            <option v-for="type in p0TypeOptions" :key="type.key" :value="type.key">
              {{ type.label }}（已扫 {{ type.scanned }}/{{ type.target }}）
            </option>
          </select>
        </div>
        <p v-if="selectedType" class="p0-scan__type-hint">
          本类已核对 {{ selectedType.verified }}/{{ selectedType.target }}。同一 ISBN 只保留一条样本；核对、删除与结论在 P0 页面完成。
        </p>

        <div v-if="p0SessionError" class="notice notice--danger" style="margin-top: 8px" role="alert">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            {{ p0SessionError }}
            <button type="button" class="link link-btn" @click="retryP0">重试创建会话</button>
          </div>
        </div>
        <p v-if="!p0Batch && p0InitLoading" class="hint" style="margin-top: 10px">正在读取 P0 批次与样本进度…</p>
      </template>
    </section>

    <!-- 普通模式：三模式切换 -->
    <template v-if="!isP0">
      <div class="seg scan-tabs" role="tablist" aria-label="扫码模式">
        <button
          v-for="tab in NORMAL_TABS"
          :key="tab.value"
          type="button"
          role="tab"
          class="seg__item"
          :class="{ 'is-active': activeNormalTab === tab.value }"
          :aria-selected="activeNormalTab === tab.value"
          :disabled="busy"
          @click="onTabClick(tab.value)"
        >
          {{ tab.label }}
        </button>
      </div>

      <div class="scan-target-row">
        <template v-if="activeNormalTab === 'quick'">
          <span class="scan-target-row__title">查询工作室藏书</span>
          <span class="hint">单本扫描 · 不产生费用</span>
        </template>
        <template v-else>
          <button
            type="button"
            class="target-btn"
            :disabled="busy || shelvesLoading"
            aria-label="选择录入位置"
            @click="openLevelPicker"
          >
            <span class="target-btn__label">录入到</span>
            <b class="target-btn__code mono">{{ targetLevel || '选择层位' }}</b>
            <Icon name="down" :size="15" />
          </button>
          <span class="hint">
            {{ activeNormalTab === 'add' ? '先查重，未收藏时确认位置后入库' : `本次已扫 ${records.length} 册` }}
          </span>
        </template>
      </div>

      <!-- 无 ISBN 图书入口：不经过扫码/查重，直接手动填写书目并入库 -->
      <div class="no-isbn-entry">
        <span class="no-isbn-entry__label"><Icon name="image" :size="15" />没有 ISBN 的书？</span>
        <button type="button" class="link link-btn no-isbn-entry__btn" @click="manualBookOpen = true">
          <Icon name="plus" :size="15" />手动录入书籍信息
        </button>
      </div>
    </template>

    <div class="scan-layout">
      <div class="scan-main">
        <!-- 行内提示 -->
        <div
          v-if="scanNotice"
          class="notice scan-notice"
          :class="
            scanNotice.tone === 'danger'
              ? 'notice--danger'
              : scanNotice.tone === 'warn'
                ? 'notice--warn'
                : 'notice--mist'
          "
          role="alert"
        >
          <Icon
            :name="scanNotice.tone === 'info' ? 'info' : 'alert'"
            :size="16"
            class="notice__icon"
          />
          <div class="notice__body">{{ scanNotice.message }}</div>
          <button
            type="button"
            class="notice__close"
            aria-label="关闭提示"
            @click="scanNotice = null"
          >
            <Icon name="close" :size="14" />
          </button>
        </div>

        <!-- V1.1 离线扫码队列提示（仅普通模式；P0 不走离线队列） -->
        <div
          v-if="!isP0 && (!online || offlineQueue.length > 0 || syncingOffline || offlineSyncMessage)"
          class="notice scan-notice offline-notice"
          :class="!online || offlineQueue.length > 0 ? 'notice--warn' : 'notice--mist'"
          role="status"
          data-offline-banner
        >
          <Icon name="cloud" :size="16" class="notice__icon" />
          <div class="notice__body">
            <template v-if="!online">
              当前离线：连续扫码（相机或右上角“手动输入”）会先保存到本机离线队列，恢复网络后自动同步；<b>同一条记录不会重复入库</b>。
              <template v-if="offlineQueue.length"> 现有 <b data-offline-count>{{ offlineQueue.length }}</b> 条待同步。</template>
            </template>
            <template v-else-if="syncingOffline">
              正在同步离线扫码记录…<template v-if="offlineQueue.length"> 剩余 {{ offlineQueue.length }} 条</template>
            </template>
            <template v-else-if="offlineQueue.length">
              有 <b data-offline-count>{{ offlineQueue.length }}</b> 条离线扫码记录待同步。
              <template v-if="offlineSyncMessage"> {{ offlineSyncMessage }}</template>
            </template>
            <template v-else>{{ offlineSyncMessage }}</template>
          </div>
          <button
            v-if="online && offlineQueue.length > 0 && !syncingOffline"
            type="button"
            class="btn btn--outline btn--sm"
            data-offline-sync
            @click="syncOfflineQueue(true)"
          >
            <Icon name="refresh" :size="14" />立即同步
          </button>
          <button
            v-if="offlineSyncMessage && online && !offlineQueue.length"
            type="button"
            class="notice__close"
            aria-label="关闭同步提示"
            @click="offlineSyncMessage = ''"
          >
            <Icon name="close" :size="14" />
          </button>
        </div>

        <div
          v-if="!isP0 && shelvesError && activeNormalTab !== 'quick'"
          class="notice notice--warn scan-notice"
          role="alert"
        >
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            书架加载失败，暂时无法选择录入位置。{{ shelvesError }}
            <button type="button" class="link link-btn" @click="retryNormalSetup">重新加载</button>
          </div>
        </div>

        <div
          v-if="!isP0 && activeNormalTab === 'continuous' && sessionError"
          class="notice notice--danger scan-notice"
          role="alert"
        >
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            {{ sessionError }}
            <button type="button" class="link link-btn" @click="retryNormalSetup">重试创建会话</button>
          </div>
        </div>

        <!-- 摄像头 / 回退手动输入 -->
        <ScannerCamera
          :can-emit="canEmit"
          :paused-hint="pausedHint"
          :manual-label="fallbackManualLabel"
          :manual-placeholder="'输入书背 ISBN / 期刊条码，如 9787117363310 或 977…'"
          :manual-hint="manualModeHint"
          :manual-busy="busy"
          :manual-error="fallbackError"
          @detect="handleDetectedCode"
          @manual="handleFallbackManual"
        />

        <!-- 操作条 -->
        <div class="scan-actions">
          <span class="scan-actions__hint">
            <Icon name="sound" :size="14" />
            <span>{{ actionHint }}</span>
          </span>
          <button
            v-if="canFinish"
            type="button"
            class="btn btn--outline btn--sm scan-finish-btn"
            :disabled="busy || undoBusy || finishBusy"
            @click="openFinish"
          >
            <Icon name="check" :size="15" />{{ finishButtonLabel }}
          </button>
        </div>
      </div>

      <aside class="scan-side">
        <!-- 快速查重结果 -->
        <section v-if="!isP0 && activeNormalTab === 'quick'" class="panel-card quick-panel" aria-label="查重结果">
          <div class="panel-head">
            <div class="panel-head__title">
              <h3 class="section-title">查重结果</h3>
              <span v-if="quickBusy" class="spinner spinner--sm" aria-hidden="true" />
            </div>
            <StatusPill
              v-if="quickResult?.valid"
              :label="quickStatusLabel"
              :tone="quickStatusTone"
              :dot="true"
            />
          </div>

          <div v-if="quickBusy && !quickResult" class="loading-block" style="padding: 30px 8px">
            <span class="spinner" aria-hidden="true" />正在查询本地书库…
          </div>

          <template v-else-if="quickResult && quickResult.valid && quickResult.exists && quickPrimary">
            <div class="quick-book">
              <div class="quick-book__cover">
                <BookCover :book="quickPrimary" />
              </div>
              <div class="quick-book__main">
                <h4 class="quick-book__title">{{ quickPrimary.title || '书名待补充' }}</h4>
                <p class="quick-book__meta-line">
                  {{ [quickPrimary.edition_statement, formatAuthors(quickPrimary.authors)].filter(Boolean).join(' · ') }}
                </p>
                <p class="quick-book__meta-line">{{ quickPrimary.publisher || '出版社待补充' }}</p>
                <span class="tag tag--outline mono" style="margin-top: 6px">{{ quickPrimary.isbn13 }}</span>
              </div>
            </div>

            <div class="notice notice--green" style="margin-top: 12px">
              <Icon name="checkCircle" :size="16" class="notice__icon" />
              <div class="notice__body">{{ quickResult.message }}</div>
            </div>

            <div class="info-list quick-info">
              <div class="info-row">
                <span class="info-row__label">收藏状态</span>
                <span class="info-row__value">{{ quickStatusText }}</span>
              </div>
              <div class="info-row">
                <span class="info-row__label">所在位置</span>
                <span class="info-row__value">{{ quickLocationText }}</span>
              </div>
              <div class="info-row">
                <span class="info-row__label">电子版</span>
                <span class="info-row__value">{{ quickEbookText }}</span>
              </div>
              <div class="info-row">
                <span class="info-row__label">其他版本</span>
                <span class="info-row__value">
                  {{ quickOtherEditions.length ? `${quickOtherEditions.length} 个` : '暂无记录（V1.1 补全）' }}
                </span>
              </div>
            </div>

            <div v-if="quickOtherEditions.length" class="quick-others">
              <h4 class="quick-others__title">同名其他版本</h4>
              <button
                v-for="other in quickOtherEditions"
                :key="other.id"
                type="button"
                class="quick-other"
                @click="viewQuickEdition(other.id)"
              >
                <span class="quick-other__main">
                  <b class="clamp-1">{{ other.title || '书名待补充' }}</b>
                  <small>{{ other.edition_statement || '版次待补充' }} · {{ formatAuthors(other.authors) }}</small>
                </span>
                <Icon name="go" :size="14" />
              </button>
            </div>

            <div class="quick-actions">
              <button type="button" class="btn btn--primary btn--sm" @click="viewQuickEdition(quickPrimary.id)">
                <Icon name="lib" :size="15" />查看馆藏
              </button>
              <button
                v-if="quickResult.on_shelf_count === 0"
                type="button"
                class="btn btn--outline btn--sm"
                @click="quickGoAdd"
              >
                <Icon name="plus" :size="15" />重新入库
              </button>
              <button type="button" class="btn btn--ghost btn--sm" @click="quickContinue">继续扫描</button>
            </div>
            <p class="quick-foot-hint">
              {{ quickResult.on_shelf_count === 0 ? '当前无在架实体册，可重新入库并选择上架位置。' : '已收藏的版本如需再入一本，请在“新增图书”或连续录入中扫描后选择“新增一本复本”。' }}
            </p>
          </template>

          <template v-else-if="quickResult && quickResult.valid && quickResult.exists && !quickPrimary">
            <div class="notice notice--mist" style="margin-top: 4px">
              <Icon name="info" :size="16" class="notice__icon" />
              <div class="notice__body">{{ quickResult.message || '书库中已有记录，但未返回版本信息。' }}</div>
            </div>
            <div class="quick-actions">
              <button type="button" class="btn btn--outline btn--sm" @click="quickContinue">继续扫描</button>
            </div>
          </template>

          <template v-else-if="quickResult && quickResult.valid">
            <div class="inline-empty quick-empty">
              <span class="empty__icon"><Icon name="search" :size="22" /></span>
              <p class="inline-empty__title">工作室未收藏此书</p>
              <p class="inline-empty__desc">
                {{ quickResult.message || '本地书库没有匹配记录。' }} 查重不会自动调用 AI，也不会创建记录。
              </p>
            </div>
            <div class="quick-actions">
              <button type="button" class="btn btn--primary btn--sm" @click="quickGoAdd">
                <Icon name="plus" :size="15" />录入为新书
              </button>
              <button type="button" class="btn btn--outline btn--sm" @click="quickContinue">继续扫描</button>
            </div>
            <p class="quick-foot-hint">“录入为新书”会先校验 ISBN，再确认上架位置后入库并开始联网查询资料。</p>
          </template>

          <div v-else class="inline-empty quick-empty">
            <span class="empty__icon"><Icon name="scan" :size="22" /></span>
            <p class="inline-empty__title">对准书背条码开始查重</p>
            <p class="inline-empty__desc">识别后立即显示是否收藏、所在架号与电子版情况；也可点击右上角“手动输入”输入 ISBN。</p>
          </div>

          <p class="panel-foot-hint">
            查重结果实时来自服务端书库，不创建记录、不产生费用；未命中时不会自动调用 AI。
          </p>
        </section>

        <!-- 本次记录 -->
        <section v-else class="panel-card records-panel" aria-label="本次记录">
          <div class="panel-head">
            <div class="panel-head__title">
              <h3 class="section-title">本次记录</h3>
              <span class="hint">{{ records.length }} 条</span>
            </div>
            <button
              v-if="canUndo"
              type="button"
              class="btn btn--ghost btn--xs undo-btn"
              :disabled="undoBusy || busy"
              @click="undoLast"
            >
              <span v-if="undoBusy" class="spinner spinner--sm" aria-hidden="true" />
              <Icon v-else name="swap" :size="13" />
              {{ undoBusy ? '撤销中…' : '撤销上一本' }}
            </button>
          </div>

          <div v-if="records.length" class="record-list">
            <component
              :is="isRecordClickable(record) ? 'button' : 'div'"
              v-for="record in records"
              :key="record.key"
              class="record-row"
              :class="{ 'is-clickable': isRecordClickable(record) }"
              :type="isRecordClickable(record) ? 'button' : undefined"
              @click="openRecord(record)"
            >
              <BookCover :book="recordCover(record)" small />
              <span class="record-row__main">
                <span class="record-row__title clamp-1">{{ recordTitle(record) }}</span>
                <span class="record-row__sub">
                  <span class="mono">{{ record.isbn13 || record.rawBarcode }}</span>
                  <template v-if="recordSub(record)"> · {{ recordSub(record) }}</template>
                </span>
              </span>
              <StatusPill
                :label="recordStatus(record).label"
                :tone="recordStatus(record).tone"
                :spinner="recordStatus(record).spinner"
                :dot="!recordStatus(record).spinner"
                :pulse="recordStatus(record).spinner"
              />
            </component>
          </div>

          <div v-else class="inline-empty records-empty">
            <span class="empty__icon"><Icon :name="isP0 ? 'shield' : 'scan'" :size="22" /></span>
            <p class="inline-empty__title">还没有扫描记录</p>
            <p class="inline-empty__desc">
              {{ isP0 ? '对准书背条码，或点击右上角“手动输入”添加 P0 样本。' : '对准书背条码开始录入，或点击右上角“手动输入”。识别成功后记录会出现在这里。' }}
            </p>
          </div>

          <p v-if="isP0" class="panel-foot-hint">
            P0 样本的查询结果会随轮询更新；点击“待核对”的记录可直达 P0 核对弹层。同一 ISBN 重复扫描只提示已有样本、不提供撤销；误扫请到 P0 页面删除。完成扫码后点击“完成 P0 扫码”封存并返回 P0 页面。
          </p>
          <p v-else-if="activeNormalTab === 'continuous'" class="panel-foot-hint">
            查询在后台进行，不阻塞继续扫码；仅最后一条尚未开始查询的记录可撤销。封存后请到详情页做移动、卖出等操作。
          </p>
          <p v-else class="panel-foot-hint">
            新增图书先校验 ISBN 并本地查重；未收藏时确认位置后入库，重复书目会弹出“已收藏此版本”面板。
          </p>
        </section>
      </aside>
    </div>

    <!-- 手动输入 -->
    <BaseSheet
      :open="manualOpen"
      title="手动输入 ISBN / 期刊条码"
      :subtitle="manualSubtitle"
      size="sm"
      :dismissible="!busy"
      @close="closeManual"
    >
      <form class="manual-form" novalidate @submit.prevent="submitManual">
        <label class="form-field">
          <span class="form-label">ISBN / 书背条码</span>
          <input
            ref="manualInputRef"
            v-model="manualValue"
            class="form-input mono manual-input"
            type="text"
            inputmode="text"
            autocapitalize="characters"
            autocomplete="off"
            spellcheck="false"
            placeholder="如 9787117363310、977…期刊条码 或 7117363310"
            :disabled="busy"
            aria-label="ISBN 或期刊条码"
          />
        </label>
        <p class="form-hint">{{ manualModeHint }}</p>
        <div v-if="manualError" class="form-error" role="alert" style="margin-top: 12px">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <span>{{ manualError }}</span>
        </div>
      </form>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="busy" @click="closeManual">取消</button>
        <button type="button" class="btn btn--primary" :disabled="busy" @click="submitManual">
          <span v-if="busy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ busy ? '处理中…' : manualSubmitLabel }}
        </button>
      </template>
    </BaseSheet>

    <!-- 选择录入位置 -->
    <BaseSheet
      :open="levelPickerOpen"
      title="选择录入位置"
      subtitle="新书追加到所选层末尾；可随时切换层位"
      size="md"
      @close="levelPickerOpen = false"
    >
      <div v-if="shelvesLoading && !allLevels.length" class="loading-block">
        <span class="spinner" aria-hidden="true" />正在加载书架…
      </div>
      <div v-else-if="shelvesError && !allLevels.length" class="empty" style="padding: 24px 12px">
        <p class="empty__title">书架加载失败</p>
        <p class="empty__desc">{{ shelvesError }}</p>
        <div class="empty__actions">
          <button type="button" class="btn btn--primary btn--sm" @click="retryNormalSetup">重新加载</button>
        </div>
      </div>
      <template v-else>
        <div class="level-grid">
          <button
            v-for="level in allLevels"
            :key="level.code"
            type="button"
            class="level-choice"
            :class="{ 'is-active': targetLevel === level.code }"
            :disabled="busy"
            @click="chooseLevel(level.code)"
          >
            <span class="level-choice__code mono">{{ level.code }}</span>
            <span class="level-choice__meta">{{ level.shelfCode }} 架第 {{ level.levelNo }} 层 · {{ level.bookCount }} 册</span>
            <Icon v-if="targetLevel === level.code" name="check" :size="14" class="level-choice__check" />
          </button>
        </div>
        <p class="hint" style="margin-top: 12px">
          当前层位：<b class="mono">{{ targetLevel || '未选择' }}</b>。切换时若当前层已有本次记录，会先确认封存当前层。
        </p>
      </template>
    </BaseSheet>

    <!-- 切换层位确认 -->
    <BaseSheet
      :open="levelSwitchOpen"
      title="切换录入位置"
      size="sm"
      :dismissible="!levelSwitchBusy"
      @close="levelSwitchOpen = false"
    >
      <div class="switch-body">
        <p class="switch-body__text">
          当前层位 <b class="mono">{{ targetLevel }}</b> 已有 <b>{{ records.length }}</b> 条本次扫码记录。切换后将先封存当前层，再开始新一层的录入。
        </p>
        <p class="hint" style="margin-top: 8px">新位置：<b class="mono">{{ pendingLevel }}</b> · 封存后本层记录不可再撤销。</p>
        <div v-if="levelSwitchError" class="form-error" role="alert" style="margin-top: 12px">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <span>{{ levelSwitchError }}</span>
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="levelSwitchBusy" @click="levelSwitchOpen = false">取消</button>
        <button type="button" class="btn btn--primary" :disabled="levelSwitchBusy" @click="confirmLevelSwitch">
          <span v-if="levelSwitchBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ levelSwitchBusy ? '处理中…' : '封存并切换' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 新增图书确认 -->
    <BaseSheet
      :open="addConfirmOpen"
      title="确认为新书入库"
      subtitle="工作室尚未收藏此 ISBN"
      size="md"
      :dismissible="!addConfirmBusy"
      @close="addConfirmOpen = false"
    >
      <div class="add-confirm">
        <div class="add-confirm__isbn">
          <span class="form-label">ISBN</span>
          <b class="mono">{{ addConfirmResult?.isbn13 || addConfirmRaw }}</b>
          <span v-if="addConfirmResult?.isbn13 && addConfirmRaw.replace(/[\s-]/g, '') !== addConfirmResult.isbn13" class="hint">
            原始输入：{{ addConfirmRaw }}
          </span>
        </div>
        <div class="add-confirm__target">
          <span class="form-label">上架位置</span>
          <div class="add-confirm__target-val">
            <b class="mono">{{ targetLevel || '未选择' }}</b>
            <span v-if="targetLevelInfo">{{ targetLevelInfo.shelfCode }} 架第 {{ targetLevelInfo.levelNo }} 层 · 当前 {{ targetLevelInfo.bookCount }} 册</span>
          </div>
          <p class="form-hint">新书会追加到本层末尾；如需更换位置，请取消后点击上方“录入到”重新选择。</p>
        </div>
        <div class="notice notice--mist">
          <Icon name="spark" :size="16" class="notice__icon" />
          <div class="notice__body">
            确认后将创建书目记录与实体册，并入队联网查询资料（费用计入首次建库预算，估算；查询在后台进行，不会阻塞继续扫码）。
          </div>
        </div>
        <div v-if="addConfirmError" class="form-error" role="alert">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <span>{{ addConfirmError }}</span>
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="addConfirmBusy" @click="addConfirmOpen = false">取消</button>
        <button type="button" class="btn btn--primary" :disabled="addConfirmBusy || !targetLevel" @click="confirmAddBook">
          <span v-if="addConfirmBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ addConfirmBusy ? '入库中…' : '确认入库' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 重复版本面板 -->
    <BaseSheet
      :open="duplicateOpen"
      :title="duplicateKind === 'p0' ? '该 ISBN 已在本批次中' : '已收藏此版本'"
      :subtitle="duplicateKind === 'p0' ? '同一批次同一 ISBN 只保留一条样本，不重复查询' : duplicateMessageText"
      size="md"
      :dismissible="!duplicateSheetBusy"
      @close="duplicateOpen = false"
    >
      <!-- 普通重复版本 -->
      <template v-if="duplicateKind === 'normal' && duplicateEdition">
        <div class="dup-book">
          <div class="dup-book__cover">
            <BookCover :book="duplicateEdition" />
          </div>
          <div class="dup-book__main">
            <h3 class="dup-book__title">{{ duplicateEdition.title || '书名待补充' }}</h3>
            <p class="dup-book__meta">
              {{ [duplicateEdition.edition_statement, formatAuthors(duplicateEdition.authors), duplicateEdition.publisher].filter(Boolean).join(' · ') }}
            </p>
            <div class="dup-book__tags">
              <span class="tag tag--outline mono">{{ duplicateEdition.isbn13 }}</span>
              <span
                v-if="duplicateEdition.volume_label || duplicateEdition.volume_index"
                class="tag tag--outline"
                data-dup-selected-volume
              >{{ editionVolumeSeqText(duplicateEdition) }}</span>
              <StatusPill :label="duplicateStatusLabel" :tone="duplicateStatusTone" :dot="true" />
            </div>
          </div>
        </div>

        <!-- 同 ISBN 多分册：目标分册选择（task-12）；仅 1 条/加载失败回退时不显示（失败时显示回退提示） -->
        <section
          v-if="sameIsbnError || sameIsbnEditions.length > 1"
          class="dup-choices"
          aria-label="选择目标分册"
          data-dup-choices
        >
          <div class="dup-choices__head">
            <span class="dup-choices__title">
              <span class="dup-choices__icon"><Icon name="layers" :size="15" /></span>
              选择目标分册
              <span v-if="sameIsbnEditions.length > 1" class="dup-choices__count">同 ISBN {{ sameIsbnEditions.length }} 个</span>
            </span>
            <span class="dup-choices__hint">
              {{ sameIsbnError ? '已回退为当前书目，仍可正常操作' : '摘要、新增复本、新增分册与查看馆藏均作用于所选分册' }}
            </span>
          </div>
          <div v-if="sameIsbnError" class="dup-choices__state dup-choices__state--error" role="status">
            <Icon name="alert" :size="14" class="dup-choices__state-icon" />
            <span>{{ sameIsbnError }}</span>
            <button
              type="button"
              class="btn btn--outline btn--xs"
              :disabled="sameIsbnLoading || duplicateSheetBusy"
              data-dup-choices-retry
              @click="retrySameIsbnChoices"
            >重试</button>
          </div>
          <div v-else class="dup-choice-list" role="radiogroup" aria-label="同 ISBN 目标分册">
            <button
              v-for="choice in sameIsbnEditions"
              :key="choice.id"
              type="button"
              role="radio"
              class="dup-choice"
              :class="{ 'is-active': duplicateEdition?.id === choice.id }"
              :aria-checked="duplicateEdition?.id === choice.id"
              :aria-label="`${editionVolumeSeqText(choice)}，${choice.title || '书名待补充'}，${choice.copy_count} 册，${sameIsbnChoiceStatus(choice)}${duplicateEdition?.id === choice.id ? '，当前目标' : ''}`"
              :disabled="duplicateSheetBusy"
              :data-choice-id="choice.id"
              @click="selectSameIsbnEdition(choice)"
            >
              <span class="dup-choice__radio" aria-hidden="true"><span v-if="duplicateEdition?.id === choice.id" class="dup-choice__dot" /></span>
              <span class="dup-choice__main">
                <span class="dup-choice__line">
                  <span class="dup-choice__label">{{ editionVolumeSeqText(choice) }}</span>
                  <span class="dup-choice__book clamp-1">{{ choice.title || '书名待补充' }}</span>
                </span>
                <span class="dup-choice__meta">
                  {{ choice.copy_count }} 册 · {{ sameIsbnChoiceStatus(choice) }}<template v-if="sameIsbnChoiceLocation(choice)"> · {{ sameIsbnChoiceLocation(choice) }}</template>
                  <template v-if="duplicateEdition?.id === choice.id"> · 当前目标</template>
                </span>
              </span>
              <Icon v-if="duplicateEdition?.id === choice.id" name="check" :size="16" class="dup-choice__check" />
            </button>
          </div>
        </section>

        <div class="notice notice--green" style="margin-top: 12px">
          <Icon name="checkCircle" :size="16" class="notice__icon" />
          <div class="notice__body">
            {{ duplicateMessageText }}。<template v-if="targetLevel">如需继续收藏，可新增一本复本到 <b class="mono">{{ targetLevel }}</b>；若是套书分册，请在下方「新增分册（独立书目）」创建独立书目。</template>
            <template v-if="duplicateEdition.can_volume_create === false">
              （当前书目暂不可新增分册：{{ duplicateEdition.volume_create_block_reason || '状态受限（如关联 P0 冻结样本或资料查询中）' }}）
            </template>
          </div>
        </div>

        <div class="info-list dup-info">
          <div class="info-row">
            <span class="info-row__label">版次</span>
            <span class="info-row__value">{{ duplicateEdition.edition_statement || '—' }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">收藏状态</span>
            <span class="info-row__value">{{ duplicateStatusText }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">所在位置</span>
            <span class="info-row__value">{{ duplicateLocationText }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">电子版</span>
            <span class="info-row__value">{{ duplicateEbookText }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">其他版本</span>
            <span class="info-row__value" data-dup-other-versions>{{ duplicateOtherVersionsText }}</span>
          </div>
        </div>

        <div v-if="duplicateError" class="form-error" role="alert" style="margin-top: 12px">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <span>{{ duplicateError }}</span>
        </div>
        <p class="hint dup-hint">
          新增复本不会创建新书目，也不会重复调用 AI 查询；新复本会追加到
          <b class="mono">{{ targetLevel || '当前层' }}</b> 的末尾。
        </p>

        <!-- 分册独立书目（方案 B）：仅普通重复面板展示；P0 模式不显示 -->
        <section class="dup-volume" aria-label="新增分册（独立书目）" data-dup-volume>
          <div class="dup-volume__head">
            <h4 class="dup-volume__title">
              <span class="dup-volume__icon"><Icon name="layers" :size="16" /></span>
              新增分册（独立书目）
            </h4>
            <span class="dup-volume__badge">同 ISBN · 同套装</span>
          </div>
          <p class="dup-volume__desc">
            同一 ISBN 的套书分册（上/中/下册）可创建为<strong>各自独立的书目</strong>：新分册与本书共用 ISBN 与套装，但题名、封面、电子书、重点与架位都可分别维护；
            「新增一本复本」只是同一分册多一本。新分册不继承电子书、不创建 AI 查询任务。
          </p>
          <div class="dup-volume__grid">
            <label class="form-field dup-volume__label">
              <span class="form-label">分册标签 <span class="form-label__opt">必填 · ≤64 字</span></span>
              <input
                v-model="duplicateVolumeLabel"
                class="form-input"
                type="text"
                maxlength="64"
                placeholder="如 上册 / 下册 / 第2册"
                aria-label="新分册标签"
                :disabled="duplicateVolumeBusy || duplicateCopyBusy"
                @input="duplicateVolumeError = ''"
              />
            </label>
            <label class="form-field dup-volume__num">
              <span class="form-label">序号 <span class="form-label__opt">选填 1–99</span></span>
              <input
                v-model="duplicateVolumeIndex"
                class="form-input"
                type="text"
                inputmode="numeric"
                maxlength="2"
                placeholder="如 2"
                aria-label="新分册序号"
                :disabled="duplicateVolumeBusy || duplicateCopyBusy"
                @input="sanitizeDuplicateVolumeNumber('index', $event)"
              />
            </label>
            <label class="form-field dup-volume__num">
              <span class="form-label">总数 <span class="form-label__opt">选填 1–99</span></span>
              <input
                v-model="duplicateVolumeTotal"
                class="form-input"
                type="text"
                inputmode="numeric"
                maxlength="2"
                placeholder="如 2"
                aria-label="新分册总数"
                :disabled="duplicateVolumeBusy || duplicateCopyBusy"
                @input="sanitizeDuplicateVolumeNumber('total', $event)"
              />
            </label>
          </div>
          <p class="dup-volume__target">
            目标层：<b class="mono">{{ targetLevel || '未选择' }}</b>
            <template v-if="targetLevel">（沿用当前录入层位，新分册的实体册追加到该层末尾）</template>
          </p>
          <p v-if="duplicateVolumeBlockReason" class="dup-volume__block" role="status">
            <Icon name="lock" :size="13" />
            <span>{{ duplicateVolumeBlockReason }}</span>
          </p>
          <p v-else-if="!duplicateVolumeLabel.trim()" class="hint dup-volume__hint">
            填写分册标签后可新增；序号/总数选填（同时填写时序号需 ≤ 总数）。
          </p>
          <p v-if="duplicateVolumeError" class="form-error" role="alert">
            <Icon name="alert" :size="14" class="form-error__icon" />
            <span>{{ duplicateVolumeError }}</span>
          </p>
          <div class="dup-volume__actions">
            <button
              type="button"
              class="btn btn--primary dup-btn dup-volume__submit"
              :disabled="duplicateVolumeSubmitDisabled"
              data-dup-volume-submit
              @click="createVolumeFromDuplicate"
            >
              <span v-if="duplicateVolumeBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
              <Icon v-else name="layers" :size="15" />
              {{ duplicateVolumeBusy ? '新增分册中…' : '新增分册（独立书目）' }}
            </button>
            <span class="dup-volume__note">成功后关闭面板并创建独立书目；可在书库中打开新分册继续编辑题名、封面与电子书。</span>
          </div>
        </section>
      </template>

      <!-- P0 重复样本 -->
      <template v-else-if="duplicateKind === 'p0'">
        <div v-if="duplicateEdition" class="dup-book">
          <div class="dup-book__cover">
            <BookCover :book="duplicateEdition" />
          </div>
          <div class="dup-book__main">
            <h3 class="dup-book__title">{{ duplicateEdition.title || duplicateSample?.ai_title || '书名待补充' }}</h3>
            <p class="dup-book__meta">
              {{ [duplicateEdition.edition_statement, formatAuthors(duplicateEdition.authors), duplicateEdition.publisher].filter(Boolean).join(' · ') }}
            </p>
            <div class="dup-book__tags">
              <span class="tag tag--outline mono">{{ duplicateEdition.isbn13 || duplicateSample?.isbn13 }}</span>
            </div>
          </div>
        </div>

        <div class="notice notice--warn" style="margin-top: 12px">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            该 ISBN 已存在于当前 P0 批次
            <template v-if="duplicateSample">（样本 #{{ duplicateSample.id }} · {{ duplicateSample.sample_type_label }}）</template>
            ，系统未重复创建样本或查询任务。请直接核对已有样本。
          </div>
        </div>

        <div v-if="duplicateSample" class="info-list dup-info">
          <div class="info-row">
            <span class="info-row__label">样本状态</span>
            <span class="info-row__value">
              <StatusPill :label="duplicateSampleStatusLabel" :tone="duplicateSampleStatusTone" :dot="true" />
            </span>
          </div>
          <div class="info-row">
            <span class="info-row__label">样本类型</span>
            <span class="info-row__value">{{ duplicateSample.sample_type_label }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">AI 书名</span>
            <span class="info-row__value">{{ duplicateSample.ai_title || '—' }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">出版社 / 出版日期</span>
            <span class="info-row__value">
              {{ [duplicateSample.ai_publisher, duplicateSample.ai_publish_date].filter(Boolean).join(' · ') || '—' }}
            </span>
          </div>
          <div class="info-row">
            <span class="info-row__label">核对结果</span>
            <span class="info-row__value">{{ duplicateSampleVerifyText(duplicateSample) }}</span>
          </div>
        </div>

        <p class="hint dup-hint">如需更换样本类型或删除误扫，请到 P0 页面处理；同一批次重复扫描不会重复计费。</p>
      </template>

      <template #footer>
        <template v-if="duplicateKind === 'p0'">
          <button type="button" class="btn btn--outline" @click="duplicateOpen = false">取消</button>
          <button type="button" class="btn btn--primary" @click="goP0SampleFromDuplicate">
            去 P0 核对<Icon name="go" :size="14" />
          </button>
        </template>
        <template v-else>
          <button
            type="button"
            class="btn btn--outline dup-btn dup-cancel"
            :disabled="duplicateSheetBusy"
            @click="duplicateOpen = false"
          >
            取消
          </button>
          <button
            type="button"
            class="btn btn--outline dup-btn"
            :disabled="duplicateSheetBusy || !duplicateEdition"
            @click="goDuplicateDetail"
          >
            查看馆藏
          </button>
          <button
            type="button"
            class="btn btn--primary dup-btn"
            :disabled="duplicateSheetBusy || !duplicateEdition"
            @click="addCopyFromDuplicate"
          >
            <span v-if="duplicateCopyBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
            {{ duplicateCopyBusy ? '处理中…' : '新增一本复本' }}
          </button>
        </template>
      </template>
    </BaseSheet>

    <!-- 完成封存 -->
    <BaseSheet
      :open="finishOpen"
      :title="finishSheetTitle"
      size="md"
      :dismissible="!finishBusy"
      @close="closeFinish"
    >
      <!-- 已封存：展示汇总 + 下一层选择 -->
      <div v-if="finishResult" class="finish-done">
        <span class="finish-done__icon"><Icon name="checkCircle" :size="38" :stroke-width="1.6" /></span>
        <h3 class="finish-done__title">{{ finishDoneTitle }}</h3>
        <p class="hint finish-done__desc">
          {{ finishScopeLabel }} 的本次记录已封存，不再支持撤销；已入库的图书与资料查询任务不受影响。
        </p>
        <div class="finish-stats">
          <div class="finish-stat">
            <b class="mono">{{ finishResult.summary.scanned_count }}</b>
            <span>扫描</span>
          </div>
          <div class="finish-stat">
            <b class="mono">{{ finishResult.summary.created_count }}</b>
            <span>新建书目</span>
          </div>
          <div class="finish-stat">
            <b class="mono">{{ finishResult.summary.duplicate_count }}</b>
            <span>重复版本</span>
          </div>
          <div v-if="finishMode === 'p0'" class="finish-stat">
            <b class="mono">{{ finishResult.summary.p0_sample_count }}</b>
            <span>P0 样本</span>
          </div>
        </div>
        <div v-if="finishMode === 'continuous'" class="finish-next">
          <span class="form-label">选择下一层继续录入</span>
          <div class="level-grid level-grid--compact">
            <button
              v-for="level in allLevels"
              :key="level.code"
              type="button"
              class="level-choice level-choice--compact"
              :class="{ 'is-active': finishNextLevel === level.code }"
              @click="finishNextLevel = level.code"
            >
              <span class="level-choice__code mono">{{ level.code }}</span>
              <span class="level-choice__meta">{{ level.bookCount }} 册</span>
              <Icon v-if="finishNextLevel === level.code" name="check" :size="13" class="level-choice__check" />
            </button>
          </div>
        </div>
      </div>

      <!-- 封存确认 -->
      <div v-else class="finish-confirm">
        <div class="info-list">
          <div class="info-row">
            <span class="info-row__label">{{ finishMode === 'p0' ? '验证批次' : '录入位置' }}</span>
            <span class="info-row__value">{{ finishScopeLabel }}</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">本次记录</span>
            <span class="info-row__value">{{ finishRecordsCount }} 条</span>
          </div>
          <div class="info-row">
            <span class="info-row__label">上架处理</span>
            <span class="info-row__value">{{ finishMode === 'p0' ? '样本不占架位，不创建实体册' : `已追加到 ${targetLevel || '当前层'} 末尾` }}</span>
          </div>
        </div>
        <div class="notice notice--mist" style="margin-top: 12px">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            <template v-if="finishMode === 'p0'">封存后将返回 P0 验证页；本次记录不可再撤销。</template>
            <template v-else-if="finishMode === 'add'">封存后本次录入记录不可再撤销；已入库的图书与查询任务不受影响。</template>
            <template v-else>封存后本层记录不可再撤销，层内顺序按当前扫描顺序固定；随后可选择下一层继续录入。</template>
          </div>
        </div>
        <div v-if="finishError" class="form-error" role="alert" style="margin-top: 12px">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <span>{{ finishError }}</span>
        </div>
      </div>

      <template #footer>
        <template v-if="finishResult">
          <template v-if="finishMode === 'continuous'">
            <button type="button" class="btn btn--outline" :disabled="finishBusy" @click="endFinishToShelves">
              结束并返回书架
            </button>
            <button type="button" class="btn btn--primary" :disabled="finishBusy" @click="continueNextLevel">
              继续录入 {{ finishNextLevel }}
            </button>
          </template>
          <button v-else type="button" class="btn btn--primary" :disabled="finishBusy" @click="closeFinish">
            完成
          </button>
        </template>
        <template v-else>
          <button type="button" class="btn btn--outline" :disabled="finishBusy" @click="closeFinish">取消</button>
          <button type="button" class="btn btn--primary" :disabled="finishBusy" @click="confirmFinish">
            <span v-if="finishBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
            {{ finishBusy ? '封存中…' : finishMode === 'p0' ? '确认封存并返回' : '确认封存' }}
          </button>
        </template>
      </template>
    </BaseSheet>

    <!-- 无 ISBN 图书手动入库 -->
    <ManualBookSheet
      :open="manualBookOpen"
      :default-level="targetLevel"
      @close="manualBookOpen = false"
      @created="onManualBookCreated"
    />
  </div>
</template>

<style scoped>
.page--scan {
  padding-bottom: 32px;
}

.manual-btn {
  gap: 4px;
  color: var(--color-green);
  font-weight: 600;
}

.link-btn {
  font-size: inherit;
  padding: 0;
  margin-left: 2px;
}

/* P0 扫码卡片 */
.p0-scan {
  padding: 14px 15px;
  margin-bottom: 14px;
  border-radius: 16px;
  background: #f4faf7;
  border: 1px solid #dcefe6;
}

.p0-scan__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.p0-scan__title {
  display: flex;
  align-items: center;
  gap: 9px;
  min-width: 0;
}

.p0-scan__icon {
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: #e2f2eb;
  color: var(--color-green);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.p0-scan__title-text {
  min-width: 0;
}

.p0-scan__title-text h2 {
  font-size: 15px;
  font-weight: 700;
  line-height: 1.4;
  color: #163d31;
}

.p0-scan__title-text p {
  margin-top: 1px;
  font-size: 11.5px;
  color: #5c7d72;
  line-height: 1.45;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.p0-scan__count {
  flex-shrink: 0;
  font-size: 11.5px;
  color: #45675b;
  white-space: nowrap;
}

.p0-scan__count b {
  font-size: 19px;
  font-weight: 750;
  color: var(--color-green);
  margin-right: 1px;
}

.p0-scan__progress {
  margin-top: 12px;
  height: 6px;
  background: #dcebe4;
}

.p0-scan__progress i {
  display: block;
  height: 100%;
  border-radius: 3px;
  background: var(--color-green);
  transition: width 0.35s ease;
}

.p0-scan__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 3px 12px;
  margin-top: 7px;
  font-size: 11px;
  color: #5f7d73;
  line-height: 1.5;
}

.p0-scan__type-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 12px;
}

.p0-scan__type-label {
  flex-shrink: 0;
  font-size: 12px;
  font-weight: 600;
  color: #3e5c52;
}

.p0-scan__select {
  flex: 1;
  min-width: 0;
  min-height: 40px;
  padding-top: 7px;
  padding-bottom: 7px;
  font-size: 13px;
  background-color: #fff;
}

.p0-scan__type-hint {
  margin-top: 8px;
  font-size: 11.5px;
  line-height: 1.6;
  color: #6b857c;
}

/* 模式切换 / 目标层 */
.scan-tabs {
  margin: 2px 0 12px;
}

.scan-tabs .seg__item {
  min-height: 38px;
  font-size: 13.5px;
}

.scan-target-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 12px;
  min-height: 34px;
}

.scan-target-row__title {
  font-size: 14px;
  font-weight: 650;
  line-height: 1.4;
}

/* 无 ISBN 图书手动入库入口 */
.no-isbn-entry {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 42px;
  margin: -2px 0 12px;
  padding: 8px 12px;
  border: 1px dashed var(--color-line, #d9dfda);
  border-radius: 12px;
  background: var(--color-mist, #f6f8f6);
  font-size: 13px;
  line-height: 1.4;
}

.no-isbn-entry__label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  color: var(--color-muted, #68716d);
}

.no-isbn-entry__btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  flex-shrink: 0;
  min-height: 32px;
  padding: 4px 2px;
  color: var(--color-green, #09734f);
  font-size: 13px;
  font-weight: 650;
  white-space: nowrap;
}

.target-btn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-height: 34px;
  padding: 0 8px;
  margin-left: -8px;
  border-radius: 9px;
  color: var(--color-ink);
  transition: background 0.16s ease;
}

.target-btn:hover:not(:disabled) {
  background: var(--color-mist);
}

.target-btn__label {
  font-size: 12.5px;
  color: var(--color-muted);
}

.target-btn__code {
  font-size: 17px;
  font-weight: 700;
  color: var(--color-green);
  letter-spacing: 0.3px;
  line-height: 1.2;
}

.target-btn .icon {
  color: var(--color-green);
}

/* 布局 */
.scan-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

.scan-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.scan-side {
  min-width: 0;
}

.scan-notice {
  align-items: flex-start;
}

.notice__close {
  flex-shrink: 0;
  width: 26px;
  height: 26px;
  margin: -2px -3px 0 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  color: inherit;
  opacity: 0.65;
}

.notice__close:hover {
  opacity: 1;
  background: rgba(0, 0, 0, 0.06);
}

/* 操作条 */
.scan-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 40px;
}

.scan-actions__hint {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--color-muted);
}

.scan-actions__hint .icon {
  color: #8a938e;
  flex-shrink: 0;
}

.scan-finish-btn {
  flex-shrink: 0;
}

/* 侧栏面板 */
.panel-card {
  border: 1px solid var(--color-line);
  border-radius: 15px;
  background: #fff;
  padding: 14px;
}

.panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
  min-height: 28px;
}

.panel-head__title {
  display: flex;
  align-items: center;
  gap: 7px;
}

.panel-foot-hint {
  margin-top: 12px;
  padding-top: 10px;
  border-top: 1px dashed var(--color-line);
  font-size: 11px;
  line-height: 1.65;
  color: #8f9893;
}

.undo-btn {
  color: var(--color-green);
  font-weight: 600;
  gap: 4px;
}

/* 本次记录 */
.record-list {
  display: flex;
  flex-direction: column;
}

.record-row {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  min-height: 62px;
  padding: 8px 4px;
  margin: 0 -4px;
  border-bottom: 1px solid var(--color-line);
  border-radius: 8px;
  text-align: left;
  transition: background 0.16s ease;
}

.record-row:last-child {
  border-bottom: 0;
}

.record-row.is-clickable {
  cursor: pointer;
}

.record-row.is-clickable:hover {
  background: #fafbfa;
}

.record-row__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.record-row__title {
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--color-ink);
}

.record-row__sub {
  display: flex;
  flex-wrap: wrap;
  gap: 2px;
  font-size: 11px;
  color: var(--color-muted);
  line-height: 1.45;
}

.record-row__sub .mono {
  font-size: 10.5px;
}

.records-empty,
.quick-empty {
  padding: 24px 10px;
}

/* 快速查重 */
.quick-book {
  display: flex;
  align-items: flex-start;
  gap: 12px;
}

.quick-book__cover {
  flex: 0 0 70px;
  width: 70px;
}

.quick-book__main {
  flex: 1;
  min-width: 0;
  padding-top: 2px;
}

.quick-book__title {
  font-size: 16px;
  font-weight: 700;
  line-height: 1.4;
  color: var(--color-ink);
  text-wrap: balance;
}

.quick-book__meta-line {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.55;
  color: #4e5954;
}

.quick-info {
  margin-top: 12px;
  border-top: 1px solid var(--color-line);
}

.quick-info .info-row {
  min-height: 40px;
  padding: 8px 0;
  font-size: 13px;
}

.quick-info .info-row__label {
  font-size: 12px;
}

.quick-others {
  margin-top: 12px;
}

.quick-others__title {
  margin-bottom: 5px;
  font-size: 12px;
  font-weight: 600;
  color: var(--color-muted);
}

.quick-other {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 6px;
  margin: 0 -6px;
  border-radius: 9px;
  text-align: left;
  transition: background 0.16s ease;
}

.quick-other:hover {
  background: var(--color-mist);
}

.quick-other__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.quick-other__main b {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--color-ink);
}

.quick-other__main small {
  font-size: 11px;
  color: var(--color-muted);
  line-height: 1.45;
}

.quick-other > .icon {
  color: #9aa39e;
  flex-shrink: 0;
}

.quick-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 14px;
}

.quick-foot-hint {
  margin-top: 10px;
  font-size: 11px;
  line-height: 1.6;
  color: #8f9893;
}

/* 手动输入 */
.manual-form {
  display: flex;
  flex-direction: column;
}

.manual-input {
  font-size: 16px;
  letter-spacing: 0.4px;
}

/* 层位选择 */
.level-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.level-choice {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 1px;
  min-height: 58px;
  padding: 9px 11px;
  border-radius: 11px;
  background: var(--color-mist);
  border: 1px solid transparent;
  text-align: left;
  transition: background 0.16s ease, border-color 0.16s ease, box-shadow 0.16s ease;
}

.level-choice:hover {
  background: #eef1f0;
}

.level-choice.is-active {
  background: var(--color-green-soft);
  border-color: rgba(9, 115, 79, 0.35);
}

.level-choice__code {
  font-size: 16px;
  font-weight: 700;
  color: var(--color-green);
  letter-spacing: 0.3px;
  line-height: 1.3;
}

.level-choice__meta {
  font-size: 11px;
  color: var(--color-muted);
  line-height: 1.45;
}

.level-choice__check {
  position: absolute;
  top: 10px;
  right: 9px;
  color: var(--color-green);
}

.level-choice--compact {
  min-height: 48px;
  padding: 7px 9px;
}

.level-choice--compact .level-choice__code {
  font-size: 14px;
}

.level-grid--compact {
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 6px;
  margin-top: 7px;
}

/* 新增确认 / 切换确认 */
.add-confirm {
  display: flex;
  flex-direction: column;
  gap: 13px;
}

.add-confirm__isbn {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 8px;
}

.add-confirm__isbn b {
  font-size: 17px;
  font-weight: 700;
  letter-spacing: 0.4px;
  color: var(--color-ink);
}

.add-confirm__target {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.add-confirm__target-val {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px 8px;
}

.add-confirm__target-val b {
  font-size: 17px;
  font-weight: 700;
  color: var(--color-green);
  letter-spacing: 0.3px;
}

.add-confirm__target-val span {
  font-size: 12px;
  color: var(--color-muted);
}

.switch-body__text {
  font-size: 14px;
  line-height: 1.75;
  color: var(--color-ink);
}

.switch-body__text b {
  font-weight: 700;
  color: var(--color-green);
}

/* 重复版本面板 */
.dup-book {
  display: flex;
  align-items: flex-start;
  gap: 13px;
}

.dup-book__cover {
  flex: 0 0 74px;
  width: 74px;
}

.dup-book__main {
  flex: 1;
  min-width: 0;
  padding-top: 1px;
}

.dup-book__title {
  font-size: 17px;
  font-weight: 700;
  line-height: 1.4;
  letter-spacing: 0.05px;
  color: var(--color-ink);
  text-wrap: balance;
}

.dup-book__meta {
  margin-top: 4px;
  font-size: 12.5px;
  line-height: 1.6;
  color: #4e5954;
}

.dup-book__tags {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  margin-top: 8px;
}

.dup-info {
  margin-top: 12px;
  border-top: 1px solid var(--color-line);
}

.dup-info .info-row {
  min-height: 42px;
  padding: 8px 0;
  font-size: 13px;
}

.dup-info .info-row__label {
  font-size: 12px;
}

.dup-hint {
  margin-top: 12px;
  line-height: 1.65;
}

.dup-btn {
  padding-left: 8px;
  padding-right: 8px;
  font-size: 13px;
  gap: 4px;
}

.dup-cancel {
  flex: 0 0 58px;
}

/* 完成封存 */
.finish-confirm {
  display: flex;
  flex-direction: column;
}

.finish-done {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  padding: 6px 0 2px;
}

.finish-done__icon {
  display: inline-flex;
  color: var(--color-green);
  margin-bottom: 8px;
}

.finish-done__title {
  font-size: 19px;
  font-weight: 700;
  line-height: 1.4;
  color: var(--color-ink);
}

.finish-done__desc {
  margin-top: 6px;
  max-width: 400px;
  line-height: 1.65;
}

.finish-stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  width: 100%;
  margin-top: 16px;
  padding: 12px 8px;
  border-radius: 13px;
  background: var(--color-mist);
}

.finish-stat {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 1px;
}

.finish-stat b {
  font-family: var(--font-sans);
  font-size: 21px;
  font-weight: 750;
  line-height: 1.3;
  color: var(--color-ink);
}

.finish-stat span {
  font-size: 11px;
  color: var(--color-muted);
}

.finish-next {
  width: 100%;
  margin-top: 16px;
  text-align: left;
}

.finish-next .form-label {
  display: block;
}

@media (min-width: 640px) {
  .level-grid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  .level-grid--compact {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}

@media (min-width: 1024px) {
  .scan-layout {
    grid-template-columns: minmax(0, 1.06fr) minmax(0, 0.94fr);
    gap: 22px;
  }

  .p0-scan {
    padding: 16px 18px;
  }
}

/* 同 ISBN 多分册（task-12）：重复面板内目标分册选择区 */
.dup-choices {
  margin-top: 12px;
  padding: 10px 11px;
  border: 1px solid #d6e6de;
  border-radius: 14px;
  background: linear-gradient(170deg, #fbfdfc 0%, #f3f9f6 100%);
}

.dup-choices__head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 4px 8px;
  margin-bottom: 7px;
}

.dup-choices__title {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12.5px;
  font-weight: 650;
  color: var(--color-ink);
  line-height: 1.4;
}

.dup-choices__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border-radius: 8px;
  background: var(--color-green-soft);
  color: var(--color-green);
  flex-shrink: 0;
}

.dup-choices__count {
  display: inline-flex;
  align-items: center;
  padding: 1px 5px;
  border-radius: 5px;
  border: 1px solid #d6e6de;
  background: #fff;
  color: #3f6355;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.5;
  white-space: nowrap;
}

.dup-choices__hint {
  font-size: 10.5px;
  line-height: 1.5;
  color: #7c8882;
}

.dup-choices__state {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 2px 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: #5b6862;
}

.dup-choices__state--error {
  color: #77500b;
}

.dup-choices__state-icon {
  flex-shrink: 0;
}

.dup-choice-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.dup-choice {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  padding: 8px 9px;
  border: 1px solid var(--color-line);
  border-radius: 11px;
  background: #fff;
  color: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease, box-shadow 0.15s ease;
}

.dup-choice:hover:not(:disabled) {
  border-color: #b9d8ca;
  background: #fbfdfc;
}

.dup-choice.is-active {
  border-color: var(--color-green);
  background: #f1f8f5;
  box-shadow: inset 0 0 0 1px var(--color-green);
}

.dup-choice:disabled {
  opacity: 0.65;
  cursor: not-allowed;
}

.dup-choice__radio {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 16px;
  height: 16px;
  border: 1.5px solid #b8c4be;
  border-radius: 50%;
  background: #fff;
  flex-shrink: 0;
}

.dup-choice.is-active .dup-choice__radio {
  border-color: var(--color-green);
}

.dup-choice__dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--color-green);
}

.dup-choice__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.dup-choice__line {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.dup-choice__label {
  flex-shrink: 0;
  max-width: 62%;
  padding: 1px 6px;
  border: 1px solid var(--color-outline);
  border-radius: 6px;
  background: #f7faf9;
  color: #40554c;
  font-size: 11px;
  font-weight: 650;
  line-height: 1.55;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.dup-choice.is-active .dup-choice__label {
  border-color: #b9d8ca;
  background: #fff;
  color: var(--color-green);
}

.dup-choice__book {
  min-width: 0;
  font-size: 12.5px;
  font-weight: 600;
  line-height: 1.45;
  color: var(--color-ink);
}

.dup-choice__meta {
  font-size: 10.5px;
  line-height: 1.5;
  color: var(--color-muted);
}

.dup-choice__check {
  color: var(--color-green);
  flex-shrink: 0;
}

/* 分册独立书目（方案 B）：重复面板内「新增分册」分区 */
.dup-volume {
  margin-top: 14px;
  padding: 11px 12px 12px;
  border: 1px solid #d6e6de;
  border-radius: 14px;
  background: linear-gradient(170deg, #fbfdfc 0%, #f3f9f6 100%);
}

.dup-volume__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 5px;
}

.dup-volume__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
  line-height: 1.4;
}

.dup-volume__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 8px;
  background: var(--color-green-soft);
  color: var(--color-green);
  flex-shrink: 0;
}

.dup-volume__badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 6px;
  border-radius: 6px;
  background: #fff;
  border: 1px solid #d6e6de;
  color: #3f6355;
  font-size: 10px;
  line-height: 1.5;
  white-space: nowrap;
}

.dup-volume__desc {
  margin: 0 0 9px;
  font-size: 11.5px;
  line-height: 1.65;
  color: #5b6862;
}

.dup-volume__desc strong {
  color: var(--color-ink);
  font-weight: 650;
}

.dup-volume__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 7px 8px;
  margin-bottom: 8px;
}

.dup-volume__label {
  grid-column: 1 / -1;
}

.dup-volume__grid .form-field {
  gap: 3px;
}

.dup-volume__grid .form-label {
  font-size: 11.5px;
}

.dup-volume__grid .form-input {
  height: 38px;
  background: #fff;
}

.dup-volume__target {
  margin: 0 0 6px;
  font-size: 11.5px;
  line-height: 1.55;
  color: #5b6862;
}

.dup-volume__target b {
  color: var(--color-green);
  font-weight: 650;
}

.dup-volume__block {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin: 0 0 8px;
  padding: 7px 9px;
  border-radius: 9px;
  background: #fbf3e2;
  color: #77500b;
  font-size: 11.5px;
  line-height: 1.55;
}

.dup-volume__block :deep(svg) {
  flex-shrink: 0;
  margin-top: 2px;
}

.dup-volume__hint {
  display: block;
  margin: 0 0 8px;
  font-size: 10.5px;
  line-height: 1.6;
  color: #8a948f;
}

.dup-volume__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 9px;
}

.dup-volume__submit {
  width: 100%;
  justify-content: center;
  gap: 5px;
}

.dup-volume__note {
  flex: 1;
  min-width: 150px;
  font-size: 10.5px;
  line-height: 1.55;
  color: #8a948f;
}

@media (min-width: 640px) {
  .dup-volume__grid {
    grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr) minmax(0, 1fr);
  }

  .dup-volume__label {
    grid-column: auto;
  }

  .dup-volume__actions {
    flex-wrap: nowrap;
  }

  .dup-volume__submit {
    width: auto;
    flex-shrink: 0;
  }
}
</style>
