<#
.SYNOPSIS
  Generate/refresh LAN HTTPS certificates for Yijiashu (OpenSSL).
.DESCRIPTION
  Outputs to app/backend/certs/: lan-ca.crt, lan-ca.key, lan-server.crt, lan-server.key, lan-ca.fingerprint.txt
  - Keeps the existing CA by default (phones that already installed it stay valid); re-issues only the server cert for the current LAN IP.
  - Use -NewCa to recreate the CA (phones must reinstall the new CA).
  - Windows paths with non-ASCII characters fail in OpenSSL; this script works in an ASCII temp dir and copies files back.
.EXAMPLE
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File app\scripts\setup_lan_https.ps1
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File app\scripts\setup_lan_https.ps1 -LanIp 192.168.1.100
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File app\scripts\setup_lan_https.ps1 -NewCa
#>
param(
  [string]$LanIp = '',
  [switch]$NewCa,
  [string]$OpenSslExe = 'openssl',
  [string]$OpenSslConfig = ''
)
# Native tools (openssl) write progress notes to stderr; PowerShell 5.1 turns stderr into
# terminating errors under 'Stop', so keep Continue here and check $LASTEXITCODE explicitly.
$ErrorActionPreference = 'Continue'
$AppRoot = Split-Path -Parent $PSScriptRoot
$BackendDir = Join-Path $AppRoot 'backend'
$CertsDir = Join-Path $BackendDir 'certs'

if (-not $LanIp) {
  $ipObj = Get-NetIPAddress -AddressFamily IPv4 |
    Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.InterfaceAlias -notmatch 'Loopback|vEthernet|WSL|Docker' } |
    Sort-Object { if ($_.InterfaceAlias -match 'WLAN|Wi-Fi|Wireless') { 0 } else { 1 } } |
    Select-Object -First 1
  if (-not $ipObj) { throw 'No LAN IPv4 address found; pass -LanIp explicitly.' }
  $LanIp = $ipObj.IPAddress
}

$ssl = Get-Command $OpenSslExe -ErrorAction SilentlyContinue
if (-not $ssl) { throw "openssl not found: $OpenSslExe" }
$ssl = $ssl.Source
if (-not $OpenSslConfig) {
  foreach ($c in @('D:\anaconda\Library\ssl\openssl.cnf', 'C:\Program Files\Git\usr\ssl\openssl.cnf', 'C:\Program Files\OpenSSL-Win64\bin\openssl.cfg')) {
    if (Test-Path $c) { $OpenSslConfig = $c; break }
  }
}
if ($OpenSslConfig) { $env:OPENSSL_CONF = $OpenSslConfig }

$work = Join-Path $env:TEMP 'yj-lan-certs'
if (Test-Path $work) { Remove-Item $work -Recurse -Force }
New-Item -ItemType Directory -Path $work | Out-Null
New-Item -ItemType Directory -Force -Path $CertsDir | Out-Null

Push-Location $work
try {
  $hasCa = (Test-Path (Join-Path $CertsDir 'lan-ca.crt')) -and (Test-Path (Join-Path $CertsDir 'lan-ca.key')) -and (-not $NewCa)
  if ($hasCa) {
    Copy-Item (Join-Path $CertsDir 'lan-ca.crt') (Join-Path $work 'lan-ca.crt') -Force
    Copy-Item (Join-Path $CertsDir 'lan-ca.key') (Join-Path $work 'lan-ca.key') -Force
    Write-Host 'Reusing existing CA (phones do NOT need to reinstall CA).'
  } else {
    Write-Host 'Generating new local CA (phones must install/reinstall CA)...'
    & $ssl genrsa -out 'lan-ca.key' 3072 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to generate CA key' }
    & $ssl req -x509 -new -nodes -key 'lan-ca.key' -sha256 -days 3650 -out 'lan-ca.crt' -subj '/C=CN/O=Yijiashu Local/CN=Yijiashu LAN CA' -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' -addext 'keyUsage=critical,keyCertSign,cRLSign' -addext 'subjectKeyIdentifier=hash' 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'Failed to generate CA certificate' }
  }

  & $ssl genrsa -out 'lan-server.key' 2048 2>$null
  $extLines = @(
    'basicConstraints=CA:FALSE',
    'keyUsage=critical,digitalSignature,keyEncipherment',
    'extendedKeyUsage=serverAuth',
    'subjectAltName=@alt_names',
    '[alt_names]',
    "IP.1=$LanIp",
    'IP.2=127.0.0.1',
    'DNS.1=localhost'
  )
  $extLines | Set-Content -Path 'lan-server.ext' -Encoding ASCII
  & $ssl req -new -key 'lan-server.key' -out 'lan-server.csr' -subj "/C=CN/O=Yijiashu Local/CN=$LanIp" 2>$null
  if ($LASTEXITCODE -ne 0) { throw 'Failed to create server CSR' }
  & $ssl x509 -req -in 'lan-server.csr' -CA 'lan-ca.crt' -CAkey 'lan-ca.key' -CAcreateserial -out 'lan-server.crt' -days 397 -sha256 -extfile 'lan-server.ext' 2>$null
  if ($LASTEXITCODE -ne 0) { throw 'Failed to sign server certificate' }
  & $ssl verify -CAfile 'lan-ca.crt' 'lan-server.crt' | Out-Host
  if ($LASTEXITCODE -ne 0) { throw 'Certificate chain verification failed' }

  $fpRaw = (& $ssl x509 -in 'lan-ca.crt' -noout -fingerprint -sha256 2>$null) -join ''
  $fp = ($fpRaw -replace '^.*?=', '').Trim()
  $san = (& $ssl x509 -in 'lan-server.crt' -noout -ext subjectAltName 2>$null) -join ' '
  $notAfter = (& $ssl x509 -in 'lan-server.crt' -noout -enddate 2>$null) -join ' '

  foreach ($f in @('lan-ca.crt', 'lan-ca.key', 'lan-server.crt', 'lan-server.key', 'lan-server.ext')) {
    Copy-Item (Join-Path $work $f) (Join-Path $CertsDir $f) -Force
  }
  Set-Content -Path (Join-Path $CertsDir 'lan-ca.fingerprint.txt') -Value $fp -Encoding ASCII

  Write-Host ''
  Write-Host '=== LAN HTTPS certificates ready ==='
  Write-Host "LAN IP: $LanIp"
  Write-Host "HTTPS URL: https://$LanIp`:8443"
  Write-Host "CA setup page: http://$LanIp`:8000/lan-https"
  Write-Host "CA SHA-256: $fp"
  Write-Host "Server SAN: $san"
  Write-Host "Server notAfter: $notAfter"
  Write-Host 'Next: start API on 0.0.0.0:8000 and proxy: node app\scripts\lan-https-proxy.cjs'
} finally {
  Pop-Location
}
