<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import BackupSheet from '../components/BackupSheet.vue'
import BaseSheet from '../components/BaseSheet.vue'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import StatusPill from '../components/StatusPill.vue'
import {
  ApiError,
  changePassword,
  getAiSettings,
  getMembers,
  getStatsOverview,
  patchAiSettings,
  sendNotifyTestEmail,
} from '../api'
import { auth, loadMeta, logoutUser } from '../auth'
import { AI_BUDGET_NOTE, P0_CONCLUSION_STATUS_LABEL, USAGE_PURPOSE_LABEL } from '../constants'
import { P0_ENABLED } from '../features'
import { isP0BannerEnabled, setP0BannerEnabled } from '../prefs'
import { showToast, toastError } from '../toast'
import type { AiSettings, AiSettingsPatch, Stats, User } from '../types'
import { formatCny, formatDateTime, formatNumber } from '../utils'

const router = useRouter()

/* ------------------------------ 基础数据 ------------------------------ */

const members = ref<User[]>([])
const membersLoading = ref(false)
const membersError = ref('')
const statsOverview = ref<Stats | null>(null)
const aiPreview = ref<AiSettings | null>(null)

const user = computed(() => auth.user)
const displayName = computed(() => user.value?.display_name || '成员')
const avatarChar = computed(() => displayName.value.trim().slice(0, 1) || '书')
const username = computed(() => user.value?.username || '')
const memberCount = computed(() => (members.value.length ? members.value.length : null))
const stats = computed<Stats | null>(() => statsOverview.value ?? auth.meta?.stats ?? null)
const version = computed(() => auth.meta?.version || auth.publicMeta?.version || '1.0.0-p0')

const activeBatch = computed(() => auth.meta?.p0?.active_batch ?? null)
const p0Verified = computed(() => activeBatch.value?.verified_count ?? 0)
const p0Target = computed(() => activeBatch.value?.target_total ?? 0)
const p0Percent = computed(() =>
  p0Target.value > 0 ? Math.min(100, Math.round((p0Verified.value / p0Target.value) * 100)) : 0,
)
const p0Done = computed(() => p0Target.value > 0 && p0Verified.value >= p0Target.value)
const p0StatusLabel = computed(() => {
  const batch = activeBatch.value
  if (!batch) return ''
  if (p0Done.value) return '已核对完成'
  return P0_CONCLUSION_STATUS_LABEL[batch.status] ?? (batch.status === 'active' ? '进行中' : batch.status)
})

const aiInfo = computed(() => {
  const preview = aiPreview.value
  if (preview) {
    return {
      provider: preview.provider,
      model: preview.model,
      lookupMode: preview.lookup_mode,
      configured: preview.api_key_configured,
    }
  }
  const meta = auth.meta?.ai
  if (meta) {
    return { provider: meta.provider, model: meta.model, lookupMode: meta.lookup_mode, configured: meta.configured }
  }
  return null
})

const lookupModeText = computed(() => {
  const preview = aiPreview.value
  if (preview) {
    const found = preview.lookup_modes?.find((mode) => mode.value === preview.lookup_mode)
    if (found) return found.label
  }
  return aiInfo.value?.lookupMode || '—'
})

const anyBudgetPaused = computed(() => {
  const preview = aiPreview.value
  if (!preview) return false
  return Boolean(preview.budget_paused?.first_build || preview.budget_paused?.monthly)
})

function errorMessageOf(err: unknown, fallback = '操作失败，请稍后重试'): string {
  if (err instanceof ApiError && err.message) return err.message
  if (err && typeof err === 'object' && 'message' in err) {
    const message = String((err as { message?: unknown }).message ?? '')
    if (message) return message
  }
  return fallback
}

async function loadOverview(): Promise<void> {
  try {
    statsOverview.value = await getStatsOverview()
  } catch {
    /* 保留 auth.meta.stats 兜底 */
  }
}

async function loadMembers(): Promise<void> {
  membersLoading.value = true
  membersError.value = ''
  try {
    const response = await getMembers()
    members.value = response.items ?? []
  } catch (err) {
    membersError.value = errorMessageOf(err, '成员列表加载失败')
  } finally {
    membersLoading.value = false
  }
}

async function loadAiPreview(): Promise<void> {
  try {
    aiPreview.value = await getAiSettings()
  } catch {
    /* 卡片使用 meta.ai 兜底，不阻塞页面 */
  }
}

async function refreshAll(): Promise<void> {
  await Promise.allSettled([loadMeta(true), loadOverview(), loadMembers(), loadAiPreview()])
}

/* ------------------------------ 成员 / 密码 ------------------------------ */

const membersOpen = ref(false)
const passwordOpen = ref(false)

const passwordForm = reactive({
  current: '',
  next: '',
  confirm: '',
})
const passwordError = ref('')
const passwordSaving = ref(false)

function openMembers(): void {
  membersOpen.value = true
  if (!members.value.length && !membersLoading.value) void loadMembers()
}

function openPassword(): void {
  membersOpen.value = false
  passwordError.value = ''
  passwordForm.current = ''
  passwordForm.next = ''
  passwordForm.confirm = ''
  passwordOpen.value = true
}

function closePassword(): void {
  if (passwordSaving.value) return
  passwordOpen.value = false
  passwordError.value = ''
}

async function submitPassword(): Promise<void> {
  if (passwordSaving.value) return
  passwordError.value = ''
  if (!passwordForm.current) {
    passwordError.value = '请输入当前密码'
    return
  }
  if (passwordForm.next.length < 8) {
    passwordError.value = '新密码至少 8 位，建议使用字母、数字与符号的组合'
    return
  }
  if (passwordForm.next === passwordForm.current) {
    passwordError.value = '新密码不能与当前密码相同'
    return
  }
  if (passwordForm.confirm !== passwordForm.next) {
    passwordError.value = '两次输入的新密码不一致'
    return
  }
  passwordSaving.value = true
  try {
    await changePassword(passwordForm.current, passwordForm.next)
    passwordOpen.value = false
    passwordForm.current = ''
    passwordForm.next = ''
    passwordForm.confirm = ''
    showToast('密码已修改，其他设备上的会话将失效', 'success')
  } catch (err) {
    passwordError.value = errorMessageOf(err, '密码修改失败，请稍后重试')
  } finally {
    passwordSaving.value = false
  }
}

/* ------------------------------ AI 服务与用量 ------------------------------ */

const aiOpen = ref(false)
const aiLoading = ref(false)
const aiError = ref('')
const ai = ref<AiSettings | null>(null)
const aiSaving = ref(false)
const aiClearingKey = ref(false)
const aiSaveError = ref('')
const aiForm = reactive({
  firstBuild: '',
  monthly: '',
  lookupMode: '',
  apiKey: '',
  researchEnabled: true,
  researchDay: '1',
  researchHour: '2',
  researchFocuses: '',
  researchMaxAttempts: '3',
  researchRetryDelay: '15',
})

const notifyTesting = ref(false)
const notifyTestMessage = ref('')
const notifyTestOk = ref(false)

const aiLookupOptions = computed(() => {
  const options = [...(ai.value?.lookup_modes ?? [])]
  if (aiForm.lookupMode && !options.some((mode) => mode.value === aiForm.lookupMode)) {
    options.push({ value: aiForm.lookupMode, label: aiForm.lookupMode })
  }
  return options
})

function initAiForm(data: AiSettings): void {
  aiForm.firstBuild = String(data.first_build_budget_cny ?? 0)
  aiForm.monthly = String(data.monthly_budget_cny ?? 0)
  aiForm.lookupMode = data.lookup_mode ?? ''
  // 已保存的 Key 永不回填；输入框只用于提交新的 Key
  aiForm.apiKey = ''
  // V1.1 月度调研自动生成设置
  aiForm.researchEnabled = data.research_enabled !== false
  aiForm.researchDay = String(data.research_day ?? 1)
  aiForm.researchHour = String(data.research_hour ?? 2)
  aiForm.researchFocuses = (data.research_focuses ?? []).join('\n')
  aiForm.researchMaxAttempts = String(data.research_max_attempts ?? 3)
  aiForm.researchRetryDelay = String(data.research_retry_delay_minutes ?? 15)
  notifyTestMessage.value = ''
  notifyTestOk.value = false
}

async function loadAi(): Promise<void> {
  aiLoading.value = true
  aiError.value = ''
  try {
    const data = await getAiSettings()
    ai.value = data
    aiPreview.value = data
    initAiForm(data)
  } catch (err) {
    aiError.value = errorMessageOf(err, 'AI 设置加载失败，请稍后重试')
    if (ai.value) toastError(err, '刷新 AI 用量失败')
  } finally {
    aiLoading.value = false
  }
}

function openAi(): void {
  aiOpen.value = true
  aiSaveError.value = ''
  const source = ai.value ?? aiPreview.value
  if (source) {
    ai.value = source
    initAiForm(source)
  }
  void loadAi()
}

