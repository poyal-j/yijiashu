<script setup lang="ts">
/**
 * 数据导入与导出（V1.0 补齐，Me → 数据导入与导出）：
 * - 导出全部藏书（Excel/CSV）；
 * - 导入向导：下载模板 → 选择文件与默认层位 → 预览校验 → 确认导入 → 结果与错误行 CSV 下载。
 * 按当前搜索/筛选导出请使用书库右上角「导出」。
 */
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import BaseSheet from '../components/BaseSheet.vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import {
  commitImport,
  downloadImportTemplate,
  exportEditions,
  getShelves,
  previewImport,
} from '../api'
import { showToast } from '../toast'
import type {
  Author,
  ExportFormat,
  ImportCommitResponse,
  ImportErrorRow,
  ImportPreviewResponse,
  ImportPreviewRow,
  Shelf,
} from '../types'
import { formatAuthors, triggerDownload } from '../utils'

const MAX_FILE_BYTES = 5 * 1024 * 1024
const DISPLAY_ROWS = 100

/* ------------------------------ 通用 ------------------------------ */

function errorMessageOf(err: unknown, fallback = '操作失败，请稍后重试'): string {
  if (err instanceof Error && err.message) return err.message
  return fallback
}

function formatSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined) return '—'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

function csvStamp(): string {
  const now = new Date()
  const p = (value: number): string => String(value).padStart(2, '0')
  return `${now.getFullYear()}${p(now.getMonth() + 1)}${p(now.getDate())}-${p(now.getHours())}${p(now.getMinutes())}`
}

/* ------------------------------ 导出全部 ------------------------------ */

const exporting = ref<ExportFormat | ''>('')
const exportError = ref('')

async function doExport(format: ExportFormat): Promise<void> {
  if (exporting.value) return
  exporting.value = format
  exportError.value = ''
  try {
    const { blob, filename } = await exportEditions(format)
    triggerDownload(blob, filename)
    showToast(`已开始下载${format === 'xlsx' ? ' Excel' : ' CSV'} 藏书清单`, 'success')
  } catch (err) {
    exportError.value = errorMessageOf(err, '导出失败，请稍后重试')
  } finally {
    exporting.value = ''
  }
}

/* ------------------------------ 下载模板 ------------------------------ */

const downloadingTemplate = ref(false)

async function downloadTemplate(): Promise<void> {
  if (downloadingTemplate.value) return
  downloadingTemplate.value = true
  exportError.value = ''
  try {
    const { blob, filename } = await downloadImportTemplate()
    triggerDownload(blob, filename)
    showToast('导入模板已开始下载', 'success')
  } catch (err) {
    exportError.value = errorMessageOf(err, '模板下载失败，请稍后重试')
  } finally {
    downloadingTemplate.value = false
  }
}

/* ------------------------------ 层位（默认层位） ------------------------------ */

const shelves = ref<Shelf[]>([])
const shelvesLoading = ref(false)
const shelvesError = ref('')
const defaultShelf = ref('')

const levelOptions = computed(() => {
  const list: { code: string; label: string }[] = []
  for (const shelf of shelves.value) {
    for (const level of shelf.levels ?? []) {
      list.push({
        code: level.code,
        label: `${level.code} · ${shelf.code} 架第 ${level.level_no} 层（${level.book_count ?? 0} 册）`,
      })
    }
  }
  return list.sort((a, b) => a.code.localeCompare(b.code))
})

async function loadShelves(): Promise<void> {
  shelvesLoading.value = true
  shelvesError.value = ''
  try {
    const response = await getShelves()
    shelves.value = response.items ?? []
    if (defaultShelf.value && !levelOptions.value.some((item) => item.code === defaultShelf.value)) {
      defaultShelf.value = ''
    }
  } catch (err) {
    shelvesError.value = errorMessageOf(err, '层位列表加载失败；仍可导入行内已填写架位的数据')
  } finally {
    shelvesLoading.value = false
  }
}

/* ------------------------------ 选择文件 ------------------------------ */

const fileInput = ref<HTMLInputElement | null>(null)
const file = ref<File | null>(null)
const fileError = ref('')

const preview = ref<ImportPreviewResponse | null>(null)
const previewing = ref(false)
const previewError = ref('')

const commitConfirmOpen = ref(false)
const committing = ref(false)
const commitError = ref('')
const commitResult = ref<ImportCommitResponse | null>(null)
const resultEl = ref<HTMLElement | null>(null)

const errorDownloading = ref(false)

function resetImportResult(): void {
  commitResult.value = null
  committing.value = false
  commitError.value = ''
  commitConfirmOpen.value = false
}

function clearFile(): void {
  file.value = null
  fileError.value = ''
  preview.value = null
  previewError.value = ''
  resetImportResult()
  if (fileInput.value) fileInput.value.value = ''
}

