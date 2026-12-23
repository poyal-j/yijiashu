# 启动 FastAPI（含迁移、种子与开发热重载）。默认端口 8000，监听 0.0.0.0。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$backend = Join-Path $root "backend"
Set-Location $backend

if (-not (Test-Path ".venv\Scripts\python.exe")) {
  Write-Host "未找到 backend/.venv，请先创建虚拟环境并安装依赖：" -ForegroundColor Yellow
  Write-Host "  python -m venv .venv"
  Write-Host "  .venv\Scripts\python.exe -m pip install -r requirements.txt"
  exit 1
}

& ".venv\Scripts\alembic.exe" upgrade head
& ".venv\Scripts\python.exe" -m app.seed

$port = if ($env:PORT) { $env:PORT } else { "8000" }
& ".venv\Scripts\python.exe" -m uvicorn app.main:app --host 0.0.0.0 --port $port --reload --log-level info
