<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import BaseSheet from '../components/BaseSheet.vue'
import BookCover from '../components/BookCover.vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatusPill from '../components/StatusPill.vue'
import {
  EBOOK_ACCEPT,
  deleteEbook,
  ebookErrorMessage,
  getEbookCompletion,
  updateEbookStatus,
  uploadEditionEbook,
  validateEbookFile,
} from '../api/ebooks'
import { EBOOK_STATUS_LABEL } from '../constants'
import { showToast } from '../toast'
import {
  EBOOK_STATUS_OPTIONS,
  EBOOK_STATUS_SHORT,
  EBOOK_STATUS_TONE,
  EBOOK_STATUS_VALUES,
  buildReaderLink,
  ebookLocationText,
  ebookStatusTone,
  formatEbookKind,
  formatFileSize,
  normalizeEbookStatus,
  type EbookCompletionItem,
  type EbookCounts,
  type EbookItem,
  type EbookStatusValue,
} from '../types/ebooks'
import { formatAuthors, formatDateTime } from '../utils'

/**
 * 电子书补全清单（/ebooks，路由由共享 router 注册）。
 * - 顶部状态计数卡（全部 + 5 种状态）即筛选项；
 * - 每行显示书目、状态、文件、位置，支持上传 PDF/EPUB、在线阅读、删除文件、设置状态、查找正版资源；
 * - 移动优先；空 / 加载 / 错误态齐备；不引导盗版。
 */
const route = useRoute()
const router = useRouter()

type FilterValue = 'all' | EbookStatusValue

const EMPTY_COUNTS: EbookCounts = { have: 0, missing: 0, wanted: 0, other_edition: 0, not_needed: 0 }

function filterFromQuery(raw: unknown): FilterValue {
  return typeof raw === 'string' && (EBOOK_STATUS_VALUES as string[]).includes(raw)
    ? (raw as EbookStatusValue)
    : 'all'
}

const filter = ref<FilterValue>(filterFromQuery(route.query.status))
const keyword = ref('')

const items = ref<EbookCompletionItem[]>([])
const counts = ref<EbookCounts>({ ...EMPTY_COUNTS })
const total = ref(0)
const loading = ref(true)
const refreshing = ref(false)
const error = ref('')

let requestSeq = 0

const countsSum = computed(
  () => counts.value.have + counts.value.missing + counts.value.wanted + counts.value.other_edition + counts.value.not_needed,
)

const filterOptions = computed(() => [
  {
    value: 'all' as FilterValue,
    label: '全部',
    short: '全部',
    count: countsSum.value,
    tone: 'ink' as const,
  },
  ...EBOOK_STATUS_VALUES.map((value) => ({
    value: value as FilterValue,
    label: EBOOK_STATUS_LABEL[value] ?? value,
    short: EBOOK_STATUS_SHORT[value],
    count: counts.value[value] ?? 0,
    tone: EBOOK_STATUS_TONE[value],
  })),
])

const havePercent = computed(() => {
  const sum = countsSum.value
  if (!sum) return 0
  return Math.min(100, Math.round((counts.value.have / sum) * 100))
})

const filterLabel = computed(() =>
  filter.value === 'all' ? '全部书目' : EBOOK_STATUS_LABEL[filter.value] ?? filter.value,
)

const trimmedKeyword = computed(() => keyword.value.trim().toLowerCase())

const visibleItems = computed(() => {
  const term = trimmedKeyword.value
  if (!term) return items.value
  return items.value.filter((item) => {
    const haystack = [
      item.title,
      item.subtitle ?? '',
      item.edition_statement ?? '',
      ...(item.authors ?? []).map((author) => author.name),
      ebookLocationText(item.location, item.location_label),
    ]
      .join(' ')
      .toLowerCase()
    return haystack.includes(term)
  })
})

const hasActiveFilter = computed(() => filter.value !== 'all' || Boolean(trimmedKeyword.value))

const allEmpty = computed(
  () => !loading.value && !error.value && !items.value.length && !trimmedKeyword.value && filter.value === 'all',
)

/** 当前列表为空且并非“全部为空”时给出对应的空态文案。 */
const filteredEmpty = computed(() => {
  if (loading.value || error.value || allEmpty.value) return false
  if (trimmedKeyword.value && visibleItems.value.length === 0) return true
  if (filter.value !== 'all' && items.value.length === 0) return true
  return false
})

const emptyTitle = computed(() => {
  if (trimmedKeyword.value) return '没有找到匹配的书目'
  if (filter.value !== 'all') return `「${filterLabel.value}」状态下暂无书目`
  return '电子书补全清单为空'
})

const emptyDesc = computed(() => {
  if (trimmedKeyword.value) return `当前筛选范围内没有包含「${keyword.value.trim()}」的书目，可尝试更换关键词或清除筛选。`
  if (filter.value !== 'all') return '可以切换其他状态查看，或点击下方按钮查看全部书目。'
  return '书库中暂无书目。先在书库添加图书，再回来补充电子书。'
})

/* ------------------------------ 列表加载 ------------------------------ */

function errorMessageOf(err: unknown, fallback = '操作失败，请稍后重试'): string {
  return ebookErrorMessage(err, fallback)
}

async function loadList(options: { silent?: boolean } = {}): Promise<void> {
  const seq = ++requestSeq
  if (options.silent) {
    refreshing.value = true
  } else {
    loading.value = true
  }
  error.value = ''
  try {
    const response = await getEbookCompletion(filter.value === 'all' ? undefined : filter.value)
    if (seq !== requestSeq) return
    counts.value = response.counts
    items.value = response.items
    total.value = response.total
  } catch (err) {
    if (seq !== requestSeq) return
    const message = errorMessageOf(err, '电子书补全清单加载失败，请稍后重试')
    if (options.silent) {
      showToast(message, 'error')
    } else {
      error.value = message
    }
  } finally {
    if (seq === requestSeq) {
      loading.value = false
      refreshing.value = false
    }
  }
}

