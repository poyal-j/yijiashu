<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import Icon from './Icon.vue'

/**
 * 统一底部抽屉 / 桌面居中弹层：
 * - 手机端从底部弹出（顶部圆角 24px）；
 * - ≥768px 居中显示，最大高度 88vh；
 * - 支持遮罩点击、Esc 关闭、焦点圈定与页面滚动锁定。
 */
const props = withDefaults(
  defineProps<{
    open: boolean
    title: string
    subtitle?: string
    size?: 'sm' | 'md' | 'lg' | 'xl'
    closeOnOverlay?: boolean
    dismissible?: boolean
    hideClose?: boolean
  }>(),
  {
    subtitle: '',
    size: 'md',
    closeOnOverlay: true,
    dismissible: true,
    hideClose: false,
  },
)

const emit = defineEmits<{
  (e: 'close'): void
}>()

const panelRef = ref<HTMLElement | null>(null)
let previousFocus: HTMLElement | null = null

let scrollLockCount = 0
let previousOverflow = ''

function lockBodyScroll(): void {
  if (scrollLockCount === 0) {
    previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
  }
  scrollLockCount += 1
}

function unlockBodyScroll(): void {
  scrollLockCount = Math.max(0, scrollLockCount - 1)
  if (scrollLockCount === 0) {
    document.body.style.overflow = previousOverflow
  }
}

function requestClose(): void {
  if (props.dismissible) emit('close')
}

function onOverlayClick(event: MouseEvent): void {
  if (event.target === event.currentTarget && props.closeOnOverlay) requestClose()
}

function focusableElements(): HTMLElement[] {
  if (!panelRef.value) return []
  const selector = [
    'a[href]',
    'button:not([disabled])',
    'input:not([disabled]):not([type="hidden"])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])',
  ].join(',')
  return Array.from(panelRef.value.querySelectorAll<HTMLElement>(selector)).filter(
    (el) => el.offsetParent !== null || el === document.activeElement,
  )
}

function onKeydown(event: KeyboardEvent): void {
  if (!props.open) return
  if (event.key === 'Escape') {
    event.preventDefault()
    requestClose()
    return
  }
  if (event.key !== 'Tab') return
  const items = focusableElements()
  if (!items.length) {
    event.preventDefault()
    panelRef.value?.focus()
    return
  }
  const first = items[0]
  const last = items[items.length - 1]
  const active = document.activeElement as HTMLElement | null
  if (event.shiftKey) {
    if (active === first || !panelRef.value?.contains(active)) {
      event.preventDefault()
      last.focus()
    }
  } else if (active === last || !panelRef.value?.contains(active)) {
    event.preventDefault()
    first.focus()
  }
}

watch(
  () => props.open,
  async (open) => {
    if (open) {
      previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
      lockBodyScroll()
      document.addEventListener('keydown', onKeydown, true)
      await nextTick()
      // 每次打开从内容顶部开始（避免复用/浏览器恢复滚动位置时停在底部，看不到前面的条目）
      const body = panelRef.value?.querySelector<HTMLElement>('.sheet-body')
      if (body) body.scrollTop = 0
      panelRef.value?.focus({ preventScroll: true })
    } else {
      document.removeEventListener('keydown', onKeydown, true)
      unlockBodyScroll()
      previousFocus?.focus?.({ preventScroll: true })
      previousFocus = null
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown, true)
  if (props.open) unlockBodyScroll()
})
</script>

<template>
  <Teleport to="body">
    <Transition name="sheet">
      <div
        v-if="open"
        class="sheet-overlay"
        :class="`sheet-overlay--${size}`"
        @click="onOverlayClick"
      >
        <section
          ref="panelRef"
          class="sheet-panel"
          role="dialog"
          aria-modal="true"
          :aria-label="title"
          tabindex="-1"
        >
          <header class="sheet-head">
            <div class="sheet-head__text">
              <h2 class="sheet-title">{{ title }}</h2>
              <p v-if="subtitle" class="sheet-subtitle">{{ subtitle }}</p>
            </div>
            <slot name="head-extra" />
            <button
              v-if="!hideClose"
              type="button"
              class="icon-btn sheet-close"
              aria-label="关闭"
              @click="requestClose"
            >
              <Icon name="close" :size="20" />
            </button>
          </header>
          <div class="sheet-body">
            <slot />
          </div>
          <footer v-if="$slots.footer" class="sheet-footer">
            <slot name="footer" />
          </footer>
        </section>
      </div>
    </Transition>
  </Teleport>
</template>
