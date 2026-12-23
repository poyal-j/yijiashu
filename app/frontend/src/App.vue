<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterView, useRoute } from 'vue-router'
import { registerSW } from 'virtual:pwa-register'
import AppShell from './components/AppShell.vue'
import ToastHost from './components/ToastHost.vue'
import Icon from './components/Icon.vue'
import { showToast } from './toast'

const route = useRoute()
/** 登录页不套应用壳层；其余页面使用底部 5 栏（移动端）/左侧固定导航（桌面端）。 */
const isPublicPage = computed(() => Boolean(route.meta.public))
/** 阅读器占满全屏且自带滚动/工具栏，不显示“回到顶部”悬浮按钮。 */
const isReaderPage = computed(() => route.name === 'ebook-reader')

/* 页面滚动后出现“回到顶部”，作为手机手势滚动/浏览器下拉刷新被拦截时的可靠兜底；
 * 阈值取 320px（不取 700px），这样数据导入、我的、历史等中等长度页面滚动后也能出现，
 * 不遮挡底部导航/详情操作栏；在顶部时不显示。 */
const showBackTop = ref(false)
const canShowBackTop = computed(() => !isPublicPage.value && !isReaderPage.value)
let backTopRaf = 0
function syncBackTop(): void {
  backTopRaf = 0
  showBackTop.value = typeof window !== 'undefined' && window.scrollY > 320
}
function onWindowScroll(): void {
  if (backTopRaf) return
  backTopRaf = window.requestAnimationFrame(syncBackTop)
}
onMounted(() => {
  window.addEventListener('scroll', onWindowScroll, { passive: true })
  syncBackTop()
})
onBeforeUnmount(() => {
  window.removeEventListener('scroll', onWindowScroll)
  if (backTopRaf) window.cancelAnimationFrame(backTopRaf)
})
watch(
  () => route.fullPath,
  () => {
    window.requestAnimationFrame(syncBackTop)
  },
)
function scrollToTop(): void {
  const reduce = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches
  window.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' })
  showBackTop.value = false
}
const offlineReady = ref(false)

/* PWA 自动更新（vite.config 中 registerType: 'autoUpdate'）：
 * 新版本生成后 SW 自动 skipWaiting/clientsClaim，页面被接管时自动刷新，不再依赖更新提示按钮。
 * 初次注册/旧页面缓存更新后，用户刷新或重新打开即可拿到新构建。 */
try {
  registerSW({
    immediate: true,
    onOfflineReady() {
      if (offlineReady.value) return
      offlineReady.value = true
      showToast('应用外壳已缓存，可离线打开', 'info')
    },
    onRegisterError(error) {
      console.warn('[一架书] Service Worker 注册失败', error)
    },
  })
  // 回到前台时主动检查一次 SW 更新（配合 autoUpdate，新版本会自动接管并刷新）。
  if (typeof navigator !== 'undefined' && 'serviceWorker' in navigator) {
    const checkUpdate = (): void => {
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      navigator.serviceWorker
        .getRegistration()
        .then((reg) => reg?.update())
        .catch(() => undefined)
    }
    document.addEventListener('visibilitychange', checkUpdate)
    window.setTimeout(checkUpdate, 4000)
  }
} catch (error) {
  console.warn('[一架书] Service Worker 不可用', error)
}
</script>

<template>
  <RouterView v-if="isPublicPage" />
  <AppShell v-else />
  <Transition name="back-top">
    <button
      v-if="canShowBackTop && showBackTop"
      type="button"
      class="back-to-top"
      aria-label="回到顶部"
      data-back-to-top
      @click="scrollToTop"
    >
      <Icon name="up" :size="17" />
      <span>回到顶部</span>
    </button>
  </Transition>
  <ToastHost />
</template>
