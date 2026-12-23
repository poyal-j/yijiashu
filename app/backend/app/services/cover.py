"""封面抓取：从真实检索来源页解析封面图片并安全下载到本地。

安全约束（SSRF 防护）：
- 只允许 http/https；拒绝 userinfo、非标准端口（仅 80/443）；
- 解析域名（可注入 resolve_host 便于测试），拒绝内网/环回/链路本地/保留/组播/未指定地址；
  拒绝 localhost、*.local、*.internal 与常见元数据主机名；
- 手动跟随重定向（最多 3 次），每一跳都重新做上述校验；
- 图片：仅接受 image/*（拒绝 SVG），限制字节数（默认 8MB）与超时（默认 10s）；
- 用 Pillow 校验并转 JPEG/等比限宽，保存为 `cover_{edition_id}_{hash}.jpg`（相对文件名）。

失败不影响资料入库，仅返回 warnings；整体有时间预算，最多尝试 max_pages 个来源页。
"""
from __future__ import annotations

import hashlib
import io
import ipaddress
import logging
import re
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger("yijiashu.cover")

# 来源类型优先级（数字越小越优先）
SOURCE_PRIORITY = {
    "publisher_official": 0,
    "library_catalog": 1,
    "authoritative_bibliography": 2,
    "bookseller": 3,
    "other_public": 4,
}
ALLOWED_PORTS = {80, 443}
MAX_REDIRECTS = 3
PAGE_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_TOTAL_BUDGET = 13.0
DEFAULT_MAX_PAGES = 4
DEFAULT_MAX_IMAGES = 8
MAX_IMAGE_WIDTH = 900
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36 YijiashuCoverBot/1.0"
)
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_METADATA_HOSTS = {
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
    "169.254.169.254",
    "fd00:ec2::254",
}
_BAD_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".invalid", ".test", ".lan", ".home.arpa")
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
_IMG_BAD_TOKENS = (
    "logo", "icon", "sprite", "avatar", "qrcode", "qr_code", "erweima", "ewm", "loading",
    "placeholder", "noimg", "no-image", "no_image", "default", "blank", "banner", "advert",
    "ad_", "/ad/", "watermark", "share",
    # 常见站点 UI 图标/按钮/箭头（如 wsgph 的 down_arrow.png 256×256，比例像封面但并非书封）
    "arrow", "down_arrow", "up_arrow", "btn", "button", "nav_", "/nav/", "menu", "cart",
    "search", "close", "prev", "next", "wechat", "weibo", "spinner", "favicon",
)


# ---------------------------------------------------------------------------
# 异常与结果
# ---------------------------------------------------------------------------
class CoverSecurityError(Exception):
    """URL 被 SSRF 安全策略拒绝。"""


class CoverFetchError(Exception):
    """抓取/校验失败（可降级为 warning）。"""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


@dataclass
class CoverResult:
    cover_path: str | None = None
    cover_source_url: str | None = None
    warnings: list[str] = field(default_factory=list)
    pages_attempted: int = 0
    images_attempted: int = 0
    downloaded: bool = False
    kept_existing: bool = False
    source_page_url: str | None = None


# ---------------------------------------------------------------------------
# SSRF 防护
# ---------------------------------------------------------------------------
def _default_resolve_host(host: str, port: int) -> list[str]:
    """解析主机名为 IP 列表（测试可注入替身）。"""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip = sockaddr[0]
        if ip not in ips:
            ips.append(ip)
    return ips


