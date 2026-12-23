<script setup lang="ts">
/**
 * 备份与恢复弹层（V1.0 补齐，Me → 备份与恢复）：
 * - 展示自动备份计划、目标目录、上次备份/恢复演练、最近备份；
 * - 支持「立即备份」「下载备份副本」「刷新」；
 * - 明确说明网页端不提供恢复覆盖入口，恢复/演练由管理员在部署端用脚本执行。
 */
import { computed, ref, watch } from 'vue'
import BaseSheet from './BaseSheet.vue'
import Icon from './Icon.vue'
import { downloadBackup, getBackupStatus, runBackup } from '../api'
import { showToast } from '../toast'
import type { BackupRecord, BackupStatus, RestoreDrillRecord } from '../types'
import { formatDateTime, triggerDownload } from '../utils'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ (e: 'close'): void }>()

const status = ref<BackupStatus | null>(null)
const loading = ref(false)
const error = ref('')
const running = ref(false)
const downloading = ref('')
const actionError = ref('')
const notice = ref('')
let loadedOnce = false

const schedule = computed(() => status.value?.schedule ?? null)
const lastBackup = computed<BackupRecord | null>(() => status.value?.last_backup ?? status.value?.recent?.[0] ?? null)
const recent = computed<BackupRecord[]>(() => status.value?.recent ?? [])
const lastDrill = computed<RestoreDrillRecord | null>(() => status.value?.last_restore_drill ?? null)

const scheduleLabel = computed(() => {
  const s = schedule.value
  if (!s) return '每日备份'
  if (s.label) return s.label
  const hour = String(s.hour ?? 3).padStart(2, '0')
  return `每日 ${hour}:00（${s.timezone || 'Asia/Shanghai'}）`
})

const keepLabel = computed(() => {
  const days = schedule.value?.keep_days
  return days ? `保留最近 ${days} 天` : '保留策略未配置'
})

const nextRunLabel = computed(() => {
  const next = schedule.value?.next_run_at
  return next ? formatDateTime(next) : ''
})

const drillTime = computed(() => {
  const drill = lastDrill.value
  if (!drill) return ''
  return formatDateTime(String(drill.at || drill.at_local || drill.performed_at || drill.created_at || ''))
})

const drillPassed = computed(() => {
  const drill = lastDrill.value
  if (!drill) return null
  if (drill.ok === true || drill.success === true) return true
  if (drill.ok === false || drill.success === false) return false
  return null
})

const drillTarget = computed(() => {
  const drill = lastDrill.value
  return String(drill?.backup_filename || drill?.filename || drill?.target_dir || '')
})

const drillNote = computed(() => {
  const drill = lastDrill.value
  return String(drill?.error || drill?.message || drill?.note || '')
})

interface DrillCheck {
  label: string
  state: 'ok' | 'bad' | 'unknown'
  text: string
}

const drillChecks = computed<DrillCheck[]>(() => {
  const drill = lastDrill.value
  if (!drill) return []
  const list: DrillCheck[] = []
  if (drill.integrity_check !== undefined && drill.integrity_check !== null) {
    const raw = String(drill.integrity_check)
    const ok = drill.integrity_check === true || raw.toLowerCase() === 'ok' || raw.toLowerCase().includes('ok')
    list.push({ label: 'SQLite 完整性', state: ok ? 'ok' : 'bad', text: ok ? '通过' : raw || '未通过' })
  }
  if (typeof drill.counts_match === 'boolean') {
    list.push({ label: '表计数一致', state: drill.counts_match ? 'ok' : 'bad', text: drill.counts_match ? '一致' : '不一致' })
  }
  if (drill.covers && typeof drill.covers === 'object') {
    const match = drill.covers.match
    if (typeof match === 'boolean') {
      list.push({
        label: '封面文件',
        state: match ? 'ok' : 'bad',
        text: `${drill.covers.actual ?? '—'} / ${drill.covers.expected ?? '—'}`,
      })
    }
  }
  if (drill.ebooks && typeof drill.ebooks === 'object') {
    const match = drill.ebooks.match
    if (typeof match === 'boolean') {
      list.push({
        label: '电子书文件',
        state: match ? 'ok' : 'bad',
        text: `${drill.ebooks.actual ?? '—'} / ${drill.ebooks.expected ?? '—'}`,
      })
    }
  }
  if (typeof drill.files_verified === 'number') {
    list.push({ label: '文件校验', state: 'ok', text: `${drill.files_verified} 个` })
  }
  if (typeof drill.db_sha256_match === 'boolean') {
    list.push({
      label: '数据库 SHA-256',
      state: drill.db_sha256_match ? 'ok' : 'bad',
      text: drill.db_sha256_match ? '一致' : '不一致',
    })
  }
  return list
})

