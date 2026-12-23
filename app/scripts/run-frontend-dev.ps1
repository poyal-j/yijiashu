# 启动 Vite 开发服务器（代理 /api 到 127.0.0.1:8000）；手机真机请使用构建后的 8000 端口 + HTTPS 隧道。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$frontend = Join-Path $root "frontend"
Set-Location $frontend

if (-not (Test-Path "node_modules")) {
  corepack pnpm install
}
corepack pnpm dev --host 127.0.0.1
