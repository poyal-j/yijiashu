<script setup lang="ts">
import { useRouter } from 'vue-router'
import Icon from './Icon.vue'

/**
 * 二级页面顶栏：返回、标题、右侧操作。
 * - center 模式下标题居中（详情页 / P0 核对页）；
 * - 返回优先浏览器历史，直接打开链接时回到 fallback。
 */
const props = withDefaults(
  defineProps<{
    title: string
    back?: boolean | string
    center?: boolean
    fallback?: string
  }>(),
  {
    back: false,
    center: false,
    fallback: '/',
  },
)

const router = useRouter()

function goBack(): void {
  if (typeof props.back === 'string') {
    router.push(props.back)
    return
  }
  const state = window.history.state as { back?: string | null } | null
  if (state && state.back) {
    router.back()
  } else {
    router.push(props.fallback)
  }
}
</script>

<template>
  <header class="page-head" :class="{ 'page-head--center': center }">
    <div class="page-head__left">
      <button
        v-if="back"
        type="button"
        class="icon-btn"
        aria-label="返回"
        @click="goBack"
      >
        <Icon name="back" :size="22" />
      </button>
      <slot name="left" />
      <h1 v-if="!center" class="page-head__title">{{ title }}</h1>
    </div>
    <h1 v-if="center" class="page-head__title page-head__title--center">{{ title }}</h1>
    <div class="page-head__right">
      <slot name="right" />
    </div>
  </header>
</template>
