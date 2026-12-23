import { reactive } from 'vue'
import {
  getMe,
  getMeta,
  getPublicMeta,
  login as apiLogin,
  logout as apiLogout,
} from './api'
import type { MetaResponse, PublicMeta, User } from './types'

interface AuthState {
  user: User | null
  publicMeta: PublicMeta | null
  meta: MetaResponse | null
  loaded: boolean
}

export const auth = reactive<AuthState>({
  user: null,
  publicMeta: null,
  meta: null,
  loaded: false,
})

let metaPromise: Promise<MetaResponse> | null = null

/** 首次进入受保护路由时探测会话；失败不抛错，由路由守卫跳转登录页。 */
export async function ensureAuth(force = false): Promise<boolean> {
  if (auth.user && !force) return true
  try {
    const { user } = await getMe()
    auth.user = user
    auth.loaded = true
    return true
  } catch {
    auth.user = null
    auth.loaded = true
    return false
  }
}

export async function loginUser(username: string, password: string): Promise<User> {
  const { user } = await apiLogin(username, password)
  auth.user = user
  auth.loaded = true
  auth.meta = null
  metaPromise = null
  return user
}

export async function logoutUser(): Promise<void> {
  try {
    await apiLogout()
  } finally {
    clearAuth()
  }
}

export function clearAuth(): void {
  auth.user = null
  auth.meta = null
  auth.loaded = true
  metaPromise = null
}

/** 公开元信息（开发账号提示等）；失败时返回缓存或 null，不阻塞登录。 */
export async function fetchPublicMeta(force = false): Promise<PublicMeta | null> {
  if (auth.publicMeta && !force) return auth.publicMeta
  try {
    const meta = await getPublicMeta()
    auth.publicMeta = meta
    return meta
  } catch {
    return auth.publicMeta
  }
}

/** 登录后元信息（分类、书架统计、P0 进度、AI 状态）。 */
export async function loadMeta(force = false): Promise<MetaResponse> {
  if (auth.meta && !force) return auth.meta
  if (metaPromise && !force) return metaPromise
  const pending = getMeta()
    .then((meta) => {
      auth.meta = meta
      return meta
    })
    .finally(() => {
      if (metaPromise === pending) metaPromise = null
    })
  metaPromise = pending
  return pending
}

/** 更新局部元信息（如 P0 进度变化后），避免整页重新加载。 */
export function patchMeta(partial: Partial<MetaResponse>): void {
  if (!auth.meta) return
  auth.meta = { ...auth.meta, ...partial }
}
