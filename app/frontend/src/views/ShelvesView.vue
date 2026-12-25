<script setup lang="ts">
/**
 * 书架页（V1.0 补齐）：
 * - 层书单抽屉：每本在架书可上移 / 下移 / 移动位置（移动后源层与目标层连续编号）；
 * - 书架管理抽屉：新增书架、重命名、删除空书架（有书禁删）、新增层（3–5 层）、删除空层（有书/少于 3 层禁删）；
 * - 所有写操作后刷新书架与当前层书单，冲突/限制原样展示服务端提示。
 */
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { RearrangeStatus } from '../types'
import BaseSheet from '../components/BaseSheet.vue'
import BookCover from '../components/BookCover.vue'
import CopyOperationSheet from '../components/CopyOperationSheet.vue'
import Icon from '../components/Icon.vue'
import LevelPhotoPanel from '../components/LevelPhotoPanel.vue'
import PageHeader from '../components/PageHeader.vue'
import SpineRow from '../components/SpineRow.vue'
import {
  addShelfLevel,
  createShelf,
  deleteShelf,
  deleteShelfLevel,
  getRearrangeStatus,
  getShelfLevel,
  getShelves,
  renameShelf,
  reorderCopy,
} from '../api'
import { showToast, toastError } from '../toast'
import type {
  CopyOperationMode,
  CopyOperationTarget,
  Shelf,
  ShelfLevel,
  ShelfLevelDetail,
  ShelfBook,
} from '../types'

const route = useRoute()
const router = useRouter()

/** V1.2 整理书架入口：仅功能开启时显示；有进行中任务时提示继续。 */
const rearrangeStatus = ref<RearrangeStatus | null>(null)
const rearrangeEnabled = computed(() => rearrangeStatus.value?.enabled === true)
const rearrangeActive = computed(() => rearrangeStatus.value?.active_task ?? null)
function openRearrange(): void {
  void router.push('/rearrange')
}

const shelves = ref<Shelf[]>([])
const loading = ref(true)
const error = ref('')
const activeShelfCode = ref('')

const levelOpen = ref(false)
const levelCode = ref('')
const levelDetail = ref<ShelfLevelDetail | null>(null)
const levelLoading = ref(false)
const levelError = ref('')

const manageOpen = ref(false)

/* ------------------------------ 实体册操作 ------------------------------ */

const copyOpOpen = ref(false)
const copyOpMode = ref<CopyOperationMode | null>(null)
const copyOpTarget = ref<CopyOperationTarget | null>(null)
const copyOpBookTitle = ref('')
const reorderBusy = ref<number | null>(null)

/* ------------------------------ 管理抽屉状态 ------------------------------ */

const manageExpanded = ref('')
const manageBusy = ref(false)
const manageError = ref('')

const addShelfCode = ref('')
const addShelfName = ref('')
const addShelfLevels = ref<3 | 4 | 5>(3)

const renamingCode = ref('')
const renameValue = ref('')
const deleteShelfCode = ref('')
const deleteLevelCode = ref('')

function errorMessageOf(err: unknown, fallback = '加载失败，请稍后重试'): string {
  if (err && typeof err === 'object' && 'message' in err) {
    const message = String((err as { message?: unknown }).message ?? '')
    if (message) return message
  }
  return fallback
}

const sortedShelves = computed(() =>
  [...shelves.value].sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0)),
)

const activeShelf = computed<Shelf | null>(
  () => sortedShelves.value.find((shelf) => shelf.code === activeShelfCode.value) ?? sortedShelves.value[0] ?? null,
)

const activeLevels = computed<ShelfLevel[]>(() =>
  [...(activeShelf.value?.levels ?? [])].sort((a, b) => (a.level_no ?? 0) - (b.level_no ?? 0)),
)

const activeTotal = computed(() =>
  activeLevels.value.reduce((sum, level) => sum + (level.book_count || 0), 0),
)

const levelMeta = computed<ShelfLevel | null>(() => {
  for (const shelf of shelves.value) {
    const found = shelf.levels.find((level) => level.code === levelCode.value)
    if (found) return found
  }
  return null
})

const levelTitle = computed(() => {
  const code = levelDetail.value?.code || levelCode.value
  const count = levelDetail.value?.book_count ?? levelMeta.value?.book_count ?? 0
  return `${code} · ${count} 册`
})

const levelSubtitle = computed(() => {
  if (levelDetail.value) {
    return `${levelDetail.value.label} · 按从左到右排列`
  }
  const shelf = shelves.value.find((s) => s.levels.some((l) => l.code === levelCode.value))
  return shelf ? `${shelf.name} · 本层藏书` : '本层藏书'
})

const levelBooks = computed<ShelfBook[]>(() =>
  [...(levelDetail.value?.books ?? [])].sort((a, b) => (a.shelf_order ?? 0) - (b.shelf_order ?? 0)),
)

const addShelfCodeTaken = computed(() =>
  shelves.value.some((shelf) => shelf.code === addShelfCode.value.toUpperCase()),
)

/* ------------------------------ 读取 ------------------------------ */

async function loadShelves(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const response = await getShelves()
    shelves.value = response.items ?? []
    const queryShelf = typeof route.query.shelf === 'string' ? route.query.shelf.toUpperCase() : ''
    const queryLevel = typeof route.query.level === 'string' ? route.query.level.toUpperCase() : ''
    const preferred = sortedShelves.value.find((shelf) => shelf.code === queryShelf)
    activeShelfCode.value = preferred?.code ?? sortedShelves.value[0]?.code ?? ''
    if (queryLevel) {
      const targetShelf = sortedShelves.value.find((shelf) => shelf.levels.some((level) => level.code === queryLevel))
      if (targetShelf) {
        activeShelfCode.value = targetShelf.code
        openLevel(queryLevel)
      }
    }
  } catch (err) {
    error.value = errorMessageOf(err, '书架加载失败，请稍后重试')
  } finally {
    loading.value = false
  }
}