async function saveAi(): Promise<void> {
  const current = ai.value
  if (!current || aiSaving.value) return
  aiSaveError.value = ''
  const firstRaw = aiForm.firstBuild.trim()
  const monthlyRaw = aiForm.monthly.trim()
  if (!firstRaw) {
    aiSaveError.value = '请填写首次建库预算'
    return
  }
  if (!monthlyRaw) {
    aiSaveError.value = '请填写月度预算'
    return
  }
  const firstBuild = Number(firstRaw)
  const monthly = Number(monthlyRaw)
  if (!Number.isFinite(firstBuild) || firstBuild < 0) {
    aiSaveError.value = '首次建库预算需为不小于 0 的数字'
    return
  }
  if (!Number.isFinite(monthly) || monthly < 0) {
    aiSaveError.value = '月度预算需为不小于 0 的数字'
    return
  }
  const payload: AiSettingsPatch = {}
  const roundedFirst = Math.round(firstBuild * 100) / 100
  const roundedMonthly = Math.round(monthly * 100) / 100
  if (roundedFirst !== current.first_build_budget_cny) payload.first_build_budget_cny = roundedFirst
  if (roundedMonthly !== current.monthly_budget_cny) payload.monthly_budget_cny = roundedMonthly
  if (aiForm.lookupMode && aiForm.lookupMode !== current.lookup_mode) payload.lookup_mode = aiForm.lookupMode
  // V1.1 月度调研设置
  const researchDay = Number(aiForm.researchDay)
  const researchHour = Number(aiForm.researchHour)
  if (!Number.isInteger(researchDay) || researchDay < 1 || researchDay > 28) {
    aiSaveError.value = '自动月报日期需为 1–28 的整数'
    return
  }
  if (!Number.isInteger(researchHour) || researchHour < 0 || researchHour > 23) {
    aiSaveError.value = '自动月报时间需为 0–23 的整数'
    return
  }
  const researchFocuses = aiForm.researchFocuses
    .split(/[\n,，;；]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0)
    .filter((item, index, arr) => arr.indexOf(item) === index)
  if (researchFocuses.length > 12) {
    aiSaveError.value = '关注方向最多填写 12 条'
    return
  }
  if (researchFocuses.some((item) => item.length > 60)) {
    aiSaveError.value = '每条关注方向请控制在 60 字以内'
    return
  }
  if (aiForm.researchEnabled !== current.research_enabled) payload.research_enabled = aiForm.researchEnabled
  if (researchDay !== current.research_day) payload.research_day = researchDay
  if (researchHour !== current.research_hour) payload.research_hour = researchHour
  if (JSON.stringify(researchFocuses) !== JSON.stringify(current.research_focuses ?? [])) {
    payload.research_focuses = researchFocuses
  }
  const researchMaxAttempts = Number(aiForm.researchMaxAttempts)
  const researchRetryDelay = Number(aiForm.researchRetryDelay)
  if (!Number.isInteger(researchMaxAttempts) || researchMaxAttempts < 1 || researchMaxAttempts > 5) {
    aiSaveError.value = '失败自动重试上限需为 1–5 的整数（含首次尝试）'
    return
  }
  if (!Number.isInteger(researchRetryDelay) || researchRetryDelay < 1 || researchRetryDelay > 1440) {
    aiSaveError.value = '重试间隔需为 1–1440 分钟的整数'
    return
  }
  if (researchMaxAttempts !== current.research_max_attempts) payload.research_max_attempts = researchMaxAttempts
  if (researchRetryDelay !== current.research_retry_delay_minutes) {
    payload.research_retry_delay_minutes = researchRetryDelay
  }
  const apiKey = aiForm.apiKey.trim()
  if (apiKey) {
    if (/\s/.test(apiKey)) {
      aiSaveError.value = 'API Key 不能包含空格或换行，请检查后重试'
      return
    }
    if (apiKey.length > 512) {
      aiSaveError.value = 'API Key 过长，请检查是否粘贴了多余内容'
      return
    }
    payload.api_key = apiKey
  }
  if (!Object.keys(payload).length) {
    showToast('没有修改任何设置', 'info')
    return
  }
  aiSaving.value = true
  try {
    const updated = await patchAiSettings(payload)
    ai.value = updated
    aiPreview.value = updated
    initAiForm(updated)
    showToast(apiKey ? '设置已保存，独立 API Key 已更新（下一任务生效）' : 'AI 设置已保存', 'success')
  } catch (err) {
    aiSaveError.value = errorMessageOf(err, '保存失败，请稍后重试')
  } finally {
    aiSaving.value = false
  }
}

async function sendNotifyTest(): Promise<void> {
  if (notifyTesting.value) return
  notifyTesting.value = true
  notifyTestMessage.value = ''
  notifyTestOk.value = false
  try {
    const result = await sendNotifyTestEmail()
    notifyTestOk.value = Boolean(result.sent)
    if (result.sent) {
      notifyTestMessage.value = `测试邮件已发送到：${(result.to || []).join('、') || '已配置收件人'}；请检查收件箱/垃圾邮件箱。`
      showToast('测试邮件已发送，请查收', 'success')
    } else {
      notifyTestMessage.value = `邮件未发送：${result.error || '未知原因'}`
      showToast('测试邮件未发送，请查看提示', 'error')
    }
  } catch (err) {
    notifyTestOk.value = false
    notifyTestMessage.value = errorMessageOf(err, '发送测试邮件失败，请稍后重试')
  } finally {
    notifyTesting.value = false
  }
}

/** 清除界面里保存的独立 Key，回退到专用环境变量（YIJIASHU_DEEPSEEK_API_KEY）或未配置。 */
async function clearApiKey(): Promise<void> {
  if (!ai.value || aiSaving.value || aiClearingKey.value) return
  aiSaveError.value = ''
  aiClearingKey.value = true
  try {
    const updated = await patchAiSettings({ api_key: '' })
    ai.value = updated
    aiPreview.value = updated
    initAiForm(updated)
    showToast(
      updated.api_key_source === 'env'
        ? '已清除界面保存的 Key，当前回退到专用环境变量 YIJIASHU_DEEPSEEK_API_KEY'
        : '已清除界面保存的 Key，当前未配置独立 API Key',
      'success',
    )
  } catch (err) {
    aiSaveError.value = errorMessageOf(err, '清除 API Key 失败，请稍后重试')
  } finally {
    aiClearingKey.value = false
  }
}

function purposeLabel(purpose: string): string {
  return USAGE_PURPOSE_LABEL[purpose] ?? purpose
}

function firstBuildSpent(cny: number | null | undefined): string {
  return `${formatCny(cny, 4)}（估算）`
}

/* ------------------------------ 占位功能 ------------------------------ */

interface PlaceholderContent {
  title: string
  tag: string
  desc: string
  points: string[]
  link?: { to: string; label: string }
}

/**
 * 仅「新书月报」保留 V1.1 占位；电子书补全、入库与卖出记录、数据导入与导出、
 * 备份与恢复已接入真实页面 / 弹层（V1.0 补齐）。
 */
const PLACEHOLDERS: Record<'monthly', PlaceholderContent> = {
  monthly: {
    title: '新书月报',
    tag: 'V1.1 开放',
    desc: '每月新书与新版推荐将在 V1.1 开放。当前不生成月报，也不展示任何虚构推荐。',
    points: ['每月 1 日 02:00（北京时间）自动生成', '主题新书 / 新版 / 作者新作 / 丛书补全 / 电子版线索', '来源可追溯的推荐理由与跨月去重'],
    link: { to: '/discover', label: '查看发现页规划' },
  },
}

const featureOpen = ref(false)
const feature = ref<PlaceholderContent>(PLACEHOLDERS.monthly)

function openPlaceholder(key: keyof typeof PLACEHOLDERS): void {
  feature.value = PLACEHOLDERS[key]
  featureOpen.value = true
}

/* ------------------------------ 备份与恢复弹层 ------------------------------ */

const backupOpen = ref(false)

const taxonomyOpen = ref(false)
const taxonomy = computed(() => auth.meta?.taxonomy ?? [])

function openTaxonomy(): void {
  taxonomyOpen.value = true
  if (!auth.meta) void loadMeta(true).catch(() => undefined)
}

/* ------------------------------ P0 提示开关 / 退出 ------------------------------ */

const p0BannerEnabled = ref(isP0BannerEnabled())

function toggleP0Banner(): void {
  p0BannerEnabled.value = !p0BannerEnabled.value
  setP0BannerEnabled(p0BannerEnabled.value)
  showToast(p0BannerEnabled.value ? '已开启书库顶部 P0 提示' : '已关闭书库顶部 P0 提示', 'info')
}

const logoutOpen = ref(false)
const logoutBusy = ref(false)

function openLogout(): void {
  logoutOpen.value = true
}