function onFileChange(event: Event): void {
  const input = event.target as HTMLInputElement
  const picked = input.files?.[0] ?? null
  fileError.value = ''
  previewError.value = ''
  preview.value = null
  resetImportResult()
  if (!picked) {
    file.value = null
    return
  }
  const lower = picked.name.toLowerCase()
  if (!lower.endsWith('.xlsx') && !lower.endsWith('.csv')) {
    file.value = null
    fileError.value = '仅支持 .xlsx 或 .csv 文件，请重新选择'
    input.value = ''
    return
  }
  if (picked.size > MAX_FILE_BYTES) {
    file.value = null
    fileError.value = `文件大小为 ${formatSize(picked.size)}，超过 5MB 限制；请拆分后分批导入`
    input.value = ''
    return
  }
  file.value = picked
}

watch(defaultShelf, () => {
  // 默认层位变更后需要重新预览（行内架位优先，不受默认层位影响）
  if (preview.value) {
    preview.value = null
    previewError.value = ''
  }
})

/* ------------------------------ 预览校验 ------------------------------ */

const previewRows = computed(() => (preview.value?.rows ?? []).slice(0, DISPLAY_ROWS))
const previewErrorList = computed<ImportErrorRow[]>(() => preview.value?.errors ?? [])

const previewCanCommit = computed(() => Boolean(preview.value && preview.value.valid_rows > 0))
const commitErrors = computed<ImportErrorRow[]>(() => commitResult.value?.errors ?? [])
const commitResults = computed(() => commitResult.value?.results ?? [])
const commitSummary = computed(() => commitResult.value?.summary ?? {})

const ACTION_LABELS: Record<string, string> = {
  created: '新建书目',
  appended_copies: '追加复本',
  manual_created: '无 ISBN 手动入库',
}

function actionLabel(action: string | null | undefined): string {
  if (!action) return '—'
  return ACTION_LABELS[action] ?? action
}

function rowAuthors(row: ImportPreviewRow): string {
  if (row.authors_text) return row.authors_text || '—'
  const authors = row.authors
  if (Array.isArray(authors)) {
    if (!authors.length) return '—'
    if (typeof authors[0] === 'string') return (authors as string[]).join('、')
    return formatAuthors(authors as Author[])
  }
  return authors || '—'
}

async function doPreview(): Promise<void> {
  if (!file.value || previewing.value) return
  previewing.value = true
  previewError.value = ''
  resetImportResult()
  try {
    preview.value = await previewImport(file.value, defaultShelf.value || undefined)
  } catch (err) {
    preview.value = null
    previewError.value = errorMessageOf(err, '预览失败，请检查文件格式与内容后重试')
  } finally {
    previewing.value = false
  }
}

/* ------------------------------ 确认导入 ------------------------------ */

function openCommit(): void {
  if (!preview.value || !file.value || !previewCanCommit.value) return
  commitError.value = ''
  commitConfirmOpen.value = true
}

function closeCommit(): void {
  if (committing.value) return
  commitConfirmOpen.value = false
}

async function doCommit(): Promise<void> {
  if (!file.value || committing.value) return
  committing.value = true
  commitError.value = ''
  const fileName = file.value.name
  try {
    const result = await commitImport(file.value, defaultShelf.value || undefined)
    commitResult.value = result
    commitConfirmOpen.value = false
    preview.value = null
    previewError.value = ''
    commitError.value = ''
    showToast(`导入完成：成功 ${result.summary?.success_rows ?? 0} 行`, 'success')
    await nextTick()
    resultEl.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  } catch (err) {
    commitError.value = errorMessageOf(err, `导入「${fileName}」失败，请稍后重试`)
  } finally {
    committing.value = false
  }
}

function resetForNext(): void {
  clearFile()
  void nextTick(() => {
    fileInput.value?.focus()
  })
}

/* ------------------------------ 错误行 CSV ------------------------------ */

function errorMessageOfRow(err: ImportErrorRow): string {
  const message = err.message?.trim()
  if (message) return message
  if (err.messages?.length) return err.messages.join('；')
  if (err.errors?.length) return err.errors.join('；')
  return '校验失败'
}

function errorRawOf(err: ImportErrorRow): string {
  if (!err.raw || typeof err.raw !== 'object') return ''
  try {
    return JSON.stringify(err.raw)
  } catch {
    return ''
  }
}

function buildErrorsCsv(errors: ImportErrorRow[]): string {
  const header = ['行号', 'ISBN', '书名', '架位', '错误原因', '原始字段']
  const escape = (value: unknown): string => {
    const text = String(value ?? '')
    return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
  }
  const lines = errors.map((err) =>
    [
      err.row_number ?? '',
      err.isbn ?? '',
      err.title ?? '',
      err.shelf_level_code ?? '',
      errorMessageOfRow(err),
      errorRawOf(err),
    ]
      .map(escape)
      .join(','),
  )
  return `\uFEFF${[header.join(','), ...lines].join('\r\n')}\r\n`
}