/** 静默刷新书架数据（写操作后）；保留当前书架/展开项，失效时回退。 */
async function refreshShelvesOnly(): Promise<void> {
  const response = await getShelves()
  shelves.value = response.items ?? []
  if (!shelves.value.some((shelf) => shelf.code === activeShelfCode.value)) {
    activeShelfCode.value = sortedShelves.value[0]?.code ?? ''
  }
  if (manageExpanded.value && !shelves.value.some((shelf) => shelf.code === manageExpanded.value)) {
    manageExpanded.value = activeShelfCode.value || sortedShelves.value[0]?.code || ''
  }
  if (levelOpen.value) {
    const exists = shelves.value.some((shelf) => shelf.levels.some((level) => level.code === levelCode.value))
    if (!exists) {
      levelOpen.value = false
      levelDetail.value = null
      levelCode.value = ''
    }
  }
  const queryShelf = typeof route.query.shelf === 'string' ? route.query.shelf.toUpperCase() : ''
  if (activeShelfCode.value && queryShelf !== activeShelfCode.value) {
    void router.replace({ path: '/shelves', query: { shelf: activeShelfCode.value } })
  }
}

async function refreshLevelSilent(): Promise<void> {
  if (!levelOpen.value || !levelCode.value) return
  const code = levelCode.value
  try {
    const detail = await getShelfLevel(code)
    if (levelOpen.value && levelCode.value === code) {
      levelDetail.value = detail
      const shelf = shelves.value.find((s) => s.levels.some((l) => l.code === code))
      if (shelf) activeShelfCode.value = shelf.code
    }
  } catch {
    /* 静默刷新失败保留已有层书单，下次打开或操作时重试 */
  }
}

/* ------------------------------ 书架切换 / 层书单 ------------------------------ */

function selectShelf(code: string): void {
  activeShelfCode.value = code
  void router.replace({ path: '/shelves', query: { shelf: code } })
}

function openLevel(code: string): void {
  levelCode.value = code
  levelDetail.value = null
  levelError.value = ''
  levelOpen.value = true
  levelLoading.value = true
  deleteLevelCode.value = ''
  void (async () => {
    try {
      const detail = await getShelfLevel(code)
      if (levelCode.value === code) {
        levelDetail.value = detail
        const shelf = shelves.value.find((s) => s.levels.some((l) => l.code === code))
        if (shelf) activeShelfCode.value = shelf.code
      }
    } catch (err) {
      if (levelCode.value === code) levelError.value = errorMessageOf(err, '本层书单加载失败')
    } finally {
      if (levelCode.value === code) levelLoading.value = false
    }
  })()
}

function retryLevel(): void {
  openLevel(levelCode.value)
}

function onLevelPhotoUpdated(url: string | null): void {
  if (levelDetail.value) levelDetail.value.photo_url = url
  const shelf = shelves.value.find((s) => s.levels.some((l) => l.code === levelCode.value))
  const level = shelf?.levels.find((l) => l.code === levelCode.value)
  if (level) level.photo_url = url
}

function goScan(): void {
  const code = levelCode.value
  levelOpen.value = false
  void router.push({ path: '/scan', query: { mode: 'continuous', level: code } })
}

function goBook(editionId: number): void {
  levelOpen.value = false
  void router.push(`/books/${editionId}`)
}

/* ------------------------------ 层内上移 / 下移 / 移动 ------------------------------ */

function canReorder(book: ShelfBook, direction: 'up' | 'down'): boolean {
  const list = levelBooks.value
  const index = list.findIndex((item) => item.copy_id === book.copy_id)
  if (index < 0) return false
  return direction === 'up' ? index > 0 : index < list.length - 1
}

async function doReorder(book: ShelfBook, direction: 'up' | 'down'): Promise<void> {
  if (reorderBusy.value !== null || !canReorder(book, direction)) return
  reorderBusy.value = book.copy_id
  try {
    await reorderCopy(book.copy_id, direction)
    showToast(direction === 'up' ? '已上移一位' : '已下移一位', 'success')
    await refreshShelvesOnly().catch(() => undefined)
    await refreshLevelSilent()
  } catch (err) {
    toastError(err, direction === 'up' ? '上移失败，请稍后重试' : '下移失败，请稍后重试')
    // 409（已在最前/最后等）时同步最新顺序，避免界面与后端不一致。
    await refreshShelvesOnly().catch(() => undefined)
    await refreshLevelSilent()
  } finally {
    reorderBusy.value = null
  }
}

function openMove(book: ShelfBook): void {
  if (reorderBusy.value !== null) return
  copyOpBookTitle.value = book.title || ''
  copyOpMode.value = 'move'
  copyOpTarget.value = {
    id: book.copy_id,
    edition_id: book.edition_id,
    volume_label: book.volume_label ?? null,
    status: 'on_shelf',
    shelf_level_code: levelDetail.value?.code || levelCode.value,
    shelf_order: book.shelf_order,
    location_label: `左起第 ${book.shelf_order ?? '—'} 本`,
  }
  copyOpOpen.value = true
  // 打开弹层时同步最新层册数供选择；失败不阻塞操作。
  void refreshShelvesOnly().catch(() => undefined)
}

function closeCopyOp(): void {
  copyOpOpen.value = false
  copyOpMode.value = null
  copyOpTarget.value = null
  copyOpBookTitle.value = ''
}

async function onCopyOpDone(payload: { mode: CopyOperationMode; copy: { shelf_level_code?: string | null } }): Promise<void> {
  const destination = payload.copy?.shelf_level_code || ''
  closeCopyOp()
  showToast(destination ? `已移动到 ${destination} 末尾` : '位置已更新', 'success')
  await refreshShelvesOnly().catch(() => undefined)
  await refreshLevelSilent()
}

