<script setup lang="ts">
/**
 * 实体册操作弹层（V1.0 补齐）：
 * - move 移动位置 / reshelve 重新上架：选择目标层（层位列表 + 当前册数），重新上架不选层不可提交；
 * - sell 标记已卖出：二次确认 + 可选备注；
 * - volume 编辑分册标签：同一 ISBN 多册互不影响，留空清除。
 * 供 BookDetailView 与 ShelvesView 复用；成功后 emit done，由父组件刷新详情/层书单。
 */
import { computed, ref, watch } from 'vue'
import BaseSheet from './BaseSheet.vue'
import Icon from './Icon.vue'
import { moveCopy, patchCopyVolumeLabel, reshelveCopy, sellCopy } from '../api'
import type { Copy, CopyOperationMode, CopyOperationTarget, EditionDetail, Shelf } from '../types'
import { formatMonth } from '../utils'

const props = withDefaults(
  defineProps<{
    open: boolean
    mode: CopyOperationMode | null
    target: CopyOperationTarget | null
    shelves: Shelf[]
    bookTitle?: string
    shelvesLoading?: boolean
    shelvesError?: string
  }>(),
  {
    bookTitle: '',
    shelvesLoading: false,
    shelvesError: '',
  },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'done', payload: { mode: CopyOperationMode; copy: Copy; edition?: EditionDetail }): void
  (e: 'retry-shelves'): void
}>()

interface LevelOption {
  code: string
  level_no: number
  shelfCode: string
  shelfName: string
  book_count: number
  current: boolean
  original: boolean
}

const targetLevel = ref('')
const note = ref('')
const volumeLabel = ref('')
const busy = ref(false)
const error = ref('')

const levelOptions = computed<LevelOption[]>(() => {
  const list: LevelOption[] = []
  for (const shelf of props.shelves) {
    for (const level of shelf.levels ?? []) {
      list.push({
        code: level.code,
        level_no: level.level_no,
        shelfCode: shelf.code,
        shelfName: shelf.name,
        book_count: level.book_count ?? 0,
        current: Boolean(props.target?.shelf_level_code) && level.code === props.target?.shelf_level_code,
        original: Boolean(props.target?.last_location_code) && level.code === props.target?.last_location_code,
      })
    }
  }
  return list.sort((a, b) => a.shelfCode.localeCompare(b.shelfCode) || a.level_no - b.level_no)
})

const modeKey = computed<CopyOperationMode>(() => props.mode ?? 'move')

const title = computed(() => {
  if (props.mode === 'move') return '移动位置'
  if (props.mode === 'reshelve') return '重新上架'
  if (props.mode === 'sell') return '确认标记为已卖出？'
  return '编辑分册标签'
})

const copyLabel = computed(() => {
  const label = props.target?.volume_label?.trim()
  return label ? `分册「${label}」` : '普通本（未设分册标签）'
})

const copySummary = computed(() => {
  const target = props.target
  if (!target) return ''
  if (target.status === 'sold') {
    const parts = ['已卖出']
    if (target.last_location_code) parts.push(`原位置 ${target.last_location_code}`)
    if (target.sold_at) parts.push(`售出 ${formatMonth(target.sold_at)}`)
    return parts.join(' · ')
  }
  if (target.status === 'uncollected') return '未收藏（无架位）'
  const loc = target.location_label || target.shelf_level_code || '在架'
  return `${copyLabel.value} · ${loc}`
})

const subtitle = computed(() => {
  if (props.mode === 'sell') {
    const book = props.bookTitle ? `《${props.bookTitle}》` : '当前图书'
    return `${book} · ${copySummary.value}`
  }
  if (props.mode === 'volume') {
    const book = props.bookTitle ? `《${props.bookTitle}》` : '当前图书'
    return `${book} · ${copyLabel.value}`
  }
  return props.bookTitle ? `《${props.bookTitle}》 · ${copySummary.value}` : copySummary.value
})

