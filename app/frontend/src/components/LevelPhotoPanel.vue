<script setup lang="ts">
import { ref, watch } from 'vue'
import Icon from './Icon.vue'
import { deleteLevelPhoto, uploadLevelPhoto } from '../api'
import { prepareImageFile } from '../utils/image'
import { showToast } from '../toast'

/**
 * V1.1 层位实拍照片：点开层位时与书脊示意、书单一起查看。
 * - 上传/更换：手机相册或拍照，前端压缩为最长边 ≤1600 的 JPEG，后端再校验/去 EXIF/压缩；
 * - 移除：二次确认后删除；不影响本层书目与书单；
 * - 照片仅登录后可读取，保存在 data/covers/level-*，随 covers 一起备份。
 */
const props = withDefaults(
  defineProps<{
    levelCode: string
    photoUrl?: string | null
    disabled?: boolean
  }>(),
  { photoUrl: null, disabled: false },
)

const emit = defineEmits<{
  (e: 'updated', photoUrl: string | null): void
}>()

const inputRef = ref<HTMLInputElement | null>(null)
const currentUrl = ref<string | null>(props.photoUrl)
const uploading = ref(false)
const removing = ref(false)
const confirmRemove = ref(false)
const error = ref('')

watch(
  () => props.photoUrl,
  (value) => {
    currentUrl.value = value ?? null
  },
)

watch(
  () => props.levelCode,
  () => {
    confirmRemove.value = false
    error.value = ''
  },
)

function pickFile(): void {
  if (uploading.value || removing.value || props.disabled) return
  error.value = ''
  inputRef.value?.click()
}

async function onFileChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  uploading.value = true
  error.value = ''
  try {
    const prepared = await prepareImageFile(file, 1600, 0.85)
    const res = await uploadLevelPhoto(props.levelCode, prepared)
    currentUrl.value = res.photo_url
    emit('updated', res.photo_url)
    showToast('层位照片已保存', 'success')
  } catch (err) {
    error.value = errorMessageOf(err, '层位照片上传失败，请重试')
  } finally {
    uploading.value = false
  }
}

async function removePhoto(): Promise<void> {
  if (uploading.value || removing.value) return
  if (!confirmRemove.value) {
    confirmRemove.value = true
    return
  }
  removing.value = true
  error.value = ''
  try {
    const res = await deleteLevelPhoto(props.levelCode)
    currentUrl.value = res.photo_url
    confirmRemove.value = false
    emit('updated', res.photo_url)
    showToast('已移除层位照片', 'success')
  } catch (err) {
    error.value = errorMessageOf(err, '移除失败，请稍后重试')
  } finally {
    removing.value = false
  }
}

function errorMessageOf(err: unknown, fallback: string): string {
  if (err && typeof err === 'object' && 'message' in err && typeof (err as { message?: unknown }).message === 'string') {
    return (err as { message: string }).message || fallback
  }
  return fallback
}
</script>

<template>
  <section class="level-photo" aria-label="层位实拍照片">
    <div class="level-photo__head">
      <div class="level-photo__title-wrap">
        <h3 class="level-photo__title"><Icon name="camera" :size="15" />层位实拍</h3>
        <span class="level-photo__hint">整理好后拍一张本层正面照，点开层位即可对照书脊与书单</span>
      </div>
      <div class="level-photo__actions">
        <button
          type="button"
          class="btn btn--outline btn--sm"
          :disabled="uploading || removing || disabled"
          data-level-photo-upload
          @click="pickFile"
        >
          <span v-if="uploading" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="camera" :size="14" />
          {{ uploading ? '上传中…' : currentUrl ? '更换照片' : '上传照片' }}
        </button>
        <button
          v-if="currentUrl"
          type="button"
          class="btn btn--ghost btn--sm level-photo__remove"
          :class="{ 'is-confirm': confirmRemove }"
          :disabled="uploading || removing || disabled"
          data-level-photo-remove
          @click="removePhoto"
        >
          <span v-if="removing" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="trash" :size="14" />
          {{ removing ? '移除中…' : confirmRemove ? '再点一次确认移除' : '移除' }}
        </button>
        <button
          v-if="confirmRemove && !removing"
          type="button"
          class="btn btn--ghost btn--sm"
          @click="confirmRemove = false"
        >
          取消
        </button>
      </div>
    </div>

    <div v-if="currentUrl" class="level-photo__frame" data-level-photo-frame>
      <img :src="currentUrl" alt="层位实拍照片" class="level-photo__img" loading="lazy" data-level-photo-img />
    </div>
    <div v-else class="level-photo__empty" data-level-photo-empty>
      <Icon name="image" :size="22" />
      <span>还没有本层照片；整理完成后拍一张，方便找书与盘点。</span>
    </div>
    <div v-if="error" class="level-photo__error" role="alert" data-level-photo-error>
      <Icon name="alert" :size="14" />{{ error }}
    </div>
    <input
      ref="inputRef"
      type="file"
      accept="image/*"
      class="level-photo__input"
      aria-label="选择层位照片"
      data-level-photo-input
      @change="onFileChange"
    />
  </section>
</template>

<style scoped>
.level-photo {
  margin-bottom: 14px;
  padding: 11px;
  border: 1px solid var(--color-line, #e7ece8);
  border-radius: 14px;
  background: #fff;
}

.level-photo__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 7px;
  margin-bottom: 9px;
}

.level-photo__title-wrap {
  min-width: 0;
  flex: 1 1 180px;
}

.level-photo__title {
  display: flex;
  align-items: center;
  gap: 5px;
  margin: 0 0 2px;
  font-family: var(--font-display, inherit);
  font-size: 14px;
  color: var(--color-ink, #1f2a24);
}

.level-photo__hint {
  display: block;
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--color-muted, #6b756f);
}

.level-photo__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  flex-shrink: 0;
}

.level-photo__actions .btn {
  min-height: 32px;
  padding-left: 8px;
  padding-right: 8px;
  font-size: 12px;
}

.level-photo__remove.is-confirm {
  color: var(--color-danger, #b42318);
  font-weight: 650;
}

.level-photo__frame {
  overflow: hidden;
  border-radius: 11px;
  background: #f3f5f3;
  border: 1px solid var(--color-line, #e7ece8);
}

.level-photo__img {
  display: block;
  width: 100%;
  max-height: 260px;
  object-fit: cover;
  object-position: center;
}

.level-photo__empty {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 15px 12px;
  border: 1px dashed var(--color-line, #e7ece8);
  border-radius: 11px;
  background: var(--color-mist, #f2f6f3);
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-muted, #6b756f);
}

.level-photo__empty svg {
  flex-shrink: 0;
  color: var(--color-green, #12694d);
}

.level-photo__error {
  display: flex;
  align-items: center;
  gap: 5px;
  margin-top: 7px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--color-danger, #b42318);
}

.level-photo__input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  pointer-events: none;
}
</style>
