<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import BaseSheet from './BaseSheet.vue'
import BookCover from './BookCover.vue'
import Icon from './Icon.vue'
import { ApiError, deleteEditionCover, uploadEditionCover } from '../api'
import { showToast } from '../toast'
import type { CoverBook, EditionDetail } from '../types'
import { prepareCoverFile } from '../utils/image'

/**
 * 手动更换封面：
 * - 手机“拍照”调用系统相机（input capture=environment）；
 * - “从相册选择”调用文件选择；
 * - 前端压缩到最长边 1600px 的 JPEG 再上传，后端再做一次真实图片校验与去 EXIF；
 * - 保存后后端版本 +1，封面 URL 自动带 manual=1，避免被自动抓取图规则误判/覆盖。
 */
const props = withDefaults(
  defineProps<{
    open: boolean
    editionId: number | null
    current: CoverBook | null
    title?: string
  }>(),
  { title: '更换封面' },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'updated', edition: EditionDetail): void
}>()

const fileInput = ref<HTMLInputElement | null>(null)
const cameraInput = ref<HTMLInputElement | null>(null)
const previewUrl = ref('')
const pendingFile = ref<File | null>(null)
const processing = ref(false)
const saving = ref(false)
const removing = ref(false)
const error = ref('')
const confirmRemove = ref(false)
const currentUrl = ref('')

const busy = computed(() => processing.value || saving.value || removing.value)
const canSave = computed(() => Boolean(pendingFile.value) && !busy.value && props.editionId != null)
const hasCurrentCover = computed(() => Boolean(currentUrl.value))

function cleanupPreview(): void {
  if (previewUrl.value) {
    URL.revokeObjectURL(previewUrl.value)
    previewUrl.value = ''
  }
  pendingFile.value = null
}

function reset(): void {
  cleanupPreview()
  error.value = ''
  confirmRemove.value = false
  processing.value = false
  saving.value = false
  removing.value = false
  currentUrl.value = props.current?.cover_url ?? ''
}

watch(
  () => props.open,
  (open) => {
    if (open) reset()
    else cleanupPreview()
  },
  { immediate: true },
)

onBeforeUnmount(cleanupPreview)

function errorMessageOf(err: unknown, fallback: string): string {
  if (err instanceof ApiError) return err.message || fallback
  if (err instanceof Error && err.message) return err.message
  return fallback
}

function pick(kind: 'camera' | 'file'): void {
  if (busy.value || props.editionId == null) return
  error.value = ''
  confirmRemove.value = false
  const input = kind === 'camera' ? cameraInput.value : fileInput.value
  input?.click()
}

async function onPicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (input) input.value = ''
  if (!file) return
  error.value = ''
  confirmRemove.value = false
  processing.value = true
  try {
    const prepared = await prepareCoverFile(file)
    cleanupPreview()
    pendingFile.value = prepared
    previewUrl.value = URL.createObjectURL(prepared)
  } catch (err) {
    cleanupPreview()
    error.value = errorMessageOf(err, '图片读取失败，请换一张图片后重试')
  } finally {
    processing.value = false
  }
}

async function save(): Promise<void> {
  if (!pendingFile.value || props.editionId == null || busy.value) return
  saving.value = true
  error.value = ''
  try {
    const response = await uploadEditionCover(props.editionId, pendingFile.value)
    showToast('封面已更新', 'success')
    cleanupPreview()
    emit('updated', response.edition)
    emit('close')
  } catch (err) {
    error.value = errorMessageOf(err, '封面上传失败，请稍后重试')
  } finally {
    saving.value = false
  }
}

async function remove(): Promise<void> {
  if (!hasCurrentCover.value || props.editionId == null || busy.value) return
  if (!confirmRemove.value) {
    confirmRemove.value = true
    return
  }
  removing.value = true
  error.value = ''
  try {
    const response = await deleteEditionCover(props.editionId)
    showToast('封面已移除，将使用文字封面', 'info')
    currentUrl.value = ''
    emit('updated', response.edition)
    emit('close')
  } catch (err) {
    error.value = errorMessageOf(err, '移除封面失败，请稍后重试')
  } finally {
    removing.value = false
  }
}

function close(): void {
  if (busy.value) return
  emit('close')
}
</script>

