<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { useBarcodeScanner } from '../composables/useBarcodeScanner'

/**
 * 扫码取景组件：
 * - 真实后置摄像头 + 中央取景框 + 绿色扫描线；
 * - 摄像头不可用（HTTPS / 权限拒绝 / 无摄像头 / 浏览器不支持）时，
 *   就地展示错误说明与手动 ISBN 输入框，仍可继续业务；
 * - 识别逻辑在 useBarcodeScanner 中，本组件只负责取景与回退 UI。
 */
const props = withDefaults(
  defineProps<{
    canEmit: boolean
    pausedHint?: string
    manualLabel?: string
    manualPlaceholder?: string
    manualHint?: string
    manualBusy?: boolean
    manualError?: string
  }>(),
  {
    pausedHint: '',
    manualLabel: '提交',
    manualPlaceholder: '输入书背 ISBN，如 9787117363310',
    manualHint: '条码无法识别时，可直接输入书背上的 ISBN；识别与视频流都在本机处理。',
    manualBusy: false,
    manualError: '',
  },
)

const emit = defineEmits<{
  (e: 'detect', code: string): void
  (e: 'manual', raw: string): void
}>()

const videoRef = ref<HTMLVideoElement | null>(null)
const manualInput = ref('')
const manualFocused = ref(false)
const wasBusy = ref(false)

const { status, error, engine, fallbackReason, start, retry } = useBarcodeScanner({
  videoRef,
  canEmit: () => props.canEmit,
  onDetect: (code) => emit('detect', code),
})

onMounted(() => {
  void start()
})

const isScanning = computed(() => status.value === 'scanning')
const showFallback = computed(() => status.value === 'error' && Boolean(error.value))

/** 相机角标展示当前识别引擎，便于真机排查（BarcodeDetector / ZXing / ZXing 回退）。 */
const engineLabel = computed(() => {
  if (engine.value === 'zxing') return fallbackReason.value ? 'ZXing 回退' : 'ZXing'
  if (engine.value === 'barcode-detector') return 'BarcodeDetector'
  return ''
})

const engineText = computed(() => {
  if (engine.value === 'zxing') {
    return fallbackReason.value
      ? `ZXing 本地识别（BarcodeDetector ${fallbackReason.value === 'errors' ? '连续报错' : '超时'}，已自动回退）`
      : 'ZXing 本地识别'
  }
  if (engine.value === 'barcode-detector') return 'BarcodeDetector 本地识别'
  return '本地识别'
})

watch(
  () => props.manualBusy,
  (busy) => {
    if (wasBusy.value && !busy && !props.manualError) manualInput.value = ''
    wasBusy.value = busy
  },
)

watch(
  () => props.manualError,
  (message) => {
    if (message) wasBusy.value = false
  },
)

function submitManual(): void {
  const raw = manualInput.value.trim()
  if (!raw || props.manualBusy) return
  emit('manual', raw)
}

function handleRetry(): void {
  void retry()
}
</script>

