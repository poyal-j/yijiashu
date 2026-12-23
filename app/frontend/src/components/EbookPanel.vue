<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import BaseSheet from './BaseSheet.vue'
import Icon from './Icon.vue'
import StatusPill from './StatusPill.vue'
import {
  EBOOK_ACCEPT,
  EBOOK_MAX_BYTES,
  deleteEbook,
  ebookErrorMessage,
  updateEbookStatus,
  uploadEditionEbook,
  validateEbookFile,
} from '../api/ebooks'
import { EBOOK_STATUS_LABEL } from '../constants'
import { showToast } from '../toast'
import {
  EBOOK_STATUS_OPTIONS,
  buildReaderLink,
  ebookStatusTone,
  formatEbookKind,
  formatFileSize,
  normalizeEbookStatus,
  type EbookEdition,
  type EbookItem,
  type EbookStatusValue,
  type EbookUpdatePayload,
  type EbookUpdateReason,
} from '../types/ebooks'
import { formatDateTime } from '../utils'

/**
 * 图书详情「电子书」区块（供 BookDetailView 集成）。
 * - props：editionId，以及 edition.ebooks / edition.ebook_status（响应式同步）；
 * - emits：updated（上传 / 删除 / 状态变更后），payload 携带 reason 与最新 edition 摘要；
 *   父组件可忽略 payload 直接重新拉取详情；面板内部已先本地更新，不刷新也可用。
 */
const props = withDefaults(
  defineProps<{
    editionId: number
    ebooks?: EbookItem[]
    ebookStatus?: string
  }>(),
  {
    ebooks: () => [],
    ebookStatus: 'missing',
  },
)

const emit = defineEmits<{
  (e: 'updated', payload: EbookUpdatePayload): void
}>()

const localEbooks = ref<EbookItem[]>([...(props.ebooks ?? [])])
const localStatus = ref<string>(props.ebookStatus || 'missing')

watch(
  () => props.ebooks,
  (next) => {
    localEbooks.value = [...(next ?? [])]
  },
  { deep: true },
)

watch(
  () => props.ebookStatus,
  (next) => {
    if (next) localStatus.value = next
  },
)

watch(
  () => props.editionId,
  () => {
    localEbooks.value = [...(props.ebooks ?? [])]
    localStatus.value = props.ebookStatus || 'missing'
    deleteTarget.value = null
    statusOpen.value = false
    statusError.value = ''
  },
)

function errorMessageOf(error: unknown, fallback: string): string {
  return ebookErrorMessage(error, fallback)
}

const hasFiles = computed(() => localEbooks.value.length > 0)
const statusLabel = computed(() => EBOOK_STATUS_LABEL[localStatus.value] ?? localStatus.value ?? '—')
const statusTone = computed(() => ebookStatusTone(localStatus.value))
const uploadLimitText = computed(() => formatFileSize(EBOOK_MAX_BYTES))

function readerLink(file: EbookItem): { path: string; query: Record<string, string> } {
  return buildReaderLink(file, { editionId: props.editionId })
}

/** 用服务端返回的 edition 同步本地状态；缺少 ebooks 字段时用 fallback 兜底。 */
function applyEdition(edition: EbookEdition | undefined, reason: EbookUpdateReason, extra?: EbookItem): void {
  if (edition && typeof edition === 'object') {
    if (typeof edition.ebook_status === 'string' && edition.ebook_status) {
      localStatus.value = edition.ebook_status
    }
    if (Array.isArray(edition.ebooks)) {
      const incoming = [...edition.ebooks]
      // 上传成功但 edition.ebooks 暂未包含新文件时，补入返回的 ebook，避免“上传成功却看不到”的错觉。
      if (reason === 'upload' && extra && !incoming.some((item) => item.id === extra.id)) {
        incoming.push(extra)
      }
      localEbooks.value = incoming
      return
    }
  }
  if (reason === 'upload' && extra) {
    if (!localEbooks.value.some((item) => item.id === extra.id)) {
      localEbooks.value = [...localEbooks.value, extra]
    }
    localStatus.value = 'have'
  } else if (reason === 'delete' && extra) {
    const next = localEbooks.value.filter((item) => item.id !== extra.id)
    localEbooks.value = next
    if (!next.length && localStatus.value === 'have') localStatus.value = 'missing'
  }
}

