"""「一架书」FastAPI 入口：API + 静态 PWA。"""
from __future__ import annotations

import logging
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .api import (
    auth,
    backups,
    copies,
    data_io,
    discover,
    ebooks,
    editions,
    history,
    jobs,
    meta,
    p0,
    rearrange,
    scan,
    settings as settings_api,
    shelves,
)
from .config import BACKEND_DIR, get_settings
from .constants import APP_VERSION, CSRF_HEADER, CSRF_HEADER_VALUE
from .db import Base, engine, utcnow
from .errors import AppError, error_payload
from .security import same_origin_allowed

settings = get_settings()
logger = logging.getLogger("yijiashu")
if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

FRONTEND_DIST = BACKEND_DIR.parent / "frontend" / "dist"
LAN_CERTS_DIR = BACKEND_DIR / "certs"


def _lan_ca_fingerprint() -> str:
    """CA 指纹由 setup_lan_https.ps1 写入文件；重新生成证书后自动跟随。"""
    try:
        return (LAN_CERTS_DIR / "lan-ca.fingerprint.txt").read_text(encoding="utf-8").strip()
    except Exception:
        return "（未记录；见 app/backend/certs/lan-ca.crt）"


LAN_CA_FINGERPRINT = _lan_ca_fingerprint()

LAN_HTTPS_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>一架书 · 局域网 HTTPS 接入</title>
<style>
:root{color-scheme:light}*{box-sizing:border-box}body{margin:0;background:#f5f1e8;color:#2b2a26;font:16px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:720px;margin:0 auto;padding:22px 16px 40px}h1{font-size:22px;margin:8px 0 6px;letter-spacing:.5px}.lead{color:#5d594f;margin:0 0 16px}
.card{background:#fffdf8;border:1px solid #e3dccb;border-radius:14px;padding:16px 16px 14px;margin:12px 0;box-shadow:0 1px 2px rgba(62,50,25,.04)}
h2{font-size:17px;margin:0 0 8px}h3{font-size:15px;margin:12px 0 4px}ol,ul{padding-left:22px;margin:6px 0}li{margin:4px 0}
.btn{display:inline-block;background:#8a5a2b;color:#fff;text-decoration:none;border-radius:10px;padding:10px 16px;font-weight:600;word-break:break-all}.btn:hover{background:#734821}
.code{font-family:ui-monospace,Consolas,monospace;font-size:12px;word-break:break-all;background:#f3eee2;border-radius:8px;padding:6px 8px;display:block;margin-top:6px;color:#4d4536}
.hint{color:#6b6557;font-size:14px}.warn{background:#fff7e6;border:1px solid #f0d9a8;border-radius:10px;padding:10px 12px;font-size:14px;margin-top:8px}
.foot{color:#8a8476;font-size:13px;text-align:center;margin-top:18px}a{color:#8a5a2b}
</style></head><body><div class="wrap">
<h1>一架书 · 局域网 HTTPS 接入</h1>
<p class="lead">手机和这台电脑连同一个 Wi-Fi，按下面 3 步安装一次本地证书，就可以用 HTTPS 访问：页面走局域网（快）、可以摄像头扫码、也可以安装 PWA。以后不用再依赖临时隧道。</p>
<div class="card"><h2>第 1 步：下载本地 CA 证书</h2>
<p><a class="btn" href="/lan-ca.crt">下载 CA 证书（yijiashu-lan-ca.crt）</a></p>
<p class="hint">请用<b>系统浏览器</b>（Chrome / 小米浏览器 / Safari）打开本页并下载；<b>不要用微信内置浏览器</b>下载或安装（微信可能不信任用户证书）。下载后文件一般在「下载」里。</p>
</div>
<div class="card"><h2>第 2 步：在手机上安装并信任证书</h2>
<h3>Android（小米/HyperOS、原生 Android 等）</h3>
<ol>
<li>打开手机「设置」，搜索 <b>CA 证书</b> 或 <b>安装证书</b>；或依次进入：设置 → 密码与安全 / 隐私保护 → 系统安全 / 更多安全设置 → <b>加密与凭据</b> → <b>安装证书</b> → 选择 <b>CA 证书</b>。</li>
<li>系统提示“您的数据可能被监控”时点「仍要安装」，输入锁屏密码。</li>
<li>在文件列表里选择刚下载的 <b>yijiashu-lan-ca.crt</b>（在「下载」文件夹；若看不到，先从「文件管理」点开一次），确认安装。安装成功后可到「加密与凭据 → 受信任的凭据 → 用户」看到 <b>Yijiashu LAN CA</b>。</li>
</ol>
<h3>iPhone / iPad</h3>
<ol>
<li>用 Safari 打开本页并下载；到 设置 → 已下载描述文件（或 通用 → VPN 与设备管理）安装。</li>
<li>再进入 设置 → 通用 → 关于本机 → <b>证书信任设置</b>，对 <b>Yijiashu LAN CA</b> 打开完全信任。</li>
</ol>
<p class="hint">这个证书只用于本机局域网 HTTPS（名称 Yijiashu LAN CA），装在你自己的手机上；不用时可在系统设置里删除，删除后 HTTPS 入口会恢复为“不受信任”。</p>
</div>
<div class="card"><h2>第 3 步：打开 HTTPS 入口</h2>
<p><a class="btn" href="{{HTTPS_URL}}">{{HTTPS_URL}}</a></p>
<p>请用 <b>Chrome / 系统浏览器</b> 打开（微信内置浏览器可能不信任用户证书）。打开后地址栏应为 HTTPS 且无安全警告；登录后就可以扫码入库、拆为分册、彻底删除等。</p>
<div class="warn"><b>备用：</b>如果暂时不想装证书，也可以继续用局域网 HTTP 入口 <a href="http://{{LAN_IP}}:8000">http://{{LAN_IP}}:8000</a>（页面同样快，但<b>无摄像头扫码、无 PWA</b>，可用「手动输入 ISBN」）。</div>
</div>
<div class="card"><h2>验证与排错</h2>
<ul>
<li><b>仍提示“不受信任/不安全”</b>：确认证书是作为「CA 证书」安装成功（不是 VPN/应用证书）；重启浏览器再试；Android 可在 设置 → 加密与凭据 → 受信任的凭据 → 用户 里确认有 Yijiashu LAN CA。</li>
<li><b>打不开 / 超时</b>：确认手机与电脑在同一个 Wi-Fi（不是访客网络），路由器未开启 AP/客户端隔离；PC 当前局域网 IP：<b>{{LAN_IP}}</b>。可先访问 <a href="http://{{LAN_IP}}:8000">局域网 HTTP 入口</a>确认网络可达。</li>
<li><b>证书指纹</b>（安装前可在证书详情里核对）：<span class="code">{{CA_FP}}</span></li>
<li><b>电脑端</b>继续用 <a href="http://127.0.0.1:8000">http://127.0.0.1:8000</a> 即可；如需 HTTPS，也可在本机安装同一 CA 后访问 {{HTTPS_URL}}。</li>
</ul>
</div>
<p class="foot">一架书 · 局域网 HTTPS 接入引导 · 2026-12-18</p>
</div></body></html>"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 本地/测试环境自动建表；生产环境使用 Alembic 迁移（alembic upgrade head）
    if not settings.is_production or os.getenv("AUTO_CREATE_SCHEMA", "0") == "1":
        Base.metadata.create_all(engine)
    # 自动种子默认关闭：启动 API 不再隐式写库。首次安装请显式运行 `python -m app.seed`
    # （或临时设置 AUTO_SEED=true）；且 seed_all 本身也不会恢复用户已删除的书架/层。
    if os.getenv("AUTO_SEED", "false").strip().lower() in {"1", "true", "yes", "on"}:
        try:
            from .seed import seed_all

            created = seed_all()
            logger.info("seed checked: %s", created)
        except Exception as exc:  # pragma: no cover - 启动容错
            logger.warning("seed skipped/failed: %s", type(exc).__name__)
    yield


app = FastAPI(
    title="一架书 API",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None if settings.is_production else "/api/docs",
    redoc_url=None,
    openapi_url=None if settings.is_production else "/api/openapi.json",
)


@app.middleware("http")
async def request_middleware(request: Request, call_next):
    rid = (request.headers.get("x-request-id") or uuid.uuid4().hex[:16])[:64]
    request.state.request_id = rid

    path = request.url.path
    if request.method in {"POST", "PATCH", "PUT", "DELETE"} and path.startswith("/api"):
        header_ok = request.headers.get(CSRF_HEADER) == CSRF_HEADER_VALUE
        if not header_ok or not same_origin_allowed(request):
            return JSONResponse(
                status_code=403,
                content=error_payload("CSRF_FAILED", "请求校验失败，请刷新页面后重试"),
                headers={"X-Request-ID": rid},
            )

    # V1.2 整理任务锁：进行中的整理任务期间，阻止馆藏/书架/导入等写操作；
    # 只放行登录/退出与整理任务自身接口（任务内操作、取消、应用、撤销）。
    if request.method in {"POST", "PATCH", "PUT", "DELETE"} and path.startswith("/api"):
        allowed = path.startswith("/api/rearrange") or path.startswith("/api/auth")
        if not allowed:
            try:
                from .services.rearrange import lock_blocker

                blocker = lock_blocker()
            except Exception:  # noqa: BLE001 - 锁检查失败不阻塞其他接口
                blocker = None
            if blocker is not None:
                return JSONResponse(
                    status_code=409,
                    content=error_payload(
                        "REARRANGE_LOCKED",
                        f"整理任务 #{blocker['task_id']}（{blocker.get('scope_label') or '整理中'}）进行中，馆藏写操作已锁定；请先完成或取消整理任务",
                        blocker,
                    ),
                    headers={"X-Request-ID": rid},
                )

    response = await call_next(request)
    response.headers["X-Request-ID"] = rid
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    return JSONResponse(status_code=exc.status_code, content=jsonable_encoder(exc.to_dict()), headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    try:
        details = jsonable_encoder(exc.errors())
    except Exception:
        details = []
    first = details[0] if isinstance(details, list) and details else {}
    loc = first.get("loc") if isinstance(first, dict) else None
    msg = first.get("msg") if isinstance(first, dict) else "请求参数不正确"
    field = ".".join(str(x) for x in loc[1:]) if isinstance(loc, (list, tuple)) and len(loc) > 1 else None
    message = f"参数不正确：{field} {msg}" if field else "请求参数不正确"
    return JSONResponse(
        status_code=422,
        content={"code": "VALIDATION_ERROR", "message": message, "details": details},
    )


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    code = "NOT_FOUND" if exc.status_code == 404 else "HTTP_ERROR"
    msg = "接口不存在" if exc.status_code == 404 else (str(exc.detail) if exc.detail else "请求失败")
    return JSONResponse(status_code=exc.status_code, content={"code": code, "message": msg})


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    rid = getattr(request.state, "request_id", "-")
    logger.exception("unhandled error request_id=%s path=%s", rid, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"code": "INTERNAL_ERROR", "message": "服务暂时不可用，请稍后重试"},
        headers={"X-Request-ID": rid},
    )


# ---- 路由 ----
app.include_router(auth.router, prefix="/api")
app.include_router(meta.router, prefix="/api")
app.include_router(shelves.router, prefix="/api")
app.include_router(scan.router, prefix="/api")
app.include_router(editions.router, prefix="/api")
app.include_router(jobs.router, prefix="/api")
app.include_router(copies.router, prefix="/api")
app.include_router(history.router, prefix="/api")
app.include_router(ebooks.router, prefix="/api")
app.include_router(data_io.router, prefix="/api")
app.include_router(discover.router, prefix="/api")
app.include_router(backups.router, prefix="/api")
app.include_router(rearrange.router, prefix="/api")
# P0 验证结束后关闭 P0 专属接口；数据、报告与归档脚本保留，可通过 P0_VALIDATION_ENABLED 重新开启
if settings.p0_validation_enabled:
    app.include_router(p0.router, prefix="/api")
app.include_router(settings_api.router, prefix="/api")


@app.get("/healthz")
def healthz():
    return {"status": "ok", "version": APP_VERSION, "time": utcnow()}


# ---- 局域网 HTTPS：CA 证书下载与手机安装引导（无需登录；仅提供公开证书与说明） ----
@app.get("/lan-ca.crt", include_in_schema=False)
def lan_ca_cert():
    path = LAN_CERTS_DIR / "lan-ca.crt"
    if not path.is_file():
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "局域网 HTTPS 证书尚未生成，请先运行 app/scripts/setup_lan_https.ps1"})
    return FileResponse(
        path,
        media_type="application/x-x509-ca-cert",
        filename="yijiashu-lan-ca.crt",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/lan-https", include_in_schema=False)
def lan_https_page(request: Request):
    host_header = request.headers.get("host") or "192.168.1.100:8000"
    host = host_header.rsplit(":", 1)[0] if not host_header.startswith("[") else host_header.split("]")[0].lstrip("[")
    https_url = f"https://{host}:8443"
    html = (
        LAN_HTTPS_PAGE.replace("{{HTTPS_URL}}", https_url)
        .replace("{{LAN_IP}}", host)
        .replace("{{CA_FP}}", LAN_CA_FINGERPRINT)
    )
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


# ---- 静态 PWA ----
def _index_response() -> FileResponse | JSONResponse:
    index = FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
    return JSONResponse(
        status_code=404,
        content={
            "code": "FRONTEND_NOT_BUILT",
            "message": "前端尚未构建：请在 app/frontend 运行 corepack pnpm build，或使用 Vite 开发服务器",
        },
    )


@app.get("/", include_in_schema=False)
async def serve_root():
    return _index_response()


@app.get("/{full_path:path}", include_in_schema=False)
async def serve_spa(full_path: str):
    if full_path == "api" or full_path.startswith("api/") or full_path.startswith("healthz"):
        return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "接口不存在"})
    dist = FRONTEND_DIST.resolve() if FRONTEND_DIST.is_dir() else None
    if dist is not None and full_path:
        candidate = (dist / full_path).resolve()
        try:
            candidate.relative_to(dist)
        except ValueError:
            candidate = None
        if candidate is not None and candidate.is_file():
            headers: dict[str, str] = {}
            if full_path.startswith("assets/"):
                headers["Cache-Control"] = "public, max-age=31536000, immutable"
            elif full_path in {"sw.js", "manifest.webmanifest", "registerSW.js", "index.html"}:
                headers["Cache-Control"] = "no-cache"
            return FileResponse(candidate, headers=headers)
    index = FRONTEND_DIST / "index.html"
    if index.is_file():
        return FileResponse(index, headers={"Cache-Control": "no-cache"})
    return _index_response()