<template>
  <BaseSheet
    :open="open"
    :title="title"
    subtitle="拍照或从相册选择；图片只保存到本机服务端，用于替换当前封面，不会上传到第三方"
    size="md"
    :dismissible="!busy"
    @close="close"
  >
    <div class="cover-editor">
      <div class="cover-editor__preview-wrap">
        <div class="cover-editor__frame">
          <img v-if="previewUrl" class="cover-editor__img" :src="previewUrl" alt="待保存的封面预览" />
          <BookCover v-else-if="current" :book="current" eager />
        </div>
        <p class="cover-editor__caption">
          <template v-if="previewUrl">预览（按 2:3 封面框裁切展示）；确认主体合适后点“保存封面”。</template>
          <template v-else>当前封面；选择图片后会先显示预览。</template>
        </p>
      </div>

      <div class="cover-editor__actions">
        <button type="button" class="btn btn--soft cover-editor__action" :disabled="busy" @click="pick('camera')">
          <Icon name="camera" :size="18" />拍照
        </button>
        <button type="button" class="btn btn--outline cover-editor__action" :disabled="busy" @click="pick('file')">
          <Icon name="image" :size="18" />从相册选择
        </button>
      </div>
      <p class="hint cover-editor__hint">
        手机建议让封面主体居中并尽量占满画面；系统会按 2:3 居中裁切展示。支持 JPG/PNG/WebP，照片会先压缩再上传。
      </p>

      <div v-if="processing" class="cover-editor__state">
        <span class="spinner spinner--sm" aria-hidden="true" />正在读取并压缩图片…
      </div>
      <div v-if="error" class="form-error" role="alert">
        <Icon name="alert" :size="15" class="form-error__icon" />
        <span>{{ error }}</span>
      </div>

      <div v-if="hasCurrentCover && !previewUrl" class="cover-editor__remove">
        <button
          type="button"
          class="link link-btn cover-editor__remove-btn"
          :disabled="busy"
          @click="remove"
        >
          <Icon name="trash" :size="14" />
          {{ confirmRemove ? '再点一次确认移除封面' : '移除当前封面（回退文字封面）' }}
        </button>
        <p v-if="confirmRemove" class="hint">移除后若仍找不到合适图片，可稍后重新上传；重新“获取资料”时可能再次自动抓取封面。</p>
      </div>

      <input
        ref="fileInput"
        class="cover-editor__input"
        type="file"
        accept="image/jpeg,image/png,image/webp"
        tabindex="-1"
        aria-hidden="true"
        @change="onPicked"
      />
      <input
        ref="cameraInput"
        class="cover-editor__input"
        type="file"
        accept="image/*"
        capture="environment"
        tabindex="-1"
        aria-hidden="true"
        @change="onPicked"
      />
    </div>

    <template #footer>
      <button type="button" class="btn btn--outline" :disabled="busy" @click="close">取消</button>
      <button type="button" class="btn btn--primary" :disabled="!canSave" @click="save">
        <span v-if="saving" class="spinner spinner--light spinner--sm" aria-hidden="true" />
        {{ saving ? '保存中…' : '保存封面' }}
      </button>
    </template>
  </BaseSheet>
</template>

<style scoped>
.cover-editor {
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.cover-editor__preview-wrap {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}
.cover-editor__frame {
  width: min(190px, 48vw);
  aspect-ratio: 2 / 3;
  border-radius: 10px;
  overflow: hidden;
  background: #f1f3f0;
  box-shadow: 0 8px 24px rgba(23, 27, 25, 0.14);
}
.cover-editor__img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.cover-editor__caption {
  margin: 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--color-muted, #68716d);
  text-align: center;
  max-width: 300px;
}
.cover-editor__actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}
.cover-editor__action {
  min-height: 44px;
  justify-content: center;
}
.cover-editor__hint {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
}
.cover-editor__state {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--color-muted, #68716d);
}
.cover-editor__remove {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-top: 4px;
  border-top: 1px dashed var(--color-line, #e4e8e4);
}
.cover-editor__remove-btn {
  align-self: flex-start;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 13px;
}
.cover-editor__remove .hint {
  margin: 0;
  font-size: 12px;
}
.cover-editor__input {
  position: absolute;
  width: 1px;
  height: 1px;
  margin: -1px;
  padding: 0;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}
</style>