function errorMessageOf(err: unknown, fallback = '操作失败，请稍后重试'): string {
  if (err instanceof Error && err.message) return err.message
  return fallback
}

function formatSize(bytes: number | null | undefined): string {
  if (bytes === null || bytes === undefined || Number.isNaN(Number(bytes))) return '—'
  const value = Number(bytes)
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / (1024 * 1024)).toFixed(1)} MB`
  return `${(value / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

function kindLabel(kind: string | null | undefined): string {
  if (kind === 'auto') return '自动备份'
  if (kind === 'manual') return '手动备份'
  return kind || '备份'
}

const COUNT_LABELS: Record<string, string> = {
  editions: '书目',
  copies: '实体册',
  shelves: '书架',
  shelf_levels: '层',
  users: '成员',
  ebooks: '电子书',
  tags: '标签',
  audit_logs: '操作记录',
}

function countText(key: string, value: unknown): string {
  return `${COUNT_LABELS[key] ?? key} ${value}`
}

function fileStatLabel(label: string, value: unknown, unit: string): string | null {
  if (value === undefined || value === null) return null
  if (typeof value === 'number') return `${label} ${value} ${unit}`
  if (typeof value === 'boolean') return `${label} ${value ? '已包含' : '未包含'}`
  if (typeof value === 'string') return `${label} ${value}`
  if (typeof value === 'object') {
    const stat = value as { count?: unknown; size_bytes?: unknown }
    const count = stat.count
    const size = stat.size_bytes
    if (typeof count === 'number') {
      const sizeText = typeof size === 'number' ? ` · ${formatSize(size)}` : ''
      return `${label} ${count} ${unit}${sizeText}`
    }
  }
  return null
}

const contentChips = computed<string[]>(() => {
  const record = lastBackup.value
  const contents = record?.contents
  if (!contents) return []
  const chips: string[] = []
  const sha = contents.db_sha256
  if (sha) chips.push(`数据库快照 ${String(sha).slice(0, 12)}…`)
  const coversText = fileStatLabel('封面', contents.covers, '张')
  if (coversText) chips.push(coversText)
  const ebooksText = fileStatLabel('电子书', contents.ebooks, '个')
  if (ebooksText) chips.push(ebooksText)
  if (contents.counts && typeof contents.counts === 'object') {
    // 仅展示关键表计数，避免把 20+ 审计/会话表全部铺开；完整计数在 manifest 中。
    const preferred = ['editions', 'copies', 'ebooks', 'shelves', 'shelf_levels', 'users', 'tags', 'audit_logs']
    for (const key of preferred) {
      const value = contents.counts[key]
      if (value === null || value === undefined || typeof value === 'object') continue
      chips.push(countText(key, value))
    }
  }
  return chips
})

async function loadStatus(silent = false): Promise<void> {
  if (!silent) {
    loading.value = true
    error.value = ''
  }
  try {
    const data = await getBackupStatus()
    status.value = data
    loadedOnce = true
  } catch (err) {
    if (silent) {
      showToast(errorMessageOf(err, '备份状态刷新失败'), 'error')
    } else {
      error.value = errorMessageOf(err, '备份状态加载失败，请稍后重试')
    }
  } finally {
    if (!silent) loading.value = false
  }
}

watch(
  () => props.open,
  (open) => {
    if (!open) return
    actionError.value = ''
    notice.value = ''
    downloading.value = ''
    if (!loadedOnce || !status.value) {
      void loadStatus()
    } else {
      void loadStatus(true)
    }
  },
  { immediate: true },
)

function close(): void {
  if (running.value) return
  emit('close')
}

async function doRun(): Promise<void> {
  if (running.value) return
  running.value = true
  actionError.value = ''
  notice.value = ''
  try {
    const result = await runBackup()
    await loadStatus(true)
    loadedOnce = true
    notice.value = result.message || `备份已完成：${result.backup?.filename || ''}`
    showToast('备份已完成', 'success')
  } catch (err) {
    actionError.value = errorMessageOf(err, '备份失败，请稍后重试')
  } finally {
    running.value = false
  }
}

async function downloadRecord(record: BackupRecord | null): Promise<void> {
  if (!record?.filename || downloading.value) return
  downloading.value = record.filename
  actionError.value = ''
  try {
    const { blob, filename } = await downloadBackup(record.filename)
    triggerDownload(blob, filename)
    showToast('备份副本已开始下载', 'success')
  } catch (err) {
    actionError.value = errorMessageOf(err, '备份下载失败，请稍后重试')
  } finally {
    downloading.value = ''
  }
}

function downloadLatest(): void {
  void downloadRecord(lastBackup.value)
}
</script>

<template>
  <BaseSheet
    :open="open"
    title="备份与恢复"
    subtitle="每日自动备份 + 随时手动备份；网页端可备份与下载，恢复仅在部署端执行"
    size="lg"
    :dismissible="!running"
    @close="close"
  >
    <div class="backup" data-backup-sheet>
      <!-- 加载中 -->
      <div v-if="loading && !status" class="backup__loading" aria-hidden="true">
        <div class="skeleton" style="height: 74px; border-radius: 14px" />
        <div class="skeleton" style="height: 120px; border-radius: 14px" />
        <div class="skeleton" style="height: 80px; border-radius: 14px" />
      </div>

      <!-- 加载失败 -->
      <div v-else-if="error && !status" class="backup__state">
        <span class="backup__state-icon backup__state-icon--error"><Icon name="alert" :size="22" /></span>
        <p class="backup__state-title">备份状态加载失败</p>
        <p class="backup__state-desc">{{ error }}</p>
        <button type="button" class="btn btn--outline btn--sm" @click="loadStatus()">重新加载</button>
      </div>

      <template v-else-if="status">
        <!-- 概览 -->
        <section class="backup-card backup-card--overview" aria-label="备份概览">
          <div class="backup-card__head">
            <h3 class="backup-card__title">
              <Icon name="cloud" :size="17" />
              自动备份
            </h3>
            <button
              type="button"
              class="icon-btn icon-btn--sm"
              :disabled="loading"
              aria-label="刷新备份状态"
              title="刷新备份状态"
              @click="loadStatus(true)"
            >
              <span v-if="loading" class="spinner spinner--sm" aria-hidden="true" />
              <Icon v-else name="refresh" :size="16" />
            </button>
          </div>
          <div class="backup-status-row">
            <span class="backup-status-chip" :class="status.enabled ? 'is-on' : 'is-off'">
              <span class="backup-status-chip__dot" aria-hidden="true" />
              {{ status.enabled ? '自动备份已开启' : '自动备份未开启' }}
            </span>
            <span class="backup-status-chip backup-status-chip--plain">
              <Icon name="clock" :size="13" />{{ scheduleLabel }}
            </span>
            <span class="backup-status-chip backup-status-chip--plain">
              <Icon name="file" :size="13" />{{ keepLabel }}
            </span>
          </div>
          <dl class="backup-kv">
            <div class="backup-kv__row">
              <dt>目标目录</dt>
              <dd class="mono backup-kv__path">{{ status.backup_dir || '（未配置）' }}</dd>
            </div>
            <div v-if="nextRunLabel" class="backup-kv__row">
              <dt>下次自动备份</dt>
              <dd>{{ nextRunLabel }}</dd>
            </div>
            <div class="backup-kv__row">
              <dt>备份内容</dt>
              <dd>数据库一致性快照 + 封面 + 电子书 + manifest.json；zip 压缩包</dd>
            </div>
          </dl>
          <p v-if="status.backup_dir_exists === false" class="backup-warn-line">
            <Icon name="alert" :size="14" />目标目录当前不存在或不可写；执行备份时由服务端创建，如失败请检查部署端目录权限。
          </p>
          <p v-if="!status.enabled" class="hint">
            自动备份当前关闭（可由管理员在部署端设置 <code>BACKUP_ENABLED=true</code>）；仍可点击下方「立即备份」手动执行。
          </p>
        </section>

        <!-- 上次备份 -->
        <section class="backup-card" aria-label="上次备份">
          <div class="backup-card__head">
            <h3 class="backup-card__title">
              <Icon name="check" :size="16" />
              上次备份
            </h3>
            <button
              v-if="lastBackup"
              type="button"
              class="btn btn--outline btn--xs"
              :disabled="Boolean(downloading) || running"
              @click="downloadLatest"
            >
              <span v-if="downloading === lastBackup.filename" class="spinner spinner--sm" aria-hidden="true" />
              <Icon v-else name="download" :size="13" />下载最新备份
            </button>
          </div>
          <template v-if="lastBackup">
            <div class="backup-last">
              <div class="backup-last__main">
                <span class="backup-last__file mono">{{ lastBackup.filename }}</span>
                <span class="backup-last__meta">
                  {{ formatDateTime(lastBackup.created_at) }} · {{ formatSize(lastBackup.size_bytes) }} ·
                  {{ kindLabel(lastBackup.kind) }}<template v-if="lastBackup.actor_name"> · {{ lastBackup.actor_name }}</template>
                </span>
              </div>
            </div>
            <div v-if="contentChips.length" class="backup-chips">
              <span v-for="chip in contentChips" :key="chip" class="backup-chip">{{ chip }}</span>
            </div>
            <p v-else class="hint">该备份记录未包含 manifest 摘要。</p>
          </template>
          <div v-else class="backup-empty">
            <p>还没有备份记录。点击下方「立即备份」生成第一份备份；开启自动备份后，worker 会按计划每日执行。</p>
          </div>
        </section>

        <!-- 恢复演练 -->
        <section class="backup-card" aria-label="恢复演练">
          <div class="backup-card__head">
            <h3 class="backup-card__title">
              <Icon name="shield" :size="16" />
              恢复演练
            </h3>
            <span
              v-if="lastDrill"
              class="backup-drill-badge"
              :class="drillPassed === true ? 'is-ok' : drillPassed === false ? 'is-bad' : ''"
            >
              {{ drillPassed === true ? '上次演练通过' : drillPassed === false ? '上次演练未通过' : '已有演练记录' }}
            </span>
          </div>
          <template v-if="lastDrill">
            <div class="backup-drill">
              <div class="backup-drill__row">
                <span class="backup-drill__label">演练时间</span>
                <span class="backup-drill__value">{{ drillTime || '—' }}</span>
              </div>
              <div v-if="drillTarget" class="backup-drill__row">
                <span class="backup-drill__label">演练备份</span>
                <span class="backup-drill__value mono">{{ drillTarget }}</span>
              </div>
              <div v-if="drillChecks.length" class="backup-drill__checks">
                <span
                  v-for="item in drillChecks"
                  :key="item.label"
                  class="backup-drill__check"
                  :class="`is-${item.state}`"
                >
                  <Icon :name="item.state === 'ok' ? 'check' : item.state === 'bad' ? 'alert' : 'info'" :size="12" />
                  {{ item.label }}：{{ item.text }}
                </span>
              </div>
              <div v-if="drillNote" class="backup-drill__row">
                <span class="backup-drill__label">结果说明</span>
                <span class="backup-drill__value">{{ drillNote }}</span>
              </div>
            </div>
          </template>
          <div v-else class="backup-empty">
            <p>尚未进行恢复演练。建议每月用部署端脚本对最新备份执行一次 <code>--drill</code> 演练，校验表计数、封面、电子书与 SQLite 完整性。</p>
          </div>
        </section>

        <!-- 最近备份 -->
        <section class="backup-card" aria-label="最近备份">
          <div class="backup-card__head">
            <h3 class="backup-card__title">
              <Icon name="clock" :size="16" />
              最近备份
            </h3>
            <span class="hint">最多展示最近 {{ recent.length }} 份</span>
          </div>
          <div v-if="recent.length" class="backup-recent">
            <div v-for="record in recent" :key="record.filename" class="backup-recent__row">
              <span class="backup-recent__icon"><Icon :name="record.kind === 'manual' ? 'download' : 'cloud'" :size="15" /></span>
              <span class="backup-recent__body">
                <span class="backup-recent__file mono">{{ record.filename }}</span>
                <span class="backup-recent__meta">
                  {{ formatDateTime(record.created_at) }} · {{ formatSize(record.size_bytes) }} · {{ kindLabel(record.kind) }}
                  <template v-if="record.actor_name"> · {{ record.actor_name }}</template>
                </span>
              </span>
              <button
                type="button"
                class="btn btn--ghost btn--xs backup-recent__btn"
                :disabled="Boolean(downloading) || running"
                :aria-label="`下载备份 ${record.filename}`"
                @click="downloadRecord(record)"
              >
                <span v-if="downloading === record.filename" class="spinner spinner--sm" aria-hidden="true" />
                <Icon v-else name="download" :size="14" />
                下载
              </button>
            </div>
          </div>
          <div v-else class="backup-empty"><p>暂无历史备份记录。</p></div>
        </section>

        <!-- 恢复说明 -->
        <section class="backup-card backup-card--restore" aria-label="恢复说明">
          <div class="backup-card__head">
            <h3 class="backup-card__title">
              <Icon name="lock" :size="16" />
              恢复说明（仅部署端执行）
            </h3>
          </div>
          <div class="notice notice--warn">
            <Icon name="alert" :size="16" class="notice__icon" />
            <div class="notice__body">
              网页端<strong>不提供恢复覆盖入口</strong>，避免误操作覆盖现有藏书。恢复与演练由管理员在部署端（工作室电脑）用脚本执行并二次确认；恢复前请先停止 API 与 worker，避免写入冲突。
            </div>
          </div>
          <ol class="backup-steps">
            <li>
              <span class="backup-steps__title">取得备份副本</span>
              <span class="backup-steps__desc">
                在目标目录（<code>{{ status.backup_dir || 'data/backups' }}</code>）取用 zip，或点击上方「下载」保存到本机；备份文件不包含电子书访问权限，仅管理员可接触。
              </span>
            </li>
            <li>
              <span class="backup-steps__title">停止服务</span>
              <span class="backup-steps__desc">停止 API（uvicorn）与 worker 进程，确认恢复期间没有新的写入。</span>
            </li>
            <li>
              <span class="backup-steps__title">在部署端执行恢复（必须 --target 与 --yes）</span>
              <span class="backup-steps__desc">
                恢复脚本位于 <code>app\backend\scripts\restore_backup.py</code>（<code>app\scripts\</code> 下另有同功能入口）。真实恢复必须指定目标 data 目录并带 <code>--yes</code>；原有库/封面/电子书会先移入 <code>&lt;target&gt;.pre-restore-&lt;时间&gt;</code> 安全副本目录再做覆盖。
              </span>
              <pre class="backup-cmd"><code>cd app\backend
.venv\Scripts\python.exe scripts\restore_backup.py --backup data\backups\backup-YYYYMMDD-HHMMSS.zip --target data --yes</code></pre>
            </li>
            <li>
              <span class="backup-steps__title">恢复演练（不覆盖现有数据）</span>
              <span class="backup-steps__desc">建议先用 <code>--drill</code> 恢复到临时目录（可加 <code>--target</code> 保留目录），校验表计数、封面、电子书与 SQLite 完整性；演练结果会记录到本页「恢复演练」。</span>
              <pre class="backup-cmd"><code>.venv\Scripts\python.exe scripts\restore_backup.py --backup data\backups\backup-YYYYMMDD-HHMMSS.zip --drill</code></pre>
            </li>
          </ol>
          <p class="hint">
            恢复完成后重新启动 API 与 worker，并在「书库 / 书架 / 电子书 / 操作记录」核对数据。脚本参数以部署端 <code>scripts/restore_backup.py --help</code> 为准。
          </p>
        </section>

        <p v-if="notice" class="backup-notice" role="status">
          <Icon name="check" :size="15" />{{ notice }}
        </p>
        <p v-if="actionError" class="form-error" role="alert">
          <Icon name="alert" :size="14" class="form-error__icon" /><span>{{ actionError }}</span>
        </p>
      </template>
    </div>

    <template #footer>
      <button type="button" class="btn btn--outline" :disabled="running" @click="close">关闭</button>
      <button
        type="button"
        class="btn btn--outline"
        :disabled="!lastBackup || Boolean(downloading) || running"
        @click="downloadLatest"
      >
        <span v-if="lastBackup && downloading === lastBackup.filename" class="spinner spinner--sm" aria-hidden="true" />
        <Icon v-else name="download" :size="15" />
        下载最新备份
      </button>
      <button type="button" class="btn btn--primary" :disabled="running || loading" @click="doRun">
        <span v-if="running" class="spinner spinner--light spinner--sm" aria-hidden="true" />
        <Icon v-else name="cloud" :size="15" />
        {{ running ? '备份中…' : '立即备份' }}
      </button>
    </template>
  </BaseSheet>
</template>

<style scoped>
.backup {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.backup__loading {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.backup__state {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 6px;
  padding: 30px 16px;
  color: var(--color-muted);
}

.backup__state-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  border-radius: 50%;
  background: var(--color-mist);
  color: #87928c;
  margin-bottom: 3px;
}

.backup__state-icon--error {
  background: #fdf1ef;
  color: var(--color-danger);
}

.backup__state-title {
  margin: 0;
  font-size: 14px;
  font-weight: 650;
  color: var(--color-ink);
}

.backup__state-desc {
  margin: 0 0 8px;
  font-size: 12.5px;
  line-height: 1.6;
}

.backup-card {
  border: 1px solid var(--color-line);
  border-radius: 15px;
  background: #fff;
  padding: 13px 14px;
}

.backup-card--overview {
  background: linear-gradient(165deg, #fbfdfc 0%, #f4f9f6 100%);
  border-color: #dbe9e2;
}

.backup-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 9px;
}

.backup-card__title {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
}

.backup-card__title :deep(svg) {
  color: var(--color-green);
}

.backup-status-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 10px;
}

.backup-status-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 8px;
  border-radius: 7px;
  font-size: 11.5px;
  line-height: 1.5;
  background: var(--color-mist);
  color: #4f5c56;
}

.backup-status-chip__dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: #9aa39e;
}

