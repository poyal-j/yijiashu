<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import BaseSheet from './BaseSheet.vue'
import Icon from './Icon.vue'
import type { RearrangeCrop } from '../types'

/**
 * 层位照片裁剪：拖动框选目标层（归一化坐标 0–1 交给后端裁剪）。
 * - 上传前先裁剪，只把裁剪图交给识别模型；
 * - 原图由后端保留；支持重新裁剪已有照片；
 * - 触屏/鼠标统一用 Pointer Events。
 */
const props = withDefaults(
  defineProps<{
    open: boolean
    src: string
    title?: string
    subtitle?: string
    busy?: boolean
    error?: string
    initialCrop?: RearrangeCrop | null
  }>(),
  {
    title: '裁剪到目标层',
    subtitle: '只框住本次要识别的这一层书；尽量包含整层书脊，避免邻层。',
    busy: false,
    error: '',
    initialCrop: null,
  },
)

const emit = defineEmits<{
  (e: 'confirm', crop: RearrangeCrop): void
  (e: 'close'): void
}>()

const stageRef = ref<HTMLDivElement | null>(null)
const imgRef = ref<HTMLImageElement | null>(null)
const dragStart = ref<{ x: number; y: number } | null>(null)
const sel = reactive<RearrangeCrop>({ x1: 0, y1: 0, x2: 1, y2: 1 })
const imageReady = ref(false)
const imageError = ref('')

function clamp(v: number): number {
  return Math.max(0, Math.min(1, v))
}

function setFull(): void {
  sel.x1 = 0
  sel.y1 = 0
  sel.x2 = 1
  sel.y2 = 1
}

watch(
  () => [props.open, props.src] as const,
  ([open]) => {
    if (!open) return
    imageReady.value = false
    imageError.value = ''
    const c = props.initialCrop
    if (c && c.x2 - c.x1 >= 0.05 && c.y2 - c.y1 >= 0.05) {
      sel.x1 = clamp(c.x1)
      sel.y1 = clamp(c.y1)
      sel.x2 = clamp(c.x2)
      sel.y2 = clamp(c.y2)
    } else {
      setFull()
    }
  },
  { immediate: true },
)

const boxStyle = computed(() => ({
  left: `${sel.x1 * 100}%`,
  top: `${sel.y1 * 100}%`,
  width: `${(sel.x2 - sel.x1) * 100}%`,
  height: `${(sel.y2 - sel.y1) * 100}%`,
}))

function localPoint(event: PointerEvent): { x: number; y: number } | null {
  const img = imgRef.value
  if (!img) return null
  const rect = img.getBoundingClientRect()
  if (!rect.width || !rect.height) return null
  return {
    x: clamp((event.clientX - rect.left) / rect.width),
    y: clamp((event.clientY - rect.top) / rect.height),
  }
}

function onPointerDown(event: PointerEvent): void {
  if (props.busy || !imageReady.value) return
  const p = localPoint(event)
  if (!p) return
  event.preventDefault()
  dragStart.value = p
  sel.x1 = p.x
  sel.y1 = p.y
  sel.x2 = p.x
  sel.y2 = p.y
  stageRef.value?.setPointerCapture?.(event.pointerId)
}

function onPointerMove(event: PointerEvent): void {
  if (!dragStart.value) return
  const p = localPoint(event)
  if (!p) return
  event.preventDefault()
  sel.x1 = Math.min(dragStart.value.x, p.x)
  sel.x2 = Math.max(dragStart.value.x, p.x)
  sel.y1 = Math.min(dragStart.value.y, p.y)
  sel.y2 = Math.max(dragStart.value.y, p.y)
}

function onPointerUp(event: PointerEvent): void {
  if (!dragStart.value) return
  dragStart.value = null
  stageRef.value?.releasePointerCapture?.(event.pointerId)
  if (sel.x2 - sel.x1 < 0.06 || sel.y2 - sel.y1 < 0.06) {
    setFull()
  }
}

const cropLabel = computed(() => {
  if (sel.x2 - sel.x1 >= 0.99 && sel.y2 - sel.y1 >= 0.99) return '全图（未裁剪）'
  return `保留区域：左 ${Math.round(sel.x1 * 100)}% · 上 ${Math.round(sel.y1 * 100)}% · 宽 ${Math.round((sel.x2 - sel.x1) * 100)}% · 高 ${Math.round((sel.y2 - sel.y1) * 100)}%`
})

