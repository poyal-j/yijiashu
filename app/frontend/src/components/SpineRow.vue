<script setup lang="ts">
import { computed } from 'vue'

/**
 * 书脊示意：数量随真实藏书变化（不使用固定装饰数量），
 * 颜色与高矮由层号稳定生成，低饱和、与整体视觉一致。
 */
const props = withDefaults(
  defineProps<{
    count: number
    seed?: string
    max?: number
  }>(),
  {
    seed: '',
    max: 20,
  },
)

const SPINE_COLORS = [
  '#274d48',
  '#d4c6ac',
  '#4f897b',
  '#dce3d8',
  '#879cac',
  '#333e42',
  '#d7ac70',
  '#934d3e',
  '#d2ddd7',
  '#275d75',
  '#6f8477',
  '#b8b09d',
  '#b36a57',
  '#ece0bf',
]
const DARK_SPINES = new Set([1, 3, 6, 8, 11, 13])

function seedNumber(text: string): number {
  let hash = 0
  for (let i = 0; i < text.length; i += 1) hash = (hash * 31 + text.charCodeAt(i)) % 2147483647
  return hash || 7
}

const spines = computed(() => {
  const count = Math.max(0, Math.min(Math.floor(props.count) || 0, props.max))
  // 少量藏书时保持单本书脊的自然宽度，余下留出空架；数量多时再均匀撑满层板。
  const compact = count <= 10
  let state = seedNumber(props.seed || 'yijiashu')
  const rand = (limit: number): number => {
    state = (state * 16807) % 2147483647
    return state % limit
  }
  return Array.from({ length: count }, (_, index) => {
    const paletteIndex = rand(SPINE_COLORS.length)
    const height = 27 + rand(19)
    if (compact) {
      return {
        key: index,
        color: SPINE_COLORS[paletteIndex],
        light: DARK_SPINES.has(paletteIndex),
        height,
        flex: '0 0 auto',
        width: 15 + rand(9),
      }
    }
    return {
      key: index,
      color: SPINE_COLORS[paletteIndex],
      light: DARK_SPINES.has(paletteIndex),
      height,
      flex: `${4 + rand(9)} 1 0`,
      width: undefined,
    }
  })
})
</script>

<template>
  <div class="spine-row" aria-hidden="true" :class="{ 'spine-row--empty': count === 0 }">
    <i
      v-for="spine in spines"
      :key="spine.key"
      class="spine"
      :style="{
        backgroundColor: spine.color,
        height: `${spine.height}px`,
        flex: spine.flex,
        width: spine.width ? `${spine.width}px` : undefined,
        color: spine.light ? '#474f4c' : '#eef2e7',
      }"
    />
  </div>
</template>

<style scoped>
.spine-row {
  height: 51px;
  display: flex;
  align-items: flex-end;
  gap: 1.5px;
  padding: 3px 2px 0;
  border-bottom: 3px solid #d7dcd7;
  box-shadow: 0 3px 4px -3px rgba(24, 33, 25, 0.27);
  overflow: hidden;
}

.spine-row--empty {
  border-bottom-color: #dfe4e2;
  box-shadow: none;
  background: repeating-linear-gradient(90deg, transparent 0 20px, rgba(223, 228, 226, 0.6) 20px 21px);
}

.spine {
  position: relative;
  display: block;
  min-width: 3px;
  border-radius: 1px 1px 0 0;
  box-shadow: inset 1px 0 rgba(32, 34, 43, 0.09), inset -1px 0 rgba(0, 0, 0, 0.06);
}

.spine::before {
  content: "";
  position: absolute;
  left: 25%;
  right: 20%;
  top: 12%;
  height: 42%;
  background: repeating-linear-gradient(to bottom, currentColor 0 1px, transparent 1px 2.4px);
  opacity: 0.7;
}

.spine::after {
  content: "";
  position: absolute;
  left: 20%;
  right: 20%;
  bottom: 10%;
  height: 3px;
  border-top: 1px solid currentColor;
  border-bottom: 1px solid currentColor;
  opacity: 0.75;
}
</style>
