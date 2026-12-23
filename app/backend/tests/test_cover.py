"""封面抓取与 SSRF 防护测试（MockTransport，不访问真实网络）。"""
from __future__ import annotations

import hashlib
import io
import sys
from pathlib import Path

import httpx
import pytest
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import test_lookup_fixtures as fx  # noqa: E402
from app.services import cover  # noqa: E402

PUBLIC_IP = ["93.184.216.34"]


def fake_resolve(host: str, port: int) -> list[str]:
    return list(PUBLIC_IP)


def make_client(handler) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
        follow_redirects=False,
    )


# ---------------------------------------------------------------------------
# SSRF 校验
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/cover.jpg",
        "http://127.0.0.2:80/a.jpg",
        "http://localhost/cover.jpg",
        "http://LOCALHOST./cover.jpg",
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.169.254/",
        "http://10.0.0.8/cover.jpg",
        "http://192.168.1.1/cover.jpg",
        "http://172.16.5.4/cover.jpg",
        "http://100.64.0.1/cover.jpg",
        "http://0.0.0.0/cover.jpg",
        "http://224.0.0.1/cover.jpg",
        "http://[::1]/cover.jpg",
        "http://[fc00::1]/cover.jpg",
        "http://[fe80::1]/cover.jpg",
        "http://[::ffff:127.0.0.1]/cover.jpg",
        "http://2130706433/cover.jpg",  # 十进制 IP 形式（按主机名解析，交给 resolver 拒绝）
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://metadata/computeMetadata/v1/",
        "http://foo.local/cover.jpg",
        "http://foo.internal/cover.jpg",
        "http://foo.localhost/cover.jpg",
        "file:///etc/passwd",
        "ftp://example.com/cover.jpg",
        "gopher://example.com/",
        "javascript:alert(1)",
        "data:image/png;base64,AAAA",
        "http://example.com:8080/cover.jpg",
        "http://example.com:22/cover.jpg",
        "https://example.com:8443/cover.jpg",
        "http://user:pass@example.com/cover.jpg",
        "http://example.com@127.0.0.1/cover.jpg",
        "http:///cover.jpg",
        "",
        "not a url",
    ],
)
def test_validate_public_url_rejects_ssrf_and_invalid(bad_url):
    # 对无法直接判定的主机名（如十进制 IP）解析为私网地址，确保拒绝
    with pytest.raises(cover.CoverSecurityError):
        cover.validate_public_url(bad_url, resolve_host=lambda host, port: ["127.0.0.1"])


def test_validate_public_url_allows_public_and_normalizes():
    url = cover.validate_public_url(
        "//img.cppinfo.cn/Content/img/abcFM.jpg", resolve_host=fake_resolve
    )
    assert url == "https://img.cppinfo.cn/Content/img/abcFM.jpg"

    # 默认端口被去掉；fragment 被去掉；host 小写
    url2 = cover.validate_public_url(
        "HTTPS://Book.Cppinfo.CN:443/Encyclopedias/home/index?id=1#frag", resolve_host=fake_resolve
    )
    assert url2 == "https://book.cppinfo.cn/Encyclopedias/home/index?id=1"

    # 显式 80 端口 http 保留（规范化后不写默认端口）
    url3 = cover.validate_public_url("http://example.com:80/a.jpg", resolve_host=fake_resolve)
    assert url3 == "http://example.com/a.jpg"

    # 域名解析到多个公网地址允许
    cover.validate_public_url("https://example.com/a.jpg", resolve_host=lambda h, p: ["93.184.216.34", "1.1.1.1"])


