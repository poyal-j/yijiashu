<script setup lang="ts">
/**
 * 拆为分册（方案 B「分册独立书目」，2026-12-18）：
 * 把当前书目的一册实体册拆成独立分册书目（同 ISBN、同套装），实体册 id/状态/架位/层内顺序不变；
 * 源书目分册字段（source_volume_*）预填可改，传 null 表示清空；新分册不继承电子书/查询，不产生 AI 任务。
 */
import { computed, ref, watch } from 'vue'
import BaseSheet from './BaseSheet.vue'
import Icon from './Icon.vue'
import { ApiError, splitCopy } from '../api'
import { COPY_STATUS_LABEL } from '../constants'
import type { Copy, EditionDetail, SplitCopyPayload, SplitCopyResponse } from '../types'
import { formatMonth } from '../utils'

const props = withDefaults(
  defineProps<{
    open: boolean
    edition: EditionDetail | null
    copy: Copy | null
  }>(),
  {
    edition: null,
    copy: null,
  },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'done', payload: SplitCopyResponse): void
  (e: 'stale'): void
}>()

const sourceLabel = ref('')
const sourceIndex = ref('')
const sourceTotal = ref('')
const newLabel = ref('')
const newIndex = ref('')
const newTotal = ref('')
const busy = ref(false)
const error = ref('')

const title = computed(() => '拆为分册')
const subtitle = computed(() => {
  const ed = props.edition
  if (!ed) return ''
  const copies = ed.copy_count ?? ed.copies?.length ?? 0
  return `《${ed.title || '未命名书目'}》 · 共 ${copies} 册，拆出其中 1 册为独立分册书目`
})

const targetLabel = computed(() => {
  const copy = props.copy
  if (!copy) return '—'
  return copy.volume_label?.trim() ? `分册「${copy.volume_label.trim()}」` : '普通本（未设分册标签）'
})

const targetLocation = computed(() => {
  const copy = props.copy
  if (!copy) return ''
  const status = COPY_STATUS_LABEL[copy.status] ?? copy.status
  if (copy.status === 'on_shelf') {
    return `${copy.location_label || copy.shelf_level_code || '位置待确认'} · ${status}`
  }
  if (copy.status === 'sold') {
    const parts = [status]
    if (copy.last_location_code) parts.push(`原位置 ${copy.last_location_code}`)
    if (copy.sold_at) parts.push(`售出 ${formatMonth(copy.sold_at)}`)
    return parts.join(' · ')
  }
  return status
})

const canSubmit = computed(() => !busy.value && Boolean(props.copy) && Boolean(props.edition) && Boolean(newLabel.value.trim()))

const previewNewLabel = computed(() => {
  const label = newLabel.value.trim()
  if (!label) return ''
  const index = parseOptionalNumber(newIndex.value)
  const total = parseOptionalNumber(newTotal.value)
  const seq = index !== null && total !== null ? `（${index}/${total}）` : ''
  return `分册「${label}」${seq}`
})

function resetForm(): void {
  const ed = props.edition
  sourceLabel.value = ed?.volume_label ?? ''
  sourceIndex.value = ed?.volume_index !== null && ed?.volume_index !== undefined ? String(ed.volume_index) : ''
  sourceTotal.value = ed?.volume_total !== null && ed?.volume_total !== undefined ? String(ed.volume_total) : ''
  newLabel.value = ''
  newIndex.value = ''
  newTotal.value = ''
  error.value = ''
  busy.value = false
}

watch(
  () => [props.open, props.copy?.id] as const,
  ([open]) => {
    if (!open) return
    resetForm()
  },
  { immediate: true },
)

type NumField = 'sourceIndex' | 'sourceTotal' | 'newIndex' | 'newTotal'

function sanitizeNum(field: NumField, event: Event): void {
  const input = event.target as HTMLInputElement
  const cleaned = input.value.replace(/\D/g, '').slice(0, 2)
  input.value = cleaned
  if (field === 'sourceIndex') sourceIndex.value = cleaned
  else if (field === 'sourceTotal') sourceTotal.value = cleaned
  else if (field === 'newIndex') newIndex.value = cleaned
  else newTotal.value = cleaned
  error.value = ''
}

function parseOptionalNumber(raw: string): number | null {
  const text = raw.trim()
  if (!text) return null
  return Number(text)
}

function validateNumber(raw: string, label: string): string {
  const text = raw.trim()
  if (!text) return ''
  if (!/^\d{1,2}$/.test(text)) return `${label}须为 1–99 的整数`
  const value = Number(text)
  if (value < 1 || value > 99) return `${label}须为 1–99 的整数`
  return ''
}

