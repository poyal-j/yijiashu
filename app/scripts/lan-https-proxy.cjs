#!/usr/bin/env node
'use strict';
/**
 * 一架书 · 局域网 HTTPS 反向代理
 * 监听 0.0.0.0:8443（TLS）→ 本机 HTTP API 127.0.0.1:8000。
 * 仅使用 Node.js 内置模块，无需安装依赖；不修改应用代码/数据。
 * 环境变量可覆盖：LAN_BIND_HOST、LAN_HTTPS_PORT、LAN_UPSTREAM_HOST、LAN_UPSTREAM_PORT。
 */
const fs = require('fs');
const path = require('path');
const http = require('http');
const https = require('https');

const BACKEND_DIR = path.resolve(__dirname, '..', 'backend');
const CERT_DIR = process.env.LAN_CERT_DIR || path.join(BACKEND_DIR, 'certs');
const CERT_FILE = path.join(CERT_DIR, 'lan-server.crt');
const KEY_FILE = path.join(CERT_DIR, 'lan-server.key');
const BIND_HOST = process.env.LAN_BIND_HOST || '0.0.0.0';
const HTTPS_PORT = parseInt(process.env.LAN_HTTPS_PORT || '8443', 10);
const UPSTREAM_HOST = process.env.LAN_UPSTREAM_HOST || '127.0.0.1';
const UPSTREAM_PORT = parseInt(process.env.LAN_UPSTREAM_PORT || '8000', 10);

for (const f of [CERT_FILE, KEY_FILE]) {
  if (!fs.existsSync(f)) {
    console.error(`[lan-https] 缺少证书文件：${f}\n请先运行 app\\scripts\\setup_lan_https.ps1 生成。`);
    process.exit(1);
  }
}

const agent = new http.Agent({ keepAlive: true, maxSockets: 128, keepAliveMsecs: 30000 });

function forward(req, res) {
  const headers = { ...req.headers };
  // 保留原始 Host（同源校验按 Host/Origin 的 netloc 比较；端口须保持 8443）
  headers.host = req.headers.host || `${BIND_HOST}:${HTTPS_PORT}`;
  headers['x-forwarded-proto'] = 'https';
  headers['x-forwarded-host'] = req.headers.host || '';
  const remote = req.socket.remoteAddress || '';
  headers['x-forwarded-for'] = req.headers['x-forwarded-for'] ? `${req.headers['x-forwarded-for']}, ${remote}` : remote;

  const up = http.request(
    { host: UPSTREAM_HOST, port: UPSTREAM_PORT, method: req.method, path: req.url, headers, agent },
    (upRes) => {
      try {
        res.writeHead(upRes.statusCode || 502, upRes.headers);
      } catch (e) {
        upRes.destroy();
        return;
      }
      upRes.pipe(res);
    }
  );
  up.setTimeout(180000, () => up.destroy(new Error('upstream timeout')));
  up.on('error', (err) => {
    console.error(`[lan-https] upstream error ${req.method} ${req.url}: ${err.message}`);
    if (!res.headersSent) res.writeHead(502, { 'content-type': 'application/json; charset=utf-8' });
    if (!res.writableEnded) res.end(JSON.stringify({ code: 'LAN_PROXY_ERROR', message: '局域网 HTTPS 代理无法连接本机服务，请确认 API 已启动在 127.0.0.1:8000' }));
  });
  req.on('error', () => up.destroy());
  req.pipe(up);
}

const server = https.createServer(
  { key: fs.readFileSync(KEY_FILE), cert: fs.readFileSync(CERT_FILE), minVersion: 'TLSv1.2' },
  forward
);
server.on('clientError', (err, socket) => {
  try { socket.end('HTTP/1.1 400 Bad Request\r\n\r\n'); } catch (e) {}
});
server.on('error', (err) => {
  console.error(`[lan-https] 启动失败：${err.message}`);
  process.exit(1);
});
server.listen(HTTPS_PORT, BIND_HOST, () => {
  console.log(`[lan-https] listening https://${BIND_HOST}:${HTTPS_PORT} -> http://${UPSTREAM_HOST}:${UPSTREAM_PORT}`);
});
for (const sig of ['SIGINT', 'SIGTERM']) {
  process.on(sig, () => server.close(() => process.exit(0)));
}
