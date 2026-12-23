<script setup lang="ts">
/**
 * 彻底删除书籍确认弹层（录入错误如 ISBN 扫错时的清理入口）。
 * - 仅当书目可删除（非 P0 冻结样本、无进行中查询任务）时可提交；
 * - 必须输入「删除」确认，二次确认后调用 DELETE /api/editions/{id}；
 * - 删除书目 + 全部实体册/电子书/封面/查询记录，不可恢复；操作审计保留。
 */
import { computed, ref, watch } from 'vue'
import BaseSheet from './BaseSheet.vue'
import Icon from './Icon.vue'
import { ApiError, deleteEdition } from '../api'
import type { DeleteEditionResponse, EditionDetail } from '../types'

const props = defineProps<{
  open: boolean
  edition: EditionDetail | null
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'deleted', result: DeleteEditionResponse): void
}>()

const CONFIRM_TEXT = '删除'
const confirmText = ref('')
const busy = ref(false)
const error = ref('')

watch(
  () => props.open,
  (open) => {
    if (open) {
      confirmText.value = ''
      error.value = ''
      busy.value = false
    }
  },
)

const blockedReason = computed(() => {
  if (!props.edition) return '书目不存在'
  if (props.edition.can_delete === false) {
    return props.edition.delete_block_reason || '当前状态下不能删除这本书。'
  }
  return ''
})

const canSubmit = computed(
  () =>
    !busy.value &&
    !!props.edition &&
    !blockedReason.value &&
    confirmText.value.trim() === CONFIRM_TEXT,
)

const authorsText = computed(() => {
  const authors = props.edition?.authors ?? []
  return authors
    .map((a) => (a.role ? `${a.name} ${a.role}` : a.name))
    .filter(Boolean)
    .join('、')
})

function errorMessageOf(err: unknown, fallback: string): string {
  if (err instanceof ApiError) return err.message || fallback
  return fallback
}

function onClose(): void {
  if (busy.value) return
  emit('close')
}

async function submit(): Promise<void> {
  if (!canSubmit.value || !props.edition) return
  busy.value = true
  error.value = ''
  try {
    const result = await deleteEdition(props.edition.id, confirmText.value.trim())
    busy.value = false
    emit('deleted', result)
  } catch (err) {
    error.value = errorMessageOf(err, '删除失败，请稍后重试')
    busy.value = false
  }
}
</script>

<template>
  <BaseSheet
    :open="open"
    title="彻底删除这本书？"
    subtitle="删除后不可恢复；操作审计会保留"
    size="sm"
    :dismissible="!busy"
    :close-on-overlay="!busy"
    @close="onClose"
  >
    <div v-if="edition" class="delete-book" data-delete-book>
      <div class="notice notice--warn">
        <Icon name="alert" :size="16" class="notice__icon" />
        <div class="notice__body">
          这是<strong>不可恢复</strong>的彻底删除：用于清理 ISBN 扫错、重复录入等错误书目。
          若只是卖出/买错，请返回详情使用「标记已卖出」，不要删除。
        </div>
      </div>

      <div class="delete-book__book">
        <p class="delete-book__title">{{ edition.title || '书名待补充' }}</p>
        <p class="delete-book__meta">
          <span class="mono">{{ edition.isbn13 || '无 ISBN' }}</span>
          <template v-if="authorsText"> · {{ authorsText }}</template>
        </p>
      </div>

      <ul class="delete-book__list">
        <li>书目资料、作者/标签关联</li>
        <li>
          全部实体册 <strong>{{ edition.copy_count }}</strong> 册
          <span class="delete-book__sub">
            （在架 {{ edition.on_shelf_count }} 册、已卖出 {{ edition.sold_count }} 册、未收藏
            {{ edition.uncollected_count }} 册）
          </span>
        </li>
        <li>
          电子书文件 <strong>{{ edition.ebooks?.length ?? 0 }}</strong> 个
          <span class="delete-book__sub">与封面（如已上传）</span>
        </li>
        <li>查询任务与查询结果；在架书删除后，所在层会重新连续编号</li>
        <li class="delete-book__keep">
          保留：操作记录（操作人/时间/删除前快照）与扫码流水原始条码；AI 用量费用记录保留
        </li>
      </ul>

      <div v-if="blockedReason" class="notice notice--danger" role="alert">
        <Icon name="lock" :size="16" class="notice__icon" />
        <div class="notice__body">{{ blockedReason }}</div>
      </div>

      <template v-else>
        <label class="form-field delete-book__confirm">
          <span class="form-label">
            请输入「{{ CONFIRM_TEXT }}」确认彻底删除
            <span class="form-label__opt">删除后无法还原</span>
          </span>
          <input
            v-model="confirmText"
            class="form-input"
            type="text"
            autocomplete="off"
            maxlength="8"
            :placeholder="`输入 ${CONFIRM_TEXT}`"
            :disabled="busy"
            data-delete-confirm
            @keyup.enter="submit"
          />
        </label>
        <p class="hint">
          确认删除后，该书不会再出现在书库、书架、电子书清单与任何筛选中；若之后重新录入同一 ISBN，会作为新书创建。
        </p>
      </template>

      <p v-if="error" class="form-error" role="alert">
        <Icon name="alert" :size="14" class="form-error__icon" /><span>{{ error }}</span>
      </p>
    </div>

    <template #footer>
      <button type="button" class="btn btn--outline" :disabled="busy" @click="onClose">取消</button>
      <button
        type="button"
        class="btn btn--danger"
        :disabled="!canSubmit"
        data-delete-submit
        @click="submit"
      >
        <span v-if="busy" class="spinner spinner--light spinner--sm" aria-hidden="true" />
        <Icon v-else name="trash" :size="15" />
        {{ busy ? '正在删除…' : '彻底删除' }}
      </button>
    </template>
  </BaseSheet>
</template>

<style scoped>
.delete-book {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.delete-book__book {
  padding: 11px 13px;
  border-radius: 12px;
  background: var(--color-mist, #f4f7f5);
  border: 1px solid var(--color-line, #e5ebe7);
}

.delete-book__title {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.delete-book__meta {
  margin: 4px 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--color-muted, #6b7670);
  overflow-wrap: anywhere;
}

.delete-book__list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 7px;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--color-text, #24302a);
}

.delete-book__list li {
  position: relative;
  padding-left: 15px;
}

.delete-book__list li::before {
  content: '';
  position: absolute;
  left: 3px;
  top: 0.68em;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--color-danger, #c0392b);
}

.delete-book__sub {
  color: var(--color-muted, #6b7670);
}

.delete-book__list .delete-book__keep {
  color: var(--color-muted, #6b7670);
}

.delete-book__list .delete-book__keep::before {
  background: var(--color-green, #1f7a5c);
}

.delete-book__confirm {
  margin-top: 2px;
}
</style>