/* ------------------------------ 管理抽屉：新增 / 重命名 / 删除书架 ------------------------------ */

function openManage(): void {
  manageError.value = ''
  manageExpanded.value = activeShelfCode.value || sortedShelves.value[0]?.code || ''
  renamingCode.value = ''
  deleteShelfCode.value = ''
  deleteLevelCode.value = ''
  addShelfCode.value = ''
  addShelfName.value = ''
  addShelfLevels.value = 3
  manageOpen.value = true
  void refreshShelvesOnly().catch(() => undefined)
}

function closeManage(): void {
  if (manageBusy.value) return
  manageOpen.value = false
}

function shelfTotal(shelf: Shelf): number {
  return (shelf.levels ?? []).reduce((sum, level) => sum + (level.book_count || 0), 0)
}

function canDeleteShelf(shelf: Shelf): boolean {
  return shelfTotal(shelf) === 0
}

function canDeleteLevel(shelf: Shelf, level: ShelfLevel): boolean {
  return (level.book_count || 0) === 0 && (shelf.levels?.length ?? 0) > 3
}

function levelDeleteHint(shelf: Shelf, level: ShelfLevel): string {
  if ((level.book_count || 0) > 0) return '有在架藏书，不能删除'
  if ((shelf.levels?.length ?? 0) <= 3) return '每架至少保留 3 层'
  return ''
}

function canAddLevel(shelf: Shelf): boolean {
  return (shelf.levels?.length ?? 0) < 5
}

function sortedLevelsOf(shelf: Shelf): ShelfLevel[] {
  return [...(shelf.levels ?? [])].sort((a, b) => (a.level_no ?? 0) - (b.level_no ?? 0))
}

function toggleManageShelf(code: string): void {
  manageExpanded.value = manageExpanded.value === code ? '' : code
  renamingCode.value = ''
  deleteShelfCode.value = ''
  deleteLevelCode.value = ''
  manageError.value = ''
}

function onAddShelfCodeInput(): void {
  addShelfCode.value = addShelfCode.value.toUpperCase().replace(/[^A-Z]/g, '').slice(0, 1)
  manageError.value = ''
}

function startRename(shelf: Shelf): void {
  renamingCode.value = shelf.code
  renameValue.value = shelf.name
  deleteShelfCode.value = ''
  deleteLevelCode.value = ''
  manageError.value = ''
}

function cancelRename(): void {
  renamingCode.value = ''
  renameValue.value = ''
  manageError.value = ''
}

async function doAddShelf(): Promise<void> {
  if (manageBusy.value) return
  const code = addShelfCode.value.toUpperCase()
  manageError.value = ''
  if (!/^[A-Z]$/.test(code)) {
    manageError.value = '书架代码必须是单个大写字母 A–Z'
    return
  }
  if (addShelfCodeTaken.value) {
    manageError.value = `${code} 架已存在，请更换代码`
    return
  }
  manageBusy.value = true
  try {
    const response = await createShelf({
      code,
      name: addShelfName.value.trim() || undefined,
      levels: addShelfLevels.value,
    })
    await refreshShelvesOnly()
    const created = response.shelf
    activeShelfCode.value = created?.code || code
    manageExpanded.value = created?.code || code
    addShelfCode.value = ''
    addShelfName.value = ''
    addShelfLevels.value = 3
    showToast(`已新增 ${created?.name || `${code} 号书架`}（${created?.levels?.length ?? addShelfLevels.value} 层）`, 'success')
    if (activeShelfCode.value) {
      void router.replace({ path: '/shelves', query: { shelf: activeShelfCode.value } })
    }
  } catch (err) {
    manageError.value = errorMessageOf(err, '新增书架失败，请稍后重试')
  } finally {
    manageBusy.value = false
  }
}

async function doRename(shelf: Shelf): Promise<void> {
  if (manageBusy.value) return
  const name = renameValue.value.trim()
  manageError.value = ''
  if (!name) {
    manageError.value = '书架名称不能为空'
    return
  }
  if (name === shelf.name) {
    cancelRename()
    return
  }
  manageBusy.value = true
  try {
    await renameShelf(shelf.code, name)
    await refreshShelvesOnly()
    renamingCode.value = ''
    renameValue.value = ''
    showToast(`已重命名为「${name}」`, 'success')
  } catch (err) {
    manageError.value = errorMessageOf(err, '重命名失败，请稍后重试')
  } finally {
    manageBusy.value = false
  }
}

function askDeleteShelf(shelf: Shelf): void {
  manageError.value = ''
  deleteLevelCode.value = ''
  deleteShelfCode.value = shelf.code
}

async function doDeleteShelf(shelf: Shelf): Promise<void> {
  if (manageBusy.value) return
  manageError.value = ''
  manageBusy.value = true
  try {
    const result = await deleteShelf(shelf.code)
    await refreshShelvesOnly()
    deleteShelfCode.value = ''
    if (!manageExpanded.value || manageExpanded.value === shelf.code) {
      manageExpanded.value = activeShelfCode.value || sortedShelves.value[0]?.code || ''
    }
    showToast(
      `已删除 ${shelf.code} 架${result.deleted_levels?.length ? `（${result.deleted_levels.length} 个空层）` : ''}`,
      'success',
    )
  } catch (err) {
    manageError.value = errorMessageOf(err, '删除书架失败，请稍后重试')
  } finally {
    manageBusy.value = false
  }
}

/* ------------------------------ 管理抽屉：新增 / 删除层 ------------------------------ */

