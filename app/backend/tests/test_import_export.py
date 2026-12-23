"""Excel / CSV 导入导出验收测试（契约 §4）。

覆盖：
- 导出：鉴权、xlsx/csv（UTF-8 BOM）、完整中文字段、筛选、文件名带日期；
- 模板：表头、填写说明 sheet、示例行仅在说明中；
- 预览：xlsx/csv（UTF-8 / UTF-8 BOM / GB18030）、列别名、默认层位、错误行、不落库、行数/大小限制；
- 提交：新 ISBN 建书目+入队、重复 ISBN 追加复本不覆盖、同 ISBN 多行保留、无 ISBN 手动入库、
  架位回退/错误、层内顺序插入/夹取/追加并重排、分册标签、分类/标签、复本边界、预算暂停、
  错误行返回（含原始字段）、审计 import.commit + edition.import、导出一致性。
"""
from __future__ import annotations

import csv
import io
import re
import uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from openpyxl import Workbook, load_workbook
from sqlalchemy import func, select

from app.db import SessionLocal, utcnow
from app.models import AiUsage, AuditLog, Copy, Edition, Job, P0Sample, ShelfLevel, User
from app.services.rules import get_authors
from tests.conftest import CSRF

# 测试用有效 ISBN（校验位已计算）
ISBN_A = "9787117363310"
ISBN_B = "9787117363327"
ISBN_C = "9787117363334"
ISBN_D = "9787117363402"
ISBN_E = "9787117363501"
ISBN_F = "9787117363600"
INVALID_ISBN = "9787117363311"

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CSV_MIME = "text/csv"

EXPORT_HEADERS = [
    "书名",
    "副标题",
    "作者",
    "ISBN",
    "版次",
    "出版社",
    "出版日期",
    "装帧",
    "页数",
    "定价",
    "分类",
    "标签",
    "架位",
    "层内顺序",
    "收藏状态",
    "重点",
    "电子版状态",
    "复本总数",
    "在架册数",
    "已卖出册数",
    "分册标签",
    "最近更新时间",
]

TEMPLATE_COLUMNS = [
    "ISBN",
    "书名",
    "作者",
    "出版社",
    "出版日期",
    "版次",
    "架位",
    "层内顺序",
    "分册标签",
    "复本数量",
    "备注",
    "分类",
    "标签",
]


# ---------------------------------------------------------------------------
# 构造与请求辅助
# ---------------------------------------------------------------------------
def _row(**kwargs) -> list[str]:
    """按模板 13 列顺序构造数据行。"""
    keys = [
        "isbn",
        "title",
        "authors",
        "publisher",
        "publish_date",
        "edition_statement",
        "shelf",
        "shelf_order",
        "volume_label",
        "copies",
        "note",
        "category",
        "tags",
    ]
    return [str(kwargs.get(key, "")) for key in keys]


