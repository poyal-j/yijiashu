/**
 * V1.1 离线扫码队列（localStorage 持久化）。
 *
 * 设计：
 * - 只存最小必要信息：client_uuid（幂等键）、ISBN/条码、目标层位、原会话 id（可为空）、用户 id、时间；
 * - 不缓存馆藏数据、封面或查询结果；不存密码/API Key；
 * - 联网后按入队顺序提交；服务端以 scan_entries.client_uuid 唯一做幂等，同一条记录重发不会重复入库；
 * - 用户在离线时可能没有可用会话：session_id 为空，同步时按目标层位新建连续扫码会话再提交。
 * - 队列最多 100 条；仅当前登录用户同步自己的队列。
 */

export interface OfflineScanItem {
  client_uuid: string
  raw_barcode: string
  session_id: number | null
  target_level_code: string
  user_id: number | null
  created_at: string
}

const STORAGE_KEY = 'yj_offline_scan_queue_v1'
const MAX_ITEMS = 100

function normalize(raw: unknown): OfflineScanItem | null {
  if (!raw || typeof raw !== 'object') return null
  const item = raw as Record<string, unknown>
  const uuid = typeof item.client_uuid === 'string' ? item.client_uuid.trim() : ''
  const barcode = typeof item.raw_barcode === 'string' ? item.raw_barcode.trim() : ''
  const target = typeof item.target_level_code === 'string' ? item.target_level_code.trim().toUpperCase() : ''
  if (!uuid || !barcode || !target) return null
  return {
    client_uuid: uuid,
    raw_barcode: barcode,
    session_id: typeof item.session_id === 'number' && Number.isFinite(item.session_id) ? item.session_id : null,
    target_level_code: target,
    user_id: typeof item.user_id === 'number' && Number.isFinite(item.user_id) ? item.user_id : null,
    created_at: typeof item.created_at === 'string' ? item.created_at : new Date().toISOString(),
  }
}

export function loadOfflineScans(): OfflineScanItem[] {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return []
    const parsed = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    const seen = new Set<string>()
    const items: OfflineScanItem[] = []
    for (const entry of parsed) {
      const item = normalize(entry)
      if (!item || seen.has(item.client_uuid)) continue
      seen.add(item.client_uuid)
      items.push(item)
      if (items.length >= MAX_ITEMS) break
    }
    return items
  } catch {
    return []
  }
}

export function saveOfflineScans(items: OfflineScanItem[]): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(items.slice(-MAX_ITEMS)))
  } catch {
    /* localStorage 不可用/已满：本次仍保留在内存态，无法跨刷新持久化 */
  }
}

export function offlineScansForUser(userId: number | null): OfflineScanItem[] {
  return loadOfflineScans().filter((item) => item.user_id === userId)
}

export function addOfflineScan(item: OfflineScanItem): OfflineScanItem[] {
  const items = loadOfflineScans().filter((entry) => entry.client_uuid !== item.client_uuid)
  items.push(item)
  const trimmed = items.slice(-MAX_ITEMS)
  saveOfflineScans(trimmed)
  return trimmed
}

export function removeOfflineScan(clientUuid: string): OfflineScanItem[] {
  const items = loadOfflineScans().filter((entry) => entry.client_uuid !== clientUuid)
  saveOfflineScans(items)
  return items
}

export function clearOfflineScansForUser(userId: number | null): OfflineScanItem[] {
  const items = loadOfflineScans().filter((entry) => entry.user_id !== userId)
  saveOfflineScans(items)
  return items
}
