# 启动后台资料查询 worker（独立进程；与 API 共用 SQLite 数据目录）。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$backend = Join-Path $root "backend"
Set-Location $backend

if (-not (Test-Path ".venv\Scripts\python.exe")) {
  Write-Host "未找到 backend/.venv，请先按 README 安装依赖。" -ForegroundColor Yellow
  exit 1
}
& ".venv\Scripts\python.exe" -m app.worker @args
