<script setup lang="ts">
/**
 * 操作记录时间线（V1.0 补齐）：
 * - BookDetailView「操作记录」Tab 使用 compact 模式；
 * - HistoryView 全局记录使用 linkEdition 展示书目链接。
 */
import { RouterLink } from 'vue-router'
import Icon from './Icon.vue'
import type { HistoryItem } from '../types'
import { formatDateTime } from '../utils'

const props = withDefaults(
  defineProps<{
    items: HistoryItem[]
    loading?: boolean
    error?: string
    compact?: boolean
    linkEdition?: boolean
    emptyTitle?: string
    emptyDesc?: string
  }>(),
  {
    loading: false,
    error: '',
    compact: false,
    linkEdition: false,
    emptyTitle: '暂无操作记录',
    emptyDesc: '移动、卖出、重新上架、编辑、导入等操作都会在这里留下操作人与时间。',
  },
)

const emit = defineEmits<{
  (e: 'retry'): void
}>()

interface ActionMeta {
  icon: string
  tone: 'green' | 'amber' | 'red' | 'blue' | 'muted'
}

const ACTION_LABELS: Record<string, string> = {
  'scan.create': '扫码入库',
  'scan.duplicate': '重复扫码',
  'scan.undo': '撤销扫码',
  'scan.p0': 'P0 样本入库',
  'scan.p0.duplicate': 'P0 重复样本',
  'copy.add': '新增复本',
  'copy.move': '移动位置',
  'copy.reorder': '调整层内顺序',
  'copy.sell': '标记已卖出',
  'copy.reshelve': '重新上架',
  'copy.edit': '修改分册标签',
  'edition.edit': '编辑资料',
  'edition.manual_create': '手动入库',
  'edition.key': '切换重点标记',
  'edition.refresh': '重新获取资料',
  'edition.cover.upload': '更换封面',
  'edition.cover.delete': '移除封面',
  'edition.volume_create': '新增分册书目',
  'edition.split_volume': '拆分复本为分册',
  'edition.delete': '彻底删除书籍',
  'ebook.upload': '上传电子书',
  'ebook.delete': '删除电子书',
  'ebook.status': '设置电子书状态',
  'import.commit': '批量导入',
  'edition.import': '导入书目',
  'shelf.create': '新增书架',
  'shelf.update': '重命名书架',
  'shelf.delete': '删除书架',
  'level.create': '新增层',
  'level.delete': '删除层',
  'backup.create': '创建备份',
}

function actionMeta(action: string): ActionMeta {
  const value = action || ''
  if (value.startsWith('ebook.')) return { icon: 'file', tone: 'blue' }
  if (value.startsWith('import.') || value === 'edition.import') return { icon: 'upload', tone: 'green' }
  if (value.startsWith('shelf.') || value.startsWith('level.')) return { icon: 'case', tone: 'muted' }
  if (value.startsWith('backup.')) return { icon: 'cloud', tone: 'green' }
  if (value.startsWith('scan.') || value === 'copy.add') return { icon: 'scan', tone: 'green' }
  if (value === 'copy.move') return { icon: 'swap', tone: 'green' }
  if (value === 'copy.sell') return { icon: 'mark', tone: 'amber' }
  if (value === 'copy.reshelve') return { icon: 'case', tone: 'green' }
  if (value === 'copy.reorder') return { icon: 'up', tone: 'muted' }
  if (value === 'copy.edit' || value === 'edition.edit' || value === 'edition.manual_create') {
    return { icon: 'pen', tone: 'blue' }
  }
  if (value === 'edition.volume_create' || value === 'edition.split_volume') {
    return { icon: 'layers', tone: 'green' }
  }
  if (value === 'edition.delete') return { icon: 'trash', tone: 'red' }
  if (value === 'edition.key') return { icon: 'star', tone: 'amber' }
  if (value === 'edition.refresh') return { icon: 'refresh', tone: 'blue' }
  if (value.startsWith('edition.cover.')) return { icon: 'camera', tone: 'blue' }
  return { icon: 'clock', tone: 'muted' }
}

function labelOf(item: HistoryItem): string {
  if (item.action_label && item.action_label.trim()) return item.action_label
  return ACTION_LABELS[item.action] ?? item.action ?? '操作记录'
}

function actorOf(item: HistoryItem): string {
  return item.actor_name?.trim() || '系统'
}

function summaryOf(item: HistoryItem): string {
  const summary = item.summary?.trim()
  if (summary) return summary
  if (item.edition_title) return `《${item.edition_title}》`
  return '—'
}

function editionTitleOf(item: HistoryItem): string {
  const title = item.edition_title?.trim()
  return title || `书目 #${item.edition_id}`
}
</script>