.backup-status-chip.is-on {
  background: var(--color-green-soft);
  color: #175a43;
  font-weight: 600;
}

.backup-status-chip.is-on .backup-status-chip__dot {
  background: var(--color-green);
}

.backup-status-chip.is-off {
  background: #fbf3e2;
  color: #77500b;
}

.backup-status-chip.is-off .backup-status-chip__dot {
  background: #c08a1e;
}

.backup-status-chip--plain {
  background: #fff;
  border: 1px solid var(--color-line);
}

.backup-kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.backup-kv__row {
  display: flex;
  gap: 10px;
  font-size: 12px;
  line-height: 1.55;
}

.backup-kv__row dt {
  flex-shrink: 0;
  width: 78px;
  color: var(--color-muted);
}

.backup-kv__row dd {
  margin: 0;
  min-width: 0;
  color: #3c4742;
  overflow-wrap: anywhere;
}

.backup-kv__path {
  font-size: 11.5px;
  color: #2f3b35;
}

.backup-last__main {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.backup-last__file {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--color-ink);
  overflow-wrap: anywhere;
}

.backup-last__meta {
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.5;
}

.backup-chips {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
  margin-top: 9px;
}

.backup-chip {
  display: inline-flex;
  align-items: center;
  padding: 3px 7px;
  border-radius: 6px;
  background: var(--color-mist);
  color: #55635d;
  font-size: 10.5px;
  line-height: 1.55;
  font-family: var(--font-mono);
}