async function confirmLogout(): Promise<void> {
  if (logoutBusy.value) return
  logoutBusy.value = true
  try {
    await logoutUser()
    logoutOpen.value = false
    showToast('已退出登录', 'info')
    await router.replace('/login')
  } catch (err) {
    // logoutUser 的 finally 已清理本地登录态；即使网络异常也返回登录页。
    logoutOpen.value = false
    showToast('已退出本地登录；服务器会话可能仍有效', 'info')
    void err
    await router.replace('/login')
  } finally {
    logoutBusy.value = false
  }
}

/* ------------------------------ 初始化 ------------------------------ */

onMounted(() => {
  void refreshAll()
})
</script>

<template>
  <div class="page page--me me-page">
    <PageHeader title="我的">
      <template #right>
        <button type="button" class="icon-btn" aria-label="工作室成员" title="工作室成员" @click="openMembers">
          <Icon name="people" :size="21" />
        </button>
      </template>
    </PageHeader>

    <!-- 成员信息 -->
    <section class="me-profile" aria-label="成员信息">
      <span class="avatar">{{ avatarChar }}</span>
      <div class="me-profile__main">
        <div class="me-profile__name-row">
          <h2 class="me-profile__name">{{ displayName }}</h2>
          <span v-if="username" class="me-profile__username mono">@{{ username }}</span>
        </div>
        <p class="me-profile__sub">
          一架书工作室 · {{ memberCount !== null ? `${memberCount} 位成员` : '成员数加载中' }}
        </p>
      </div>
      <button type="button" class="btn btn--ghost btn--sm me-profile__members" @click="openMembers">
        <Icon name="people" :size="16" />成员
      </button>
    </section>

    <!-- 三项统计 -->
    <section class="me-stats" aria-label="藏书统计">
      <RouterLink :to="{ path: '/', query: { filter: 'on_shelf' } }" class="me-stat">
        <strong class="me-stat__value mono">{{ stats ? formatNumber(stats.on_shelf_copies) : '—' }}</strong>
        <span class="me-stat__label">在架册数<small>（册）</small></span>
      </RouterLink>
      <RouterLink :to="{ path: '/', query: { filter: 'key' } }" class="me-stat">
        <strong class="me-stat__value mono">{{ stats ? formatNumber(stats.key_editions) : '—' }}</strong>
        <span class="me-stat__label">重点图书<small>（种）</small></span>
      </RouterLink>
      <RouterLink :to="{ path: '/', query: { filter: 'ebook' } }" class="me-stat">
        <strong class="me-stat__value mono">{{ stats ? formatNumber(stats.ebook_editions) : '—' }}</strong>
        <span class="me-stat__label">已有电子版<small>（种）</small></span>
      </RouterLink>
    </section>
    <p class="me-stats__hint">在架按实体册数统计；重点、电子版按书目版本数统计。点击可跳转书库对应筛选。</p>

    <!-- P0 与 AI 摘要 -->
    <div class="me-cards">
      <section v-if="P0_ENABLED" class="me-card p0-card" aria-label="入库验证">
        <div class="me-card__head">
          <div class="me-card__title-wrap">
            <span class="me-card__icon me-card__icon--green"><Icon name="shield" :size="18" /></span>
            <h3 class="me-card__title">{{ activeBatch?.mode === 'shelf' ? 'A01 入库验证' : 'P0 真实验证' }}</h3>
          </div>
          <StatusPill
            v-if="activeBatch"
            :label="p0StatusLabel"
            :tone="p0Done ? 'green' : 'warn'"
            :dot="!p0Done"
            :pulse="!p0Done"
          />
          <span v-else class="tag tag--outline">暂无批次</span>
        </div>
        <template v-if="activeBatch">
          <p class="p0-card__name">{{ activeBatch.name }}</p>
          <div class="p0-card__progress-row">
            <span class="p0-card__count">
              已核对 <b class="mono">{{ p0Verified }}</b> / <span class="mono">{{ p0Target }}</span> 本
            </span>
            <span class="p0-card__percent mono">{{ p0Percent }}%</span>
          </div>
          <div class="progress" role="progressbar" :aria-valuenow="p0Verified" aria-valuemin="0" :aria-valuemax="p0Target" aria-label="P0 已核对进度">
            <i :style="{ width: `${p0Percent}%` }" />
          </div>
          <p class="me-card__hint">
            <template v-if="activeBatch.mode === 'shelf'">
              <template v-if="p0Done">{{ p0Target }} 本已全部核对，可查看采购结论并导出记录。</template>
              <template v-else>完成 {{ activeBatch.shelf_level_code || 'A01' }} 全部入库样本核对前，不会提前宣告通过或生成采购结论。</template>
            </template>
            <template v-else>
              <template v-if="p0Done">50 本已全部核对，可查看采购结论并导出记录。</template>
              <template v-else>完成 7 类、共 50 本样本核对前，不会提前宣告 P0 通过或生成采购结论。</template>
            </template>
          </p>
          <div class="me-card__foot">
            <RouterLink to="/p0" class="btn btn--soft btn--sm">
              {{ p0Done ? '查看结论与导出' : activeBatch.mode === 'shelf' ? '进入入库验证' : '进入 P0 验证' }}<Icon name="go" :size="14" />
            </RouterLink>
          </div>
        </template>
        <template v-else>
          <p class="me-card__hint">当前没有进行中的 P0 批次。可进入 P0 验证页查看历史批次或创建新批次。</p>
          <div class="me-card__foot">
            <RouterLink to="/p0" class="btn btn--outline btn--sm">进入 P0 验证</RouterLink>
          </div>
        </template>
      </section>

      <section class="me-card ai-card" aria-label="AI 服务与用量">
        <div class="me-card__head">
          <div class="me-card__title-wrap">
            <span class="me-card__icon"><Icon name="spark" :size="17" /></span>
            <h3 class="me-card__title">AI 服务与用量</h3>
          </div>
          <StatusPill
            v-if="aiInfo"
            :label="aiInfo.configured ? '已配置' : '未配置'"
            :tone="aiInfo.configured ? 'green' : 'danger'"
            :dot="true"
          />
        </div>
        <template v-if="aiInfo">
          <p class="ai-card__model">
            {{ aiInfo.provider === 'deepseek' ? 'DeepSeek' : aiInfo.provider }} · <span class="mono">{{ aiInfo.model }}</span>
          </p>
          <p class="ai-card__mode">查询方式：{{ lookupModeText }}</p>
          <template v-if="aiPreview">
            <div class="ai-card__budget">
              <div class="ai-card__budget-row">
                <span>首次建库已用</span>
                <span class="mono">{{ firstBuildSpent(aiPreview.first_build_spent_cny) }}</span>
              </div>
              <div class="ai-card__budget-row">
                <span>首次建库预算</span>
                <span class="mono">{{ formatCny(aiPreview.first_build_budget_cny, 2) }}</span>
              </div>
              <div class="ai-card__budget-row">
                <span>本月已用</span>
                <span class="mono">{{ formatCny(aiPreview.monthly_spent_cny, 4) }}（估算）</span>
              </div>
              <div class="ai-card__budget-row">
                <span>累计已用（含历史）</span>
                <span class="mono">{{ formatCny(aiPreview.total_spent_cny, 4) }}（{{ aiPreview.total_calls }} 次）</span>
              </div>
            </div>
            <div v-if="anyBudgetPaused" class="notice notice--warn" style="margin-top: 10px; padding: 8px 10px; font-size: 12px">
              <Icon name="alert" :size="14" class="notice__icon" />
              <div class="notice__body">预算已达上限，新的自动资料查询已暂停；提高预算后恢复。</div>
            </div>
          </template>
          <div v-if="!aiInfo.configured" class="notice notice--warn" style="margin-top: 10px; padding: 8px 10px; font-size: 12px">
            <Icon name="alert" :size="14" class="notice__icon" />
            <div class="notice__body">
              尚未配置图书工具独立 API Key，自动资料查询暂不可用；请点下方进入设置填写（不再与 DSH 共用 Key）。
            </div>
          </div>
          <p class="me-card__hint">{{ AI_BUDGET_NOTE }}</p>
          <div class="me-card__foot">
            <button type="button" class="btn btn--soft btn--sm" @click="openAi">
              查看用量、预算与 API Key 设置<Icon name="go" :size="14" />
            </button>
          </div>
        </template>
        <template v-else>
          <p class="me-card__hint">AI 服务信息尚未加载；可打开设置查看模型、密钥状态、用量与预算。</p>
          <div class="me-card__foot">
            <button type="button" class="btn btn--outline btn--sm" @click="openAi">打开 AI 设置</button>
          </div>
        </template>
      </section>
    </div>

    <!-- 设置分组 -->
    <div class="me-groups">
      <section class="me-group me-group--manage" aria-label="藏书管理">
        <h3 class="me-group__title">藏书管理</h3>
        <div class="setting-list">
          <button type="button" class="setting-row" @click="router.push('/ebooks')">
            <span class="setting-row__icon"><Icon name="file" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">电子书补全</span>
              <span class="setting-row__sub">PDF / EPUB 上传、在线阅读与补全清单</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
          <button type="button" class="setting-row" @click="openTaxonomy">
            <span class="setting-row__icon"><Icon name="tags" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">分类与标签</span>
              <span class="setting-row__sub">{{ taxonomy.length ? `${taxonomy.length} 个一级分类` : '查看分类体系' }}</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
          <button type="button" class="setting-row" @click="router.push('/history')">
            <span class="setting-row__icon"><Icon name="clock" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">入库与卖出记录</span>
              <span class="setting-row__sub">操作人、时间与全部修改历史（入库/移动/卖出/编辑等）</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
        </div>
      </section>

      <section class="me-group me-group--settings" aria-label="工作室设置">
        <h3 class="me-group__title">工作室设置</h3>
        <div class="setting-list">
          <button type="button" class="setting-row" @click="openAi">
            <span class="setting-row__icon"><Icon name="tune" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">AI 服务与用量</span>
              <span class="setting-row__sub">模型、预算、API Key 状态与最近调用</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
          <div v-if="P0_ENABLED" class="setting-row setting-row--static">
            <span class="setting-row__icon"><Icon name="bell" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">书库顶部 P0 提示</span>
              <span class="setting-row__sub">P0 未完成时在书库顶部显示轻量进度入口</span>
            </span>
            <button
              type="button"
              class="switch-btn"
              role="switch"
              :aria-checked="p0BannerEnabled"
              aria-label="书库顶部 P0 提示开关"
              :class="{ 'is-on': p0BannerEnabled }"
              @click="toggleP0Banner"
            >
              <span class="switch-btn__thumb" />
            </button>
          </div>
          <button type="button" class="setting-row" @click="router.push('/discover')">
            <span class="setting-row__icon"><Icon name="spark" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">新书月报与想买清单</span>
              <span class="setting-row__sub">发现页查看每月调研、AI 重点候选与想买清单</span>
            </span>
            <span class="tag tag--outline">V1.1</span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
          <button type="button" class="setting-row" @click="router.push('/data')">
            <span class="setting-row__icon"><Icon name="swap" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">数据导入与导出</span>
              <span class="setting-row__sub">Excel / CSV 批量导入、模板与藏书清单导出</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
          <button type="button" class="setting-row" @click="backupOpen = true">
            <span class="setting-row__icon"><Icon name="cloud" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">备份与恢复</span>
              <span class="setting-row__sub">每日备份、下载副本、恢复演练与部署端恢复说明</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
        </div>
      </section>

      <section class="me-group me-group--account" aria-label="账号与安全">
        <h3 class="me-group__title">账号</h3>
        <div class="setting-list">
          <button type="button" class="setting-row" @click="openMembers">
            <span class="setting-row__icon"><Icon name="people" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">工作室成员</span>
              <span class="setting-row__sub">{{ memberCount !== null ? `共 ${memberCount} 位成员` : '查看成员列表' }}</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
          <button type="button" class="setting-row" @click="openPassword">
            <span class="setting-row__icon"><Icon name="lock" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">修改密码</span>
              <span class="setting-row__sub">修改后其他设备上的会话失效</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
          <button type="button" class="setting-row setting-row--danger" @click="openLogout">
            <span class="setting-row__icon"><Icon name="logout" :size="18" /></span>
            <span class="setting-row__text">
              <span class="setting-row__label">退出登录</span>
              <span class="setting-row__sub">退出后需重新输入账号密码</span>
            </span>
            <Icon name="go" :size="15" class="setting-row__arrow" />
          </button>
        </div>
      </section>
    </div>

    <footer class="me-foot">
      <div class="me-foot__brand">
        <span class="me-foot__mark" aria-hidden="true">
          <span /><span /><span />
        </span>
        <span>一架书 · V{{ version }}</span>
      </div>
      <p>数据保存在工作室服务器；书库与 P0 数据不会缓存在浏览器离线存储中。所有 AI 费用均为估算，以服务商账单为准。</p>
    </footer>

    <!-- 成员列表 -->
    <BaseSheet
      :open="membersOpen"
      title="工作室成员"
      :subtitle="memberCount !== null ? `共 ${memberCount} 位成员 · 权限一致` : '共同管理藏书'"
      size="md"
      @close="membersOpen = false"
    >
      <div v-if="membersLoading && !members.length" class="loading-block">
        <span class="spinner" aria-hidden="true" />正在读取成员…
      </div>
      <div v-else-if="membersError && !members.length" class="empty" style="padding: 26px 12px">
        <p class="empty__title">成员列表加载失败</p>
        <p class="empty__desc">{{ membersError }}</p>
        <div class="empty__actions">
          <button type="button" class="btn btn--primary btn--sm" @click="loadMembers">重新加载</button>
        </div>
      </div>
      <template v-else>
        <div class="member-list">
          <div v-for="member in members" :key="member.id" class="member-row">
            <span class="avatar avatar--sm">{{ (member.display_name || member.username || '成').slice(0, 1) }}</span>
            <div class="member-row__main">
              <div class="member-row__name-row">
                <span class="member-row__name">{{ member.display_name }}</span>
                <span v-if="member.id === user?.id" class="tag tag--green">我</span>
              </div>
              <span class="member-row__user mono">@{{ member.username }}</span>
            </div>
            <StatusPill
              :label="member.active ? '正常' : '已停用'"
              :tone="member.active ? 'green' : 'muted'"
              :dot="true"
            />
          </div>
        </div>
        <div class="notice notice--mist" style="margin-top: 14px">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">
            成员新增、停用与显示名修改将在 V1.1 开放；当前账号由部署初始化创建，权限一致。
          </div>
        </div>
      </template>
      <template #footer>
        <button type="button" class="btn btn--outline" @click="openPassword">
          <Icon name="lock" :size="15" />修改我的密码
        </button>
        <button type="button" class="btn btn--primary" @click="membersOpen = false">知道了</button>
      </template>
    </BaseSheet>

    <!-- 修改密码 -->
    <BaseSheet
      :open="passwordOpen"
      title="修改密码"
      subtitle="修改成功后，其他设备上的登录会话将失效"
      size="sm"
      :dismissible="!passwordSaving"
      @close="closePassword"
    >
      <form class="password-form" novalidate @submit.prevent="submitPassword">
        <label class="form-field">
          <span class="form-label">当前密码</span>
          <input
            v-model="passwordForm.current"
            class="form-input"
            type="password"
            autocomplete="current-password"
            placeholder="输入当前密码"
            :disabled="passwordSaving"
          />
        </label>
        <label class="form-field">
          <span class="form-label">新密码 <span class="form-label__opt">至少 8 位</span></span>
          <input
            v-model="passwordForm.next"
            class="form-input"
            type="password"
            autocomplete="new-password"
            placeholder="输入新密码"
            :disabled="passwordSaving"
          />
        </label>
        <label class="form-field">
          <span class="form-label">确认新密码</span>
          <input
            v-model="passwordForm.confirm"
            class="form-input"
            type="password"
            autocomplete="new-password"
            placeholder="再次输入新密码"
            :disabled="passwordSaving"
          />
        </label>
        <div v-if="passwordError" class="form-error" role="alert">
          <Icon name="alert" :size="15" class="form-error__icon" />
          <span>{{ passwordError }}</span>
        </div>
        <p class="form-hint">请使用字母、数字与符号的组合；不要把密码告诉他人或写入浏览器。</p>
      </form>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="passwordSaving" @click="closePassword">取消</button>
        <button type="button" class="btn btn--primary" :disabled="passwordSaving" @click="submitPassword">
          <span v-if="passwordSaving" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ passwordSaving ? '提交中…' : '确认修改' }}
        </button>
      </template>
    </BaseSheet>

    <!-- AI 服务与用量 -->
    <BaseSheet
      :open="aiOpen"
      title="AI 服务与用量"
      subtitle="独立 API Key 只保存在服务端（或本机设置表），仅显示脱敏结果；金额均为估算"
      size="lg"
      :dismissible="!aiSaving"
      @close="aiOpen = false"
    >
      <template #head-extra>
        <button
          type="button"
          class="icon-btn icon-btn--sm"
          aria-label="刷新 AI 用量"
          title="刷新 AI 用量"
          :disabled="aiLoading"
          @click="loadAi()"
        >
          <span v-if="aiLoading" class="spinner spinner--sm" aria-hidden="true" />
          <Icon v-else name="refresh" :size="17" />
        </button>
      </template>

      <div v-if="aiLoading && !ai" class="loading-block">
        <span class="spinner" aria-hidden="true" />正在读取 AI 设置与用量…
      </div>
      <div v-else-if="aiError && !ai" class="empty" style="padding: 26px 12px">
        <p class="empty__title">AI 设置加载失败</p>
        <p class="empty__desc">{{ aiError }}</p>
        <div class="empty__actions">
          <button type="button" class="btn btn--primary btn--sm" @click="loadAi()">重新加载</button>
        </div>
      </div>
      <template v-else-if="ai">
        <div v-if="ai.budget_paused.first_build || ai.budget_paused.monthly" class="notice notice--warn" style="margin-bottom: 14px">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            <span class="notice__title">预算已达上限，新的自动资料查询已暂停。</span>
            <template v-if="ai.budget_paused.first_build">首次建库预算已用尽；</template>
            <template v-if="ai.budget_paused.monthly">月度预算已用尽；</template>
            扫码、查重、编辑资料与上架不受影响。提高预算并保存后恢复自动查询。
          </div>
        </div>

        <!-- 服务状态 -->
        <section class="ai-section">
          <div class="ai-service">
            <div class="ai-service__main">
              <span class="ai-service__name">
                {{ ai.provider === 'deepseek' ? 'DeepSeek' : ai.provider }}
                <span class="mono">{{ ai.model }}</span>
              </span>
              <span class="hint mono">{{ ai.base_url }}</span>
            </div>
            <StatusPill
              :label="ai.api_key_configured ? `已配置 · ${ai.api_key_masked || '已脱敏'}` : 'API Key 未配置'"
              :tone="ai.api_key_configured ? 'green' : 'danger'"
              :dot="true"
            />
          </div>
          <p class="form-hint" style="margin-top: 8px">
            当前独立 API Key 来源：<b>{{ ai.api_key_source_label }}</b>；只显示是否配置与脱敏结果，不会返回明文或写入浏览器存储。
          </p>
        </section>

        <!-- 独立 API Key 配置 -->
        <section class="ai-section" data-ai-key-section>
          <div class="section-head" style="margin-top: 0">
            <h3 class="section-title">图书工具独立 API Key</h3>
            <span class="tag tag--outline">与 DSH 分开</span>
          </div>
          <div class="notice notice--mist" style="margin-bottom: 10px">
            <Icon name="key" :size="16" class="notice__icon" />
            <div class="notice__body">
              此 Key 仅用于一架书（图书管理工具）的资料查询，<b>不再读取与 DSH 共用的 <span class="mono">DEEPSEEK_API_KEY</span></b>。
              请在 DeepSeek 控制台新建一把仅供本工具使用的 Key，粘贴到下方保存；保存后<b>下一个查询任务立即生效</b>，无需重启 worker。
              <template v-if="ai.api_key_source === 'settings'">当前界面已保存一把 Key（{{ ai.api_key_masked }}）。</template>
              <template v-else-if="ai.api_key_source === 'env'">当前使用专用环境变量 <span class="mono">{{ ai.api_key_env_name }}</span>（{{ ai.api_key_masked }}）。</template>
              <template v-else>当前尚未配置独立 Key，AI 资料查询暂不可用。</template>
            </div>
          </div>
          <div class="form-grid">
            <label class="form-field form-field--full">
              <span class="form-label">配置新的独立 DeepSeek API Key</span>
              <input
                v-model="aiForm.apiKey"
                class="form-input mono"
                type="password"
                name="ai-api-key"
                placeholder="粘贴新的 API Key（sk-...）；留空表示不修改当前 Key"
                autocomplete="off"
                autocapitalize="off"
                spellcheck="false"
                data-ai-key-input
                :disabled="aiSaving || aiClearingKey"
                @keydown.enter.prevent="saveAi"
              />
              <span class="form-hint">
                只保存在服务端（本机数据库设置表 / 专用环境变量），接口和日志只返回脱敏结果。历史累计估算：
                <b>{{ formatCny(ai.total_spent_cny, 4) }}</b>（{{ ai.total_calls }} 次调用，含切换前使用旧 Key 时期；以 DeepSeek 账单为准）。
              </span>
            </label>
          </div>
          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 2px">
            <button
              type="button"
              class="btn btn--outline btn--sm"
              :disabled="aiSaving || aiClearingKey || ai.api_key_source !== 'settings'"
              data-ai-key-clear
              @click="clearApiKey"
            >
              <span v-if="aiClearingKey" class="spinner spinner--sm" aria-hidden="true" />
              清除界面保存的 Key
            </button>
            <span class="form-hint">清除后回退到专用环境变量 {{ ai.api_key_env_name }}（如也未设置则为未配置）。</span>
          </div>
        </section>

        <!-- 预算 -->
        <section class="ai-section">
          <div class="section-head" style="margin-top: 0">
            <h3 class="section-title">预算与已用（估算）</h3>
            <span class="tag tag--outline">金额均为估算</span>
          </div>
          <div class="ai-budget-grid">
            <div class="ai-budget">
              <div class="ai-budget__head">
                <span class="ai-budget__label">首次建库预算</span>
                <StatusPill
                  :label="ai.budget_paused.first_build ? '已暂停' : '可用'"
                  :tone="ai.budget_paused.first_build ? 'warn' : 'green'"
                  :dot="true"
                />
              </div>
              <p class="ai-budget__main">
                <span class="ai-budget__used mono">{{ formatCny(ai.first_build_spent_cny, 4) }}</span>
                <span class="ai-budget__total mono">/ {{ formatCny(ai.first_build_budget_cny, 2) }}</span>
              </p>
              <div class="progress">
                <i
                  :style="{
                    width: `${Math.min(100, ai.first_build_budget_cny > 0 ? (ai.first_build_spent_cny / ai.first_build_budget_cny) * 100 : ai.first_build_spent_cny > 0 ? 100 : 0)}%`,
                  }"
                />
              </div>
              <p class="ai-budget__meta">
                已用（估算）· 共 {{ ai.first_build_calls }} 次调用 · 用于图书资料查询（含 P0、常规入库、重新获取）
              </p>
            </div>
            <div class="ai-budget">
              <div class="ai-budget__head">
                <span class="ai-budget__label">月度预算</span>
                <StatusPill
                  :label="ai.budget_paused.monthly ? '已暂停' : '可用'"
                  :tone="ai.budget_paused.monthly ? 'warn' : 'green'"
                  :dot="true"
                />
              </div>
              <p class="ai-budget__main">
                <span class="ai-budget__used mono">{{ formatCny(ai.monthly_spent_cny, 4) }}</span>
                <span class="ai-budget__total mono">/ {{ formatCny(ai.monthly_budget_cny, 2) }}</span>
              </p>
              <div class="progress">
                <i
                  :style="{
                    width: `${Math.min(100, ai.monthly_budget_cny > 0 ? (ai.monthly_spent_cny / ai.monthly_budget_cny) * 100 : ai.monthly_spent_cny > 0 ? 100 : 0)}%`,
                  }"
                />
              </div>
              <p class="ai-budget__meta">
                已用（估算）· 共 {{ ai.monthly_calls }} 次调用 · 用于后续月度调研等任务
              </p>
            </div>
          </div>
          <div class="notice notice--mist" style="margin-top: 10px">
            <Icon name="info" :size="16" class="notice__icon" />
            <div class="notice__body">
              预算规则：图书资料查询使用<strong>首次建库一次性预算</strong>；月度预算用于后续月度调研等任务。预算用尽只暂停新的自动资料查询，扫码、查重、编辑与上架不受影响。{{ AI_BUDGET_NOTE }}
            </div>
          </div>
        </section>

        <!-- 预算设置 -->
        <section class="ai-section">
          <div class="section-head" style="margin-top: 0">
            <h3 class="section-title">调整预算与查询方式</h3>
          </div>
          <div class="form-grid">
            <label class="form-field">
              <span class="form-label">首次建库预算（元）</span>
              <span class="input-affix">
                <span class="input-affix__prefix">¥</span>
                <input
                  v-model="aiForm.firstBuild"
                  class="form-input"
                  type="text"
                  inputmode="decimal"
                  placeholder="如 100"
                  :disabled="aiSaving"
                />
              </span>
              <span class="form-hint">默认 ¥100；设为 0 表示暂停新的资料查询。</span>
            </label>
            <label class="form-field">
              <span class="form-label">月度预算（元）</span>
              <span class="input-affix">
                <span class="input-affix__prefix">¥</span>
                <input
                  v-model="aiForm.monthly"
                  class="form-input"
                  type="text"
                  inputmode="decimal"
                  placeholder="如 10"
                  :disabled="aiSaving"
                />
              </span>
              <span class="form-hint">默认 ¥10；用于后续月度调研等任务。</span>
            </label>
            <label class="form-field form-field--full">
              <span class="form-label">资料查询方式</span>
              <select v-model="aiForm.lookupMode" class="form-select" :disabled="aiSaving">
                <option v-for="mode in aiLookupOptions" :key="mode.value" :value="mode.value">{{ mode.label }}</option>
              </select>
              <span class="form-hint">修改查询方式只影响之后新建的任务；已入队或进行中的任务按原方式执行。</span>
            </label>
          </div>
          <div v-if="aiSaveError" class="form-error" role="alert" style="margin-top: 2px">
            <Icon name="alert" :size="15" class="form-error__icon" />
            <span>{{ aiSaveError }}</span>
          </div>
        </section>

        <!-- V1.1 月度调研与自动月报 -->
        <section class="ai-section" data-ai-research-section>
          <div class="section-head" style="margin-top: 0">
            <h3 class="section-title">月度调研与自动月报</h3>
            <span class="tag tag--outline">V1.1</span>
          </div>
          <div class="notice notice--mist" style="margin-bottom: 10px">
            <Icon name="spark" :size="16" class="notice__icon" />
            <div class="notice__body">
              每月调研会联网检索新版、作者新作、主题新书、丛书补全与正版电子版线索，并给出 AI 重点候选（只提案，<b>不会自动改星标</b>）。
              生成内容会经过来源、去重与馆藏校验；无可靠结果时明确显示“无新增推荐”。自动月报使用月度预算。
            </div>
          </div>
          <div class="form-grid">
            <div class="form-field">
              <span class="form-label">自动生成月报</span>
              <button
                type="button"
                class="switch-btn"
                role="switch"
                :aria-checked="aiForm.researchEnabled"
                aria-label="自动生成月报开关"
                :class="{ 'is-on': aiForm.researchEnabled }"
                :disabled="aiSaving"
                data-ai-research-enabled
                @click="aiForm.researchEnabled = !aiForm.researchEnabled"
              >
                <span class="switch-btn__thumb" />
              </button>
              <span class="form-hint">关闭后不会自动调用 AI；仍可在“发现”页手动生成。</span>
            </div>
            <label class="form-field">
              <span class="form-label">每月日期</span>
              <select v-model="aiForm.researchDay" class="form-select" :disabled="aiSaving || !aiForm.researchEnabled" data-ai-research-day>
                <option v-for="day in 28" :key="day" :value="String(day)">{{ day }} 日</option>
              </select>
              <span class="form-hint">默认每月 1 日；仅支持 1–28 日。</span>
            </label>
            <label class="form-field">
              <span class="form-label">生成时间（北京时间）</span>
              <select v-model="aiForm.researchHour" class="form-select" :disabled="aiSaving || !aiForm.researchEnabled" data-ai-research-hour>
                <option v-for="hour in 24" :key="hour - 1" :value="String(hour - 1)">{{ String(hour - 1).padStart(2, '0') }}:00</option>
              </select>
              <span class="form-hint">默认 02:00；仅在当天设定时间之后触发。</span>
            </label>
            <label class="form-field">
              <span class="form-label">失败自动重试上限（含首次）</span>
              <select v-model="aiForm.researchMaxAttempts" class="form-select" :disabled="aiSaving || !aiForm.researchEnabled" data-ai-research-max-attempts>
                <option v-for="n in 5" :key="n" :value="String(n)">{{ n }} 次</option>
              </select>
              <span class="form-hint">默认 3；首次失败后按间隔自动重跑，连续失败达到上限即停止并发送邮件通知。</span>
            </label>
            <label class="form-field">
              <span class="form-label">重试间隔（分钟）</span>
              <input
                v-model="aiForm.researchRetryDelay"
                class="form-input"
                type="number"
                min="1"
                max="1440"
                step="1"
                inputmode="numeric"
                :disabled="aiSaving || !aiForm.researchEnabled"
                data-ai-research-retry-delay
              />
              <span class="form-hint">默认 15 分钟；每次失败后等待该间隔再重试。</span>
            </label>
            <label class="form-field form-field--full">
              <span class="form-label">关注方向（可选，每行一个，可带权重）</span>
              <textarea
                v-model="aiForm.researchFocuses"
                class="form-textarea"
                rows="3"
                placeholder="如：医院管理:5&#10;医疗政策:3&#10;医疗信息化"
                :disabled="aiSaving"
                data-ai-research-focuses
              />
              <span class="form-hint">最多 12 条；留空则按馆藏重点图书、高频分类与标签自动推导。修改后保存，下个月报生效。</span>
            </label>
          </div>
          <div class="notify-box" data-ai-notify-box>
            <div class="section-head" style="margin: 10px 0 6px">
              <h3 class="section-title" style="font-size: 14px">失败邮件通知</h3>
              <span class="tag tag--outline">SMTP · .env</span>
            </div>
            <div v-if="ai.notify_email_configured" class="notice notice--green" style="margin-bottom: 8px">
              <Icon name="checkCircle" :size="16" class="notice__icon" />
              <div class="notice__body">
                已配置：收件人 <b>{{ ai.notify_email_to.join('、') }}</b>；发件人 {{ ai.notify_email_from }}；SMTP {{ ai.smtp_host }}:{{ ai.smtp_port }}。
                自动月报连续失败达到重试上限时，会向该收件人发送排查提醒（不含 API Key / 提示词）。
              </div>
            </div>
            <div v-else class="notice notice--warn" style="margin-bottom: 8px">
              <Icon name="alert" :size="16" class="notice__icon" />
              <div class="notice__body">
                当前未配置邮件通知：连续失败达到重试上限后会停止自动重试，并在报告与审计中记录“邮件未发送”，但不会真正外发。
                请在 <span class="mono">app/backend/.env</span> 配置
                <span class="mono">SMTP_HOST / SMTP_PORT / SMTP_USERNAME / SMTP_PASSWORD / SMTP_FROM / SMTP_TO</span>
                （建议使用邮箱授权码/应用专用密码），保存后重启 API 与 worker。
              </div>
            </div>
            <div style="display: flex; align-items: center; flex-wrap: wrap; gap: 8px">
              <button
                type="button"
                class="btn btn--outline btn--sm"
                :disabled="notifyTesting || aiSaving"
                data-ai-notify-test
                @click="sendNotifyTest"
              >
                <span v-if="notifyTesting" class="spinner spinner--sm" aria-hidden="true" />
                <Icon v-else name="bell" :size="14" />发送测试邮件
              </button>
              <span class="form-hint">修改 .env 中的 SMTP 配置后需重启 API 与 worker；测试邮件按钮用于验证授权码与收件地址。</span>
            </div>
            <p
              v-if="notifyTestMessage"
              class="form-hint"
              :style="{ color: notifyTestOk ? 'var(--color-green, #12694d)' : 'var(--color-danger, #b42318)', marginTop: '6px' }"
              data-ai-notify-result
            >
              {{ notifyTestMessage }}
            </p>
          </div>
          <p class="form-hint" style="margin-top: 8px">
            自动月报只在所选日期当天、设定时间之后触发；如果当天电脑/worker 未运行，不会在其他日期补跑（避免启动时意外产生费用）。
            失败时按“重试间隔”自动重跑，连续失败达到“重试上限”后停止并发送邮件通知；重试不受配置日期限制。也可随时在“发现”页手动生成。
          </p>
        </section>

        <!-- 最近调用 -->
        <section class="ai-section">
          <div class="section-head" style="margin-top: 0">
            <h3 class="section-title">最近调用</h3>
            <span class="section-hint">按任务记录 · 费用为估算</span>
          </div>
          <div v-if="ai.recent_usage?.length" class="usage-list">
            <div v-for="usage in ai.recent_usage" :key="usage.id" class="usage-row">
              <div class="usage-row__main">
                <div class="usage-row__title">
                  <span class="usage-row__purpose">{{ purposeLabel(usage.purpose) }}</span>
                  <span class="tag tag--outline">{{ usage.model }}</span>
                  <span v-if="usage.job_id" class="usage-row__job mono">任务 #{{ usage.job_id }}</span>
                </div>
                <div class="usage-row__meta">
                  <span>输入 {{ formatNumber(usage.input_tokens) }} tokens</span>
                  <span>输出 {{ formatNumber(usage.output_tokens) }} tokens</span>
                  <template v-if="usage.cached_tokens"><span>缓存命中 {{ formatNumber(usage.cached_tokens) }}</span></template>
                  <template v-if="usage.search_requests"><span>检索 {{ usage.search_requests }} 次</span></template>
                  <span>{{ formatDateTime(usage.created_at) }}</span>
                </div>
              </div>
              <div class="usage-row__cost">
                <span class="mono">{{ formatCny(usage.cost_estimate, 4) }}</span>
                <small>估算</small>
              </div>
            </div>
          </div>
          <div v-else class="inline-empty" style="padding: 22px 12px">
            <Icon name="clock" :size="20" />
            <p class="inline-empty__title">暂无调用记录</p>
            <p class="inline-empty__desc">发起资料查询或 P0 验证后，这里会按任务显示 Token、检索次数与估算费用。</p>
          </div>
        </section>

        <!-- 计价口径 -->
        <section class="ai-section">
          <details class="pricing">
            <summary class="pricing__summary">
              计价口径与价格快照
              <Icon name="down" :size="14" />
            </summary>
            <p class="form-hint" style="margin: 8px 0 10px">{{ ai.pricing?.note }}</p>
            <div class="pricing__table">
              <div class="pricing__row pricing__row--head">
                <span>计费项</span>
                <span>高峰{{ ai.peak_pricing ? '（当前）' : '' }}</span>
                <span>空闲{{ ai.peak_pricing ? '' : '（当前）' }}</span>
              </div>
              <div class="pricing__row">
                <span>输入（未命中缓存）/ 百万 tokens</span>
                <span class="mono">{{ formatCny(ai.pricing?.peak?.input_cache_miss_per_m, 2) }}</span>
                <span class="mono">{{ formatCny(ai.pricing?.off_peak?.input_cache_miss_per_m, 2) }}</span>
              </div>
              <div class="pricing__row">
                <span>输入（命中缓存）/ 百万 tokens</span>
                <span class="mono">{{ formatCny(ai.pricing?.peak?.input_cache_hit_per_m, 2) }}</span>
                <span class="mono">{{ formatCny(ai.pricing?.off_peak?.input_cache_hit_per_m, 2) }}</span>
              </div>
              <div class="pricing__row">
                <span>输出 / 百万 tokens</span>
                <span class="mono">{{ formatCny(ai.pricing?.peak?.output_per_m, 2) }}</span>
                <span class="mono">{{ formatCny(ai.pricing?.off_peak?.output_per_m, 2) }}</span>
              </div>
              <div class="pricing__row">
                <span>Search API / 次成功请求</span>
                <span class="mono">{{ formatCny(ai.pricing?.peak?.search_per_request, 3) }}</span>
                <span class="mono">{{ formatCny(ai.pricing?.off_peak?.search_per_request, 3) }}</span>
              </div>
            </div>
            <p class="form-hint" style="margin-top: 8px">
              高峰/空闲按北京时间区分（工作日 9:00–12:00、14:00–18:00 为高峰）；实际以服务商账单为准，所有金额均为估算。
            </p>
          </details>
        </section>
      </template>

      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="aiSaving" @click="aiOpen = false">关闭</button>
        <button type="button" class="btn btn--primary" :disabled="!ai || aiSaving || aiLoading || aiClearingKey" @click="saveAi">
          <span v-if="aiSaving" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ aiSaving ? '保存中…' : '保存设置' }}
        </button>
      </template>
    </BaseSheet>

    <!-- 分类与标签（只读） -->
    <BaseSheet
      :open="taxonomyOpen"
      title="分类与标签"
      subtitle="分类体系只读展示；新增 / 重命名将在 V1.1 开放"
      size="md"
      @close="taxonomyOpen = false"
    >
      <div v-if="taxonomy.length" class="taxonomy-list">
        <div v-for="cat in taxonomy" :key="cat.id ?? cat.name" class="taxonomy-item">
          <div class="taxonomy-item__head">
            <span class="taxonomy-item__name">{{ cat.name }}</span>
            <span class="hint">{{ cat.children?.length ?? 0 }} 个二级分类</span>
          </div>
          <div v-if="cat.children?.length" class="chip-row" style="margin-top: 7px">
            <span v-for="child in cat.children" :key="child.id ?? child.name" class="tag">{{ child.name }}</span>
          </div>
        </div>
      </div>
      <div v-else class="inline-empty">
        <Icon name="tags" :size="22" />
        <p class="inline-empty__title">分类数据未加载</p>
        <p class="inline-empty__desc">可能尚未完成初始化或网络异常。</p>
        <button type="button" class="btn btn--outline btn--sm" @click="loadMeta(true).catch(() => undefined)">重新加载</button>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" @click="taxonomyOpen = false">知道了</button>
      </template>
    </BaseSheet>

    <!-- V1.1 占位说明 -->
    <BaseSheet
      :open="featureOpen"
      :title="feature.title"
      :subtitle="feature.tag"
      size="sm"
      @close="featureOpen = false"
    >
      <div class="feature-body">
        <div class="notice notice--green">
          <Icon name="info" :size="16" class="notice__icon" />
          <div class="notice__body">{{ feature.desc }}</div>
        </div>
        <ul class="feature-points">
          <li v-for="point in feature.points" :key="point">
            <Icon name="check" :size="14" /><span>{{ point }}</span>
          </li>
        </ul>
        <RouterLink
          v-if="feature.link"
          :to="feature.link.to"
          class="btn btn--soft btn--sm"
          @click="featureOpen = false"
        >
          {{ feature.link.label }}<Icon name="go" :size="14" />
        </RouterLink>
      </div>
      <template #footer>
        <button type="button" class="btn btn--primary" @click="featureOpen = false">知道了</button>
      </template>
    </BaseSheet>

    <!-- 备份与恢复（V1.0 补齐）：状态、立即备份、下载与恢复说明 -->
    <BackupSheet :open="backupOpen" @close="backupOpen = false" />

    <!-- 退出确认 -->
    <BaseSheet
      :open="logoutOpen"
      title="退出登录"
      size="sm"
      :dismissible="!logoutBusy"
      @close="logoutOpen = false"
    >
      <div class="logout-body">
        <p class="logout-body__text">确定要退出当前账号 <strong>{{ displayName }}</strong> 吗？</p>
        <p class="hint">退出后需要重新输入账号密码；本机 PWA 外壳缓存不包含藏书数据，服务端会话将被清除。</p>
      </div>
      <template #footer>
        <button type="button" class="btn btn--outline" :disabled="logoutBusy" @click="logoutOpen = false">取消</button>
        <button type="button" class="btn btn--danger" :disabled="logoutBusy" @click="confirmLogout">
          <span v-if="logoutBusy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
          {{ logoutBusy ? '退出中…' : '退出登录' }}
        </button>
      </template>
    </BaseSheet>
  </div>
