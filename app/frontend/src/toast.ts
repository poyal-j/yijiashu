import { reactive } from 'vue'
import { ApiError } from './api'

export type ToastKind = 'info' | 'success' | 'error'

export interface ToastItem {
  id: number
  message: string
  kind: ToastKind
}

export const toasts = reactive<ToastItem[]>([])

let seq = 0
const timers = new Map<number, number>()

export function dismissToast(id: number): void {
  const index = toasts.findIndex((t) => t.id === id)
  if (index >= 0) toasts.splice(index, 1)
  const timer = timers.get(id)
  if (timer) {
    window.clearTimeout(timer)
    timers.delete(id)
  }
}

/** 轻提示：深色胶囊，出现在底部导航上方；错误提示停留更久。 */
export function showToast(message: string, kind: ToastKind = 'info', duration?: number): number {
  const text = (message ?? '').trim()
  if (!text) return -1

  // 相同文案正在展示时不重复堆叠，只重置计时。
  const existing = toasts.find((t) => t.message === text && t.kind === kind)
  if (existing) {
    const timer = timers.get(existing.id)
    if (timer) window.clearTimeout(timer)
    const ttl = duration ?? (kind === 'error' ? 3600 : 2200)
    timers.set(
      existing.id,
      window.setTimeout(() => dismissToast(existing.id), ttl),
    )
    return existing.id
  }

  while (toasts.length >= 3) {
    dismissToast(toasts[0].id)
  }

  const id = ++seq
  toasts.push({ id, message: text, kind })
  const ttl = duration ?? (kind === 'error' ? 3600 : 2200)
  timers.set(
    id,
    window.setTimeout(() => dismissToast(id), ttl),
  )
  return id
}

export function toastError(error: unknown, fallback = '操作失败，请稍后重试'): string {
  let message = fallback
  if (error instanceof ApiError) {
    message = error.message || fallback
  } else if (error instanceof Error && error.message) {
    message = error.message
  }
  showToast(message, 'error')
  return message
}