<template>
  <div class="history-tl" :class="{ 'history-tl--compact': compact }" :data-history-count="items.length">
    <!-- 加载骨架 -->
    <div v-if="loading && !items.length" class="history-tl__skeleton" aria-hidden="true">
      <div v-for="n in 3" :key="n" class="history-tl__skeleton-row">
        <div class="skeleton history-tl__skeleton-dot" />
        <div class="history-tl__skeleton-lines">
          <div class="skeleton" style="height: 13px; width: 58%" />
          <div class="skeleton" style="height: 11px; width: 82%; margin-top: 8px" />
        </div>
      </div>
    </div>

    <!-- 加载失败 -->
    <div v-else-if="error && !items.length" class="history-tl__state history-tl__state--error">
      <span class="history-tl__state-icon"><Icon name="alert" :size="20" /></span>
      <p class="history-tl__state-title">操作记录加载失败</p>
      <p class="history-tl__state-desc">{{ error }}</p>
      <button type="button" class="btn btn--outline btn--sm" @click="emit('retry')">重新加载</button>
    </div>

    <!-- 空状态 -->
    <div v-else-if="!items.length" class="history-tl__state">
      <span class="history-tl__state-icon"><Icon name="clock" :size="22" /></span>
      <p class="history-tl__state-title">{{ emptyTitle }}</p>
      <p class="history-tl__state-desc">{{ emptyDesc }}</p>
    </div>

    <!-- 列表 -->
    <ol v-else class="history-tl__list">
      <li v-for="item in items" :key="item.id" class="history-tl__item" :data-action="item.action">
        <span class="history-tl__dot" :class="`history-tl__dot--${actionMeta(item.action).tone}`" aria-hidden="true">
          <Icon :name="actionMeta(item.action).icon" :size="13" />
        </span>
        <div class="history-tl__body">
          <div class="history-tl__head">
            <span class="history-tl__action">{{ labelOf(item) }}</span>
            <span class="history-tl__actor">{{ actorOf(item) }}</span>
            <time class="history-tl__time" :datetime="item.created_at || undefined">{{ formatDateTime(item.created_at) }}</time>
          </div>
          <p v-if="linkEdition && item.edition_id" class="history-tl__summary">
            <RouterLink class="history-tl__book" :to="`/books/${item.edition_id}`">
              《{{ editionTitleOf(item) }}》<Icon name="go" :size="11" />
            </RouterLink>
            <span>{{ summaryOf(item) }}</span>
          </p>
          <p v-else class="history-tl__summary">
            <template v-if="item.edition_title && !compact">《{{ item.edition_title }}》 · </template>{{ summaryOf(item) }}
          </p>
          <p v-if="item.action && item.action !== item.action_label && !compact" class="history-tl__code mono">{{ item.action }}</p>
        </div>
      </li>
    </ol>
  </div>
</template>

<style scoped>
.history-tl {
  width: 100%;
}

.history-tl__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
}

.history-tl__item {
  position: relative;
  display: flex;
  align-items: flex-start;
  gap: 11px;
  padding: 11px 0;
  border-bottom: 1px solid var(--color-line);
}

.history-tl__item:last-child {
  border-bottom: 0;
  padding-bottom: 2px;
}

.history-tl--compact .history-tl__item {
  padding: 9px 0;
  gap: 10px;
}

.history-tl__dot {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  border-radius: 50%;
  flex-shrink: 0;
  margin-top: 1px;
  background: #eef2f0;
  color: #5f6d66;
}

.history-tl__dot--green {
  background: var(--color-green-soft);
  color: var(--color-green);
}

.history-tl__dot--amber {
  background: #fbf3e2;
  color: #8a5a00;
}

.history-tl__dot--red {
  background: #fdf1ef;
  color: var(--color-danger);
}

.history-tl__dot--blue {
  background: #edf3f8;
  color: #3c5f7c;
}

.history-tl__body {
  min-width: 0;
  flex: 1;
}

.history-tl__head {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
  line-height: 1.4;
}

.history-tl__action {
  font-size: 13px;
  font-weight: 650;
  color: var(--color-ink);
}

.history-tl__actor {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--color-mist);
  color: #4f5c56;
  font-size: 11px;
  line-height: 1.55;
}

.history-tl__time {
  margin-left: auto;
  font-size: 11px;
  color: #8a948f;
  font-family: var(--font-mono);
  white-space: nowrap;
}

.history-tl__summary {
  margin: 4px 0 0;
  font-size: 12.5px;
  line-height: 1.55;
  color: #4c5852;
  overflow-wrap: anywhere;
}

.history-tl__book {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  color: var(--color-green);
  font-weight: 600;
  text-decoration: none;
}

.history-tl__book:hover {
  text-decoration: underline;
}

.history-tl__book + span {
  margin-left: 6px;
}

.history-tl__code {
  margin: 3px 0 0;
  font-size: 10px;
  color: #9aa39e;
}

.history-tl__skeleton-row {
  display: flex;
  gap: 11px;
  padding: 12px 0;
}

.history-tl__skeleton-dot {
  width: 26px;
  height: 26px;
  border-radius: 50%;
  flex-shrink: 0;
}

.history-tl__skeleton-lines {
  flex: 1;
}

.history-tl__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 6px;
  padding: 28px 16px;
  color: var(--color-muted);
}

.history-tl__state-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 46px;
  height: 46px;
  border-radius: 50%;
  background: var(--color-mist);
  color: #87928c;
  margin-bottom: 2px;
}

.history-tl__state--error .history-tl__state-icon {
  background: #fdf1ef;
  color: var(--color-danger);
}

.history-tl__state-title {
  margin: 0;
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
}

.history-tl__state-desc {
  margin: 0 0 6px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-muted);
  max-width: 32em;
}
</style>
