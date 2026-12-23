<script setup lang="ts">
/**
 * 全局操作记录（V1.0 补齐，Me → 入库与卖出记录）：
 * - 按时间倒序列出全部修改（入库/移动/卖出/上架/排序/编辑/电子书/导入/书架/备份/其他）；
 * - 每条显示操作人、时间、动作、摘要与书目链接；支持按类别筛选与游标加载更多。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import HistoryTimeline from '../components/HistoryTimeline.vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import { getHistory } from '../api'
import type { HistoryItem } from '../types'

const route = useRoute()
const router = useRouter()

const PAGE_SIZE = 50

const FILTERS: { key: string; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'scan', label: '入库' },
  { key: 'move', label: '移动' },
  { key: 'sell', label: '卖出' },
  { key: 'reshelve', label: '上架' },
  { key: 'reorder', label: '排序' },
  { key: 'edit', label: '编辑' },
  { key: 'volume', label: '分册' },
  { key: 'discover', label: '发现' },
  { key: 'ebook', label: '电子书' },
  { key: 'import', label: '导入' },
  { key: 'shelf', label: '书架' },
  { key: 'backup', label: '备份' },
  { key: 'delete', label: '删除' },
  { key: 'other', label: '其他' },
]

const VALID_KEYS = new Set(FILTERS.map((item) => item.key))

function readFilter(): string {
  const raw = typeof route.query.action === 'string' ? route.query.action.trim() : ''
  return VALID_KEYS.has(raw) ? raw : 'all'
}

const activeFilter = ref<string>(readFilter())
const items = ref<HistoryItem[]>([])
const total = ref<number | null>(null)
const loading = ref(true)
const loadingMore = ref(false)
const error = ref('')
const hasMore = ref(false)
const loadedOnce = ref(false)
let requestSeq = 0

const activeLabel = computed(() => FILTERS.find((item) => item.key === activeFilter.value)?.label ?? '全部')
const countText = computed(() => {
  if (total.value !== null) return `共 ${total.value} 条`
  return loading.value ? '加载中…' : `已加载 ${items.value.length} 条`
})

function errorMessageOf(err: unknown, fallback = '操作记录加载失败，请稍后重试'): string {
  if (err instanceof Error && err.message) return err.message
  return fallback
}

function syncQuery(key: string): void {
  const nextQuery: Record<string, string> = {}
  for (const [k, v] of Object.entries(route.query)) {
    if (typeof v === 'string' && v) nextQuery[k] = v
  }
  if (key && key !== 'all') nextQuery.action = key
  else delete nextQuery.action
  void router.replace({ path: '/history', query: nextQuery })
}

async function load(reset: boolean): Promise<void> {
  if (reset) {
    loading.value = true
    error.value = ''
  } else {
    if (loadingMore.value || !hasMore.value) return
    loadingMore.value = true
  }
  const seq = ++requestSeq
  const filter = activeFilter.value
  const beforeId = reset ? undefined : items.value[items.value.length - 1]?.id
  try {
    const response = await getHistory({
      limit: PAGE_SIZE,
      action: filter === 'all' ? undefined : filter,
      before_id: beforeId,
    })
    if (seq !== requestSeq) return
    const incoming = Array.isArray(response.items) ? response.items : []
    if (reset) {
      items.value = incoming
    } else {
      const seen = new Set(items.value.map((item) => item.id))
      items.value = [...items.value, ...incoming.filter((item) => !seen.has(item.id))]
    }
    const reportedTotal = typeof response.total === 'number' ? response.total : null
    total.value = reportedTotal
    if (reportedTotal !== null) {
      hasMore.value = items.value.length < reportedTotal
    } else {
      hasMore.value = incoming.length >= PAGE_SIZE
    }
    loadedOnce.value = true
  } catch (err) {
    if (seq !== requestSeq) return
    if (reset) {
      error.value = errorMessageOf(err)
      items.value = []
      hasMore.value = false
      total.value = null
    } else {
      // 加载更多失败：保留已有记录，下次可重试
      error.value = errorMessageOf(err, '加载更多失败，请稍后重试')
    }
  } finally {
    if (seq === requestSeq) {
      loading.value = false
      loadingMore.value = false
    }
  }
}

function selectFilter(key: string): void {
  if (key === activeFilter.value) return
  activeFilter.value = key
  items.value = []
  total.value = null
  hasMore.value = false
  loadedOnce.value = false
  syncQuery(key)
  void load(true)
}

function refresh(): void {
  if (loading.value) return
  void load(true)
}

function loadMore(): void {
  void load(false)
}

watch(
  () => route.query.action,
  () => {
    const next = readFilter()
    if (next !== activeFilter.value) {
      activeFilter.value = next
      items.value = []
      total.value = null
      hasMore.value = false
      loadedOnce.value = false
      void load(true)
    }
  },
)

onMounted(() => {
  void load(true)
})
</script>

<template>
  <div class="page page--narrow history-page">
    <PageHeader title="入库与卖出记录" back fallback="/me">
      <template #right>
        <button
          type="button"
          class="icon-btn"
          :disabled="loading"
          aria-label="刷新操作记录"
          title="刷新"
          @click="refresh"
        >
          <span v-if="loading" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="refresh" :size="19" />
        </button>
      </template>
    </PageHeader>

    <p class="history-intro">
      按时间倒序记录全部修改：扫码入库、复本移动/排序、卖出/重新上架、资料编辑、新增/拆分分册（独立书目）、电子书、批量导入、书架、备份与彻底删除等操作。不包含登录等会话事件。
    </p>

    <!-- 类型筛选 -->
    <div class="tabs history-tabs" role="tablist" aria-label="按操作类型筛选">
      <button
        v-for="filter in FILTERS"
        :key="filter.key"
        type="button"
        role="tab"
        class="tab"
        :class="{ 'is-active': activeFilter === filter.key }"
        :aria-selected="activeFilter === filter.key"
        @click="selectFilter(filter.key)"
      >
        {{ filter.label }}
      </button>
    </div>

    <div class="history-meta">
      <span>
        <template v-if="activeFilter !== 'all'">「{{ activeLabel }}」 · </template>{{ countText }}
      </span>
      <span class="history-meta__hint">
        <Icon name="info" :size="13" />
        点击书目可查看详情与完整历史
      </span>
    </div>

    <HistoryTimeline
      :items="items"
      :loading="loading"
      :error="error"
      link-edition
      :empty-title="activeFilter === 'all' ? '暂无操作记录' : `暂无「${activeLabel}」记录`"
      empty-desc="移动、卖出、重新上架、编辑、导入等操作都会在这里留下操作人与时间；换个筛选看看。"
      @retry="refresh"
    />

    <div v-if="error && items.length" class="history-more-error">
      <span>{{ error }}</span>
      <button type="button" class="btn btn--outline btn--sm" @click="loadMore">重试加载更多</button>
    </div>

    <div v-if="hasMore && !loading" class="history-more">
      <button type="button" class="btn btn--outline btn--block" :disabled="loadingMore" @click="loadMore">
        <span v-if="loadingMore" class="spinner spinner--sm" aria-hidden="true" />
        {{ loadingMore ? '加载中…' : `加载更多${total !== null ? `（还有 ${Math.max(0, total - items.length)} 条）` : ''}` }}
      </button>
    </div>
    <p v-else-if="loadedOnce && items.length && !loading && !error" class="history-end">
      已显示全部记录
    </p>

    <p class="history-foot">
      时间按本机时区显示；操作记录由服务端审计生成，记录操作人、动作与书目摘要，不能在前端修改或删除。
    </p>
  </div>
</template>

<style scoped>
.history-page {
  padding-bottom: 44px;
}

.history-intro {
  margin: 0 0 12px;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--color-muted);
}

.history-tabs {
  background: #fff;
  position: sticky;
  top: 0;
  z-index: 5;
}

.history-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin: 12px 0 2px;
  font-size: 12px;
  color: var(--color-muted);
}

.history-meta b {
  color: var(--color-ink);
}

.history-meta__hint {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11.5px;
  color: #7b8681;
}

.history-more {
  margin-top: 16px;
}

.history-more-error {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 14px;
  padding: 10px 12px;
  border-radius: 11px;
  background: #fdf6f5;
  border: 1px solid #f0c9c4;
  color: var(--color-danger);
  font-size: 12.5px;
  line-height: 1.5;
}

.history-end {
  margin: 18px 0 0;
  text-align: center;
  font-size: 11.5px;
  color: #98a19c;
}

.history-foot {
  margin: 22px 0 0;
  padding-top: 12px;
  border-top: 1px solid var(--color-line);
  font-size: 11px;
  line-height: 1.7;
  color: #98a19c;
}

@media (min-width: 1024px) {
  .history-page {
    padding-top: 28px;
  }

  .history-tabs {
    position: static;
  }
}
</style>
