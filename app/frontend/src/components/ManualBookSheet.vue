<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import BaseSheet from './BaseSheet.vue'
import Icon from './Icon.vue'
import RolePicker from './RolePicker.vue'
import { ApiError, createManualEdition, getShelves, uploadEditionCover } from '../api'
import { auth, loadMeta } from '../auth'
import { showToast } from '../toast'
import type { Copy, EditionDetail, Shelf } from '../types'
import { prepareCoverFile } from '../utils/image'
import { uuid } from '../utils'

/**
 * 无 ISBN 图书手动入库：
 * - 不要求/不生成 ISBN，不创建联网查询任务；所有信息由用户手动填写；
 * - 保存时创建书目 + 在架实体册（追加到所选架层最右侧）；
 * - 可选拍照/相册封面：先创建书目，再用现有手动封面上传接口保存；失败不阻塞入库。
 */
const props = withDefaults(
  defineProps<{
    open: boolean
    defaultLevel?: string
  }>(),
  { defaultLevel: '' },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'created', edition: EditionDetail, copy: Copy | null): void
}>()

const form = reactive({
  title: '',
  subtitle: '',
  authors: [{ name: '', role: '' }] as { name: string; role: string }[],
  publisher: '',
  publish_date: '',
  edition_statement: '',
  binding: '',
  pages: '',
  price: '',
  language: 'zh-CN',
  category_l1: '',
  category_l2: '',
  tagsText: '',
  description: '',
  shelf_level_code: '',
})

const shelves = ref<Shelf[]>([])
const shelvesLoading = ref(false)
const shelvesError = ref('')
const saving = ref(false)
const error = ref('')

const coverFile = ref<File | null>(null)
const coverPreview = ref('')
const coverProcessing = ref(false)
const coverError = ref('')
const fileInput = ref<HTMLInputElement | null>(null)
const cameraInput = ref<HTMLInputElement | null>(null)

const levels = computed(() =>
  [...shelves.value]
    .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0))
    .flatMap((shelf) =>
      [...(shelf.levels ?? [])]
        .sort((a, b) => (a.level_no ?? 0) - (b.level_no ?? 0))
        .map((level) => ({
          code: level.code,
          shelfCode: shelf.code,
          levelNo: level.level_no,
          bookCount: level.book_count ?? 0,
        })),
    ),
)

const NONE_LEVEL = '__none__'
const selectedLevel = computed(() => levels.value.find((level) => level.code === form.shelf_level_code) ?? null)
const saveUncollected = computed(() => form.shelf_level_code === NONE_LEVEL)
const taxonomy = computed(() => auth.meta?.taxonomy ?? [])
const l2Options = computed(() => {
  const root = taxonomy.value.find((item) => item.name === form.category_l1)
  return root?.children ?? []
})
const busy = computed(() => saving.value || coverProcessing.value)
const canSubmit = computed(
  () =>
    !busy.value &&
    form.title.trim().length > 0 &&
    (saveUncollected.value || Boolean(selectedLevel.value)),
)

function cleanupCover(): void {
  if (coverPreview.value) {
    URL.revokeObjectURL(coverPreview.value)
    coverPreview.value = ''
  }
  coverFile.value = null
  coverError.value = ''
}

function resetForm(): void {
  form.title = ''
  form.subtitle = ''
  form.authors = [{ name: '', role: '' }]
  form.publisher = ''
  form.publish_date = ''
  form.edition_statement = ''
  form.binding = ''
  form.pages = ''
  form.price = ''
  form.language = 'zh-CN'
  form.category_l1 = ''
  form.category_l2 = ''
  form.tagsText = ''
  form.description = ''
  form.shelf_level_code = ''
  error.value = ''
  coverError.value = ''
  saving.value = false
  coverProcessing.value = false
  cleanupCover()
}