</template>

<style scoped>
.me-page {
  padding-bottom: 36px;
}

.me-profile {
  display: flex;
  align-items: center;
  gap: 14px;
  margin: 6px 0 20px;
}

.me-profile__main {
  flex: 1;
  min-width: 0;
}

.me-profile__name-row {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px;
}

.me-profile__name {
  font-size: 20px;
  font-weight: 700;
  line-height: 1.35;
  letter-spacing: 0.1px;
}

.me-profile__username {
  font-size: 11.5px;
  color: var(--color-muted);
}

.me-profile__sub {
  margin-top: 2px;
  font-size: 12.5px;
  color: var(--color-muted);
  line-height: 1.5;
}

.me-profile__members {
  flex-shrink: 0;
  padding: 0 8px;
}

/* 统计 */
.me-stats {
  display: flex;
  padding: 16px 0;
  border-radius: 15px;
  background: var(--color-mist);
}

.me-stat {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
  padding: 0 6px;
  border-right: 1px solid #dce4de;
  text-align: center;
  transition: opacity 0.16s ease;
}

.me-stat:last-child {
  border-right: 0;
}

.me-stat:hover {
  opacity: 0.72;
}

.me-stat__value {
  font-family: var(--font-sans);
  font-size: 23px;
  font-weight: 750;
  line-height: 1.3;
  color: var(--color-ink);
  letter-spacing: -0.2px;
}