async function doAddLevel(shelf: Shelf): Promise<void> {
  if (manageBusy.value) return
  manageError.value = ''
  if (!canAddLevel(shelf)) {
    manageError.value = `${shelf.code} 架已达 5 层上限`
    return
  }
  manageBusy.value = true
  try {
    const response = await addShelfLevel(shelf.code)
    await refreshShelvesOnly()
    manageExpanded.value = shelf.code
    const newest = sortedLevelsOf(response.shelf)[(response.shelf.levels?.length ?? 1) - 1]
    showToast(`已新增层 ${newest?.code || ''}`, 'success')
  } catch (err) {
    manageError.value = errorMessageOf(err, '新增层失败，请稍后重试')
  } finally {
    manageBusy.value = false
  }
}

function askDeleteLevel(shelf: Shelf, level: ShelfLevel): void {
  manageError.value = ''
  deleteShelfCode.value = ''
  if (!canDeleteLevel(shelf, level)) {
    manageError.value = levelDeleteHint(shelf, level)
    return
  }
  deleteLevelCode.value = level.code
}

function cancelDeleteLevel(): void {
  deleteLevelCode.value = ''
  manageError.value = ''
}

async function doDeleteLevel(shelf: Shelf, level: ShelfLevel): Promise<void> {
  if (manageBusy.value) return
  manageError.value = ''
  manageBusy.value = true
  try {
    await deleteShelfLevel(shelf.code, level.code)
    await refreshShelvesOnly()
    deleteLevelCode.value = ''
    manageExpanded.value = shelf.code
    showToast(`已删除空层 ${level.code}，后续层已重新编号`, 'success')
    await refreshLevelSilent()
  } catch (err) {
    manageError.value = errorMessageOf(err, '删除层失败，请稍后重试')
  } finally {
    manageBusy.value = false
  }
}

onMounted(() => {
  void loadShelves()
  void getRearrangeStatus()
    .then((st) => {
      rearrangeStatus.value = st
    })
    .catch(() => {
      rearrangeStatus.value = null
    })
})
</script>