.backup-empty {
  font-size: 12px;
  line-height: 1.6;
  color: var(--color-muted);
}

.backup-empty p {
  margin: 0;
}

.backup-drill-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 7px;
  border-radius: 6px;
  font-size: 10.5px;
  background: var(--color-mist);
  color: #5f6d66;
}

.backup-drill-badge.is-ok {
  background: var(--color-green-soft);
  color: #175a43;
}

.backup-drill-badge.is-bad {
  background: #fdf1ef;
  color: var(--color-danger);
}

.backup-drill {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.backup-drill__row {
  display: flex;
  gap: 10px;
  font-size: 12px;
  line-height: 1.55;
}

.backup-drill__label {
  flex-shrink: 0;
  width: 92px;
  color: var(--color-muted);
}

.backup-drill__value {
  min-width: 0;
  color: #3c4742;
  overflow-wrap: anywhere;
}

.backup-drill__checks {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin: 2px 0;
}

.backup-drill__check {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 2px 6px;
  border-radius: 6px;
  font-size: 10.5px;
  line-height: 1.55;
  background: var(--color-mist);
  color: #55635d;
}

.backup-drill__check.is-ok {
  background: var(--color-green-soft);
  color: #175a43;
}

.backup-drill__check.is-bad {
  background: #fdf1ef;
  color: var(--color-danger);
}

.backup-warn-line {
  display: flex;
  align-items: center;
  gap: 5px;
  margin: 9px 0 0;
  padding: 7px 9px;
  border-radius: 9px;
  background: #fbf3e2;
  color: #77500b;
  font-size: 11.5px;
  line-height: 1.5;
}

.backup-recent {
  display: flex;
  flex-direction: column;
}

.backup-recent__row {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 9px 0;
  border-bottom: 1px solid var(--color-line);
}

.backup-recent__row:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}