function emitUpdated(reason: EbookUpdateReason, edition?: EbookEdition): void {
  const payload: EbookUpdatePayload = {
    reason,
    edition,
    ebooks: [...localEbooks.value],
    ebook_status: localStatus.value,
  }
  emit('updated', payload)
}

/* ------------------------------ 上传 ------------------------------ */

const fileInputRef = ref<HTMLInputElement | null>(null)
const uploading = ref(false)
const uploadNotice = ref('')

function triggerUpload(): void {
  if (uploading.value) return
  fileInputRef.value?.click()
}

async function onFileChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (input) input.value = ''
  if (!file || uploading.value) return
  const invalid = validateEbookFile(file)
  if (invalid) {
    showToast(invalid, 'error')
    return
  }
  uploading.value = true
  uploadNotice.value = `正在上传「${file.name}」… 大文件可能需要一些时间，请勿关闭页面。`
  try {
    const result = await uploadEditionEbook(props.editionId, file)
    applyEdition(result.edition, 'upload', result.ebook)
    showToast('电子书已上传，可在线阅读', 'success')
    emitUpdated('upload', result.edition)
  } catch (error) {
    showToast(errorMessageOf(error, '上传失败，请稍后重试'), 'error')
  } finally {
    uploading.value = false
    uploadNotice.value = ''
  }
}

/* ------------------------------ 删除 ------------------------------ */

const deleteTarget = ref<EbookItem | null>(null)
const deleteOpen = computed(() => Boolean(deleteTarget.value))
const deleting = ref(false)
const deleteError = ref('')

function requestDelete(file: EbookItem): void {
  if (deleting.value) return
  deleteError.value = ''
  deleteTarget.value = file
}

function closeDelete(): void {
  if (deleting.value) return
  deleteTarget.value = null
  deleteError.value = ''
}

async function confirmDelete(): Promise<void> {
  const target = deleteTarget.value
  if (!target || deleting.value) return
  deleting.value = true
  deleteError.value = ''
  try {
    const result = await deleteEbook(target.id)
    applyEdition(result.edition, 'delete', target)
    showToast('电子书已删除', 'success')
    deleteTarget.value = null
    emitUpdated('delete', result.edition)
  } catch (error) {
    deleteError.value = errorMessageOf(error, '删除失败，请稍后重试')
  } finally {
    deleting.value = false
  }
}

/* ------------------------------ 状态设置 ------------------------------ */

const statusOpen = ref(false)
const statusDraft = ref<EbookStatusValue | ''>('')
const savingStatus = ref(false)
const statusError = ref('')

function isStatusDisabled(value: EbookStatusValue): boolean {
  // 有文件：仅允许 have；无文件：不能设为 have（与后端校验一致）。
  if (hasFiles.value) return value !== 'have'
  return value === 'have'
}

function openStatus(): void {
  const current = normalizeEbookStatus(localStatus.value)
  statusDraft.value = hasFiles.value ? 'have' : current || 'missing'
  statusError.value = ''
  statusOpen.value = true
}

function closeStatus(): void {
  if (savingStatus.value) return
  statusOpen.value = false
  statusError.value = ''
}

const statusDirty = computed(() => {
  const current = normalizeEbookStatus(localStatus.value)
  return Boolean(statusDraft.value) && statusDraft.value !== current
})

