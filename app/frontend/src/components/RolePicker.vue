<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { AUTHOR_ROLE_OPTIONS } from '../constants'

/**
 * 作者角色选择（自定义下拉）：
 * - 点击/聚焦输入框弹出预设角色列表（主编、著、编、译…）；点选项即写入输入框并收起；
 * - 仍可直接输入自定义角色（如“副主编”），输入时按包含关系过滤；
 * - 支持键盘 ↑/↓/Enter、点击外部关闭、滚动/失焦关闭；移动端点击选项可靠填充。
 *
 * 为什么不用原生 <datalist>：安卓 Chrome/部分系统浏览器在点击 datalist 选项后只收起列表、
 * 不触发 input 事件（或触发 change），v-model 不更新，表现为“选了但仍为空白”。
 * 这里改为完全自绘的选项按钮，不依赖原生 datalist 事件，手机/桌面行为一致。
 */
defineOptions({ inheritAttrs: false })

const props = withDefaults(
  defineProps<{
    modelValue: string
    options?: string[]
    disabled?: boolean
    /** 外层容器 class（用于父级布局，如占 34% 宽度） */
    wrapperClass?: string
  }>(),
  { options: undefined, disabled: false, wrapperClass: '' },
)

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
}>()

const listId = `role-options-${Math.random().toString(36).slice(2, 10)}`
const rootRef = ref<HTMLElement | null>(null)
const inputRef = ref<HTMLInputElement | null>(null)
const listRef = ref<HTMLElement | null>(null)

const open = ref(false)
const dirty = ref(false)
const activeIndex = ref(-1)
const dropdownStyle = ref<Record<string, string>>({})
let blurTimer: number | undefined

const allOptions = computed<string[]>(() =>
  props.options && props.options.length ? props.options : AUTHOR_ROLE_OPTIONS,
)
const currentValue = computed(() => (props.modelValue ?? '').trim())
const filtered = computed<string[]>(() => {
  if (!dirty.value || !currentValue.value) return allOptions.value
  const q = currentValue.value.toLowerCase()
  return allOptions.value.filter((option) => option.toLowerCase().includes(q))
})

function clearBlurTimer(): void {
  if (blurTimer !== undefined) {
    window.clearTimeout(blurTimer)
    blurTimer = undefined
  }
}

function positionDropdown(): void {
  const el = inputRef.value
  if (!el) return
  const rect = el.getBoundingClientRect()
  // 输入框滚出视口时收起，避免选项悬浮在无关位置
  if (rect.bottom < 8 || rect.top > window.innerHeight - 8) {
    closeList()
    return
  }
  const gap = 4
  const margin = 8
  const desiredMax = 268
  const below = window.innerHeight - rect.bottom - gap - margin
  const above = rect.top - gap - margin
  const openUp = below < 150 && above > below
  const avail = Math.max(120, Math.min(desiredMax, openUp ? above : below))
  const width = Math.max(160, rect.width)
  const left = Math.max(margin, Math.min(rect.left, window.innerWidth - width - margin))
  const top = openUp ? Math.max(margin, rect.top - gap - avail) : rect.bottom + gap
  dropdownStyle.value = {
    left: `${Math.round(left)}px`,
    top: `${Math.round(top)}px`,
    width: `${Math.round(width)}px`,
    maxHeight: `${Math.round(avail)}px`,
  }
}

function openList(): void {
  if (props.disabled) return
  clearBlurTimer()
  dirty.value = false
  open.value = true
  const idx = allOptions.value.findIndex((option) => option === currentValue.value)
  activeIndex.value = idx >= 0 ? idx : 0
  void nextTick(positionDropdown)
}

function onFocus(): void {
  if (props.disabled) return
  if (!open.value) openList()
}

function onClick(): void {
  if (props.disabled) return
  if (!open.value) openList()
}

function onInput(event: Event): void {
  const value = (event.target as HTMLInputElement).value
  emit('update:modelValue', value)
  dirty.value = true
  open.value = true
  activeIndex.value = 0
  void nextTick(positionDropdown)
}

function closeList(): void {
  open.value = false
  activeIndex.value = -1
  dirty.value = false
}

function onBlur(): void {
  clearBlurTimer()
  blurTimer = window.setTimeout(() => {
    closeList()
  }, 180)
}

function choose(option: string): void {
  clearBlurTimer()
  emit('update:modelValue', option)
  closeList()
  // 不做 refocus：移动端点击选项后输入框已失焦，主动聚焦会重新弹键盘并再次打开列表。
}

function onKeydown(event: KeyboardEvent): void {
  if (props.disabled) return
  const list = filtered.value
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    if (!open.value) {
      openList()
      return
    }
    if (list.length) {
      activeIndex.value = activeIndex.value < 0 ? 0 : (activeIndex.value + 1) % list.length
      scrollActiveIntoView()
    }
    return
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault()
    if (!open.value) {
      openList()
      return
    }
    if (list.length) {
      activeIndex.value = activeIndex.value <= 0 ? list.length - 1 : activeIndex.value - 1
      scrollActiveIntoView()
    }
    return
  }
  if (event.key === 'Enter') {
    if (open.value) {
      event.preventDefault()
      if (activeIndex.value >= 0 && list[activeIndex.value]) {
        choose(list[activeIndex.value])
      } else {
        closeList()
      }
    }
    return
  }
  if (event.key === 'Tab') {
    closeList()
  }
}