def test_validate_public_url_rejects_private_dns_resolution():
    with pytest.raises(cover.CoverSecurityError):
        cover.validate_public_url("https://evil.example.com/a.jpg", resolve_host=lambda h, p: ["10.1.2.3"])
    # 公网 + 私网混合也拒绝
    with pytest.raises(cover.CoverSecurityError):
        cover.validate_public_url(
            "https://evil.example.com/a.jpg", resolve_host=lambda h, p: ["93.184.216.34", "127.0.0.1"]
        )
    # 解析失败拒绝
    def boom(host, port):
        raise OSError("dns fail")

    with pytest.raises(cover.CoverSecurityError):
        cover.validate_public_url("https://no-such.example.com/a.jpg", resolve_host=boom)


# ---------------------------------------------------------------------------
# 候选解析
# ---------------------------------------------------------------------------
def test_extract_cover_candidates_og_image():
    html = """<html><head>
    <meta property="og:image" content="/images/cover-big.jpg">
    <meta name="twitter:image" content="https://cdn.example.com/tw.jpg">
    <link rel="image_src" href="//cdn.example.com/link.jpg">
    </head><body><img src="/logo.png"><img src="/img/book-cover.jpg" alt="封面"></body></html>"""
    cands = cover.extract_cover_candidates(html, "https://shop.example.com/product/1")
    assert cands[0] == "https://shop.example.com/images/cover-big.jpg"
    assert "https://cdn.example.com/tw.jpg" in cands
    assert "https://cdn.example.com/link.jpg" in cands
    assert "https://shop.example.com/img/book-cover.jpg" in cands
    assert not any("logo" in c for c in cands)


def test_extract_cover_candidates_cppinfo_pattern():
    html = """<html><body>
    <div class="book">
      <img src="https://img.cppinfo.cn/Content/img/2024/06/12/abc_123FM.jpg" alt="图书封面">
      <img src="https://img.cppinfo.cn/Content/img/icon_logo.png">
    </div></body></html>"""
    cands = cover.extract_cover_candidates(html, "http://book.cppinfo.cn/Encyclopedias/home/index?id=1")
    assert cands[0] == "https://img.cppinfo.cn/Content/img/2024/06/12/abc_123FM.jpg"
    # 即使没有 og:image，也能通过已知点位解析出 FM.jpg
    assert not any("logo" in c for c in cands)


def test_extract_cover_candidates_pmphmall_original_and_yuntaigo():
    html = """<html><head>
    <meta property="og:image" content="//image.pmphmall.com/imageServer/image/abc_250x250!.jpg">
    </head><body>
      <img src="https://image.pmphmall.com/imageServer/image/xyz.jpg_800x800!" alt="封面">
      <img src="https://xinhuapic.oss-cn-hangzhou.aliyuncs.com/book/9787117363310.jpg" alt="图书">
      <div data-bg="https://image.pmphmall.com/imageServer/image/bg.jpg"></div>
    </body></html>"""
    cands = cover.extract_cover_candidates(html, "https://www.pmphmall.com/gdsdetail/653097-331694")
    # 两种缩略后缀形式都取原图（实测为 `_250x250!.jpg`，历史形式为 `.jpg_250x250!`）
    assert "https://image.pmphmall.com/imageServer/image/abc.jpg" in cands
    assert "https://image.pmphmall.com/imageServer/image/xyz.jpg" in cands
    assert "https://xinhuapic.oss-cn-hangzhou.aliyuncs.com/book/9787117363310.jpg" in cands
    assert not any("_250x250!" in c for c in cands)
    assert not any("_800x800!" in c for c in cands)
    # 带规格后缀的商品图排在裸 imageServer 图片（可能是 logo/横幅）之前
    assert cands.index("https://image.pmphmall.com/imageServer/image/abc.jpg") < cands.index(
        "https://image.pmphmall.com/imageServer/image/bg.jpg"
    )