function downloadErrors(errors: ImportErrorRow[], source: 'preview' | 'commit'): void {
  if (!errors.length || errorDownloading.value) return
  errorDownloading.value = true
  try {
    const blob = new Blob([buildErrorsCsv(errors)], { type: 'text/csv;charset=utf-8' })
    triggerDownload(blob, `导入错误行-${source === 'preview' ? '预览' : '结果'}-${csvStamp()}.csv`)
    showToast('错误行 CSV 已开始下载', 'success')
  } catch (err) {
    previewError.value = errorMessageOf(err, '错误行 CSV 生成失败，请重试')
  } finally {
    errorDownloading.value = false
  }
}

onMounted(() => {
  void loadShelves()
})
</script>

<template>
  <div class="page page--narrow data-page">
    <PageHeader title="数据导入与导出" back fallback="/me" />

    <p class="data-intro">
      批量导入藏书（Excel / CSV）并导出完整藏书清单。写操作全部由服务端校验并记录操作记录；导入采用「先预览、后确认」，错误行不会落库。
    </p>

    <!-- 导出全部 -->
    <section class="data-card" aria-label="导出藏书清单">
      <div class="data-card__head">
        <span class="data-card__icon"><Icon name="download" :size="19" /></span>
        <div class="data-card__head-text">
          <h2 class="data-card__title">导出全部藏书</h2>
          <p class="data-card__desc">
            导出当前书库全部书目与实体册汇总，可选 Excel 或 CSV（UTF-8 BOM）。如需按搜索词/筛选条件导出，请到书库右上角「导出」。
          </p>
        </div>
      </div>
      <div class="data-actions">
        <button type="button" class="btn btn--primary btn--sm" :disabled="Boolean(exporting)" @click="doExport('xlsx')">
          <span v-if="exporting === 'xlsx'" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          <Icon v-else name="file" :size="15" />
          {{ exporting === 'xlsx' ? '导出中…' : '导出 Excel' }}
        </button>
        <button type="button" class="btn btn--outline btn--sm" :disabled="Boolean(exporting)" @click="doExport('csv')">
          <span v-if="exporting === 'csv'" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="file" :size="15" />
          {{ exporting === 'csv' ? '导出中…' : '导出 CSV' }}
        </button>
        <RouterLink to="/" class="btn btn--ghost btn--sm">
          <Icon name="lib" :size="15" />去书库按筛选导出<Icon name="go" :size="12" />
        </RouterLink>
      </div>
      <p v-if="exportError" class="form-error" role="alert">
        <Icon name="alert" :size="14" class="form-error__icon" /><span>{{ exportError }}</span>
      </p>
      <p class="hint">
        导出列：书名、副标题、作者、ISBN、版次、出版社、出版日期、装帧、页数、定价、分类、标签、架位、层内顺序、收藏状态、重点、电子版状态、复本总数、在架册数、已卖出册数、分册标签、最近更新时间。不包含电子书文件本体。
      </p>
    </section>

    <!-- 导入向导 -->
    <section class="data-card" aria-label="批量导入向导">
      <div class="data-card__head">
        <span class="data-card__icon"><Icon name="upload" :size="19" /></span>
        <div class="data-card__head-text">
          <h2 class="data-card__title">批量导入藏书</h2>
          <p class="data-card__desc">
            支持 .xlsx / .csv（UTF-8、UTF-8 BOM、GB18030），文件不超过 5MB、不超过 2000 行。重复 ISBN 会追加复本而不是静默去重；新 ISBN 会自动创建书目并排队查询资料（计入首次建库预算，估算）。
          </p>
        </div>
      </div>

      <!-- 1. 模板 -->
      <div class="data-step">
        <span class="data-step__no">1</span>
        <div class="data-step__body">
          <h3 class="data-step__title">下载模板并填写</h3>
          <p class="data-step__desc">
            模板包含列：ISBN、书名、作者、出版社、出版日期、版次、架位、层内顺序、分册标签、复本数量、备注、分类、标签，并附带「填写说明」。每行至少填写 ISBN 或书名；架位可留空，由下方默认层位兜底。
          </p>
          <button
            type="button"
            class="btn btn--outline btn--sm"
            :disabled="downloadingTemplate"
            @click="downloadTemplate"
          >
            <span v-if="downloadingTemplate" class="spinner spinner--sm" aria-hidden="true" />
            <Icon v-else name="download" :size="15" />
            {{ downloadingTemplate ? '下载中…' : '下载 Excel 模板' }}
          </button>
        </div>
      </div>

      <!-- 2. 文件与默认层位 -->
      <div class="data-step">
        <span class="data-step__no">2</span>
        <div class="data-step__body">
          <h3 class="data-step__title">选择文件与默认层位</h3>
          <div class="data-file">
            <input
              id="data-import-file"
              ref="fileInput"
              class="data-file__input"
              type="file"
              accept=".xlsx,.csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,text/csv"
              :disabled="previewing || committing"
              @change="onFileChange"
            />
            <label for="data-import-file" class="btn btn--outline btn--sm data-file__pick">
              <Icon name="upload" :size="15" />{{ file ? '更换文件' : '选择 Excel / CSV 文件' }}
            </label>
            <div v-if="file" class="data-file__picked">
              <span class="data-file__name">
                <Icon name="file" :size="14" />
                <span>{{ file.name }}</span>
                <span class="data-file__size">{{ formatSize(file.size) }}</span>
              </span>
              <button
                type="button"
                class="btn btn--ghost btn--xs"
                :disabled="previewing || committing"
                @click="clearFile"
              >
                移除
              </button>
            </div>
            <p v-else class="data-file__empty">尚未选择文件；支持 .xlsx / .csv，单个文件 ≤ 5MB。</p>
          </div>
          <p v-if="fileError" class="form-error" role="alert">
            <Icon name="alert" :size="14" class="form-error__icon" /><span>{{ fileError }}</span>
          </p>

          <label class="form-field data-default-level">
            <span class="form-label">
              默认层位 <span class="form-label__opt">选填；行内「架位」优先</span>
            </span>
            <select v-model="defaultShelf" class="form-select" :disabled="shelvesLoading || previewing || committing">
              <option value="">不指定默认层位（使用行内「架位」；行内为空时该行报错）</option>
              <option v-for="level in levelOptions" :key="level.code" :value="level.code">{{ level.label }}</option>
            </select>
            <span class="hint">
              若表格行内填写了「架位」则优先使用行内架位；未填写时使用此处默认层位。示例：行内留空 + 默认层位 A02 → 导入到 A02 末尾。
            </span>
            <span v-if="shelvesError" class="data-inline-error">
              {{ shelvesError }}
              <button type="button" class="btn btn--ghost btn--xs" @click="loadShelves">重试</button>
            </span>
          </label>
        </div>
      </div>

      <!-- 3. 预览 -->
      <div class="data-step">
        <span class="data-step__no">3</span>
        <div class="data-step__body">
          <h3 class="data-step__title">预览校验（不落库）</h3>
          <p class="data-step__desc">
            先上传文件做逐行校验：检查 ISBN/书名、架位是否存在、复本数量、分类等；预览不会写入任何数据。确认无误后再执行导入。
          </p>
          <div class="data-actions">
            <button
              type="button"
              class="btn btn--primary btn--sm"
              :disabled="!file || previewing || committing"
              @click="doPreview"
            >
              <span v-if="previewing" class="spinner spinner--light spinner--sm" aria-hidden="true" />
              <Icon v-else name="shield" :size="15" />
              {{ previewing ? '校验中…' : '预览校验' }}
            </button>
            <span v-if="!file" class="hint">请先选择文件</span>
          </div>
          <p v-if="previewError" class="form-error" role="alert">
            <Icon name="alert" :size="14" class="form-error__icon" /><span>{{ previewError }}</span>
          </p>

          <!-- 预览结果 -->
          <div v-if="preview" class="data-preview" data-import-preview>
            <div class="data-stats">
              <div class="data-stat">
                <span class="data-stat__num">{{ preview.total_rows }}</span>
                <span class="data-stat__label">总行数</span>
              </div>
              <div class="data-stat data-stat--ok">
                <span class="data-stat__num">{{ preview.valid_rows }}</span>
                <span class="data-stat__label">通过校验</span>
              </div>
              <div class="data-stat" :class="{ 'data-stat--bad': preview.error_count > 0 }">
                <span class="data-stat__num">{{ preview.error_count }}</span>
                <span class="data-stat__label">错误行</span>
              </div>
            </div>
            <p v-if="preview.filename" class="hint">
              文件：<span class="mono">{{ preview.filename }}</span>
              <template v-if="preview.columns?.length"> · 识别列：{{ preview.columns.join('、') }}</template>
            </p>

            <!-- 错误列表 -->
            <div v-if="previewErrorList.length" class="data-errors">
              <div class="data-errors__head">
                <h4 class="data-errors__title">
                  <Icon name="alert" :size="15" />
                  错误行（{{ previewErrorList.length }}）
                </h4>
                <button
                  type="button"
                  class="btn btn--outline btn--xs"
                  :disabled="errorDownloading"
                  @click="downloadErrors(previewErrorList, 'preview')"
                >
                  <Icon name="download" :size="13" />下载错误行 CSV
                </button>
              </div>
              <ul class="data-error-list">
                <li v-for="(err, index) in previewErrorList.slice(0, 30)" :key="`${err.row_number}-${index}`">
                  <span class="data-error-list__row">第 {{ err.row_number ?? '—' }} 行</span>
                  <span class="data-error-list__msg">{{ errorMessageOfRow(err) }}</span>
                  <span v-if="err.isbn || err.title" class="data-error-list__book">
                    {{ err.isbn || '' }}{{ err.isbn && err.title ? ' · ' : '' }}{{ err.title || '' }}
                  </span>
                </li>
              </ul>
              <p v-if="previewErrorList.length > 30" class="hint">
                仅显示前 30 条错误；下载错误行 CSV 可查看全部 {{ previewErrorList.length }} 条（含原始字段）。
              </p>
            </div>

            <!-- 预览表 -->
            <div v-if="previewRows.length" class="data-table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>行号</th>
                    <th>ISBN</th>
                    <th>书名</th>
                    <th>作者</th>
                    <th>架位</th>
                    <th>册数</th>
                    <th>分册标签</th>
                    <th>校验</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="row in previewRows" :key="row.row_number" :class="{ 'is-error': row.errors?.length }">
                    <td class="mono">{{ row.row_number }}</td>
                    <td class="mono">{{ row.isbn || '—' }}</td>
                    <td class="data-table__title">{{ row.title || '—' }}</td>
                    <td>{{ rowAuthors(row) }}</td>
                    <td class="mono">{{ row.shelf_level_code || '—' }}</td>
                    <td class="mono">{{ row.copies ?? 1 }}</td>
                    <td>{{ row.volume_label || '—' }}</td>
                    <td>
                      <span v-if="!row.errors?.length" class="data-check data-check--ok">
                        <Icon name="check" :size="12" />通过
                      </span>
                      <span v-else class="data-check data-check--bad">
                        <Icon name="alert" :size="12" />{{ row.errors.join('；') }}
                      </span>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-if="(preview.rows?.length ?? 0) > DISPLAY_ROWS" class="hint">
              表格仅预览前 {{ DISPLAY_ROWS }} 行（共 {{ preview.rows?.length }} 行）；提交时将处理全部通过校验的行。
            </p>
            <p v-if="!previewRows.length && !previewErrorList.length" class="hint">文件没有可展示的数据行。</p>

            <!-- 4. 确认导入 -->
            <div class="data-commit">
              <div class="data-commit__text">
                <h4 class="data-step__title">确认导入 <span class="data-step__inline-no">4</span></h4>
                <p class="data-step__desc">
                  将只导入通过校验的 <strong>{{ preview.valid_rows }}</strong> 行
                  <template v-if="preview.error_count > 0">；其余 <strong>{{ preview.error_count }}</strong> 行错误数据不会落库</template>。
                  确认后写入书库并记录操作记录；新 ISBN 会创建查询任务。
                </p>
              </div>
              <button
                type="button"
                class="btn btn--primary btn--sm data-commit__btn"
                :disabled="!previewCanCommit || previewing || committing"
                @click="openCommit"
              >
                <Icon name="check" :size="15" />
                {{ previewCanCommit ? '确认导入' : '没有可导入的行' }}
              </button>
            </div>
            <p v-if="!previewCanCommit" class="hint">当前没有通过校验的行，请修正错误行或更换文件后重新预览。</p>
          </div>
        </div>
      </div>
    </section>

    <!-- 导入结果 -->
    <section v-if="commitResult" ref="resultEl" class="data-card data-result" aria-label="导入结果" data-import-result>
      <div class="data-card__head">
        <span class="data-card__icon data-card__icon--ok"><Icon name="check" :size="19" /></span>
        <div class="data-card__head-text">
          <h2 class="data-card__title">导入结果</h2>
          <p class="data-card__desc">
            文件已处理完成；仅通过校验的行已落库。错误行未写入，可下载错误行 CSV 修正后重新导入。
          </p>
        </div>
      </div>

      <div class="data-stats">
        <div class="data-stat">
          <span class="data-stat__num">{{ commitSummary.total_rows ?? '—' }}</span>
          <span class="data-stat__label">处理总行数</span>
        </div>
        <div class="data-stat data-stat--ok">
          <span class="data-stat__num">{{ commitSummary.success_rows ?? 0 }}</span>
          <span class="data-stat__label">成功行</span>
        </div>
        <div class="data-stat" :class="{ 'data-stat--bad': (commitSummary.error_count ?? 0) > 0 }">
          <span class="data-stat__num">{{ commitSummary.error_count ?? 0 }}</span>
          <span class="data-stat__label">错误行</span>
        </div>
      </div>
      <div class="data-result__grid">
        <div class="data-result__cell">
          <span class="data-result__num">{{ commitSummary.created_editions ?? 0 }}</span>
          <span class="data-result__label">新建书目</span>
        </div>
        <div class="data-result__cell">
          <span class="data-result__num">{{ commitSummary.added_copies ?? 0 }}</span>
          <span class="data-result__label">新增复本</span>
        </div>
        <div class="data-result__cell">
          <span class="data-result__num">{{ commitSummary.manual_editions ?? 0 }}</span>
          <span class="data-result__label">无 ISBN 手动书目</span>
        </div>
        <div class="data-result__cell">
          <span class="data-result__num">{{ commitSummary.lookup_jobs_queued ?? 0 }}</span>
          <span class="data-result__label">资料查询任务</span>
        </div>
      </div>
      <p
        v-if="commitSummary.budget_paused || (commitSummary.budget_paused_rows ?? 0) > 0"
        class="notice notice--warn data-result__notice"
      >
        <Icon name="alert" :size="16" class="notice__icon" />
        <span class="notice__body">
          首次建库预算已暂停，部分新书目的查询任务未入队（{{ commitSummary.budget_paused_rows ?? 0 }} 行）；可在「我的 → AI 服务与用量」提高预算后重新获取资料。
        </span>
      </p>
      <p v-if="(commitSummary.existing_edition_rows ?? 0) > 0 || (commitSummary.budget_paused_rows ?? 0) > 0" class="hint">
        <template v-if="(commitSummary.existing_edition_rows ?? 0) > 0">追加到已有书目：{{ commitSummary.existing_edition_rows }} 行；</template>
        <template v-if="(commitSummary.budget_paused_rows ?? 0) > 0">预算暂停未入队：{{ commitSummary.budget_paused_rows }} 行</template>
      </p>

      <!-- 结果错误行 -->
      <div v-if="commitErrors.length" class="data-errors">
        <div class="data-errors__head">
          <h4 class="data-errors__title">
            <Icon name="alert" :size="15" />
            错误行（{{ commitErrors.length }}）
          </h4>
          <button
            type="button"
            class="btn btn--outline btn--xs"
            :disabled="errorDownloading"
            @click="downloadErrors(commitErrors, 'commit')"
          >
            <Icon name="download" :size="13" />下载错误行 CSV
          </button>
        </div>
        <ul class="data-error-list">
          <li v-for="(err, index) in commitErrors.slice(0, 30)" :key="`${err.row_number}-${index}`">
            <span class="data-error-list__row">第 {{ err.row_number ?? '—' }} 行</span>
            <span class="data-error-list__msg">{{ errorMessageOfRow(err) }}</span>
            <span v-if="err.isbn || err.title" class="data-error-list__book">
              {{ err.isbn || '' }}{{ err.isbn && err.title ? ' · ' : '' }}{{ err.title || '' }}
            </span>
          </li>
        </ul>
      </div>

      <!-- 逐行结果 -->
      <details v-if="commitResults.length" class="data-results">
        <summary>查看逐行结果（{{ commitResults.length }} 行）</summary>
        <div class="data-table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>行号</th>
                <th>ISBN</th>
                <th>书名</th>
                <th>处理</th>
                <th>说明</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="(row, index) in commitResults.slice(0, 200)" :key="index">
                <td class="mono">{{ row.row_number ?? '—' }}</td>
                <td class="mono">{{ row.isbn || '—' }}</td>
                <td class="data-table__title">{{ row.title || '—' }}</td>
                <td>{{ actionLabel(row.action) }}</td>
                <td>{{ row.message || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="commitResults.length > 200" class="hint">仅显示前 200 行结果。</p>
      </details>

      <div class="data-actions data-result__actions">
        <button type="button" class="btn btn--outline btn--sm" @click="resetForNext">
          <Icon name="upload" :size="15" />继续导入
        </button>
        <RouterLink to="/" class="btn btn--primary btn--sm">
          <Icon name="lib" :size="15" />查看书库
        </RouterLink>
        <RouterLink to="/history?action=import" class="btn btn--ghost btn--sm">
          <Icon name="clock" :size="15" />查看导入记录<Icon name="go" :size="12" />
        </RouterLink>
      </div>
    </section>

    <p class="data-foot">
      导入会按行顺序处理，并记录操作记录（操作人、文件名与统计）；错误行不落库。导入到已存在 ISBN 时追加复本，不会覆盖已有书目资料。若表格包含电子书文件，请到「电子书补全」单独上传（电子书文件不随表格导入）。
    </p>

    <!-- 确认导入 -->
    <BaseSheet
      :open="commitConfirmOpen"
      title="确认导入"
      :subtitle="file ? `文件：${file.name}` : ''"
      size="sm"
      :dismissible="!committing"
      @close="closeCommit"
    >
      <div class="data-confirm">
        <div class="notice notice--mist">
          <Icon name="shield" :size="16" class="notice__icon" />
          <div class="notice__body">
            确认后将正式写入书库：通过校验的 <strong>{{ preview?.valid_rows ?? 0 }}</strong> 行会导入，错误行不落库。
            <strong>重复 ISBN 会追加复本</strong>；新 ISBN 创建书目并排队查询资料（计入首次建库预算，估算）。
          </div>
        </div>
        <dl class="data-confirm__kv">
          <div><dt>文件</dt><dd class="mono">{{ file?.name || '—' }}</dd></div>
          <div><dt>默认层位</dt><dd>{{ defaultShelf || '不指定（使用行内架位）' }}</dd></div>
          <div><dt>总行数</dt><dd>{{ preview?.total_rows ?? 0 }} 行</dd></div>
          <div><dt>将导入</dt><dd>{{ preview?.valid_rows ?? 0 }} 行</dd></div>
          <div><dt>错误行</dt><dd>{{ preview?.error_count ?? 0 }} 行（不落库）</dd></div>
        </dl>
        <p v-if="preview?.error_count" class="hint">
          有 {{ preview.error_count }} 行未通过校验，导入后可在结果区下载错误行 CSV 修正后重新导入。
        </p>
        <p v-if="commitError" class="form-error" role="alert">
          <Icon name="alert" :size="14" class="form-error__icon" /><span>{{ commitError }}</span>
        </p>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="committing" @click="closeCommit">取消</button>
        <button type="button" class="btn btn--primary" :disabled="committing || !previewCanCommit" @click="doCommit">
          <span v-if="committing" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ committing ? '导入中…' : '确认导入' }}
        </button>
      </template>
    </BaseSheet>
  </div>
