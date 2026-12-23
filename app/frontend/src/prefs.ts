/** 本机界面偏好（仅界面设置，不含任何隐私数据或密钥）。 */
import { readStorage, removeStorage, writeStorage } from './utils'

const KEYS = {
  libraryView: 'yjs:library-view',
  p0Banner: 'yjs:p0-banner-enabled',
  lastLevel: 'yjs:last-level',
  scanMode: 'yjs:scan-mode',
} as const

export type LibraryView = 'grid' | 'list'

export function getLibraryView(): LibraryView {
  return readStorage(KEYS.libraryView) === 'list' ? 'list' : 'grid'
}

export function setLibraryView(view: LibraryView): void {
  writeStorage(KEYS.libraryView, view)
}

/** 书库顶部 P0 进度提示开关（“我的”页可重新开启）。 */
export function isP0BannerEnabled(): boolean {
  return readStorage(KEYS.p0Banner) !== '0'
}

export function setP0BannerEnabled(enabled: boolean): void {
  writeStorage(KEYS.p0Banner, enabled ? '1' : '0')
}

export function getLastLevel(): string | null {
  return readStorage(KEYS.lastLevel)
}

export function setLastLevel(code: string): void {
  writeStorage(KEYS.lastLevel, code)
}

export function clearPrefs(): void {
  removeStorage(KEYS.lastLevel)
  removeStorage(KEYS.scanMode)
}
