<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import BrandMark from '../components/BrandMark.vue'
import Icon from '../components/Icon.vue'
import { fetchPublicMeta, loginUser } from '../auth'
import type { DevCredential } from '../types'
import { safeRedirect } from '../utils'

const router = useRouter()
const route = useRoute()

const username = ref('')
const password = ref('')
const showPassword = ref(false)
const focused = ref<'username' | 'password' | ''>('')
const submitting = ref(false)
const errorMessage = ref('')
const devCredentials = ref<DevCredential[]>([])

function fillDev(credential: DevCredential): void {
  username.value = credential.username
  password.value = credential.password
  errorMessage.value = ''
}

function errorText(error: unknown): string {
  if (error && typeof error === 'object' && 'message' in error) {
    const message = String((error as { message?: unknown }).message ?? '')
    if (message) return message
  }
  return '登录失败，请稍后重试'
}

async function submit(): Promise<void> {
  if (submitting.value) return
  errorMessage.value = ''
  const name = username.value.trim()
  if (!name) {
    errorMessage.value = '请输入账号'
    return
  }
  if (!password.value) {
    errorMessage.value = '请输入密码'
    return
  }
  submitting.value = true
  try {
    await loginUser(name, password.value)
    const redirect = safeRedirect(route.query.redirect)
    await router.replace(redirect ?? '/')
  } catch (error) {
    errorMessage.value = errorText(error)
  } finally {
    submitting.value = false
  }
}

onMounted(async () => {
  // 开发账号提示以 /api/meta/public 为准；生产环境为空时不显示，绝不硬编码密码。
  const meta = await fetchPublicMeta()
  if (!meta) return
  devCredentials.value = meta.dev_credentials ?? []
})
</script>

<template>
  <main class="login">
    <div class="login__inner">
      <section class="login__intro" aria-label="一架书简介">
        <div class="login__brand">
          <BrandMark :size="46" />
          <span class="login__brand-name">一架书</span>
        </div>
        <p class="login__eyebrow">工作室藏书管理</p>
        <h1 class="login__headline">把书背条码，<br />变成一座可查的书架。</h1>
        <p class="login__lede">
          真实扫码入库、资料自动核验、层位精确到本。首期聚焦真实藏书按架顺序入库与资料验证。
        </p>
        <ul class="login__points">
          <li><Icon name="scan" :size="17" /><span>后置摄像头扫码，本地识别，不上传视频流</span></li>
          <li><Icon name="shield" :size="17" /><span>来源可追溯，ISBN 不被 AI 修改</span></li>
          <li><Icon name="case" :size="17" /><span>五架五层，每本书都有确切位置</span></li>
        </ul>
        <p class="login__quote">
          “像一本编排干净的目录册，而不是通用后台。”
        </p>
      </section>

      <section class="login__panel" aria-label="成员登录">
        <div class="login__panel-head">
          <h2>成员登录</h2>
          <p>使用工作室分配的账号进入</p>
        </div>

        <form class="login__form" novalidate @submit.prevent="submit">
          <label class="lf">
            <span class="lf__label">账号</span>
            <span class="lf__box" :class="{ 'is-focus': focused === 'username' }">
              <Icon name="person" :size="18" class="lf__icon" />
              <input
                v-model="username"
                type="text"
                name="username"
                class="lf__input"
                placeholder="如 lin"
                autocomplete="username"
                autocapitalize="none"
                spellcheck="false"
                :disabled="submitting"
                aria-label="账号"
                @focus="focused = 'username'"
                @blur="focused = ''"
              />
            </span>
          </label>

          <label class="lf">
            <span class="lf__label">密码</span>
            <span class="lf__box" :class="{ 'is-focus': focused === 'password' }">
              <Icon name="lock" :size="18" class="lf__icon" />
              <input
                v-model="password"
                :type="showPassword ? 'text' : 'password'"
                name="password"
                class="lf__input"
                placeholder="输入登录密码"
                autocomplete="current-password"
                :disabled="submitting"
                aria-label="密码"
                @focus="focused = 'password'"
                @blur="focused = ''"
              />
              <button
                type="button"
                class="lf__eye"
                :aria-label="showPassword ? '隐藏密码' : '显示密码'"
                :aria-pressed="showPassword"
                @click="showPassword = !showPassword"
              >
                <Icon :name="showPassword ? 'eyeOff' : 'eye'" :size="18" />
              </button>
            </span>
          </label>

          <div v-if="errorMessage" class="form-error login__error" role="alert">
            <Icon name="alert" :size="15" class="form-error__icon" />
            <span>{{ errorMessage }}</span>
          </div>

          <button
            type="submit"
            class="btn btn--primary btn--lg btn--block login__submit"
            :disabled="submitting"
          >
            <span v-if="submitting" class="spinner spinner--light spinner--sm" aria-hidden="true" />
            {{ submitting ? '正在登录…' : '登录' }}
          </button>
        </form>

        <div v-if="devCredentials.length" class="login__dev">
          <div class="login__dev-head">
            <span class="tag tag--green">开发环境</span>
            <button
              type="button"
              class="btn btn--ghost btn--xs"
              @click="fillDev(devCredentials[0])"
            >
              填入开发账号
            </button>
          </div>
          <p class="login__dev-hint">以下为服务端返回的开发账号；点击即可填入。</p>
          <ul class="dev-list">
            <li v-for="cred in devCredentials" :key="cred.username">
              <button type="button" class="dev-cred" @click="fillDev(cred)">
                <span class="dev-cred__main">
                  <span class="dev-cred__name">{{ cred.display_name }}</span>
                  <span class="dev-cred__user mono">@{{ cred.username }}</span>
                </span>
                <span class="dev-cred__pwd mono">{{ cred.password }}</span>
                <span class="dev-cred__fill">填入</span>
              </button>
            </li>
          </ul>
        </div>

        <p class="login__foot">仅限工作室成员使用 · 账号由管理员分配</p>
      </section>
    </div>
  </main>