function selectFilter(next: FilterValue): void {
  if (next === filter.value) return
  filter.value = next
  void router.replace({ path: '/ebooks', query: next === 'all' ? {} : { status: next } })
  void loadList()
}

function resetFilters(): void {
  keyword.value = ''
  if (filter.value !== 'all') {
    filter.value = 'all'
    void router.replace({ path: '/ebooks', query: {} })
  }
  void loadList()
}

function clearKeyword(): void {
  keyword.value = ''
}

watch(
  () => route.query.status,
  (raw) => {
    const next = filterFromQuery(raw)
    if (next !== filter.value) {
      filter.value = next
      void loadList()
    }
  },
)

/* ------------------------------ 展示辅助 ------------------------------ */

function statusLabel(status: string): string {
  return EBOOK_STATUS_LABEL[status] ?? status ?? '—'
}

function locationText(item: EbookCompletionItem): string {
  return ebookLocationText(item.location, item.location_label)
}

function coverBook(item: EbookCompletionItem) {
  return {
    title: item.title,
    subtitle: item.subtitle ?? null,
    authors: item.authors,
    edition_statement: item.edition_statement ?? null,
    cover_url: item.cover_url,
  }
}

function readerLink(file: EbookItem, item: EbookCompletionItem) {
  return buildReaderLink(file, { editionId: item.edition_id, title: item.title })
}

/* ------------------------------ 上传 ------------------------------ */

const fileInputRef = ref<HTMLInputElement | null>(null)
const uploadTarget = ref<EbookCompletionItem | null>(null)
const uploadingEditionId = ref<number | null>(null)

function pickUpload(item: EbookCompletionItem): void {
  if (uploadingEditionId.value !== null) return
  uploadTarget.value = item
  fileInputRef.value?.click()
}

async function onFileChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (input) input.value = ''
  const target = uploadTarget.value
  uploadTarget.value = null
  if (!file || !target || uploadingEditionId.value !== null) return

  const invalid = validateEbookFile(file)
  if (invalid) {
    showToast(invalid, 'error')
    return
  }

  uploadingEditionId.value = target.edition_id
  try {
    const result = await uploadEditionEbook(target.edition_id, file)
    showToast(`已上传「${result.ebook.filename}」`, 'success')
    await loadList({ silent: true })
  } catch (err) {
    showToast(errorMessageOf(err, '上传失败，请稍后重试'), 'error')
  } finally {
    uploadingEditionId.value = null
  }
}

/* ------------------------------ 删除文件 ------------------------------ */

const deleteTarget = ref<{ item: EbookCompletionItem; file: EbookItem } | null>(null)
const deleteOpen = computed(() => Boolean(deleteTarget.value))
const deleting = ref(false)
const deleteError = ref('')

function requestDelete(file: EbookItem, item: EbookCompletionItem): void {
  if (deleting.value) return
  deleteError.value = ''
  deleteTarget.value = { item, file }
}

function closeDelete(): void {
  if (deleting.value) return
  deleteTarget.value = null
  deleteError.value = ''
}

async function confirmDelete(): Promise<void> {
  const target = deleteTarget.value
  if (!target || deleting.value) return
  deleting.value = true
  deleteError.value = ''
  try {
    await deleteEbook(target.file.id)
    showToast('电子书已删除', 'success')
    deleteTarget.value = null
    await loadList({ silent: true })
  } catch (err) {
    deleteError.value = errorMessageOf(err, '删除失败，请稍后重试')
  } finally {
    deleting.value = false
  }
}

/* ------------------------------ 设置状态 ------------------------------ */

const statusTarget = ref<EbookCompletionItem | null>(null)
const statusOpen = computed(() => Boolean(statusTarget.value))
const statusDraft = ref<EbookStatusValue | ''>('')
const savingStatus = ref(false)
const statusError = ref('')

function targetHasFiles(target: EbookCompletionItem | null): boolean {
  return Boolean(target && target.files && target.files.length > 0)
}

function isStatusDisabled(value: EbookStatusValue): boolean {
  if (targetHasFiles(statusTarget.value)) return value !== 'have'
  return value === 'have'
}

function openStatus(item: EbookCompletionItem): void {
  const current = normalizeEbookStatus(item.ebook_status)
  statusDraft.value = item.files.length ? 'have' : current || 'missing'
  statusError.value = ''
  statusTarget.value = item
}

function closeStatus(): void {
  if (savingStatus.value) return
  statusTarget.value = null
  statusError.value = ''
}

const statusDirty = computed(() => {
  if (!statusTarget.value || !statusDraft.value) return false
  return statusDraft.value !== normalizeEbookStatus(statusTarget.value.ebook_status)
})

async function saveStatus(): Promise<void> {
  const target = statusTarget.value
  if (!target || savingStatus.value) return
  const next = statusDraft.value
  if (!next) {
    statusError.value = '请选择电子版状态'
    return
  }
  if (isStatusDisabled(next)) {
    statusError.value = target.files.length
      ? '已有电子书文件时状态只能为「已有电子版」；如需修改，请先删除全部文件'
      : '尚未上传文件，不能设为「已有电子版」；请先上传 PDF / EPUB'
    return
  }
  if (!statusDirty.value) {
    closeStatus()
    return
  }
  savingStatus.value = true
  statusError.value = ''
  try {
    await updateEbookStatus(target.edition_id, next)
    showToast('电子版状态已更新', 'success')
    statusTarget.value = null
    await loadList({ silent: true })
  } catch (err) {
    statusError.value = errorMessageOf(err, '状态更新失败，请稍后重试')
  } finally {
    savingStatus.value = false
  }
}

