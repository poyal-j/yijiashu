# 备用临时 HTTPS 隧道：Serveo（无需安装客户端/账号，使用 Windows 自带 OpenSSH）。
# 用法：在已启动 API（127.0.0.1:8000）后运行本脚本，终端会输出
#   Forwarding HTTP traffic from https://xxxx.serveousercontent.com
# 该地址可直接在手机浏览器打开（HTTPS）。测试结束 Ctrl+C 关闭。
# 注意：免费隧道地址每次可能变化；仅用于 P0 临时真机测试，不要长期暴露。
$ErrorActionPreference = "Stop"
Write-Host "正在建立 Serveo HTTPS 隧道到 http://127.0.0.1:8000 ..." -ForegroundColor Cyan
Write-Host "请使用输出中的 https://xxxx.serveousercontent.com 地址。" -ForegroundColor Cyan
Write-Host "如提示 host key 确认，输入 yes；请确保 .env 的 DEV_SHOW_CREDENTIALS=false。" -ForegroundColor Yellow
ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL -o ServerAliveInterval=30 -R 80:127.0.0.1:8000 serveo.net
