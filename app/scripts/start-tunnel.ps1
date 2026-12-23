# 临时 HTTPS 隧道：把本机 8000 端口映射为 Cloudflare Quick Tunnel URL（无需账号/域名）。
# 仅用于 P0 真机测试；用完 Ctrl+C 关闭；不要长期暴露。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $PSScriptRoot "bin\cloudflared.exe"
if (-not (Test-Path $exe)) {
  Write-Host "缺少 scripts/bin/cloudflared.exe；请从 Cloudflare 官方发布页下载 cloudflared-windows-amd64.exe 放到该路径。" -ForegroundColor Yellow
  exit 1
}
Write-Host "正在建立临时 HTTPS 隧道到 http://127.0.0.1:8000 ..." -ForegroundColor Cyan
Write-Host "在下一条输出中找到 https://xxxx.trycloudflare.com 地址，用手机浏览器打开。" -ForegroundColor Cyan
& $exe tunnel --no-autoupdate --url "http://127.0.0.1:8000"