<template>
  <div class="page page--narrow shelves-page">
    <PageHeader title="书架">
      <template #right>
        <button
          v-if="rearrangeEnabled"
          type="button"
          class="shelves-manage-btn shelves-rearrange-btn"
          :class="{ 'is-active': Boolean(rearrangeActive) }"
          aria-label="整理书架"
          :title="rearrangeActive ? '有进行中的整理任务，点击继续' : '拍照整理书架（大调整后自动更新位置）'"
          data-rearrange-entry
          @click="openRearrange"
        >
          <Icon :name="rearrangeActive ? 'lock' : 'layers'" :size="17" />
          <span>{{ rearrangeActive ? '整理中' : '整理书架' }}</span>
        </button>
        <button
          type="button"
          class="shelves-manage-btn"
          aria-label="书架管理"
          title="书架管理（新增/重命名/删除书架与层）"
          @click="openManage"
        >
          <Icon name="tune" :size="17" />
          <span>管理</span>
        </button>
      </template>
    </PageHeader>

    <div v-if="loading" class="shelves-loading" aria-hidden="true">
      <div class="skeleton" style="height: 44px; border-radius: 11px" />
      <div class="skeleton" style="height: 16px; width: 46%; margin-top: 24px" />
      <div v-for="n in 5" :key="n" class="shelves-skeleton-row">
        <div class="skeleton" style="height: 16px; width: 44px" />
        <div class="skeleton" style="height: 36px; flex: 1; margin-left: 18px" />
      </div>
    </div>

    <div v-else-if="error" class="empty">
      <span class="empty__icon"><Icon name="case" :size="24" /></span>
      <p class="empty__title">书架加载失败</p>
      <p class="empty__desc">{{ error }}</p>
      <div class="empty__actions">
        <button type="button" class="btn btn--primary btn--sm" @click="loadShelves">重新加载</button>
      </div>
    </div>

    <div v-else-if="!sortedShelves.length" class="empty">
      <span class="empty__icon"><Icon name="case" :size="24" /></span>
      <p class="empty__title">还没有书架</p>
      <p class="empty__desc">点击右上角「管理」新增第一个书架；新书架默认 3 层，可在 3–5 层之间调整。</p>
      <div class="empty__actions">
        <button type="button" class="btn btn--primary btn--sm" @click="openManage">
          <Icon name="plus" :size="15" />新增书架
        </button>
        <button type="button" class="btn btn--outline btn--sm" @click="loadShelves">刷新</button>
      </div>
    </div>

    <template v-else>
      <!-- 书架切换 -->
      <div class="seg shelves-seg" role="tablist" aria-label="选择书架">
        <button
          v-for="shelf in sortedShelves"
          :key="shelf.code"
          type="button"
          role="tab"
          class="seg__item"
          :class="{ 'is-active': activeShelf?.code === shelf.code }"
          :aria-selected="activeShelf?.code === shelf.code"
          @click="selectShelf(shelf.code)"
        >
          {{ shelf.code }} 架
        </button>
      </div>

      <!-- 概览 -->
      <div class="shelves-overview">
        <div class="shelves-overview__main">
          <h2 class="shelves-overview__name">{{ activeShelf?.name || `${activeShelf?.code || ''} 号书架` }}</h2>
          <p class="shelves-overview__meta">
            <span>{{ activeLevels.length }} 层</span>
            <span class="shelves-overview__sep">·</span>
            <span>{{ activeTotal }} 册</span>
            <span class="shelves-overview__sep">·</span>
            <span>按层位从左到右排列</span>
          </p>
        </div>
        <div class="shelves-overview__mark" aria-hidden="true">
          <Icon name="case" :size="22" />
        </div>
      </div>

      <!-- 层列表 -->
      <div class="level-list">
        <button
          v-for="level in activeLevels"
          :key="level.code"
          type="button"
          class="level-row"
          :aria-label="`${level.code}，${level.book_count} 册，查看本层书单`"
          @click="openLevel(level.code)"
        >
          <span class="level-row__label">
            <span class="level-row__code mono">{{ level.code }}</span>
            <span class="level-row__count">{{ level.book_count }} 册</span>
          </span>
          <span class="level-row__spines">
            <SpineRow v-if="level.book_count > 0" :count="level.book_count" :seed="level.code" :max="22" />
            <span v-else class="level-row__empty">此层暂无藏书</span>
          </span>
          <Icon name="go" :size="16" class="level-row__arrow" />
        </button>
      </div>

      <p class="shelves-foot">
        每层按从左到右计数；新书扫码入库时自动追加到所选层的末尾。点开层位可查看本层书单、调整层内顺序或移动位置；右上角「管理」可维护书架与层。
      </p>
    </template>

    <!-- 层位书单抽屉 -->
    <BaseSheet
      :open="levelOpen"
      :title="levelTitle"
      :subtitle="levelSubtitle"
      size="md"
      @close="levelOpen = false"
    >
      <div v-if="levelLoading" class="loading-block">
        <span class="spinner" aria-hidden="true" />正在读取本层书单…
      </div>
      <div v-else-if="levelError" class="empty" style="padding: 28px 12px">
        <p class="empty__title">本层书单加载失败</p>
        <p class="empty__desc">{{ levelError }}</p>
        <div class="empty__actions">
          <button type="button" class="btn btn--primary btn--sm" @click="retryLevel">重新加载</button>
        </div>
      </div>
      <template v-else-if="levelDetail">
        <LevelPhotoPanel
          :level-code="levelDetail.code"
          :photo-url="levelDetail.photo_url"
          @updated="onLevelPhotoUpdated"
        />
        <SpineRow :count="levelDetail.book_count" :seed="levelDetail.code" :max="24" style="margin-bottom: 14px" />
        <div class="section-head" style="margin-top: 6px">
          <h3 class="section-title">本层图书</h3>
          <span class="section-hint">{{ levelDetail.book_count }} 册 · 按从左到右排列</span>
        </div>
        <div v-if="levelBooks.length" class="level-books">
          <div v-for="(book, index) in levelBooks" :key="book.copy_id" class="level-book-item">
            <button type="button" class="level-book" @click="goBook(book.edition_id)">
              <BookCover
                :book="{ title: book.title, authors: book.authors, cover_url: book.cover_url, edition_statement: book.edition_statement }"
                small
              />
              <span class="level-book__main">
                <span class="level-book__title clamp-1">{{ book.title || '书名待补充' }}</span>
                <span class="level-book__sub">
                  左起第 {{ book.shelf_order ?? '—' }} 本
                  <template v-if="book.volume_label"> · 分册「{{ book.volume_label }}」</template>
                  <template v-if="book.edition_statement"> · {{ book.edition_statement }}</template>
                </span>
              </span>
              <Icon name="go" :size="15" class="level-book__arrow" />
            </button>
            <div class="level-book__ops">
              <button
                type="button"
                class="btn btn--outline btn--xs"
                :disabled="reorderBusy !== null || index === 0"
                :title="index === 0 ? '已在最前面' : '上移一位'"
                @click="doReorder(book, 'up')"
              >
                <span v-if="reorderBusy === book.copy_id" class="spinner spinner--sm" aria-hidden="true" />
                <Icon v-else name="up" :size="13" />上移
              </button>
              <button
                type="button"
                class="btn btn--outline btn--xs"
                :disabled="reorderBusy !== null || index === levelBooks.length - 1"
                :title="index === levelBooks.length - 1 ? '已在最后面' : '下移一位'"
                @click="doReorder(book, 'down')"
              >
                <Icon name="down" :size="13" />下移
              </button>
              <button
                type="button"
                class="btn btn--outline btn--xs"
                :disabled="reorderBusy !== null"
                title="移动位置（选择目标层）"
                @click="openMove(book)"
              >
                <Icon name="swap" :size="13" />移动位置
              </button>
            </div>
          </div>
        </div>
        <div v-else class="level-empty-block">
          <span class="empty__icon"><Icon name="case" :size="22" /></span>
          <p class="empty__title">此层暂无藏书</p>
          <p class="empty__desc">空层不影响层号；可以从这里直接向本层扫码录入第一本。</p>
        </div>
        <p v-if="levelBooks.length > 1" class="hint" style="margin-top: 10px">
          上移/下移只调整本层左起顺序；「移动位置」可改到任意层的末尾（含本层末尾）。操作后自动重新连续编号。
        </p>
      </template>
      <template #footer>
        <button type="button" class="btn btn--primary" @click="goScan">
          <Icon name="scan" :size="17" />向本层扫码录入
        </button>
      </template>
    </BaseSheet>

    <!-- 移动位置（复用实体册操作弹层） -->
    <CopyOperationSheet
      :open="copyOpOpen"
      :mode="copyOpMode"
      :target="copyOpTarget"
      :shelves="shelves"
      :book-title="copyOpBookTitle"
      @close="closeCopyOp"
      @done="onCopyOpDone"
    />

    <!-- 书架管理 -->
    <BaseSheet
      :open="manageOpen"
      title="书架管理"
      subtitle="新增 / 重命名 / 删除书架与层；有在架藏书的层与书架不可删除"
      size="lg"
      :dismissible="!manageBusy"
      @close="closeManage"
    >
      <div class="manage" data-shelf-manage>
        <p v-if="manageError" class="form-error" role="alert">
          <Icon name="alert" :size="14" class="form-error__icon" /><span>{{ manageError }}</span>
        </p>

        <!-- 新增书架 -->
        <section class="manage-add" aria-label="新增书架">
          <div class="manage-section-head">
            <h3 class="manage-section-title">新增书架</h3>
            <span class="hint">代码为单个大写字母 A–Z，全局唯一</span>
          </div>
          <div class="manage-add__grid">
            <label class="form-field manage-add__code">
              <span class="form-label">代码</span>
              <input
                v-model="addShelfCode"
                class="form-input mono"
                type="text"
                maxlength="1"
                placeholder="如 F"
                autocomplete="off"
                autocapitalize="characters"
                :disabled="manageBusy"
                @input="onAddShelfCodeInput"
              />
            </label>
            <label class="form-field manage-add__name">
              <span class="form-label">名称 <span class="form-label__opt">可选</span></span>
              <input
                v-model="addShelfName"
                class="form-input"
                type="text"
                maxlength="30"
                :placeholder="addShelfCode ? `${addShelfCode} 号书架` : '默认「X 号书架」'"
                :disabled="manageBusy"
              />
            </label>
            <label class="form-field manage-add__levels">
              <span class="form-label">层数</span>
              <select v-model.number="addShelfLevels" class="form-select" :disabled="manageBusy">
                <option :value="3">3 层</option>
                <option :value="4">4 层</option>
                <option :value="5">5 层</option>
              </select>
            </label>
            <button
              type="button"
              class="btn btn--primary btn--sm manage-add__btn"
              :disabled="manageBusy || !addShelfCode || addShelfCodeTaken"
              @click="doAddShelf"
            >
              <span v-if="manageBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
              <Icon v-else name="plus" :size="14" />新增书架
            </button>
          </div>
          <p v-if="addShelfCodeTaken" class="manage-inline-hint">已存在 {{ addShelfCode }} 架，请更换代码。</p>
          <p v-else class="hint">新书架默认创建对应层（如 F01–F03）；创建后可在下方继续新增层（最多 5 层）或删除空层（最少保留 3 层）。</p>
        </section>

        <!-- 书架与层 -->
        <section class="manage-shelves" aria-label="书架与层">
          <article
            v-for="shelf in sortedShelves"
            :key="shelf.code"
            class="manage-shelf"
            :class="{ 'is-expanded': manageExpanded === shelf.code }"
          >
            <div class="manage-shelf__head">
              <button
                type="button"
                class="manage-shelf__toggle"
                :aria-expanded="manageExpanded === shelf.code"
                :aria-label="`${shelf.name}，${shelf.levels.length} 层，${shelfTotal(shelf)} 册`"
                @click="toggleManageShelf(shelf.code)"
              >
                <span class="manage-shelf__code mono">{{ shelf.code }}</span>
                <span class="manage-shelf__name">{{ shelf.name }}</span>
                <span class="manage-shelf__meta">{{ shelf.levels.length }} 层 · {{ shelfTotal(shelf) }} 册</span>
                <Icon
                  name="down"
                  :size="15"
                  class="manage-shelf__chev"
                  :class="{ 'is-open': manageExpanded === shelf.code }"
                />
              </button>
              <div class="manage-shelf__tools">
                <button
                  type="button"
                  class="btn btn--ghost btn--xs"
                  :disabled="manageBusy"
                  aria-label="重命名书架"
                  @click="startRename(shelf)"
                >
                  <Icon name="pen" :size="13" />重命名
                </button>
                <button
                  type="button"
                  class="btn btn--ghost btn--xs manage-danger"
                  :disabled="manageBusy || !canDeleteShelf(shelf)"
                  :title="canDeleteShelf(shelf) ? '删除空书架' : '任一层有在架藏书，不能删除'"
                  aria-label="删除书架"
                  @click="askDeleteShelf(shelf)"
                >
                  <Icon name="trash" :size="13" />删除
                </button>
              </div>
            </div>
            <p v-if="!canDeleteShelf(shelf)" class="manage-shelf__why">
              <Icon name="lock" :size="12" />有 {{ shelfTotal(shelf) }} 册在架藏书，不能删除该书架
            </p>

            <!-- 重命名 -->
            <div v-if="renamingCode === shelf.code" class="manage-inline">
              <input
                v-model="renameValue"
                class="form-input"
                type="text"
                maxlength="40"
                placeholder="书架名称"
                aria-label="新的书架名称"
                :disabled="manageBusy"
                @keyup.enter="doRename(shelf)"
              />
              <button
                type="button"
                class="btn btn--primary btn--xs"
                :disabled="manageBusy || !renameValue.trim()"
                @click="doRename(shelf)"
              >
                保存
              </button>
              <button type="button" class="btn btn--outline btn--xs" :disabled="manageBusy" @click="cancelRename">
                取消
              </button>
            </div>

            <!-- 删除书架确认 -->
            <div v-if="deleteShelfCode === shelf.code" class="manage-confirm">
              <p>
                确认删除空书架「{{ shelf.name }}」？将级联删除其 {{ shelf.levels.length }} 个空层，操作不可恢复。
              </p>
              <div class="manage-confirm__actions">
                <button
                  type="button"
                  class="btn btn--outline btn--xs"
                  :disabled="manageBusy"
                  @click="deleteShelfCode = ''"
                >
                  取消
                </button>
                <button
                  type="button"
                  class="btn btn--danger btn--xs"
                  :disabled="manageBusy"
                  @click="doDeleteShelf(shelf)"
                >
                  <span v-if="manageBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
                  确认删除
                </button>
              </div>
            </div>

            <!-- 层管理 -->
            <div v-if="manageExpanded === shelf.code" class="manage-levels">
              <div v-for="level in sortedLevelsOf(shelf)" :key="level.code" class="manage-level-wrap">
                <div class="manage-level">
                  <span class="manage-level__code mono">{{ level.code }}</span>
                  <span class="manage-level__info">第 {{ level.level_no }} 层 · {{ level.book_count }} 册</span>
                  <span v-if="levelDeleteHint(shelf, level)" class="manage-level__why">
                    <Icon name="lock" :size="11" />{{ levelDeleteHint(shelf, level) }}
                  </span>
                  <button
                    type="button"
                    class="btn btn--ghost btn--xs manage-danger"
                    :disabled="manageBusy || !canDeleteLevel(shelf, level)"
                    :title="levelDeleteHint(shelf, level) || '删除空层'"
                    :aria-label="`删除层 ${level.code}`"
                    @click="askDeleteLevel(shelf, level)"
                  >
                    <Icon name="trash" :size="13" />删除层
                  </button>
                </div>
                <div v-if="deleteLevelCode === level.code" class="manage-confirm manage-confirm--level">
                  <p>
                    确认删除空层 <b class="mono">{{ level.code }}</b>？删除中间层后，后续层将自动重新编号（层码与在架书位置同步更新），不可恢复。
                  </p>
                  <div class="manage-confirm__actions">
                    <button type="button" class="btn btn--outline btn--xs" :disabled="manageBusy" @click="cancelDeleteLevel">
                      取消
                    </button>
                    <button
                      type="button"
                      class="btn btn--danger btn--xs"
                      :disabled="manageBusy"
                      @click="doDeleteLevel(shelf, level)"
                    >
                      <span v-if="manageBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
                      确认删除层
                    </button>
                  </div>
                </div>
              </div>

              <div class="manage-levels__foot">
                <button
                  type="button"
                  class="btn btn--outline btn--xs"
                  :disabled="manageBusy || !canAddLevel(shelf)"
                  :title="canAddLevel(shelf) ? '在末尾追加一层' : '每架最多 5 层'"
                  @click="doAddLevel(shelf)"
                >
                  <span v-if="manageBusy" class="spinner spinner--sm" aria-hidden="true" />
                  <Icon v-else name="plus" :size="13" />
                  {{ canAddLevel(shelf) ? '新增层' : '已达 5 层上限' }}
                </button>
                <span v-if="!canAddLevel(shelf)" class="manage-level__why">每架最多 5 层</span>
                <span v-else class="hint">在末尾追加下一层；每架最少保留 3 层、最多 5 层。</span>
              </div>
            </div>
          </article>
        </section>

        <div class="manage-rules">
          <p><Icon name="info" :size="14" /><span>有在架藏书的层 / 书架不可删除；需先把实体册移动、卖出或重新上架。</span></p>
          <p><Icon name="info" :size="14" /><span>删除中间层后，后续层自动重新编号并同步在架位置；被删层的在架书为 0 时才会允许删除。</span></p>
          <p><Icon name="info" :size="14" /><span>层内顺序与移动操作在层书单抽屉中进行；每架 3–5 层，新增书架默认 3 层。</span></p>
        </div>
      </div>

      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="manageBusy" @click="closeManage">完成</button>
      </template>
    </BaseSheet>
  </div>
