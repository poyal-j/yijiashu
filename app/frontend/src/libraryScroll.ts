/**
 * 书库到图书详情的滚动位置记忆（仅内存，不持久化到 localStorage）。
 *
 * 为什么需要它：Vue Router 的 savedPosition 在后退时虽然可用，但书库数据是异步加载的；
 * 路由恢复滚动时列表尚未渲染/滚动高度不足，会被浏览器截断为 0。
 * 因此离开书库进入详情时记录滚动位置与已加载页数，返回书库时等列表（及多页）渲染完再恢复。
 */
export interface LibraryScrollSnapshot {
  /** 进入详情前的书库完整路由（含筛选 query），返回时需一致 */
  path: string
  scrollY: number
  /** 已加载到第几页（1 表示仅第一页） */
  pages: number
  /** 已加载条目数（辅助判断列表是否渲染完） */
  items: number
}

let snapshot: LibraryScrollSnapshot | null = null

export function saveLibraryScroll(next: LibraryScrollSnapshot): void {
  snapshot = { ...next, scrollY: Math.max(0, Math.round(next.scrollY)), pages: Math.max(1, next.pages), items: Math.max(0, next.items) }
}

export function peekLibraryScroll(): LibraryScrollSnapshot | null {
  return snapshot
}

/** 返回书库时取出快照（取出即清空）；路径不一致则丢弃。 */
export function takeLibraryScroll(path: string): LibraryScrollSnapshot | null {
  const current = snapshot
  snapshot = null
  if (!current || current.path !== path) return null
  return current
}

export function clearLibraryScroll(): void {
  snapshot = null
}
