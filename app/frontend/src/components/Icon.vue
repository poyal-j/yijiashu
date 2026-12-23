<script setup lang="ts">
import { computed } from 'vue'

/**
 * 内联 SVG 线性图标（24×24，1.8px 描边），图形语言来自最终视觉原型。
 * 所有路径为静态常量，不使用外部图标库或字体。
 */
const props = withDefaults(
  defineProps<{
    name: string
    size?: number | string
    strokeWidth?: number
    filled?: boolean
  }>(),
  {
    size: 20,
    strokeWidth: 1.8,
    filled: false,
  },
)

const ICONS: Record<string, string> = {
  search: '<circle cx="10.5" cy="10.5" r="7.5"/><path d="M16 16l5 5"/>',
  list: '<path d="M8 5h13M8 12h13M8 19h13"/><circle cx="3.4" cy="5" r="1" fill="currentColor" stroke="none"/><circle cx="3.4" cy="12" r="1" fill="currentColor" stroke="none"/><circle cx="3.4" cy="19" r="1" fill="currentColor" stroke="none"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  scan: '<path d="M3 8V5q0-2 2-2h3m8 0h3q2 0 2 2v3m0 8v3q0 2-2 2h-3m-8 0H5q-2 0-2-2v-3M3 12h18M8 7v2m4-2v2m4-2v2M8 15v2m4-2v2m4-2v2"/>',
  lib: '<path d="M3 4h4v16H3zM10.5 4v16M14.5 5l3.8-.9 3 14.6-3.8 1z"/>',
  case: '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 12h18M7 12V7m4 5V6m5 6-2-5M7 21v-5m5 5v-6m4 6v-5"/>',
  find: '<circle cx="12" cy="12" r="9"/><path d="M8 16l2-6 6-2-2 6z"/>',
  person: '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-9 16-9 16 0"/>',
  people: '<circle cx="9" cy="8" r="4"/><path d="M2 21c0-9 14-9 14 0M17 4.6q6 3 0 7m1 3q4 1 4 6"/>',
  close: '<path d="M6 6l12 12M6 18L18 6"/>',
  star: '<path d="m12 2 3 6.4 7 1-5 4.9 1.2 7L12 18l-6.2 3.3L7 14.3 2 9.4l7-1z"/>',
  back: '<path d="M15 5l-7 7 7 7"/>',
  go: '<path d="M9 6l6 6-6 6"/>',
  down: '<path d="M6 9l6 6 6-6"/>',
  up: '<path d="M6 15l6-6 6 6"/>',
  plus: '<path d="M5 12h14M12 5v14"/>',
  minus: '<path d="M5 12h14"/>',
  check: '<path d="M4 12l5 5L20 6"/>',
  swap: '<path d="M3 7h17l-4-4M21 17H4l4 4"/>',
  open: '<path d="M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14"/>',
  mark: '<path d="M6 3h12v18l-6-4-6 4z"/>',
  pen: '<path d="M4 16L17 3l4 4L8 20l-5 1zM14 6l4 4"/>',
  key: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M6.5 9h.1M10 9h.1M13.5 9h.1M17 9h.1M7.5 12.5h.1M11 12.5h.1M14.5 12.5h.1M18 12.5h.1M7.5 16h.1M11 16h.1M14.5 16h.1M18 16h.1"/>',
  file: '<path d="M5 3h9l5 5v13H5zM14 3v6h5M8 13h8m-8 4h6"/>',
  tags: '<path d="M3 3h9l9 9-9 9-9-9z"/><circle cx="8" cy="8" r="1" fill="currentColor" stroke="none"/>',
  clock: '<path d="M12 7v5l4 2"/><circle cx="12" cy="12" r="9"/>',
  tune: '<path d="M3 7h5m4 0h9M3 17h9m4 0h5"/><circle cx="10" cy="7" r="2"/><circle cx="14" cy="17" r="2"/>',
  cloud: '<path d="M6 18A5 5 0 1 1 7 8a6 6 0 0 1 11 2 4 4 0 0 1 0 8M12 21V11m-4 4 4-4 4 4"/>',
  bell: '<path d="M3 17h18l-2-4V9A7 7 0 0 0 5 9v4zM10 21h4"/>',
  more: '<circle cx="5" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.4" fill="currentColor" stroke="none"/><circle cx="19" cy="12" r="1.4" fill="currentColor" stroke="none"/>',
  trash: '<path d="M4 7h16M9 7V4h6v3M6.5 7l1 13h9l1-13M10 11v5.5M14 11v5.5"/>',
  refresh: '<path d="M20 11a8 8 0 1 0-2.2 6.4M20 4.5V11h-6.5"/>',
  download: '<path d="M12 4v11m-4-4 4 4 4-4M5 20h14"/>',
  upload: '<path d="M12 16V5m-4 4 4-4 4 4M5 20h14"/>',
  eye: '<path d="M2 12s3.6-6.5 10-6.5S22 12 22 12s-3.6 6.5-10 6.5S2 12 2 12z"/><circle cx="12" cy="12" r="2.8"/>',
  eyeOff: '<path d="M4 4l16 16M9.9 5.6A9.6 9.6 0 0 1 12 5.4c6.4 0 10 6.6 10 6.6a17.6 17.6 0 0 1-2.6 3.5M6.2 7.3A17 17 0 0 0 2 12s3.6 6.6 10 6.6c1.3 0 2.5-.3 3.6-.7M10 10a2.8 2.8 0 0 0 4 4"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5"/><circle cx="12" cy="7.6" r=".95" fill="currentColor" stroke="none"/>',
  alert: '<path d="M12 3 2.5 20h19L12 3zM12 9v5"/><circle cx="12" cy="17" r=".95" fill="currentColor" stroke="none"/>',
  lock: '<rect x="6" y="11" width="12" height="9" rx="2"/><path d="M8.5 11V8a3.5 3.5 0 0 1 7 0v3"/>',
  logout: '<path d="M10 4H5v16h5M14 8l4 4-4 4M18 12H9"/>',
  camera: '<path d="M4 7h3l1.5-2h7L17 7h3v12H4z"/><circle cx="12" cy="13" r="3.4"/>',
  image: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.6"/><path d="M21 16l-5-5-8 8"/>',
  shield: '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M8.5 12l2.5 2.5 4.5-5"/>',
  checkCircle: '<circle cx="12" cy="12" r="9"/><path d="M8 12.4l2.7 2.7L16 9.5"/>',
  xCircle: '<circle cx="12" cy="12" r="9"/><path d="M9 9l6 6M15 9l-6 6"/>',
  external: '<path d="M14 4h6v6M20 4l-9 9M18 14v5H5V6h5"/>',
  user: '<circle cx="12" cy="8" r="4"/><path d="M4 21c0-9 16-9 16 0"/>',
  sound: '<path d="M5 9v6h4l5 4V5L9 9H5zM17 9a4.5 4.5 0 0 1 0 6"/>',
  mapPin: '<path d="M12 21s7-5.5 7-11a7 7 0 1 0-14 0c0 5.5 7 11 7 11z"/><circle cx="12" cy="10" r="2.6"/>',
  edit: '<path d="M4 16L17 3l4 4L8 20l-5 1zM14 6l4 4"/>',
  spark: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/>',
  layers: '<path d="M12 3 2.5 8 12 13l9.5-5z"/><path d="M2.5 12.5 12 17.5l9.5-5M2.5 16.5 12 21.5l9.5-5"/>',
}

const markup = computed(() => ICONS[props.name] ?? '')
</script>

<template>
  <svg
    class="icon"
    :class="{ 'icon--filled': filled }"
    :width="size"
    :height="size"
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    :stroke-width="strokeWidth"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    focusable="false"
    v-html="markup"
  />
</template>