</template>

<style scoped>
.shelves-page {
  padding-bottom: 32px;
}

.shelves-manage-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 36px;
  padding: 0 10px;
  border-radius: 9px;
  color: var(--color-green);
  font-size: 12.5px;
  font-weight: 650;
  background: var(--color-green-soft);
  transition: background 0.16s ease;
}

.shelves-manage-btn:hover {
  background: #dcefe6;
}

.shelves-seg {
  margin: 2px 0 18px;
  overflow-x: auto;
}

.shelves-seg .seg__item {
  min-height: 36px;
  font-size: 13.5px;
}

.shelves-overview {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
}

.shelves-overview__name {
  font-size: 16px;
  font-weight: 700;
  line-height: 1.45;
}

.shelves-overview__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  margin-top: 3px;
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.5;
}

.shelves-overview__sep {
  color: #c2c9c5;
}

.shelves-overview__mark {
  width: 38px;
  height: 38px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--color-green-soft);
  color: var(--color-green);
  flex-shrink: 0;
}

.level-list {
  border-top: 1px solid var(--color-line);
}

.level-row {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  min-height: 83px;
  padding: 10px 2px;
  border-bottom: 1px solid var(--color-line);
  text-align: left;
  transition: background 0.16s ease;
}

.level-row:hover {
  background: #fbfcfb;
}