async function loadShelves(): Promise<void> {
  shelvesLoading.value = true
  shelvesError.value = ''
  try {
    const response = await getShelves()
    shelves.value = response.items ?? []
    if (!form.shelf_level_code) {
      const candidate = (props.defaultLevel || '').trim().toUpperCase()
      if (candidate && levels.value.some((level) => level.code === candidate)) {
        form.shelf_level_code = candidate
      }
    }
  } catch (err) {
    shelvesError.value = errorMessageOf(err, '书架加载失败，请稍后重试')
  } finally {
    shelvesLoading.value = false
  }
}

watch(
  () => props.open,
  (open) => {
    if (open) {
      resetForm()
      void loadShelves()
      if (!auth.meta) void loadMeta().catch(() => undefined)
    } else {
      cleanupCover()
    }
  },
  { immediate: true },
)

function errorMessageOf(err: unknown, fallback: string): string {
  if (err instanceof ApiError) return err.message || fallback
  if (err instanceof Error && err.message) return err.message
  return fallback
}

function addAuthor(): void {
  if (form.authors.length >= 8) return
  form.authors.push({ name: '', role: '' })
}

function removeAuthor(index: number): void {
  form.authors.splice(index, 1)
  if (!form.authors.length) form.authors.push({ name: '', role: '' })
}

function openFilePicker(kind: 'camera' | 'file'): void {
  if (busy.value) return
  coverError.value = ''
  const input = kind === 'camera' ? cameraInput.value : fileInput.value
  input?.click()
}

async function onCoverPicked(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const raw = input?.files?.[0]
  if (input) input.value = ''
  if (!raw) return
  coverError.value = ''
  coverProcessing.value = true
  try {
    const prepared = await prepareCoverFile(raw)
    cleanupCover()
    coverFile.value = prepared
    coverPreview.value = URL.createObjectURL(prepared)
  } catch (err) {
    cleanupCover()
    coverError.value = errorMessageOf(err, '图片读取失败，请换一张图片')
  } finally {
    coverProcessing.value = false
  }
}

function close(): void {
  if (busy.value) return
  emit('close')
}

function buildPayload() {
  const authors = form.authors
    .map((row) => ({ name: row.name.trim(), role: row.role.trim() || null }))
    .filter((row) => row.name)
  const tags = Array.from(
    new Set(
      form.tagsText
        .split(/[、,，;；]+/)
        .map((tag) => tag.trim())
        .filter(Boolean),
    ),
  )
  const text = (value: string) => {
    const s = value.trim()
    return s ? s : null
  }
  return {
    title: form.title.trim(),
    subtitle: text(form.subtitle),
    original_title: null,
    edition_statement: text(form.edition_statement),
    authors,
    publisher: text(form.publisher),
    publish_date: text(form.publish_date),
    binding: text(form.binding),
    pages: text(form.pages),
    price: text(form.price),
    language: text(form.language) ?? 'zh-CN',
    description: text(form.description),
    author_bio: null,
    toc: [],
    category_l1: text(form.category_l1),
    category_l2: text(form.category_l2),
    tags,
    shelf_level_code: saveUncollected.value ? null : form.shelf_level_code || null,
    client_uuid: uuid(),
  }
}