function validate(): string {
  if (!props.edition || !props.copy) return '缺少当前书目或实体册信息，请关闭后重试'
  const label = newLabel.value.trim()
  if (!label) return '请填写新分册的分册标签（如 下册 / 第2册）'
  if (label.length > 64) return '分册标签不能超过 64 个字'
  if (sourceLabel.value.trim().length > 64) return '当前书目分册标签不能超过 64 个字'

  const numError =
    validateNumber(sourceIndex.value, '当前书目分册序号') ||
    validateNumber(sourceTotal.value, '当前书目分册总数') ||
    validateNumber(newIndex.value, '新分册序号') ||
    validateNumber(newTotal.value, '新分册总数')
  if (numError) return numError

  const srcIdx = parseOptionalNumber(sourceIndex.value)
  const srcTotal = parseOptionalNumber(sourceTotal.value)
  if (srcIdx !== null && srcTotal !== null && srcIdx > srcTotal) {
    return `当前书目分册序号（${srcIdx}）不能大于分册总数（${srcTotal}）`
  }
  const idx = parseOptionalNumber(newIndex.value)
  const total = parseOptionalNumber(newTotal.value)
  if (idx !== null && total !== null && idx > total) {
    return `新分册序号（${idx}）不能大于分册总数（${total}）`
  }
  return ''
}

function close(): void {
  if (busy.value) return
  emit('close')
}

async function submit(): Promise<void> {
  const copy = props.copy
  const edition = props.edition
  if (!copy || !edition || busy.value) return
  const validation = validate()
  if (validation) {
    error.value = validation
    return
  }
  error.value = ''
  busy.value = true
  const payload: SplitCopyPayload = {
    volume_label: newLabel.value.trim(),
    // 源书目字段：预填可改；清空即显式传 null（后端据此清空）；始终显式提交以便支持“清空”语义。
    source_volume_label: sourceLabel.value.trim() || null,
    source_volume_index: parseOptionalNumber(sourceIndex.value),
    source_volume_total: parseOptionalNumber(sourceTotal.value),
  }
  const idx = parseOptionalNumber(newIndex.value)
  const total = parseOptionalNumber(newTotal.value)
  if (idx !== null) payload.volume_index = idx
  if (total !== null) payload.volume_total = total
  try {
    const result = await splitCopy(copy.id, payload)
    emit('done', result)
  } catch (err) {
    error.value = err instanceof Error && err.message ? err.message : '拆分失败，请稍后重试'
    if (err instanceof ApiError && ['SPLIT_LAST_COPY', 'P0_FROZEN', 'ACTIVE_JOB'].includes(err.code)) {
      emit('stale')
    }
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <BaseSheet
    :open="open"
    :title="title"
    :subtitle="subtitle"
    size="md"
    :dismissible="!busy"
    @close="close"
  >
    <div class="split" data-split-volume>
      <!-- 目标册摘要 -->
      <div class="split-target">
        <span class="split-target__icon"><Icon name="layers" :size="18" /></span>
        <span class="split-target__text">
          <b>本次拆出：{{ targetLabel }}</b>
          <span class="split-target__meta">{{ targetLocation }}</span>
        </span>
      </div>

      <div class="notice notice--green">
        <Icon name="info" :size="16" class="notice__icon" />
        <div class="notice__body">
          拆出后，新分册是<strong>独立书目</strong>（同 ISBN、同套装）：继承当前书目的资料、作者/标签与封面（复制为独立封面文件），
          <strong>不继承电子书文件与查询结果</strong>，也不会创建 AI 查询任务。当前实体册保留原状态、架位与层内顺序；源书目至少保留 1 册。
        </div>
      </div>

      <!-- 当前书目（留在本书） -->
      <section class="split-section" aria-label="当前书目分册信息">
        <div class="split-section__head">
          <h3 class="split-section__title">
            <span class="split-section__step">1</span>当前书目（留在本书）
          </h3>
          <span class="split-section__hint">可修改或清空；不填则不设为分册</span>
        </div>
        <div class="split-grid">
          <label class="form-field split-grid__full">
            <span class="form-label">分册标签 <span class="form-label__opt">选填 · ≤64 字</span></span>
            <input
              v-model="sourceLabel"
              class="form-input"
              type="text"
              maxlength="64"
              placeholder="如 上册 / 第1册（留空表示清空当前书目的分册标签）"
              aria-label="当前书目分册标签"
              :disabled="busy"
            />
          </label>
          <label class="form-field">
            <span class="form-label">序号 <span class="form-label__opt">选填 1–99</span></span>
            <input
              v-model="sourceIndex"
              class="form-input"
              type="text"
              inputmode="numeric"
              maxlength="2"
              placeholder="如 1"
              aria-label="当前书目分册序号"
              :disabled="busy"
              @input="sanitizeNum('sourceIndex', $event)"
            />
          </label>
          <label class="form-field">
            <span class="form-label">总数 <span class="form-label__opt">选填 1–99</span></span>
            <input
              v-model="sourceTotal"
              class="form-input"
              type="text"
              inputmode="numeric"
              maxlength="2"
              placeholder="如 2"
              aria-label="当前书目分册总数"
              :disabled="busy"
              @input="sanitizeNum('sourceTotal', $event)"
            />
          </label>
        </div>
        <p class="split-note">
          提示：分册总数用于套装缺册计算；清空源总数表示不设源分册总数（不会自动回填）；新分册总数优先按新分册填写的值，其次沿用源总数。
        </p>
      </section>

      <!-- 拆出的新分册 -->
      <section class="split-section" aria-label="新分册信息">
        <div class="split-section__head">
          <h3 class="split-section__title">
            <span class="split-section__step">2</span>拆出的新分册
          </h3>
          <span class="split-section__hint">标签必填；序号/总数选填</span>
        </div>
        <div class="split-grid">
          <label class="form-field split-grid__full">
            <span class="form-label">分册标签 <span class="form-label__opt">必填 · ≤64 字</span></span>
            <input
              v-model="newLabel"
              class="form-input"
              type="text"
              maxlength="64"
              placeholder="如 下册 / 中册 / 第2册"
              aria-label="新分册标签"
              :disabled="busy"
            />
          </label>
          <label class="form-field">
            <span class="form-label">序号 <span class="form-label__opt">选填 1–99</span></span>
            <input
              v-model="newIndex"
              class="form-input"
              type="text"
              inputmode="numeric"
              maxlength="2"
              placeholder="如 2"
              aria-label="新分册序号"
              :disabled="busy"
              @input="sanitizeNum('newIndex', $event)"
            />
          </label>
          <label class="form-field">
            <span class="form-label">总数 <span class="form-label__opt">选填 1–99</span></span>
            <input
              v-model="newTotal"
              class="form-input"
              type="text"
              inputmode="numeric"
              maxlength="2"
              placeholder="如 2"
              aria-label="新分册总数"
              :disabled="busy"
              @input="sanitizeNum('newTotal', $event)"
            />
          </label>
        </div>
        <p class="split-preview">
          <template v-if="previewNewLabel">
            将创建：<b>{{ previewNewLabel }}</b>，沿用书名「{{ edition?.title || '未命名书目' }}」；拆分后可在新分册详情继续修改题名、封面或上传电子书。
          </template>
          <template v-else>填写分册标签后，将创建同名的新分册书目（可稍后在新分册详情修改题名/封面/电子书）。</template>
        </p>
      </section>

      <p v-if="error" class="form-error" role="alert">
        <Icon name="alert" :size="14" class="form-error__icon" />
        <span>{{ error }}</span>
      </p>
      <p class="hint split-foot-hint">
        拆分后：源书目保留 {{ Math.max(0, (edition?.copy_count ?? 2) - 1) }} 册；当前实体册的架位/层内顺序/售出状态不变，不会自动迁移任何其他书目或电子书。
      </p>
    </div>

    <template #footer>
      <button type="button" class="btn btn--outline" :disabled="busy" @click="close">取消</button>
      <button
        type="button"
        class="btn btn--primary"
        :disabled="!canSubmit"
        data-split-submit
        @click="submit"
      >
        <span v-if="busy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
        <Icon v-else name="layers" :size="15" />
        {{ busy ? '拆分中…' : '确认拆为分册' }}
      </button>
    </template>
  </BaseSheet>
</template>

<style scoped>
.split {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.split-target {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid var(--color-line);
  border-radius: 12px;
  background: var(--color-mist);
}

.split-target__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: #fff;
  color: var(--color-green);
  flex-shrink: 0;
}

.split-target__text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.split-target__text b {
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
  line-height: 1.45;
}

.split-target__meta {
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.45;
}

.split-section {
  border: 1px solid var(--color-line);
  border-radius: 13px;
  background: #fff;
  padding: 11px 12px 12px;
}

.split-section__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}

.split-section__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  font-size: 13px;
  font-weight: 650;
  color: var(--color-ink);
  line-height: 1.4;
}

