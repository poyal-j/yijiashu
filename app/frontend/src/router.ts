import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { auth, ensureAuth } from './auth'
import { P0_ENABLED } from './features'
import { clearLibraryScroll, peekLibraryScroll } from './libraryScroll'
import { safeRedirect } from './utils'

declare module 'vue-router' {
  interface RouteMeta {
    title?: string
    public?: boolean
    /** 移动端隐藏底部导航（详情、P0 等二级页面）；桌面端仍保留侧边导航。 */
    hideNav?: boolean
  }
}

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('./views/LoginView.vue'),
    meta: { title: '登录', public: true },
  },
  {
    path: '/',
    name: 'library',
    component: () => import('./views/LibraryView.vue'),
    meta: { title: '书库' },
  },
  {
    path: '/books/:id(\\d+)',
    name: 'book-detail',
    component: () => import('./views/BookDetailView.vue'),
    meta: { title: '图书详情', hideNav: true },
  },
  {
    path: '/shelves',
    name: 'shelves',
    component: () => import('./views/ShelvesView.vue'),
    meta: { title: '书架' },
  },
  {
    path: '/rearrange',
    name: 'rearrange',
    component: () => import('./views/RearrangeView.vue'),
    meta: { title: '整理书架' },
  },
  {
    path: '/ebooks',
    name: 'ebooks',
    component: () => import('./views/EbooksView.vue'),
    meta: { title: '电子书补全' },
  },
  {
    path: '/ebooks/:ebookId(\\d+)/read',
    name: 'ebook-reader',
    component: () => import('./views/EbookReaderView.vue'),
    meta: { title: '在线阅读', hideNav: true },
  },
  {
    path: '/history',
    name: 'history',
    component: () => import('./views/HistoryView.vue'),
    meta: { title: '入库与卖出记录', hideNav: true },
  },
  {
    path: '/data',
    name: 'data',
    component: () => import('./views/DataView.vue'),
    meta: { title: '数据导入与导出', hideNav: true },
  },
  {
    path: '/scan',
    name: 'scan',
    component: () => import('./views/ScanView.vue'),
    meta: { title: '扫码' },
  },
  // P0/A01 入库验证已结束并归档：生产构建不注册 /p0 路由（访问会落到 catch-all → 书库）
  ...(P0_ENABLED
    ? [
        {
          path: '/p0',
          name: 'p0',
          component: () => import('./views/P0View.vue'),
          meta: { title: 'P0 验证', hideNav: true },
        } satisfies RouteRecordRaw,
      ]
    : []),
  {
    path: '/me',
    name: 'me',
    component: () => import('./views/MeView.vue'),
    meta: { title: '我的' },
  },
  {
    path: '/discover',
    name: 'discover',
    component: () => import('./views/DiscoverView.vue'),
    meta: { title: '发现' },
  },
  {
    path: '/:pathMatch(.*)*',
    redirect: '/',
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
  scrollBehavior(to, from, savedPosition) {
    // 浏览器后退/前进时恢复原滚动位置；其余情况（含同页筛选/标签/搜索的 query 变化）一律回到顶部，
    // 避免切换筛选后仍停在旧列表的深处，看不到新内容的顶部（用户反馈“无法翻到最顶层”）。
    if (savedPosition) return savedPosition
    return { top: 0 }
  },
})

router.beforeEach(async (to, from) => {
  // 仅“书库 → 图书详情 → 返回书库”保留滚动快照；跳去其他页面则清除，避免回书库时误恢复旧位置。
  if (peekLibraryScroll()) {
    const keep =
      (from.name === 'library' && to.name === 'book-detail') ||
      (from.name === 'book-detail' && to.name === 'library')
    if (!keep) clearLibraryScroll()
  }

  if (to.meta.public) {
    if (to.path === '/login') {
      const redirect = safeRedirect(to.query.redirect)
      if (auth.user) return redirect ?? '/'
      // 首次直接打开登录页时探测已有会话，已登录则直接进入书库。
      if (!auth.loaded) {
        const ok = await ensureAuth()
        if (ok && auth.user) return redirect ?? '/'
      }
    }
    return true
  }

  const ok = auth.user ? true : await ensureAuth()
  if (!ok) {
    return {
      path: '/login',
      query: to.fullPath && to.fullPath !== '/' ? { redirect: to.fullPath } : {},
    }
  }
  return true
})

router.afterEach((to) => {
  const base = '一架书'
  const title = to.meta.title
  document.title = title ? `${title} · ${base}` : base
})

export default router