const submitText = computed(() => {
  if (props.mode === 'move') return '确认移动'
  if (props.mode === 'reshelve') return '确认上架'
  if (props.mode === 'sell') return '确认卖出'
  return '保存标签'
})

const busyText = computed(() => {
  if (props.mode === 'move') return '移动中…'
  if (props.mode === 'reshelve') return '上架中…'
  if (props.mode === 'sell') return '处理中…'
  return '保存中…'
})

const canSubmit = computed(() => {
  if (busy.value) return false
  if (!props.target || !props.mode) return false
  if (props.mode === 'move' || props.mode === 'reshelve') return Boolean(targetLevel.value)
  return true
})

watch(
  () => [props.open, props.mode, props.target?.id] as const,
  ([open]) => {
    if (!open) return
    error.value = ''
    busy.value = false
    note.value = ''
    volumeLabel.value = props.target?.volume_label ?? ''
    targetLevel.value = props.mode === 'move' ? (props.target?.shelf_level_code ?? '') : ''
  },
  { immediate: true },
)

function onClose(): void {
  if (busy.value) return
  emit('close')
}

async function submit(): Promise<void> {
  const target = props.target
  const mode = props.mode
  if (busy.value || !target || !mode) return
  error.value = ''
  if (mode === 'move' || mode === 'reshelve') {
    if (!targetLevel.value) {
      error.value = mode === 'reshelve' ? '重新上架必须选择目标层位' : '请选择目标层位'
      return
    }
  }
  if (mode === 'sell' && note.value.trim().length > 500) {
    error.value = '卖出备注不能超过 500 字'
    return
  }
  if (mode === 'volume' && volumeLabel.value.trim().length > 64) {
    error.value = '分册标签不能超过 64 个字'
    return
  }
  busy.value = true
  try {
    let result: { copy: Copy; edition?: EditionDetail }
    if (mode === 'move') {
      result = await moveCopy(target.id, targetLevel.value)
    } else if (mode === 'reshelve') {
      result = await reshelveCopy(target.id, targetLevel.value)
    } else if (mode === 'sell') {
      result = await sellCopy(target.id, note.value.trim() || null)
    } else {
      result = await patchCopyVolumeLabel(target.id, volumeLabel.value.trim() || null)
    }
    emit('done', { mode, copy: result.copy, edition: result.edition })
  } catch (err) {
    error.value = err instanceof Error && err.message ? err.message : '操作失败，请稍后重试'
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <BaseSheet
    :open="open"
    :title="title"
    :subtitle="subtitle"
    size="md"
    :dismissible="!busy"
    @close="onClose"
  >
    <div class="copy-op" :data-copy-op="modeKey">
      <!-- 目标册摘要（卖出 / 分册标签） -->
      <div v-if="mode === 'sell' || mode === 'volume'" class="copy-op__target">
        <span class="copy-op__target-icon">
          <Icon :name="mode === 'sell' ? 'mark' : 'tags'" :size="18" />
        </span>
        <span class="copy-op__target-text">
          <b>{{ props.target?.volume_label ? `分册「${props.target.volume_label}」` : '普通本' }}</b>
          <span class="copy-op__target-meta">{{ copySummary }}</span>
        </span>
      </div>

      <!-- 移动 / 重新上架：层位选择 -->
      <template v-if="mode === 'move' || mode === 'reshelve'">
        <div class="notice" :class="mode === 'reshelve' ? 'notice--green' : 'notice--mist'">
          <Icon :name="mode === 'reshelve' ? 'case' : 'swap'" :size="16" class="notice__icon" />
          <div class="notice__body">
            <template v-if="mode === 'move'">
              选择目标层；选择当前层（{{ props.target?.shelf_level_code || '—' }}）会把该册移到本层末尾。移动后源层与目标层都会重新从 1 连续编号。
            </template>
            <template v-else>
              重新上架必须选择一个目标层；上架后追加到该层末尾，原位置（{{ props.target?.last_location_code || '—' }}）与售出记录保留在操作记录中。
            </template>
          </div>
        </div>

        <div v-if="mode === 'reshelve' && (props.target?.sold_at || props.target?.sold_note)" class="copy-op__soldinfo">
          <template v-if="props.target?.sold_at">售出时间：{{ formatMonth(props.target.sold_at) }}</template>
          <template v-if="props.target?.sold_at && props.target?.sold_note"> · </template>
          <template v-if="props.target?.sold_note">卖出备注：{{ props.target.sold_note }}</template>
        </div>

        <div class="copy-op__label">
          <span class="form-label">
            {{ mode === 'reshelve' ? '选择上架层位' : '选择目标层位' }}
            <span class="form-label__opt">必选</span>
          </span>
          <span v-if="targetLevel" class="copy-op__picked">已选 <b class="mono">{{ targetLevel }}</b></span>
        </div>

        <div v-if="shelvesLoading" class="copy-op__levels-state">
          <span class="spinner spinner--sm" aria-hidden="true" />正在加载层位与当前册数…
        </div>
        <div v-else-if="shelvesError" class="copy-op__levels-state copy-op__levels-state--error">
          <span>{{ shelvesError }}</span>
          <button type="button" class="btn btn--outline btn--xs" @click="emit('retry-shelves')">重新加载</button>
        </div>
        <div v-else-if="!levelOptions.length" class="copy-op__levels-state">暂无可选层位，请先到书架页新增层。</div>
        <div v-else class="level-pick" role="group" :aria-label="mode === 'reshelve' ? '选择上架层位' : '选择目标层位'">
          <button
            v-for="level in levelOptions"
            :key="level.code"
            type="button"
            class="level-pick__item"
            :class="{ 'is-active': targetLevel === level.code, 'is-current': level.current }"
            :aria-pressed="targetLevel === level.code"
            :disabled="busy"
            @click="targetLevel = level.code"
          >
            <span class="level-pick__code mono">{{ level.code }}</span>
            <span class="level-pick__meta">{{ level.book_count }} 册</span>
            <span v-if="level.current" class="level-pick__tag">当前</span>
            <span v-else-if="level.original" class="level-pick__tag">原位置</span>
          </button>
        </div>
        <p class="hint">
          层位按架号与层号排列；各层当前册数见标注。{{ mode === 'reshelve' ? '未选择层位时无法提交。' : '' }}
        </p>
      </template>

      <!-- 标记已卖出：二次确认 + 备注 -->
      <template v-else-if="mode === 'sell'">
        <div class="notice notice--warn">
          <Icon name="alert" :size="16" class="notice__icon" />
          <div class="notice__body">
            卖出后会从当前层位移除并标记为<strong>已卖出</strong>；<strong>书目资料、重点标记、电子书与操作记录都会保留</strong>，可随时在「已卖出」中查看并重新上架。请确认这是二次确认操作。
          </div>
        </div>
        <label class="form-field">
          <span class="form-label">卖出备注 <span class="form-label__opt">选填 · 最多 500 字</span></span>
          <textarea
            v-model="note"
            class="form-textarea"
            rows="2"
            maxlength="500"
            placeholder="如：售给同学 / 二手平台回收 / 捐赠（仅记录在操作记录中）"
            :disabled="busy"
          />
        </label>
        <p class="hint">确认后书库「已卖出」可筛选到该书，并显示原位置与售出月份；本操作可在操作记录中追溯。</p>
      </template>

      <!-- 编辑分册标签 -->
      <template v-else-if="mode === 'volume'">
        <label class="form-field">
          <span class="form-label">分册标签 <span class="form-label__opt">可选 · 最多 64 字</span></span>
          <div class="copy-op__volume-input">
            <input
              v-model="volumeLabel"
              class="form-input"
              type="text"
              maxlength="64"
              placeholder="如：上册 / 第2分册 / 配套习题册"
              :disabled="busy"
            />
            <button
              v-if="volumeLabel"
              type="button"
              class="btn btn--outline btn--sm"
              :disabled="busy"
              @click="volumeLabel = ''"
            >
              清空
            </button>
          </div>
        </label>
        <p class="hint">
          同一 ISBN 的多册可分别设置标签（如 上册 / 下册），并各自独立移动、卖出、重新上架；留空保存即清除标签。
        </p>
      </template>

      <p v-if="error" class="form-error" role="alert">
        <Icon name="alert" :size="14" class="form-error__icon" />
        <span>{{ error }}</span>
      </p>
    </div>

    <template #footer>
      <button type="button" class="btn btn--outline" :disabled="busy" @click="onClose">取消</button>
      <button type="button" class="btn btn--primary" :disabled="!canSubmit" @click="submit">
        <span v-if="busy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
        {{ busy ? busyText : submitText }}
      </button>
    </template>
  </BaseSheet>
</template>

<style scoped>
.copy-op {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.copy-op__target {
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 11px 12px;
  border: 1px solid var(--color-line);
  border-radius: 13px;
  background: var(--color-mist);
}

.copy-op__target-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: #fff;
  color: var(--color-green);
  flex-shrink: 0;
}

.copy-op__target-text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.copy-op__target-text b {
  font-size: 13.5px;
  font-weight: 650;
  color: var(--color-ink);
}

.copy-op__target-meta {
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.45;
}

.copy-op__soldinfo {
  font-size: 12.5px;
  color: #6b5a34;
  background: #fbf7ec;
  border: 1px solid #f0e6cd;
  border-radius: 10px;
  padding: 8px 10px;
  line-height: 1.5;
}

.copy-op__label {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 2px;
}

.copy-op__picked {
  font-size: 12px;
  color: var(--color-muted);
}

.copy-op__picked b {
  color: var(--color-green);
  font-weight: 650;
}

.copy-op__levels-state {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 16px 12px;
  border: 1px dashed var(--color-outline);
  border-radius: 12px;
  font-size: 12.5px;
  color: var(--color-muted);
  line-height: 1.5;
}

.copy-op__levels-state--error {
  flex-wrap: wrap;
  border-color: #f0c9c4;
  background: #fdf6f5;
  color: var(--color-danger);
}

.level-pick {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}

.level-pick__item {
  position: relative;
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 2px;
  min-height: 52px;
  padding: 9px 10px;
  border: 1px solid var(--color-outline);
  border-radius: 11px;
  background: #fff;
  color: var(--color-ink);
  text-align: left;
  transition: border-color 0.15s ease, background 0.15s ease;
}

.level-pick__item:hover:not(:disabled) {
  border-color: #b9cdc4;
  background: #fbfdfc;
}

.level-pick__item.is-active {
  border-color: var(--color-green);
  background: var(--color-green-soft);
  box-shadow: inset 0 0 0 1px var(--color-green);
}

.level-pick__item:disabled {
  opacity: 0.62;
}

.level-pick__code {
  font-size: 13.5px;
  font-weight: 650;
  letter-spacing: 0.02em;
}

.level-pick__meta {
  font-size: 11.5px;
  color: var(--color-muted);
}

.level-pick__tag {
  position: absolute;
  top: 6px;
  right: 7px;
  padding: 1px 5px;
  border-radius: 5px;
  font-size: 10px;
  line-height: 1.5;
  background: #eef2f0;
  color: #5f6d66;
}

.level-pick__item.is-active .level-pick__tag {
  background: #fff;
  color: var(--color-green);
}

.copy-op__volume-input {
  display: flex;
  align-items: center;
  gap: 8px;
}

.copy-op__volume-input .form-input {
  flex: 1;
  min-width: 0;
}

.copy-op__volume-input .btn {
  flex-shrink: 0;
}

@media (min-width: 768px) {
  .level-pick {
    grid-template-columns: repeat(4, minmax(0, 1fr));
  }
}
</style>