/* ------------------------------ 正版资源入口 ------------------------------ */

interface ResourceLink {
  label: string
  desc: string
  url: string
}

const resourceOpen = ref(false)
const resourceTarget = ref<EbookCompletionItem | null>(null)

const resourceTerm = computed(() => {
  const target = resourceTarget.value
  if (!target) return ''
  const author = (target.authors ?? []).find((item) => item?.name)?.name ?? ''
  return [target.title, author].filter(Boolean).join(' ')
})

const resourceLinks = computed<ResourceLink[]>(() => {
  const term = resourceTerm.value
  if (!term) {
    return [
      {
        label: '国家图书馆（国家数字图书馆）',
        desc: '馆藏检索、数字资源与电子借阅',
        url: 'https://www.nlc.cn/',
      },
      {
        label: '国家哲学社会科学文献中心',
        desc: '公开合法的学术文献与图书资源',
        url: 'https://www.ncpssd.cn/',
      },
      {
        label: '京东图书',
        desc: '正规电子书 / 纸质书销售平台',
        url: 'https://book.jd.com/',
      },
      {
        label: '当当',
        desc: '正规电子书 / 纸质书销售平台',
        url: 'https://www.dangdang.com/',
      },
      {
        label: '微信读书',
        desc: '正版电子书阅读平台',
        url: 'https://weread.qq.com/',
      },
      {
        label: '豆瓣读书',
        desc: '核对版次、出版社与出版信息',
        url: 'https://book.douban.com/',
      },
    ]
  }
  const q = encodeURIComponent(term)
  return [
    {
      label: '国家图书馆（国家数字图书馆）',
      desc: `检索馆藏与数字资源：${term}`,
      url: 'https://www.nlc.cn/',
    },
    {
      label: '国家哲学社会科学文献中心',
      desc: `检索公开合法的学术资源：${term}`,
      url: 'https://www.ncpssd.cn/',
    },
    {
      label: '京东图书',
      desc: `搜索「${term}」`,
      url: `https://search.jd.com/Search?keyword=${q}&enc=utf-8`,
    },
    {
      label: '当当',
      desc: `搜索「${term}」`,
      url: `https://search.dangdang.com/?key=${q}`,
    },
    {
      label: '微信读书',
      desc: `搜索「${term}」`,
      url: `https://weread.qq.com/web/search/global?keyword=${q}`,
    },
    {
      label: '豆瓣读书',
      desc: `搜索「${term}」核对版次信息`,
      url: `https://search.douban.com/book/subject_search?search_text=${q}`,
    },
  ]
})

function openResource(item?: EbookCompletionItem): void {
  resourceTarget.value = item ?? null
  resourceOpen.value = true
}

function closeResource(): void {
  resourceOpen.value = false
}

/* ------------------------------ 生命周期 ------------------------------ */

onMounted(() => {
  void loadList()
})

onBeforeUnmount(() => {
  requestSeq += 1
})
</script>