.me-stat__label {
  font-size: 12px;
  color: #4a544f;
  line-height: 1.45;
}

.me-stat__label small {
  font-size: 10.5px;
  color: #8a938e;
  margin-left: 1px;
}

.me-stats__hint {
  margin-top: 8px;
  font-size: 11px;
  line-height: 1.6;
  color: #98a19c;
}

/* P0 / AI 卡片 */
.me-cards {
  display: grid;
  grid-template-columns: 1fr;
  gap: 12px;
  margin-top: 18px;
}

.me-card {
  display: flex;
  flex-direction: column;
  padding: 15px 16px;
  border-radius: 15px;
  border: 1px solid var(--color-line);
  background: #fff;
}

.p0-card {
  background: #f4faf7;
  border-color: #dcefe6;
}

.me-card__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.me-card__title-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.me-card__icon {
  width: 32px;
  height: 32px;
  border-radius: 10px;
  background: var(--color-mist);
  color: #4d5953;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.me-card__icon--green {
  background: #e2f2eb;
  color: var(--color-green);
}

.me-card__title {
  font-size: 15px;
  font-weight: 700;
  line-height: 1.4;
  letter-spacing: 0.05px;
}

.p0-card__name {
  margin-top: 10px;
  font-size: 13px;
  font-weight: 550;
  color: #2c4b41;
  line-height: 1.5;
}