.split-section__step {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 19px;
  height: 19px;
  border-radius: 50%;
  background: var(--color-green-soft);
  color: var(--color-green);
  font-size: 10.5px;
  font-weight: 700;
  flex-shrink: 0;
}

.split-section__hint {
  font-size: 10.5px;
  color: var(--color-muted);
  line-height: 1.45;
}

.split-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
}

.split-grid__full {
  grid-column: 1 / -1;
}

.split-grid .form-field {
  gap: 3px;
}

.split-grid .form-input {
  height: 38px;
}

.split-grid .form-input:disabled {
  background: var(--color-mist);
}

.split-note {
  margin: 8px 0 0;
  font-size: 10.5px;
  line-height: 1.6;
  color: #8a948f;
}

.split-preview {
  margin: 9px 0 0;
  padding: 7px 9px;
  border-radius: 8px;
  background: #f7faf8;
  font-size: 11.5px;
  line-height: 1.6;
  color: #4e5c56;
}

.split-preview b {
  color: var(--color-green);
  font-weight: 650;
}

.split-foot-hint {
  display: block;
  margin: 0;
  font-size: 11px;
  line-height: 1.65;
  color: #8a948f;
}

@media (min-width: 768px) {
  .split {
    gap: 13px;
  }

  .split-section {
    padding: 13px 14px 14px;
  }

  .split-grid {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }

  .split-grid__full {
    grid-column: auto;
  }
}
</style>