async function saveStatus(): Promise<void> {
  if (savingStatus.value) return
  const next = statusDraft.value
  if (!next) {
    statusError.value = '请选择电子版状态'
    return
  }
  if (isStatusDisabled(next)) {
    statusError.value = hasFiles.value
      ? '已有电子书文件时状态只能为「已有电子版」；如需修改，请先删除全部文件'
      : '尚未上传文件，不能设为「已有电子版」；请先上传 PDF / EPUB'
    return
  }
  if (!statusDirty.value) {
    statusOpen.value = false
    return
  }
  savingStatus.value = true
  statusError.value = ''
  try {
    const result = await updateEbookStatus(props.editionId, next)
    localStatus.value = result.edition?.ebook_status || next
    if (Array.isArray(result.edition?.ebooks)) localEbooks.value = [...result.edition.ebooks]
    showToast('电子版状态已更新', 'success')
    statusOpen.value = false
    emitUpdated('status', result.edition)
  } catch (error) {
    statusError.value = errorMessageOf(error, '状态更新失败，请稍后重试')
  } finally {
    savingStatus.value = false
  }
}
</script>

<template>
  <section class="detail-section ebook-panel" aria-label="电子书">
    <div class="section-head ebook-panel__head">
      <div class="ebook-panel__title">
        <h3 class="section-title">电子书</h3>
        <StatusPill :label="statusLabel" :tone="statusTone" :dot="hasFiles" />
      </div>
      <div class="ebook-panel__head-actions">
        <button type="button" class="btn btn--outline btn--sm" :disabled="uploading" @click="openStatus">
          <Icon name="tune" :size="16" />设置状态
        </button>
        <button type="button" class="btn btn--primary btn--sm" :disabled="uploading" @click="triggerUpload">
          <span v-if="uploading" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="upload" :size="16" />
          {{ uploading ? '上传中…' : '上传文件' }}
        </button>
      </div>
    </div>

    <p class="ebook-panel__hint">
      支持 PDF / EPUB，单文件不超过 {{ uploadLimitText }}；同一文件不会重复上传。电子书文件仅登录后可读，不通过静态目录公开。
    </p>

    <input
      ref="fileInputRef"
      type="file"
      class="sr-only"
      :accept="EBOOK_ACCEPT"
      tabindex="-1"
      aria-hidden="true"
      @change="onFileChange"
    />

    <div v-if="uploadNotice" class="notice notice--mist ebook-panel__notice" role="status">
      <span class="spinner spinner--sm" aria-hidden="true" />
      <div class="notice__body">{{ uploadNotice }}</div>
    </div>

    <ul v-if="localEbooks.length" class="ebook-files">
      <li v-for="file in localEbooks" :key="file.id" class="ebook-file">
        <span class="ebook-file__icon" aria-hidden="true"><Icon name="file" :size="20" /></span>
        <div class="ebook-file__main">
          <div class="ebook-file__name-line">
            <span class="ebook-file__name" :title="file.filename">{{ file.filename }}</span>
            <span class="tag" :class="file.format === 'pdf' ? 'tag--green' : 'tag--outline'">
              {{ formatEbookKind(file.format) }}
            </span>
          </div>
          <p class="ebook-file__meta">
            <span class="mono">{{ formatFileSize(file.size_bytes) }}</span>
            <span class="ebook-file__dot" aria-hidden="true">·</span>
            <span>{{ file.uploaded_by_name || '上传人未知' }}</span>
            <span class="ebook-file__dot" aria-hidden="true">·</span>
            <span class="mono">{{ formatDateTime(file.created_at) }}</span>
          </p>
        </div>
        <div class="ebook-file__actions">
          <RouterLink :to="readerLink(file)" class="btn btn--primary btn--sm ebook-file__read">
            <Icon name="open" :size="15" />在线阅读
          </RouterLink>
          <button
            type="button"
            class="icon-btn icon-btn--sm icon-btn--danger"
            :disabled="deleting"
            :aria-label="`删除电子书 ${file.filename}`"
            title="删除电子书"
            @click="requestDelete(file)"
          >
            <Icon name="trash" :size="17" />
          </button>
        </div>
      </li>
    </ul>

    <div v-else class="ebook-empty">
      <span class="ebook-empty__icon" aria-hidden="true"><Icon name="open" :size="22" /></span>
      <div class="ebook-empty__text">
        <p class="ebook-empty__title">还没有电子书文件</p>
        <p class="ebook-empty__desc">
          上传 PDF / EPUB 后即可在线阅读，状态会自动设为「已有电子版」；没有文件时可先设置“待补充 / 暂无 / 其他版本 / 无需补充”。
        </p>
      </div>
      <button type="button" class="btn btn--soft btn--sm" :disabled="uploading" @click="triggerUpload">
        <Icon name="upload" :size="15" />上传 PDF / EPUB
      </button>
    </div>

    <!-- 删除确认 -->
    <BaseSheet
      :open="deleteOpen"
      title="删除电子书"
      :subtitle="deleteTarget ? deleteTarget.filename : ''"
      size="sm"
      :dismissible="!deleting"
      :close-on-overlay="!deleting"
      @close="closeDelete"
    >
      <div class="notice notice--warn">
        <Icon name="alert" :size="16" class="notice__icon" />
        <div class="notice__body">
          删除后文件不可恢复。若该书目没有其他电子书文件且状态为「已有电子版」，状态会自动改为「暂无电子版」。
        </div>
      </div>
      <div v-if="deleteError" class="form-error" role="alert" style="margin-top: 12px">
        <Icon name="alert" :size="15" class="form-error__icon" />
        <span>{{ deleteError }}</span>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="deleting" @click="closeDelete">取消</button>
        <button type="button" class="btn btn--danger" :disabled="deleting" @click="confirmDelete">
          <span v-if="deleting" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="trash" :size="15" />
          {{ deleting ? '删除中…' : '确认删除' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 状态设置 -->
    <BaseSheet
      :open="statusOpen"
      title="设置电子版状态"
      subtitle="状态用于电子书补全清单的统计与筛选"
      size="md"
      :dismissible="!savingStatus"
      :close-on-overlay="!savingStatus"
      @close="closeStatus"
    >
      <div class="notice notice--mist" style="margin-bottom: 12px">
        <Icon name="info" :size="16" class="notice__icon" />
        <div class="notice__body">
          <template v-if="hasFiles">
            该书目已上传 {{ localEbooks.length }} 个电子书文件，状态只能保持为「已有电子版」。如需改为其他状态，请先删除全部文件。
          </template>
          <template v-else>
            尚未上传电子书文件，不能设为「已有电子版」；上传 PDF / EPUB 后会自动设为「已有电子版」。
          </template>
        </div>
      </div>

      <div class="status-options" role="radiogroup" aria-label="电子版状态">
        <button
          v-for="option in EBOOK_STATUS_OPTIONS"
          :key="option.value"
          type="button"
          role="radio"
          class="status-option"
          :class="{ 'is-active': statusDraft === option.value, 'is-disabled': isStatusDisabled(option.value) }"
          :aria-checked="statusDraft === option.value"
          :disabled="isStatusDisabled(option.value) || savingStatus"
          @click="statusDraft = option.value"
        >
          <span class="status-option__radio" aria-hidden="true">
            <Icon v-if="statusDraft === option.value" name="check" :size="12" :stroke-width="2.4" />
          </span>
          <span class="status-option__text">
            <span class="status-option__label">
              {{ option.label }}
              <span v-if="isStatusDisabled(option.value)" class="tag tag--outline">当前不可选</span>
            </span>
            <span class="status-option__desc">{{ option.desc }}</span>
          </span>
        </button>
      </div>

      <div v-if="statusError" class="form-error" role="alert" style="margin-top: 12px">
        <Icon name="alert" :size="15" class="form-error__icon" />
        <span>{{ statusError }}</span>
      </div>

      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="savingStatus" @click="closeStatus">取消</button>
        <button
          type="button"
          class="btn btn--primary"
          :disabled="savingStatus || !statusDraft || !statusDirty"
          @click="saveStatus"
        >
          <span v-if="savingStatus" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="check" :size="15" />
          {{ savingStatus ? '保存中…' : '保存状态' }}
        </button>
      </template>
    </BaseSheet>
  </section>
</template>

<style scoped>
.ebook-panel {
  margin-top: 20px;
}

.ebook-panel__head {
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 2px;
}

.ebook-panel__title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.ebook-panel__head-actions {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-shrink: 0;
}

.ebook-panel__hint {
  margin: 2px 0 10px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-muted);
}

.ebook-panel__notice {
  margin-bottom: 10px;
  align-items: center;
}

.ebook-files {
  border-top: 1px solid var(--color-line);
}

.ebook-file {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 11px 0;
  border-bottom: 1px solid var(--color-line);
}

.ebook-file__icon {
  width: 38px;
  height: 38px;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 10px;
  background: var(--color-green-soft);
  color: var(--color-green);
}

.ebook-file__main {
  flex: 1;
  min-width: 0;
}

.ebook-file__name-line {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
}

.ebook-file__name {
  font-size: 14px;
  font-weight: 600;
  line-height: 1.45;
  color: var(--color-ink);
  word-break: break-word;
  overflow-wrap: anywhere;
}

.ebook-file__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 5px;
  margin-top: 3px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--color-muted);
}

