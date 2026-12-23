<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import BrandMark from './BrandMark.vue'
import Icon from './Icon.vue'
import { auth, fetchPublicMeta } from '../auth'

interface NavItem {
  to: string
  label: string
  icon: string
  primary?: boolean
  match: (path: string) => boolean
}

const route = useRoute()

const navItems: NavItem[] = [
  { to: '/', label: '书库', icon: 'lib', match: (p) => p === '/' || p.startsWith('/books') },
  { to: '/shelves', label: '书架', icon: 'case', match: (p) => p.startsWith('/shelves') },
  { to: '/scan', label: '扫码', icon: 'scan', primary: true, match: (p) => p.startsWith('/scan') },
  { to: '/discover', label: '发现', icon: 'find', match: (p) => p.startsWith('/discover') },
  {
    to: '/me',
    label: '我的',
    icon: 'person',
    match: (p) =>
      p.startsWith('/me') ||
      p.startsWith('/p0') ||
      p.startsWith('/history') ||
      p.startsWith('/data') ||
      p.startsWith('/ebooks'),
  },
]

const hideNav = computed(() => Boolean(route.meta.hideNav))
const displayName = computed(() => auth.user?.display_name || '成员')
const avatarChar = computed(() => displayName.value.trim().slice(0, 1) || '书')
const version = computed(() => auth.meta?.version || auth.publicMeta?.version || '1.0.0-p0')

function isActive(item: NavItem): boolean {
  return item.match(route.path)
}

onMounted(() => {
  if (!auth.publicMeta) void fetchPublicMeta()
})
</script>

<template>
  <div class="app-shell">
    <!-- 桌面端（≥1024px）固定左侧导航 -->
    <aside class="side-nav" aria-label="主导航">
      <RouterLink to="/" class="side-brand" aria-label="一架书 首页">
        <BrandMark :size="30" />
        <span class="side-brand__name">一架书</span>
      </RouterLink>
      <p class="side-brand__sub">工作室藏书管理</p>

      <nav class="side-nav__list">
        <RouterLink
          v-for="item in navItems"
          :key="item.to"
          :to="item.to"
          class="side-link"
          :class="{ 'is-active': isActive(item), 'side-link--scan': item.primary }"
          :aria-current="isActive(item) ? 'page' : undefined"
        >
          <Icon :name="item.icon" :size="20" />
          <span>{{ item.label }}</span>
          <span v-if="item.primary" class="side-link__slip">扫码入库</span>
        </RouterLink>
      </nav>

      <div class="side-foot">
        <RouterLink to="/me" class="side-user">
          <span class="avatar avatar--sm">{{ avatarChar }}</span>
          <span class="side-user__text">
            <span class="side-user__name">{{ displayName }}</span>
            <span class="side-user__sub">当前成员</span>
          </span>
          <Icon name="go" :size="16" class="side-user__arrow" />
        </RouterLink>
        <p class="side-version">V{{ version }} · 内部使用</p>
      </div>
    </aside>

    <!-- 主内容 -->
    <div class="app-main" :class="{ 'app-main--no-nav': hideNav }">
      <RouterView />
    </div>

    <!-- 移动端底部 5 栏导航 -->
    <nav v-if="!hideNav" class="bottom-nav" aria-label="主导航">
      <RouterLink
        v-for="item in navItems"
        :key="item.to"
        :to="item.to"
        class="bn-item"
        :class="{ 'is-active': isActive(item), 'bn-item--scan': item.primary }"
        :aria-current="isActive(item) ? 'page' : undefined"
        :aria-label="item.primary ? '扫码' : item.label"
      >
        <template v-if="item.primary">
          <span class="bn-scan">
            <Icon name="scan" :size="25" :stroke-width="1.9" />
          </span>
        </template>
        <template v-else>
          <Icon :name="item.icon" :size="21" />
          <span class="bn-label">{{ item.label }}</span>
        </template>
      </RouterLink>
    </nav>
  </div>
</template>
