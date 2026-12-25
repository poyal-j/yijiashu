<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import BaseSheet from '../components/BaseSheet.vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import PhotoCropSheet from '../components/PhotoCropSheet.vue'
import StatusPill from '../components/StatusPill.vue'
import {
  applyRearrangeTask,
  cancelRearrangeTask,
  createRearrangeTask,
  deleteRearrangePhoto,
  getRearrangeStatus,
  getRearrangeTask,
  getRearrangeTasks,
  getShelves,
  insertRearrangeSlot,
  previewRearrangeScope,
  rebuildRearrangeLevel,
  recognizeRearrangePhoto,
  resolveRearrangeMissing,
  searchRearrangeEditions,
  undoRearrangeTask,
  updateRearrangePhoto,
  updateRearrangeSlot,
  uploadRearrangePhoto,
} from '../api'
import type { PillTone } from '../constants'
import { showToast, toastError } from '../toast'
import type {
  RearrangeBlocker,
  RearrangeCrop,
  RearrangeLevel,
  RearrangeMissingItem,
  RearrangePhoto,
  RearrangeScopePreview,
  RearrangeSearchCopy,
  RearrangeSearchItem,
  RearrangeSlot,
  RearrangeStatus,
  RearrangeTaskDetail,
  RearrangeTaskListItem,
  Shelf,
} from '../types'

const route = useRoute()
const router = useRouter()

const TASK_STATUS_LABEL: Record<string, string> = {
  draft: '待拍照',
  reviewing: '待校对',
  ready: '可应用',
  applied: '已应用',
  canceled: '已取消',
  undone: '已撤销',
}
const TASK_STATUS_TONE: Record<string, PillTone> = {
  draft: 'muted',
  reviewing: 'warn',
  ready: 'green',
  applied: 'green',
  canceled: 'muted',
  undone: 'warn',
}
const PHOTO_STATUS_LABEL: Record<string, string> = {
  pending: '待识别',
  recognized: '已识别',
  failed: '识别失败',
}
const PHOTO_STATUS_TONE: Record<string, PillTone> = {
  pending: 'muted',
  recognized: 'green',
  failed: 'danger',
}
const MAX_PHOTOS = 3

function errMsg(err: unknown, fallback: string): string {
  if (err instanceof Error && err.message) return err.message
  return fallback
}