<template>
  <div class="page page--narrow ebooks-page">
    <PageHeader title="电子书补全" back fallback="/me">
      <template #right>
        <button
          type="button"
          class="icon-btn"
          :disabled="loading || refreshing"
          aria-label="刷新电子书补全清单"
          title="刷新"
          @click="loadList({ silent: items.length > 0 })"
        >
          <span v-if="refreshing" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="refresh" :size="20" />
        </button>
      </template>
    </PageHeader>

    <!-- 加载骨架 -->
    <div v-if="loading && !items.length" class="ebooks-skeleton" aria-hidden="true">
      <div class="skeleton" style="height: 86px; border-radius: 14px" />
      <div class="ebooks-skeleton__stats">
        <div v-for="n in 6" :key="n" class="skeleton" style="height: 74px; border-radius: 12px" />
      </div>
      <div v-for="n in 3" :key="`row-${n}`" class="skeleton" style="height: 152px; border-radius: 14px; margin-top: 10px" />
    </div>

    <!-- 错误态 -->
    <div v-else-if="error" class="empty ebooks-error">
      <span class="empty__icon"><Icon name="alert" :size="24" /></span>
      <p class="empty__title">电子书补全清单加载失败</p>
      <p class="empty__desc">{{ error }}</p>
      <div class="empty__actions">
        <button type="button" class="btn btn--primary btn--sm" @click="loadList()">
          <Icon name="refresh" :size="15" />重新加载
        </button>
      </div>
    </div>

    <template v-else>
      <!-- 概览 -->
      <section class="ebooks-summary" aria-label="电子书补全概览">
        <div class="ebooks-summary__main">
          <div class="ebooks-summary__head">
            <div>
              <p class="ebooks-summary__eyebrow">已有电子版</p>
              <p class="ebooks-summary__value">
                <strong class="mono">{{ counts.have }}</strong>
                <span class="ebooks-summary__total">/ {{ countsSum }} 种书目</span>
              </p>
            </div>
            <div class="ebooks-summary__percent">
              <span class="mono">{{ havePercent }}%</span>
              <span class="ebooks-summary__percent-label">补全率</span>
            </div>
          </div>
          <div
            class="ebooks-progress"
            role="progressbar"
            :aria-valuenow="counts.have"
            aria-valuemin="0"
            :aria-valuemax="countsSum"
            aria-label="已有电子版占比"
          >
            <i :style="{ width: `${havePercent}%` }" />
          </div>
          <p class="ebooks-summary__hint">
            补全清单按「重点图书 → 待补充 → 暂无 → 其他版本 → 已有 → 无需补充」排序；点击下方状态卡片即可筛选。
          </p>
        </div>
      </section>

      <!-- 状态计数卡（兼筛选） -->
      <div class="ebooks-stats" role="tablist" aria-label="按电子版状态筛选">
        <button
          v-for="option in filterOptions"
          :key="option.value"
          type="button"
          role="tab"
          class="ebook-stat"
          :class="[`is-tone-${option.tone}`, { 'is-active': filter === option.value }]"
          :aria-selected="filter === option.value"
          :aria-label="`${option.label}，${option.count} 种`"
          @click="selectFilter(option.value)"
        >
          <span class="ebook-stat__value mono">{{ option.count }}</span>
          <span class="ebook-stat__label">{{ option.short }}</span>
          <span class="ebook-stat__bar" aria-hidden="true" />
        </button>
      </div>

      <!-- 搜索 / 刷新 -->
      <div class="ebooks-tools">
        <div class="ebooks-search">
          <Icon name="search" :size="17" class="ebooks-search__icon" />
          <input
            v-model="keyword"
            type="search"
            class="form-input ebooks-search__input"
            placeholder="搜索书名 / 作者 / 位置"
            aria-label="搜索书名、作者或位置"
            autocomplete="off"
            enterkeyhint="search"
          />
          <button
            v-if="keyword"
            type="button"
            class="icon-btn icon-btn--sm ebooks-search__clear"
            aria-label="清除搜索"
            @click="clearKeyword"
          >
            <Icon name="close" :size="15" />
          </button>
        </div>
      </div>

      <!-- 列表头 -->
      <div class="ebooks-list-head">
        <div class="ebooks-list-head__left">
          <h2 class="ebooks-list-head__title">{{ filterLabel }}</h2>
          <span class="ebooks-list-head__count">
            {{ trimmedKeyword ? `搜索到 ${visibleItems.length} 本` : `共 ${total || items.length} 本` }}
          </span>
          <span v-if="refreshing" class="ebooks-list-head__refreshing">
            <span class="spinner spinner--sm" aria-hidden="true" />更新中
          </span>
        </div>
        <button
          v-if="hasActiveFilter"
          type="button"
          class="btn btn--ghost btn--xs ebooks-list-head__reset"
          @click="resetFilters"
        >
          <Icon name="close" :size="13" />清除筛选
        </button>
      </div>

      <!-- 全部为空 -->
      <div v-if="allEmpty" class="empty ebooks-empty">
        <span class="empty__icon"><Icon name="open" :size="24" /></span>
        <p class="empty__title">电子书补全清单为空</p>
        <p class="empty__desc">{{ emptyDesc }}</p>
        <div class="empty__actions">
          <RouterLink to="/" class="btn btn--primary btn--sm"><Icon name="lib" :size="15" />去书库</RouterLink>
          <button type="button" class="btn btn--outline btn--sm" @click="loadList()">
            <Icon name="refresh" :size="15" />刷新
          </button>
        </div>
      </div>

      <!-- 筛选 / 搜索无结果 -->
      <div v-else-if="filteredEmpty" class="empty ebooks-empty">
        <span class="empty__icon"><Icon name="search" :size="24" /></span>
        <p class="empty__title">{{ emptyTitle }}</p>
        <p class="empty__desc">{{ emptyDesc }}</p>
        <div class="empty__actions">
          <button type="button" class="btn btn--primary btn--sm" @click="resetFilters">查看全部书目</button>
          <button v-if="filter !== 'all' && keyword" type="button" class="btn btn--outline btn--sm" @click="clearKeyword">
            仅清除搜索
          </button>
        </div>
      </div>

      <!-- 书目列表 -->
      <div v-else class="ebooks-list" :class="{ 'is-refreshing': refreshing }">
        <article
          v-for="item in visibleItems"
          :key="item.edition_id"
          class="ebook-row"
          :aria-label="`${item.title}，${statusLabel(item.ebook_status)}`"
        >
          <div class="ebook-row__head">
            <RouterLink
              :to="`/books/${item.edition_id}`"
              class="ebook-row__cover"
              :aria-label="`查看《${item.title}》详情`"
            >
              <BookCover :book="coverBook(item)" small />
            </RouterLink>

            <div class="ebook-row__info">
              <div class="ebook-row__title-line">
                <RouterLink :to="`/books/${item.edition_id}`" class="ebook-row__title">
                  {{ item.title }}
                </RouterLink>
                <span v-if="item.key_flag" class="tag tag--warn ebook-row__key">
                  <Icon name="star" :size="11" :filled="true" />重点
                </span>
              </div>
              <p class="ebook-row__authors clamp-1">{{ formatAuthors(item.authors) }}</p>
              <div class="ebook-row__meta">
                <StatusPill
                  :label="statusLabel(item.ebook_status)"
                  :tone="ebookStatusTone(item.ebook_status)"
                  :dot="item.files.length > 0"
                />
                <span class="ebook-row__loc">
                  <Icon name="mapPin" :size="13" />
                  <span class="clamp-1">{{ locationText(item) }}</span>
                </span>
                <span v-if="item.files.length" class="ebook-row__filecount">
                  {{ item.files.length }} 个文件
                </span>
                <span v-if="item.updated_at" class="ebook-row__updated mono">
                  更新 {{ formatDateTime(item.updated_at) }}
                </span>
              </div>
            </div>

            <RouterLink
              :to="`/books/${item.edition_id}`"
              class="icon-btn icon-btn--sm ebook-row__goto"
              :aria-label="`查看《${item.title}》详情`"
              title="查看图书详情"
            >
              <Icon name="go" :size="16" />
            </RouterLink>
          </div>

          <!-- 文件列表 -->
          <ul v-if="item.files.length" class="ebook-row__files">
            <li v-for="file in item.files" :key="file.id" class="ebook-file-row">
              <span class="tag ebook-file-row__tag" :class="file.format === 'pdf' ? 'tag--green' : 'tag--outline'">
                {{ formatEbookKind(file.format) }}
              </span>
              <div class="ebook-file-row__main">
                <span class="ebook-file-row__name" :title="file.filename">{{ file.filename }}</span>
                <span class="ebook-file-row__meta">
                  <span class="mono">{{ formatFileSize(file.size_bytes) }}</span>
                  <span aria-hidden="true"> · </span>
                  <span>{{ file.uploaded_by_name || '上传人未知' }}</span>
                  <span aria-hidden="true"> · </span>
                  <span class="mono">{{ formatDateTime(file.created_at) }}</span>
                </span>
              </div>
              <div class="ebook-file-row__actions">
                <RouterLink :to="readerLink(file, item)" class="btn btn--soft btn--xs ebook-file-row__read">
                  <Icon name="open" :size="13" />在线阅读
                </RouterLink>
                <button
                  type="button"
                  class="icon-btn icon-btn--sm icon-btn--danger"
                  :disabled="deleting"
                  :aria-label="`删除文件 ${file.filename}`"
                  title="删除文件"
                  @click="requestDelete(file, item)"
                >
                  <Icon name="trash" :size="15" />
                </button>
              </div>
            </li>
          </ul>
          <div v-else class="ebook-row__nofile">
            <Icon name="info" :size="14" />
            <span>
              尚未上传电子书文件<template v-if="item.ebook_status === 'wanted'">，可先通过「正版资源」查找合法来源</template>。
            </span>
          </div>

          <!-- 行操作 -->
          <div class="ebook-row__actions">
            <button
              type="button"
              class="btn btn--outline btn--sm"
              :disabled="uploadingEditionId !== null"
              @click="pickUpload(item)"
            >
              <span
                v-if="uploadingEditionId === item.edition_id"
                class="spinner spinner--sm"
                aria-hidden="true"
              />
              <Icon v-else name="upload" :size="15" />
              {{ uploadingEditionId === item.edition_id ? '上传中…' : item.files.length ? '添加文件' : '上传 PDF / EPUB' }}
            </button>
            <button type="button" class="btn btn--outline btn--sm" :disabled="uploadingEditionId !== null" @click="openStatus(item)">
              <Icon name="tune" :size="15" />设置状态
            </button>
            <button type="button" class="btn btn--ghost btn--sm" @click="openResource(item)">
              <Icon name="external" :size="14" />正版资源
            </button>
          </div>
        </article>
      </div>

      <!-- 合法资源说明 -->
      <section class="ebooks-legal" aria-label="正版资源说明">
        <div class="ebooks-legal__icon" aria-hidden="true"><Icon name="shield" :size="18" /></div>
        <div class="ebooks-legal__body">
          <p class="ebooks-legal__title">正版资源说明</p>
          <p class="ebooks-legal__text">
            电子书仅用于工作室内部分享与研究。请通过出版社官网、正规电子书平台、图书馆电子借阅或机构采购等合法渠道获取正版资源；
            本系统不提供、不引导任何盗版下载。已上传的文件仅登录后可读，不会通过静态目录公开。
          </p>
          <button type="button" class="btn btn--soft btn--sm ebooks-legal__btn" @click="openResource()">
            <Icon name="external" :size="14" />查看合法获取途径
          </button>
        </div>
      </section>
    </template>

    <!-- 上传隐藏输入 -->
    <input
      ref="fileInputRef"
      type="file"
      class="sr-only"
      :accept="EBOOK_ACCEPT"
      tabindex="-1"
      aria-hidden="true"
      @change="onFileChange"
    />

    <!-- 删除确认 -->
    <BaseSheet
      :open="deleteOpen"
      title="删除电子书文件"
      :subtitle="deleteTarget ? deleteTarget.file.filename : ''"
      size="sm"
      :dismissible="!deleting"
      :close-on-overlay="!deleting"
      @close="closeDelete"
    >
      <div class="notice notice--warn">
        <Icon name="alert" :size="16" class="notice__icon" />
        <div class="notice__body">
          <template v-if="deleteTarget">
            将删除《{{ deleteTarget.item.title }}》的电子书文件「{{ deleteTarget.file.filename }}」，删除后不可恢复。
            若该书目没有其他文件且状态为「已有电子版」，状态会自动改为「暂无电子版」。
          </template>
        </div>
      </div>
      <div v-if="deleteError" class="form-error" role="alert" style="margin-top: 12px">
        <Icon name="alert" :size="15" class="form-error__icon" />
        <span>{{ deleteError }}</span>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="deleting" @click="closeDelete">取消</button>
        <button type="button" class="btn btn--danger" :disabled="deleting" @click="confirmDelete">
          <span v-if="deleting" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="trash" :size="15" />
          {{ deleting ? '删除中…' : '确认删除' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 状态设置 -->
    <BaseSheet
      :open="statusOpen"
      title="设置电子版状态"
      :subtitle="statusTarget ? `《${statusTarget.title}》` : ''"
      size="md"
      :dismissible="!savingStatus"
      :close-on-overlay="!savingStatus"
      @close="closeStatus"
    >
      <div class="notice notice--mist" style="margin-bottom: 12px">
        <Icon name="info" :size="16" class="notice__icon" />
        <div class="notice__body">
          <template v-if="targetHasFiles(statusTarget)">
            该书目已有 {{ statusTarget?.files.length }} 个电子书文件，状态只能保持为「已有电子版」。如需改为其他状态，请先删除全部文件。
          </template>
          <template v-else>
            尚未上传电子书文件，不能设为「已有电子版」；上传 PDF / EPUB 后会自动设为「已有电子版」。
          </template>
        </div>
      </div>

      <div class="status-options" role="radiogroup" aria-label="电子版状态">
        <button
          v-for="option in EBOOK_STATUS_OPTIONS"
          :key="option.value"
          type="button"
          role="radio"
          class="status-option"
          :class="{ 'is-active': statusDraft === option.value, 'is-disabled': isStatusDisabled(option.value) }"
          :aria-checked="statusDraft === option.value"
          :disabled="isStatusDisabled(option.value) || savingStatus"
          @click="statusDraft = option.value"
        >
          <span class="status-option__radio" aria-hidden="true">
            <Icon v-if="statusDraft === option.value" name="check" :size="12" :stroke-width="2.4" />
          </span>
          <span class="status-option__text">
            <span class="status-option__label">
              {{ option.label }}
              <span v-if="isStatusDisabled(option.value)" class="tag tag--outline">当前不可选</span>
            </span>
            <span class="status-option__desc">{{ option.desc }}</span>
          </span>
        </button>
      </div>

      <div v-if="statusError" class="form-error" role="alert" style="margin-top: 12px">
        <Icon name="alert" :size="15" class="form-error__icon" />
        <span>{{ statusError }}</span>
      </div>

      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="savingStatus" @click="closeStatus">取消</button>
        <button
          type="button"
          class="btn btn--primary"
          :disabled="savingStatus || !statusDraft || !statusDirty"
          @click="saveStatus"
        >
          <span v-if="savingStatus" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="check" :size="15" />
          {{ savingStatus ? '保存中…' : '保存状态' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 正版资源入口 -->
    <BaseSheet
      :open="resourceOpen"
      title="查找正版资源"
      :subtitle="resourceTarget ? `《${resourceTarget.title}》· 仅提供公开合法的获取途径` : '仅提供公开合法的获取途径，不引导盗版'"
      size="md"
      @close="closeResource"
    >
      <div class="notice notice--green">
        <Icon name="shield" :size="16" class="notice__icon" />
        <div class="notice__body">
          <strong>不引导盗版</strong>：以下均为公开合法的检索 / 购买 / 借阅入口。请优先通过出版社官网、正规电子书平台、图书馆电子借阅或单位机构采购获取正版电子资源；
          不下载、不传播来源不明的文件。
        </div>
      </div>

      <ul class="resource-list">
        <li v-for="link in resourceLinks" :key="link.url" class="resource-item">
          <a :href="link.url" target="_blank" rel="noopener noreferrer" class="resource-link">
            <span class="resource-link__main">
              <span class="resource-link__label">{{ link.label }}</span>
              <span class="resource-link__desc">{{ link.desc }}</span>
            </span>
            <Icon name="external" :size="15" class="resource-link__icon" />
          </a>
        </li>
      </ul>

      <p class="hint resource-hint">
        提示：出版社官网通常提供正版电子书或样章；单位图书馆 / 机构采购可联系管理员。若仅需核对版次信息，可通过豆瓣读书或国家图书馆书目检索确认。
        馆内已有实体书时，建议优先阅读纸质书。
      </p>

      <template #footer>
        <button type="button" class="btn btn--outline" @click="closeResource">关闭</button>
      </template>
    </BaseSheet>
  </div>
</template>

<style scoped>
.ebooks-page {
  padding-bottom: 36px;
}

/* 概览 */
.ebooks-summary {
  border-radius: 16px;
  border: 1px solid var(--color-line);
  background: linear-gradient(160deg, #f3faf6 0%, #ffffff 62%);
  padding: 15px 16px 13px;
}

.ebooks-summary__head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: 12px;
}

.ebooks-summary__eyebrow {
  font-size: 12px;
  font-weight: 600;
  color: var(--color-green);
  letter-spacing: 0.3px;
}

.ebooks-summary__value {
  display: flex;
  align-items: baseline;
  gap: 7px;
  margin-top: 2px;
  line-height: 1.2;
}

.ebooks-summary__value strong {
  font-size: 28px;
  font-weight: 750;
  color: var(--color-ink);
  letter-spacing: -0.4px;
}

.ebooks-summary__total {
  font-size: 12.5px;
  color: var(--color-muted);
}

.ebooks-summary__percent {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  line-height: 1.25;
}

.ebooks-summary__percent .mono {
  font-size: 19px;
  font-weight: 700;
  color: var(--color-green);
}

.ebooks-summary__percent-label {
  font-size: 11px;
  color: var(--color-muted);
}

.ebooks-progress {
  height: 7px;
  margin-top: 11px;
  border-radius: 4px;
  background: #e4eee9;
  overflow: hidden;
}

.ebooks-progress > i {
  display: block;
  height: 100%;
  border-radius: inherit;
  background: linear-gradient(90deg, #0b8a60, var(--color-green));
  transition: width 0.32s ease;
}

.ebooks-summary__hint {
  margin-top: 8px;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--color-muted);
}

/* 状态计数卡 */
.ebooks-stats {
  display: flex;
  gap: 8px;
  margin: 12px -2px 0;
  padding: 2px 2px 4px;
  overflow-x: auto;
  scrollbar-width: none;
  -webkit-overflow-scrolling: touch;
}

.ebooks-stats::-webkit-scrollbar {
  display: none;
}

.ebook-stat {
  position: relative;
  flex: 1 0 82px;
  min-width: 82px;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 1px;
  min-height: 68px;
  padding: 9px 10px 8px;
  border-radius: 12px;
  border: 1px solid var(--color-line);
  background: #fff;
  text-align: left;
  overflow: hidden;
  transition: border-color 0.16s ease, background 0.16s ease, box-shadow 0.16s ease;
}

.ebook-stat:hover {
  border-color: #cbd5d0;
  background: #fbfcfb;
}

.ebook-stat__value {
  font-size: 21px;
  font-weight: 700;
  line-height: 1.25;
  color: var(--color-ink);
  letter-spacing: -0.2px;
}

.ebook-stat__label {
  font-size: 12px;
  font-weight: 550;
  color: var(--color-muted);
  line-height: 1.4;
  white-space: nowrap;
}

.ebook-stat__bar {
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 3px;
  background: transparent;
  transition: background 0.16s ease;
}

.ebook-stat.is-tone-green .ebook-stat__bar {
  background: rgba(9, 115, 79, 0.16);
}
.ebook-stat.is-tone-warn .ebook-stat__bar {
  background: rgba(138, 90, 0, 0.15);
}
.ebook-stat.is-tone-muted .ebook-stat__bar {
  background: rgba(104, 113, 109, 0.13);
}
.ebook-stat.is-tone-ink .ebook-stat__bar {
  background: rgba(57, 65, 61, 0.13);
}

.ebook-stat.is-active {
  border-color: rgba(9, 115, 79, 0.46);
  background: var(--color-green-soft);
  box-shadow: 0 2px 8px rgba(9, 115, 79, 0.08);
}

.ebook-stat.is-active .ebook-stat__value,
.ebook-stat.is-active .ebook-stat__label {
  color: var(--color-green);
}

.ebook-stat.is-active .ebook-stat__bar {
  background: var(--color-green);
}

/* 搜索 */
.ebooks-tools {
  margin-top: 12px;
}

.ebooks-search {
  position: relative;
  display: flex;
  align-items: center;
}

.ebooks-search__icon {
  position: absolute;
  left: 12px;
  color: #8e9993;
  pointer-events: none;
}

.ebooks-search__input {
  padding-left: 37px;
  padding-right: 42px;
  background: var(--color-mist);
  border-color: transparent;
  border-radius: 11px;
}

.ebooks-search__input:hover {
  border-color: transparent;
  background: #eef1f0;
}

.ebooks-search__input:focus {
  background: #fff;
  border-color: var(--color-green);
}

.ebooks-search__input::-webkit-search-cancel-button {
  display: none;
}

.ebooks-search__clear {
  position: absolute;
  right: 4px;
  color: var(--color-muted);
}

/* 列表头 */
.ebooks-list-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-height: 40px;
  margin-top: 10px;
}

.ebooks-list-head__left {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px 8px;
  min-width: 0;
}

.ebooks-list-head__title {
  font-size: 15px;
  font-weight: 700;
  line-height: 1.4;
}

.ebooks-list-head__count {
  font-size: 12px;
  color: var(--color-muted);
}

.ebooks-list-head__refreshing {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11.5px;
  color: var(--color-muted);
}

.ebooks-list-head__reset {
  flex-shrink: 0;
}

/* 列表 */
.ebooks-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  transition: opacity 0.16s ease;
}

.ebooks-list.is-refreshing {
  opacity: 0.62;
  pointer-events: none;
}

.ebook-row {
  background: #fff;
  border: 1px solid var(--color-line);
  border-radius: 14px;
  padding: 12px 12px 11px;
  transition: border-color 0.16s ease, box-shadow 0.16s ease;
}

.ebook-row:hover {
  border-color: #d7dfdb;
  box-shadow: 0 4px 16px rgba(20, 41, 28, 0.05);
}

.ebook-row__head {
  display: flex;
  align-items: flex-start;
  gap: 11px;
}

.ebook-row__cover {
  flex-shrink: 0;
  display: block;
  width: 38px;
  border-radius: 3px;
}

.ebook-row__cover :deep(.book-cover) {
  width: 38px;
}

.ebook-row__info {
  flex: 1;
  min-width: 0;
}

.ebook-row__title-line {
  display: flex;
  align-items: flex-start;
  flex-wrap: wrap;
  gap: 5px 6px;
}

.ebook-row__title {
  font-size: 15px;
  font-weight: 650;
  line-height: 1.42;
  color: var(--color-ink);
  word-break: break-word;
  overflow-wrap: anywhere;
  transition: color 0.16s ease;
}

.ebook-row__title:hover {
  color: var(--color-green);
}

.ebook-row__key {
  margin-top: 2px;
  flex-shrink: 0;
}

.ebook-row__authors {
  margin-top: 2px;
  font-size: 12.5px;
  line-height: 1.5;
  color: var(--color-muted);
}

.ebook-row__meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px 8px;
  margin-top: 6px;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--color-muted);
}

