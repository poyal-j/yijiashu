"""电子书：上传校验、鉴权读取、状态、删除与补全清单（V1.0 补齐）。

使用 conftest 的隔离临时库/数据目录；不触碰真实 data/library.sqlite3 与 data/ebooks。
"""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from urllib.parse import quote

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.db import SessionLocal, utcnow
from app.models import AuditLog, EbookFile, Edition, User
from tests.conftest import CSRF

PDF_BYTES = (
    b"%PDF-1.4\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    b"trailer\n<< /Root 1 0 R >>\n%%EOF\n"
)
PDF_BYTES_2 = PDF_BYTES.replace(b"%PDF-1.4", b"%PDF-1.7") + b"% second edition\n"
PDF_BYTES_3 = PDF_BYTES + b"% third file\n"


def _epub_bytes(
    mimetype: bytes = b"application/epub+zip",
    *,
    include_mimetype: bool = True,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if include_mimetype:
            zf.writestr("mimetype", mimetype, compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr("OEBPS/content.opf", "<package/>")
    return buf.getvalue()


EPUB_BYTES = _epub_bytes()


@pytest.fixture(autouse=True)
def _clean_new_ebook_files():
    """清理本测试新建的电子书文件，避免污染同 session 的其他测试（如备份）。"""
    root = get_settings().ebooks_path
    root.mkdir(parents=True, exist_ok=True)
    before = {p.name for p in root.iterdir() if p.is_file()}
    yield
    for p in root.iterdir():
        if p.is_file() and p.name not in before:
            p.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def _create_edition(client, title: str = "医学统计学", *, authors: list[dict] | None = None) -> int:
    payload: dict = {"title": title, "shelf_level_code": "A01"}
    if authors:
        payload["authors"] = authors
    r = client.post("/api/editions/manual", json=payload, headers=CSRF)
    assert r.status_code == 200, r.text
    return int(r.json()["edition"]["id"])


def _upload(
    client,
    edition_id: int,
    data: bytes,
    filename: str = "医学统计学.pdf",
    content_type: str = "application/pdf",
):
    return client.post(
        f"/api/editions/{edition_id}/ebooks",
        files={"file": (filename, data, content_type)},
        headers=CSRF,
    )


def _set_status(client, edition_id: int, status: str):
    return client.patch(
        f"/api/editions/{edition_id}/ebook-status",
        json={"ebook_status": status},
        headers=CSRF,
    )


def _detail(client, edition_id: int) -> dict:
    r = client.get(f"/api/editions/{edition_id}")
    assert r.status_code == 200, r.text
    return r.json()


def _ebook_rows(edition_id: int) -> list[EbookFile]:
    with SessionLocal() as session:
        return list(
            session.scalars(
                select(EbookFile).where(EbookFile.edition_id == edition_id).order_by(EbookFile.id)
            ).all()
        )


def _edition_row(edition_id: int) -> Edition | None:
    with SessionLocal() as session:
        return session.get(Edition, edition_id)


def _audit_rows(action: str) -> list[AuditLog]:
    with SessionLocal() as session:
        return list(
            session.scalars(
                select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)
            ).all()
        )


def _user_id(username: str = "lin") -> int:
    with SessionLocal() as session:
        uid = session.scalar(select(User.id).where(User.username == username))
        assert uid is not None
        return int(uid)


def _ebook_file_names() -> set[str]:
    root = get_settings().ebooks_path
    if not root.is_dir():
        return set()
    return {p.name for p in root.iterdir() if p.is_file()}


# ---------------------------------------------------------------------------
# 上传 / 读取
# ---------------------------------------------------------------------------
def test_upload_pdf_stores_file_and_streams_with_range(auth_client):
    c = auth_client
    edition_id = _create_edition(c, "医学统计学")
    before = _detail(c, edition_id)
    assert before["ebook_status"] == "missing"
    assert before["ebooks"] == []

    filename = "医学统计学（第8版）.pdf"
    r = _upload(c, edition_id, PDF_BYTES, filename)
    assert r.status_code == 200, r.text
    payload = r.json()
    ebook = payload["ebook"]
    assert ebook["edition_id"] == edition_id
    assert ebook["filename"] == filename
    assert ebook["format"] == "pdf"
    assert ebook["mime"] == "application/pdf"
    assert ebook["size_bytes"] == len(PDF_BYTES)
    assert ebook["file_url"] == f"/api/ebooks/{ebook['id']}/file"
    assert ebook["uploaded_by_name"] == "小林"
    assert ebook["created_at"]
    assert set(ebook) >= {
        "id",
        "edition_id",
        "filename",
        "format",
        "mime",
        "size_bytes",
        "file_url",
        "uploaded_by_name",
        "created_at",
    }

    # 上传响应里的 edition 已带 ebook 列表与状态
    edition = payload["edition"]
    assert edition["ebook_status"] == "have"
    assert [e["id"] for e in edition["ebooks"]] == [ebook["id"]]
    assert edition["ebooks"][0]["file_url"] == ebook["file_url"]

    # 详情的 edition_detail.ebooks 与 ebook_status
    detail = _detail(c, edition_id)
    assert detail["ebook_status"] == "have"
    assert [e["id"] for e in detail["ebooks"]] == [ebook["id"]]
    assert detail["ebooks"][0]["uploaded_by_name"] == "小林"

    # 存储：随机名、位于 data/ebooks、内容与上传一致，不使用用户文件名
    rows = _ebook_rows(edition_id)
    assert len(rows) == 1
    stored = rows[0]
    assert re.fullmatch(r"eb_[0-9a-f]{32}\.pdf", stored.stored_name)
    assert stored.filename == filename
    assert stored.stored_name != filename
    assert filename not in stored.stored_name
    stored_path = get_settings().ebooks_path / stored.stored_name
    assert stored_path.is_file()
    assert stored_path.parent.resolve() == get_settings().ebooks_path.resolve()
    assert stored_path.read_bytes() == PDF_BYTES
    assert stored.sha256 == hashlib.sha256(PDF_BYTES).hexdigest()
    assert stored.uploaded_by == _user_id("lin")

    # 书库列表兼容字段：ebook_count / ebook_status；filter=ebook 可筛到
    listed = c.get("/api/editions").json()["items"]
    item = next(x for x in listed if x["id"] == edition_id)
    assert item["ebook_status"] == "have"
    assert item["ebook_count"] == 1
    filtered = c.get("/api/editions", params={"filter": "ebook"}).json()["items"]
    assert any(x["id"] == edition_id for x in filtered)

    # 审计 ebook.upload
    audits = _audit_rows("ebook.upload")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.actor_id == _user_id("lin")
    assert audit.entity_type == "ebook"
    assert audit.entity_id == ebook["id"]
    assert audit.before_json["ebook_status"] == "missing"
    assert audit.after_json["edition_id"] == edition_id
    assert audit.after_json["title"] == "医学统计学"
    assert audit.after_json["filename"] == filename
    assert audit.after_json["format"] == "pdf"
    assert audit.after_json["size_bytes"] == len(PDF_BYTES)
    assert audit.after_json["sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
    assert audit.after_json["ebook_status"] == "have"

    # 鉴权读取：完整文件内容与安全响应头
    r = c.get(ebook["file_url"])
    assert r.status_code == 200, r.text
    assert r.content == PDF_BYTES
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-length"] == str(len(PDF_BYTES))
    assert r.headers["cache-control"] == "private, no-store"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["accept-ranges"] == "bytes"
    disposition = r.headers["content-disposition"]
    assert disposition.startswith("inline;")
    assert f"filename*=utf-8''{quote(filename)}" in disposition
    assert "\r" not in disposition and "\n" not in disposition

    # Range（PDF.js 兼容）：单区间 206
    r = c.get(ebook["file_url"], headers={"Range": "bytes=0-4"})
    assert r.status_code == 206, r.text
    assert r.content == b"%PDF-"
    assert r.headers["content-range"] == f"bytes 0-4/{len(PDF_BYTES)}"
    assert r.headers["content-length"] == "5"
    assert r.headers["content-type"] == "application/pdf"

    r = c.get(ebook["file_url"], headers={"Range": f"bytes={len(PDF_BYTES) - 6}-"})
    assert r.status_code == 206
    assert r.content == PDF_BYTES[-6:]
    assert r.headers["content-range"] == f"bytes {len(PDF_BYTES) - 6}-{len(PDF_BYTES) - 1}/{len(PDF_BYTES)}"


def test_upload_epub_accepts_valid_zip_and_serves_mime(auth_client):
    c = auth_client
    edition_id = _create_edition(c, "内科学")
    filename = "内科学（第10版）.epub"
    r = _upload(c, edition_id, EPUB_BYTES, filename, "application/epub+zip")
    assert r.status_code == 200, r.text
    ebook = r.json()["ebook"]
    assert ebook["format"] == "epub"
    assert ebook["mime"] == "application/epub+zip"
    assert ebook["size_bytes"] == len(EPUB_BYTES)
    assert ebook["filename"] == filename

    rows = _ebook_rows(edition_id)
    assert len(rows) == 1
    assert re.fullmatch(r"eb_[0-9a-f]{32}\.epub", rows[0].stored_name)
    assert rows[0].sha256 == hashlib.sha256(EPUB_BYTES).hexdigest()
    assert (get_settings().ebooks_path / rows[0].stored_name).read_bytes() == EPUB_BYTES

    r = c.get(ebook["file_url"])
    assert r.status_code == 200, r.text
    assert r.content == EPUB_BYTES
    assert r.headers["content-type"] == "application/epub+zip"
    assert r.headers["content-disposition"].startswith("inline;")
    assert f"filename*=utf-8''{quote(filename)}" in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "private, no-store"

    audit = _audit_rows("ebook.upload")[0]
    assert audit.after_json["format"] == "epub"
    assert audit.after_json["sha256"] == hashlib.sha256(EPUB_BYTES).hexdigest()


def test_duplicate_upload_rejected_per_edition(auth_client):
    c = auth_client
    ed_a = _create_edition(c, "重复测试 A")
    ed_b = _create_edition(c, "重复测试 B")

    r = _upload(c, ed_a, PDF_BYTES, "a.pdf")
    assert r.status_code == 200, r.text
    first_id = r.json()["ebook"]["id"]
    files_before = _ebook_file_names()

    # 同一书目相同哈希（即使文件名不同）→ 409 DUPLICATE_EBOOK，不新增文件/记录/审计
    r = _upload(c, ed_a, PDF_BYTES, "another-name.pdf")
    assert r.status_code == 409, r.text
    body = r.json()
    assert body["code"] == "DUPLICATE_EBOOK"
    assert body["details"]["edition_id"] == ed_a
    assert body["details"]["ebook_id"] == first_id
    assert body["details"]["filename"] == "a.pdf"
    assert body["details"]["sha256"] == hashlib.sha256(PDF_BYTES).hexdigest()
    assert "重复" in body["message"] or "已上传" in body["message"]
    assert [row.id for row in _ebook_rows(ed_a)] == [first_id]
    assert _ebook_file_names() == files_before
    assert len(_audit_rows("ebook.upload")) == 1

    # 相同文件上传到另一书目允许（判重范围＝同一书目）
    r = _upload(c, ed_b, PDF_BYTES, "a.pdf")
    assert r.status_code == 200, r.text
    assert _detail(c, ed_b)["ebook_status"] == "have"

    # 同一书目不同内容允许
    r = _upload(c, ed_a, PDF_BYTES_2, "b.pdf")
    assert r.status_code == 200, r.text
    assert len(_ebook_rows(ed_a)) == 2

    # 删除原文件后，同一内容可以重新上传
    r = c.delete(f"/api/ebooks/{first_id}", headers=CSRF)
    assert r.status_code == 200, r.text
    r = _upload(c, ed_a, PDF_BYTES, "a-again.pdf")
    assert r.status_code == 200, r.text
    assert len(_ebook_rows(ed_a)) == 2


def test_invalid_files_rejected_without_side_effects(auth_client):
    c = auth_client
    edition_id = _create_edition(c, "非法文件测试")
    files_before = _ebook_file_names()

    cases = [
        ("notes.txt", PDF_BYTES, "text/plain", "仅支持上传 PDF 或 EPUB"),
        ("fake.pdf", b"this is definitely not a pdf", "application/pdf", "PDF 文件校验失败"),
        ("empty.pdf", b"", "application/pdf", "为空"),
        ("pdf-as.epub", PDF_BYTES, "application/epub+zip", "EPUB 文件校验失败"),
        ("no-mimetype.epub", _epub_bytes(include_mimetype=False), "application/epub+zip", "缺少 mimetype"),
        (
            "wrong-mimetype.epub",
            _epub_bytes(b"application/zip"),
            "application/epub+zip",
            "mimetype 不是 application/epub+zip",
        ),
        ("corrupt.epub", b"PK\x03\x04garbage-not-a-zip", "application/epub+zip", "EPUB 文件校验失败"),
        ("book.exe", PDF_BYTES, "application/octet-stream", "仅支持上传 PDF 或 EPUB"),
    ]
    for filename, data, content_type, hint in cases:
        r = _upload(c, edition_id, data, filename, content_type)
        assert r.status_code == 422, f"{filename}: {r.status_code} {r.text}"
        body = r.json()
        assert body["code"] == "INVALID_EBOOK_FILE", f"{filename}: {body}"
        assert hint in body["message"], f"{filename}: {body['message']}"

    detail = _detail(c, edition_id)
    assert detail["ebook_status"] == "missing"
    assert detail["ebooks"] == []
    assert _ebook_rows(edition_id) == []
    assert _ebook_file_names() == files_before  # 临时文件已清理，无残留
    assert _audit_rows("ebook.upload") == []


def test_oversize_upload_rejected_and_boundary_allowed(auth_client, monkeypatch):
    c = auth_client
    edition_id = _create_edition(c, "大小限制测试")
    settings = get_settings()
    files_before = _ebook_file_names()

    monkeypatch.setattr(settings, "ebook_max_bytes", len(PDF_BYTES) - 1)
    r = _upload(c, edition_id, PDF_BYTES, "too-big.pdf")
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["code"] == "EBOOK_TOO_LARGE"
    assert "不能超过" in body["message"]
    assert body["details"]["max_bytes"] == len(PDF_BYTES) - 1
    assert _ebook_rows(edition_id) == []
    assert _ebook_file_names() == files_before
    assert _detail(c, edition_id)["ebook_status"] == "missing"
    assert _audit_rows("ebook.upload") == []

    # 恰好等于上限允许（≤ EBOOK_MAX_BYTES）
    monkeypatch.setattr(settings, "ebook_max_bytes", len(PDF_BYTES))
    r = _upload(c, edition_id, PDF_BYTES, "exact.pdf")
    assert r.status_code == 200, r.text
    assert r.json()["ebook"]["size_bytes"] == len(PDF_BYTES)
    assert _detail(c, edition_id)["ebook_status"] == "have"

    # 已有文件后超限上传被拒，不破坏现有记录/文件
    rows_before = [row.id for row in _ebook_rows(edition_id)]
    monkeypatch.setattr(settings, "ebook_max_bytes", 16)
    r = _upload(c, edition_id, PDF_BYTES_2, "too-big-2.pdf")
    assert r.status_code == 422
    assert r.json()["code"] == "EBOOK_TOO_LARGE"
    assert [row.id for row in _ebook_rows(edition_id)] == rows_before
    assert _detail(c, edition_id)["ebook_status"] == "have"


def test_filename_is_sanitized_and_never_used_as_storage_path(auth_client):
    c = auth_client

    # 路径穿越文件名：仅保留 basename，存储用随机名，不写出 ebooks 目录
    edition_id = _create_edition(c, "路径穿越测试")
    r = _upload(c, edition_id, PDF_BYTES, "../../outside/evil.pdf")
    assert r.status_code == 200, r.text
    ebook = r.json()["ebook"]
    assert ebook["filename"] == "evil.pdf"
    rows = _ebook_rows(edition_id)
    assert len(rows) == 1
    assert rows[0].stored_name != "evil.pdf"
    stored_path = get_settings().ebooks_path / rows[0].stored_name
    assert stored_path.is_file()
    assert stored_path.parent.resolve() == get_settings().ebooks_path.resolve()
    assert not (get_settings().data_path / "outside" / "evil.pdf").exists()
    assert not (get_settings().data_path / "evil.pdf").exists()
    r = c.get(ebook["file_url"])
    assert r.status_code == 200
    assert r.headers["content-disposition"] == 'inline; filename="evil.pdf"'

    # Windows 路径与中文/引号：安全字符化 + RFC 5987 编码，响应头无裸中文/换行
    ed_cn = _create_edition(c, "中文文件名测试")
    raw_name = 'C:\\fakepath\\医学 统计 "第2版".pdf'
    r = _upload(c, ed_cn, PDF_BYTES_2, raw_name)
    assert r.status_code == 200, r.text
    ebook_cn = r.json()["ebook"]
    assert ebook_cn["filename"] == "医学 统计 _第2版_.pdf"
    r = c.get(ebook_cn["file_url"])
    assert r.status_code == 200
    disposition = r.headers["content-disposition"]
    assert "inline" in disposition
    assert "filename*=utf-8''" in disposition
    assert "\r" not in disposition and "\n" not in disposition
    disposition.encode("latin-1")  # 响应头必须可编码；中文必须走 RFC 5987

    # 大写扩展名同样接受，但格式/MIME 归一为小写
    ed_upper = _create_edition(c, "大写扩展名测试")
    r = _upload(c, ed_upper, PDF_BYTES_3, "BOOK.PDF")
    assert r.status_code == 200, r.text
    assert r.json()["ebook"]["format"] == "pdf"
    assert r.json()["ebook"]["mime"] == "application/pdf"
    assert r.json()["ebook"]["filename"] == "BOOK.PDF"

    # 清洗函数本身：剥离路径、控制字符与引号（仅展示用）
    from app.services.ebooks import _clean_upload_filename

    assert _clean_upload_filename('../../x/a"b.pdf') == "a_b.pdf"
    assert _clean_upload_filename("a\r\nb.pdf") == "a__b.pdf"
    assert _clean_upload_filename("C:\\fakepath\\书.pdf") == "书.pdf"
    assert _clean_upload_filename("a%22b%0D%0Ac.pdf") == "a_b__c.pdf"


# ---------------------------------------------------------------------------
# 电子版状态
# ---------------------------------------------------------------------------
def test_ebook_status_transitions_and_audit(auth_client):
    c = auth_client
    edition_id = _create_edition(c, "电子版状态测试")
    assert _detail(c, edition_id)["ebook_status"] == "missing"

    # 无文件：missing → wanted 允许，并写 ebook.status 审计（entity=edition）
    r = _set_status(c, edition_id, "wanted")
    assert r.status_code == 200, r.text
    assert r.json()["edition"]["ebook_status"] == "wanted"
    audits = _audit_rows("ebook.status")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.actor_id == _user_id("lin")
    assert audit.entity_type == "edition"
    assert audit.entity_id == edition_id
    assert audit.before_json["ebook_status"] == "missing"
    assert audit.after_json["edition_id"] == edition_id
    assert audit.after_json["title"] == "电子版状态测试"
    assert audit.after_json["ebook_status"] == "wanted"
    assert audit.after_json["previous_ebook_status"] == "missing"

    # 同状态重复设置：幂等 200，不重复审计
    r = _set_status(c, edition_id, "wanted")
    assert r.status_code == 200, r.text
    assert _detail(c, edition_id)["ebook_status"] == "wanted"
    assert len(_audit_rows("ebook.status")) == 1

    # 无文件不能设为 have → 422
    r = _set_status(c, edition_id, "have")
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "EBOOK_FILE_REQUIRED"
    assert _detail(c, edition_id)["ebook_status"] == "wanted"
    assert len(_audit_rows("ebook.status")) == 1

    # 非法状态 → 422
    r = _set_status(c, edition_id, "unknown_status")
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "VALIDATION_ERROR"
    assert _detail(c, edition_id)["ebook_status"] == "wanted"

    # 缺少字段 → 422
    r = c.patch(f"/api/editions/{edition_id}/ebook-status", json={}, headers=CSRF)
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "VALIDATION_ERROR"

    # 无文件时其余状态可自由切换
    for status in ("other_edition", "not_needed", "missing"):
        r = _set_status(c, edition_id, status)
        assert r.status_code == 200, f"{status}: {r.text}"
        assert r.json()["edition"]["ebook_status"] == status
    assert len(_audit_rows("ebook.status")) == 4  # 1 + 3 次实际变更

    # 上传后状态强制为 have；有文件时其他状态 → 409
    r = _upload(c, edition_id, PDF_BYTES, "状态测试.pdf")
    assert r.status_code == 200, r.text
    assert _detail(c, edition_id)["ebook_status"] == "have"

    for status in ("missing", "wanted", "other_edition", "not_needed"):
        r = _set_status(c, edition_id, status)
        assert r.status_code == 409, f"{status}: {r.status_code} {r.text}"
        body = r.json()
        assert body["code"] == "EBOOK_HAS_FILES"
        assert body["details"]["edition_id"] == edition_id
        assert body["details"]["file_count"] == 1
        assert "已有电子书文件" in body["message"]
    assert _detail(c, edition_id)["ebook_status"] == "have"

    # 有文件时 PATCH have：幂等 200
    r = _set_status(c, edition_id, "have")
    assert r.status_code == 200, r.text
    assert len(_audit_rows("ebook.status")) == 4

    # 删除文件后回退 missing；之后 have 被拒，wanted 允许
    ebook_id = _detail(c, edition_id)["ebooks"][0]["id"]
    r = c.delete(f"/api/ebooks/{ebook_id}", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["edition"]["ebook_status"] == "missing"
    r = _set_status(c, edition_id, "have")
    assert r.status_code == 422
    assert r.json()["code"] == "EBOOK_FILE_REQUIRED"
    r = _set_status(c, edition_id, "wanted")
    assert r.status_code == 200, r.text
    assert r.json()["edition"]["ebook_status"] == "wanted"
    status_audits = _audit_rows("ebook.status")
    assert len(status_audits) == 5
    assert status_audits[-1].after_json["ebook_status"] == "wanted"
    assert status_audits[-1].after_json["previous_ebook_status"] == "missing"

    # 不存在的书目 → 404
    r = _set_status(c, 999999, "wanted")
    assert r.status_code == 404
    assert r.json()["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# 删除
# ---------------------------------------------------------------------------
def test_delete_ebooks_and_status_fallback(auth_client):
    c = auth_client
    edition_id = _create_edition(c, "删除测试书")

    r1 = _upload(c, edition_id, PDF_BYTES, "first.pdf")
    r2 = _upload(c, edition_id, PDF_BYTES_2, "second.pdf")
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    first_id = r1.json()["ebook"]["id"]
    second_id = r2.json()["ebook"]["id"]
    rows = _ebook_rows(edition_id)
    assert [row.id for row in rows] == [first_id, second_id]
    first_path = get_settings().ebooks_path / rows[0].stored_name
    second_path = get_settings().ebooks_path / rows[1].stored_name
    assert first_path.is_file() and second_path.is_file()
    files_before = _ebook_file_names()

    # 删除第一份：文件与记录移除，仍有文件 → 状态保持 have
    r = c.delete(f"/api/ebooks/{first_id}", headers=CSRF)
    assert r.status_code == 200, r.text
    edition = r.json()["edition"]
    assert edition["ebook_status"] == "have"
    assert [e["id"] for e in edition["ebooks"]] == [second_id]
    assert not first_path.exists()
    assert second_path.is_file()
    assert [row.id for row in _ebook_rows(edition_id)] == [second_id]
    assert _ebook_file_names() == files_before - {rows[0].stored_name}

    audits = _audit_rows("ebook.delete")
    assert len(audits) == 1
    audit = audits[0]
    assert audit.actor_id == _user_id("lin")
    assert audit.entity_type == "ebook"
    assert audit.entity_id == first_id
    assert audit.before_json["edition_id"] == edition_id
    assert audit.before_json["filename"] == "first.pdf"
    assert audit.before_json["ebook_status"] == "have"
    assert audit.after_json["edition_id"] == edition_id
    assert audit.after_json["title"] == "删除测试书"
    assert audit.after_json["filename"] == "first.pdf"
    assert audit.after_json["remaining_files"] == 1
    assert audit.after_json["ebook_status"] == "have"

    # 已删除的文件 404；剩余文件仍可读
    r = c.get(f"/api/ebooks/{first_id}/file")
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "NOT_FOUND"
    r = c.get(f"/api/ebooks/{second_id}/file")
    assert r.status_code == 200
    assert r.content == PDF_BYTES_2

    # 记录仍在但物理文件丢失：GET 返回 404（JSON），DELETE 仍可清理记录并回退状态
    second_path.unlink()
    r = c.get(f"/api/ebooks/{second_id}/file")
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "NOT_FOUND"
    r = c.delete(f"/api/ebooks/{second_id}", headers=CSRF)
    assert r.status_code == 200, r.text
    edition = r.json()["edition"]
    assert edition["ebook_status"] == "missing"
    assert edition["ebooks"] == []
    assert _ebook_rows(edition_id) == []
    audits = _audit_rows("ebook.delete")
    assert len(audits) == 2
    assert audits[1].after_json["remaining_files"] == 0
    assert audits[1].after_json["ebook_status"] == "missing"
    assert audits[1].before_json["ebook_status"] == "have"

    # 重复删除 → 404；删除后 have 被拒、wanted 允许
    r = c.delete(f"/api/ebooks/{second_id}", headers=CSRF)
    assert r.status_code == 404
    assert r.json()["code"] == "NOT_FOUND"
    r = _set_status(c, edition_id, "have")
    assert r.status_code == 422
    assert r.json()["code"] == "EBOOK_FILE_REQUIRED"
    r = _set_status(c, edition_id, "wanted")
    assert r.status_code == 200, r.text
    assert r.json()["edition"]["ebook_status"] == "wanted"


# ---------------------------------------------------------------------------
# 补全清单
# ---------------------------------------------------------------------------
def test_completion_counts_and_priority_order(auth_client):
    c = auth_client
    e1 = _create_edition(c, "重点·待补充", authors=[{"name": "李康", "role": "主编"}])
    e2 = _create_edition(c, "普通·待补充")
    e3 = _create_edition(c, "重点·暂无")
    e4 = _create_edition(c, "普通·暂无")
    e5 = _create_edition(c, "已有电子书")
    e6 = _create_edition(c, "其他版本")
    e7 = _create_edition(c, "无需补充")
    e_deleted = _create_edition(c, "已删除书目")

    # 重点标记（e1、e3）
    for eid in (e1, e3):
        r = c.post(f"/api/editions/{eid}/key", json={"key_flag": True}, headers=CSRF)
        assert r.status_code == 200, r.text
    # 状态
    assert _set_status(c, e1, "wanted").status_code == 200
    assert _set_status(c, e2, "wanted").status_code == 200
    assert _set_status(c, e6, "other_edition").status_code == 200
    assert _set_status(c, e7, "not_needed").status_code == 200
    r = _upload(c, e5, PDF_BYTES, "已有电子书.pdf")
    assert r.status_code == 200, r.text
    have_ebook = r.json()["ebook"]

    # 软删除的书目不计入计数与列表
    with SessionLocal() as session:
        deleted = session.get(Edition, e_deleted)
        deleted.deleted_at = utcnow()
        session.commit()

    r = c.get("/api/ebooks/completion")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["counts"] == {
        "have": 1,
        "missing": 2,
        "wanted": 2,
        "other_edition": 1,
        "not_needed": 1,
    }
    assert data["total"] == 7
    assert data["total_all"] == 7
    assert len(data["items"]) == 7

    # 排序：重点优先；重点内 wanted → missing；非重点 wanted → missing → other_edition → have → not_needed
    titles = [item["title"] for item in data["items"]]
    assert titles == [
        "重点·待补充",
        "重点·暂无",
        "普通·待补充",
        "普通·暂无",
        "其他版本",
        "已有电子书",
        "无需补充",
    ]

    by_title = {item["title"]: item for item in data["items"]}
    wanted_item = by_title["重点·待补充"]
    assert wanted_item["edition_id"] == e1
    assert wanted_item["ebook_status"] == "wanted"
    assert wanted_item["key_flag"] is True
    assert wanted_item["authors"] == [{"name": "李康", "role": "主编"}]
    assert wanted_item["cover_url"] is None
    assert wanted_item["location"] == "A01"
    assert wanted_item["location_label"].startswith("A 架第 1 层，左起第 ")
    assert wanted_item["files"] == []
    assert wanted_item["updated_at"]

    have_item = by_title["已有电子书"]
    assert have_item["edition_id"] == e5
    assert have_item["files"] == [have_ebook]
    assert have_item["files"][0]["file_url"] == f"/api/ebooks/{have_ebook['id']}/file"
    assert have_item["files"][0]["uploaded_by_name"] == "小林"

    # status 筛选：counts 仍为全量，total 为筛选后条数
    wanted = c.get("/api/ebooks/completion", params={"status": "wanted"}).json()
    assert wanted["counts"] == data["counts"]
    assert wanted["total"] == 2
    assert wanted["total_all"] == 7
    assert [item["title"] for item in wanted["items"]] == ["重点·待补充", "普通·待补充"]

    missing = c.get("/api/ebooks/completion", params={"status": "missing"}).json()
    assert [item["title"] for item in missing["items"]] == ["重点·暂无", "普通·暂无"]

    # 逗号多选
    multi = c.get("/api/ebooks/completion", params={"status": "other_edition,not_needed"}).json()
    assert [item["title"] for item in multi["items"]] == ["其他版本", "无需补充"]
    assert multi["total"] == 2

    # all / 留空 = 全部
    for params in ({"status": "all"}, {"status": ""}, {}):
        all_resp = c.get("/api/ebooks/completion", params=params).json()
        assert all_resp["total"] == 7
        assert len(all_resp["items"]) == 7

    # 非法筛选值 → 422
    r = c.get("/api/ebooks/completion", params={"status": "bogus"})
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "VALIDATION_ERROR"


def test_completion_reflects_upload_and_delete(auth_client):
    c = auth_client
    ed_missing = _create_edition(c, "待补电子书")
    ed_have = _create_edition(c, "已有电子书")
    r = _upload(c, ed_have, PDF_BYTES, "have.pdf")
    assert r.status_code == 200, r.text

    data = c.get("/api/ebooks/completion").json()
    assert data["counts"]["have"] == 1
    assert data["counts"]["missing"] == 1
    assert data["total"] == 2

    # 上传后：missing → have，清单 items/files 同步更新
    r = _upload(c, ed_missing, PDF_BYTES_2, "补上.pdf")
    assert r.status_code == 200, r.text
    new_id = r.json()["ebook"]["id"]
    data = c.get("/api/ebooks/completion").json()
    assert data["counts"]["have"] == 2
    assert data["counts"]["missing"] == 0
    item = next(x for x in data["items"] if x["edition_id"] == ed_missing)
    assert item["ebook_status"] == "have"
    assert [f["id"] for f in item["files"]] == [new_id]
    assert item["files"][0]["filename"] == "补上.pdf"

    # 删除后：have → missing，files 清空
    r = c.delete(f"/api/ebooks/{new_id}", headers=CSRF)
    assert r.status_code == 200, r.text
    data = c.get("/api/ebooks/completion").json()
    assert data["counts"]["have"] == 1
    assert data["counts"]["missing"] == 1
    item = next(x for x in data["items"] if x["edition_id"] == ed_missing)
    assert item["ebook_status"] == "missing"
    assert item["files"] == []


def test_ebook_actions_appear_in_edition_and_global_history(auth_client):
    """真实电子书操作写入的审计可被操作记录（书目历史 / 全局历史）检索到。"""
    c = auth_client
    edition_id = _create_edition(c, "电子书历史联动")
    r = _upload(c, edition_id, PDF_BYTES, "联动.pdf")
    assert r.status_code == 200, r.text
    ebook_id = r.json()["ebook"]["id"]

    r = c.get(f"/api/editions/{edition_id}/history")
    assert r.status_code == 200, r.text
    upload_item = next(it for it in r.json()["items"] if it["action"] == "ebook.upload")
    assert upload_item["action_label"] == "上传电子书"
    assert upload_item["actor_name"] == "小林"
    assert "联动.pdf" in upload_item["summary"]
    assert upload_item["details"]["after"]["edition_id"] == edition_id

    # 有文件时改状态被拒（不写审计）；删除文件 → 自动回退 missing；再设为 wanted → ebook.status 审计
    assert _set_status(c, edition_id, "wanted").status_code == 409
    r = c.delete(f"/api/ebooks/{ebook_id}", headers=CSRF)
    assert r.status_code == 200, r.text
    assert _set_status(c, edition_id, "wanted").status_code == 200

    r = c.get(f"/api/editions/{edition_id}/history")
    assert r.status_code == 200, r.text
    by_action = {it["action"]: it for it in r.json()["items"]}
    assert by_action["ebook.delete"]["action_label"] == "删除电子书"
    assert "联动.pdf" in by_action["ebook.delete"]["summary"]
    assert by_action["ebook.delete"]["details"]["after"]["edition_id"] == edition_id
    assert by_action["ebook.delete"]["details"]["after"]["ebook_status"] == "missing"
    assert by_action["ebook.status"]["action_label"] == "设置电子版状态"
    assert by_action["ebook.status"]["details"]["after"]["ebook_status"] == "wanted"
    assert "待补充" in by_action["ebook.status"]["summary"]

    # 全局操作记录（action=ebook 类别）同样包含上传/删除/状态
    r = c.get("/api/history", params={"action": "ebook"})
    assert r.status_code == 200, r.text
    global_items = r.json()["items"]
    assert {"ebook.upload", "ebook.delete", "ebook.status"} <= {it["action"] for it in global_items}
    up = next(it for it in global_items if it["action"] == "ebook.upload")
    assert up["edition_id"] == edition_id
    assert up["actor_name"] == "小林"


def test_missing_resources_and_bad_requests(auth_client):
    c = auth_client

    # 不存在的书目/电子书 → 404 NOT_FOUND
    r = c.post(
        "/api/editions/999999/ebooks",
        files={"file": ("x.pdf", PDF_BYTES, "application/pdf")},
        headers=CSRF,
    )
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "NOT_FOUND"

    r = c.get("/api/ebooks/999999/file")
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "NOT_FOUND"

    r = c.delete("/api/ebooks/999999", headers=CSRF)
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "NOT_FOUND"

    r = c.patch("/api/editions/999999/ebook-status", json={"ebook_status": "wanted"}, headers=CSRF)
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "NOT_FOUND"

    # 已软删除书目不可再上传
    edition_id = _create_edition(c, "已删除上传测试")
    with SessionLocal() as session:
        deleted = session.get(Edition, edition_id)
        deleted.deleted_at = utcnow()
        session.commit()
    r = c.post(
        f"/api/editions/{edition_id}/ebooks",
        files={"file": ("deleted.pdf", PDF_BYTES, "application/pdf")},
        headers=CSRF,
    )
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "NOT_FOUND"

    # multipart 缺少 file 字段 → 422 VALIDATION_ERROR
    other_id = _create_edition(c, "缺少文件字段测试")
    r = c.post(f"/api/editions/{other_id}/ebooks", data={"note": "no file"}, headers=CSRF)
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "VALIDATION_ERROR"
    assert _detail(c, other_id)["ebook_status"] == "missing"


# ---------------------------------------------------------------------------
# 鉴权 / 权限一致
# ---------------------------------------------------------------------------
def test_unauthenticated_requests_return_401_and_csrf_enforced(auth_client):
    c = auth_client
    edition_id = _create_edition(c, "鉴权测试")
    r = _upload(c, edition_id, PDF_BYTES, "auth.pdf")
    assert r.status_code == 200, r.text
    ebook_id = r.json()["ebook"]["id"]

    # 写接口缺少 CSRF 头 → 403（即使已登录）
    r = c.post(
        f"/api/editions/{edition_id}/ebooks",
        files={"file": ("no-csrf.pdf", PDF_BYTES_2, "application/pdf")},
    )
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "CSRF_FAILED"
    r = c.patch(
        f"/api/editions/{edition_id}/ebook-status",
        json={"ebook_status": "wanted"},
    )
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "CSRF_FAILED"
    r = c.delete(f"/api/ebooks/{ebook_id}")
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "CSRF_FAILED"
    assert len(_ebook_rows(edition_id)) == 1

    # 退出后：读取文件、上传、改状态、删除、补全清单全部 401
    r = c.post("/api/auth/logout", headers=CSRF)
    assert r.status_code == 200, r.text

    r = c.get(f"/api/ebooks/{ebook_id}/file")
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "UNAUTHENTICATED"
    assert r.headers["content-type"].startswith("application/json")

    r = c.get("/api/ebooks/completion")
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "UNAUTHENTICATED"

    r = c.post(
        f"/api/editions/{edition_id}/ebooks",
        files={"file": ("unauth.pdf", PDF_BYTES_3, "application/pdf")},
        headers=CSRF,
    )
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "UNAUTHENTICATED"

    r = c.patch(
        f"/api/editions/{edition_id}/ebook-status",
        json={"ebook_status": "wanted"},
        headers=CSRF,
    )
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "UNAUTHENTICATED"

    r = c.delete(f"/api/ebooks/{ebook_id}", headers=CSRF)
    assert r.status_code == 401, r.text
    assert r.json()["code"] == "UNAUTHENTICATED"

    # 未登录尝试未改变任何数据
    assert _detail_status_after_logout(edition_id) == "have"
    assert len(_ebook_rows(edition_id)) == 1


def _detail_status_after_logout(edition_id: int) -> str | None:
    edition = _edition_row(edition_id)
    return edition.ebook_status if edition is not None else None


def test_any_member_can_read_and_upload(auth_client):
    """成员共享书库：任一登录成员均可读取 / 上传 / 删除，权限口径一致。"""
    c = auth_client
    edition_id = _create_edition(c, "共享电子书")
    r = _upload(c, edition_id, PDF_BYTES, "shared.pdf")
    assert r.status_code == 200, r.text
    ebook_id = r.json()["ebook"]["id"]

    # 切换为另一成员 zhou / 小周
    r = c.post("/api/auth/login", json={"username": "zhou", "password": "test-password-2026"}, headers=CSRF)
    assert r.status_code == 200, r.text

    # 可读取他人上传的文件
    r = c.get(f"/api/ebooks/{ebook_id}/file")
    assert r.status_code == 200, r.text
    assert r.content == PDF_BYTES

    # 可上传新文件，uploaded_by_name 为当前成员
    r = _upload(c, edition_id, PDF_BYTES_2, "second.pdf")
    assert r.status_code == 200, r.text
    assert r.json()["ebook"]["uploaded_by_name"] == "小周"

    # 可改状态、删除他人上传的文件
    r = _set_status(c, edition_id, "have")
    assert r.status_code == 200, r.text
    r = c.delete(f"/api/ebooks/{ebook_id}", headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["edition"]["ebook_status"] == "have"

    # 详情里按 id 升序，上传人姓名正确
    detail = _detail(c, edition_id)
    assert [e["uploaded_by_name"] for e in detail["ebooks"]] == ["小周"]
    assert detail["ebooks"][0]["filename"] == "second.pdf"