</template>

<style scoped>
.data-page {
  padding-bottom: 44px;
}

.data-intro {
  margin: 0 0 14px;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--color-muted);
}

.data-card {
  border: 1px solid var(--color-line);
  border-radius: 17px;
  background: #fff;
  padding: 15px 15px 16px;
  margin-bottom: 13px;
}

.data-card__head {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  margin-bottom: 11px;
}

.data-card__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 38px;
  height: 38px;
  border-radius: 11px;
  background: var(--color-green-soft);
  color: var(--color-green);
  flex-shrink: 0;
}

.data-card__icon--ok {
  background: var(--color-green);
  color: #fff;
}

.data-card__head-text {
  min-width: 0;
}

.data-card__title {
  margin: 0 0 3px;
  font-size: 15.5px;
  font-weight: 700;
  color: var(--color-ink);
  line-height: 1.35;
}

.data-card__desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.65;
  color: var(--color-muted);
}

.data-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-top: 10px;
}

.data-actions .btn {
  gap: 5px;
}

.data-card > .hint {
  display: block;
  margin-top: 9px;
  font-size: 11.5px;
  line-height: 1.65;
}

.data-step {
  display: flex;
  gap: 10px;
  padding: 13px 0;
  border-top: 1px solid var(--color-line);
}

.data-step:first-of-type {
  border-top: 0;
  padding-top: 4px;
}

