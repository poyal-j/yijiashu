import { createApp } from 'vue'
import App from './App.vue'
import router from './router'
import { setUnauthorizedHandler } from './api'
import { clearAuth } from './auth'
import { showToast } from './toast'
import './styles.css'

// 全局 401 处理：清理登录态，跳转登录页并保留当前地址；不重复弹提示。
setUnauthorizedHandler(() => {
  clearAuth()
  const current = router.currentRoute.value
  if (current.path === '/login') return
  showToast('登录已过期，请重新登录', 'error')
  const redirect = current.fullPath && current.fullPath !== '/' ? current.fullPath : undefined
  void router.replace({ path: '/login', query: redirect ? { redirect } : {} })
})

const app = createApp(App).use(router)

// 等待首次路由解析完成后再挂载，避免登录页/应用壳层闪烁。
void router
  .isReady()
  .catch(() => undefined)
  .then(() => {
    app.mount('#app')
  })