</template>

<style scoped>
.login {
  min-height: 100vh;
  min-height: 100dvh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: calc(28px + var(--safe-top)) 20px calc(28px + var(--safe-bottom));
  background: var(--color-bg);
}

.login__inner {
  width: 100%;
  max-width: 980px;
  display: flex;
  flex-direction: column;
  gap: 30px;
}

.login__intro {
  display: flex;
  flex-direction: column;
}

.login__brand {
  display: flex;
  align-items: center;
  gap: 11px;
}

.login__brand-name {
  font-size: 27px;
  font-weight: 750;
  letter-spacing: 0.4px;
  line-height: 1.15;
}

.login__eyebrow {
  margin-top: 14px;
  font-size: 11px;
  letter-spacing: 2.6px;
  color: var(--color-green);
  font-weight: 600;
}

.login__headline {
  display: none;
  margin-top: 18px;
  font-size: 36px;
  font-weight: 750;
  line-height: 1.32;
  letter-spacing: 0.5px;
}

.login__lede {
  display: none;
  margin-top: 16px;
  max-width: 380px;
  font-size: 14px;
  line-height: 1.85;
  color: var(--color-muted);
}

.login__points {
  display: none;
  margin-top: 26px;
  flex-direction: column;
  gap: 12px;
}

.login__points li {
  display: flex;
  align-items: center;
  gap: 9px;
  font-size: 13px;
  color: #3e4843;
}

.login__points .icon {
  color: var(--color-green);
}

.login__quote {
  display: none;
  margin-top: 30px;
  font-size: 12px;
  color: #98a19c;
  letter-spacing: 0.4px;
}

.login__panel {
  width: 100%;
  max-width: 400px;
  margin: 0 auto;
}

.login__panel-head h2 {
  font-size: 20px;
  font-weight: 700;
  letter-spacing: 0.1px;
}

.login__panel-head p {
  margin-top: 5px;
  font-size: 13px;
  color: var(--color-muted);
}

