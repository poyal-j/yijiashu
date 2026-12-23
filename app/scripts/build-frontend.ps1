# 构建 PWA 到 app/frontend/dist（FastAPI 会直接托管同源静态文件）。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$frontend = Join-Path $root "frontend"
Set-Location $frontend

if (-not (Test-Path "node_modules")) {
  corepack pnpm install
}
corepack pnpm build
Write-Host "前端构建完成：$frontend\dist" -ForegroundColor Green