.data-step__no {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 23px;
  height: 23px;
  border-radius: 50%;
  background: var(--color-green-soft);
  color: var(--color-green);
  font-size: 11.5px;
  font-weight: 700;
  flex-shrink: 0;
  margin-top: 1px;
}

.data-step__inline-no {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 19px;
  height: 19px;
  border-radius: 50%;
  background: var(--color-green-soft);
  color: var(--color-green);
  font-size: 10.5px;
  font-weight: 700;
  vertical-align: 1px;
  margin-left: 3px;
}

.data-step__body {
  min-width: 0;
  flex: 1;
}

.data-step__title {
  margin: 0 0 5px;
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
  line-height: 1.4;
}

.data-step__desc {
  margin: 0 0 8px;
  font-size: 12px;
  line-height: 1.65;
  color: #56625c;
}

.data-step__desc strong {
  color: var(--color-ink);
  font-weight: 650;
}

.data-file {
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
  margin-bottom: 9px;
}

.data-file__input {
  position: absolute;
  width: 1px;
  height: 1px;
  opacity: 0;
  overflow: hidden;
  pointer-events: none;
}

.data-file__pick {
  cursor: pointer;
  gap: 5px;
}

.data-file__input:focus-visible + .data-file__pick {
  outline: 2px solid var(--color-green);
  outline-offset: 2px;
}