.login__form {
  margin-top: 22px;
}

.lf {
  display: block;
  margin-bottom: 14px;
}

.lf__label {
  display: block;
  margin-bottom: 6px;
  font-size: 12px;
  font-weight: 550;
  color: var(--color-muted);
  letter-spacing: 0.2px;
}

.lf__box {
  display: flex;
  align-items: center;
  gap: 9px;
  height: 48px;
  padding: 0 12px;
  border-radius: 12px;
  background: var(--color-mist);
  border: 1px solid transparent;
  transition: border-color 0.16s ease, background 0.16s ease, box-shadow 0.16s ease;
}

.lf__box.is-focus {
  background: #fff;
  border-color: var(--color-green);
  box-shadow: 0 0 0 3px rgba(9, 115, 79, 0.1);
}

.lf__icon {
  color: #8b958f;
  flex-shrink: 0;
}

.lf__box.is-focus .lf__icon {
  color: var(--color-green);
}

.lf__input {
  flex: 1;
  min-width: 0;
  height: 100%;
  font-size: 15px;
  color: var(--color-ink);
}

.lf__input::placeholder {
  color: #99a29d;
  font-size: 14px;
}

.lf__eye {
  width: 34px;
  height: 34px;
  margin-right: -6px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  color: #7d8781;
  flex-shrink: 0;
  transition: background 0.16s ease, color 0.16s ease;
}

.lf__eye:hover {
  background: #e8ecea;
  color: var(--color-ink);
}

.login__error {
  margin-bottom: 12px;
}

.login__submit {
  margin-top: 6px;
  letter-spacing: 0.5px;
}

.login__dev {
  margin-top: 22px;
  padding: 12px;
  border-radius: 14px;
  background: var(--color-mist);
}

.login__dev-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.login__dev-hint {
  margin: 6px 2px 8px;
  font-size: 11.5px;
  color: var(--color-muted);
  line-height: 1.5;
}

.dev-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.dev-cred {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 42px;
  padding: 6px 10px;
  border-radius: 10px;
  background: #fff;
  border: 1px solid transparent;
  text-align: left;
  transition: border-color 0.16s ease, background 0.16s ease;
}

.dev-cred:hover {
  border-color: var(--color-outline);
}

.dev-cred__main {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  flex: 1;
}

.dev-cred__name {
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
}

.dev-cred__user {
  font-size: 11px;
  color: var(--color-muted);
}

.dev-cred__pwd {
  font-size: 11.5px;
  color: #4f5a55;
  letter-spacing: 0.2px;
}

.dev-cred__fill {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--color-green);
  flex-shrink: 0;
}

.login__dev-none {
  margin-top: 18px;
  font-size: 12px;
  color: var(--color-muted);
  line-height: 1.6;
}

.login__foot {
  margin-top: 22px;
  font-size: 11.5px;
  color: #98a19c;
  text-align: center;
  letter-spacing: 0.3px;
}

@media (min-width: 768px) {
  .login {
    padding: 48px 40px;
  }

  .login__inner {
    flex-direction: row;
    align-items: center;
    justify-content: space-between;
    gap: 64px;
  }

  .login__intro {
    flex: 1;
    min-width: 0;
    padding: 26px 0;
  }

  .login__headline {
    display: block;
  }

  .login__lede {
    display: block;
  }

  .login__points {
    display: flex;
  }

  .login__quote {
    display: block;
  }

  .login__panel {
    width: 380px;
    flex-shrink: 0;
    margin: 0;
    padding: 28px 26px 24px;
    border: 1px solid var(--color-line);
    border-radius: 20px;
    box-shadow: 0 18px 50px rgba(20, 32, 27, 0.06);
  }

  .login__foot {
    text-align: left;
    margin-top: 18px;
  }
}

@media (max-width: 767px) {
  .login__eyebrow {
    margin-top: 10px;
  }

  .login__inner {
    gap: 24px;
  }

  .login__panel-head {
    margin-top: 2px;
  }
}
</style>