.ebook-row__loc {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  min-width: 0;
  max-width: 100%;
}

.ebook-row__loc .icon {
  color: #8e9993;
}

.ebook-row__filecount {
  color: #4c5752;
}

.ebook-row__updated {
  font-size: 11px;
  color: #98a19c;
}

.ebook-row__goto {
  color: #9aa39e;
  margin: -6px -6px 0 0;
}

/* 文件行 */
.ebook-row__files {
  margin-top: 10px;
  border-top: 1px dashed var(--color-line);
  padding-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.ebook-file-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 40px;
  padding: 4px 0;
}

.ebook-file-row__tag {
  flex-shrink: 0;
  min-width: 38px;
  justify-content: center;
  font-family: var(--font-mono);
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.3px;
}

.ebook-file-row__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.ebook-file-row__name {
  font-size: 13px;
  font-weight: 550;
  line-height: 1.45;
  color: var(--color-ink);
  word-break: break-word;
  overflow-wrap: anywhere;
}

.ebook-file-row__meta {
  font-size: 11px;
  line-height: 1.45;
  color: var(--color-muted);
  word-break: break-word;
}

.ebook-file-row__actions {
  display: flex;
  align-items: center;
  gap: 2px;
  flex-shrink: 0;
}

.ebook-file-row__read {
  min-height: 32px;
  padding: 0 9px;
  font-size: 12px;
  white-space: nowrap;
}