def _xlsx_bytes(rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "导入模板"
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _csv_bytes(rows: list[list], encoding: str = "utf-8-sig") -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode(encoding)


def _upload(client, path: str, data: bytes, filename: str, default_shelf_code: str | None = None, *, csrf: bool = True):
    form = {}
    if default_shelf_code is not None:
        form["default_shelf_code"] = default_shelf_code
    mime = XLSX_MIME if filename.lower().endswith(".xlsx") else CSV_MIME
    headers = CSRF if csrf else None
    return client.post(path, files={"file": (filename, data, mime)}, data=form or None, headers=headers)


def _preview(client, data: bytes, filename: str = "图书导入.xlsx", default_shelf_code: str | None = None):
    return _upload(client, "/api/import/preview", data, filename, default_shelf_code)


def _commit(client, data: bytes, filename: str = "图书导入.xlsx", default_shelf_code: str | None = None):
    return _upload(client, "/api/import/commit", data, filename, default_shelf_code)


def _manual_book(client, **overrides) -> dict:
    payload = {
        "title": "手动书",
        "authors": [{"name": "张三", "role": "主编"}],
        "publisher": "内部出版社",
        "publish_date": "1998-05",
        "edition_statement": "第1版",
        "shelf_level_code": "A03",
        "client_uuid": str(uuid.uuid4()),
    }
    payload.update(overrides)
    r = client.post("/api/editions/manual", json=payload, headers=CSRF)
    assert r.status_code == 200, r.text
    return r.json()


def _scan_book(client, isbn: str, target: str = "A01") -> dict:
    r = client.post(
        "/api/scan/sessions",
        json={"mode": "continuous", "target_level_code": target, "device_id": "pytest"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    session_id = r.json()["session"]["id"]
    r = client.post(
        "/api/scan/entries",
        json={"session_id": session_id, "client_uuid": str(uuid.uuid4()), "raw_barcode": isbn},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["action"] == "created", data
    return data


def _export_csv_rows(client, **params) -> list[dict]:
    query = {"format": "csv", **params}
    r = client.get("/api/export", params=query)
    assert r.status_code == 200, r.text
    assert r.content.startswith(b"\xef\xbb\xbf"), "CSV 导出必须以 UTF-8 BOM 开头"
    text = r.content.decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def _export_xlsx(client, **params):
    query = {"format": "xlsx", **params}
    r = client.get("/api/export", params=query)
    assert r.status_code == 200, r.text
    wb = load_workbook(io.BytesIO(r.content), data_only=True)
    assert wb.sheetnames == ["藏书清单"]
    ws = wb["藏书清单"]
    headers = [ws.cell(row=1, column=idx).value for idx in range(1, ws.max_column + 1)]
    rows: list[dict] = []
    for row_idx in range(2, ws.max_row + 1):
        rows.append({headers[idx]: ws.cell(row=row_idx, column=idx + 1).value for idx in range(len(headers))})
    return headers, rows, r


def _count(model, *conditions) -> int:
    with SessionLocal() as s:
        return int(s.scalar(select(func.count()).select_from(model).where(*conditions)) or 0)


def _level_copies(level_code: str) -> list[tuple[str | None, int | None, str | None, int]]:
    """返回某层在架复本（按层内顺序）：(书名, 层内顺序, 分册标签, copy_id)。"""
    with SessionLocal() as s:
        rows = s.execute(
            select(Edition.title, Copy.shelf_order, Copy.volume_label, Copy.id)
            .join(Edition, Copy.edition_id == Edition.id)
            .where(Copy.shelf_level_code == level_code, Copy.status == "on_shelf")
            .order_by(Copy.shelf_order, Copy.id)
        ).all()
        return [(r[0], r[1], r[2], r[3]) for r in rows]


def _audits(action: str, entity_type: str | None = None) -> list[AuditLog]:
    with SessionLocal() as s:
        stmt = select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)
        if entity_type:
            stmt = stmt.where(AuditLog.entity_type == entity_type)
        return list(s.scalars(stmt).all())


def _find_edition(**filters) -> Edition | None:
    with SessionLocal() as s:
        stmt = select(Edition)
        if "isbn13" in filters:
            stmt = stmt.where(Edition.isbn13 == filters["isbn13"])
        if "title" in filters:
            stmt = stmt.where(Edition.title == filters["title"])
        return s.scalar(stmt.order_by(Edition.id.desc()))


# ---------------------------------------------------------------------------
# 鉴权 / CSRF
# ---------------------------------------------------------------------------
def test_export_and_import_require_auth(client):
    assert client.get("/api/export").status_code == 401
    assert client.get("/api/export", params={"format": "csv"}).status_code == 401
    assert client.get("/api/import/template").status_code == 401

    xlsx = _xlsx_bytes([TEMPLATE_COLUMNS])
    # 无 CSRF 头 → 403；带 CSRF 但未登录 → 401（鉴权先于解析入库）
    r = _upload(client, "/api/import/preview", xlsx, "图书导入.xlsx", csrf=False)
    assert r.status_code == 403
    assert r.json()["code"] == "CSRF_FAILED"
    r = _preview(client, xlsx)
    assert r.status_code == 401
    r = _commit(client, xlsx)
    assert r.status_code == 401

    r = client.post("/api/auth/login", json={"username": "lin", "password": "test-password-2026"}, headers=CSRF)
    assert r.status_code == 200
    assert client.get("/api/import/template").status_code == 200


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
def test_export_xlsx_and_csv_full_fields(auth_client):
    c = auth_client
    manual = _manual_book(
        c,
        title="医院评审手册",
        subtitle="评审实战",
        authors=[{"name": "张三", "role": "主编"}, {"name": "李四", "role": "著"}],
        publisher="协和出版社",
        publish_date="2024-06",
        edition_statement="第1版",
        binding="平装",
        pages="320",
        price="88.00",
        category_l1="医院管理",
        category_l2="医院运营",
        tags=["医院评审", "绩效管理"],
        shelf_level_code="A03",
    )
    edition_id = manual["edition"]["id"]
    copy1_id = manual["copy"]["id"]
    r = c.post(
        f"/api/editions/{edition_id}/copies",
        json={"shelf_level_code": "A03", "volume_label": "下册", "client_uuid": str(uuid.uuid4())},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    copy2_id = r.json()["copy"]["id"]
    r = c.post(f"/api/editions/{edition_id}/key", json={"key_flag": True}, headers=CSRF)
    assert r.status_code == 200, r.text

    # 制造一册已卖出 + 两册分册标签 + 电子版已有
    with SessionLocal() as s:
        copy1 = s.get(Copy, copy1_id)
        copy2 = s.get(Copy, copy2_id)
        edition = s.get(Edition, edition_id)
        assert copy1 is not None and copy2 is not None and edition is not None
        copy1.volume_label = "上册"
        copy1.status = "sold"
        copy1.sold_at = utcnow()
        copy1.sold_note = "已售"
        copy1.last_location_code = "A03"
        copy1.shelf_level_code = None
        copy1.shelf_order = None
        s.flush()
        copy2.shelf_order = 1
        edition.ebook_status = "have"
        s.commit()

    date_str = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")

    # ---- xlsx ----
    headers, rows, r = _export_xlsx(c)
    assert headers == EXPORT_HEADERS
    assert len(rows) == 1
    row = rows[0]
    assert "attachment" in r.headers["content-disposition"]
    assert "filename*=UTF-8''" in r.headers["content-disposition"]
    assert date_str in r.headers["content-disposition"]
    assert f".xlsx" in r.headers["content-disposition"]
    assert r.headers["content-type"].startswith(XLSX_MIME)

    assert row["书名"] == "医院评审手册"
    assert row["副标题"] == "评审实战"
    assert row["作者"] == "张三 主编；李四 著"
    assert row["ISBN"] in (None, "")
    assert row["版次"] == "第1版"
    assert row["出版社"] == "协和出版社"
    assert row["出版日期"] == "2024-06"
    assert row["装帧"] == "平装"
    assert row["页数"] == "320"
    assert row["定价"] == "88.00"
    assert row["分类"] == "医院管理/医院运营"
    assert row["标签"] == "医院评审、绩效管理"
    assert row["架位"] == "A03"
    assert row["层内顺序"] == 1
    assert row["收藏状态"] == "在书架"
    assert row["重点"] == "是"
    assert row["电子版状态"] == "已有电子版"
    assert row["复本总数"] == 2
    assert row["在架册数"] == 1
    assert row["已卖出册数"] == 1
    assert row["分册标签"] == "上册；下册"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", row["最近更新时间"])

    # ---- csv ----
    r = c.get("/api/export", params={"format": "csv"})
    assert r.status_code == 200
    assert r.content.startswith(b"\xef\xbb\xbf")
    assert r.headers["content-type"].startswith("text/csv")
    assert date_str in r.headers["content-disposition"] and ".csv" in r.headers["content-disposition"]
    parsed = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert parsed[0] == EXPORT_HEADERS
    assert len(parsed) == 2
    csv_row = dict(zip(parsed[0], parsed[1]))
    assert csv_row["书名"] == "医院评审手册"
    assert csv_row["作者"] == "张三 主编；李四 著"
    assert csv_row["分类"] == "医院管理/医院运营"
    assert csv_row["标签"] == "医院评审、绩效管理"
    assert csv_row["架位"] == "A03"
    assert csv_row["层内顺序"] == "1"
    assert csv_row["收藏状态"] == "在书架"
    assert csv_row["重点"] == "是"
    assert csv_row["电子版状态"] == "已有电子版"
    assert csv_row["复本总数"] == "2"
    assert csv_row["在架册数"] == "1"
    assert csv_row["已卖出册数"] == "1"
    assert csv_row["分册标签"] == "上册；下册"
    assert csv_row["最近更新时间"] == row["最近更新时间"]


def test_export_filters(auth_client):
    c = auth_client
    # A：医院管理 / 重点 / 电子书已有
    a = _manual_book(
        c,
        title="医院评审手册",
        category_l1="医院管理",
        category_l2="医院运营",
        shelf_level_code="A03",
    )
    a_id = a["edition"]["id"]
    assert c.post(f"/api/editions/{a_id}/key", json={"key_flag": True}, headers=CSRF).status_code == 200
    with SessionLocal() as s:
        ed = s.get(Edition, a_id)
        ed.ebook_status = "have"
        s.commit()

    # B：医疗政策与经济 / 医保支付 / 非重点 / 电子书缺失
    _manual_book(
        c,
        title="医保支付改革",
        authors=[{"name": "王五", "role": "著"}],
        category_l1="医疗政策与经济",
        category_l2="医保支付",
        shelf_level_code="B02",
        tags=["医保支付"],
    )

    # C：扫码 ISBN（新建 querying），再补充书名/分类；沿 C 架
    scanned = _scan_book(c, ISBN_B, target="C01")
    c_id = scanned["edition"]["id"]
    r = c.patch(
        f"/api/editions/{c_id}",
        json={
            "title": "DRG 支付实践",
            "publisher": "协和出版社",
            "publish_date": "2023-01",
            "edition_statement": "第1版",
            "category_l1": "医疗政策与经济",
            "category_l2": "医保支付",
        },
        headers=CSRF,
    )
    assert r.status_code == 200, r.text

    def titles(**params) -> set[str]:
        return {row["书名"] for row in _export_csv_rows(c, **params)}

    assert titles() == {"医院评审手册", "医保支付改革", "DRG 支付实践"}
    # q 与 /api/editions 同口径：命中书名/作者/出版社/分类/标签等（C 的分类“医保支付”也会命中“医保”）
    assert titles(q="医院评审") == {"医院评审手册"}
    assert titles(q="医保") == {"医保支付改革", "DRG 支付实践"}
    assert titles(q="支付") == {"医保支付改革", "DRG 支付实践"}
    assert titles(q="支付", shelf="C") == {"DRG 支付实践"}
    assert titles(key_flag="true") == {"医院评审手册"}
    assert titles(filter="ebook") == {"医院评审手册"}
    assert titles(filter="key") == {"医院评审手册"}
    assert titles(has_ebook="true") == {"医院评审手册"}
    assert titles(has_ebook="false") == {"医保支付改革", "DRG 支付实践"}
    assert titles(shelf="B") == {"医保支付改革"}
    assert titles(category_l1="医疗政策与经济") == {"医保支付改革", "DRG 支付实践"}
    assert titles(status="on_shelf") == {"医院评审手册", "医保支付改革", "DRG 支付实践"}
    assert titles(category_l1="不存在的分类") == set()
    assert titles(q="绝对搜不到") == set()

    # 不支持的格式 → 422
    r = c.get("/api/export", params={"format": "pdf"})
    assert r.status_code == 422
    assert r.json()["code"] == "VALIDATION_ERROR"


def test_export_sold_uncollected_status_and_filter(auth_client):
    """已卖出 / 未收藏书目的收藏状态与筛选（导出复用 list_editions 扩展筛选）。"""
    c = auth_client
    sold = _manual_book(c, title="已售书", category_l1="医院管理", shelf_level_code="A03")
    sold_id = sold["edition"]["id"]
    copy_id = sold["copy"]["id"]
    with SessionLocal() as s:
        copy = s.get(Copy, copy_id)
        copy.status = "sold"
        copy.sold_at = utcnow()
        copy.sold_note = "售出"
        copy.last_location_code = "A03"
        copy.shelf_level_code = None
        copy.shelf_order = None
        s.commit()
    assert sold_id

    uncollected = _manual_book(c, title="未收藏书", category_l1="医院管理", shelf_level_code=None)
    assert uncollected["copy"] is None
    assert uncollected["edition"]["status_summary"] == "uncollected"

    rows = {row["书名"]: row for row in _export_csv_rows(c)}
    assert set(rows) == {"已售书", "未收藏书"}
    sold_row = rows["已售书"]
    assert sold_row["收藏状态"] == "已卖出"
    assert sold_row["架位"] == "" and sold_row["层内顺序"] == ""
    assert sold_row["复本总数"] == "1"
    assert sold_row["在架册数"] == "0"
    assert sold_row["已卖出册数"] == "1"
    assert sold_row["电子版状态"] == "暂无电子版"
    uncollected_row = rows["未收藏书"]
    assert uncollected_row["收藏状态"] == "未收藏"
    assert uncollected_row["架位"] == "" and uncollected_row["层内顺序"] == ""
    assert uncollected_row["复本总数"] == "0"
    assert uncollected_row["在架册数"] == "0"
    assert uncollected_row["已卖出册数"] == "0"

    assert {row["书名"] for row in _export_csv_rows(c, filter="sold")} == {"已售书"}
    assert {row["书名"] for row in _export_csv_rows(c, filter="uncollected")} == {"未收藏书"}
    assert _export_csv_rows(c, filter="on_shelf") == []
    assert {row["书名"] for row in _export_csv_rows(c, status="sold")} == {"已售书"}
    assert {row["书名"] for row in _export_csv_rows(c, status="uncollected")} == {"未收藏书"}
    assert _export_csv_rows(c, shelf="A03") == []


def test_export_paginates_all_editions(auth_client):
    """超过 list_editions 单页 100 条时，导出应分页取全量且不重复/不遗漏。"""
    c = auth_client
    now = utcnow()
    with SessionLocal() as s:
        for i in range(105):
            ed = Edition(title=f"分页书{i:03d}", language="zh-CN", info_status="pending_info")
            s.add(ed)
            s.flush()
            s.add(
                Copy(
                    edition_id=ed.id,
                    status="on_shelf",
                    shelf_level_code="A01",
                    shelf_order=i + 1,
                    acquired_at=now,
                )
            )
        s.commit()

    rows = _export_csv_rows(c)
    assert len(rows) == 105
    titles = [row["书名"] for row in rows]
    assert len(set(titles)) == 105
    assert set(titles) == {f"分页书{i:03d}" for i in range(105)}
    assert {row["架位"] for row in rows} == {"A01"}
    assert {row["收藏状态"] for row in rows} == {"在书架"}
    assert {row["层内顺序"] for row in rows} == {str(i) for i in range(1, 106)}
    assert len(_export_csv_rows(c, shelf="A01")) == 105


# ---------------------------------------------------------------------------
# 模板
# ---------------------------------------------------------------------------
def test_import_template_structure(auth_client):
    c = auth_client
    r = c.get("/api/import/template")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith(XLSX_MIME)
    assert "attachment" in r.headers["content-disposition"]
    assert "yijiashu-import-template.xlsx" in r.headers["content-disposition"]
    assert "filename*=UTF-8''" in r.headers["content-disposition"]

    wb = load_workbook(io.BytesIO(r.content), data_only=True)
    assert wb.sheetnames == ["导入模板", "填写说明"]

    data_ws = wb["导入模板"]
    assert [data_ws.cell(row=1, column=idx).value for idx in range(1, 14)] == TEMPLATE_COLUMNS
    assert data_ws.max_row == 1, "数据 sheet 只应有表头，示例行不能作为数据行"
    assert data_ws.freeze_panes == "A2"

    guide = wb["填写说明"]
    rows = [list(row) for row in guide.iter_rows(values_only=True)]
    guide_text = "\n".join(str(cell) for row in rows for cell in row if cell is not None)
    assert "填写说明" in guide_text
    assert "9787117363310" in guide_text, "示例 ISBN 应出现在填写说明中"
    assert "示例行" in guide_text

    # 在说明 sheet 中找到示例表头行及其下一行（示例行）
    example_row = None
    for idx, row in enumerate(rows):
        values = [str(v) for v in row if v is not None]
        if "ISBN" in values and "复本数量" in values and "分类" in values and "标签" in values:
            example_row = rows[idx + 1]
            break
    assert example_row is not None, "填写说明缺少示例行表头"
    assert example_row[0] == "9787117363310"
    assert example_row[1] == "医院评审实务（示例）"

    # 直接上传模板：说明 sheet 与示例行不参与导入，数据行数为 0
    r = _preview(c, r.content, filename="一架书-导入模板.xlsx")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total_rows"] == 0
    assert data["valid_rows"] == 0
    assert data["error_count"] == 0
    assert data["rows"] == []
    assert data["columns"] == TEMPLATE_COLUMNS


# ---------------------------------------------------------------------------
# 预览
# ---------------------------------------------------------------------------
def test_preview_xlsx_valid_and_error_rows(auth_client):
    c = auth_client
    scanned = _scan_book(c, ISBN_A, target="A01")
    existing_id = scanned["edition"]["id"]
    audits_before = _count(AuditLog)

    rows = [
        TEMPLATE_COLUMNS,
        _row(
            isbn=ISBN_B,
            title="新书甲",
            authors="张三 主编；李四 著",
            publisher="协和出版社",
            publish_date="2024-06",
            edition_statement="第1版",
            volume_label="上册",
            copies="2",
            note="首行备注",
            category="医院管理/医院运营",
            tags="医院评审、绩效管理",
        ),
        _row(isbn=ISBN_A, title="已有书", shelf="A02", copies="1"),
        _row(isbn=INVALID_ISBN, title="坏 ISBN 书", shelf="A01"),
        _row(
            title="无 ISBN 的手册",
            authors="王五",
            publisher="内部出版社",
            publish_date="1999-01",
            edition_statement="第1版",
            shelf="B02",
            category="医院管理",
            tags="内部资料、老书",
        ),
        _row(title="只有书名的书", shelf="B02"),
        _row(title="未知分类书", shelf="A01", category="不存在的分类"),
        _row(title="坏架位书", shelf="Z99"),
        _row(isbn=ISBN_C, title="坏复本", shelf="A01", copies="51"),
        _row(isbn=ISBN_C, title="坏顺序", shelf="A01", shelf_order="abc"),
        _row(shelf="A01"),
    ]
    r = _preview(c, _xlsx_bytes(rows), filename="带错误预览.xlsx", default_shelf_code="A01")
    assert r.status_code == 200, r.text
    data = r.json()

    assert data["filename"] == "带错误预览.xlsx"
    assert data["format"] == "xlsx"
    assert data["default_shelf_code"] == "A01"
    assert data["columns"] == TEMPLATE_COLUMNS
    assert data["total_rows"] == 10
    assert data["valid_rows"] == 4
    assert data["error_count"] == 6
    assert len(data["rows"]) == 10
    assert len(data["errors"]) == 6

    by_row = {row["row_number"]: row for row in data["rows"]}
    assert sorted(by_row) == list(range(2, 12))
    assert [err["row_number"] for err in data["errors"]] == [4, 7, 8, 9, 10, 11]

    # 行 2：新 ISBN，默认层位回退 A01
    row2 = by_row[2]
    assert row2["row_kind"] == "new_isbn"
    assert row2["isbn"] == ISBN_B and row2["isbn13"] == ISBN_B
    assert row2["title"] == "新书甲"
    assert row2["authors"] == [{"name": "张三", "role": "主编"}, {"name": "李四", "role": "著"}]
    assert row2["publisher"] == "协和出版社"
    assert row2["publish_date"] == "2024-06"
    assert row2["edition_statement"] == "第1版"
    assert row2["shelf_level_code"] == "A01"
    assert row2["volume_label"] == "上册"
    assert row2["copies"] == 2
    assert row2["note"] == "首行备注"
    assert row2["category_l1"] == "医院管理" and row2["category_l2"] == "医院运营"
    assert row2["tags"] == ["医院评审", "绩效管理"]
    assert row2["errors"] == []

    # 行 3：已有 ISBN
    row3 = by_row[3]
    assert row3["row_kind"] == "existing_isbn"
    assert row3["shelf_level_code"] == "A02"
    assert row3["errors"] == []

    # 行 4：ISBN 校验位错误
    assert by_row[4]["row_kind"] == "invalid"
    assert any("ISBN" in msg or "校验" in msg for msg in by_row[4]["errors"])
    assert by_row[4]["shelf_level_code"] == "A01"

    # 行 5 / 6：无 ISBN 手动入库（完整 / 仅书名）
    assert by_row[5]["row_kind"] == "manual"
    assert by_row[5]["authors"] == [{"name": "王五", "role": "作者"}]
    assert by_row[5]["shelf_level_code"] == "B02"
    assert by_row[5]["errors"] == []
    assert by_row[6]["row_kind"] == "manual"
    assert by_row[6]["errors"] == []

    # 行 7-11：各类错误
    assert any("分类" in msg for msg in by_row[7]["errors"])
    assert any("Z99" in msg for msg in by_row[8]["errors"])
    assert any("复本数量" in msg for msg in by_row[9]["errors"])
    assert by_row[9]["copies"] == 51
    assert any("层内顺序" in msg for msg in by_row[10]["errors"])
    assert by_row[10]["shelf_order"] == "abc"
    assert any("ISBN 或 书名" in msg for msg in by_row[11]["errors"])

    # 错误行结构：行号、ISBN、书名、架位、原因、原始字段
    errs = {err["row_number"]: err for err in data["errors"]}
    for err in data["errors"]:
        assert {"row_number", "isbn", "title", "shelf_level_code", "message", "messages", "raw"} <= set(err)
        assert err["message"] and err["messages"]
        assert isinstance(err["raw"], dict)
    assert errs[4]["isbn"] == INVALID_ISBN
    assert errs[4]["title"] == "坏 ISBN 书"
    assert errs[4]["shelf_level_code"] == "A01"
    assert errs[4]["raw"]["ISBN"] == INVALID_ISBN
    assert errs[4]["raw"]["书名"] == "坏 ISBN 书"
    assert errs[4]["raw"]["架位"] == "A01"
    assert set(errs[4]["raw"]) == set(TEMPLATE_COLUMNS)
    assert errs[8]["raw"]["架位"] == "Z99"
    assert errs[7]["raw"]["分类"] == "不存在的分类"

    # summary（模拟已有 ISBN 与顺序）
    summary = data["summary"]
    assert summary["total_rows"] == 10
    assert summary["valid_rows"] == 4
    assert summary["error_count"] == 6
    assert summary["new_isbn_rows"] == 1
    assert summary["existing_isbn_rows"] == 1
    assert summary["manual_rows"] == 2
    assert summary["total_copies"] == 5  # 2 + 1 + 1 + 1
    assert summary["lookup_jobs_estimated"] == 1
    assert summary["budget_paused"] is False
    assert summary["default_shelf_code"] == "A01"
    assert summary["file_format"] == "xlsx"
    assert summary["matched_columns"]["title"] == "书名"
    assert summary["matched_columns"]["copies"] == "复本数量"
    assert summary["ignored_columns"] == []

    # 预览绝不落库：仍只有扫码创建的 1 个书目 / 1 册 / 1 个任务，审计条数不变
    assert _count(Edition) == 1
    assert _count(Copy) == 1
    assert _count(Job) == 1
    assert _count(AuditLog) == audits_before
    assert _count(AuditLog, AuditLog.action == "import.commit") == 0
    assert _count(AuditLog, AuditLog.action == "edition.import") == 0
    with SessionLocal() as s:
        ed = s.get(Edition, existing_id)
        assert ed is not None and ed.title is None  # 预览不会补写/覆盖已有书目
        assert s.scalar(select(func.count(P0Sample.id))) == 0


def test_import_xlsx_numeric_and_date_cells(auth_client):
    """Excel 中数字 ISBN / 数字复本 / 日期单元格应正确转文本（不出现 .0 或日期丢失）。"""
    c = auth_client
    wb = Workbook()
    ws = wb.active
    ws.title = "导入模板"
    ws.append(TEMPLATE_COLUMNS)
    ws.append(
        [
            int(ISBN_B),
            "数字单元格书",
            "张三",
            "协和出版社",
            date(2024, 6, 1),
            "第1版",
            "A01",
            1,
            "上册",
            2,
            "数字备注",
            "医院管理",
            "医院评审",
        ]
    )
    buf = io.BytesIO()
    wb.save(buf)
    r = _preview(c, buf.getvalue(), filename="数字单元格.xlsx")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["valid_rows"] == 1 and data["error_count"] == 0
    row = data["rows"][0]
    assert row["isbn"] == ISBN_B and row["isbn13"] == ISBN_B
    assert row["publish_date"] == "2024-06-01"
    assert row["shelf_order"] == 1
    assert row["copies"] == 2
    assert row["volume_label"] == "上册"
    assert row["note"] == "数字备注"
    assert row["errors"] == []

    r = _commit(c, buf.getvalue(), filename="数字单元格.xlsx")
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["created_editions"] == 1
    with SessionLocal() as s:
        ed = s.scalar(select(Edition).where(Edition.isbn13 == ISBN_B))
        assert ed is not None
        assert ed.publish_date == "2024-06-01"
        copies = sorted(ed.copies, key=lambda cp: cp.shelf_order)
        assert [(cp.shelf_order, cp.volume_label) for cp in copies] == [(1, "上册"), (2, "上册")]


def test_preview_csv_aliases_and_default_shelf(auth_client):
    c = auth_client
    alias_headers = ["题名", "著者", "层位", "复本数", "分类", "标签", "ISBN", "出版社", "备注"]
    data_bytes = _csv_bytes(
        [
            alias_headers,
            ["别名书", "赵六,钱七", "C03", "2", "医院管理/医院运营", "医院评审,绩效管理", "", "示例出版社", "别名备注"],
            ["缺架位书", "", "", "", "", "", "", "", ""],
        ],
        encoding="utf-8",  # UTF-8 无 BOM 也应支持
    )

    # 不传默认层位：第二行缺架位 → 错误行
    r = _preview(c, data_bytes, filename="别名.csv")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["columns"] == alias_headers
    assert data["total_rows"] == 2
    assert data["valid_rows"] == 1
    assert data["error_count"] == 1
    row = data["rows"][0]
    assert row["title"] == "别名书"
    assert row["authors"] == [{"name": "赵六", "role": "作者"}, {"name": "钱七", "role": "作者"}]
    assert row["publisher"] == "示例出版社"
    assert row["shelf_level_code"] == "C03"
    assert row["copies"] == 2
    assert row["category_l1"] == "医院管理" and row["category_l2"] == "医院运营"
    assert row["tags"] == ["医院评审", "绩效管理"]
    assert row["note"] == "别名备注"
    assert row["row_kind"] == "manual"
    assert row["errors"] == []
    assert data["rows"][1]["row_kind"] == "invalid"
    assert any("架位" in msg for msg in data["rows"][1]["errors"])
    assert data["summary"]["manual_rows"] == 1
    assert data["summary"]["total_copies"] == 2
    # 别名列映射
    matched = data["summary"]["matched_columns"]
    assert matched["title"] == "题名"
    assert matched["authors"] == "著者"
    assert matched["shelf_level_code"] == "层位"
    assert matched["copies"] == "复本数"
    assert matched["category"] == "分类"
    assert matched["tags"] == "标签"
    assert data["summary"]["ignored_columns"] == []

    # 传默认层位 D01：缺架位行回退到 D01 并通过
    r = _preview(c, data_bytes, filename="别名.csv", default_shelf_code="D01")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["valid_rows"] == 2 and data["error_count"] == 0
    assert data["rows"][1]["shelf_level_code"] == "D01"
    assert data["summary"]["manual_rows"] == 2
    assert data["summary"]["default_shelf_code"] == "D01"

    # 兼容 query string 传默认层位（form 优先；两者皆支持）
    r = c.post(
        "/api/import/preview",
        params={"default_shelf_code": "D01"},
        files={"file": ("别名.csv", data_bytes, CSV_MIME)},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert r.json()["default_shelf_code"] == "D01"
    assert r.json()["valid_rows"] == 2

    # 不存在的默认层位 → 422（表单级错误）
    r = _preview(c, data_bytes, filename="别名.csv", default_shelf_code="Z99")
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "VALIDATION_ERROR"
    assert "Z99" in body["message"]

    # 默认层位支持 A1 → A01 归一化
    r = _preview(c, data_bytes, filename="别名.csv", default_shelf_code="d1")
    assert r.status_code == 200, r.text
    assert r.json()["default_shelf_code"] == "D01"


def test_preview_gb18030_and_file_validation(auth_client):
    c = auth_client

    # GB18030 CSV 中文表头与内容
    gb_rows = [
        TEMPLATE_COLUMNS,
        [
            ISBN_C,
            "国标编码书",
            "孙八",
            "人民卫生出版社",
            "2022-03",
            "第1版",
            "A01",
            "1",
            "上册",
            "1",
            "GB18030 备注",
            "医院管理/医院运营",
            "医院评审、绩效管理",
        ],
    ]
    r = _preview(c, _csv_bytes(gb_rows, encoding="gb18030"), filename="国标编码.csv")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["format"] == "csv"
    assert data["valid_rows"] == 1 and data["error_count"] == 0
    row = data["rows"][0]
    assert row["title"] == "国标编码书"
    assert row["authors"] == [{"name": "孙八", "role": "作者"}]
    assert row["publisher"] == "人民卫生出版社"
    assert row["volume_label"] == "上册"
    assert row["note"] == "GB18030 备注"
    assert row["category_l1"] == "医院管理" and row["category_l2"] == "医院运营"
    assert row["tags"] == ["医院评审", "绩效管理"]
    assert data["summary"]["new_isbn_rows"] == 1

    # 未识别表头
    r = _preview(c, _csv_bytes([["foo", "bar"], ["1", "2"]]), filename="坏表头.csv")
    assert r.status_code == 422
    assert r.json()["code"] == "IMPORT_HEADER_ERROR"

    # 只有架位/复本、没有书名/ISBN 列表头
    r = _preview(c, _csv_bytes([["架位", "复本数量"], ["A01", "1"]]), filename="缺列.csv")
    assert r.status_code == 422
    assert r.json()["code"] == "IMPORT_HEADER_ERROR"

    # 不支持的扩展名
    r = _preview(c, b"whatever", filename="旧格式.xls")
    assert r.status_code == 422
    assert r.json()["code"] == "UNSUPPORTED_FILE_TYPE"

    # 损坏的 xlsx
    r = _preview(c, b"this is not a zip xlsx", filename="损坏.xlsx")
    assert r.status_code == 422
    assert r.json()["code"] == "IMPORT_PARSE_ERROR"

    # 空文件
    r = _preview(c, b"", filename="空.csv")
    assert r.status_code == 422
    assert r.json()["code"] == "IMPORT_EMPTY_FILE"


def test_preview_workbook_skips_guide_sheet(auth_client):
    """文件把“填写说明”放第一个 sheet 时，应自动选择数据 sheet。"""
    c = auth_client
    wb = Workbook()
    guide = wb.active
    guide.title = "填写说明"
    guide.append(["说明文字：示例 ISBN 9787117363310 仅说明"])
    data_ws = wb.create_sheet("书目数据")
    data_ws.append(TEMPLATE_COLUMNS)
    data_ws.append(_row(isbn=ISBN_D, title="位于第二个工作表", shelf="A01"))
    buf = io.BytesIO()
    wb.save(buf)

    r = _preview(c, buf.getvalue(), filename="说明在前.xlsx")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total_rows"] == 1
    assert data["valid_rows"] == 1
    assert data["rows"][0]["title"] == "位于第二个工作表"


def test_import_limits(auth_client):
    c = auth_client

    # 2000 行允许
    rows_2000 = [["书名", "架位"]] + [[f"批量书{i}", "A01"] for i in range(2000)]
    r = _preview(c, _csv_bytes(rows_2000), filename="两千行.csv")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total_rows"] == 2000
    assert data["valid_rows"] == 2000
    assert data["error_count"] == 0
    assert data["summary"]["manual_rows"] == 2000
    assert data["summary"]["total_copies"] == 2000

    # 2001 行拒绝
    rows_2001 = [["书名", "架位"]] + [[f"批量书{i}", "A01"] for i in range(2001)]
    r = _preview(c, _csv_bytes(rows_2001), filename="超限.csv")
    assert r.status_code == 422
    assert r.json()["code"] == "IMPORT_TOO_MANY_ROWS"

    # 超过 5MB 拒绝（在解析前检查大小）
    oversized = b"a" * (5 * 1024 * 1024 + 16)
    r = _preview(c, oversized, filename="超大.csv")
    assert r.status_code == 422
    assert r.json()["code"] == "IMPORT_TOO_LARGE"
    r = _commit(c, oversized, filename="超大.csv")
    assert r.status_code == 422
    assert r.json()["code"] == "IMPORT_TOO_LARGE"


# ---------------------------------------------------------------------------
# 提交
# ---------------------------------------------------------------------------
def test_commit_isbn_existing_manual_and_errors(auth_client):
    c = auth_client
    # 已有 ISBN 书目（扫码创建，随后人工补充原书名/原出版社）
    scanned = _scan_book(c, ISBN_A, target="A01")
    existing_id = scanned["edition"]["id"]
    r = c.patch(
        f"/api/editions/{existing_id}",
        json={"title": "原书名", "publisher": "原出版社", "publish_date": "2021-01", "edition_statement": "第1版"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text

    rows = [
        TEMPLATE_COLUMNS,
        # 行 2：新 ISBN（默认层位 A01，复本 2，分册标签/分类/标签/备注）
        _row(
            isbn=ISBN_B,
            title="新建书目甲",
            authors="张三 主编；李四 著",
            publisher="协和出版社",
            publish_date="2024-06",
            edition_statement="第1版",
            volume_label="上册",
            copies="2",
            note="新书备注",
            category="医院管理/医院运营",
            tags="医院评审、绩效管理",
        ),
        # 行 3：已有 ISBN → 追加复本到 A02，且不得覆盖原书名/原出版社/分类/标签
        _row(
            isbn=ISBN_A,
            title="试图覆盖书名",
            publisher="试图覆盖出版社",
            shelf="A02",
            volume_label="下册",
            copies="1",
            category="医疗政策与经济/医保支付",
            tags="不应写入",
        ),
        # 行 4：同一新 ISBN 再次出现 → 追加复本，不静默去重
        _row(isbn=ISBN_B, title="第二行同 ISBN", shelf="A01", volume_label="下册", copies="2"),
        # 行 5：无 ISBN 手动入库（核心字段齐全 → complete）
        _row(
            title="无 ISBN 手账",
            authors="王五",
            publisher="内部出版社",
            publish_date="1999-01",
            edition_statement="第1版",
            shelf="B02",
            volume_label="全一册",
            copies="1",
            note="手账备注",
            category="医院管理",
            tags="内部资料、老书",
        ),
        # 行 6：无 ISBN 仅书名 → pending_info
        _row(title="只有书名的书", shelf="B02"),
        # 行 7-11：错误行（不落库）
        _row(isbn=INVALID_ISBN, title="坏书", shelf="A01"),
        _row(title="未知分类", shelf="A01", category="不存在的分类"),
        _row(title="坏架位", shelf="Z99"),
        _row(title="坏复本", shelf="A01", copies="0"),
        _row(isbn=ISBN_F, title="新 ISBN 未知分类", shelf="A01", category="不存在的分类"),
    ]
    r = _commit(c, _xlsx_bytes(rows), filename="批量导入.xlsx", default_shelf_code="A01")
    assert r.status_code == 200, r.text
    data = r.json()

    # ---- summary ----
    summary = data["summary"]
    assert summary["total_rows"] == 10
    assert summary["success_rows"] == 5
    assert summary["error_count"] == 5
    assert summary["created_editions"] == 1
    assert summary["added_copies"] == 7  # 2 + 1 + 2 + 1 + 1
    assert summary["manual_editions"] == 2
    assert summary["lookup_jobs_queued"] == 1
    assert summary["existing_edition_rows"] == 2
    assert summary["budget_paused_rows"] == 0
    assert summary["appended_copies"] == 3
    assert summary["created_edition_copies"] == 2
    assert summary["manual_copies"] == 2
    assert summary["file_format"] == "xlsx"

    # ---- results ----
    results = data["results"]
    assert [item["row_number"] for item in results] == [2, 3, 4, 5, 6]
    by_row = {item["row_number"]: item for item in results}
    assert [by_row[i]["action"] for i in (2, 3, 4, 5, 6)] == [
        "created",
        "appended_copies",
        "appended_copies",
        "manual_created",
        "manual_created",
    ]
    # A01 原有扫码 1 册（order 1）；行 2 追加 2 册（2,3），行 4 追加 2 册（4,5）
    assert by_row[2]["shelf_level_code"] == "A01"
    assert by_row[2]["shelf_order_start"] == 2
    assert by_row[2]["shelf_orders"] == [2, 3]
    assert by_row[2]["copies"] == 2 and len(by_row[2]["copy_ids"]) == 2
    assert by_row[2]["lookup_job_id"] is not None
    assert by_row[2]["budget_paused"] is False
    assert by_row[2]["note"] == "新书备注"
    assert by_row[2]["edition_id"] != existing_id
    assert by_row[3]["shelf_level_code"] == "A02" and by_row[3]["shelf_order_start"] == 1
    assert by_row[3]["edition_id"] == existing_id
    assert by_row[4]["edition_id"] == by_row[2]["edition_id"]
    assert by_row[4]["shelf_orders"] == [4, 5]
    assert by_row[5]["shelf_level_code"] == "B02" and by_row[5]["shelf_order_start"] == 1
    assert by_row[5]["lookup_job_id"] is None and by_row[5]["isbn13"] is None
    assert by_row[5]["note"] == "手账备注"
    assert by_row[6]["shelf_order_start"] == 2
    assert "新建" in by_row[2]["message"]
    assert "追加复本" in by_row[3]["message"]
    assert "手动入库" in by_row[5]["message"]

    # ---- errors（错误行不落库，返回可供错误 CSV 使用的字段） ----
    errors = data["errors"]
    assert [err["row_number"] for err in errors] == [7, 8, 9, 10, 11]
    err_by_row = {err["row_number"]: err for err in errors}
    for err in errors:
        assert {"row_number", "isbn", "title", "shelf_level_code", "message", "messages", "raw"} <= set(err)
        assert err["message"]
        assert isinstance(err["raw"], dict) and err["raw"]
    assert "ISBN" in err_by_row[7]["message"]
    assert err_by_row[7]["raw"]["ISBN"] == INVALID_ISBN
    assert err_by_row[7]["raw"]["书名"] == "坏书"
    assert "分类" in err_by_row[8]["message"]
    assert err_by_row[8]["raw"]["分类"] == "不存在的分类"
    assert "Z99" in err_by_row[9]["message"]
    assert err_by_row[9]["raw"]["架位"] == "Z99"
    assert "复本数量" in err_by_row[10]["message"]
    assert err_by_row[10]["raw"]["复本数量"] == "0"
    assert "分类" in err_by_row[11]["message"]
    assert err_by_row[11]["raw"]["ISBN"] == ISBN_F

    # ---- 数据库断言 ----
    with SessionLocal() as s:
        editions = list(s.scalars(select(Edition).order_by(Edition.id)).all())
        assert len(editions) == 4, "扫码 1 + 新 ISBN 1 + 手动 2；错误行不得创建书目"
        titles = {ed.title for ed in editions}
        assert titles == {"原书名", "新建书目甲", "无 ISBN 手账", "只有书名的书"}
        assert s.scalar(select(Edition).where(Edition.isbn13 == ISBN_F)) is None

        new_ed = s.scalar(select(Edition).where(Edition.isbn13 == ISBN_B))
        assert new_ed is not None
        assert new_ed.id == by_row[2]["edition_id"]
        assert new_ed.title == "新建书目甲"
        assert new_ed.publisher == "协和出版社"
        assert new_ed.publish_date == "2024-06"
        assert new_ed.edition_statement == "第1版"
        assert new_ed.isbn10 == "7117363320"
        assert new_ed.raw_isbn == ISBN_B
        assert new_ed.info_status == "querying"
        assert new_ed.language == "zh-CN"
        assert new_ed.version == 1
        assert {"title", "authors", "publisher", "publish_date", "edition_statement", "category_l1", "category_l2", "tags"} <= set(
            new_ed.manual_fields_json
        )
        assert get_authors(new_ed) == [{"name": "张三", "role": "主编"}, {"name": "李四", "role": "著"}]
        assert new_ed.category is not None and new_ed.category.name == "医院运营"
        assert new_ed.category.parent is not None and new_ed.category.parent.name == "医院管理"
        assert sorted(link.tag.name for link in new_ed.tag_links) == ["医院评审", "绩效管理"]
        new_copies = sorted(new_ed.copies, key=lambda cp: cp.shelf_order)
        assert len(new_copies) == 4
        assert [cp.shelf_level_code for cp in new_copies] == ["A01"] * 4
        assert [cp.shelf_order for cp in new_copies] == [2, 3, 4, 5]
        assert [cp.volume_label for cp in new_copies] == ["上册", "上册", "下册", "下册"]
        assert [cp.status for cp in new_copies] == ["on_shelf"] * 4
        assert [cp.id for cp in new_copies[:2]] == by_row[2]["copy_ids"]
        assert [cp.id for cp in new_copies[2:]] == by_row[4]["copy_ids"]

        # 已有 ISBN：名称/出版社/分类/标签均未被覆盖，复本追加到 A02 末尾
        existing = s.get(Edition, existing_id)
        assert existing.title == "原书名" and existing.publisher == "原出版社"
        assert existing.category_id is None, "分类仅用于新建书目，不得覆盖已有书目"
        assert existing.tag_links == [], "标签仅用于新建书目，不得覆盖已有书目"
        existing_copies = sorted(existing.copies, key=lambda cp: (cp.shelf_level_code or "", cp.shelf_order or 0))
        assert [(cp.shelf_level_code, cp.shelf_order, cp.volume_label) for cp in existing_copies] == [
            ("A01", 1, None),
            ("A02", 1, "下册"),
        ]

        # 手动无 ISBN：complete
        manual_complete = s.scalar(select(Edition).where(Edition.title == "无 ISBN 手账"))
        assert manual_complete is not None and manual_complete.isbn13 is None
        assert manual_complete.info_status == "complete"
        assert {"title", "authors", "publisher", "publish_date", "edition_statement", "category_l1", "tags", "language"} <= set(
            manual_complete.manual_fields_json
        )
        assert get_authors(manual_complete) == [{"name": "王五", "role": "作者"}]
        assert manual_complete.category is not None and manual_complete.category.name == "医院管理"
        assert sorted(link.tag.name for link in manual_complete.tag_links) == ["内部资料", "老书"]
        assert [(cp.shelf_level_code, cp.shelf_order, cp.volume_label) for cp in manual_complete.copies] == [
            ("B02", 1, "全一册")
        ]

        # 手动无 ISBN：仅书名 → pending_info，核心字段进缺项
        manual_partial = s.scalar(select(Edition).where(Edition.title == "只有书名的书"))
        assert manual_partial is not None and manual_partial.isbn13 is None
        assert manual_partial.info_status == "pending_info"
        assert manual_partial.manual_fields_json == ["language", "title"]
        assert {"authors", "publisher", "publish_date", "edition_statement"} <= set(manual_partial.missing_fields_json)

        # 新 ISBN 入队 lookup 任务；手动无 ISBN 不建任务；扫码已有 1 个任务
        jobs = list(s.scalars(select(Job).order_by(Job.id)).all())
        assert len(jobs) == 2
        import_job = next(job for job in jobs if job.target_id == new_ed.id)
        assert import_job.type == "lookup" and import_job.target_type == "edition"
        assert import_job.status == "queued"
        assert by_row[2]["lookup_job_id"] == import_job.id
        assert not [job for job in jobs if job.target_id in (manual_complete.id, manual_partial.id)]

        # 审计：每行 edition.import（含 edition_id, row, action）；汇总 import.commit
        user = s.scalar(select(User).where(User.username == "lin"))
        assert user is not None
        edition_audits = list(
            s.scalars(select(AuditLog).where(AuditLog.action == "edition.import").order_by(AuditLog.id)).all()
        )
        assert len(edition_audits) == 5
        rows_in_audit = sorted(a.after_json["row"] for a in edition_audits)
        assert rows_in_audit == [2, 3, 4, 5, 6]
        for audit in edition_audits:
            assert audit.entity_type == "edition"
            assert audit.actor_id == user.id
            assert audit.after_json["edition_id"] == audit.entity_id
            assert audit.after_json["action"] in {"created", "appended_copies", "manual_created"}
            assert audit.after_json["filename"] == "批量导入.xlsx"
        audit_by_row = {a.after_json["row"]: a for a in edition_audits}
        assert audit_by_row[2].entity_id == new_ed.id
        assert audit_by_row[2].after_json["action"] == "created"
        assert audit_by_row[2].after_json["lookup_job_id"] == import_job.id
        assert audit_by_row[2].after_json["budget_paused"] is False
        assert audit_by_row[2].after_json["copy_ids"] == by_row[2]["copy_ids"]
        assert audit_by_row[2].after_json["note"] == "新书备注"
        assert audit_by_row[3].entity_id == existing_id
        assert audit_by_row[3].after_json["action"] == "appended_copies"
        assert audit_by_row[3].after_json["shelf_level_code"] == "A02"
        assert audit_by_row[5].entity_id == manual_complete.id
        assert audit_by_row[5].after_json["action"] == "manual_created"
        assert audit_by_row[5].after_json["info_status"] == "complete"
        assert audit_by_row[5].after_json["manual"] is True
        assert audit_by_row[6].after_json["info_status"] == "pending_info"

        commit_audit = s.scalar(select(AuditLog).where(AuditLog.action == "import.commit"))
        assert commit_audit is not None
        assert commit_audit.entity_type == "import" and commit_audit.entity_id is None
        assert commit_audit.actor_id == user.id
        after = commit_audit.after_json
        assert after["filename"] == "批量导入.xlsx"
        assert after["summary"]["success_rows"] == 5
        assert after["summary"]["error_count"] == 5
        assert after["success_rows"] == 5 and after["error_count"] == 5
        assert after["error_rows"] == [7, 8, 9, 10, 11]
        assert set(after["edition_ids"]) == {existing_id, new_ed.id, manual_complete.id, manual_partial.id}
        assert after["default_shelf_code"] == "A01"
        assert s.scalar(select(func.count(P0Sample.id))) == 0

    # 书库接口可见新导入书目
    listed = c.get("/api/editions", params={"q": "新建书目甲"}).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == by_row[2]["edition_id"]
    listed = c.get("/api/editions", params={"q": "无 ISBN 手账"}).json()
    assert listed["total"] == 1
    assert listed["items"][0]["isbn13"] is None
    listed = c.get("/api/editions", params={"q": "坏书"}).json()
    assert listed["total"] == 0
    listed = c.get("/api/editions", params={"q": "新 ISBN 未知分类"}).json()
    assert listed["total"] == 0


def test_commit_shelf_order_insert_append_and_renumber(auth_client):
    c = auth_client
    # 预先在 A02 放 3 本：A书(1) B书(2) C书(3)
    for title in ("A书", "B书", "C书"):
        _manual_book(c, title=title, shelf_level_code="A02")

    rows = [
        TEMPLATE_COLUMNS,
        _row(title="插队X", shelf="A02", shelf_order="2", copies="2"),
        _row(title="末尾Y", shelf="A02", shelf_order="99", copies="1"),
        _row(title="追加Z", shelf="A02", copies="1"),
        _row(title="插到最前W", shelf="A02", shelf_order="1", copies="1"),
    ]
    r = _commit(c, _xlsx_bytes(rows), filename="层内顺序.xlsx")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 4
    assert data["summary"]["error_count"] == 0
    assert data["summary"]["manual_editions"] == 4
    assert data["summary"]["added_copies"] == 5
    by_row = {item["row_number"]: item for item in data["results"]}
    assert by_row[2]["shelf_orders"] == [2, 3]
    assert by_row[2]["shelf_order_start"] == 2
    assert by_row[3]["shelf_orders"] == [6]  # 超出当前册数 → 夹取到末尾
    assert by_row[4]["shelf_orders"] == [7]  # 未填 → 追加到末尾
    assert by_row[5]["shelf_orders"] == [1]  # 插入到最前，其余顺延

    copies = _level_copies("A02")
    assert [row[0] for row in copies] == [
        "插到最前W",
        "A书",
        "插队X",
        "插队X",
        "B书",
        "C书",
        "末尾Y",
        "追加Z",
    ]
    assert [row[1] for row in copies] == list(range(1, 9)), "层内序号必须连续 1..N"
    assert all(row[2] is None for row in copies)

    # 导出反映最终层内顺序（“插队X”两册被随后插入的 W 顺延到第 3、4 位）
    exported = {row["书名"]: row for row in _export_csv_rows(c, shelf="A02")}
    assert exported["插队X"]["层内顺序"] == "3"
    assert exported["插队X"]["复本总数"] == "2"
    assert exported["插到最前W"]["层内顺序"] == "1"
    assert exported["末尾Y"]["层内顺序"] == "7"
    assert exported["追加Z"]["层内顺序"] == "8"


def test_commit_append_compacts_layer_order_holes(auth_client):
    """层内原有空洞（如历史/其他操作遗留）时，追加导入会整体重排为连续 1..N。"""
    c = auth_client
    for title in ("甲书", "乙书", "丙书"):
        _manual_book(c, title=title, shelf_level_code="E01")
    with SessionLocal() as s:
        copy = s.scalar(
            select(Copy)
            .join(Edition, Copy.edition_id == Edition.id)
            .where(Edition.title == "乙书", Copy.status == "on_shelf")
        )
        assert copy is not None
        copy.status = "sold"
        copy.sold_at = utcnow()
        copy.last_location_code = "E01"
        copy.shelf_level_code = None
        copy.shelf_order = None
        s.commit()

    # 在架：甲(1)、丙(3)（有空洞）；追加“丁书”后应重排为 甲 1、丙 2、丁 3
    r = _commit(c, _xlsx_bytes([TEMPLATE_COLUMNS, _row(title="丁书", shelf="E01", copies="1")]), filename="补洞.xlsx")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 1
    assert data["results"][0]["shelf_orders"] == [3]

    copies = _level_copies("E01")
    assert [row[0] for row in copies] == ["甲书", "丙书", "丁书"]
    assert [row[1] for row in copies] == [1, 2, 3]
    assert [row[2] for row in copies] == [None, None, None]


def test_commit_csv_gb18030_and_utf8(auth_client):
    c = auth_client
    # GB18030 编码 CSV（列顺序与模板不同，含列别名）
    gb_rows = [
        ["ISBN", "书名", "作者", "出版社", "架位", "复本数量", "分类", "标签"],
        [ISBN_D, "国标编码书", "孙八", "人民卫生出版社", "A04", "1", "医院管理/医院运营", "医院评审、绩效管理"],
        ["", "国标手动书", "周九", "内部出版社", "A04", "1", "医院管理", "内部资料"],
    ]
    r = _commit(c, _csv_bytes(gb_rows, encoding="gb18030"), filename="国标导入.csv")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 2
    assert data["summary"]["error_count"] == 0
    assert data["summary"]["created_editions"] == 1
    assert data["summary"]["manual_editions"] == 1
    assert data["summary"]["added_copies"] == 2
    assert data["summary"]["lookup_jobs_queued"] == 1

    with SessionLocal() as s:
        gb_ed = s.scalar(select(Edition).where(Edition.isbn13 == ISBN_D))
        assert gb_ed is not None
        assert gb_ed.title == "国标编码书"
        assert gb_ed.publisher == "人民卫生出版社"
        assert gb_ed.info_status == "querying"
        assert get_authors(gb_ed) == [{"name": "孙八", "role": "作者"}]
        manual_ed = s.scalar(select(Edition).where(Edition.title == "国标手动书"))
        assert manual_ed is not None and manual_ed.isbn13 is None
        # 该行未提供出版日期/版次 → 核心字段不齐，应为待补充
        assert manual_ed.info_status == "pending_info"
        assert {"publish_date", "edition_statement"} <= set(manual_ed.missing_fields_json)
        assert get_authors(manual_ed) == [{"name": "周九", "role": "作者"}]
        commit_audit = s.scalar(select(AuditLog).where(AuditLog.action == "import.commit"))
        assert commit_audit is not None
        assert commit_audit.after_json["filename"] == "国标导入.csv"
        assert commit_audit.after_json["file_format"] == "csv"

    copies = _level_copies("A04")
    assert [row[0] for row in copies] == ["国标编码书", "国标手动书"]
    assert [row[1] for row in copies] == [1, 2]

    # UTF-8（无 BOM）CSV 也可提交
    utf8_rows = [
        TEMPLATE_COLUMNS,
        _row(isbn=ISBN_E, title="UTF8 书", shelf="A04", copies="1"),
    ]
    r = _commit(c, _csv_bytes(utf8_rows, encoding="utf-8"), filename="utf8导入.csv")
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["created_editions"] == 1
    assert _find_edition(isbn13=ISBN_E).title == "UTF8 书"
    copies = _level_copies("A04")
    assert [row[0] for row in copies] == ["国标编码书", "国标手动书", "UTF8 书"]
    assert [row[1] for row in copies] == [1, 2, 3]


def test_commit_budget_paused_marks_pending(auth_client):
    c = auth_client
    # 用尽首次建库预算（默认 100 元）
    with SessionLocal() as s:
        s.add(
            AiUsage(
                provider="deepseek",
                model="deepseek-flash",
                purpose="lookup_extract",
                budget_bucket="first_build",
                input_tokens=1000,
                output_tokens=1000,
                search_requests=0,
                cost_estimate=100.0,
            )
        )
        s.commit()

    rows = [
        TEMPLATE_COLUMNS,
        _row(isbn=ISBN_E, title="预算暂停书", authors="吴十", publisher="预算出版社", shelf="A01", copies="1"),
    ]
    preview = _preview(c, _xlsx_bytes(rows), filename="预算预览.xlsx")
    assert preview.status_code == 200, preview.text
    pdata = preview.json()
    assert pdata["summary"]["new_isbn_rows"] == 1
    assert pdata["summary"]["lookup_jobs_estimated"] == 0
    assert pdata["summary"]["budget_paused"] is True
    assert pdata["rows"][0]["row_kind"] == "new_isbn"

    r = _commit(c, _xlsx_bytes(rows), filename="预算暂停.xlsx")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 1
    assert data["summary"]["created_editions"] == 1
    assert data["summary"]["lookup_jobs_queued"] == 0
    assert data["summary"]["budget_paused_rows"] == 1
    result = data["results"][0]
    assert result["action"] == "created"
    assert result["budget_paused"] is True
    assert result["lookup_job_id"] is None
    assert "预算" in result["message"]

    with SessionLocal() as s:
        ed = s.scalar(select(Edition).where(Edition.isbn13 == ISBN_E))
        assert ed is not None
        assert ed.info_status == "pending_info", "预算暂停时应标记为待补充"
        assert ed.title == "预算暂停书"
        assert not list(s.scalars(select(Job).where(Job.target_id == ed.id)).all()), "预算暂停时不建查询任务"
        copy = s.scalar(select(Copy).where(Copy.edition_id == ed.id))
        assert copy is not None and copy.shelf_level_code == "A01" and copy.shelf_order == 1
        audit = s.scalar(select(AuditLog).where(AuditLog.action == "edition.import"))
        assert audit is not None
        assert audit.after_json["budget_paused"] is True
        assert audit.after_json["lookup_job_id"] is None
        assert audit.after_json["info_status"] == "pending_info"
        commit_audit = s.scalar(select(AuditLog).where(AuditLog.action == "import.commit"))
        assert commit_audit is not None
        assert commit_audit.after_json["budget_paused_rows"] == 1
        assert commit_audit.after_json["lookup_jobs_queued"] == 0


def test_commit_copies_boundary_and_empty_file(auth_client):
    c = auth_client

    # 复本数量上界 50；未填默认 1；追加后序号 1..51 连续
    rows = [
        TEMPLATE_COLUMNS,
        _row(title="五十册", shelf="E05", copies="50"),
        _row(title="默认一册", shelf="E05"),
    ]
    r = _commit(c, _xlsx_bytes(rows), filename="边界.xlsx")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 2
    assert data["summary"]["error_count"] == 0
    assert data["summary"]["manual_editions"] == 2
    assert data["summary"]["added_copies"] == 51
    assert data["results"][0]["shelf_orders"] == list(range(1, 51))
    assert data["results"][1]["shelf_orders"] == [51]
    copies = _level_copies("E05")
    assert len(copies) == 51
    assert [row[1] for row in copies] == list(range(1, 52))
    assert {row[0] for row in copies[:50]} == {"五十册"}
    assert copies[50][0] == "默认一册"

    # 只有表头：正常返回 0 行，仍写 import.commit 汇总审计
    r = _commit(c, _csv_bytes([TEMPLATE_COLUMNS]), filename="空数据.csv")
    assert r.status_code == 200, r.text
    empty = r.json()
    assert empty["summary"]["total_rows"] == 0
    assert empty["summary"]["success_rows"] == 0
    assert empty["summary"]["error_count"] == 0
    assert empty["summary"]["created_editions"] == 0
    assert empty["summary"]["added_copies"] == 0
    assert empty["results"] == [] and empty["errors"] == []
    audits = [a for a in _audits("import.commit") if a.after_json.get("filename") == "空数据.csv"]
    assert len(audits) == 1
    assert audits[0].after_json["error_count"] == 0
    assert _count(Edition) == 2  # 只有上一步导入的 2 个手动书目


def test_commit_isbn_only_and_title_only_headers(auth_client):
    """表头只有 ISBN 或只有书名时也能导入；同一文件内错误行跳过、有效行照常。"""
    c = auth_client

    # 1) 只有 ISBN 列：新 ISBN 建书目（书名待查询）+ 入队 lookup
    r = _commit(c, _csv_bytes([["ISBN", "架位"], [ISBN_C, "A05"]]), filename="仅ISBN.csv")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 1 and data["summary"]["error_count"] == 0
    assert data["summary"]["created_editions"] == 1 and data["summary"]["lookup_jobs_queued"] == 1
    res = data["results"][0]
    assert res["action"] == "created" and res["title"] == "" and res["isbn13"] == ISBN_C
    assert res["lookup_job_id"] is not None
    with SessionLocal() as s:
        ed = s.scalar(select(Edition).where(Edition.isbn13 == ISBN_C))
        assert ed is not None and ed.title is None
        assert ed.info_status == "querying"
        assert ed.manual_fields_json == []
        assert get_authors(ed) == []
        assert [(cp.shelf_level_code, cp.shelf_order) for cp in ed.copies] == [("A05", 1)]
        assert s.scalar(select(Job).where(Job.target_id == ed.id)) is not None

    # 2) 只有书名列：无 ISBN 手动入库（不建查询任务）
    r = _commit(c, _csv_bytes([["书名", "架位"], ["只有书名列的导入书", "A05"]]), filename="仅书名.csv")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 1 and data["summary"]["manual_editions"] == 1
    assert data["summary"]["lookup_jobs_queued"] == 0
    manual_id = data["results"][0]["edition_id"]
    with SessionLocal() as s:
        ed = s.get(Edition, manual_id)
        assert ed is not None and ed.isbn13 is None and ed.title == "只有书名列的导入书"
        assert ed.info_status == "pending_info"
        assert [(cp.shelf_level_code, cp.shelf_order) for cp in ed.copies] == [("A05", 2)]
        assert not list(s.scalars(select(Job).where(Job.target_id == ed.id)).all())

    # 3) 同一文件：空行（无 ISBN 无书名）→ 错误行；有效行照常入库
    rows = [
        ["书名", "ISBN", "架位"],
        ["", "", "A05"],
        ["同文件有效书", "", "A05"],
    ]
    before = _count(Edition)
    r = _commit(c, _csv_bytes(rows), filename="混合.csv")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["total_rows"] == 2
    assert data["summary"]["success_rows"] == 1
    assert data["summary"]["error_count"] == 1
    assert data["summary"]["manual_editions"] == 1
    assert data["errors"][0]["row_number"] == 2
    assert "ISBN 或 书名" in data["errors"][0]["message"]
    assert data["results"][0]["row_number"] == 3
    assert _count(Edition) == before + 1
    assert _level_copies("A05")[-1][0] == "同文件有效书"

    # 4) ISBN-10 行：归一化为 ISBN-13 建书目
    r = _commit(c, _csv_bytes([["ISBN", "书名", "架位"], ["7117363320", "ISBN10 书", "A05"]]), filename="ISBN10.csv")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 1 and data["summary"]["created_editions"] == 1
    res = data["results"][0]
    assert res["isbn"] == "7117363320"
    assert res["isbn13"] == ISBN_B
    with SessionLocal() as s:
        ed = s.scalar(select(Edition).where(Edition.isbn13 == ISBN_B))
        assert ed is not None
        assert ed.isbn10 == "7117363320" and ed.raw_isbn == "7117363320"
        assert ed.title == "ISBN10 书"
        assert [(cp.shelf_level_code, cp.shelf_order) for cp in ed.copies] == [("A05", 4)]


def test_import_audits_visible_in_history(auth_client):
    """导入审计供历史消费：书目历史 + 全局记录（import 类别）均可见操作人/时间/摘要。"""
    c = auth_client
    rows = [
        TEMPLATE_COLUMNS,
        _row(
            isbn=ISBN_B,
            title="历史导入书",
            authors="张三",
            publisher="协和出版社",
            publish_date="2024-06",
            edition_statement="第1版",
            shelf="A01",
            copies="1",
        ),
        _row(
            title="历史手动书",
            authors="李四",
            publisher="内部出版社",
            publish_date="1999-01",
            edition_statement="第1版",
            shelf="A02",
            copies="1",
        ),
    ]
    r = _commit(c, _xlsx_bytes(rows), filename="历史导入.xlsx")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["success_rows"] == 2
    new_id = data["results"][0]["edition_id"]
    manual_id = data["results"][1]["edition_id"]

    # 书目历史：edition.import（含操作人、时间、摘要、动作标签）
    r = c.get(f"/api/editions/{new_id}/history")
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    imports = [it for it in items if it["action"] == "edition.import"]
    assert len(imports) == 1
    item = imports[0]
    assert "导入" in item["action_label"]
    assert item["actor_name"] == "小林"
    assert item["actor_id"] is not None
    assert item["created_at"]
    assert "新建书目" in item["summary"] and "第 2 行" in item["summary"]
    assert "历史导入书" in item["summary"]

    r = c.get(f"/api/editions/{manual_id}/history")
    assert r.status_code == 200, r.text
    imports = [it for it in r.json()["items"] if it["action"] == "edition.import"]
    assert len(imports) == 1
    assert "手动入库" in imports[0]["summary"] and "第 3 行" in imports[0]["summary"]

    # 全局历史：action=import 返回 import.commit 与逐条 edition.import
    r = c.get("/api/history", params={"action": "import", "limit": 50})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    actions = [it["action"] for it in items]
    assert actions.count("edition.import") == 2
    assert "import.commit" in actions
    commit_item = next(it for it in items if it["action"] == "import.commit")
    assert commit_item["action_label"] == "批量导入"
    assert commit_item["actor_name"] == "小林"
    assert "成功 2 行" in commit_item["summary"] and "历史导入.xlsx" in commit_item["summary"]
    linked = {it["edition_id"] for it in items if it["action"] == "edition.import"}
    assert {new_id, manual_id} <= linked

    # 全局最近修改（不筛 action）也包含导入汇总
    r = c.get("/api/history", params={"limit": 20})
    assert r.status_code == 200, r.text
    assert "import.commit" in [it["action"] for it in r.json()["items"]]