def test_extract_cover_candidates_json_ld_and_filters():
    html = """<html><head><script type="application/ld+json">
    {"@type":"Book","name":"医学统计学","image":["https://cdn.example.com/ld-cover.jpg"]}
    </script></head><body>
    <img src="/static/logo.png" alt="logo">
    <img src="/static/qrcode.jpg" alt="扫码">
    <img src="/static/placeholder.png">
    <img src="data:image/png;base64,AAAA" alt="封面">
    <img src="/img/cover.jpg" width="200" height="280" alt="封面">
    </body></html>"""
    cands = cover.extract_cover_candidates(html, "https://book.example.com/item/1")
    assert "https://cdn.example.com/ld-cover.jpg" in cands
    assert "https://book.example.com/img/cover.jpg" in cands
    assert not any("logo" in c or "qrcode" in c or "placeholder" in c for c in cands)
    assert not any(c.startswith("data:") for c in cands)


def test_extract_cover_candidates_empty_html():
    assert cover.extract_cover_candidates("", "https://example.com") == []
    assert cover.extract_cover_candidates("<html><body>hello</body></html>", "https://example.com") == []


# ---------------------------------------------------------------------------
# 正常抓取
# ---------------------------------------------------------------------------
def test_fetch_cover_success_from_og_image_pmphmall(tmp_path):
    covers = tmp_path / "covers"
    page_url = "https://www.pmphmall.com/gdsdetail/653097-331694"
    html = """<html><head>
    <meta property="og:image" content="//image.pmphmall.com/imageServer/image/abc_250x250!.jpg">
    </head><body><h1>医学统计学</h1></body></html>"""
    jpeg = fx.jpeg_bytes()
    seen = {"pages": [], "images": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.pmphmall.com":
            seen["pages"].append(str(request.url))
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})
        if request.url.host == "image.pmphmall.com":
            seen["images"].append(str(request.url))
            return httpx.Response(200, content=jpeg, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            7,
            [{"url": page_url, "source_type": "publisher_official", "title": "医学统计学"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            timeout=3.0,
            total_budget=5.0,
        )
    finally:
        client.close()

    assert result.downloaded is True
    assert result.cover_path is not None
    assert result.cover_path.startswith("cover_7_") and result.cover_path.endswith(".jpg")
    assert result.cover_path == f"cover_7_{hashlib.sha1(jpeg).hexdigest()[:10]}.jpg"
    saved = covers / result.cover_path
    assert saved.is_file()
    with Image.open(saved) as im:
        assert im.format == "JPEG"
        assert im.width <= cover.MAX_IMAGE_WIDTH
    # pmphmall 缩略后缀已去掉，下载的是原图 URL；封面来源 URL 记录真实图片地址
    assert seen["images"] == ["https://image.pmphmall.com/imageServer/image/abc.jpg"]
    assert result.cover_source_url == "https://image.pmphmall.com/imageServer/image/abc.jpg"
    assert result.source_page_url == page_url
    assert result.pages_attempted == 1 and result.images_attempted == 1
    assert result.warnings == []


def test_fetch_cover_cppinfo_pattern_and_png_conversion_resize(tmp_path):
    covers = tmp_path / "covers"
    page_url = "https://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"
    html = """<html><body><img src="https://img.cppinfo.cn/Content/img/2024/abc_123FM.jpg" alt="封面"></body></html>"""
    png = fx.png_bytes(width=1600, height=2400)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "book.cppinfo.cn":
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})
        if request.url.host == "img.cppinfo.cn":
            return httpx.Response(200, content=png, headers={"content-type": "image/png"})
        return httpx.Response(404)

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            3,
            [{"url": page_url, "source_type": "authoritative_bibliography"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            timeout=3.0,
        )
    finally:
        client.close()

    assert result.downloaded and result.cover_path
    saved = covers / result.cover_path
    assert saved.is_file()
    with Image.open(saved) as im:
        assert im.format == "JPEG"
        assert im.width == cover.MAX_IMAGE_WIDTH  # 等比限宽
        assert im.height == int(round(2400 * cover.MAX_IMAGE_WIDTH / 1600))
    assert result.cover_source_url == "https://img.cppinfo.cn/Content/img/2024/abc_123FM.jpg"


def test_fetch_cover_prefers_publisher_and_skips_ssrf_page(tmp_path):
    covers = tmp_path / "covers"
    html = """<html><body><img src="https://img.cppinfo.cn/Content/img/bookFM.jpg" alt="封面"></body></html>"""
    seen = {"pages": [], "images": []}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "book.cppinfo.cn":
            seen["pages"].append(str(request.url))
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})
        if host == "img.cppinfo.cn":
            seen["images"].append(str(request.url))
            return httpx.Response(200, content=fx.jpeg_bytes(), headers={"content-type": "image/jpeg"})
        return httpx.Response(500, text="should not be called")

    sources = [
        {"url": "http://127.0.0.1/internal.jpg", "source_type": "publisher_official"},
        {"url": "https://book.cppinfo.cn/Encyclopedias/home/index?id=4724874", "source_type": "authoritative_bibliography"},
    ]
    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            9, sources, covers_path=covers, client=client, resolve_host=fake_resolve, timeout=3.0
        )
    finally:
        client.close()

    assert result.downloaded is True
    # 内网来源页被拒绝、未被请求；随后 cppinfo 页面成功
    assert seen["pages"] == ["https://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"]
    assert any("安全策略拒绝" in w for w in result.warnings)
    assert result.pages_attempted == 1