.ebook-row__nofile {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin-top: 9px;
  padding: 8px 10px;
  border-radius: 9px;
  background: var(--color-mist);
  font-size: 12px;
  line-height: 1.55;
  color: var(--color-muted);
}

.ebook-row__nofile .icon {
  margin-top: 1px;
  flex-shrink: 0;
}

/* 行操作 */
.ebook-row__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}

.ebook-row__actions .btn {
  min-height: 36px;
}

.ebook-row__actions .btn--ghost {
  margin-left: auto;
}

/* 合法说明 */
.ebooks-legal {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-top: 16px;
  padding: 13px 14px;
  border-radius: 13px;
  background: var(--color-mist);
}

.ebooks-legal__icon {
  width: 34px;
  height: 34px;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  background: #fff;
  color: var(--color-green);
}

.ebooks-legal__body {
  flex: 1;
  min-width: 0;
}

.ebooks-legal__title {
  font-size: 13px;
  font-weight: 650;
  color: var(--color-ink);
  line-height: 1.5;
}

.ebooks-legal__text {
  margin-top: 3px;
  font-size: 12px;
  line-height: 1.65;
  color: var(--color-muted);
}

.ebooks-legal__btn {
  margin-top: 9px;
}

/* 骨架 */
.ebooks-skeleton__stats {
  display: flex;
  gap: 8px;
  margin-top: 12px;
}

