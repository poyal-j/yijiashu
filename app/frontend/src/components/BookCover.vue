<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { CoverBook } from '../types'
import { coverTheme, formatAuthors } from '../utils'

/**
 * 封面组件：
 * - 有真实封面时加载 /api/covers/...；
 * - 为空或加载失败时，按书名 + ISBN 稳定生成浅色文字封面（统一构图，低饱和色）。
 */
const props = withDefaults(
  defineProps<{
    book: CoverBook
    small?: boolean
    eager?: boolean
  }>(),
  { small: false, eager: false },
)

const failed = ref(false)

watch(
  () => props.book.cover_url,
  () => {
    failed.value = false
  },
)

const showImage = computed(() => Boolean(props.book.cover_url) && !failed.value)
const theme = computed(() => coverTheme(props.book))
// 用户手动上传/拍摄的封面：不再套用“自动抓取图”的比例/亮度过滤（用户已确认要这张图）
const isManualCover = computed(() => /(?:[?&])manual=1(?:&|$)/.test(props.book.cover_url ?? ''))

/**
 * 真实封面加载成功后做一次比例校验：
 * 网站横幅、站点图标等非书封图片（例如 385×66 的页头图）视为无效，
 * 回退到按书名稳定生成的文字封面，避免在书位上出现被裁切的横幅。
 */
function onImageLoad(event: Event): void {
  const img = event.target as HTMLImageElement | null
  if (!img) return
  if (isManualCover.value) return
  const width = img.naturalWidth || 0
  const height = img.naturalHeight || 0
  if (!width || !height) return
  const ratio = width / height
  if (ratio > 1.4 || ratio < 0.35 || height < 100 || width < 60) {
    failed.value = true
    return
  }
  // 第二道防线：整张图几乎没有深色像素且整体很亮 → 很可能是站点图标/箭头占位图。
  // 真实书封（即使白底极简）通常也会有深色书名或图案；若无法分析则按有效封面处理。
  try {
    const size = 32
    const canvas = document.createElement('canvas')
    canvas.width = size
    canvas.height = size
    const context = canvas.getContext('2d', { willReadFrequently: true })
    if (!context) return
    context.drawImage(img, 0, 0, size, size)
    const { data } = context.getImageData(0, 0, size, size)
    let dark = 0
    let luminanceSum = 0
    const pixels = size * size
    for (let i = 0; i < data.length; i += 4) {
      const alpha = data[i + 3]
      if (alpha < 32) {
        luminanceSum += 255
        continue
      }
      const luminance = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2]
      luminanceSum += luminance
      if (luminance < 160) dark += 1
    }
    if (dark / pixels < 0.002 && luminanceSum / pixels > 225) {
      failed.value = true
    }
  } catch {
    /* 跨域/画布不可用时不做额外判断 */
  }
}
const title = computed(() => (props.book.title ?? '').trim() || '书名待补充')
const titleSizeClass = computed(() => {
  const length = title.value.length
  if (length > 20) return 'is-xlong'
  if (length > 11) return 'is-long'
  return ''
})
const category = computed(() => (props.book.category_l1 ?? '').trim() || '一架书')
const authorLine = computed(() => {
  const authors = props.book.authors ?? []
  if (!authors.length) return ''
  return formatAuthors(authors)
})
const edition = computed(() => (props.book.edition_statement ?? '').trim())
const imageAlt = computed(() => `${title.value} 封面`)
const rootLabel = computed(() => `${title.value}（文字封面）`)
</script>

<template>
  <div
    class="book-cover"
    :class="{ 'book-cover--small': small, 'book-cover--text': !showImage }"
    :style="showImage ? undefined : { backgroundColor: theme.bg }"
    :role="showImage ? undefined : 'img'"
    :aria-label="showImage ? undefined : rootLabel"
  >
    <img
      v-if="showImage"
      class="book-cover__img"
      :src="book.cover_url ?? undefined"
      :alt="imageAlt"
      :loading="eager ? 'eager' : 'lazy'"
      decoding="async"
      @load="onImageLoad"
      @error="failed = true"
    />
    <div v-else class="book-cover__text" aria-hidden="true">
      <span class="book-cover__rule" :style="{ backgroundColor: theme.accent }" />
      <span class="book-cover__cat">{{ category }}</span>
      <span class="book-cover__title" :class="titleSizeClass">{{ title }}</span>
      <span class="book-cover__foot">
        <span v-if="authorLine" class="book-cover__author">{{ authorLine }}</span>
        <span v-if="edition" class="book-cover__edition">{{ edition }}</span>
      </span>
    </div>
  </div>
</template>