.p0-card__progress-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-top: 10px;
  font-size: 12px;
  color: #45675b;
}

.p0-card__count b {
  font-size: 16px;
  font-weight: 700;
  color: var(--color-green);
  margin: 0 1px;
}

.p0-card__percent {
  font-size: 12px;
  color: var(--color-green);
  font-weight: 600;
}

.progress {
  margin-top: 7px;
  height: 6px;
  border-radius: 3px;
  background: #dcebe4;
  overflow: hidden;
}

.progress > i {
  display: block;
  height: 100%;
  border-radius: 3px;
  background: var(--color-green);
  transition: width 0.35s ease;
}

.me-card__hint {
  margin-top: 9px;
  font-size: 11.5px;
  line-height: 1.65;
  color: #6b7872;
}

.me-card__foot {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
}

.ai-card__model {
  margin-top: 10px;
  font-size: 13.5px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--color-ink);
}

.ai-card__mode {
  margin-top: 3px;
  font-size: 12px;
  line-height: 1.55;
  color: var(--color-muted);
}

.ai-card__budget {
  margin-top: 10px;
  padding: 9px 11px;
  border-radius: 10px;
  background: var(--color-mist);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.ai-card__budget-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
  color: #4d5852;
  line-height: 1.55;
}

.ai-card__budget-row .mono {
  color: var(--color-ink);
  font-size: 11.5px;
}