.data-file__picked {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  padding: 5px 6px 5px 9px;
  border: 1px solid var(--color-line);
  border-radius: 9px;
  background: var(--color-mist);
}

.data-file__name {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  font-size: 12px;
  color: var(--color-ink);
  overflow-wrap: anywhere;
}

.data-file__name :deep(svg) {
  flex-shrink: 0;
  color: var(--color-green);
}

.data-file__size {
  flex-shrink: 0;
  font-size: 10.5px;
  color: var(--color-muted);
  font-family: var(--font-mono);
}

.data-file__empty {
  margin: 0;
  font-size: 11.5px;
  color: #8a948f;
}

.data-default-level {
  margin-top: 4px;
}

.data-inline-error {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 5px;
  font-size: 11.5px;
  line-height: 1.5;
  color: #8a5a00;
}

.data-preview {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px dashed var(--color-outline);
}

.data-stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 9px;
}

.data-stat {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 9px 10px;
  border-radius: 11px;
  background: var(--color-mist);
}

.data-stat--ok {
  background: var(--color-green-soft);
}

.data-stat--bad {
  background: #fdf1ef;
}

.data-stat__num {
  font-size: 19px;
  font-weight: 700;
  line-height: 1.25;
  color: var(--color-ink);
  font-family: var(--font-mono);
}

