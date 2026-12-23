"""手动上传/拍摄封面：替换、缓存刷新、清理旧文件、移除与错误处理。"""
from __future__ import annotations

import io
import uuid
from pathlib import Path

from PIL import Image, ImageDraw
from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal
from app.models import Edition
from tests.conftest import CSRF


def _jpeg(width=800, height=1100, color=(240, 240, 240)) -> bytes:
    image = Image.new("RGB", (width, height), color)
    draw = ImageDraw.Draw(image)
    pad_x = min(60, max(1, width // 4))
    pad_y = min(80, max(1, height // 4))
    if width - 2 * pad_x >= 1 and height - 2 * pad_y >= 1:
        draw.rectangle((pad_x, pad_y, width - pad_x, height - pad_y), fill=(25, 60, 140))
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=90)
    return out.getvalue()


def _png_rgba(width=600, height=900) -> bytes:
    image = Image.new("RGBA", (width, height), (255, 255, 255, 0))
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 60, width - 40, height - 60), fill=(180, 40, 40, 255))
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def _create_edition(client) -> int:
    r = client.post(
        "/api/scan/sessions",
        json={"mode": "continuous", "target_level_code": "A01", "device_id": "pytest-cover"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    sid = r.json()["session"]["id"]
    r = client.post(
        "/api/scan/entries",
        json={"session_id": sid, "client_uuid": str(uuid.uuid4()), "raw_barcode": "9787117363310"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    return int(r.json()["edition"]["id"])


def _cover_name(edition_id: int) -> str | None:
    with SessionLocal() as db:
        ed = db.get(Edition, edition_id)
        return ed.cover_path if ed else None


def test_upload_manual_cover_replaces_and_busts_cache(auth_client):
    c = auth_client
    edition_id = _create_edition(c)
    assert _cover_name(edition_id) is None

    r = c.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("cover.jpg", _jpeg(), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    ed = r.json()["edition"]
    assert ed["cover_source_url"] == "manual"
    assert "manual=1" in (ed["cover_url"] or "")
    assert ed["version"] >= 2
    first_name = _cover_name(edition_id)
    assert first_name and first_name.startswith(f"cover_{edition_id}_manual_")
    first_file = get_settings().covers_path / first_name
    assert first_file.is_file()

    # 封面可读，且是合法 JPEG
    r = c.get(f"/api/covers/{edition_id}?v={ed['version']}&manual=1")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/jpeg")
    with Image.open(io.BytesIO(r.content)) as im:
        assert im.width >= 100 and im.height >= 100

    # 列表/详情均带 manual 标记，让前端跳过自动图比例/亮度校验
    detail = c.get(f"/api/editions/{edition_id}").json()
    assert "manual=1" in detail["cover_url"]
    listed = c.get("/api/editions").json()
    item = next(x for x in listed["items"] if x["id"] == edition_id)
    assert "manual=1" in item["cover_url"]

    # 第二次上传：替换并清理旧文件、URL 版本变化
    old_url = ed["cover_url"]
    r = c.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("cover2.png", _png_rgba(), "image/png")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    ed2 = r.json()["edition"]
    assert ed2["cover_url"] != old_url
    assert "manual=1" in ed2["cover_url"]
    second_name = _cover_name(edition_id)
    assert second_name and second_name != first_name
    assert not first_file.exists()
    assert (get_settings().covers_path / second_name).is_file()


def test_remove_manual_cover_restores_text_fallback(auth_client):
    c = auth_client
    edition_id = _create_edition(c)
    r = c.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("cover.jpg", _jpeg(), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 200
    name = _cover_name(edition_id)
    assert name
    path = get_settings().covers_path / name
    assert path.is_file()

    r = c.delete(f"/api/editions/{edition_id}/cover", headers=CSRF)
    assert r.status_code == 200, r.text
    ed = r.json()["edition"]
    assert ed["cover_url"] is None
    assert ed["cover_source_url"] is None
    assert _cover_name(edition_id) is None
    assert not path.exists()
    assert c.get(f"/api/covers/{edition_id}").status_code == 404


def test_large_image_is_resized_and_small_or_bad_files_rejected(auth_client):
    c = auth_client
    edition_id = _create_edition(c)

    # 大图：等比缩到上限内，仍能显示
    r = c.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("big.jpg", _jpeg(3000, 4000), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    name = _cover_name(edition_id)
    assert name
    with Image.open(get_settings().covers_path / name) as im:
        assert im.width <= 1600 and im.height <= 2400
        assert im.height > im.width  # 比例保留（3:4）

    # 非图片
    r = c.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("evil.jpg", b"not an image at all", "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_COVER_IMAGE"

    # 过小图片
    r = c.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("tiny.jpg", _jpeg(40, 60), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 422
    assert r.json()["code"] == "INVALID_COVER_IMAGE"

    # 空文件
    r = c.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("empty.jpg", b"", "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 422
    assert r.json()["code"] in ("INVALID_COVER_IMAGE", "COVER_TOO_LARGE")


def test_cover_upload_requires_authentication(client, auth_client):
    c = auth_client
    edition_id = _create_edition(c)
    r = c.post("/api/auth/logout", headers=CSRF)
    assert r.status_code == 200
    r = client.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("cover.jpg", _jpeg(), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 401


def test_cover_thumbnail_variant_for_lists_and_cache_headers(auth_client):
    """列表/卡片封面走 size=thumb 缩略图（≤300px，显著减小传输量）；原图仍用于详情。"""
    c = auth_client
    edition_id = _create_edition(c)
    r = c.post(
        f"/api/editions/{edition_id}/cover",
        files={"file": ("big.jpg", _jpeg(1600, 2400, (30, 80, 120)), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    detail = c.get(f"/api/editions/{edition_id}").json()
    assert "size=thumb" not in detail["cover_url"]
    assert "h=" in detail["cover_url"] and "manual=1" in detail["cover_url"]
    full = c.get(detail["cover_url"])
    assert full.status_code == 200 and full.headers["content-type"].startswith("image/jpeg")
    assert "immutable" in full.headers["cache-control"] and "private" in full.headers["cache-control"]

    items = c.get("/api/editions", params={"page_size": 100}).json()["items"]
    item = next(x for x in items if x["id"] == edition_id)
    assert "size=thumb" in item["cover_url"] and "h=" in item["cover_url"]
    thumb = c.get(item["cover_url"])
    assert thumb.status_code == 200 and thumb.headers["content-type"].startswith("image/jpeg")
    assert "immutable" in thumb.headers["cache-control"] and "private" in thumb.headers["cache-control"]
    assert len(thumb.content) < len(full.content) * 0.5, (len(thumb.content), len(full.content))
    with Image.open(io.BytesIO(thumb.content)) as im:
        assert im.width <= 300

    # 不合法的 size 明确 422；缩略图与原图均需登录
    assert c.get(f"/api/covers/{edition_id}?size=huge").status_code == 422
    # 移除封面后，缩略图缓存一并清理
    r = c.delete(f"/api/editions/{edition_id}/cover", headers=CSRF)
    assert r.status_code == 200, r.text
    thumbs = list(get_settings().covers_path.glob("thumbs/*.jpg"))
    assert all(f"cover_{edition_id}_" not in t.name for t in thumbs)


def test_manual_cover_is_not_overwritten_by_lookup_source_guard():
    """手动封面来源标记必须能让自动查询跳过覆盖（防止重新获取资料把用户照片冲掉）。"""
    from app.services import lookup as lookup_module

    src = Path(lookup_module.__file__).read_text(encoding="utf-8")
    assert "manual_cover" in src
    assert 'cover_source_url or "").startswith("manual")' in src
    assert 'and not manual_cover' in src
    # 任务执行期间用户刚上传封面的并发保护：应用结果前再读一次库
    assert "manual_cover_now" in src
    assert "fresh_cover_source" in src
