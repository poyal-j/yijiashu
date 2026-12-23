import { fileURLToPath, URL } from 'node:url'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { VitePWA } from 'vite-plugin-pwa'

const API_TARGET = 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [
    vue(),
    VitePWA({
      // 自动更新：新 SW 生成 skipWaiting/clientsClaim；页面在新版本接管后自动刷新。
      // 之前用 prompt 时，手机若刷新/关闭了更新提示会停在“旧 SW 控制 + 新 SW 等待”的状态，
      // 永远看不到新版本（用户反馈悬浮按钮等新功能未出现）；改为自动更新避免卡死。
      registerType: 'autoUpdate',
      injectRegister: null,
      includeAssets: ['favicon.svg', 'icons/*.png'],
      manifest: {
        id: '/',
        name: '一架书',
        short_name: '一架书',
        description: '工作室藏书管理：真实扫码入库、资料核验、书架定位与 P0 验证。',
        lang: 'zh-CN',
        dir: 'ltr',
        start_url: '/',
        scope: '/',
        display: 'standalone',
        theme_color: '#FFFFFF',
        background_color: '#FFFFFF',
        categories: ['books', 'productivity', 'utilities'],
        icons: [
          {
            src: '/icons/icon-192.png',
            sizes: '192x192',
            type: 'image/png',
            purpose: 'any',
          },
          {
            src: '/icons/icon-512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'any',
          },
          {
            src: '/icons/icon-maskable-512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'maskable',
          },
        ],
        shortcuts: [
          {
            name: '扫码录入',
            short_name: '扫码',
            description: '打开扫码页，连续录入或快速查重',
            url: '/scan',
            icons: [{ src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png' }],
          },
        ],
      },
      workbox: {
        // 仅预缓存应用外壳（index/样式/图标/Library 与基础组件）；其余页面按路由懒加载，
        // 首次访问时经 HTTP 缓存（immutable）加载。这样 PWA 更新只下载 ~200KB，避免隧道/弱网下
        // 每次部署后的首次打开被一次性预缓存拖慢；符合“只缓存应用外壳、不缓存 /api 数据”的约定。
        globPatterns: ['**/*.{js,css,html,webmanifest}'],
        globIgnores: [
          '**/BookDetailView-*',
          '**/ScanView-*',
          '**/ShelvesView-*',
          '**/MeView-*',
          '**/DataView-*',
          '**/HistoryView-*',
          '**/DiscoverView-*',
          '**/EbooksView-*',
          '**/EbookReaderView-*',
          '**/P0View-*',
          '**/ManualBookSheet-*',
          '**/CopyOperationSheet-*',
          '**/SplitVolumeSheet-*',
          '**/CoverEditorSheet-*',
          '**/DeleteBookSheet-*',
          '**/EbookPanel-*',
          '**/BackupSheet-*',
          '**/HistoryTimeline-*',
          '**/esm-*',
          '**/pdf.worker*.mjs',
          '**/pdf-*.js',
        ],
        navigateFallback: '/index.html',
        navigateFallbackDenylist: [/^\/api\//, /^\/healthz/, /^\/docs/],
        cleanupOutdatedCaches: true,
        // 隐私约定：只缓存应用外壳，不缓存 /api（含封面、导出、P0 数据）。
        runtimeCaching: [],
      },
      devOptions: {
        enabled: false,
      },
    }),
  ],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: false,
    proxy: {
      '/api': {
        target: API_TARGET,
        changeOrigin: false,
      },
      '/healthz': {
        target: API_TARGET,
        changeOrigin: false,
      },
    },
  },
  preview: {
    host: '127.0.0.1',
    port: 4173,
  },
  build: {
    target: 'es2020',
    outDir: 'dist',
    emptyOutDir: true,
    chunkSizeWarningLimit: 900,
  },
})