<template>
  <div class="scanner">
    <!-- 摄像头正常 / 启动中 -->
    <div
      v-if="!showFallback"
      class="camera-box"
      :class="{ 'is-starting': !isScanning }"
      :data-engine="engine"
      :data-fallback="fallbackReason ?? undefined"
    >
      <video
        ref="videoRef"
        class="camera-video"
        playsinline
        muted
        autoplay
        aria-hidden="true"
      />

      <template v-if="isScanning">
        <div class="cam-badge" :title="engineText">
          <span class="cam-badge__dot" aria-hidden="true" />
          <span>EAN-13 · 本地识别<template v-if="engineLabel">（{{ engineLabel }}）</template></span>
        </div>

        <div class="cam-target" :class="{ 'is-paused': Boolean(pausedHint) }" aria-hidden="true">
          <span class="cam-corner cam-corner--tl" />
          <span class="cam-corner cam-corner--tr" />
          <span class="cam-corner cam-corner--bl" />
          <span class="cam-corner cam-corner--br" />
          <span v-if="!pausedHint" class="cam-line" />
        </div>

        <div v-if="pausedHint" class="cam-paused" role="status">
          <Icon name="info" :size="14" />
          <span>{{ pausedHint }}</span>
        </div>

        <div class="cam-caption">
          <span>将书背条形码对准框内</span>
          <small>本地识别 · 不上传视频流</small>
        </div>
      </template>

      <div v-else class="cam-starting" role="status" aria-live="polite">
        <span class="spinner spinner--light" aria-hidden="true" />
        <p>正在启动摄像头…</p>
        <span>首次使用需在浏览器中允许摄像头权限</span>
      </div>
    </div>

    <!-- 摄像头不可用：保留错误说明 + 自动显示手动输入 -->
    <div v-else class="cam-fallback" role="group" aria-label="摄像头不可用，可手动输入 ISBN">
      <div class="cam-fallback__head">
        <span class="cam-fallback__icon"><Icon name="camera" :size="21" /></span>
        <div class="cam-fallback__text">
          <p class="cam-fallback__title">{{ error?.title }}</p>
          <p class="cam-fallback__msg">{{ error?.message }}</p>
        </div>
      </div>

      <form class="cam-fallback__form" novalidate @submit.prevent="submitManual">
        <label class="sr-only" for="fallback-isbn-input">手动输入 ISBN</label>
        <div class="cam-fallback__input-wrap" :class="{ 'is-focus': manualFocused }">
          <Icon name="key" :size="17" class="cam-fallback__input-icon" />
          <input
            id="fallback-isbn-input"
            v-model="manualInput"
            class="cam-fallback__input mono"
            type="text"
            inputmode="text"
            autocapitalize="characters"
            autocomplete="off"
            spellcheck="false"
            :placeholder="manualPlaceholder"
            :disabled="manualBusy"
            @focus="manualFocused = true"
            @blur="manualFocused = false"
          />
        </div>
        <button
          type="submit"
          class="btn btn--primary btn--sm cam-fallback__submit"
          :disabled="manualBusy || !manualInput.trim()"
        >
          <span v-if="manualBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ manualBusy ? '处理中…' : manualLabel }}
        </button>
      </form>

      <div v-if="manualError" class="form-error cam-fallback__error" role="alert">
        <Icon name="alert" :size="14" class="form-error__icon" />
        <span>{{ manualError }}</span>
      </div>
      <p v-else class="cam-fallback__hint">{{ manualHint }}</p>

      <div class="cam-fallback__actions">
        <button
          v-if="error?.retryable"
          type="button"
          class="btn btn--outline btn--sm"
          :disabled="manualBusy"
          @click="handleRetry"
        >
          <Icon name="refresh" :size="14" />重试摄像头
        </button>
        <span class="cam-fallback__privacy">
          <Icon name="shield" :size="12" />视频流不会上传服务器
        </span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.scanner {
  width: 100%;
}

.camera-box {
  position: relative;
  height: 236px;
  border-radius: 17px;
  overflow: hidden;
  background: #1c2420;
  isolation: isolate;
}

.camera-video {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  background: #1c2420;
}

.cam-starting {
  position: absolute;
  inset: 0;
  z-index: 5;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  text-align: center;
  color: #fff;
  background: #1c2420;
  padding: 20px;
}

.cam-starting p {
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.2px;
}

.cam-starting > span:last-child {
  font-size: 11px;
  color: rgba(255, 255, 255, 0.6);
  line-height: 1.5;
}

.cam-badge {
  position: absolute;
  top: 10px;
  left: 10px;
  z-index: 4;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 8px;
  border-radius: 8px;
  background: rgba(8, 26, 19, 0.52);
  color: #e9f5ef;
  font-size: 10px;
  letter-spacing: 0.3px;
  -webkit-backdrop-filter: blur(6px);
  backdrop-filter: blur(6px);
}

.cam-badge__dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--color-scan);
  animation: pulse-dot 1.8s ease-in-out infinite;
}

.cam-target {
  position: absolute;
  left: 11%;
  right: 11%;
  top: 23%;
  bottom: 33%;
  z-index: 2;
  border-radius: 10px;
  box-shadow: 0 0 0 180px rgba(3, 17, 15, 0.44);
}

.cam-target.is-paused {
  box-shadow: 0 0 0 180px rgba(3, 17, 15, 0.58);
}

.cam-corner {
  position: absolute;
  width: 19px;
  height: 19px;
  border: 3px solid #8affc7;
  filter: drop-shadow(0 0 4px rgba(24, 223, 135, 0.35));
}