function confirm(): void {
  if (props.busy || !imageReady.value) return
  if (sel.x2 - sel.x1 < 0.05 || sel.y2 - sel.y1 < 0.05) {
    setFull()
  }
  emit('confirm', { x1: sel.x1, y1: sel.y1, x2: sel.x2, y2: sel.y2 })
}

function close(): void {
  if (props.busy) return
  emit('close')
}
</script>

<template>
  <BaseSheet :open="open" :title="title" :subtitle="subtitle" size="lg" :dismissible="!busy" @close="close">
    <div class="crop-wrap">
      <div v-if="imageError" class="notice notice--danger" role="alert">
        <Icon name="alert" :size="16" class="notice__icon" />
        <div class="notice__body">图片加载失败，请返回重新选择照片。</div>
      </div>
      <div
        v-show="!imageError"
        ref="stageRef"
        class="crop-stage"
        :class="{ 'is-busy': busy, 'is-dragging': Boolean(dragStart) }"
        data-crop-stage
        @pointerdown="onPointerDown"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointercancel="onPointerUp"
      >
        <img
          ref="imgRef"
          :src="src"
          alt="待裁剪的层位照片"
          draggable="false"
          @load="imageReady = true"
          @error="imageError = 'load'"
        />
        <div v-if="imageReady" class="crop-overlay">
          <div class="crop-box" :style="boxStyle">
            <span class="crop-handle crop-handle--tl" />
            <span class="crop-handle crop-handle--tr" />
            <span class="crop-handle crop-handle--bl" />
            <span class="crop-handle crop-handle--br" />
          </div>
        </div>
      </div>
      <p class="crop-hint">
        {{ cropLabel }}<template v-if="!imageReady && !imageError"> · 图片加载中…</template>
      </p>
      <p class="crop-tip">在照片上按住拖动，框出目标层这一排书；框错了可以重新拖。全图也可直接确认（不裁剪）。</p>
      <div v-if="error" class="form-error" role="alert" style="margin-top: 10px">
        <Icon name="alert" :size="15" class="form-error__icon" />
        <span>{{ error }}</span>
      </div>
    </div>
    <template #footer>
      <button type="button" class="btn btn--ghost" :disabled="busy" @click="setFull">
        <Icon name="image" :size="14" />全图
      </button>
      <button type="button" class="btn btn--outline" :disabled="busy" @click="close">取消</button>
      <button
        type="button"
        class="btn btn--primary"
        data-crop-confirm
        :disabled="busy || !imageReady || Boolean(imageError)"
        @click="confirm"
      >
        <span v-if="busy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
        {{ busy ? '处理中…' : '确认裁剪' }}
      </button>
    </template>
  </BaseSheet>
</template>

<style scoped>
.crop-wrap {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}
.crop-stage {
  position: relative;
  display: inline-block;
  max-width: 100%;
  line-height: 0;
  border-radius: 12px;
  overflow: hidden;
  background: #1f2420;
  touch-action: none;
  user-select: none;
  cursor: crosshair;
}
.crop-stage.is-busy {
  cursor: progress;
}
.crop-stage img {
  display: block;
  max-width: 100%;
  max-height: 56vh;
  width: auto;
  height: auto;
  pointer-events: none;
}
.crop-overlay {
  position: absolute;
  inset: 0;
  background: rgba(15, 20, 16, 0.45);
}
.crop-box {
  position: absolute;
  border: 2px solid #fff;
  box-shadow: 0 0 0 9999px rgba(15, 20, 16, 0.5);
  background: transparent;
  pointer-events: none;
}
.crop-handle {
  position: absolute;
  width: 12px;
  height: 12px;
  border-radius: 3px;
  background: #fff;
  border: 1px solid rgba(0, 0, 0, 0.35);
}
.crop-handle--tl {
  left: -6px;
  top: -6px;
}
.crop-handle--tr {
  right: -6px;
  top: -6px;
}
.crop-handle--bl {
  left: -6px;
  bottom: -6px;
}
.crop-handle--br {
  right: -6px;
  bottom: -6px;
}
.crop-hint {
  margin: 2px 0 0;
  font-size: 12.5px;
  color: var(--color-ink);
  font-weight: 600;
  text-align: center;
}
.crop-tip {
  margin: 0;
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.6;
  text-align: center;
}
</style>