/* 设置分组 */
.me-groups {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 20px;
  margin-top: 22px;
}

.me-group__title {
  margin-bottom: 6px;
  font-size: 13px;
  font-weight: 700;
  color: #3e4843;
  letter-spacing: 0.5px;
}

.setting-list {
  border-top: 1px solid var(--color-line);
}

.setting-row {
  display: flex;
  align-items: center;
  gap: 11px;
  width: 100%;
  min-height: 56px;
  padding: 9px 2px;
  border-bottom: 1px solid var(--color-line);
  text-align: left;
  transition: background 0.16s ease;
}

button.setting-row:hover {
  background: #fafbfa;
}

.setting-row__icon {
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: var(--color-mist);
  color: #55615b;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.setting-row__text {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.setting-row__label {
  font-size: 14px;
  font-weight: 550;
  line-height: 1.45;
  color: var(--color-ink);
}

.setting-row__sub {
  font-size: 11.5px;
  line-height: 1.45;
  color: var(--color-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.setting-row__arrow {
  color: #a2aba6;
  flex-shrink: 0;
}

.setting-row--danger .setting-row__label {
  color: var(--color-danger);
}

.setting-row--danger .setting-row__icon {
  background: var(--color-danger-soft);
  color: var(--color-danger);
}

.switch-btn {
  position: relative;
  width: 40px;
  height: 24px;
  border-radius: 12px;
  background: #d9dfdc;
  flex-shrink: 0;
  transition: background 0.16s ease;
}

.switch-btn.is-on {
  background: var(--color-green);
}

.switch-btn__thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: #fff;
  box-shadow: 0 1px 3px rgba(8, 26, 19, 0.22);
  transition: transform 0.16s ease;
}

.switch-btn.is-on .switch-btn__thumb {
  transform: translateX(16px);
}

/* 页脚 */
.me-foot {
  margin-top: 28px;
  padding-top: 18px;
  border-top: 1px solid var(--color-line);
}

.me-foot__brand {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 11.5px;
  font-weight: 600;
  color: #5b6560;
  letter-spacing: 0.4px;
}

.me-foot__mark {
  display: inline-flex;
  align-items: flex-end;
  gap: 1.5px;
  height: 13px;
}

.me-foot__mark span {
  width: 3.5px;
  height: 12px;
  border-radius: 1px;
  background: var(--color-ink);
}

.me-foot__mark span:nth-child(2) {
  height: 9px;
}

.me-foot__mark span:nth-child(3) {
  height: 11px;
  background: var(--color-green);
  transform: skew(10deg);
}

.me-foot p {
  margin-top: 7px;
  font-size: 11px;
  line-height: 1.7;
  color: #98a19c;
  max-width: 560px;
}

/* 弹层内 */
.member-list {
  border-top: 1px solid var(--color-line);
}

.member-row {
  display: flex;
  align-items: center;
  gap: 11px;
  min-height: 58px;
  padding: 9px 0;
  border-bottom: 1px solid var(--color-line);
}

.member-row__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.member-row__name-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.member-row__name {
  font-size: 14px;
  font-weight: 600;
  line-height: 1.45;
}

.member-row__user {
  font-size: 11.5px;
  color: var(--color-muted);
}

.password-form .form-field:last-of-type {
  margin-bottom: 10px;
}

.ai-section {
  padding: 15px 0;
  border-bottom: 1px solid var(--color-line);
}

.ai-section:first-of-type {
  padding-top: 2px;
}

.ai-section:last-of-type {
  border-bottom: 0;
  padding-bottom: 4px;
}

.ai-service {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.ai-service__main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.ai-service__name {
  font-size: 14px;
  font-weight: 600;
  line-height: 1.45;
}

.ai-service__name .mono {
  font-size: 12.5px;
  color: var(--color-muted);
  font-weight: 500;
  margin-left: 4px;
}

.ai-budget-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 10px;
}

.ai-budget {
  padding: 11px 12px;
  border-radius: 12px;
  background: var(--color-mist);
}

.ai-budget__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.ai-budget__label {
  font-size: 12.5px;
  font-weight: 600;
  color: #3f4a45;
}

.ai-budget__main {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 6px;
}

.ai-budget__used {
  font-size: 20px;
  font-weight: 750;
  color: var(--color-ink);
  line-height: 1.3;
}

.ai-budget__total {
  font-size: 12px;
  color: var(--color-muted);
}

.ai-budget .progress {
  background: #e2e8e5;
}

.ai-budget__meta {
  margin-top: 7px;
  font-size: 11px;
  line-height: 1.6;
  color: var(--color-muted);
}

.usage-list {
  border-top: 1px solid var(--color-line);
}

.usage-row {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  padding: 10px 0;
  border-bottom: 1px solid var(--color-line);
}

.usage-row__main {
  flex: 1;
  min-width: 0;
}

.usage-row__title {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
}

.usage-row__purpose {
  font-size: 13px;
  font-weight: 600;
  color: var(--color-ink);
  line-height: 1.45;
}

.usage-row__job {
  font-size: 10.5px;
  color: #98a19c;
}

.usage-row__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 9px;
  margin-top: 4px;
  font-size: 11px;
  line-height: 1.55;
  color: var(--color-muted);
}