.cam-corner--tl {
  top: 0;
  left: 0;
  border-right: 0;
  border-bottom: 0;
  border-top-left-radius: 8px;
}

.cam-corner--tr {
  top: 0;
  right: 0;
  border-left: 0;
  border-bottom: 0;
  border-top-right-radius: 8px;
}

.cam-corner--bl {
  bottom: 0;
  left: 0;
  border-right: 0;
  border-top: 0;
  border-bottom-left-radius: 8px;
}

.cam-corner--br {
  bottom: 0;
  right: 0;
  border-left: 0;
  border-top: 0;
  border-bottom-right-radius: 8px;
}

.cam-line {
  position: absolute;
  left: 4%;
  right: 4%;
  top: 12%;
  height: 2px;
  border-radius: 2px;
  background: var(--color-scan);
  box-shadow: 0 0 8px #18df87, 0 0 2px #55efae;
  animation: scan-line 2.6s ease-in-out infinite alternate;
}

.cam-paused {
  position: absolute;
  left: 50%;
  top: 50%;
  z-index: 5;
  transform: translate(-50%, -50%);
  display: inline-flex;
  align-items: center;
  gap: 5px;
  max-width: 84%;
  padding: 7px 11px;
  border-radius: 9px;
  background: rgba(8, 26, 19, 0.76);
  color: #fff;
  font-size: 12px;
  line-height: 1.4;
  text-align: center;
  white-space: nowrap;
  -webkit-backdrop-filter: blur(6px);
  backdrop-filter: blur(6px);
}

.cam-caption {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 11px;
  z-index: 4;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
  color: #fff;
  font-size: 12px;
  letter-spacing: 0.4px;
  text-shadow: 0 1px 4px rgba(0, 0, 0, 0.5);
  pointer-events: none;
}

.cam-caption small {
  font-size: 10px;
  letter-spacing: 0.3px;
  color: rgba(255, 255, 255, 0.72);
}

/* 回退：错误说明 + 手动输入 */
.cam-fallback {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 15px;
  border-radius: 17px;
  background: var(--color-mist);
  border: 1px solid var(--color-line);
}

.cam-fallback__head {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}

.cam-fallback__icon {
  width: 38px;
  height: 38px;
  border-radius: 11px;
  background: #fff;
  color: #5c6762;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.cam-fallback__text {
  min-width: 0;
  flex: 1;
}

.cam-fallback__title {
  font-size: 14px;
  font-weight: 650;
  line-height: 1.45;
  color: var(--color-ink);
}

.cam-fallback__msg {
  margin-top: 3px;
  font-size: 12px;
  line-height: 1.65;
  color: var(--color-muted);
}

.cam-fallback__form {
  display: flex;
  align-items: center;
  gap: 8px;
}

.cam-fallback__input-wrap {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 7px;
  height: 42px;
  padding: 0 10px;
  border-radius: 10px;
  background: #fff;
  border: 1px solid var(--color-outline);
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.cam-fallback__input-wrap.is-focus {
  border-color: var(--color-green);
  box-shadow: 0 0 0 3px rgba(9, 115, 79, 0.1);
}

.cam-fallback__input-icon {
  color: #8a938e;
  flex-shrink: 0;
}

.cam-fallback__input-wrap.is-focus .cam-fallback__input-icon {
  color: var(--color-green);
}

.cam-fallback__input {
  flex: 1;
  min-width: 0;
  height: 100%;
  font-size: 13px;
  color: var(--color-ink);
}

.cam-fallback__input::placeholder {
  color: #a0a8a4;
  font-size: 12px;
  font-family: var(--font-sans);
}

.cam-fallback__submit {
  flex-shrink: 0;
  height: 42px;
}

.cam-fallback__error {
  font-size: 12px;
}

.cam-fallback__hint {
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-muted);
}

.cam-fallback__actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
}

.cam-fallback__privacy {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 10.5px;
  color: #8a938e;
  margin-left: auto;
}

@media (min-width: 640px) {
  .camera-box {
    height: 270px;
  }
}

@media (min-width: 1024px) {
  .camera-box {
    height: 302px;
  }

  .cam-fallback {
    min-height: 302px;
    justify-content: center;
  }
}

@media (max-width: 380px) {
  .cam-fallback__form {
    flex-wrap: wrap;
  }

  .cam-fallback__submit {
    width: 100%;
  }
}
</style>
