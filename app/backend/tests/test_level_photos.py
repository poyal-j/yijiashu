"""V1.1 层位实拍照片：上传 / 查看 / 更换 / 删除 / 校验 / 鉴权。"""
from __future__ import annotations

from io import BytesIO

from PIL import Image
from sqlalchemy import select

from app.config import get_settings
from app.models import AuditLog, ShelfLevel
from tests.conftest import CSRF


def _image_bytes(fmt: str = "JPEG", size: tuple[int, int] = (900, 600), color=(40, 120, 90)) -> bytes:
    img = Image.new("RGB", size, color)
    # 加一点变化，避免全纯色被压缩得过小
    for x in range(0, size[0], 40):
        img.putpixel((x, min(size[1] - 1, x % size[1])), (200, 60, 40))
    buf = BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def test_level_photo_upload_view_replace_delete(auth_client, db):
    # 无照片时 detail 返回 photo_url=None
    detail = auth_client.get("/api/shelves/levels/A01").json()
    assert detail["photo_url"] is None
    assert auth_client.get("/api/shelves/levels/A01/photo").status_code == 404

    # 上传 JPEG
    r = auth_client.post(
        "/api/shelves/levels/A01/photo",
        files={"file": ("shelf-a01.jpg", _image_bytes("JPEG"), "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    url = body["photo_url"]
    assert url and "/api/shelves/levels/A01/photo?v=" in url
    assert body["level"]["photo_url"] == url
    # 详情 / 书架列表均带 photo_url
    detail = auth_client.get("/api/shelves/levels/A01").json()
    assert detail["photo_url"] == url
    shelves = auth_client.get("/api/shelves").json()
    a01 = next(lv for shelf in shelves["items"] for lv in shelf["levels"] if lv["code"] == "A01")
    assert a01["photo_url"] == url

    # 读取图片（JPEG 头）与缓存头
    img = auth_client.get(url)
    assert img.status_code == 200
    assert img.headers["content-type"].startswith("image/jpeg")
    assert img.content[:2] == b"\xff\xd8"
    assert "immutable" in img.headers.get("cache-control", "")
    # 未登录不能读取照片
    from app.main import app  # noqa: F401
    # 用独立 client 验证 401
    from fastapi.testclient import TestClient

    with TestClient(auth_client.app) as anon:
        assert anon.get(url).status_code == 401
        assert anon.get("/api/shelves/levels/A01").status_code == 401

    # 记录旧文件名，更换 PNG 后旧文件应被清理、URL 变化
    db.expire_all()
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == "A01"))
    old_name = level.photo_path
    old_file = get_settings().covers_path / old_name
    assert old_file.exists()

    r2 = auth_client.post(
        "/api/shelves/levels/A01/photo",
        files={"file": ("shelf-a01.png", _image_bytes("PNG", (500, 900), (10, 80, 160)), "image/png")},
        headers=CSRF,
    )
    assert r2.status_code == 200, r2.text
    new_url = r2.json()["photo_url"]
    assert new_url != url
    db.expire_all()
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == "A01"))
    new_file = get_settings().covers_path / level.photo_path
    assert new_file.exists() and new_file != old_file
    assert not old_file.exists()
    assert auth_client.get(new_url).status_code == 200

    # 审计
    audits = db.scalars(select(AuditLog).where(AuditLog.action == "level.photo.upload")).all()
    assert len(audits) == 2
    hist = auth_client.get("/api/history", params={"action": "shelf", "limit": 20}).json()
    assert any("层位照片" in (row.get("action_label") or "") for row in (hist.get("items") or []))

    # 删除
    d = auth_client.delete("/api/shelves/levels/A01/photo", headers=CSRF)
    assert d.status_code == 200, d.text
    assert d.json()["photo_url"] is None
    assert d.json()["level"]["photo_url"] is None
    assert auth_client.get("/api/shelves/levels/A01/photo").status_code == 404
    db.expire_all()
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == "A01"))
    assert level.photo_path is None
    assert not new_file.exists()
    # 重复删除：幂等成功（保持无照片）
    d2 = auth_client.delete("/api/shelves/levels/A01/photo", headers=CSRF)
    assert d2.status_code == 200 and d2.json()["photo_url"] is None
    assert len(db.scalars(select(AuditLog).where(AuditLog.action == "level.photo.delete")).all()) == 1


def test_level_photo_rejects_non_image_and_bad_level(auth_client, db):
    # 假图片
    r = auth_client.post(
        "/api/shelves/levels/A01/photo",
        files={"file": ("fake.jpg", b"this is not an image", "image/jpeg")},
        headers=CSRF,
    )
    assert r.status_code == 422 and r.json()["code"] == "INVALID_LEVEL_PHOTO"
    # 空文件
    r_empty = auth_client.post(
        "/api/shelves/levels/A01/photo",
        files={"file": ("empty.jpg", b"", "image/jpeg")},
        headers=CSRF,
    )
    assert r_empty.status_code == 422
    # 不存在的层位
    r_bad = auth_client.post(
        "/api/shelves/levels/Z99/photo",
        files={"file": ("ok.jpg", _image_bytes("JPEG"), "image/jpeg")},
        headers=CSRF,
    )
    assert r_bad.status_code == 404
    # 校验失败等不应留下 photo_path
    db.expire_all()
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == "A01"))
    assert level.photo_path is None
    # 支持 WebP
    r_webp = auth_client.post(
        "/api/shelves/levels/A01/photo",
        files={"file": ("shelf.webp", _image_bytes("WEBP", (600, 400)), "image/webp")},
        headers=CSRF,
    )
    assert r_webp.status_code == 200, r_webp.text
    # 清理，避免影响其他测试（临时数据目录）
    auth_client.delete("/api/shelves/levels/A01/photo", headers=CSRF)