.ebook-file__dot {
  color: #c2c9c5;
}

.ebook-file__actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.ebook-file__read {
  min-height: 34px;
  padding: 0 11px;
  font-size: 12.5px;
}

.ebook-empty {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 14px;
  border-radius: 12px;
  background: var(--color-mist);
}

.ebook-empty__icon {
  width: 40px;
  height: 40px;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: #fff;
  color: #8e9993;
}

.ebook-empty__text {
  flex: 1;
  min-width: 0;
}

.ebook-empty__title {
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
  line-height: 1.45;
}

.ebook-empty__desc {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-muted);
}

.ebook-empty > .btn {
  flex-shrink: 0;
}

/* 状态设置选项 */
.status-options {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.status-option {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  width: 100%;
  padding: 10px 11px;
  border-radius: 11px;
  border: 1px solid var(--color-line);
  background: #fff;
  text-align: left;
  transition: border-color 0.16s ease, background 0.16s ease, opacity 0.16s ease;
}

.status-option:hover:not(:disabled) {
  border-color: #c7d2cd;
  background: #fbfcfb;
}

.status-option.is-active {
  border-color: rgba(9, 115, 79, 0.42);
  background: var(--color-green-soft);
}

.status-option.is-disabled {
  opacity: 0.56;
  cursor: not-allowed;
  background: var(--color-mist);
}

.status-option__radio {
  width: 18px;
  height: 18px;
  flex-shrink: 0;
  margin-top: 1px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  border: 1.5px solid #c3cbc6;
  color: #fff;
  background: #fff;
  transition: background 0.16s ease, border-color 0.16s ease;
}

.status-option.is-active .status-option__radio {
  background: var(--color-green);
  border-color: var(--color-green);
}

.status-option__text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1;
}

.status-option__label {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 13.5px;
  font-weight: 650;
  line-height: 1.45;
  color: var(--color-ink);
}

.status-option__desc {
  font-size: 12px;
  line-height: 1.55;
  color: var(--color-muted);
}

@media (max-width: 560px) {
  .ebook-file {
    flex-wrap: wrap;
    align-items: flex-start;
  }

  .ebook-file__main {
    flex: 1 1 calc(100% - 48px);
  }

  .ebook-file__actions {
    width: 100%;
    padding-left: 48px;
    justify-content: flex-start;
  }

  .ebook-empty {
    flex-wrap: wrap;
  }

  .ebook-empty > .btn {
    margin-left: 51px;
  }
}

@media (min-width: 1024px) {
  .ebook-panel {
    margin-top: 24px;
  }
}
</style>