.ebooks-skeleton__stats > * {
  flex: 1;
}

.ebooks-error,
.ebooks-empty {
  padding-top: 42px;
}

/* 正版资源弹层 */
.resource-list {
  margin-top: 12px;
  border-top: 1px solid var(--color-line);
}

.resource-item {
  border-bottom: 1px solid var(--color-line);
}

.resource-link {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: 54px;
  padding: 9px 2px;
  transition: background 0.16s ease;
}

.resource-link:hover {
  background: #fbfcfb;
}

.resource-link__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.resource-link__label {
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.45;
  color: var(--color-green);
}

.resource-link__desc {
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--color-muted);
  word-break: break-word;
}

.resource-link__icon {
  color: #9aa39e;
  flex-shrink: 0;
}

.resource-hint {
  margin-top: 12px;
}

@media (min-width: 768px) {
  .ebooks-stats {
    overflow-x: visible;
  }

  .ebook-stat {
    flex: 1 1 0;
    min-width: 0;
    min-height: 74px;
    padding: 11px 13px;
  }

  .ebook-stat__value {
    font-size: 23px;
  }

  .ebook-row {
    padding: 14px 16px 13px;
  }

  .ebook-row__cover,
  .ebook-row__cover :deep(.book-cover) {
    width: 44px;
  }

  .ebook-row__title {
    font-size: 15.5px;
  }

  .ebook-row__goto {
    margin-top: -4px;
  }
}