async function submit(): Promise<void> {
  if (busy.value) return
  error.value = ''
  if (!form.title.trim()) {
    error.value = '请填写书名'
    return
  }
  if (!form.shelf_level_code || (!saveUncollected.value && !selectedLevel.value)) {
    error.value = '请选择要入库的架层，或选择“暂不入架（未收藏）”'
    return
  }
  saving.value = true
  let coverWarning = ''
  try {
    const response = await createManualEdition(buildPayload())
    let edition = response.edition
    if (coverFile.value) {
      try {
        const uploaded = await uploadEditionCover(edition.id, coverFile.value)
        edition = uploaded.edition
      } catch (err) {
        coverWarning = `图书已入库，但封面上传失败：${errorMessageOf(err, '请稍后在详情页重新上传')}`
      }
    }
    cleanupCover()
    if (coverWarning) showToast(coverWarning, 'info')
    emit('created', edition, response.copy)
    emit('close')
  } catch (err) {
    error.value = errorMessageOf(err, '入库失败，请稍后重试')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <BaseSheet
    :open="open"
    title="手动录入无 ISBN 图书"
    subtitle="不伪造 ISBN、不联网查询；保存后追加到所选架层最右侧（或选择“暂不入架”保存为未收藏），并打开图书详情继续完善"
    size="lg"
    :dismissible="!busy"
    @close="close"
  >
    <form class="manual-book" novalidate @submit.prevent="submit">
      <section class="form-section">
        <h3 class="form-section__title">基本信息</h3>
        <div class="form-grid">
          <label class="form-field form-field--full">
            <span class="form-label">书名 <span class="manual-book__required">*</span></span>
            <input
              v-model="form.title"
              class="form-input"
              type="text"
              placeholder="按实物填写书名"
              maxlength="500"
              :disabled="busy"
            />
          </label>
          <label class="form-field form-field--full">
            <span class="form-label">副标题 <span class="form-label__opt">可选</span></span>
            <input
              v-model="form.subtitle"
              class="form-input"
              type="text"
              placeholder="如 分册名 / 副题"
              maxlength="500"
              :disabled="busy"
            />
          </label>
          <div class="form-field form-field--full">
            <span class="form-label">作者 / 编者 <span class="form-label__opt">可选，可添加多位</span></span>
            <div class="manual-book__authors">
              <div v-for="(row, index) in form.authors" :key="index" class="manual-book__author-row">
                <input
                  v-model="row.name"
                  class="form-input"
                  type="text"
                  :placeholder="`作者 ${index + 1} 姓名`"
                  :aria-label="`第 ${index + 1} 位作者姓名`"
                  maxlength="80"
                  :disabled="busy"
                />
                <RolePicker
                  v-model="row.role"
                  wrapper-class="manual-book__role"
                  placeholder="角色，如 主编"
                  :aria-label="`第 ${index + 1} 位作者角色`"
                  maxlength="16"
                  :disabled="busy"
                />
                <button
                  type="button"
                  class="icon-btn icon-btn--sm icon-btn--muted"
                  :aria-label="`移除第 ${index + 1} 位作者`"
                  :disabled="busy"
                  @click="removeAuthor(index)"
                >
                  <Icon name="close" :size="16" />
                </button>
              </div>
              <button type="button" class="btn btn--ghost btn--xs manual-book__add" :disabled="busy || form.authors.length >= 8" @click="addAuthor">
                <Icon name="plus" :size="14" />添加作者
              </button>
            </div>
          </div>
        </div>
      </section>

      <section class="form-section">
        <h3 class="form-section__title">出版信息 <span class="form-label__opt">建议填写；缺失会显示“待补充”</span></h3>
        <div class="form-grid">
          <label class="form-field">
            <span class="form-label">出版社</span>
            <input v-model="form.publisher" class="form-input" type="text" placeholder="如 人民卫生出版社" maxlength="200" :disabled="busy" />
          </label>
          <label class="form-field">
            <span class="form-label">出版日期</span>
            <input v-model="form.publish_date" class="form-input" type="text" placeholder="如 1998 / 1998-05 / 1998-05-01" maxlength="32" :disabled="busy" />
          </label>
          <label class="form-field">
            <span class="form-label">版次</span>
            <input v-model="form.edition_statement" class="form-input" type="text" placeholder="如 第1版 / 原书第3版" maxlength="120" :disabled="busy" />
          </label>
          <label class="form-field">
            <span class="form-label">装帧</span>
            <input v-model="form.binding" class="form-input" type="text" placeholder="如 平装 / 精装" maxlength="64" :disabled="busy" />
          </label>
          <label class="form-field">
            <span class="form-label">页数</span>
            <input v-model="form.pages" class="form-input" type="text" inputmode="numeric" placeholder="如 204" maxlength="32" :disabled="busy" />
          </label>
          <label class="form-field">
            <span class="form-label">定价</span>
            <input v-model="form.price" class="form-input" type="text" inputmode="decimal" placeholder="如 58.00" maxlength="32" :disabled="busy" />
          </label>
        </div>
      </section>

      <section class="form-section">
        <h3 class="form-section__title">分类与内容 <span class="form-label__opt">可选，保存后可在详情继续补充</span></h3>
        <div class="form-grid">
          <label class="form-field">
            <span class="form-label">一级分类</span>
            <select v-model="form.category_l1" class="form-select" :disabled="busy" @change="form.category_l2 = ''">
              <option value="">未分类</option>
              <option v-for="item in taxonomy" :key="item.id" :value="item.name">{{ item.name }}</option>
            </select>
          </label>
          <label class="form-field">
            <span class="form-label">二级分类</span>
            <select v-model="form.category_l2" class="form-select" :disabled="busy || !form.category_l1">
              <option value="">未分类</option>
              <option v-for="item in l2Options" :key="item.id" :value="item.name">{{ item.name }}</option>
            </select>
          </label>
          <label class="form-field form-field--full">
            <span class="form-label">标签 <span class="form-label__opt">多个用顿号或逗号分隔</span></span>
            <input v-model="form.tagsText" class="form-input" type="text" placeholder="如 内部资料、老书" :disabled="busy" />
          </label>
          <label class="form-field form-field--full">
            <span class="form-label">内容简介 <span class="form-label__opt">可选</span></span>
            <textarea v-model="form.description" class="form-textarea" rows="3" placeholder="可稍后在图书详情补充" :disabled="busy" />
          </label>
        </div>
      </section>

      <section class="form-section">
        <h3 class="form-section__title">入库位置</h3>
        <div class="form-grid">
          <label class="form-field">
            <span class="form-label">架层 <span class="manual-book__required">*</span></span>
            <select v-model="form.shelf_level_code" class="form-select" :disabled="busy || shelvesLoading">
              <option value="">{{ shelvesLoading ? '正在读取书架…' : '请选择架层' }}</option>
              <option :value="NONE_LEVEL">暂不入架（保存为未收藏书目）</option>
              <option v-for="level in levels" :key="level.code" :value="level.code">
                {{ level.code }}（{{ level.shelfCode }} 架第 {{ level.levelNo }} 层，当前 {{ level.bookCount }} 册）
              </option>
            </select>
          </label>
          <div class="form-field">
            <span class="form-label">入库方式</span>
            <p class="manual-book__mode">
              <Icon name="info" :size="14" />
              <template v-if="saveUncollected">暂不入架：仅保存书目资料，不创建实体册；之后可在书库「未收藏」中查看。</template>
              <template v-else>追加到 {{ selectedLevel ? `${selectedLevel.code} 层最右侧（第 ${selectedLevel.bookCount + 1} 位）` : '所选层最右侧' }}，不打乱已有顺序</template>
            </p>
          </div>
        </div>
        <p v-if="shelvesError" class="form-error" role="alert">
          <Icon name="alert" :size="15" class="form-error__icon" /><span>{{ shelvesError }}</span>
        </p>
      </section>

      <section class="form-section">
        <h3 class="form-section__title">封面 <span class="form-label__opt">可选；拍照或从相册选择，保存后自动上传</span></h3>
        <div class="manual-book__cover">
          <div class="manual-book__cover-frame">
            <img v-if="coverPreview" class="manual-book__cover-img" :src="coverPreview" alt="待上传的封面预览" />
            <div v-else class="manual-book__cover-empty"><Icon name="image" :size="26" /><span>暂无封面</span></div>
          </div>
          <div class="manual-book__cover-actions">
            <button type="button" class="btn btn--soft btn--sm" :disabled="busy" @click="openFilePicker('camera')">
              <Icon name="camera" :size="16" />拍照
            </button>
            <button type="button" class="btn btn--outline btn--sm" :disabled="busy" @click="openFilePicker('file')">
              <Icon name="image" :size="16" />从相册选择
            </button>
            <button v-if="coverPreview" type="button" class="link link-btn manual-book__cover-clear" :disabled="busy" @click="cleanupCover">
              移除所选封面
            </button>
            <p class="hint manual-book__cover-hint">建议让封面主体居中并占满画面；保存后按 2:3 居中裁切展示。支持 JPG/PNG/WebP。</p>
          </div>
          <input ref="fileInput" class="manual-book__input" type="file" accept="image/jpeg,image/png,image/webp" tabindex="-1" aria-hidden="true" @change="onCoverPicked" />
          <input ref="cameraInput" class="manual-book__input" type="file" accept="image/*" capture="environment" tabindex="-1" aria-hidden="true" @change="onCoverPicked" />
        </div>
        <div v-if="coverProcessing" class="manual-book__state"><span class="spinner spinner--sm" aria-hidden="true" />正在处理封面图片…</div>
        <p v-if="coverError" class="form-error" role="alert"><Icon name="alert" :size="15" class="form-error__icon" /><span>{{ coverError }}</span></p>
      </section>

      <p class="hint manual-book__note">
        <Icon name="info" :size="14" />
        无 ISBN 图书不会进行 DeepSeek 联网查询，也不会出现在 P0 验证中；保存后会打开图书详情，可继续补充目录、作者简介、封面等。核心字段（作者、出版社、出版日期、版次）填写完整后将显示“已完善”。选择“暂不入架”则仅保存书目资料，状态为“未收藏”，不占用架位。
      </p>
      <div v-if="error" class="form-error manual-book__error" role="alert">
        <Icon name="alert" :size="15" class="form-error__icon" /><span>{{ error }}</span>
      </div>
    </form>

    <template #footer>
      <button type="button" class="btn btn--outline" :disabled="busy" @click="close">取消</button>
      <button type="button" class="btn btn--primary" :disabled="!canSubmit" @click="submit">
        <span v-if="saving" class="spinner spinner--light spinner--sm" aria-hidden="true" />
        {{ saving ? '保存中…' : '保存入库' }}
      </button>
    </template>
  </BaseSheet>
</template>

<style scoped>
.manual-book {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.manual-book__required {
  color: #b42318;
}
.manual-book__authors {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.manual-book__author-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(96px, 0.55fr) auto;
  gap: 7px;
  align-items: center;
}
.manual-book__role {
  min-width: 0;
}
.manual-book__add {
  align-self: flex-start;
  padding-left: 0;
}
.manual-book__mode {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  margin: 0;
  padding: 9px 10px;
  border-radius: 10px;
  background: var(--color-mist, #f4f6f4);
  color: var(--color-muted, #68716d);
  font-size: 12.5px;
  line-height: 1.55;
}
.manual-book__cover {
  display: flex;
  gap: 14px;
  align-items: flex-start;
}
.manual-book__cover-frame {
  flex: 0 0 86px;
  width: 86px;
  aspect-ratio: 2 / 3;
  border-radius: 8px;
  overflow: hidden;
  background: #f1f3f0;
  border: 1px solid var(--color-line, #e4e8e4);
}
.manual-book__cover-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.manual-book__cover-empty {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 5px;
  color: var(--color-muted, #68716d);
  font-size: 11px;
}
.manual-book__cover-actions {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.manual-book__cover-clear {
  font-size: 12.5px;
}
.manual-book__cover-hint {
  flex-basis: 100%;
  margin: 2px 0 0;
  font-size: 12px;
  line-height: 1.55;
}
.manual-book__input {
  position: absolute;
  width: 1px;
  height: 1px;
  margin: -1px;
  padding: 0;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}
.manual-book__state {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 8px;
  font-size: 12.5px;
  color: var(--color-muted, #68716d);
}
.manual-book__note {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin: 6px 0 0;
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--color-mist, #f4f6f4);
  font-size: 12px;
  line-height: 1.6;
}
.manual-book__error {
  margin-top: 8px;
}
@media (max-width: 420px) {
  .manual-book__author-row {
    grid-template-columns: minmax(0, 1fr) 92px auto;
  }
  .manual-book__cover {
    gap: 10px;
  }
  .manual-book__cover-frame {
    flex-basis: 74px;
    width: 74px;
  }
}
</style>