.level-row__label {
  flex: 0 0 52px;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.level-row__code {
  font-size: 17px;
  font-weight: 700;
  color: var(--color-green);
  letter-spacing: 0.3px;
  line-height: 1.3;
}

.level-row__count {
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.4;
}

.level-row__spines {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: flex-end;
}

.level-row__spines :deep(.spine-row) {
  width: 100%;
}

.level-row__empty {
  display: flex;
  align-items: center;
  width: 100%;
  height: 51px;
  font-size: 12px;
  color: #9aa39e;
  border-bottom: 3px solid #e3e7e5;
}

.level-row__arrow {
  color: #97a19c;
  flex-shrink: 0;
}

.shelves-foot {
  margin-top: 18px;
  font-size: 11.5px;
  line-height: 1.7;
  color: #98a19c;
}

.shelves-loading {
  padding-top: 8px;
}

.shelves-skeleton-row {
  display: flex;
  align-items: center;
  min-height: 76px;
  border-bottom: 1px solid var(--color-line);
}

/* 层书单 */
.level-books {
  display: flex;
  flex-direction: column;
}

.level-book-item {
  padding: 9px 8px;
  margin: 0 -8px;
  border-bottom: 1px solid var(--color-line);
  border-radius: 10px;
}

.level-book-item:last-child {
  border-bottom: 0;
}

.level-book {
  display: flex;
  align-items: center;
  gap: 11px;
  width: 100%;
  text-align: left;
  border-radius: 8px;
  transition: opacity 0.16s ease;
}

.level-book:hover {
  opacity: 0.78;
}

.level-book__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.level-book__title {
  font-size: 14px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--color-ink);
}

.level-book__sub {
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.45;
}

.level-book__arrow {
  color: #9aa39e;
  flex-shrink: 0;
}

.level-book__ops {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 7px;
  padding-left: 50px;
}

.level-book__ops .btn {
  gap: 3px;
  min-height: 30px;
  padding: 0 8px;
  font-size: 11.5px;
  color: #5d6a64;
}