def _ip_is_public(ip_text: str) -> bool:
    """判断 IP 是否为可访问的公网地址（拒绝内网/环回/链路本地/保留/组播等）。"""
    try:
        ip = ipaddress.ip_address(str(ip_text).split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _ip_is_public(str(ip.ipv4_mapped))
        if ip.sixtofour is not None:
            return _ip_is_public(str(ip.sixtofour))
        if ip.teredo is not None:
            return _ip_is_public(str(ip.teredo[0])) and _ip_is_public(str(ip.teredo[1]))
    try:
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast:
            return False
        if ip.is_reserved or ip.is_unspecified:
            return False
        if getattr(ip, "is_site_local", False):
            return False
        if not ip.is_global:
            return False
    except Exception:
        return False
    return True


def validate_public_url(
    url: str,
    *,
    resolve_host: Callable[[str, int], list[str]] | None = None,
    allowed_ports: set[int] | None = None,
    do_resolve: bool = True,
) -> str:
    """校验并规范化 URL；不安全/非法时抛 CoverSecurityError。返回规范化 URL。"""
    if not isinstance(url, str):
        raise CoverSecurityError("URL 类型非法")
    u = url.strip()
    if not u:
        raise CoverSecurityError("URL 为空")
    if u.startswith("//"):
        u = "https:" + u
    try:
        parts = urlsplit(u)
    except Exception as exc:
        raise CoverSecurityError("URL 无法解析") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise CoverSecurityError(f"不支持的协议：{scheme or '（空）'}")
    if not parts.netloc:
        raise CoverSecurityError("URL 缺少主机名")
    if "@" in parts.netloc:
        raise CoverSecurityError("URL 不允许包含用户信息")
    try:
        host = (parts.hostname or "").strip().lower().rstrip(".")
        port = parts.port
    except ValueError as exc:
        raise CoverSecurityError("URL 端口非法") from exc
    if not host:
        raise CoverSecurityError("URL 缺少主机名")
    if host in _METADATA_HOSTS or "metadata" in host or "169.254.169.254" in host:
        raise CoverSecurityError("拒绝访问元数据/云元信息地址")
    if host == "localhost" or host.endswith(_BAD_HOST_SUFFIXES):
        raise CoverSecurityError("拒绝访问本机/内网主机名")
    if port is not None and port not in (allowed_ports or ALLOWED_PORTS):
        raise CoverSecurityError(f"拒绝非标准端口：{port}")
    effective_port = port or (443 if scheme == "https" else 80)
    if effective_port not in (allowed_ports or ALLOWED_PORTS):
        raise CoverSecurityError(f"拒绝非标准端口：{effective_port}")

    # IP 字面量直接校验；域名解析后校验所有解析结果
    literal_ip: str | None = None
    try:
        ipaddress.ip_address(host)
        literal_ip = host
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if not _ip_is_public(literal_ip):
            raise CoverSecurityError("拒绝访问内网/环回/保留 IP 地址")
    elif do_resolve:
        resolver = resolve_host or _default_resolve_host
        try:
            ips = resolver(host, effective_port)
        except Exception as exc:
            raise CoverSecurityError(f"域名解析失败：{host}") from exc
        if not ips:
            raise CoverSecurityError(f"域名解析结果为空：{host}")
        bad = [ip for ip in ips if not _ip_is_public(ip)]
        if bad:
            raise CoverSecurityError(f"域名 {host} 解析到非公网地址，已拒绝")

    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port not in (80, 443):
        netloc = f"{netloc}:{port}"
    path = parts.path or "/"
    out = f"{scheme}://{netloc}{path}"
    if parts.query:
        out += f"?{parts.query}"
    return out


# ---------------------------------------------------------------------------
# 封面候选解析
# ---------------------------------------------------------------------------
# pmphmall 缩略后缀两种历史形式都要兼容：`<hash>_250x250!.jpg`（实测）与 `<hash>.jpg_250x250!`
_PMPH_SUFFIX_RE = re.compile(r"_\d+x\d+!?(?=\.(?:jpe?g|png|webp)$)", re.I)
_PMPH_TRAILING_RE = re.compile(r"_\d+x\d+!?$")
_KNOWN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("cppinfo", re.compile(r"(?:https?:)?//img\.cppinfo\.cn/[^\s\"'<>\\]+?\.(?:jpg|jpeg|png|webp)", re.I)),
    ("pmphmall", re.compile(r"(?:https?:)?//image\.pmphmall\.com/imageServer/image/[^\s\"'<>\\]+", re.I)),
    (
        "yuntaigo",
        re.compile(
            r"(?:https?:)?//[A-Za-z0-9._-]*(?:xinhuapic|yuntaigo)[A-Za-z0-9._-]*/[^\s\"'<>\\]+?\.(?:jpg|jpeg|png|webp)",
            re.I,
        ),
    ),
    ("ddimg", re.compile(r"(?:https?:)?//[A-Za-z0-9._-]*ddimg\.cn/[^\s\"'<>\\]+?\.(?:jpg|jpeg|png|webp)", re.I)),
    (
        "aijiaocai",
        re.compile(r"(?:https?:)?//[A-Za-z0-9._-]*aijiaocai\.com/[^\s\"'<>\\]+?\.(?:jpg|jpeg|png|webp)", re.I),
    ),
]