@media (max-width: 560px) {
  .ebook-file-row {
    flex-wrap: wrap;
    align-items: flex-start;
  }

  .ebook-file-row__main {
    flex: 1 1 calc(100% - 50px);
  }

  .ebook-file-row__actions {
    width: 100%;
    padding-left: 46px;
    justify-content: flex-start;
  }

  .ebook-row__actions .btn {
    flex: 1 1 auto;
  }

  .ebook-row__actions .btn--ghost {
    margin-left: 0;
  }

  .ebooks-legal {
    padding: 12px;
  }
}

/* 状态选项与面板保持一致（范围内复用） */
.status-options {
  display: flex;
  flex-direction: column;
  gap: 7px;
}

.status-option {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  width: 100%;
  padding: 10px 11px;
  border-radius: 11px;
  border: 1px solid var(--color-line);
  background: #fff;
  text-align: left;
  transition: border-color 0.16s ease, background 0.16s ease, opacity 0.16s ease;
}

.status-option:hover:not(:disabled) {
  border-color: #c7d2cd;
  background: #fbfcfb;
}

.status-option.is-active {
  border-color: rgba(9, 115, 79, 0.42);
  background: var(--color-green-soft);
}

.status-option.is-disabled {
  opacity: 0.56;
  cursor: not-allowed;
  background: var(--color-mist);
}

.status-option__radio {
  width: 18px;
  height: 18px;
  flex-shrink: 0;
  margin-top: 1px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  border: 1.5px solid #c3cbc6;
  color: #fff;
  background: #fff;
  transition: background 0.16s ease, border-color 0.16s ease;
}

.status-option.is-active .status-option__radio {
  background: var(--color-green);
  border-color: var(--color-green);
}

.status-option__text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1;
}

.status-option__label {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 13.5px;
  font-weight: 650;
  line-height: 1.45;
  color: var(--color-ink);
}

.status-option__desc {
  font-size: 12px;
  line-height: 1.55;
  color: var(--color-muted);
}
</style>