.level-book__ops .btn:hover:not(:disabled) {
  color: var(--color-green);
  border-color: #b9cdc4;
}

.level-empty-block {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 7px;
  padding: 30px 16px;
}

.level-empty-block .empty__icon {
  margin-bottom: 0;
}

/* 管理抽屉 */
.manage {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.manage-add {
  border: 1px solid var(--color-line);
  border-radius: 14px;
  background: #fafcfb;
  padding: 11px 12px;
}

.manage-section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}

.manage-section-title {
  margin: 0;
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
}

.manage-add__grid {
  display: grid;
  grid-template-columns: 74px minmax(0, 1fr) 86px;
  gap: 8px;
  align-items: end;
}

.manage-add__btn {
  grid-column: 1 / -1;
  justify-content: center;
  gap: 4px;
}

.manage-add__code .form-input {
  text-align: center;
  text-transform: uppercase;
  font-weight: 700;
  letter-spacing: 0.08em;
}

.manage-add .hint {
  display: block;
  margin-top: 7px;
  font-size: 11px;
  line-height: 1.6;
}

.manage-inline-hint {
  margin: 6px 0 0;
  font-size: 11.5px;
  color: var(--color-danger);
}

.manage-shelves {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.manage-shelf {
  border: 1px solid var(--color-line);
  border-radius: 13px;
  background: #fff;
  overflow: hidden;
}

.manage-shelf.is-expanded {
  border-color: #cfe0d8;
  box-shadow: 0 2px 10px rgba(12, 45, 32, 0.04);
}

.manage-shelf__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 9px 10px;
  flex-wrap: wrap;
}

.manage-shelf__toggle {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
  flex: 1;
  text-align: left;
  min-height: 32px;
}

.manage-shelf__code {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 8px;
  background: var(--color-green-soft);
  color: var(--color-green);
  font-size: 12.5px;
  font-weight: 700;
  flex-shrink: 0;
}

.manage-shelf__name {
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.manage-shelf__meta {
  font-size: 11px;
  color: var(--color-muted);
  font-family: var(--font-mono);
  white-space: nowrap;
}

.manage-shelf__chev {
  color: #97a19c;
  flex-shrink: 0;
  transition: transform 0.16s ease;
}

.manage-shelf__chev.is-open {
  transform: rotate(180deg);
}

.manage-shelf__tools {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}

.manage-shelf__tools .btn {
  gap: 3px;
  min-height: 30px;
  padding: 0 6px;
  font-size: 11.5px;
}

/* 360px 窄屏：操作按钮换到第二行，避免书架名称被压缩成省略号 */
@media (max-width: 389px) {
  .manage-shelf__tools {
    width: 100%;
    justify-content: flex-end;
    padding-top: 1px;
  }

  .manage-shelf__name {
    flex: 1;
  }
}

.manage-danger {
  color: var(--color-danger);
}

.manage-danger:hover:not(:disabled) {
  background: #fdf1ef;
  color: var(--color-danger);
}

.manage-danger:disabled {
  color: #b9c0bc;
}

.manage-shelf__why {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 0 10px 8px;
  font-size: 10.5px;
  line-height: 1.45;
  color: #8b948f;
}

.manage-inline {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 0 10px 10px;
}

.manage-inline .form-input {
  flex: 1;
  min-width: 0;
  height: 34px;
}

.manage-confirm {
  margin: 0 10px 9px;
  padding: 9px 10px;
  border-radius: 10px;
  background: #fdf6f5;
  border: 1px solid #f0c9c4;
}

.manage-confirm p {
  margin: 0 0 7px;
  font-size: 11.5px;
  line-height: 1.6;
  color: #6b3a34;
}

.manage-confirm__actions {
  display: flex;
  gap: 6px;
  justify-content: flex-end;
  flex-wrap: wrap;
}

.manage-confirm--level {
  margin: 0 0 8px;
}

.manage-levels {
  border-top: 1px solid var(--color-line);
  padding: 6px 10px 9px;
  background: #fcfdfd;
}

.manage-level-wrap {
  border-bottom: 1px solid #f0f2f1;
  padding: 2px 0;
}

.manage-level-wrap:last-of-type {
  border-bottom: 0;
}

.manage-level {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  min-height: 38px;
  padding: 3px 0;
}

.manage-level__code {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--color-green);
  min-width: 32px;
}

.manage-level__info {
  font-size: 11.5px;
  color: #5c6963;
  font-family: var(--font-mono);
}

.manage-level__why {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 10.5px;
  color: #8b948f;
}

.manage-level .btn {
  margin-left: auto;
  gap: 3px;
  min-height: 28px;
  padding: 0 6px;
  font-size: 11px;
}

.manage-levels__foot {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 7px;
}

.manage-levels__foot .btn {
  gap: 3px;
  min-height: 30px;
  font-size: 11.5px;
}

.manage-levels__foot .hint {
  font-size: 10.5px;
}

.manage-rules {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding: 9px 10px;
  border-radius: 11px;
  background: var(--color-mist);
}

.manage-rules p {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin: 0;
  font-size: 11px;
  line-height: 1.6;
  color: #5b6862;
}

.manage-rules p :deep(svg) {
  flex-shrink: 0;
  margin-top: 2px;
  color: #7e8b85;
}

@media (min-width: 768px) {
  .manage-add__grid {
    grid-template-columns: 90px minmax(0, 1fr) 110px auto;
  }

  .manage-add__btn {
    grid-column: auto;
  }
}

@media (min-width: 1024px) {
  .level-row {
    min-height: 86px;
    padding: 12px 6px;
  }

  .level-row:hover {
    background: #f8faf9;
  }

  .shelves-manage-btn {
    height: 38px;
    padding: 0 12px;
  }
}
</style>