def _clean_pmphmall_url(url: str) -> str:
    """去掉 pmphmall 图片缩略后缀（如 `_250x250!`）取原图。"""
    u = url.strip()
    for _ in range(3):
        new = _PMPH_TRAILING_RE.sub("", _PMPH_SUFFIX_RE.sub("", u))
        if new == u:
            break
        u = new
    u = u.rstrip("!")
    return u


def _absolutize(base: str, raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip().strip("<>\"'`")
    if not s:
        return None
    if s.startswith("//"):
        return "https:" + s
    if s.lower().startswith(("data:", "javascript:", "about:", "blob:")):
        return None
    try:
        absolute = urljoin(base, s)
    except Exception:
        return None
    try:
        parts = urlsplit(absolute)
    except Exception:
        return None
    if (parts.scheme or "").lower() not in ("http", "https"):
        return None
    return absolute


def _looks_like_logo_or_icon(url: str) -> bool:
    low = url.lower()
    if any(tok in low for tok in _IMG_BAD_TOKENS):
        return True
    return False


def _img_score(tag: Any, url: str, alt: str) -> int:
    text = f"{alt} {' '.join(tag.get('class') or [])} {tag.get('id') or ''}".lower()
    score = 0
    if any(k in text for k in ("封面", "cover", "book", "图书", "教材", "主图", "商品图")):
        score += 6
    low = url.lower()
    if any(k in low for k in ("cover", "book", "fm.", "/fm", "prod", "goods", "main", "detail")):
        score += 2
    return score


def _meta_contents(soup: BeautifulSoup, keys: tuple[str, ...], value_attrs: tuple[str, ...] = ("content", "value")) -> list[str]:
    out: list[str] = []
    for tag in soup.find_all("meta"):
        key = (
            (tag.get("property") or "")
            or (tag.get("name") or "")
            or (tag.get("itemprop") or "")
            or ""
        ).strip().lower()
        if key in keys:
            for attr in value_attrs:
                val = tag.get(attr)
                if isinstance(val, str) and val.strip():
                    out.append(val.strip())
                    break
    return out


def _ld_json_images(soup: BeautifulSoup) -> list[str]:
    out: list[str] = []

    def walk(obj: Any, depth: int = 0) -> None:
        if depth > 6 or len(out) >= 8:
            return
        if isinstance(obj, dict):
            for key, val in obj.items():
                if key.lower() in ("image", "thumbnailurl", "contenturl", "logo"):
                    if isinstance(val, str):
                        out.append(val)
                    elif isinstance(val, dict):
                        for k2 in ("url", "contentUrl", "thumbnailUrl"):
                            if isinstance(val.get(k2), str):
                                out.append(val[k2])
                    elif isinstance(val, list):
                        for item in val:
                            if isinstance(item, str):
                                out.append(item)
                            elif isinstance(item, dict):
                                for k2 in ("url", "contentUrl", "thumbnailUrl"):
                                    if isinstance(item.get(k2), str):
                                        out.append(item[k2])
                walk(val, depth + 1)
        elif isinstance(obj, list):
            for item in obj:
                walk(item, depth + 1)

    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        text = script.string or script.get_text() or ""
        text = text.strip()
        if not text:
            continue
        import json as _json

        try:
            data = _json.loads(text)
        except Exception:
            continue
        walk(data)
    return out


_ISBN13_IN_URL_RE = re.compile(r"(?<!\d)(97[89]\d{10})(?!\d)")


def _candidate_isbn(url: str) -> str | None:
    """若封面 URL 中出现 ISBN-13，返回它；用于避免把“推荐图书”的封面当成当前书封面。"""
    try:
        m = _ISBN13_IN_URL_RE.search(url)
    except Exception:
        return None
    return m.group(1) if m else None


def extract_cover_candidates(html_text: str, page_url: str, isbn13: str | None = None) -> list[str]:
    """从来源页 HTML 中提取候选封面 URL（已绝对化、去重、按可信度排序）。

    传入 isbn13 时：
    - 丢弃 URL 中带“其他 ISBN”的图片（例如详情页推荐位/相关图书）；
    - 若存在 URL 带当前 ISBN 的图片（如 wsgph 的 /uploadfile/.../9787567919358.jpg），只使用这些图片，
      避免主封面损坏时退而取到推荐图书或站点图标。
    """
    if not isinstance(html_text, str) or not html_text.strip():
        return []
    raw_html = html_text
    ordered: list[str] = []

    def add(url: str | None) -> None:
        if not url:
            return
        u = url.strip()
        if not u:
            return
        # pmphmall 缩略图统一取原图（去掉 `_250x250!` 等后缀）
        try:
            if (urlsplit(u).hostname or "").lower() == "image.pmphmall.com":
                u = _clean_pmphmall_url(u)
        except Exception:
            pass
        if isbn13:
            cand_isbn = _candidate_isbn(u)
            if cand_isbn and cand_isbn != isbn13:
                return
        if any(u == existing for existing in ordered):
            return
        ordered.append(u)

    # 1) 已知站点点位（cppinfo / pmphmall / yuntaigo / ddimg / aijiaocai）
    # 记录优先级：封面点位优先，站点 logo/横幅等通用 imageServer 图片靠后。
    # 实测 pmphmall 页面顶部 logo 也是 imageServer/image/<hash>.jpg，而商品封面带 `_250x250!` 缩略后缀；
    # 若不做优先级与尺寸过滤，会把“人卫智慧服务商城”logo 误当封面（385×66）。
    known: list[tuple[int, int, str]] = []
    seen_known: set[str] = set()
    for name, pattern in _KNOWN_PATTERNS:
        for order, match in enumerate(pattern.finditer(raw_html)):
            token = match.group(0)
            priority = 1
            if name == "cppinfo":
                priority = 0 if "fm.jpg" in token.lower() else 1
            elif name == "pmphmall":
                # 商品封面缩略图优先；未带规格后缀的 imageServer 图片可能是 logo/横幅，放后
                # 兼容 `_250x250!.jpg` 与 `.jpg_250x250!` 两种缩略后缀形式
                priority = 0 if re.search(r"_\d+x\d+!?(?:\.(?:jpe?g|png|webp))?$", token, re.I) else 3
            if name == "pmphmall":
                token = _clean_pmphmall_url(token)
            abs_url = _absolutize(page_url, token)
            if not abs_url:
                continue
            low = abs_url.lower()
            # 已知点位同样过滤 logo/icon 等非封面图（cppinfo 的 ...FM.jpg 优先保留）
            if _looks_like_logo_or_icon(low) and "fm.jpg" not in low:
                continue
            if abs_url in seen_known:
                continue
            seen_known.add(abs_url)
            known.append((priority, order, abs_url))
    known.sort(key=lambda item: (item[0], item[1]))
    for _prio, _order, u in known:
        add(u)

    try:
        soup = BeautifulSoup(raw_html, "html.parser")
    except Exception:
        return ordered

    # 2) og:image / twitter:image / image_src
    meta_urls = _meta_contents(
        soup,
        (
            "og:image", "og:image:url", "og:image:secure_url",
            "twitter:image", "twitter:image:src", "image", "thumbnail",
        ),
    )
    for tag in soup.find_all("link"):
        rel = " ".join(tag.get("rel") or []).lower()
        if "image_src" in rel or "preload" in rel:
            href = tag.get("href")
            if isinstance(href, str) and (("image_src" in rel) or tag.get("as") == "image"):
                meta_urls.append(href)
    for raw in meta_urls:
        add(_absolutize(page_url, raw))

    # 3) JSON-LD image
    for raw in _ld_json_images(soup):
        add(_absolutize(page_url, raw))

    # 4) <img> 标签（按启发式评分排序，过滤 logo/icon/占位图）
    scored: list[tuple[int, int, str]] = []
    for order, img in enumerate(soup.find_all("img")):
        alt = str(img.get("alt") or "")
        urls: list[str] = []
        for attr in ("src", "data-src", "data-original", "data-lazy-src", "data-lazy", "data-url", "data-img"):
            val = img.get(attr)
            if isinstance(val, str) and val.strip():
                urls.append(val)
        srcset = img.get("srcset") or img.get("data-srcset")
        if isinstance(srcset, str) and srcset.strip():
            first = srcset.split(",")[0].strip().split(" ")[0]
            if first:
                urls.append(first)
        for raw in urls:
            abs_url = _absolutize(page_url, raw)
            if not abs_url:
                continue
            low = abs_url.lower()
            if low.endswith((".svg", ".gif", ".ico")):
                continue
            if _looks_like_logo_or_icon(low):
                continue
            score = _img_score(img, abs_url, alt)
            # 尺寸过小的图片（且没有封面提示）跳过
            try:
                w = int(str(img.get("width") or "0").replace("px", "").strip() or 0)
                h = int(str(img.get("height") or "0").replace("px", "").strip() or 0)
            except ValueError:
                w = h = 0
            if score < 6 and (0 < w < 70 or 0 < h < 70):
                continue
            scored.append((score, order, abs_url))
    scored.sort(key=lambda item: (-item[0], item[1]))
    for _score, _order, url in scored[:10]:
        add(url)

    # 若存在 URL 带当前 ISBN 的图片，只保留这些图片：
    # 1) 当前封面损坏/被拒时，不会误取推荐图书或站点图标；
    # 2) 仍优先尝试当前书封面。
    if isbn13:
        matching = [u for u in ordered if _candidate_isbn(u) == isbn13]
        if matching:
            return matching[:15]
    # 兜底：og:image 等可能没有扩展名也接受；最终限制数量
    return ordered[:15]


# ---------------------------------------------------------------------------
# HTTP 抓取（手动重定向 + 大小/类型/超时限制）
# ---------------------------------------------------------------------------
def _decode_html(data: bytes, content_type: str) -> str:
    charset = ""
    m = re.search(r"charset=([\w\-]+)", content_type or "", re.I)
    if m:
        charset = m.group(1).strip()
    if not charset:
        m2 = re.search(rb"<meta[^>]+charset=[\"']?([\w\-]+)", data[:4096], re.I)
        if m2:
            try:
                charset = m2.group(1).decode("ascii", "ignore")
            except Exception:
                charset = ""
    candidates = [charset] if charset else []
    candidates += ["utf-8", "gb18030", "big5", "latin-1"]
    for enc in candidates:
        if not enc:
            continue
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", "replace")


@dataclass
class _Fetched:
    final_url: str
    content_type: str
    data: bytes


def _fetch_limited(
    client: httpx.Client,
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    resolve_host: Callable[[str, int], list[str]] | None,
    accept_kind: str,
    referer: str | None = None,
    max_redirects: int = MAX_REDIRECTS,
) -> _Fetched:
    """带 SSRF 校验的受限 GET：手动跟随重定向、校验每跳、限制大小与类型。"""
    current = validate_public_url(url, resolve_host=resolve_host)
    if accept_kind == "image":
        accept = "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"
    else:
        accept = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
    }
    if referer:
        headers["Referer"] = referer

    for hop in range(max_redirects + 1):
        with client.stream(
            "GET", current, headers=headers, timeout=max(1.0, timeout), follow_redirects=False
        ) as resp:
            status = int(resp.status_code)
            if status in _REDIRECT_STATUSES:
                location = resp.headers.get("location")
                if not location:
                    raise CoverFetchError("redirect_without_location", "重定向缺少 Location")
                if hop >= max_redirects:
                    raise CoverFetchError("too_many_redirects", "重定向次数过多")
                try:
                    nxt = urljoin(current, location)
                except Exception as exc:
                    raise CoverFetchError("bad_redirect", "重定向地址非法") from exc
                # 每一跳都重新做安全校验（拒绝重定向到内网/非标准端口/非 http(s)）
                current = validate_public_url(nxt, resolve_host=resolve_host)
                continue
            if status != 200:
                raise CoverFetchError(f"http_{status}", f"HTTP {status}")
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if accept_kind == "image":
                if not ctype.startswith("image/"):
                    raise CoverFetchError("not_image", f"响应类型不是图片：{ctype or '未知'}")
                if "svg" in ctype:
                    raise CoverFetchError("unsupported_image", "不支持 SVG 图片")
            else:
                if ctype and ("html" not in ctype):
                    raise CoverFetchError("not_html", f"响应类型不是 HTML：{ctype}")
            cl = resp.headers.get("content-length")
            if cl and cl.strip().isdigit() and int(cl.strip()) > max_bytes:
                raise CoverFetchError("too_large", "响应体积超过限制")
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise CoverFetchError("too_large", "响应体积超过限制")
                chunks.append(chunk)
            return _Fetched(final_url=current, content_type=ctype, data=b"".join(chunks))
    raise CoverFetchError("too_many_redirects", "重定向次数过多")