function scrollActiveIntoView(): void {
  void nextTick(() => {
    const el = listRef.value?.querySelector<HTMLElement>('.role-picker__option.is-active')
    el?.scrollIntoView({ block: 'nearest' })
  })
}

function onDocPointerDown(event: Event): void {
  if (!open.value) return
  const target = event.target as Node | null
  if (!target) return
  if (rootRef.value?.contains(target) || listRef.value?.contains(target)) return
  closeList()
}

let repositionRaf = 0
function repositionSoon(): void {
  if (repositionRaf) return
  repositionRaf = window.requestAnimationFrame(() => {
    repositionRaf = 0
    if (open.value) positionDropdown()
  })
}

function onExternalScroll(event: Event): void {
  if (!open.value) return
  const target = event.target as Node | null
  // 选项列表内部滚动不处理；页面/抽屉滚动时跟随输入框重新定位（不关闭；
  // 手机键盘弹出/收起也会触发 resize/scroll，若直接关闭会导致列表一闪而过）。
  if (target && listRef.value?.contains(target)) return
  repositionSoon()
}

function onResize(): void {
  if (open.value) repositionSoon()
}

function onVisualViewportResize(): void {
  if (open.value) repositionSoon()
}

watch(
  () => props.disabled,
  (disabled) => {
    if (disabled) closeList()
  },
)

onMounted(() => {
  document.addEventListener('pointerdown', onDocPointerDown, true)
  window.addEventListener('scroll', onExternalScroll, true)
  window.addEventListener('resize', onResize)
  window.visualViewport?.addEventListener('resize', onVisualViewportResize)
})

onBeforeUnmount(() => {
  clearBlurTimer()
  if (repositionRaf) window.cancelAnimationFrame(repositionRaf)
  document.removeEventListener('pointerdown', onDocPointerDown, true)
  window.removeEventListener('scroll', onExternalScroll, true)
  window.removeEventListener('resize', onResize)
  window.visualViewport?.removeEventListener('resize', onVisualViewportResize)
})
</script>

<template>
  <div ref="rootRef" class="role-picker" :class="wrapperClass">
    <input
      ref="inputRef"
      v-bind="$attrs"
      class="form-input role-picker__input"
      type="text"
      role="combobox"
      autocomplete="off"
      autocapitalize="off"
      spellcheck="false"
      aria-autocomplete="list"
      :aria-expanded="open ? 'true' : 'false'"
      :aria-controls="listId"
      :aria-activedescendant="open && activeIndex >= 0 && filtered[activeIndex] ? `${listId}-opt-${activeIndex}` : undefined"
      :value="modelValue"
      :disabled="disabled"
      @focus="onFocus"
      @click="onClick"
      @input="onInput"
      @blur="onBlur"
      @keydown="onKeydown"
    />
    <Teleport to="body">
      <div
        v-if="open"
        :id="listId"
        ref="listRef"
        class="role-picker__menu"
        role="listbox"
        aria-label="角色选项（可点选，也可直接输入自定义角色）"
        :style="dropdownStyle"
        data-role-menu
      >
        <button
          v-for="(option, index) in filtered"
          :id="`${listId}-opt-${index}`"
          :key="option"
          type="button"
          role="option"
          class="role-picker__option"
          :class="{ 'is-active': index === activeIndex, 'is-current': option === currentValue }"
          :aria-selected="option === currentValue ? 'true' : 'false'"
          :data-role-option="option"
          @mousedown.prevent
          @click="choose(option)"
        >
          <span>{{ option }}</span>
          <Icon v-if="option === currentValue" name="check" :size="14" class="role-picker__check" />
        </button>
        <div v-if="!filtered.length" class="role-picker__empty">无匹配项，可直接输入自定义角色后离开</div>
        <button
          type="button"
          role="option"
          class="role-picker__option role-picker__option--clear"
          :aria-selected="!currentValue ? 'true' : 'false'"
          data-role-option=""
          @mousedown.prevent
          @click="choose('')"
        >
          <span>留空（不填角色）</span>
        </button>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.role-picker {
  position: relative;
  min-width: 0;
}

.role-picker__input {
  width: 100%;
  min-width: 0;
}

.role-picker__menu {
  position: fixed;
  z-index: 130;
  overflow-y: auto;
  overscroll-behavior: contain;
  -webkit-overflow-scrolling: touch;
  padding: 5px;
  background: #fff;
  border: 1px solid var(--color-outline, #d8dfda);
  border-radius: 12px;
  box-shadow: 0 12px 34px rgba(8, 26, 19, 0.2);
}

.role-picker__option {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  min-height: 42px;
  padding: 8px 10px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--color-ink, #1f2a24);
  font-size: 14px;
  line-height: 1.4;
  text-align: left;
  touch-action: manipulation;
}

.role-picker__option.is-active,
.role-picker__option:hover {
  background: var(--color-mist, #f2f6f3);
}

.role-picker__option.is-current {
  color: var(--color-green, #09734f);
  font-weight: 650;
}

.role-picker__check {
  flex-shrink: 0;
  color: var(--color-green, #09734f);
}

.role-picker__option--clear {
  margin-top: 4px;
  border-top: 1px solid var(--color-line, #e7ece8);
  border-radius: 0 0 8px 8px;
  color: var(--color-muted, #6b756f);
  font-size: 13px;
}

.role-picker__empty {
  padding: 10px 12px;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--color-muted, #6b756f);
}
</style>