.backup-recent__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border-radius: 8px;
  background: var(--color-mist);
  color: #5f6d66;
  flex-shrink: 0;
}

.backup-recent__body {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
  flex: 1;
}

.backup-recent__file {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--color-ink);
  overflow-wrap: anywhere;
}

.backup-recent__meta {
  font-size: 10.5px;
  color: var(--color-muted);
  line-height: 1.45;
}

.backup-recent__btn {
  flex-shrink: 0;
  gap: 4px;
}

.backup-card--restore .notice {
  margin-bottom: 10px;
}

.backup-steps {
  margin: 0;
  padding: 0 0 0 18px;
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.backup-steps li {
  font-size: 12px;
  line-height: 1.6;
  color: #3c4742;
}

.backup-steps li::marker {
  color: var(--color-green);
  font-weight: 650;
  font-size: 11.5px;
}

.backup-steps__title {
  display: block;
  font-weight: 650;
  color: var(--color-ink);
}

.backup-steps__desc {
  display: block;
  color: #55615b;
}

.backup-cmd {
  margin: 6px 0 0;
  padding: 8px 10px;
  border-radius: 9px;
  background: #1b2622;
  color: #e6f1ec;
  font-size: 11px;
  line-height: 1.65;
  overflow-x: auto;
  white-space: pre;
  font-family: var(--font-mono);
}

.backup-cmd code {
  font-family: inherit;
}

.backup-notice {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0;
  padding: 9px 11px;
  border-radius: 10px;
  background: var(--color-green-soft);
  color: #175a43;
  font-size: 12.5px;
  line-height: 1.5;
}

@media (min-width: 768px) {
  .backup {
    gap: 13px;
  }

  .backup-card {
    padding: 15px 17px;
  }
}
</style>