.usage-row__cost {
  flex-shrink: 0;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 1px;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--color-ink);
  line-height: 1.4;
}

.usage-row__cost small {
  font-size: 10px;
  font-weight: 400;
  color: #98a19c;
}

.pricing {
  border-radius: 11px;
  background: var(--color-mist);
  padding: 10px 12px;
}

.pricing__summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 12.5px;
  font-weight: 600;
  color: #414c46;
  cursor: pointer;
  list-style: none;
}

.pricing__summary::-webkit-details-marker {
  display: none;
}

.pricing__summary .icon {
  transition: transform 0.16s ease;
}

.pricing[open] .pricing__summary .icon {
  transform: rotate(180deg);
}

.pricing__table {
  display: flex;
  flex-direction: column;
  gap: 0;
}

.pricing__row {
  display: grid;
  grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr) minmax(0, 1fr);
  gap: 6px;
  padding: 6px 0;
  border-bottom: 1px solid #e4e9e7;
  font-size: 11.5px;
  color: #4f5a55;
  line-height: 1.5;
}

.pricing__row:last-child {
  border-bottom: 0;
}

.pricing__row--head {
  font-weight: 600;
  color: var(--color-muted);
  font-size: 11px;
}

.pricing__row .mono {
  text-align: right;
}

.pricing__row span:first-child {
  padding-right: 4px;
}

.pricing__row--head span:first-child {
  padding-right: 0;
}

.feature-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  align-items: flex-start;
}

.feature-points {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.feature-points li {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  font-size: 13px;
  line-height: 1.6;
  color: #444e49;
}

.feature-points .icon {
  color: var(--color-green);
  margin-top: 2px;
  flex-shrink: 0;
}

.taxonomy-list {
  border-top: 1px solid var(--color-line);
}

.taxonomy-item {
  padding: 11px 0;
  border-bottom: 1px solid var(--color-line);
}

.taxonomy-item__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
}

.taxonomy-item__name {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--color-ink);
}

.logout-body__text {
  font-size: 14px;
  line-height: 1.7;
  color: var(--color-ink);
}

.logout-body .hint {
  margin-top: 6px;
}

@media (min-width: 640px) {
  .ai-budget-grid {
    grid-template-columns: 1fr 1fr;
  }
}

@media (min-width: 900px) {
  .me-cards {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  }

  .me-groups {
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    grid-template-areas:
      "manage settings"
      "account settings";
    align-items: start;
    gap: 20px 36px;
  }

  .me-group--manage {
    grid-area: manage;
  }

  .me-group--settings {
    grid-area: settings;
  }

  .me-group--account {
    grid-area: account;
  }

  .me-profile {
    margin-top: 10px;
  }
}
</style>