.data-stat--ok .data-stat__num {
  color: var(--color-green);
}

.data-stat--bad .data-stat__num {
  color: var(--color-danger);
}

.data-stat__label {
  font-size: 11px;
  color: var(--color-muted);
}

.data-errors {
  margin: 10px 0;
  border: 1px solid #f0d9b0;
  border-radius: 12px;
  background: #fffbf3;
  padding: 10px 11px;
}

.data-errors__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}

.data-errors__title {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin: 0;
  font-size: 12.5px;
  font-weight: 650;
  color: #7a5207;
}

.data-error-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
  max-height: 220px;
  overflow-y: auto;
}

.data-error-list li {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 4px 7px;
  font-size: 11.5px;
  line-height: 1.55;
  color: #5b4a2a;
}

.data-error-list__row {
  flex-shrink: 0;
  font-family: var(--font-mono);
  font-size: 10.5px;
  padding: 1px 5px;
  border-radius: 5px;
  background: #fff;
  border: 1px solid #eddcbb;
  color: #7a5207;
}

.data-error-list__msg {
  min-width: 0;
  overflow-wrap: anywhere;
}

.data-error-list__book {
  color: #8b7b5c;
  font-size: 10.5px;
}

.data-table-wrap {
  margin: 9px 0;
  overflow-x: auto;
  border: 1px solid var(--color-line);
  border-radius: 11px;
  -webkit-overflow-scrolling: touch;
}