# ---------------------------------------------------------------------------
# 图片校验与保存
# ---------------------------------------------------------------------------
def _thumbnail_jpeg(data: bytes, *, max_width: int = MAX_IMAGE_WIDTH) -> bytes:
    """用 Pillow 校验图片并转为 JPEG（等比限宽、白底处理透明通道）。"""
    try:
        from PIL import Image, ImageOps
    except Exception as exc:  # pragma: no cover - Pillow 已在依赖中
        raise CoverFetchError("pillow_missing", "图片处理组件不可用") from exc

    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
    except Exception as exc:
        raise CoverFetchError("invalid_image", "图片文件损坏或格式不支持") from exc

    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            # 过滤站点 logo、横幅、图标：真实封面短边至少约 150px，且比例不应是宽横幅/超长图。
            if im.width < 150 or im.height < 150:
                raise CoverFetchError("image_too_small", "图片尺寸过小，疑似站点 logo/图标")
            ratio = float(im.width) / float(max(1, im.height))
            if ratio > 2.2 or ratio < 0.35:
                raise CoverFetchError("not_book_cover", "图片比例不像图书封面（疑似 logo/横幅）")
            try:
                im = ImageOps.exif_transpose(im)
            except Exception:
                pass
            if im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                rgb = background
            else:
                rgb = im.convert("RGB")
            if rgb.width > max_width:
                ratio = max_width / float(rgb.width)
                new_size = (max_width, max(1, int(round(rgb.height * ratio))))
                rgb = rgb.resize(new_size, Image.LANCZOS)
            # 上限：避免超长图
            if rgb.height > 4000:
                raise CoverFetchError("image_too_tall", "图片高度异常")
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=86, optimize=True, progressive=True)
            return out.getvalue()
    except CoverFetchError:
        raise
    except Exception as exc:
        raise CoverFetchError("image_process_failed", "图片处理失败") from exc


