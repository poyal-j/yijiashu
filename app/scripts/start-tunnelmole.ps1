# 推荐的备用 HTTPS 临时隧道：Tunnelmole（npm 包，首次运行会自动下载；无需账号）。
# 用法：先启动 API（127.0.0.1:8000），再运行本脚本；输出
#   https://xxxx.tunnelmole.net -> http://localhost:8000
# 用手机浏览器打开该 HTTPS 地址即可（摄像头需要 HTTPS）。测试结束 Ctrl+C 关闭。
# 备注：Cloudflare Quick Tunnel 若返回 429/不可用，用本脚本；Serveo 匿名隧道仅约 10 分钟，不推荐长时使用。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$frontend = Join-Path $root "frontend"
Set-Location $frontend
Write-Host "正在建立 Tunnelmole HTTPS 隧道到 http://127.0.0.1:8000 ..." -ForegroundColor Cyan
Write-Host "请使用输出中的 https://xxxx.tunnelmole.net 地址；确保 .env 的 DEV_SHOW_CREDENTIALS=false。" -ForegroundColor Cyan
corepack pnpm dlx tunnelmole 8000