# ---------------------------------------------------------------------------
# 失败与限制
# ---------------------------------------------------------------------------
def test_fetch_cover_rejects_redirect_to_internal(tmp_path):
    covers = tmp_path / "covers"
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(
            302, headers={"location": "http://169.254.169.254/latest/meta-data/"}, text="redirect"
        )

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            1,
            [{"url": "https://book.cppinfo.cn/redirect", "source_type": "authoritative_bibliography"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            timeout=3.0,
        )
    finally:
        client.close()

    assert result.cover_path is None and result.downloaded is False
    assert requested == ["https://book.cppinfo.cn/redirect"]  # 未跟随到内网地址
    assert any("安全策略" in w for w in result.warnings)


def test_fetch_cover_bad_image_then_good_image(tmp_path):
    covers = tmp_path / "covers"
    html = """<html><head>
    <meta property="og:image" content="https://img.cppinfo.cn/bad.jpg">
    </head><body><img src="https://img.cppinfo.cn/good.jpg" alt="封面"></body></html>"""
    images: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "book.cppinfo.cn":
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})
        if host == "img.cppinfo.cn":
            images.append(str(request.url))
            if "bad" in request.url.path:
                return httpx.Response(200, content=b"this is not an image", headers={"content-type": "image/jpeg"})
            return httpx.Response(200, content=fx.jpeg_bytes(), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            4,
            [{"url": "https://book.cppinfo.cn/page", "source_type": "authoritative_bibliography"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            timeout=3.0,
        )
    finally:
        client.close()

    assert result.downloaded is True
    assert result.cover_source_url == "https://img.cppinfo.cn/good.jpg"
    assert len(images) == 2
    assert images[0] == "https://img.cppinfo.cn/bad.jpg"
    assert any("校验失败" in w or "invalid_image" in w for w in result.warnings)


def test_fetch_cover_rejects_non_image_content_type(tmp_path):
    covers = tmp_path / "covers"
    html = """<html><head><meta property="og:image" content="https://img.cppinfo.cn/fake.jpg"></head></html>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "book.cppinfo.cn":
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        return httpx.Response(200, text="<html>not an image</html>", headers={"content-type": "text/html"})

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            4,
            [{"url": "https://book.cppinfo.cn/page", "source_type": "authoritative_bibliography"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            timeout=3.0,
        )
    finally:
        client.close()

    assert result.cover_path is None
    assert any("not_image" in w for w in result.warnings)


def test_fetch_cover_enforces_size_limit(tmp_path):
    covers = tmp_path / "covers"
    html = """<html><head><meta property="og:image" content="https://img.cppinfo.cn/big.jpg"></head></html>"""
    big = fx.jpeg_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "book.cppinfo.cn":
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        return httpx.Response(200, content=big, headers={"content-type": "image/jpeg"})

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            4,
            [{"url": "https://book.cppinfo.cn/page", "source_type": "authoritative_bibliography"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            timeout=3.0,
            max_bytes=100,  # 远小于图片体积
        )
    finally:
        client.close()

    assert result.cover_path is None
    assert not covers.exists() or not any(covers.iterdir())
    assert any("too_large" in w for w in result.warnings)


def test_fetch_cover_timeout_and_too_many_redirects(tmp_path):
    covers = tmp_path / "covers"
    sources = [{"url": "https://book.cppinfo.cn/page", "source_type": "authoritative_bibliography"}]

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = make_client(timeout_handler)
    try:
        result = cover.fetch_cover(1, sources, covers_path=covers, client=client, resolve_host=fake_resolve, timeout=1.0)
    finally:
        client.close()
    assert result.cover_path is None
    assert any("超时" in w for w in result.warnings)

    def redirect_loop(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://book.cppinfo.cn/page"}, text="loop")

    client = make_client(redirect_loop)
    try:
        result = cover.fetch_cover(1, sources, covers_path=covers, client=client, resolve_host=fake_resolve, timeout=1.0)
    finally:
        client.close()
    assert result.cover_path is None
    assert any("too_many_redirects" in w for w in result.warnings)


def test_fetch_cover_limits_pages_and_warns_when_no_candidates(tmp_path):
    covers = tmp_path / "covers"
    pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pages.append(str(request.url))
        if request.url.host == "book.cppinfo.cn":
            return httpx.Response(200, text="<html><body>no images here</body></html>", headers={"content-type": "text/html"})
        return httpx.Response(404)

    sources = [
        {"url": f"https://book.cppinfo.cn/page{i}", "source_type": "authoritative_bibliography"}
        for i in range(6)
    ]
    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            1, sources, covers_path=covers, client=client, resolve_host=fake_resolve, timeout=2.0, max_pages=3
        )
    finally:
        client.close()

    assert result.cover_path is None
    assert result.pages_attempted == 3
    assert len(pages) == 3
    assert any("未解析到封面候选" in w for w in result.warnings)


def test_fetch_cover_keeps_existing_file(tmp_path):
    covers = tmp_path / "covers"
    covers.mkdir(parents=True, exist_ok=True)
    existing_name = "cover_9_oldhash123.jpg"
    (covers / existing_name).write_bytes(fx.jpeg_bytes())

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应被调用
        raise AssertionError("已有封面时不应发起网络请求")

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            9,
            [{"url": "https://book.cppinfo.cn/page", "source_type": "authoritative_bibliography"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            existing_path=existing_name,
            existing_source_url="https://img.cppinfo.cn/old.jpg",
        )
    finally:
        client.close()

    assert result.kept_existing is True
    assert result.cover_path == existing_name
    assert result.cover_source_url == "https://img.cppinfo.cn/old.jpg"
    assert result.pages_attempted == 0
    assert result.warnings == []


def test_fetch_cover_retries_when_existing_file_missing(tmp_path):
    covers = tmp_path / "covers"
    html = """<html><head><meta property="og:image" content="https://img.cppinfo.cn/new.jpg"></head></html>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "book.cppinfo.cn":
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        return httpx.Response(200, content=fx.jpeg_bytes(), headers={"content-type": "image/jpeg"})

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            9,
            [{"url": "https://book.cppinfo.cn/page", "source_type": "authoritative_bibliography"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            existing_path="cover_9_missing.jpg",
            existing_source_url="https://img.cppinfo.cn/old.jpg",
            timeout=2.0,
        )
    finally:
        client.close()

    assert result.kept_existing is False
    assert result.downloaded is True
    assert result.cover_path and result.cover_path.startswith("cover_9_")
    assert result.cover_source_url == "https://img.cppinfo.cn/new.jpg"


def test_fetch_cover_pmphmall_prefers_product_cover_over_bare_logo(tmp_path):
    """实测：pmphmall 顶部 logo 也是 imageServer 图片（385×66）；带 _250x250! 的商品图应优先。"""
    covers = tmp_path / "covers"
    html = """<html><body>
      <img src="https://image.pmphmall.com/imageServer/image/598417top.jpg" alt="人卫智慧服务商城">
      <img src="https://image.pmphmall.com/imageServer/image/66972b4c_250x250!.jpg" alt="医学统计学（第8版）">
    </body></html>"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "www.pmphmall.com":
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})
        if host == "image.pmphmall.com":
            seen.append(str(request.url))
            if "66972b4c" in request.url.path:
                return httpx.Response(200, content=fx.jpeg_bytes(800, 800), headers={"content-type": "image/jpeg"})
            return httpx.Response(200, content=fx.jpeg_bytes(385, 66), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            11,
            [{"url": "https://www.pmphmall.com/gdsdetail/653097-331694", "source_type": "publisher_official"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            timeout=3.0,
        )
    finally:
        client.close()

    assert result.downloaded is True
    # 商品图（原图 URL，去掉缩略后缀）优先下载；未请求裸 logo 图
    assert seen == ["https://image.pmphmall.com/imageServer/image/66972b4c.jpg"]
    assert result.cover_source_url == "https://image.pmphmall.com/imageServer/image/66972b4c.jpg"
    with Image.open(covers / result.cover_path) as im:
        assert im.width == 800 and im.height == 800
        assert not (im.width >= 300 and im.height <= 100)  # 不是 385×66 的横幅 logo


def test_fetch_cover_rejects_logo_dimensions_and_continues(tmp_path):
    """logo/横幅（短边 <150 或宽高比异常）应被拒绝并继续尝试下一张真实封面。"""
    covers = tmp_path / "covers"
    # 横幅图在文档中先出现，故候选顺序为先横幅、后真实封面；验证前者因尺寸/比例被拒后能继续
    html = """<html><body>
      <img src="https://image.pmphmall.com/imageServer/image/598417top.jpg" alt="站点顶部横幅">
      <meta property="og:image" content="//image.pmphmall.com/imageServer/image/66972b4c.jpg">
    </body></html>"""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "www.pmphmall.com":
            return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})
        if host == "image.pmphmall.com":
            seen.append(str(request.url))
            if "598417" in request.url.path:
                return httpx.Response(200, content=fx.jpeg_bytes(385, 66), headers={"content-type": "image/jpeg"})
            return httpx.Response(200, content=fx.jpeg_bytes(800, 800), headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    client = make_client(handler)
    try:
        result = cover.fetch_cover(
            12,
            [{"url": "https://www.pmphmall.com/gdsdetail/653097-331694", "source_type": "publisher_official"}],
            covers_path=covers,
            client=client,
            resolve_host=fake_resolve,
            timeout=3.0,
        )
    finally:
        client.close()

    assert result.downloaded is True
    assert seen[0] == "https://image.pmphmall.com/imageServer/image/598417top.jpg"
    assert seen[1] == "https://image.pmphmall.com/imageServer/image/66972b4c.jpg"
    assert result.cover_source_url == "https://image.pmphmall.com/imageServer/image/66972b4c.jpg"
    assert any("校验失败" in w or "尺寸过小" in w for w in result.warnings)
    with Image.open(covers / result.cover_path) as im:
        assert im.width == 800 and im.height == 800


def test_fetch_cover_no_sources(tmp_path):
    result = cover.fetch_cover(1, [], covers_path=tmp_path / "covers")
    assert result.cover_path is None
    assert result.warnings and "无可用检索来源" in result.warnings[0]