def ensure_cover_thumbnail(src_path: Path, target_path: Path, *, max_width: int = 300) -> Path:
    """按需生成并缓存封面缩略图（列表/卡片用）；失败时回退原图。"""
    try:
        src_path = Path(src_path)
        target_path = Path(target_path)
        if target_path.is_file() and target_path.stat().st_mtime >= src_path.stat().st_mtime:
            return target_path
        data = src_path.read_bytes()
        jpeg = _thumbnail_jpeg(data, max_width=max_width)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = target_path.parent / f".{target_path.name}.{time.time_ns()}.tmp"
        try:
            tmp.write_bytes(jpeg)
            tmp.replace(target_path)
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
        return target_path
    except Exception as exc:  # pragma: no cover - 缩略图失败不阻塞
        logger.warning("cover thumbnail failed src=%s: %s", src_path, exc)
        return src_path


def _save_cover_bytes(data: bytes, *, edition_id: int, covers_path: Path, max_width: int = MAX_IMAGE_WIDTH) -> str:
    """校验并保存封面；返回相对文件名（cover_{edition_id}_{hash}.jpg）。"""
    jpeg = _thumbnail_jpeg(data, max_width=max_width)
    digest = hashlib.sha1(data).hexdigest()[:10]
    filename = f"cover_{edition_id}_{digest}.jpg"
    covers_path.mkdir(parents=True, exist_ok=True)
    target = covers_path / filename
    tmp = covers_path / f".{filename}.tmp"
    try:
        tmp.write_bytes(jpeg)
        tmp.replace(target)
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise CoverFetchError("save_failed", "封面保存失败") from exc
    return filename