.data-table {
  width: 100%;
  min-width: 680px;
  border-collapse: collapse;
  font-size: 11.5px;
  line-height: 1.5;
}

.data-table th {
  position: sticky;
  top: 0;
  padding: 7px 9px;
  background: #f8faf9;
  border-bottom: 1px solid var(--color-line);
  text-align: left;
  font-size: 10.5px;
  font-weight: 650;
  color: #5f6d66;
  white-space: nowrap;
}

.data-table td {
  padding: 7px 9px;
  border-bottom: 1px solid #f0f2f1;
  color: #3f4a45;
  vertical-align: top;
}

.data-table tr:last-child td {
  border-bottom: 0;
}

.data-table tr.is-error td {
  background: #fffbf5;
}

.data-table__title {
  max-width: 170px;
  overflow-wrap: anywhere;
}

.data-check {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 11px;
  line-height: 1.5;
}

.data-check--ok {
  color: var(--color-green);
}

.data-check--bad {
  color: var(--color-danger);
}

.data-commit {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 11px;
  padding: 10px 11px;
  border-radius: 12px;
  background: #f7faf8;
  border: 1px solid #e2ece7;
}

.data-commit__text {
  min-width: 0;
  flex: 1;
}

.data-commit__text .data-step__title {
  margin-bottom: 3px;
}

.data-commit__text .data-step__desc {
  margin-bottom: 0;
}

.data-commit__btn {
  flex-shrink: 0;
  gap: 5px;
}

.data-result {
  border-color: #cfe4da;
  background: linear-gradient(175deg, #fbfdfc 0%, #f5faf7 100%);
}

.data-result__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 9px;
}

.data-result__cell {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: 9px 10px;
  border-radius: 10px;
  background: #fff;
  border: 1px solid var(--color-line);
}

.data-result__num {
  font-size: 16px;
  font-weight: 700;
  color: var(--color-ink);
  font-family: var(--font-mono);
  line-height: 1.3;
}

.data-result__label {
  font-size: 10.5px;
  color: var(--color-muted);
}

.data-result__notice {
  margin: 8px 0;
}

.data-result__actions {
  margin-top: 12px;
}

.data-results {
  margin: 10px 0;
  border: 1px solid var(--color-line);
  border-radius: 11px;
  background: #fff;
  padding: 8px 10px;
}

.data-results summary {
  cursor: pointer;
  font-size: 12px;
  font-weight: 600;
  color: #46534d;
  list-style-position: inside;
}

.data-results[open] summary {
  margin-bottom: 7px;
}

.data-confirm {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.data-confirm__kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px 11px;
  border-radius: 11px;
  background: var(--color-mist);
}

.data-confirm__kv > div {
  display: flex;
  gap: 10px;
  font-size: 12px;
  line-height: 1.5;
}

.data-confirm__kv dt {
  flex-shrink: 0;
  width: 62px;
  color: var(--color-muted);
}

.data-confirm__kv dd {
  margin: 0;
  min-width: 0;
  color: #35423c;
  overflow-wrap: anywhere;
}

.data-foot {
  margin: 18px 0 0;
  font-size: 11px;
  line-height: 1.75;
  color: #98a19c;
}

@media (min-width: 768px) {
  .data-card {
    padding: 18px 19px 19px;
  }

  .data-result__grid {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}
</style>