function formatTime(value: string | null | undefined): string {
  if (!value) return '—'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return `${d.getMonth() + 1}月${d.getDate()}日 ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

function formatCost(value: number | undefined | null): string {
  const v = Number(value || 0)
  return `¥${v.toFixed(4)}`
}

/* ------------------------------ 基础状态 ------------------------------ */
const loading = ref(true)
const error = ref('')
const taskLoading = ref(false)
const status = ref<RearrangeStatus | null>(null)
const tasks = ref<RearrangeTaskListItem[]>([])
const shelves = ref<Shelf[]>([])
const task = ref<RearrangeTaskDetail | null>(null)
const selectedLevel = ref('')
const actionBusy = ref('')
const recognizingAll = ref(false)
const recognizingProgress = ref({ done: 0, total: 0 })
const recognizingId = ref<number | null>(null)

const enabled = computed(() => status.value?.enabled === true)
const activeTask = computed(() => status.value?.active_task ?? null)
const selectedLevelData = computed<RearrangeLevel | null>(() => task.value?.levels.find((lv) => lv.code === selectedLevel.value) ?? null)
const pendingPhotos = computed(() => (task.value?.photos ?? []).filter((p) => p.status !== 'recognized'))
const pendingPhotoCount = computed(() => pendingPhotos.value.length)
const anyBusy = computed(
  () =>
    taskLoading.value ||
    Boolean(actionBusy.value) ||
    recognizingAll.value ||
    recognizingId.value !== null ||
    cropBusy.value ||
    pickerBusy.value ||
    missingBusy.value ||
    applyBusy.value ||
    createBusy.value,
)
const missingLevelOptions = computed(() => (task.value?.levels ?? []).filter((lv) => lv.has_recognized_photo))
const applied = computed(() => task.value?.status === 'applied')

function pickDefaultLevel(force = false): void {
  if (!task.value) {
    selectedLevel.value = ''
    return
  }
  const levels = task.value.levels
  if (!levels.length) {
    selectedLevel.value = ''
    return
  }
  if (!force && selectedLevel.value && levels.some((lv) => lv.code === selectedLevel.value)) return
  const target =
    levels.find((lv) => lv.has_photo || lv.slot_count > 0) ??
    levels.find((lv) => lv.old_count > 0) ??
    levels[0]
  selectedLevel.value = target?.code ?? ''
}

async function refreshStatusAndTasks(): Promise<void> {
  try {
    const [st, list] = await Promise.all([getRearrangeStatus(), getRearrangeTasks()])
    status.value = st
    tasks.value = list.items
  } catch {
    /* 任务内刷新状态失败不打断主流程 */
  }
}

async function refreshTask(): Promise<void> {
  if (!task.value) return
  const id = task.value.id
  try {
    const fresh = await getRearrangeTask(id)
    if (!task.value || task.value.id !== id) return
    task.value = fresh
    pickDefaultLevel()
    if (!fresh.is_active) await refreshStatusAndTasks()
  } catch (err) {
    toastError(err, '刷新任务失败，请稍后重试')
  }
}

async function openTask(id: number, syncQuery = true): Promise<void> {
  if (taskLoading.value) return
  taskLoading.value = true
  error.value = ''
  try {
    const fresh = await getRearrangeTask(id)
    task.value = fresh
    selectedLevel.value = ''
    pickDefaultLevel(true)
    if (syncQuery) void router.replace({ path: '/rearrange', query: { task: String(id) } })
  } catch (err) {
    error.value = errMsg(err, '整理任务加载失败')
  } finally {
    taskLoading.value = false
  }
}

async function loadInitial(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const st = await getRearrangeStatus()
    status.value = st
    if (!st.enabled) {
      tasks.value = []
      task.value = null
      return
    }
    const [list, sh] = await Promise.all([getRearrangeTasks(), getShelves()])
    tasks.value = list.items
    shelves.value = sh.items
    const raw = Number(route.query.task)
    const queryId = Number.isFinite(raw) && raw > 0 ? raw : null
    const targetId = queryId ?? list.active_task_id
    if (targetId) {
      await openTask(targetId, queryId === null)
    } else {
      task.value = null
      selectedLevel.value = ''
    }
  } catch (err) {
    error.value = errMsg(err, '加载失败，请稍后重试')
  } finally {
    loading.value = false
  }
}

async function showLanding(): Promise<void> {
  task.value = null
  selectedLevel.value = ''
  if (route.query.task) void router.replace({ path: '/rearrange' })
  await refreshStatusAndTasks()
}

function goShelves(): void {
  void router.push('/shelves')
}

/* ------------------------------ 新建任务 ------------------------------ */
const createOpen = ref(false)
const createBusy = ref(false)
const createError = ref('')
const scopeType = ref<'all' | 'shelves' | 'levels'>('all')
const selectedShelves = ref<string[]>([])
const selectedLevels = ref<string[]>([])
const preview = ref<RearrangeScopePreview | null>(null)
const previewLoading = ref(false)
let previewTimer: number | undefined

const shelfLevelGroups = computed(() =>
  shelves.value.map((shelf) => ({
    code: shelf.code,
    name: shelf.name,
    levels: shelf.levels,
  })),
)

function scopePayload(): { scope_type: 'all' | 'shelves' | 'levels'; scope: Record<string, string[]> } {
  if (scopeType.value === 'shelves') return { scope_type: 'shelves', scope: { shelves: [...selectedShelves.value] } }
  if (scopeType.value === 'levels') return { scope_type: 'levels', scope: { levels: [...selectedLevels.value] } }
  return { scope_type: 'all', scope: {} }
}

function toggleShelf(code: string): void {
  selectedShelves.value = selectedShelves.value.includes(code)
    ? selectedShelves.value.filter((c) => c !== code)
    : [...selectedShelves.value, code]
}

function toggleLevel(code: string): void {
  selectedLevels.value = selectedLevels.value.includes(code)
    ? selectedLevels.value.filter((c) => c !== code)
    : [...selectedLevels.value, code]
}

async function loadPreview(): Promise<void> {
  if (!createOpen.value) return
  if (scopeType.value === 'shelves' && !selectedShelves.value.length) {
    preview.value = null
    return
  }
  if (scopeType.value === 'levels' && !selectedLevels.value.length) {
    preview.value = null
    return
  }
  previewLoading.value = true
  createError.value = ''
  try {
    preview.value = await previewRearrangeScope(scopePayload())
  } catch (err) {
    preview.value = null
    createError.value = errMsg(err, '范围预览失败，请稍后重试')
  } finally {
    previewLoading.value = false
  }
}

function schedulePreview(): void {
  if (previewTimer) window.clearTimeout(previewTimer)
  previewTimer = window.setTimeout(() => {
    void loadPreview()
  }, 220)
}

watch([scopeType, selectedShelves, selectedLevels], schedulePreview, { deep: true })

function openCreate(): void {
  if (!enabled.value) return
  if (activeTask.value) {
    showToast('已有进行中的整理任务，请先继续或取消', 'info')
    return
  }
  scopeType.value = 'all'
  selectedShelves.value = []
  selectedLevels.value = []
  preview.value = null
  createError.value = ''
  createOpen.value = true
  void loadPreview()
}

function closeCreate(): void {
  if (createBusy.value) return
  createOpen.value = false
}

async function confirmCreate(): Promise<void> {
  if (createBusy.value) return
  if (!preview.value || preview.value.expected_count <= 0) {
    createError.value = '请先选择包含在架书籍的范围'
    return
  }
  createBusy.value = true
  createError.value = ''
  try {
    const created = await createRearrangeTask(scopePayload())
    createOpen.value = false
    task.value = created
    selectedLevel.value = ''
    pickDefaultLevel(true)
    await refreshStatusAndTasks()
    void router.replace({ path: '/rearrange', query: { task: String(created.id) } })
    showToast(`已创建整理任务并锁定书库，应到 ${created.expected_count} 册`, 'success')
  } catch (err) {
    createError.value = errMsg(err, '创建整理任务失败')
  } finally {
    createBusy.value = false
  }
}

/* ------------------------------ 照片 / 裁剪 / 识别 ------------------------------ */
const fileInputRef = ref<HTMLInputElement | null>(null)
const uploadLevel = ref('')
const cropOpen = ref(false)
const cropSrc = ref('')
const cropFile = ref<File | null>(null)
const cropLevel = ref('')
const cropPhotoId = ref<number | null>(null)
const cropInitial = ref<RearrangeCrop | null>(null)
const cropError = ref('')
const cropBusy = ref(false)
let cropObjectUrl = ''

function triggerUpload(levelCode: string): void {
  if (!task.value?.can_edit || anyBusy.value) return
  if (selectedLevelData.value && selectedLevelData.value.photos.length >= MAX_PHOTOS) {
    showToast(`每层最多上传 ${MAX_PHOTOS} 张识别照片`, 'info')
    return
  }
  uploadLevel.value = levelCode
  fileInputRef.value?.click()
}

function revokeCropUrl(): void {
  if (cropObjectUrl) {
    URL.revokeObjectURL(cropObjectUrl)
    cropObjectUrl = ''
  }
}

function openCropForFile(file: File, levelCode: string, photoId: number | null, initial: RearrangeCrop | null): void {
  revokeCropUrl()
  cropObjectUrl = URL.createObjectURL(file)
  cropSrc.value = cropObjectUrl
  cropFile.value = file
  cropLevel.value = levelCode
  cropPhotoId.value = photoId
  cropInitial.value = initial
  cropError.value = ''
  cropOpen.value = true
}

function onFilePicked(event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] ?? null
  input.value = ''
  const level = uploadLevel.value || selectedLevelData.value?.code || ''
  uploadLevel.value = ''
  if (!file || !level) return
  if (!file.type.startsWith('image/')) {
    toastError(new Error('请选择 JPG/PNG/WebP 图片'), '请选择图片')
    return
  }
  openCropForFile(file, level, null, null)
}

function closeCrop(): void {
  if (cropBusy.value) return
  cropOpen.value = false
  cropFile.value = null
  cropPhotoId.value = null
  cropLevel.value = ''
  cropInitial.value = null
  cropError.value = ''
  revokeCropUrl()
  cropSrc.value = ''
}

async function onCropConfirm(crop: RearrangeCrop): Promise<void> {
  if (!task.value || cropBusy.value) return
  cropBusy.value = true
  cropError.value = ''
  const id = task.value.id
  let succeeded = false
  try {
    if (cropPhotoId.value) {
      const fresh = await updateRearrangePhoto(id, cropPhotoId.value, { crop })
      if (task.value?.id === id) {
        task.value = fresh
        pickDefaultLevel()
      }
      showToast('已更新裁剪；该照片需重新识别', 'info')
    } else if (cropFile.value) {
      const level = cropLevel.value
      const fresh = await uploadRearrangePhoto(id, level, cropFile.value, crop)
      if (task.value?.id === id) {
        task.value = fresh
        selectedLevel.value = level
        pickDefaultLevel()
      }
      showToast('照片已上传并裁剪，请点击识别', 'success')
    }
    await refreshStatusAndTasks()
    succeeded = true
  } catch (err) {
    cropError.value = errMsg(err, '上传/裁剪失败，请稍后重试')
  } finally {
    cropBusy.value = false
    if (succeeded) closeCrop()
  }
}

async function useExistingLayerPhoto(level: RearrangeLevel): Promise<void> {
  if (!level.photo_url || !task.value?.can_edit || anyBusy.value) return
  actionBusy.value = `existing-${level.code}`
  try {
    const response = await fetch(level.photo_url, { credentials: 'same-origin' })
    if (!response.ok) throw new Error('读取现有层位实拍失败，请改用上传照片')
    const blob = await response.blob()
    const file = new File([blob], `existing-${level.code}.jpg`, { type: blob.type || 'image/jpeg' })
    openCropForFile(file, level.code, null, null)
  } catch (err) {
    toastError(err, '读取现有层位实拍失败')
  } finally {
    actionBusy.value = ''
  }
}

async function startRecrop(photo: RearrangePhoto): Promise<void> {
  if (!task.value?.can_edit || anyBusy.value) return
  actionBusy.value = `recrop-${photo.id}`
  try {
    const response = await fetch(photo.original_url, { credentials: 'same-origin' })
    if (!response.ok) throw new Error('原图读取失败，请重新上传')
    const blob = await response.blob()
    const file = new File([blob], `original-${photo.id}.jpg`, { type: blob.type || 'image/jpeg' })
    openCropForFile(file, photo.target_level_code, photo.id, photo.crop)
  } catch (err) {
    toastError(err, '打开裁剪失败')
  } finally {
    actionBusy.value = ''
  }
}

async function removePhoto(photo: RearrangePhoto): Promise<void> {
  if (!task.value || anyBusy.value) return
  if (!window.confirm('删除这张识别照片？该层已识别的槽位会按剩余照片重新合并，手工调整可能丢失。')) return
  actionBusy.value = `photo-del-${photo.id}`
  try {
    const fresh = await deleteRearrangePhoto(task.value.id, photo.id)
    task.value = fresh
    pickDefaultLevel()
    showToast('已删除照片', 'success')
  } catch (err) {
    toastError(err, '删除照片失败')
  } finally {
    actionBusy.value = ''
  }
}

async function recognizeOne(photo: RearrangePhoto): Promise<void> {
  if (!task.value || anyBusy.value) return
  if (photo.target_level_code === selectedLevel.value && (selectedLevelData.value?.slot_count ?? 0) > 0) {
    if (!window.confirm('重新识别会按本层照片重新生成槽位，本层手工调整可能丢失；确定继续？')) return
  }
  recognizingId.value = photo.id
  const id = task.value.id
  try {
    const fresh = await recognizeRearrangePhoto(id, photo.id)
    if (task.value?.id === id) {
      task.value = fresh
      pickDefaultLevel()
      selectedLevel.value = photo.target_level_code
    }
  } catch (err) {
    toastError(err, '识别失败，请检查照片或稍后重试')
    await refreshTask()
  } finally {
    recognizingId.value = null
    await refreshStatusAndTasks()
  }
}

async function recognizeAllPending(): Promise<void> {
  if (!task.value || recognizingAll.value || anyBusy.value) return
  const id = task.value.id
  const pending = pendingPhotos.value
  if (!pending.length) {
    showToast('没有待识别的照片', 'info')
    return
  }
  recognizingAll.value = true
  recognizingProgress.value = { done: 0, total: pending.length }
  let ok = 0
  let failed = 0
  let firstError = ''
  try {
    for (let i = 0; i < pending.length; i += 1) {
      if (!task.value || task.value.id !== id) break
      recognizingProgress.value = { done: i, total: pending.length }
      try {
        const fresh = await recognizeRearrangePhoto(id, pending[i].id)
        if (task.value?.id === id) task.value = fresh
        ok += 1
      } catch (err) {
        failed += 1
        if (!firstError) firstError = errMsg(err, '识别失败')
        try {
          const fresh = await getRearrangeTask(id)
          if (task.value?.id === id) task.value = fresh
        } catch {
          /* 保留已有任务状态 */
        }
      }
    }
    if (ok > 0) showToast(`识别完成：成功 ${ok} 张${failed ? `，失败 ${failed} 张` : ''}`, failed ? 'info' : 'success')
    if (firstError) toastError(new Error(firstError), '部分照片识别失败')
    pickDefaultLevel()
    await refreshStatusAndTasks()
  } finally {
    recognizingAll.value = false
    recognizingProgress.value = { done: 0, total: 0 }
  }
}

/* ------------------------------ 书目/复本选择 ------------------------------ */
const pickerOpen = ref(false)
const pickerSlot = ref<RearrangeSlot | null>(null)
const pickerQuery = ref('')
const pickerMode = ref<'task' | 'all'>('all')
const pickerResults = ref<RearrangeSearchItem[]>([])
const pickerBusy = ref(false)
const pickerError = ref('')
let pickerTimer: number | undefined

function openPicker(slot: RearrangeSlot): void {
  if (!task.value?.can_edit || anyBusy.value) return
  pickerSlot.value = slot
  pickerQuery.value = slot.edition?.title || slot.spine_text || ''
  pickerMode.value = 'all'
  pickerResults.value = []
  pickerError.value = ''
  pickerOpen.value = true
  void runPickerSearch()
}

function closePicker(): void {
  if (pickerBusy.value) return
  pickerOpen.value = false
  pickerSlot.value = null
  pickerError.value = ''
}

async function runPickerSearch(): Promise<void> {
  if (!task.value) return
  pickerBusy.value = true
  pickerError.value = ''
  const id = task.value.id
  try {
    const res = await searchRearrangeEditions(id, pickerQuery.value.trim(), pickerMode.value)
    if (task.value?.id === id && pickerOpen.value) pickerResults.value = res.items
  } catch (err) {
    pickerError.value = errMsg(err, '搜索失败，请稍后重试')
    pickerResults.value = []
  } finally {
    pickerBusy.value = false
  }
}

function onPickerInput(): void {
  if (pickerTimer) window.clearTimeout(pickerTimer)
  pickerTimer = window.setTimeout(() => {
    void runPickerSearch()
  }, 260)
}

function setPickerMode(mode: 'task' | 'all'): void {
  if (pickerMode.value === mode) return
  pickerMode.value = mode
  void runPickerSearch()
}

async function choosePickerCopy(item: RearrangeSearchItem, copy: RearrangeSearchCopy): Promise<void> {
  if (!task.value || !pickerSlot.value || pickerBusy.value) return
  const slot = pickerSlot.value
  pickerBusy.value = true
  pickerError.value = ''
  try {
    const fresh = await updateRearrangeSlot(task.value.id, slot.id, { edition_id: item.id, copy_id: copy.id })
    task.value = fresh
    pickerOpen.value = false
    pickerSlot.value = null
    pickDefaultLevel()
    showToast(`已选择《${item.title}》${copy.volume_label ? `（${copy.volume_label}）` : ''}`, 'success')
    await refreshStatusAndTasks()
  } catch (err) {
    pickerError.value = errMsg(err, '选择失败，请重试')
  } finally {
    pickerBusy.value = false
  }
}

/* ------------------------------ 槽位操作 ------------------------------ */
async function moveSlot(slot: RearrangeSlot, direction: 'up' | 'down'): Promise<void> {
  if (!task.value || !task.value.can_edit || anyBusy.value) return
  actionBusy.value = `slot-move-${slot.id}`
  try {
    const fresh = await updateRearrangeSlot(task.value.id, slot.id, { action: 'move', direction })
    task.value = fresh
    pickDefaultLevel()
  } catch (err) {
    toastError(err, '调整顺序失败')
  } finally {
    actionBusy.value = ''
  }
}

async function deleteSlot(slot: RearrangeSlot): Promise<void> {
  if (!task.value || !task.value.can_edit || anyBusy.value) return
  const msg = slot.edition_id
    ? '删除该位置？对应复本会重新进入缺失/待分配，需重新安放。'
    : '删除这个待确认位置？'
  if (!window.confirm(msg)) return
  actionBusy.value = `slot-del-${slot.id}`
  try {
    const fresh = await updateRearrangeSlot(task.value.id, slot.id, { action: 'delete' })
    task.value = fresh
    pickDefaultLevel()
  } catch (err) {
    toastError(err, '删除位置失败')
  } finally {
    actionBusy.value = ''
  }
}

async function insertSlotAndPick(levelCode: string, position: number): Promise<void> {
  if (!task.value || !task.value.can_edit || anyBusy.value) return
  const lv = task.value.levels.find((l) => l.code === levelCode)
  if (!lv?.has_recognized_photo) {
    showToast('请先给该层上传照片并完成识别，再插入书籍', 'info')
    return
  }
  const id = task.value.id
  actionBusy.value = 'insert-slot'
  let slotToPick: RearrangeSlot | null = null
  try {
    const fresh = await insertRearrangeSlot(id, { target_level_code: levelCode, position })
    if (task.value?.id === id) {
      task.value = fresh
      selectedLevel.value = levelCode
      pickDefaultLevel()
    }
    const freshLevel = fresh.levels.find((l) => l.code === levelCode)
    slotToPick =
      freshLevel?.slots.find((s) => s.position === position) ??
      freshLevel?.slots.find((s) => s.source === 'manual' && !s.edition_id) ??
      null
    showToast('已插入位置，请选择书目', 'info')
  } catch (err) {
    toastError(err, '插入位置失败')
  } finally {
    actionBusy.value = ''
  }
  if (slotToPick) openPicker(slotToPick)
}

function appendSlot(levelCode: string): void {
  const lv = task.value?.levels.find((l) => l.code === levelCode)
  if (!lv) return
  void insertSlotAndPick(levelCode, lv.slots.length + 1)
}

async function rebuildLevel(): Promise<void> {
  if (!task.value || !selectedLevelData.value || anyBusy.value) return
  const code = selectedLevelData.value.code
  const recognized = selectedLevelData.value.photos.filter((p) => p.status === 'recognized').length
  if (!recognized) {
    showToast('该层还没有已识别的照片', 'info')
    return
  }
  if (
    !window.confirm(
      '按该层已识别照片重新拼接并去重？不会重新调用 AI 产生费用，但会覆盖本层手工改动（改选/删除/插入/上下移）。',
    )
  ) {
    return
  }
  actionBusy.value = 'rebuild-level'
  try {
    const fresh = await rebuildRearrangeLevel(task.value.id, code)
    task.value = fresh
    selectedLevel.value = code
    pickDefaultLevel()
    showToast('已按新规则重新合并本层槽位', 'success')
    await refreshStatusAndTasks()
  } catch (err) {
    toastError(err, '重新合并失败')
  } finally {
    actionBusy.value = ''
  }
}

/* ------------------------------ 缺失处理 ------------------------------ */
const missingOpen = ref(false)
const missingItem = ref<RearrangeMissingItem | null>(null)
const missingLevel = ref('')
const missingBusy = ref(false)
const missingError = ref('')

function openMissingAssign(item: RearrangeMissingItem): void {
  if (!task.value?.can_edit || anyBusy.value) return
  if (!missingLevelOptions.value.length) {
    showToast('请先为目标层上传照片并识别，再把书放入对应位置', 'info')
    return
  }
  missingItem.value = item
  const preferred = [item.old_level, selectedLevel.value].find((code) => code && missingLevelOptions.value.some((lv) => lv.code === code))
  missingLevel.value = preferred || missingLevelOptions.value[0].code
  missingError.value = ''
  missingOpen.value = true
}

function closeMissing(): void {
  if (missingBusy.value) return
  missingOpen.value = false
  missingItem.value = null
  missingError.value = ''
}

async function confirmMissingAssign(): Promise<void> {
  if (!task.value || !missingItem.value || missingBusy.value) return
  if (!missingLevel.value) {
    missingError.value = '请选择目标层位'
    return
  }
  missingBusy.value = true
  missingError.value = ''
  try {
    const fresh = await resolveRearrangeMissing(task.value.id, missingItem.value.copy_id, {
      action: 'assign',
      target_level_code: missingLevel.value,
    })
    task.value = fresh
    selectedLevel.value = missingLevel.value
    pickDefaultLevel()
    missingOpen.value = false
    missingItem.value = null
    showToast('已插入到该层末尾，可再上移/下移调整位置', 'success')
    await refreshStatusAndTasks()
  } catch (err) {
    missingError.value = errMsg(err, '放入层位失败')
  } finally {
    missingBusy.value = false
  }
}

async function resolveMissingQuick(item: RearrangeMissingItem, action: 'pending_location' | 'sold'): Promise<void> {
  if (!task.value || anyBusy.value) return
  if (action === 'sold' && !window.confirm(`把《${item.title || '未命名'}》标记为已卖出/移出？应用后该复本状态会变为已卖出。`)) return
  actionBusy.value = `missing-${item.copy_id}`
  try {
    const fresh = await resolveRearrangeMissing(task.value.id, item.copy_id, { action })
    task.value = fresh
    pickDefaultLevel()
    showToast(action === 'pending_location' ? '已标记暂不上架（待定位）' : '已标记已卖出/移出', 'success')
  } catch (err) {
    toastError(err, '处理缺失失败')
  } finally {
    actionBusy.value = ''
  }
}

async function clearMissingResolution(item: RearrangeMissingItem): Promise<void> {
  if (!task.value || anyBusy.value) return
  actionBusy.value = `missing-${item.copy_id}`
  try {
    const fresh = await resolveRearrangeMissing(task.value.id, item.copy_id, { action: 'clear' })
    task.value = fresh
    pickDefaultLevel()
  } catch (err) {
    toastError(err, '取消处理失败')
  } finally {
    actionBusy.value = ''
  }
}

/* ------------------------------ 应用 / 撤销 / 取消 ------------------------------ */
const applyOpen = ref(false)
const applyUpdatePhotos = ref(true)
const applyBusy = ref(false)
const applyError = ref('')

const applyStats = computed(() => {
  const t = task.value
  if (!t) return { crossLevel: 0, crossShelf: 0, pending: 0, sold: 0 }
  let crossLevel = 0
  let crossShelf = 0
  for (const slot of t.slots) {
    if (!slot.copy || !slot.copy.shelf_level_code) continue
    if (slot.copy.shelf_level_code !== slot.target_level_code) {
      crossLevel += 1
      if (slot.copy.shelf_level_code.slice(0, 1) !== slot.target_level_code.slice(0, 1)) crossShelf += 1
    }
  }
  return {
    crossLevel,
    crossShelf,
    pending: t.missing.filter((m) => m.resolution === 'pending_location').length,
    sold: t.missing.filter((m) => m.resolution === 'sold').length,
  }
})

function blockersText(blockers: RearrangeBlocker[]): string {
  return blockers.slice(0, 4).map((b) => b.message).join('；')
}

function openApply(): void {
  if (!task.value || !task.value.is_active) return
  if (!task.value.can_apply) {
    showToast(blockersText(task.value.blockers) || '仍有未解决项，不能应用', 'info')
    return
  }
  applyError.value = ''
  applyUpdatePhotos.value = true
  applyOpen.value = true
}

function closeApply(): void {
  if (applyBusy.value) return
  applyOpen.value = false
}

async function confirmApply(): Promise<void> {
  if (!task.value || applyBusy.value) return
  applyBusy.value = true
  applyError.value = ''
  const id = task.value.id
  try {
    const fresh = await applyRearrangeTask(id, { update_level_photos: applyUpdatePhotos.value })
    if (task.value?.id === id) {
      task.value = fresh
      pickDefaultLevel()
    }
    applyOpen.value = false
    await refreshStatusAndTasks()
    showToast(`已应用：${fresh.summary.slot_count ?? fresh.slot_count} 个位置，跨架 ${fresh.summary.cross_shelf_count ?? 0} 册`, 'success')
  } catch (err) {
    applyError.value = errMsg(err, '应用失败，请稍后重试；馆藏尚未改动')
  } finally {
    applyBusy.value = false
  }
}

async function doUndo(): Promise<void> {
  if (!task.value || anyBusy.value || task.value.status !== 'applied') return
  if (!window.confirm('撤销本次整理：把全部复本位置与层位实拍恢复到应用前？仅当应用后没有相关改动时可撤销。')) return
  actionBusy.value = 'undo'
  const id = task.value.id
  try {
    const fresh = await undoRearrangeTask(id)
    if (task.value?.id === id) {
      task.value = fresh
      pickDefaultLevel()
    }
    await refreshStatusAndTasks()
    showToast('已撤销本次整理，复本位置已恢复', 'success')
  } catch (err) {
    toastError(err, '撤销失败')
  } finally {
    actionBusy.value = ''
  }
}

async function doCancel(): Promise<void> {
  if (!task.value || anyBusy.value || !task.value.can_edit) return
  if (!window.confirm('取消整理任务并释放书库锁定？已上传照片与草稿保留在历史中，但不再可编辑/应用。')) return
  actionBusy.value = 'cancel'
  const id = task.value.id
  try {
    const fresh = await cancelRearrangeTask(id)
    if (task.value?.id === id) {
      task.value = fresh
      pickDefaultLevel()
    }
    await refreshStatusAndTasks()
    showToast('已取消整理任务，书库写操作已解锁', 'success')
  } catch (err) {
    toastError(err, '取消失败')
  } finally {
    actionBusy.value = ''
  }
}

/* ------------------------------ 生命周期 ------------------------------ */
onMounted(() => {
  void loadInitial()
})
onBeforeUnmount(() => {
  if (previewTimer) window.clearTimeout(previewTimer)
  if (pickerTimer) window.clearTimeout(pickerTimer)
  revokeCropUrl()
})
</script>

<template>
  <div class="page page--narrow rearrange-page">
    <PageHeader :title="task ? '整理任务' : '整理书架'" :back="task ? false : '/shelves'" fallback="/shelves">
      <template #right>
        <button v-if="task" type="button" class="btn btn--ghost btn--sm" data-back-tasks @click="showLanding">
          <Icon name="list" :size="14" />任务列表
        </button>
        <button v-else type="button" class="btn btn--ghost btn--sm" @click="goShelves">
          <Icon name="case" :size="14" />返回书架
        </button>
      </template>
    </PageHeader>

    <div v-if="loading" class="loading-block" aria-live="polite">
      <span class="spinner" aria-hidden="true" />正在加载整理任务…
    </div>

    <div v-else-if="error" class="empty">
      <span class="empty__icon"><Icon name="alert" :size="24" /></span>
      <p class="empty__title">加载失败</p>
      <p class="empty__desc">{{ error }}</p>
      <div class="empty__actions">
        <button type="button" class="btn btn--primary btn--sm" @click="loadInitial">重新加载</button>
      </div>
    </div>

    <!-- 功能未开启 -->
    <div v-else-if="!enabled" class="empty">
      <span class="empty__icon"><Icon name="lock" :size="24" /></span>
      <p class="empty__title">「整理书架」尚未开启</p>
      <p class="empty__desc">
        该功能用于书架大调整后拍照识别、人工校对并批量更新书籍位置。当前为关闭状态；待全部书籍录入完成、基准测试与真实演练通过后再开启。
      </p>
      <div class="empty__actions">
        <button type="button" class="btn btn--primary btn--sm" @click="goShelves">返回书架</button>
      </div>
    </div>

    <!-- 任务大厅 -->
    <template v-else-if="!task">
      <section class="panel-card intro-card">
        <div class="intro-head">
          <div>
            <h2 class="section-title">拍照整理书架</h2>
            <p class="intro-desc">
              调整书架后，为每个受影响的层拍一张（密层可左右两张近景）并裁剪到目标层；AI 按从左到右识别、匹配馆藏书目，你校对/补缺后一次性更新全部位置。
            </p>
          </div>
          <Icon name="layers" :size="30" class="intro-ico" />
        </div>
        <ol class="intro-steps">
          <li><b>建任务、选范围</b>：全馆或指定架/层；创建后书库写操作锁定，避免中途变动。</li>
          <li><b>拍照 + 裁剪</b>：上传照片，框出目标层；可加第二张近景。</li>
          <li><b>AI 识别 + 人工校对</b>：从左到右核对书目；改选、插入、删除；薄册/无字/馆藏外新书可留占位。</li>
          <li><b>对账 + 应用</b>：应到清单对不上不能应用；未找到的书须指定位置/暂不上架/已卖出；应用后可撤销。</li>
        </ol>
        <div class="intro-actions">
          <button
            type="button"
            class="btn btn--primary"
            data-create-task
            :disabled="Boolean(activeTask)"
            @click="openCreate"
          >
            <Icon name="plus" :size="16" />新建整理任务
          </button>
          <span v-if="activeTask" class="hint">已有进行中任务，请先继续或取消。</span>
          <span v-else class="hint">低频大调整使用；任务期间会暂停扫码/卖出/移动/导入等写操作。</span>
        </div>
      </section>

      <section v-if="activeTask" class="panel-card active-card" data-active-task-card>
        <div class="active-card__head">
          <div>
            <div class="active-card__title">
              <span class="tag tag--green">进行中</span>
              <b>任务 #{{ activeTask.id }}</b>
              <span class="hint">{{ activeTask.scope_label }} · 应到 {{ activeTask.expected_count }} 册</span>
            </div>
            <p class="hint">{{ activeTask.created_by_name }} 创建于 {{ formatTime(activeTask.created_at) }}；馆藏写操作已锁定。</p>
          </div>
          <button type="button" class="btn btn--primary btn--sm" data-continue-task @click="openTask(activeTask.id)">
            继续整理<Icon name="go" :size="14" />
          </button>
        </div>
      </section>

      <section class="panel-card history-card">
        <div class="section-head">
          <h3 class="section-title">整理记录</h3>
          <span class="section-hint">最近 {{ tasks.length }} 条</span>
        </div>
        <div v-if="!tasks.length" class="inline-empty">
          <Icon name="layers" :size="24" />
          <p class="inline-empty__title">还没有整理任务</p>
          <p class="inline-empty__desc">点击「新建整理任务」开始；全馆任务建议在全部书籍录入完成后的空闲时段进行。</p>
        </div>
        <div v-else class="task-list">
          <button
            v-for="item in tasks"
            :key="item.id"
            type="button"
            class="task-row"
            :data-task-row="item.id"
            @click="openTask(item.id)"
          >
            <div class="task-row__main">
              <div class="task-row__title">
                <b>#{{ item.id }} · {{ item.scope_label }}</b>
                <StatusPill :label="TASK_STATUS_LABEL[item.status] ?? item.status" :tone="TASK_STATUS_TONE[item.status] ?? 'muted'" />
              </div>
              <div class="task-row__meta">
                应到 {{ item.expected_count }} 册 · {{ item.created_by_name }} · {{ formatTime(item.created_at) }}
                <template v-if="item.applied_at"> · 应用于 {{ formatTime(item.applied_at) }}</template>
                <template v-if="item.summary?.cross_shelf_count"> · 跨架 {{ item.summary.cross_shelf_count }} 册</template>
              </div>
            </div>
            <Icon name="go" :size="16" class="task-row__arrow" />
          </button>
        </div>
      </section>
    </template>

    <!-- 任务工作区 -->
    <template v-else-if="task">
      <section class="panel-card task-summary" data-task-summary>
        <div class="task-summary__top">
          <div class="task-summary__title">
            <b>任务 #{{ task.id }} · {{ task.scope_label }}</b>
            <StatusPill :label="TASK_STATUS_LABEL[task.status] ?? task.status" :tone="TASK_STATUS_TONE[task.status] ?? 'muted'" />
          </div>
          <div class="task-summary__metrics">
            <span>应到 <b>{{ task.expected_count }}</b> 册</span>
            <span>照片 <b>{{ task.photo_count }}</b></span>
            <span>槽位 <b>{{ task.slot_count }}</b></span>
            <span :class="{ 'is-warn': task.unresolved_slot_count > 0 }">待确认 <b>{{ task.unresolved_slot_count }}</b></span>
            <span :class="{ 'is-warn': task.is_active ? task.unresolved_missing_count > 0 : false }">未找到 <b>{{ task.is_active ? task.unresolved_missing_count : task.missing_count }}</b></span>
          </div>
        </div>
        <div v-if="task.is_active" class="notice notice--warn" style="margin-top: 10px">
          <Icon name="lock" :size="16" class="notice__icon" />
          <div class="notice__body">
            整理任务进行中：<b>馆藏写操作已锁定</b>（扫码入库、卖出、移动、排序、导入、离线同步、层/架维护等）；可正常读与校对。完成应用或取消后解锁。
          </div>
        </div>
        <div v-else class="notice notice--mist" style="margin-top: 10px">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            <template v-if="task.status === 'applied'">本次整理已应用；位置/层位实拍已更新。若应用后尚未改动相关复本，可撤销恢复。</template>
            <template v-else-if="task.status === 'undone'">本次整理已撤销；复本位置与层位实拍已恢复到应用前。</template>
            <template v-else>本次整理任务已取消，未改动馆藏；照片与草稿仅保留查看。</template>
          </div>
        </div>
        <div class="task-summary__bar">
          <div class="task-summary__usage">
            <template v-if="task.usage?.calls">识别 {{ task.usage.calls }} 次 · 估算费用 {{ formatCost(task.usage.cost_cny) }}
              <span v-if="task.over_cost_soft_cap" class="tag tag--warn">超过软上限 ¥{{ task.cost_soft_cap_cny }}</span>
            </template>
            <template v-else>尚未识别；单任务费用软上限 ¥{{ task.cost_soft_cap_cny }}</template>
          </div>
          <div class="task-summary__actions">
            <button
              v-if="task.is_active && pendingPhotoCount > 0"
              type="button"
              class="btn btn--outline btn--sm"
              data-recognize-all
              :disabled="anyBusy"
              @click="recognizeAllPending"
            >
              <span v-if="recognizingAll" class="spinner spinner--sm" aria-hidden="true" />
              <Icon v-else name="spark" :size="15" />
              {{ recognizingAll ? `识别中 ${recognizingProgress.done}/${recognizingProgress.total}…` : `识别全部待识别（${pendingPhotoCount}）` }}
            </button>
            <button
              v-if="task.is_active"
              type="button"
              class="btn btn--primary btn--sm"
              data-apply
              :disabled="!task.can_apply || anyBusy"
              :title="task.can_apply ? '应用本次整理' : '仍有未解决项，请先处理'"
              @click="openApply"
            >
              <Icon name="check" :size="15" />应用整理
            </button>
            <button
              v-if="task.status === 'applied'"
              type="button"
              class="btn btn--outline btn--sm"
              data-undo
              :disabled="anyBusy"
              @click="doUndo"
            >
              <Icon name="refresh" :size="15" />撤销本次整理
            </button>
            <button
              v-if="task.can_edit"
              type="button"
              class="btn btn--outline btn--sm"
              data-cancel-task
              :disabled="anyBusy"
              @click="doCancel"
            >
              取消任务
            </button>
          </div>
        </div>
        <div v-if="task.status === 'applied'" class="applied-summary">
          <b>应用结果：</b>位置 {{ task.summary.slot_count ?? task.slot_count }} 个 · 跨层 {{ task.summary.cross_level_count ?? 0 }} 册 · 跨架 {{ task.summary.cross_shelf_count ?? 0 }} 册 · 暂不上架 {{ task.summary.pending_location_count ?? 0 }} 册 · 已卖出/移出 {{ task.summary.sold_count ?? 0 }} 册
          <template v-if="task.summary.target_levels?.length"> · 目标层：{{ task.summary.target_levels.join('、') }}</template>
        </div>
      </section>

      <!-- 层位选择 -->
      <div class="lv-chips" role="tablist" aria-label="目标层位">
        <button
          v-for="lv in task.levels"
          :key="lv.code"
          type="button"
          role="tab"
          class="lv-chip"
          :class="{ 'is-active': selectedLevel === lv.code, 'is-target': lv.is_target }"
          :aria-selected="selectedLevel === lv.code"
          :data-level-chip="lv.code"
          @click="selectedLevel = lv.code"
        >
          <span class="mono lv-chip__code">{{ lv.code }}</span>
          <span class="lv-chip__meta">
            {{ lv.old_count ? `原${lv.old_count}` : '空' }}
            <template v-if="lv.photos.length"> · 图{{ lv.photos.length }}</template>
            <template v-if="lv.slot_count"> · 位{{ lv.slot_count }}</template>
            <template v-if="lv.unresolved_count"> · 待{{ lv.unresolved_count }}</template>
          </span>
        </button>
      </div>

      <!-- 当前层照片与槽位 -->
      <section v-if="selectedLevelData" class="panel-card level-card">
        <div class="level-head">
          <div>
            <h3 class="section-title">
              {{ selectedLevelData.code }} · {{ selectedLevelData.shelf_name }}第 {{ selectedLevelData.level_no }} 层
              <span class="hint">{{ selectedLevelData.old_count ? `调整前 ${selectedLevelData.old_count} 册` : '调整前空层' }}</span>
            </h3>
            <p class="hint">
              <template v-if="selectedLevelData.has_photo">照片 {{ selectedLevelData.photos.length }} 张 · 槽位 {{ selectedLevelData.slot_count }} 个 · 待确认 {{ selectedLevelData.unresolved_count }}</template>
              <template v-else>尚未上传该层照片。调整后这一层有书就需拍照；若调整后为空层可不拍。</template>
            </p>
          </div>
          <div v-if="task.can_edit" class="level-head__actions">
            <button
              type="button"
              class="btn btn--outline btn--sm"
              data-photo-upload
              :disabled="anyBusy || selectedLevelData.photos.length >= MAX_PHOTOS"
              :title="selectedLevelData.photos.length >= MAX_PHOTOS ? `每层最多 ${MAX_PHOTOS} 张` : '上传/拍摄目标层照片并裁剪'"
              @click="triggerUpload(selectedLevelData.code)"
            >
              <Icon name="camera" :size="15" />{{ selectedLevelData.photos.length ? '加拍近景' : '拍照/上传' }}
            </button>
            <button
              v-if="selectedLevelData.photo_url && selectedLevelData.photos.length < MAX_PHOTOS"
              type="button"
              class="btn btn--outline btn--sm"
              data-existing-photo
              :disabled="anyBusy"
              title="沿用该层现有层位实拍（仍需裁剪到目标层）"
              @click="useExistingLayerPhoto(selectedLevelData)"
            >
              <Icon name="image" :size="15" />用现有层位实拍
            </button>
            <button
              v-if="selectedLevelData.photos.some((p) => p.status !== 'recognized')"
              type="button"
              class="btn btn--outline btn--sm"
              data-recognize-level
              :disabled="anyBusy"
              @click="recognizeAllPending"
            >
              <Icon name="spark" :size="15" />识别本层
            </button>
            <button
              v-if="selectedLevelData.photos.filter((p) => p.status === 'recognized').length > 1"
              type="button"
              class="btn btn--ghost btn--sm"
              data-rebuild-level
              :disabled="anyBusy"
              title="按该层已识别照片重新拼接去重（不重新调用 AI；会覆盖本层手工校对）"
              @click="rebuildLevel"
            >
              <Icon name="refresh" :size="14" />重新合并本层
            </button>
            <button
              v-if="selectedLevelData.has_recognized_photo"
              type="button"
              class="btn btn--ghost btn--sm"
              data-insert-placeholder
              :disabled="anyBusy"
              title="在末尾插入书籍并选择书目"
              @click="appendSlot(selectedLevelData.code)"
            >
              <Icon name="plus" :size="14" />末尾插入书籍
            </button>
          </div>
        </div>

        <input ref="fileInputRef" type="file" accept="image/*" class="sr-only-file" data-photo-input @change="onFilePicked" />

        <div v-if="selectedLevelData.photos.length" class="photo-grid">
          <div v-for="photo in selectedLevelData.photos" :key="photo.id" class="photo-card" :data-photo-card="photo.id">
            <div class="photo-thumb">
              <img :src="photo.image_url" :alt="`${photo.target_level_code} 第 ${photo.sequence} 张识别照片`" loading="lazy" />
              <span class="photo-seq">#{{ photo.sequence }}</span>
              <StatusPill :label="PHOTO_STATUS_LABEL[photo.status] ?? photo.status" :tone="PHOTO_STATUS_TONE[photo.status] ?? 'muted'" />
            </div>
            <div class="photo-info">
              <div class="photo-meta">
                识别到 <b>{{ photo.books_count }}</b> 个位置
                <template v-if="photo.notes"> · {{ photo.notes }}</template>
              </div>
              <div v-if="photo.error" class="photo-error">{{ photo.error }}</div>
            </div>
            <div v-if="task.can_edit" class="photo-ops">
              <button type="button" class="btn btn--ghost btn--xs" :disabled="anyBusy" @click="startRecrop(photo)">裁剪</button>
              <button
                type="button"
                class="btn btn--outline btn--xs"
                data-photo-recognize
                :disabled="anyBusy"
                @click="recognizeOne(photo)"
              >
                <span v-if="recognizingId === photo.id" class="spinner spinner--sm" aria-hidden="true" />
                {{ recognizingId === photo.id ? '识别中…' : photo.status === 'recognized' ? '重新识别' : photo.status === 'failed' ? '重试识别' : '识别' }}
              </button>
              <button type="button" class="btn btn--ghost btn--xs" :disabled="anyBusy" @click="removePhoto(photo)">删除</button>
            </div>
          </div>
        </div>
        <div v-else class="inline-empty photo-empty">
          <span class="empty__icon"><Icon name="camera" :size="22" /></span>
          <p class="inline-empty__title">还没有照片</p>
          <p class="inline-empty__desc">拍摄/上传该层照片，并在裁剪界面框出目标层这一排书；只把裁剪图发给识别模型。</p>
        </div>

        <p v-if="selectedLevelData.photos.length > 1" class="hint photo-merge-hint" data-merge-hint>
          多张近景已按重叠书目自动去重；重叠区以先拍的照片为准。若仍有重复可删除，或点「重新合并本层」。
        </p>
        <div v-if="selectedLevelData.has_recognized_photo" class="slot-tools">
          <span class="hint">薄册/无字书漏认？可在任意行后点＋插入补充书籍，或</span>
          <button
            type="button"
            class="btn btn--outline btn--xs"
            data-insert-at-start
            :disabled="anyBusy"
            @click="insertSlotAndPick(selectedLevelData.code, 1)"
          >
            <Icon name="plus" :size="13" />在开头插入
          </button>
        </div>
        <div v-if="selectedLevelData.slots.length" class="slot-list" data-slot-list>
          <div
            v-for="row in selectedLevelData.slots"
            :key="row.id"
            class="slot-row"
            :class="{ 'is-issue': row.issue, 'is-moved': Boolean(row.copy && row.copy.shelf_level_code && row.copy.shelf_level_code !== row.target_level_code) }"
            :data-slot-row="row.id"
            :data-slot-issue="row.issue || ''"
          >
            <div class="slot-pos">{{ row.position }}</div>
            <div class="slot-main">
              <div class="slot-title">
                <span v-if="row.edition">
                  《{{ row.edition.title || '书名待补充' }}》
                  <span class="slot-author">{{ row.edition.author_text }}</span>
                </span>
                <span v-else>
                  <span class="slot-unknown">待确认位置</span>
                  <span v-if="row.unknown_reason" class="slot-reason">{{ row.unknown_reason }}</span>
                  <span v-else class="slot-reason">照片中此处未识别出匹配书目</span>
                </span>
              </div>
              <div class="slot-meta">
                <span v-if="row.edition" class="mono">{{ row.edition.isbn13 || '无 ISBN' }}</span>
                <span v-if="row.copy" class="slot-copy">复本 #{{ row.copy.id }}<span v-if="row.copy.volume_label"> · {{ row.copy.volume_label }}</span></span>
                <span v-if="row.spine_text" class="slot-spine">书脊：{{ row.spine_text }}</span>
                <span v-if="row.confidence && row.source === 'ai'" class="slot-conf">AI {{ row.confidence }}</span>
                <span v-if="row.is_thin" class="tag tag--outline">薄册</span>
                <span v-if="row.source === 'manual'" class="tag tag--outline">人工</span>
              </div>
              <div class="slot-loc">
                <span v-if="row.copy && row.copy.shelf_level_code" class="slot-current">
                  {{ row.current_location || row.copy.location_label || row.copy.shelf_level_code }}
                  <Icon name="go" :size="12" />
                </span>
                <b>{{ row.target_location }}</b>
                <span
                  v-if="row.copy && row.copy.shelf_level_code && row.copy.shelf_level_code !== row.target_level_code"
                  class="tag tag--warn"
                >{{ row.copy.shelf_level_code.slice(0, 1) !== row.target_level_code.slice(0, 1) ? '跨架' : '跨层' }}</span>
              </div>
              <div v-if="row.issue" class="slot-issue">
                {{ row.issue === 'unresolved' ? '请选择书目或删除该位置；不解决不能应用。' : '复本不足：请改选书目/复本，或先处理其它占用该复本的位置。' }}
              </div>
            </div>
            <div v-if="task.can_edit" class="slot-ops">
              <button
                type="button"
                class="btn btn--outline btn--xs"
                data-slot-pick
                :disabled="anyBusy"
                @click="openPicker(row)"
              >
                <Icon name="search" :size="13" />{{ row.edition ? '改选' : '选书' }}
              </button>
              <div class="slot-ops__row">
                <button
                  type="button"
                  class="btn btn--ghost btn--xs"
                  title="在此后插入补充书籍"
                  aria-label="在此后插入补充书籍"
                  data-slot-insert-after
                  :disabled="anyBusy"
                  @click="insertSlotAndPick(selectedLevelData.code, row.position + 1)"
                >
                  <Icon name="plus" :size="13" />
                </button>
                <button type="button" class="btn btn--ghost btn--xs" title="上移" :disabled="anyBusy || row.position <= 1" @click="moveSlot(row, 'up')">
                  <Icon name="up" :size="13" />
                </button>
                <button type="button" class="btn btn--ghost btn--xs" title="下移" :disabled="anyBusy || row.position >= selectedLevelData.slots.length" @click="moveSlot(row, 'down')">
                  <Icon name="down" :size="13" />
                </button>
                <button type="button" class="btn btn--ghost btn--xs" title="删除/非书" :disabled="anyBusy" data-slot-delete @click="deleteSlot(row)">
                  <Icon name="trash" :size="13" />
                </button>
              </div>
            </div>
          </div>
        </div>
        <div v-else-if="selectedLevelData.has_recognized_photo" class="inline-empty">
          <Icon name="scan" :size="22" />
          <p class="inline-empty__title">本层识别结果为空</p>
          <p class="inline-empty__desc">可点击「末尾插入书籍」或上方「在开头插入」手动补充；若照片不清晰，重拍/裁剪后重新识别。</p>
        </div>
        <div v-else-if="selectedLevelData.photos.length" class="inline-empty">
          <Icon name="scan" :size="22" />
          <p class="inline-empty__title">照片尚未识别</p>
          <p class="inline-empty__desc">点击“识别”或顶部“识别全部待识别”；识别后会按从左到右列出槽位，供你逐本校对。</p>
        </div>
      </section>

      <!-- 缺失清单 -->
      <section v-if="task.can_edit && task.missing.length" class="panel-card missing-card" data-missing-panel>
        <div class="section-head">
          <h3 class="section-title">未找到的书（应到 {{ task.expected_count }}，已分配 {{ task.expected_count - task.missing_count }}）</h3>
          <span class="section-hint">{{ task.unresolved_missing_count }} 册待处理</span>
        </div>
        <p class="hint" style="margin: 0 0 10px">
          这些书在本次照片中没匹配到。必须处理完才能应用：放入某个有照片的目标层末尾、标记暂不上架（待定位），或标记已卖出/移出。
        </p>
        <div class="missing-list">
          <div
            v-for="item in task.missing"
            :key="item.copy_id"
            class="missing-row"
            :class="{ 'is-resolved': !item.unresolved }"
            :data-missing-item="item.copy_id"
          >
            <div class="missing-main">
              <div class="missing-title">
                《{{ item.title || '未命名' }}》
                <span class="hint">原 {{ item.old_level || '—' }} 第 {{ item.old_order ?? '—' }} 位</span>
              </div>
              <div class="missing-meta">{{ item.author_text }} · {{ item.isbn13 || '无 ISBN' }}<template v-if="item.volume_label"> · {{ item.volume_label }}</template> · 复本 #{{ item.copy_id }}</div>
            </div>
            <div class="missing-ops">
              <template v-if="item.resolution">
                <span class="tag" :class="item.resolution === 'pending_location' ? 'tag--warn' : 'tag--outline'">
                  {{ item.resolution === 'pending_location' ? '暂不上架（待定位）' : '已卖出/移出' }}
                </span>
                <button type="button" class="btn btn--ghost btn--xs" data-missing-clear :disabled="anyBusy" @click="clearMissingResolution(item)">取消处理</button>
              </template>
              <template v-else>
                <button
                  type="button"
                  class="btn btn--outline btn--xs"
                  data-missing-assign
                  :disabled="anyBusy || !missingLevelOptions.length"
                  :title="missingLevelOptions.length ? '放入某个已拍照目标层的末尾' : '请先上传目标层照片'"
                  @click="openMissingAssign(item)"
                >
                  <Icon name="plus" :size="13" />放入层位
                </button>
                <button type="button" class="btn btn--outline btn--xs" data-missing-pending :disabled="anyBusy" @click="resolveMissingQuick(item, 'pending_location')">
                  暂不上架
                </button>
                <button type="button" class="btn btn--ghost btn--xs" data-missing-sold :disabled="anyBusy" @click="resolveMissingQuick(item, 'sold')">
                  已卖出/移出
                </button>
              </template>
            </div>
          </div>
        </div>
      </section>

      <!-- 阻塞项 -->
      <section v-if="task.is_active && task.blockers.length" class="panel-card blocker-card" data-blockers>
        <div class="section-head">
          <h3 class="section-title">应用前还需处理 {{ task.blocker_count }} 项</h3>
          <span class="section-hint">全部解决后「应用整理」才会启用</span>
        </div>
        <ul class="blocker-list">
          <li v-for="(b, idx) in task.blockers.slice(0, 8)" :key="idx">{{ b.message }}</li>
          <li v-if="task.blockers.length > 8">… 另有 {{ task.blockers.length - 8 }} 项，请在校对/缺失中处理</li>
        </ul>
      </section>

      <div class="bottom-actions">
        <button type="button" class="btn btn--ghost btn--sm" @click="showLanding">
          <Icon name="list" :size="14" />任务列表
        </button>
        <span class="hint bottom-actions__hint">
          {{ task.can_apply ? '可以应用；应用前请再看一遍待确认/缺失/冲突项。' : task.is_active ? '还有未解决项，不能应用。' : '' }}
        </span>
        <button
          v-if="task.is_active"
          type="button"
          class="btn btn--primary btn--sm"
          :disabled="!task.can_apply || anyBusy"
          @click="openApply"
        >
          <Icon name="check" :size="15" />应用整理
        </button>
      </div>
    </template>

    <!-- 新建任务 -->
    <BaseSheet :open="createOpen" title="新建整理任务" subtitle="选择本次调整涉及的范围；创建后书库写操作锁定，直到应用或取消" size="lg" :dismissible="!createBusy" @close="closeCreate">
      <div class="scope-section">
        <div class="form-label">整理范围</div>
        <div class="scope-options">
          <button type="button" class="scope-option" :class="{ 'is-active': scopeType === 'all' }" data-scope-type="all" @click="scopeType = 'all'">
            <b>全馆</b><span>所有书架与层；候选=全馆书目；低频率大调整</span>
          </button>
          <button type="button" class="scope-option" :class="{ 'is-active': scopeType === 'shelves' }" data-scope-type="shelves" @click="scopeType = 'shelves'">
            <b>按书架</b><span>选择一个或多个书架（含其全部层）</span>
          </button>
          <button type="button" class="scope-option" :class="{ 'is-active': scopeType === 'levels' }" data-scope-type="levels" @click="scopeType = 'levels'">
            <b>按层位</b><span>精确选择本次会互相交换书的层</span>
          </button>
        </div>

        <div v-if="scopeType === 'shelves'" class="scope-picker">
          <div class="form-label">选择书架</div>
          <div class="scope-chips">
            <button
              v-for="shelf in shelves"
              :key="shelf.code"
              type="button"
              class="scope-chip"
              :class="{ 'is-active': selectedShelves.includes(shelf.code) }"
              :data-scope-shelf="shelf.code"
              @click="toggleShelf(shelf.code)"
            >
              {{ shelf.code }} 架 <span class="hint">{{ shelf.levels.length }} 层</span>
            </button>
          </div>
        </div>

        <div v-if="scopeType === 'levels'" class="scope-picker">
          <div class="form-label">选择层位（建议把本次会互相交换书的源层和目标层都选上）</div>
          <div v-for="group in shelfLevelGroups" :key="group.code" class="scope-group">
            <div class="scope-group__head">{{ group.code }} 架 <span class="hint">{{ group.name }}</span></div>
            <div class="scope-chips">
              <button
                v-for="lv in group.levels"
                :key="lv.code"
                type="button"
                class="scope-chip scope-chip--level"
                :class="{ 'is-active': selectedLevels.includes(lv.code) }"
                :data-scope-level="lv.code"
                @click="toggleLevel(lv.code)"
              >
                {{ lv.code }} <span class="hint">{{ lv.book_count ? `${lv.book_count} 册` : '空' }}</span>
              </button>
            </div>
          </div>
        </div>

        <div class="scope-preview" data-scope-preview>
          <template v-if="previewLoading"><span class="spinner spinner--sm" aria-hidden="true" /> 正在计算范围…</template>
          <template v-else-if="preview">
            <div><b>{{ preview.scope_label }}</b></div>
            <div>目标层位数：<b>{{ preview.level_count }}</b> · 应到复本：<b>{{ preview.expected_count }}</b> 册（{{ preview.edition_count }} 种）</div>
            <div v-if="preview.scope_type === 'all'" class="warn-line">全馆候选较多，识别准确率会低于局部范围；请提前安排约 2–5 小时校对，并给每层拍照（密层建议 2 张近景）。</div>
            <div v-if="preview.expected_count === 0" class="warn-line">所选范围没有在架书籍，请调整范围。</div>
          </template>
          <template v-else><span class="hint">选择范围后显示应到册数与层位。</span></template>
        </div>

        <div class="notice notice--warn" style="margin-top: 12px">
          <Icon name="lock" :size="16" class="notice__icon" />
          <div class="notice__body">
            创建任务即锁定馆藏写操作（扫码、卖出、移动、导入、离线同步等），直到应用或取消；任务可跨时段继续。<br />
            拍照/裁剪 → 识别 → 人工校对 → 未解决项清零 → 应用（可撤销）。未找到/未知位置必须在校对时解决，否则不能应用。
          </div>
        </div>
        <div v-if="createError" class="form-error" role="alert" style="margin-top: 10px">
          <Icon name="alert" :size="15" class="form-error__icon" /><span>{{ createError }}</span>
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="createBusy" @click="closeCreate">取消</button>
        <button
          type="button"
          class="btn btn--primary"
          data-create-confirm
          :disabled="createBusy || previewLoading || !preview || preview.expected_count <= 0"
          @click="confirmCreate"
        >
          <span v-if="createBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ createBusy ? '创建中…' : '创建并锁定书库' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 裁剪 -->
    <PhotoCropSheet
      :open="cropOpen"
      :src="cropSrc"
      :title="cropPhotoId ? '重新裁剪目标层' : '裁剪到目标层'"
      :busy="cropBusy"
      :error="cropError"
      :initial-crop="cropInitial"
      @confirm="onCropConfirm"
      @close="closeCrop"
    />

    <!-- 选书目/复本 -->
    <BaseSheet :open="pickerOpen" :title="pickerSlot?.edition ? '改选书目 / 复本' : '选择书目'" subtitle="只会分配当前在架的复本；同一复本不能出现在两个位置" size="lg" :dismissible="!pickerBusy" @close="closePicker">
      <div class="picker-wrap">
        <div class="picker-search">
          <input
            v-model="pickerQuery"
            class="form-input"
            type="search"
            placeholder="输入书名 / ISBN；留空显示最近书目"
            data-picker-query
            @input="onPickerInput"
            @keyup.enter="runPickerSearch"
          />
          <button type="button" class="btn btn--outline btn--sm" :disabled="pickerBusy" @click="runPickerSearch">搜索</button>
        </div>
        <div class="picker-modes">
          <button type="button" class="picker-mode" :class="{ 'is-active': pickerMode === 'task' }" @click="setPickerMode('task')">本任务应到候选</button>
          <button type="button" class="picker-mode" :class="{ 'is-active': pickerMode === 'all' }" @click="setPickerMode('all')">全馆书目</button>
        </div>
        <div v-if="pickerBusy" class="loading-block"><span class="spinner" aria-hidden="true" />搜索中…</div>
        <div v-else-if="pickerError" class="form-error" role="alert"><Icon name="alert" :size="15" class="form-error__icon" /><span>{{ pickerError }}</span></div>
        <div v-else-if="!pickerResults.length" class="inline-empty">
          <Icon name="search" :size="22" />
          <p class="inline-empty__title">没有找到匹配书目</p>
          <p class="inline-empty__desc">可换关键词，或切到“全馆书目”；如果是馆藏外新书，请先取消任务并手动录入后再整理。</p>
        </div>
        <div v-else class="pick-list">
          <div v-for="item in pickerResults" :key="item.id" class="pick-item" :data-picker-item="item.id">
            <div class="pick-title">
              《{{ item.title || '书名待补充' }}》
              <span v-if="item.in_task" class="tag tag--green">本任务应到</span>
            </div>
            <div class="pick-meta">{{ item.author_text }} · {{ item.isbn13 || '无 ISBN' }}<template v-if="item.publisher"> · {{ item.publisher }}</template></div>
            <div class="pick-copies">
              <button
                v-for="copy in item.copies"
                :key="copy.id"
                type="button"
                class="btn btn--outline btn--xs"
                data-picker-copy
                :disabled="pickerBusy"
                @click="choosePickerCopy(item, copy)"
              >
                选此册 #{{ copy.id }} · {{ copy.location_label || copy.shelf_level_code || '—' }}<template v-if="copy.volume_label"> · {{ copy.volume_label }}</template>
              </button>
              <span v-if="!item.copies.length" class="hint">当前没有在架复本，无法分配</span>
            </div>
          </div>
        </div>
      </div>
    </BaseSheet>

    <!-- 缺失书放入层位 -->
    <BaseSheet :open="missingOpen" title="把未找到的书放入目标层" :subtitle="missingItem ? `《${missingItem.title || '未命名'}》 · 复本 #${missingItem.copy_id}` : ''" size="sm" :dismissible="!missingBusy" @close="closeMissing">
      <div v-if="missingItem" class="missing-form">
        <p class="hint">会插入到所选目标层的末尾；应用前可在该层槽位里上移/下移调整位置。仅列出已有照片的目标层（未拍照层需先拍照）。</p>
        <label class="form-field">
          <span class="form-label">目标层位</span>
          <select v-model="missingLevel" class="form-input" data-missing-level>
            <option v-for="lv in missingLevelOptions" :key="lv.code" :value="lv.code">
              {{ lv.code }} · {{ lv.shelf_name }}第 {{ lv.level_no }} 层（当前 {{ lv.slot_count }} 个槽位）
            </option>
          </select>
        </label>
        <div v-if="missingError" class="form-error" role="alert"><Icon name="alert" :size="15" class="form-error__icon" /><span>{{ missingError }}</span></div>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="missingBusy" @click="closeMissing">取消</button>
        <button type="button" class="btn btn--primary" data-missing-confirm :disabled="missingBusy || !missingLevel" @click="confirmMissingAssign">
          <span v-if="missingBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />放入层位
        </button>
      </template>
    </BaseSheet>

    <!-- 应用确认 -->
    <BaseSheet :open="applyOpen" title="确认应用本次整理" subtitle="应用后会一次性更新全部复本位置；应用前可保存快照并支持撤销" size="md" :dismissible="!applyBusy" @close="closeApply">
      <div v-if="task" class="apply-wrap">
        <div class="apply-grid">
          <div><span>范围</span><b>{{ task.scope_label }}</b></div>
          <div><span>应到/槽位</span><b>{{ task.expected_count }} 册 / {{ task.slot_count }} 个位置</b></div>
          <div><span>跨层</span><b>{{ applyStats.crossLevel }} 册</b></div>
          <div><span>跨架</span><b>{{ applyStats.crossShelf }} 册</b></div>
          <div><span>暂不上架</span><b>{{ applyStats.pending }} 册</b></div>
          <div><span>已卖出/移出</span><b>{{ applyStats.sold }} 册</b></div>
        </div>
        <div class="apply-targets">
          <span class="hint">目标层位：</span>
          <span v-for="code in task.levels.filter((lv) => lv.has_photo).map((lv) => lv.code)" :key="code" class="tag tag--outline mono">{{ code }}</span>
        </div>
        <label class="check-row">
          <input v-model="applyUpdatePhotos" type="checkbox" />
          <span>同时把目标层「层位实拍」更新为新的裁剪照片（推荐；可取消）</span>
        </label>
        <div class="notice notice--mist">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            应用前会自动保存受影响复本的全量快照；应用后若相关复本未被再次改动，可在任务里撤销。已有未解决项为 0；应用后书库写操作解锁。
          </div>
        </div>
        <div v-if="task.over_cost_soft_cap" class="notice notice--warn">
          <Icon name="alert" :size="16" class="notice__icon" /><div class="notice__body">本次识别费用估算已超过软上限 ¥{{ task.cost_soft_cap_cny }}，请确认后再应用。</div>
        </div>
        <div v-if="applyError" class="form-error" role="alert" style="margin-top: 10px">
          <Icon name="alert" :size="15" class="form-error__icon" /><span>{{ applyError }}</span>
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="applyBusy" @click="closeApply">再检查一下</button>
        <button type="button" class="btn btn--primary" data-apply-confirm :disabled="applyBusy" @click="confirmApply">
          <span v-if="applyBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ applyBusy ? '应用中…' : '确认应用' }}
        </button>
      </template>
    </BaseSheet>
  </div>
</template>

<style scoped>
.rearrange-page {
  padding-bottom: 96px;
}
.sr-only-file {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  overflow: hidden;
  pointer-events: none;
}
.section-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
}
.section-title {
  margin: 0;
  font-size: 16px;
  font-weight: 750;
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
}
.section-hint {
  font-size: 12px;
  color: var(--color-muted);
  white-space: nowrap;
}
.intro-card {
  margin-bottom: 14px;
}
.intro-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: flex-start;
}
.intro-ico {
  color: var(--color-green);
  flex-shrink: 0;
}
.intro-desc {
  margin: 8px 0 0;
  color: var(--color-muted);
  line-height: 1.7;
  font-size: 13px;
}
.intro-steps {
  margin: 12px 0 0;
  padding-left: 20px;
  color: var(--color-muted);
  font-size: 12.5px;
  line-height: 1.85;
}
.intro-steps b {
  color: var(--color-ink);
}
.intro-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 14px;
}
.active-card {
  margin-bottom: 14px;
  border: 1px solid #cfe6da;
  background: #f7fcf9;
}
.active-card__head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: center;
  flex-wrap: wrap;
}
.active-card__title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 4px;
}
.history-card {
  margin-bottom: 14px;
}
.task-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.task-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  text-align: left;
  padding: 11px 12px;
  border: 1px solid var(--color-line);
  border-radius: 12px;
  background: var(--color-bg);
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.task-row:hover {
  border-color: #b9d9c9;
  background: #fbfefc;
}
.task-row__title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 13.5px;
}
.task-row__meta {
  margin-top: 4px;
  color: var(--color-muted);
  font-size: 12px;
  line-height: 1.5;
}
.task-row__arrow {
  color: var(--color-muted);
  flex-shrink: 0;
}
.task-summary {
  margin-bottom: 12px;
}
.task-summary__top {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.task-summary__title {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 15px;
}
.task-summary__metrics {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 14px;
  font-size: 12.5px;
  color: var(--color-muted);
}
.task-summary__metrics b {
  color: var(--color-ink);
  font-variant-numeric: tabular-nums;
}
.task-summary__metrics .is-warn b {
  color: var(--color-warn);
}
.task-summary__bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px dashed var(--color-line);
}
.task-summary__usage {
  font-size: 12px;
  color: var(--color-muted);
}
.task-summary__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.applied-summary {
  margin-top: 10px;
  padding: 9px 11px;
  border-radius: 10px;
  background: var(--color-green-soft);
  font-size: 12.5px;
  line-height: 1.65;
  color: #134b36;
}
.lv-chips {
  display: flex;
  gap: 7px;
  overflow-x: auto;
  padding: 2px 2px 9px;
  margin: 0 -2px 4px;
  scrollbar-width: thin;
}
.lv-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
  padding: 7px 10px;
  border: 1px solid var(--color-line);
  border-radius: 10px;
  background: var(--color-bg);
  cursor: pointer;
  color: var(--color-muted);
  font-size: 12px;
  transition: all 0.15s ease;
}
.lv-chip.is-target {
  color: var(--color-ink);
  border-color: #d6e2dc;
}
.lv-chip.is-active {
  border-color: var(--color-green);
  background: var(--color-green-soft);
  color: var(--color-green-dark);
  font-weight: 650;
}
.lv-chip__code {
  font-weight: 700;
  font-size: 12.5px;
}
.lv-chip__meta {
  font-size: 11px;
  white-space: nowrap;
}
.level-card {
  margin-bottom: 12px;
}
.level-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.level-head__actions {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
}
.photo-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}
.photo-card {
  border: 1px solid var(--color-line);
  border-radius: 12px;
  overflow: hidden;
  background: #fbfcfb;
  display: flex;
  flex-direction: column;
}
.photo-thumb {
  position: relative;
  aspect-ratio: 4 / 3;
  background: #eef2ef;
  overflow: hidden;
}
.photo-thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.photo-seq {
  position: absolute;
  left: 6px;
  top: 6px;
  min-width: 24px;
  height: 22px;
  padding: 0 6px;
  border-radius: 7px;
  background: rgba(16, 26, 21, 0.72);
  color: #fff;
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.photo-thumb :deep(.pill) {
  position: absolute;
  right: 6px;
  top: 6px;
  background: rgba(255, 255, 255, 0.94);
}
.photo-info {
  padding: 7px 8px 4px;
  min-height: 34px;
}
.photo-meta {
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.photo-error {
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--color-danger);
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.photo-ops {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  padding: 4px 6px 7px;
  border-top: 1px dashed var(--color-line);
}
.photo-empty {
  margin: 8px 0 4px;
}
.photo-merge-hint {
  margin: 8px 0 6px;
  line-height: 1.55;
}
.slot-tools {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  margin: 6px 0 8px;
}
.slot-tools .hint {
  font-size: 11.5px;
}
.slot-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
  margin-top: 6px;
}
.slot-row {
  display: flex;
  gap: 9px;
  align-items: flex-start;
  padding: 9px;
  border: 1px solid var(--color-line);
  border-radius: 11px;
  background: var(--color-bg);
}
.slot-row.is-issue {
  border-color: #f0d4a8;
  background: #fffbf4;
}
.slot-row.is-moved {
  border-left: 3px solid #7ba79a;
}
.slot-pos {
  flex-shrink: 0;
  width: 24px;
  height: 24px;
  border-radius: 8px;
  background: var(--color-mist);
  color: var(--color-muted);
  font-size: 12px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-variant-numeric: tabular-nums;
}
.slot-main {
  flex: 1;
  min-width: 0;
}
.slot-title {
  font-size: 13.5px;
  font-weight: 650;
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.slot-author {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--color-muted);
  margin-left: 4px;
}
.slot-unknown {
  color: var(--color-warn);
}
.slot-reason {
  display: inline-block;
  margin-left: 6px;
  font-size: 11.5px;
  font-weight: 400;
  color: var(--color-muted);
}
.slot-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 8px;
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--color-muted);
  align-items: center;
}
.slot-spine {
  max-width: 100%;
  overflow-wrap: anywhere;
}
.slot-conf {
  font-size: 10.5px;
  color: #8a8f8c;
}
.slot-loc {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
  margin-top: 5px;
  font-size: 12px;
  color: var(--color-muted);
}
.slot-loc b {
  color: var(--color-green-dark);
  font-weight: 650;
}
.slot-loc :deep(.pill) {
  margin-left: 2px;
}
.slot-issue {
  margin-top: 5px;
  font-size: 11.5px;
  color: var(--color-warn);
  font-weight: 600;
}
.slot-ops {
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
  align-items: flex-end;
}
.slot-ops__row {
  display: flex;
  gap: 3px;
}
.missing-card {
  margin-bottom: 12px;
}
.missing-list {
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.missing-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 8px 9px;
  border: 1px solid #f0d4a8;
  border-radius: 10px;
  background: #fffbf4;
}
.missing-row.is-resolved {
  border-color: var(--color-line);
  background: #fafcfb;
}
.missing-main {
  min-width: 0;
  flex: 1;
}
.missing-title {
  font-size: 13px;
  font-weight: 650;
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.missing-meta {
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.missing-ops {
  display: flex;
  gap: 5px;
  flex-wrap: wrap;
  align-items: center;
}
.blocker-card {
  margin-bottom: 12px;
  border-color: #f0d4a8;
  background: #fffbf4;
}
.blocker-list {
  margin: 0;
  padding-left: 18px;
  font-size: 12.5px;
  line-height: 1.8;
  color: #6e4b00;
  overflow-wrap: anywhere;
}
.bottom-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 10px 0 4px;
}
.bottom-actions__hint {
  flex: 1;
  min-width: 120px;
}
.scope-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.scope-options {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}
.scope-option {
  display: flex;
  flex-direction: column;
  gap: 3px;
  text-align: left;
  padding: 10px;
  border: 1px solid var(--color-line);
  border-radius: 11px;
  background: var(--color-bg);
  cursor: pointer;
  color: var(--color-muted);
  font-size: 11.5px;
  line-height: 1.5;
}
.scope-option b {
  color: var(--color-ink);
  font-size: 13px;
}
.scope-option.is-active {
  border-color: var(--color-green);
  background: var(--color-green-soft);
  color: var(--color-green-dark);
}
.scope-option.is-active b {
  color: var(--color-green-dark);
}
.scope-picker {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.scope-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.scope-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 7px 10px;
  border: 1px solid var(--color-line);
  border-radius: 9px;
  background: var(--color-bg);
  font-size: 12.5px;
  cursor: pointer;
  color: var(--color-ink);
}
.scope-chip.is-active {
  border-color: var(--color-green);
  background: var(--color-green-soft);
  color: var(--color-green-dark);
  font-weight: 650;
}
.scope-group__head {
  font-size: 12px;
  font-weight: 650;
  margin: 4px 0 4px;
}
.scope-preview {
  padding: 10px 11px;
  border-radius: 11px;
  background: var(--color-mist);
  font-size: 12.5px;
  line-height: 1.75;
  min-height: 48px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.warn-line {
  color: var(--color-warn);
  font-weight: 600;
}
.picker-wrap {
  display: flex;
  flex-direction: column;
  gap: 9px;
}
.picker-search {
  display: flex;
  gap: 6px;
}
.picker-search .form-input {
  flex: 1;
  min-width: 0;
}
.picker-modes {
  display: flex;
  gap: 6px;
}
.picker-mode {
  padding: 5px 10px;
  border: 1px solid var(--color-line);
  border-radius: 8px;
  background: var(--color-bg);
  font-size: 12px;
  color: var(--color-muted);
  cursor: pointer;
}
.picker-mode.is-active {
  border-color: var(--color-green);
  background: var(--color-green-soft);
  color: var(--color-green-dark);
  font-weight: 650;
}
.pick-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  max-height: 52vh;
  overflow: auto;
  padding-right: 2px;
}
.pick-item {
  border: 1px solid var(--color-line);
  border-radius: 11px;
  padding: 9px 10px;
  background: var(--color-bg);
}
.pick-title {
  font-size: 13px;
  font-weight: 650;
  line-height: 1.5;
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  align-items: center;
  overflow-wrap: anywhere;
}
.pick-meta {
  margin-top: 2px;
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.pick-copies {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 7px;
  align-items: center;
}
.missing-form {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.apply-wrap {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.apply-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}
.apply-grid > div {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 8px 9px;
  border-radius: 9px;
  background: var(--color-mist);
  font-size: 12px;
}
.apply-grid span {
  color: var(--color-muted);
}
.apply-grid b {
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}
.apply-targets {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  align-items: center;
}
.check-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 12.5px;
  line-height: 1.6;
  padding: 8px 9px;
  border: 1px solid var(--color-line);
  border-radius: 10px;
  cursor: pointer;
}
.check-row input {
  margin-top: 2px;
  accent-color: var(--color-green);
}
.task-card-empty {
  padding: 20px;
  text-align: center;
}
@media (max-width: 640px) {
  .scope-options {
    grid-template-columns: 1fr;
  }
  .slot-row {
    flex-wrap: wrap;
  }
  .slot-ops {
    flex-direction: row;
    width: 100%;
    justify-content: flex-end;
    align-items: center;
  }
  .slot-ops__row {
    margin-left: auto;
  }
  .photo-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}
</style>
