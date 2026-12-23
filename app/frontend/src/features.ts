/**
 * 构建期功能开关。
 * - P0 / A01 入库验证已于 2026-12-17 结束并归档，生产构建关闭 P0 页面与入口；
 * - 后端同时以 P0_VALIDATION_ENABLED=false 关闭 /api/p0/* 与 P0 扫码模式；
 * - 需要复测时同时打开后端 P0_VALIDATION_ENABLED 与构建变量 VITE_P0_ENABLED=true。
 */
export const P0_ENABLED = import.meta.env.VITE_P0_ENABLED !== 'false'