# 用户手动上传/拍摄封面：不限制为书封比例（前端按 2:3 取景展示；保留原始构图），
# 但仍是安全上限内的真实图片，转 JPEG、去 EXIF、限制像素与尺寸。
MANUAL_COVER_MAX_WIDTH = 1600
MANUAL_COVER_MAX_HEIGHT = 2400
MANUAL_COVER_MIN_SIDE = 100
MANUAL_COVER_MAX_PIXELS = 60_000_000


def normalize_manual_cover(
    data: bytes,
    *,
    max_bytes: int = 12 * 1024 * 1024,
    max_width: int = MANUAL_COVER_MAX_WIDTH,
    max_height: int = MANUAL_COVER_MAX_HEIGHT,
) -> bytes:
    """校验用户上传/拍摄的封面图片并转为 JPEG（保留比例，限制尺寸/像素，去 EXIF）。"""
    if not data:
        raise CoverFetchError("empty_image", "图片为空，请重新选择")
    if len(data) > max_bytes:
        limit_mb = max(1, int(max_bytes // (1024 * 1024)))
        raise CoverFetchError("too_large", f"图片不能超过 {limit_mb}MB，请压缩或重新拍摄")
    try:
        from PIL import Image, ImageOps
    except Exception as exc:  # pragma: no cover
        raise CoverFetchError("pillow_missing", "图片处理组件不可用") from exc
    try:
        with Image.open(io.BytesIO(data)) as probe:
            probe.verify()
    except Exception as exc:
        raise CoverFetchError("invalid_image", "图片文件损坏或格式不支持（请用 JPG/PNG/WebP）") from exc
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            if im.width < MANUAL_COVER_MIN_SIDE or im.height < MANUAL_COVER_MIN_SIDE:
                raise CoverFetchError("image_too_small", "图片尺寸太小，请上传清晰的书封照片")
            if im.width * im.height > MANUAL_COVER_MAX_PIXELS:
                raise CoverFetchError("image_too_large", "图片像素过大，请压缩或重新拍摄")
            try:
                im = ImageOps.exif_transpose(im)
            except Exception:
                pass
            if im.mode in ("RGBA", "LA", "P"):
                rgba = im.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                rgb = background
            else:
                rgb = im.convert("RGB")
            width, height = rgb.size
            scale = min(1.0, max_width / float(width), max_height / float(height))
            if scale < 1.0:
                new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
                rgb = rgb.resize(new_size, Image.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=88, optimize=True, progressive=True)
            return out.getvalue()
    except CoverFetchError:
        raise
    except Exception as exc:
        raise CoverFetchError("image_process_failed", "图片处理失败，请换一张图片") from exc


def save_manual_cover(
    data: bytes,
    *,
    edition_id: int,
    covers_path: Path,
    max_bytes: int = 12 * 1024 * 1024,
) -> str:
    """保存用户手动封面；返回相对文件名（cover_{edition_id}_manual_{hash}.jpg）。"""
    jpeg = normalize_manual_cover(data, max_bytes=max_bytes)
    digest = hashlib.sha1(data).hexdigest()[:10]
    filename = f"cover_{edition_id}_manual_{digest}.jpg"
    covers_path = Path(covers_path)
    covers_path.mkdir(parents=True, exist_ok=True)
    target = covers_path / filename
    tmp = covers_path / f".{filename}.tmp"
    try:
        tmp.write_bytes(jpeg)
        tmp.replace(target)
    except Exception as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise CoverFetchError("save_failed", "封面保存失败") from exc
    return filename


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def _prioritize_sources(sources: list[dict]) -> list[dict]:
    indexed = []
    seen: set[str] = set()
    for idx, src in enumerate(sources or []):
        if not isinstance(src, dict):
            continue
        url = str(src.get("url") or "").strip()
        if not url:
            continue
        if url in seen:
            continue
        seen.add(url)
        stype = str(src.get("source_type") or "other_public")
        prio = SOURCE_PRIORITY.get(stype, 4)
        indexed.append((prio, idx, src))
    indexed.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in indexed]


def fetch_cover(
    edition_id: int,
    sources: list[dict],
    *,
    covers_path: Path,
    isbn13: str | None = None,
    max_bytes: int = 8 * 1024 * 1024,
    timeout: float = 10.0,
    total_budget: float | None = None,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_images: int = DEFAULT_MAX_IMAGES,
    client: httpx.Client | None = None,
    resolve_host: Callable[[str, int], list[str]] | None = None,
    existing_path: str | None = None,
    existing_source_url: str | None = None,
) -> CoverResult:
    """从检索来源页抓取封面。

    - 已有封面文件存在时直接保留（不重复下载）；文件丢失则重试；
    - 按来源类型优先级（出版社官网 > 图书馆 > 权威书目 > 销售平台 > 其他）尝试最多 max_pages 个页面；
    - 任何一步失败只记 warning，不影响其它流程；
    - 返回相对文件名（cover_{edition_id}_{hash}.jpg）与封面图片真实 URL。
    """
    covers_path = Path(covers_path)
    result = CoverResult()
    if existing_path:
        filename = Path(str(existing_path)).name
        if filename and (covers_path / filename).is_file():
            result.cover_path = filename
            result.cover_source_url = existing_source_url
            result.kept_existing = True
            return result

    ordered_sources = _prioritize_sources(sources)
    if not ordered_sources:
        result.warnings.append("无可用检索来源，未抓取封面")
        return result

    budget = float(total_budget) if total_budget is not None else min(DEFAULT_TOTAL_BUDGET, max(6.0, float(timeout) + 3.0))
    deadline = time.monotonic() + budget
    owns_client = client is None
    if client is None:
        client = httpx.Client(timeout=httpx.Timeout(float(timeout), connect=min(5.0, float(timeout))), follow_redirects=False)

    try:
        for src in ordered_sources[: max(1, int(max_pages))]:
            if time.monotonic() >= deadline - 0.3:
                result.warnings.append("封面抓取超出时间预算，已提前结束")
                break
            page_url = str(src.get("url") or "").strip()
            if not page_url:
                continue
            try:
                page_host = urlsplit(page_url).hostname or "来源页"
            except Exception:
                page_host = "来源页"
            # 先做一次 SSRF 校验（避免在请求阶段才报错，warning 更明确）
            try:
                validate_public_url(page_url, resolve_host=resolve_host)
            except CoverSecurityError as exc:
                result.warnings.append(f"来源页地址被安全策略拒绝（{page_host}）：{exc}")
                continue
            result.pages_attempted += 1
            remaining = max(1.0, deadline - time.monotonic())
            try:
                fetched = _fetch_limited(
                    client,
                    page_url,
                    timeout=min(float(timeout), remaining),
                    max_bytes=PAGE_MAX_BYTES,
                    resolve_host=resolve_host,
                    accept_kind="html",
                )
            except CoverSecurityError as exc:
                result.warnings.append(f"来源页重定向被安全策略拒绝（{page_host}）：{exc}")
                continue
            except CoverFetchError as exc:
                result.warnings.append(f"来源页抓取失败（{page_host}）：{exc.code}")
                continue
            except httpx.TimeoutException:
                result.warnings.append(f"来源页抓取超时（{page_host}）")
                continue
            except httpx.HTTPError as exc:
                result.warnings.append(f"来源页请求失败（{page_host}）：{type(exc).__name__}")
                continue
            except Exception as exc:  # pragma: no cover - 兜底
                logger.warning("封面来源页处理异常 host=%s err=%s", page_host, type(exc).__name__)
                result.warnings.append(f"来源页处理异常（{page_host}）")
                continue

            html_text = _decode_html(fetched.data, fetched.content_type)
            candidates = extract_cover_candidates(html_text, fetched.final_url, isbn13=isbn13)
            if not candidates:
                result.warnings.append(f"来源页未解析到封面候选（{page_host}）")
                continue

            for img_url in candidates[:6]:
                if result.images_attempted >= max_images:
                    result.warnings.append("封面图片尝试次数达到上限，已停止")
                    return result
                if time.monotonic() >= deadline - 0.3:
                    result.warnings.append("封面抓取超出时间预算，已提前结束")
                    return result
                result.images_attempted += 1
                remaining = max(1.0, deadline - time.monotonic())
                try:
                    img_fetched = _fetch_limited(
                        client,
                        img_url,
                        timeout=min(float(timeout), remaining),
                        max_bytes=int(max_bytes),
                        resolve_host=resolve_host,
                        accept_kind="image",
                        referer=fetched.final_url,
                    )
                except CoverSecurityError as exc:
                    result.warnings.append(f"封面图片地址被安全策略拒绝：{exc}")
                    continue
                except CoverFetchError as exc:
                    result.warnings.append(f"封面图片抓取失败（{exc.code}）")
                    continue
                except httpx.TimeoutException:
                    result.warnings.append("封面图片下载超时")
                    continue
                except httpx.HTTPError as exc:
                    result.warnings.append(f"封面图片请求失败：{type(exc).__name__}")
                    continue
                except Exception as exc:  # pragma: no cover - 兜底
                    logger.warning("封面图片下载异常 err=%s", type(exc).__name__)
                    result.warnings.append("封面图片下载异常")
                    continue

                try:
                    filename = _save_cover_bytes(
                        img_fetched.data,
                        edition_id=edition_id,
                        covers_path=covers_path,
                        max_width=MAX_IMAGE_WIDTH,
                    )
                except CoverFetchError as exc:
                    result.warnings.append(f"封面图片校验失败（{exc.code}）")
                    continue
                except Exception as exc:  # pragma: no cover - 兜底
                    logger.warning("封面保存异常 err=%s", type(exc).__name__)
                    result.warnings.append("封面保存失败")
                    continue

                result.cover_path = filename
                result.cover_source_url = img_fetched.final_url
                result.source_page_url = fetched.final_url
                result.downloaded = True
                return result
    finally:
        if owns_client:
            try:
                client.close()
            except Exception:  # pragma: no cover
                pass
    return result
