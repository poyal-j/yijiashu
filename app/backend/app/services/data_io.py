"""Excel / CSV 导入导出服务（V1.0 补齐，契约 §4）。

职责：
- 导出藏书清单（xlsx / csv UTF-8 BOM），列与筛选对齐 `/api/editions`；
- 生成导入模板（含“填写说明”sheet 与示例行）；
- 解析并校验 xlsx / csv（UTF-8 / UTF-8 BOM / GB18030），支持列别名；
- 预览（只读）与提交（逐行落库、错误行跳过、审计 import.commit / edition.import）。

设计约定（与契约一致）：
- 导入行按文件顺序处理；同一 ISBN 多行 / 多册均保留，不静默去重；
- ISBN 行：已有同 ISBN → 追加复本（不覆盖原资料）；新 ISBN → 新建书目（querying）
  + 复本 + 入队 lookup（预算暂停 → pending_info，不建任务）；
- 无 ISBN 但有书名 → 手动无 ISBN 书目（manual_fields，核心齐全 complete，否则 pending；不建查询任务）；
- 架位：行内“架位” > 默认层位；层位不存在 → 错误行；
- 层内顺序：1-based；填写则插入指定位置并重排（超出末尾则放到末尾），未填追加到末尾；
- 复本数量 1–50，默认 1；分册标签写入每个复本；备注只进结果/审计；
- 分类必须为已有分类（未知 → 错误行）；标签用于新建书目。
"""
from __future__ import annotations

import csv
import io
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from ..config import get_settings
from ..constants import (
    COPY_ON_SHELF,
    COPY_SOLD,
    COPY_STATUS_LABELS,
    DEFAULT_TIMEZONE,
    EBOOK_STATUS_LABELS,
    INFO_COMPLETE,
    INFO_PENDING,
    INFO_QUERYING,
)
from ..db import utcnow
from ..errors import AppError
from ..models import Category, Copy, Edition, ShelfLevel, User
from .audit import record_audit
from .budget import enqueue_lookup_job, is_lookup_budget_available
from .editions import (
    _derive_status_after_manual,
    _resolve_category,
    _set_authors,
    _set_tags,
    _update_missing,
    list_editions,
)
from .isbn import is_serial_barcode, validate_isbn
from .rules import get_authors, normalize_tags

logger = logging.getLogger("yijiashu.data_io")

# 导入提交串行化：避免同一进程内两个导入并发重排同层序号（层内序号另有唯一索引兜底）。
_IMPORT_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# 列定义
# ---------------------------------------------------------------------------
# 导出列（顺序即表头顺序）；值为中文表头，内部键也直接用中文表头，避免错位。
EXPORT_HEADERS: list[str] = [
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

EXPORT_WIDTHS: list[int] = [28, 22, 24, 18, 12, 24, 14, 10, 10, 10, 22, 24, 10, 10, 12, 8, 18, 10, 10, 12, 20, 22]

TEMPLATE_COLUMNS: list[str] = [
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

TEMPLATE_DATA_SHEET = "导入模板"
TEMPLATE_GUIDE_SHEET = "填写说明"

# 导入内部字段
_FIELDS: tuple[str, ...] = (
    "isbn",
    "title",
    "authors",
    "publisher",
    "publish_date",
    "edition_statement",
    "shelf_level_code",
    "shelf_order",
    "volume_label",
    "copies",
    "note",
    "category",
    "tags",
)

# 表头别名（规范化后匹配：去空白、去括号说明、小写）。模板表头 + 常见别名。
_ALIAS_GROUPS: dict[str, tuple[str, ...]] = {
    "isbn": (
        "isbn",
        "isbn13",
        "isbn-13",
        "isbn10",
        "isbn-10",
        "isbn号",
        "isbn号码",
        "isbn编号",
        "国际标准书号",
        "书号",
        "isbn编码",
    ),
    "title": ("书名", "题名", "图书名称", "图书名", "图书标题", "书目名称", "名称", "title"),
    "authors": ("作者", "著者", "作者/编者", "作者姓名", "作者信息", "编著者", "著编译者", "author", "authors"),
    "publisher": ("出版社", "出版社名称", "出版者", "出版商", "出版单位", "publisher"),
    "publish_date": ("出版日期", "出版时间", "出版年月", "出版年", "publishdate", "publish_date", "publish date"),
    "edition_statement": (
        "版次",
        "版本",
        "版本说明",
        "edition",
        "editionstatement",
        "edition_statement",
        "edition statement",
    ),
    "shelf_level_code": (
        "架位",
        "层位",
        "架层",
        "架位编码",
        "层位编码",
        "架位代码",
        "层位代码",
        "位置",
        "位置编码",
        "架位/层位",
        "shelf",
        "shelflevelcode",
        "shelf_level_code",
    ),
    "shelf_order": ("层内顺序", "层内序号", "层内位置", "层内排序", "顺序", "序号", "shelforder", "shelf_order"),
    "volume_label": (
        "分册标签",
        "分册",
        "分册名",
        "卷册",
        "卷册标签",
        "volume",
        "volumelabel",
        "volume_label",
        "volume label",
    ),
    "copies": (
        "复本数量",
        "复本数",
        "复本册数",
        "复本量",
        "复本",
        "数量",
        "册数",
        "册数/复本数",
        "copies",
        "copycount",
        "copy_count",
    ),
    "note": ("备注", "说明", "备注说明", "notes", "note", "remark", "remarks"),
    "category": ("分类", "类别", "分类路径", "分类名称", "一级分类", "category", "category_l1", "categoryl1"),
    "tags": ("标签", "tag", "tags", "关键词", "关键词标签", "关键词/标签"),
}

_PAREN_RE = re.compile(r"[（(][^（）()]*[）)]")
_WS_RE = re.compile(r"[\s\u3000]+")
_INT_RE = re.compile(r"^[+-]?\d+$")
_SHELF_CODE_RE = re.compile(r"^([A-Z])(\d{1,2})$")
_CATEGORY_SPLIT_RE = re.compile(r"\s*[/／>＞→|｜]\s*")
_TAG_SPLIT_RE = re.compile(r"[、,，;；|｜\n\r]+")
_AUTHOR_GROUP_RE = re.compile(r"[；;]")
_AUTHOR_TOKEN_RE = re.compile(r"[、,，|｜]")
_KNOWN_AUTHOR_ROLES: tuple[str, ...] = (
    "主编",
    "副主编",
    "总主编",
    "执行主编",
    "著",
    "编",
    "译",
    "编者",
    "作者",
    "主译",
    "审校",
    "编译",
    "编著",
    "原著",
    "主审",
    "其他",
    "绘",
    "校注",
    "注",
    "整理",
)

_COPY_STATUS_CN: dict[str, str] = {
    COPY_ON_SHELF: COPY_STATUS_LABELS.get(COPY_ON_SHELF, "在书架"),
    COPY_SOLD: COPY_STATUS_LABELS.get(COPY_SOLD, "已卖出"),
    "uncollected": COPY_STATUS_LABELS.get("uncollected", "未收藏"),
    "pending_location": COPY_STATUS_LABELS.get("pending_location", "暂不上架（待定位）"),
}
_EBOOK_STATUS_CN: dict[str, str] = {
    "have": EBOOK_STATUS_LABELS.get("have", "已有电子版"),
    "missing": EBOOK_STATUS_LABELS.get("missing", "暂无电子版"),
    "wanted": EBOOK_STATUS_LABELS.get("wanted", "待补充"),
    "other_edition": EBOOK_STATUS_LABELS.get("other_edition", "已有其他版本"),
    "not_needed": EBOOK_STATUS_LABELS.get("not_needed", "无需补充"),
}


def _norm_header(value: Any) -> str:
    text = _cell_text(value)
    text = _PAREN_RE.sub("", text)
    text = text.replace("*", "").replace("＊", "").replace("：", "").replace(":", "")
    return _WS_RE.sub("", text).lower()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _bj_now() -> datetime:
    return utcnow().astimezone(ZoneInfo(DEFAULT_TIMEZONE))


def _bj_time(dt: datetime | None) -> str:
    """UTC/naive UTC datetime → 北京时间字符串（与 P0 导出格式一致）。"""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")


def _cell_text(value: Any) -> str:
    """把 Excel/CSV 单元格转成去空白字符串；数字 ISBN 不变成 9787117363310.0。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip().lstrip("\ufeff").strip()
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, datetime):
        if (value.hour, value.minute, value.second, value.microsecond) == (0, 0, 0, 0):
            return value.strftime("%Y-%m-%d")
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, "f").rstrip("0").rstrip(".")
    return str(value).strip()


COLUMN_ALIASES: dict[str, str] = {}
for _field_name, _aliases in _ALIAS_GROUPS.items():
    for _alias in _aliases:
        COLUMN_ALIASES[_norm_header(_alias)] = _field_name


def _normalize_shelf_code(raw: str | None) -> str:
    """架位归一化：去空格、转大写、A1 → A01。非法格式原样返回（后续按“不存在”报错）。"""
    text = _WS_RE.sub("", str(raw or "")).upper()
    if not text:
        return ""
    m = _SHELF_CODE_RE.match(text)
    if m:
        return f"{m.group(1)}{int(m.group(2)):02d}"
    return text


def _parse_int(text: str) -> int | None:
    s = (text or "").strip()
    if not s:
        return None
    if _INT_RE.match(s):
        try:
            return int(s)
        except ValueError:
            return None
    try:
        f = float(s)
    except (TypeError, ValueError):
        return None
    try:
        if f.is_integer():
            return int(f)
    except (OverflowError, ValueError):
        return None
    return None


def _format_authors(authors: list) -> str:
    """作者导出文本：同角色合并，形如 “李康、贺佳 主编；王五 著”（与前端 formatAuthors 一致）。"""
    groups: list[tuple[str, list[str]]] = []
    for item in authors or []:
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            role = str(item.get("role") or "").strip()
        else:
            name = str(item or "").strip()
            role = ""
        if not name:
            continue
        found = next((g for g in groups if g[0] == role), None)
        if found is None:
            groups.append((role, [name]))
        else:
            found[1].append(name)
    parts: list[str] = []
    for role, names in groups:
        text = "、".join(names)
        parts.append(f"{text} {role}" if role else text)
    return "；".join(parts)


def _strip_role_suffix(token: str) -> tuple[str, str | None]:
    """从 “张三 主编” / “张三（主编）” 中拆出姓名与角色；无法识别时角色为 None。"""
    text = (token or "").strip()
    m = re.match(r"^(.*?)[\s\u3000]+([^\s\u3000（）()]+)$", text)
    if m and m.group(2) in _KNOWN_AUTHOR_ROLES:
        return m.group(1).strip(), m.group(2)
    m = re.match(r"^(.*?)[（(]\s*([^（）()]+?)\s*[）)]$", text)
    if m and m.group(2).strip() in _KNOWN_AUTHOR_ROLES:
        return m.group(1).strip(), m.group(2).strip()
    return text, None


def _parse_authors(text: str) -> tuple[list[dict], list[str]]:
    """解析作者列：支持 “、/,/，/;” 分隔；兼容 “张三 主编；李四 著” 与 “张三（主编）”。"""
    raw = (text or "").strip()
    if not raw:
        return [], []
    authors: list[dict] = []
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    for group in _AUTHOR_GROUP_RE.split(raw):
        group = group.strip().strip("、,，")
        if not group:
            continue
        group_role: str | None = None
        name_part = group
        stripped, detected = _strip_role_suffix(group)
        if detected is not None:
            name_part, group_role = stripped, detected
        default_role = group_role or "作者"
        for token in _AUTHOR_TOKEN_RE.split(name_part):
            token = token.strip()
            if not token:
                continue
            name, token_role = _strip_role_suffix(token)
            role = token_role or default_role
            name = name.strip()
            if not name:
                continue
            if len(name) > 80:
                errors.append(f"作者姓名过长（最多 80 字）：{name[:20]}…")
                continue
            key = (name.lower(), role)
            if key in seen:
                continue
            seen.add(key)
            authors.append({"name": name, "role": role})
    return authors, errors


def _parse_tags(text: str) -> list[str]:
    parts = [p.strip() for p in _TAG_SPLIT_RE.split(text or "") if p.strip()]
    return normalize_tags(parts)


# ---------------------------------------------------------------------------
# 文件解析（xlsx / csv）
# ---------------------------------------------------------------------------
def _map_headers(cells: list[str]) -> tuple[dict[int, str], dict[int, str], list[str], dict[str, str]]:
    """返回 (列索引→字段, 列索引→原表头, 未映射表头, 字段→原表头)。同字段多列时保留第一列。"""
    field_by_col: dict[int, str] = {}
    label_by_col: dict[int, str] = {}
    ignored: list[str] = []
    matched: dict[str, str] = {}
    used: set[str] = set()
    for idx, raw in enumerate(cells):
        label = (raw or "").strip()
        if not label:
            continue
        field_name = COLUMN_ALIASES.get(_norm_header(label))
        if field_name and field_name not in used:
            field_by_col[idx] = field_name
            label_by_col[idx] = label
            used.add(field_name)
            matched[field_name] = label
        else:
            ignored.append(label)
    return field_by_col, label_by_col, ignored, matched


def _is_header_candidate(matched: dict[str, str]) -> bool:
    return "title" in matched or "isbn" in matched or len(matched) >= 2


def _detect_header(rows: list[tuple[int, list[str]]]):
    """在前 10 个非空行中找表头行（兼容标题行/说明行在前的情况）。"""
    for pos, (_row_no, cells) in enumerate(rows[:10]):
        field_by_col, label_by_col, ignored, matched = _map_headers(cells)
        if _is_header_candidate(matched):
            return pos, cells, field_by_col, label_by_col, ignored, matched
    raise AppError(
        422,
        "IMPORT_HEADER_ERROR",
        "未识别到有效表头：请使用导入模板，首行至少包含“书名”或“ISBN”列",
    )


def _read_xlsx_rows(data: bytes) -> list[tuple[int, list[str]]]:
    settings = get_settings()
    max_rows = int(settings.import_max_rows)
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - openpyxl 抛多种异常
        raise AppError(422, "IMPORT_PARSE_ERROR", "Excel 文件解析失败，请确认文件为有效的 .xlsx 格式") from exc
    try:
        sheets = list(wb.worksheets)
        # 优先使用非“说明”sheet；若文件把“填写说明”放在前面也能自动跳过。
        candidates = [ws for ws in sheets if "说明" not in (ws.title or "")] or sheets
        for ws in candidates:
            rows: list[tuple[int, list[str]]] = []
            try:
                for row_no, raw in enumerate(ws.iter_rows(values_only=True), start=1):
                    cells = [_cell_text(v) for v in raw]
                    while cells and cells[-1] == "":
                        cells.pop()
                    if not cells:
                        continue
                    rows.append((row_no, cells))
                    if len(rows) > max_rows + 20:
                        raise AppError(
                            422,
                            "IMPORT_TOO_MANY_ROWS",
                            f"一次最多导入 {max_rows} 行数据，请拆分文件后重试",
                        )
            except AppError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise AppError(422, "IMPORT_PARSE_ERROR", "Excel 文件内容解析失败，请检查文件是否损坏") from exc
            if rows:
                return rows
        return []
    finally:
        try:
            wb.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响结果
            pass


def _detect_csv_delimiter(text: str) -> str:
    best = ","
    best_score = 0
    for delim in (",", "\t", ";"):
        try:
            reader = csv.reader(io.StringIO(text), delimiter=delim)
            score = 0
            for idx, raw in enumerate(reader):
                if idx >= 5:
                    break
                mapped, *_ = _map_headers([_cell_text(c) for c in raw])
                score = max(score, len(mapped))
        except Exception:  # noqa: BLE001
            continue
        if score > best_score:
            best_score = score
            best = delim
    return best


def _decode_csv(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    raise AppError(
        422,
        "IMPORT_ENCODING_ERROR",
        "CSV 文件编码无法识别，请使用 UTF-8 或 GB18030 编码后重新上传",
    )


def _read_csv_rows(data: bytes) -> list[tuple[int, list[str]]]:
    settings = get_settings()
    max_rows = int(settings.import_max_rows)
    text = _decode_csv(data)
    if not text.strip():
        return []
    delimiter = _detect_csv_delimiter(text)
    rows: list[tuple[int, list[str]]] = []
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        for row_no, raw in enumerate(reader, start=1):
            cells = [_cell_text(c) for c in raw]
            while cells and cells[-1] == "":
                cells.pop()
            if not cells:
                continue
            rows.append((row_no, cells))
            if len(rows) > max_rows + 20:
                raise AppError(
                    422,
                    "IMPORT_TOO_MANY_ROWS",
                    f"一次最多导入 {max_rows} 行数据，请拆分文件后重试",
                )
    except AppError:
        raise
    except csv.Error as exc:
        raise AppError(422, "IMPORT_PARSE_ERROR", "CSV 文件解析失败，请检查文件内容") from exc
    return rows


def _parse_import_file(filename: str, data: bytes) -> dict:
    """解析上传文件，返回表头映射与数据行（不落库）。"""
    settings = get_settings()
    max_rows = int(settings.import_max_rows)
    ext = Path(filename or "").suffix.lower()
    if ext not in (".xlsx", ".csv"):
        raise AppError(
            422,
            "UNSUPPORTED_FILE_TYPE",
            "仅支持 .xlsx 或 .csv 文件；旧版 .xls 请先另存为 .xlsx 后重试",
        )
    if not data:
        raise AppError(422, "IMPORT_EMPTY_FILE", "文件为空，请选择要导入的文件")
    file_format = "xlsx" if ext == ".xlsx" else "csv"
    rows = _read_xlsx_rows(data) if file_format == "xlsx" else _read_csv_rows(data)
    if not rows:
        raise AppError(422, "IMPORT_EMPTY_FILE", "文件中没有可导入的表头与数据")
    header_pos, header_cells, field_by_col, label_by_col, ignored, matched = _detect_header(rows)
    if "title" not in matched and "isbn" not in matched:
        raise AppError(
            422,
            "IMPORT_HEADER_ERROR",
            "表头缺少“书名”或“ISBN”列，无法导入；请使用导入模板",
        )
    columns = [label for label in header_cells if (label or "").strip()]
    data_rows = rows[header_pos + 1 :]
    if len(data_rows) > max_rows:
        raise AppError(422, "IMPORT_TOO_MANY_ROWS", f"一次最多导入 {max_rows} 行数据，请拆分文件后重试")
    return {
        "format": file_format,
        "columns": columns,
        "header_cells": header_cells,
        "field_by_col": field_by_col,
        "label_by_col": label_by_col,
        "ignored_columns": ignored,
        "matched_columns": matched,
        "data_rows": data_rows,
    }


# ---------------------------------------------------------------------------
# 行校验
# ---------------------------------------------------------------------------
@dataclass
class _RowPlan:
    row_number: int
    raw: dict[str, str]
    isbn_raw: str = ""
    isbn13: str | None = None
    isbn10: str | None = None
    raw_isbn: str | None = None
    title: str = ""
    author_text: str = ""
    authors: list[dict] = field(default_factory=list)
    publisher: str = ""
    publish_date: str = ""
    edition_statement: str = ""
    category_raw: str = ""
    category_l1: str | None = None
    category_l2: str | None = None
    tags: list[str] = field(default_factory=list)
    shelf_level_code: str = ""
    shelf_order: int | None = None
    shelf_order_display: Any = None
    volume_label: str = ""
    copies: int = 1
    copies_display: Any = 1
    note: str = ""
    errors: list[str] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors


class _ValidationContext:
    """单次预览/提交内的验证缓存（只读查询）。"""

    def __init__(self, db: Session, default_shelf_code: str) -> None:
        self.db = db
        self.default_shelf_code = default_shelf_code
        self._levels: dict[str, bool] = {}
        self._categories: dict[str, tuple[str | None, str | None, str | None]] = {}

    def level_exists(self, code: str) -> bool:
        if code not in self._levels:
            self._levels[code] = self.db.scalar(select(ShelfLevel.id).where(ShelfLevel.code == code)) is not None
        return self._levels[code]

    def resolve_category(self, raw: str) -> tuple[str | None, str | None, str | None]:
        """返回 (category_l1, category_l2, 错误消息)。支持 “一级” / “一级/二级” / 唯一二级名。"""
        text = (raw or "").strip()
        if not text:
            return None, None, None
        if text in self._categories:
            return self._categories[text]
        result: tuple[str | None, str | None, str | None]
        parts = [p for p in _CATEGORY_SPLIT_RE.split(text) if p]
        if not parts or len(parts) > 2:
            result = (None, None, f"分类“{text}”格式不正确，请填写“一级分类”或“一级分类/二级分类”")
        elif len(parts) == 2:
            l1, l2 = parts
            root = self.db.scalar(select(Category).where(Category.name == l1, Category.parent_id.is_(None)))
            if root is None:
                result = (None, None, f"分类“{l1}”不存在，请填写已有分类（如“医院管理/医院运营”）")
            else:
                child = self.db.scalar(select(Category).where(Category.name == l2, Category.parent_id == root.id))
                if child is None:
                    result = (None, None, f"分类“{l2}”不属于“{l1}”，请检查分类填写")
                else:
                    result = (root.name, child.name, None)
        else:
            name = parts[0]
            root = self.db.scalar(select(Category).where(Category.name == name, Category.parent_id.is_(None)))
            if root is not None:
                result = (root.name, None, None)
            else:
                children = list(
                    self.db.scalars(
                        select(Category).where(Category.name == name, Category.parent_id.is_not(None))
                    ).all()
                )
                if len(children) == 1:
                    child = children[0]
                    parent = self.db.get(Category, child.parent_id) if child.parent_id else None
                    l1 = parent.name if parent is not None else None
                    result = (l1, child.name, None) if l1 else (None, None, f"分类“{name}”数据不完整，请填写“一级/二级”")
                elif len(children) > 1:
                    result = (None, None, f"分类“{name}”不唯一，请填写“一级分类/二级分类”")
                else:
                    result = (None, None, f"分类“{name}”不存在，请填写已有分类（如“医院管理/医院运营”）")
        self._categories[text] = result
        return result


def _resolve_default_shelf(db: Session, raw: str | None) -> str:
    code = _normalize_shelf_code(raw)
    if not code:
        return ""
    exists = db.scalar(select(ShelfLevel.id).where(ShelfLevel.code == code)) is not None
    if not exists:
        raise AppError(
            422,
            "VALIDATION_ERROR",
            f"默认层位 {code} 不存在，请重新选择",
            {"field": "default_shelf_code", "default_shelf_code": code},
        )
    return code


def _build_raw(cells: list[str], header_cells: list[str]) -> dict[str, str]:
    """原始字段（键为原表头）：供错误行下载/审计展示。"""
    raw: dict[str, str] = {}
    for idx, label in enumerate(header_cells):
        key = (label or "").strip()
        if not key:
            continue
        raw[key] = cells[idx] if idx < len(cells) else ""
    return raw


def _validate_row(
    ctx: _ValidationContext,
    row_number: int,
    cells: list[str],
    header_cells: list[str],
    field_by_col: dict[int, str],
) -> _RowPlan:
    values = {name: "" for name in _FIELDS}
    for idx, field_name in field_by_col.items():
        values[field_name] = cells[idx] if idx < len(cells) else ""
    plan = _RowPlan(row_number=row_number, raw=_build_raw(cells, header_cells))
    errors = plan.errors

    # ISBN / 书名
    plan.isbn_raw = values["isbn"].strip()
    plan.title = values["title"].strip()
    if plan.isbn_raw:
        validation = validate_isbn(plan.isbn_raw)
        if not validation.valid or not validation.isbn13:
            errors.append(validation.error_message or "ISBN 无效")
        else:
            plan.isbn13 = validation.isbn13
            plan.isbn10 = validation.isbn10
            plan.raw_isbn = validation.raw_isbn or plan.isbn_raw
    elif not plan.title:
        errors.append("ISBN 或 书名 至少填写一项")
    if len(plan.title) > 500:
        errors.append("书名过长（最多 500 字）")

    # 作者
    plan.author_text = values["authors"].strip()
    plan.authors, author_errors = _parse_authors(plan.author_text)
    errors.extend(author_errors)

    # 出版信息
    plan.publisher = values["publisher"].strip()
    if len(plan.publisher) > 200:
        errors.append("出版社过长（最多 200 字）")
    plan.publish_date = values["publish_date"].strip()
    if len(plan.publish_date) > 32:
        errors.append("出版日期过长（最多 32 字）")
    plan.edition_statement = values["edition_statement"].strip()
    if len(plan.edition_statement) > 120:
        errors.append("版次过长（最多 120 字）")

    # 架位：行内 > 默认层位
    row_shelf = values["shelf_level_code"].strip()
    effective_shelf = _normalize_shelf_code(row_shelf) or ctx.default_shelf_code
    plan.shelf_level_code = effective_shelf
    if not effective_shelf:
        errors.append("未填写架位，请填写“架位”列或选择默认层位")
    elif not ctx.level_exists(effective_shelf):
        shown = row_shelf or effective_shelf
        errors.append(f"架位 {shown} 不存在，请填写已有层位（如 A01）")

    # 层内顺序（可选，1-based）
    order_raw = values["shelf_order"].strip()
    if order_raw:
        order = _parse_int(order_raw)
        if order is None:
            plan.shelf_order_display = order_raw
            errors.append("层内顺序必须为大于等于 1 的整数")
        elif order < 1:
            plan.shelf_order = order
            plan.shelf_order_display = order
            errors.append("层内顺序必须从 1 开始（1-based）")
        else:
            plan.shelf_order = order
            plan.shelf_order_display = order
    else:
        plan.shelf_order = None
        plan.shelf_order_display = None

    # 分册标签
    plan.volume_label = values["volume_label"].strip()
    if len(plan.volume_label) > 64:
        errors.append("分册标签过长（最多 64 字）")

    # 复本数量（默认 1，范围 1–50）
    copies_raw = values["copies"].strip()
    if not copies_raw:
        plan.copies = 1
        plan.copies_display = 1
    else:
        copies_value = _parse_int(copies_raw)
        if copies_value is None:
            plan.copies = 1
            plan.copies_display = copies_raw
            errors.append("复本数量必须为 1–50 的整数")
        else:
            plan.copies_display = copies_value
            if copies_value < 1 or copies_value > 50:
                plan.copies = 1
                errors.append("复本数量必须在 1–50 之间")
            else:
                plan.copies = copies_value
    plan.note = values["note"].strip()

    # 分类（未知分类 → 错误行，避免脏数据）
    plan.category_raw = values["category"].strip()
    if plan.category_raw:
        l1, l2, category_error = ctx.resolve_category(plan.category_raw)
        if category_error:
            errors.append(category_error)
        else:
            plan.category_l1, plan.category_l2 = l1, l2
    plan.tags = _parse_tags(values["tags"])

    return plan


def _error_entry(plan: _RowPlan, message: str | None = None) -> dict:
    messages = [message] if message is not None else list(plan.errors)
    return {
        "row_number": plan.row_number,
        "isbn": plan.isbn_raw,
        "title": plan.title,
        "shelf_level_code": plan.shelf_level_code or "",
        "message": "；".join(messages),
        "messages": messages,
        "raw": dict(plan.raw),
    }


def _preview_row(plan: _RowPlan, row_kind: str) -> dict:
    return {
        "row_number": plan.row_number,
        "row_kind": row_kind,
        "isbn": plan.isbn_raw,
        "isbn13": plan.isbn13,
        "isbn10": plan.isbn10,
        "title": plan.title,
        "authors": [dict(a) for a in plan.authors],
        "authors_text": plan.author_text,
        "publisher": plan.publisher,
        "publish_date": plan.publish_date,
        "edition_statement": plan.edition_statement,
        "category": plan.category_raw,
        "category_l1": plan.category_l1,
        "category_l2": plan.category_l2,
        "tags": list(plan.tags),
        "shelf_level_code": plan.shelf_level_code,
        "shelf_order": plan.shelf_order_display,
        "volume_label": plan.volume_label,
        "copies": plan.copies_display,
        "note": plan.note,
        "errors": list(plan.errors),
    }


# ---------------------------------------------------------------------------
# 预览
# ---------------------------------------------------------------------------
def preview_import(
    db: Session,
    filename: str,
    data: bytes,
    *,
    default_shelf_code: str | None = None,
) -> dict:
    """解析 + 校验，只读不落库。"""
    default_code = _resolve_default_shelf(db, default_shelf_code)
    parsed = _parse_import_file(filename, data)
    ctx = _ValidationContext(db, default_code)
    plans = [
        _validate_row(ctx, row_no, cells, parsed["header_cells"], parsed["field_by_col"])
        for row_no, cells in parsed["data_rows"]
    ]

    # 已有 ISBN 集合（用于预览时区分“新建书目”与“追加复本”；不写库）
    isbns = [p.isbn13 for p in plans if p.isbn13]
    existing_isbns: set[str] = set()
    if isbns:
        existing_isbns = {
            value
            for value in db.scalars(
                select(Edition.isbn13).where(Edition.isbn13.in_(isbns), Edition.deleted_at.is_(None))
            ).all()
            if value
        }
    known_isbns = set(existing_isbns)

    rows: list[dict] = []
    errors: list[dict] = []
    new_isbn_rows = existing_isbn_rows = manual_rows = 0
    total_copies = 0
    for plan in plans:
        if not plan.valid:
            rows.append(_preview_row(plan, "invalid"))
            errors.append(_error_entry(plan))
            continue
        if plan.isbn13:
            if plan.isbn13 in known_isbns:
                row_kind = "existing_isbn"
                existing_isbn_rows += 1
            else:
                row_kind = "new_isbn"
                new_isbn_rows += 1
                known_isbns.add(plan.isbn13)
        else:
            row_kind = "manual"
            manual_rows += 1
        total_copies += plan.copies
        rows.append(_preview_row(plan, row_kind))

    budget_available = bool(is_lookup_budget_available(db))
    summary = {
        "total_rows": len(plans),
        "valid_rows": len(plans) - len(errors),
        "error_count": len(errors),
        "new_isbn_rows": new_isbn_rows,
        "existing_isbn_rows": existing_isbn_rows,
        "manual_rows": manual_rows,
        "total_copies": total_copies,
        "lookup_jobs_estimated": new_isbn_rows if budget_available else 0,
        "budget_paused": not budget_available,
        "default_shelf_code": default_code or None,
        "file_format": parsed["format"],
        "matched_columns": dict(parsed["matched_columns"]),
        "ignored_columns": list(parsed["ignored_columns"]),
    }
    return {
        "filename": filename,
        "format": parsed["format"],
        "default_shelf_code": default_code or None,
        "total_rows": len(plans),
        "valid_rows": len(plans) - len(errors),
        "error_count": len(errors),
        "columns": list(parsed["columns"]),
        "rows": rows,
        "errors": errors,
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# 提交：落库辅助
# ---------------------------------------------------------------------------
def _find_existing_edition(db: Session, isbn13: str) -> Edition | None:
    """同 ISBN 多书目时按与扫码一致的优先级选一本追复本（在架优先/已卖出/有查询/已完善/最新）。"""
    editions = list(
        db.scalars(
            select(Edition)
            .where(Edition.isbn13 == isbn13, Edition.deleted_at.is_(None))
            .options(selectinload(Edition.copies))
            .order_by(Edition.id)
        ).all()
    )
    if not editions:
        return None

    def score(edition: Edition):
        copies = list(edition.copies or [])
        on_shelf = sum(1 for c in copies if c.status == COPY_ON_SHELF)
        sold = sum(1 for c in copies if c.status == COPY_SOLD)
        return (
            1 if on_shelf > 0 else 0,
            1 if sold > 0 else 0,
            1 if edition.last_fetched_at is not None else 0,
            1 if edition.info_status == INFO_COMPLETE else 0,
            edition.id,
        )

    return max(editions, key=score)


def _renumber_level(db: Session, ordered: list[Copy]) -> None:
    """两阶段重排层内序号为连续 1..N（先负值占位，避免唯一索引冲突）。"""
    if not ordered:
        return
    for idx, copy in enumerate(ordered, start=1):
        copy.shelf_order = -idx
    db.flush()
    for idx, copy in enumerate(ordered, start=1):
        copy.shelf_order = idx
    db.flush()


def _place_copies(
    db: Session,
    user: User,
    edition: Edition,
    level_code: str,
    copies_count: int,
    shelf_order: int | None,
    volume_label: str | None,
) -> tuple[list[int], list[int]]:
    """在指定层位创建 copies_count 册复本，并保持该层在架序号连续 1..N。

    - shelf_order 为 None：追加到末尾；
    - shelf_order 填写：1-based 插入位置，超出当前册数则夹取到末尾；
    - 追加 / 末尾插入且原层序号已连续（1..N）时直接续号，不加载整层（2000 行追加性能友好）；
      否则加载整层并两阶段重排，保证 1..N 连续。
    返回 (新复本 id 列表, 对应最终层内序号列表)。
    """
    now = utcnow()

    def _make_copies() -> list[Copy]:
        return [
            Copy(
                edition_id=edition.id,
                volume_label=volume_label or None,
                status=COPY_ON_SHELF,
                shelf_level_code=level_code,
                shelf_order=None,
                acquired_at=now,
                created_by=user.id,
                client_uuid=f"import-{uuid4().hex}",
            )
            for _ in range(copies_count)
        ]

    # 只读统计（不加载整层）：count 与 max 相等视为该层序号连续（1..N）。
    count_raw, max_raw = db.execute(
        select(func.count(Copy.id), func.max(Copy.shelf_order)).where(
            Copy.shelf_level_code == level_code, Copy.status == COPY_ON_SHELF
        )
    ).one()
    n_existing = int(count_raw or 0)
    max_order = int(max_raw or 0)
    contiguous = max_order == n_existing

    new_copies = _make_copies()
    if shelf_order is None:
        append_fast = contiguous
    else:
        append_fast = min(max(int(shelf_order) - 1, 0), n_existing) == n_existing and contiguous

    if append_fast:
        # 直接续号：新复本按 max_order+1.. 落位，不需要触碰已有行。
        for offset, copy in enumerate(new_copies, start=max_order + 1):
            copy.shelf_order = offset
        db.add_all(new_copies)
        db.flush()
        return [copy.id for copy in new_copies], [int(copy.shelf_order) for copy in new_copies]

    existing = list(
        db.scalars(
            select(Copy)
            .where(Copy.shelf_level_code == level_code, Copy.status == COPY_ON_SHELF)
            .order_by(Copy.shelf_order, Copy.id)
        ).all()
    )
    n_existing = len(existing)
    ordered: list[Copy]
    if shelf_order is None:
        ordered = existing + new_copies
    else:
        insert_idx = min(max(int(shelf_order) - 1, 0), n_existing)
        ordered = existing[:insert_idx] + new_copies + existing[insert_idx:]
    db.add_all(new_copies)
    db.flush()
    _renumber_level(db, ordered)

    orders_by_id = {copy.id: copy.shelf_order for copy in ordered}
    copy_ids = [copy.id for copy in new_copies]
    orders = [int(orders_by_id[cid]) for cid in copy_ids if orders_by_id.get(cid) is not None]
    return copy_ids, orders


def _apply_new_metadata_fields(
    db: Session,
    edition: Edition,
    plan: _RowPlan,
    category_id: int | None,
) -> list[str]:
    """把导入行提供的书目资料写入新建书目，并返回人工锁定字段（manual_fields）。"""
    manual: list[str] = []
    if plan.title:
        manual.append("title")
    if plan.publisher:
        edition.publisher = plan.publisher
        manual.append("publisher")
    if plan.publish_date:
        edition.publish_date = plan.publish_date
        manual.append("publish_date")
    if plan.edition_statement:
        edition.edition_statement = plan.edition_statement
        manual.append("edition_statement")
    if plan.authors:
        _set_authors(db, edition, plan.authors)
        if get_authors(edition):
            manual.append("authors")
    if category_id is not None:
        edition.category_id = category_id
        manual.append("category_l1")
        if plan.category_l2:
            manual.append("category_l2")
    if plan.tags:
        names = _set_tags(db, edition, plan.tags, source="manual")
        if names:
            manual.append("tags")
    return sorted(set(manual))


def _create_isbn_edition(db: Session, plan: _RowPlan, category_id: int | None) -> Edition:
    edition = Edition(
        isbn13=plan.isbn13,
        isbn10=plan.isbn10,
        raw_isbn=plan.raw_isbn or plan.isbn13,
        title=plan.title or None,
        language="zh-CN",
        # 977 期刊条码不自动联网查询 → 待补充；图书 ISBN 进入查询中
        info_status=INFO_PENDING if is_serial_barcode(plan.isbn13) else INFO_QUERYING,
        auto_filled=False,
    )
    db.add(edition)
    db.flush()
    edition.manual_fields_json = _apply_new_metadata_fields(db, edition, plan, category_id)
    _update_missing(edition)
    edition.version = 1
    db.flush()
    return edition


def _create_manual_import_edition(db: Session, plan: _RowPlan, category_id: int | None) -> Edition:
    """无 ISBN 手动入库：沿用 create_manual_edition 规则（manual_fields、core 齐全 complete，否则 pending）。"""
    edition = Edition(
        isbn13=None,
        isbn10=None,
        raw_isbn=None,
        title=plan.title,
        language="zh-CN",
        info_status=INFO_PENDING,
        auto_filled=False,
    )
    db.add(edition)
    db.flush()
    manual = _apply_new_metadata_fields(db, edition, plan, category_id)
    # 与 create_manual_edition 对齐：标题必填；语言默认 zh-CN 也记为人工字段（API 手动入库同样包含 language）。
    edition.manual_fields_json = sorted(set(manual + ["title", "language"]))
    _update_missing(edition)
    edition.info_status = _derive_status_after_manual(edition)
    edition.version = 1
    db.flush()
    return edition


def _commit_row(
    db: Session,
    user: User,
    plan: _RowPlan,
    filename: str,
    request_id: str | None,
) -> dict:
    """落库一行（不 commit；由调用方逐行提交）。返回 {result, info}。"""
    level_code = plan.shelf_level_code
    if db.scalar(select(ShelfLevel.id).where(ShelfLevel.code == level_code)) is None:
        raise AppError(422, "VALIDATION_ERROR", f"架位 {level_code} 不存在，请重新选择层位")

    category_id: int | None = None
    if plan.category_l1:
        # 事务内重新校验分类（同时得到 category_id；校验阶段已确认存在）
        category_id = _resolve_category(db, plan.category_l1, plan.category_l2)

    job_id: int | None = None
    job_created = False
    budget_paused = False
    serial_barcode = False
    if plan.isbn13:
        existing = _find_existing_edition(db, plan.isbn13)
        if existing is not None:
            edition = existing
            action = "appended_copies"
            serial_barcode = is_serial_barcode(plan.isbn13)
        else:
            edition = _create_isbn_edition(db, plan, category_id)
            action = "created"
            serial_barcode = is_serial_barcode(plan.isbn13)
            if serial_barcode:
                # 期刊/杂志条码（977）：入库待补充，不创建 AI 查询任务
                edition.info_status = INFO_PENDING
                _update_missing(edition)
                db.flush()
            else:
                job, job_created, budget_paused = enqueue_lookup_job(db, edition, created_by=user.id)
                if job_created and job is not None:
                    job_id = job.id
                if budget_paused:
                    # 预算暂停：不建查询任务，标为待补充并记录（与扫码入库一致）
                    edition.info_status = INFO_PENDING
                    edition.version = int(edition.version or 1) + 1
                    _update_missing(edition)
                    db.flush()
    else:
        edition = _create_manual_import_edition(db, plan, category_id)
        action = "manual_created"

    copy_ids, shelf_orders = _place_copies(
        db,
        user,
        edition,
        level_code,
        plan.copies,
        plan.shelf_order,
        plan.volume_label or None,
    )

    title = edition.title or plan.title or ""
    after: dict[str, Any] = {
        "edition_id": edition.id,
        "row": plan.row_number,
        "action": action,
        "title": title,
        "isbn": plan.isbn_raw,
        "isbn13": plan.isbn13,
        "copy_ids": copy_ids,
        "copies": plan.copies,
        "shelf_level_code": level_code,
        "shelf_orders": shelf_orders,
        "volume_label": plan.volume_label or None,
        "note": plan.note or None,
        "filename": filename,
    }
    if action != "appended_copies":
        after["manual"] = action == "manual_created"
        after["info_status"] = edition.info_status
        after["manual_fields"] = list(edition.manual_fields_json or [])
    if action == "created":
        after["lookup_job_id"] = job_id
        after["budget_paused"] = bool(budget_paused)
        after["serial_barcode"] = bool(serial_barcode)
        after["lookup_skipped"] = bool(serial_barcode)

    record_audit(
        db,
        user.id,
        "edition.import",
        "edition",
        edition.id,
        after=after,
        request_id=request_id,
    )

    if action == "created":
        message = f"已新建书目并入库 {plan.copies} 册"
    elif action == "appended_copies":
        message = f"已追加复本 {plan.copies} 册"
    else:
        message = f"已手动入库（无 ISBN）{plan.copies} 册"
    if serial_barcode and action == "created":
        message += "；期刊/杂志条码（977）不自动联网查询，请手动完善资料"
    elif budget_paused:
        message += "；建库预算已用完，资料查询暂缓（已标记为待补充）"

    result = {
        "row_number": plan.row_number,
        "action": action,
        "edition_id": edition.id,
        "isbn": plan.isbn_raw,
        "isbn13": plan.isbn13,
        "title": title,
        "copy_ids": copy_ids,
        "copies": plan.copies,
        "shelf_level_code": level_code,
        "shelf_order_start": shelf_orders[0] if shelf_orders else None,
        "shelf_orders": shelf_orders,
        "volume_label": plan.volume_label or None,
        "lookup_job_id": job_id,
        "budget_paused": bool(budget_paused),
        "serial_barcode": bool(serial_barcode),
        "lookup_skipped": bool(serial_barcode),
        "note": plan.note or None,
        "message": message,
    }
    info = {
        "action": action,
        "edition_id": edition.id,
        "copies": plan.copies,
        "job_created": bool(job_created and job_id is not None),
        "budget_paused": bool(budget_paused),
        "serial_barcode": bool(serial_barcode),
    }
    return {"result": result, "info": info}


# ---------------------------------------------------------------------------
# 提交
# ---------------------------------------------------------------------------
def commit_import(
    db: Session,
    user: User,
    filename: str,
    data: bytes,
    *,
    default_shelf_code: str | None = None,
    request_id: str | None = None,
) -> dict:
    """校验并逐行落库；错误行跳过并返回（供前端下载错误 CSV）。"""
    default_code = _resolve_default_shelf(db, default_shelf_code)
    parsed = _parse_import_file(filename, data)
    ctx = _ValidationContext(db, default_code)
    plans = [
        _validate_row(ctx, row_no, cells, parsed["header_cells"], parsed["field_by_col"])
        for row_no, cells in parsed["data_rows"]
    ]

    errors: list[dict] = []
    valid_plans: list[_RowPlan] = []
    for plan in plans:
        if plan.valid:
            valid_plans.append(plan)
        else:
            errors.append(_error_entry(plan))

    results: list[dict] = []
    created_editions = added_copies = manual_editions = lookup_jobs_queued = 0
    existing_edition_rows = budget_paused_rows = 0
    appended_copies = created_edition_copies = manual_copies = 0
    edition_ids: list[int] = []

    with _IMPORT_LOCK:
        for plan in valid_plans:
            try:
                outcome = _commit_row(db, user, plan, filename, request_id)
                db.commit()
            except AppError as exc:
                db.rollback()
                errors.append(_error_entry(plan, exc.message or "该行导入失败"))
                continue
            except Exception:  # noqa: BLE001 - 单行意外失败不拖垮整批，回滚该行
                db.rollback()
                logger.exception("import commit row failed filename=%s row=%s", filename, plan.row_number)
                errors.append(_error_entry(plan, "该行写入失败，请稍后重试或联系管理员"))
                continue

            result = outcome["result"]
            info = outcome["info"]
            results.append(result)
            action = info["action"]
            copies = int(info["copies"] or 0)
            added_copies += copies
            if action == "created":
                created_editions += 1
                created_edition_copies += copies
            elif action == "appended_copies":
                existing_edition_rows += 1
                appended_copies += copies
            else:
                manual_editions += 1
                manual_copies += copies
            if info["job_created"]:
                lookup_jobs_queued += 1
            if info["budget_paused"]:
                budget_paused_rows += 1
            if info["edition_id"] not in edition_ids:
                edition_ids.append(int(info["edition_id"]))

        errors.sort(key=lambda item: item["row_number"])
        results.sort(key=lambda item: item["row_number"])
        total_rows = len(plans)
        summary = {
            "total_rows": total_rows,
            "success_rows": len(results),
            "error_count": len(errors),
            "created_editions": created_editions,
            "added_copies": added_copies,
            "manual_editions": manual_editions,
            "lookup_jobs_queued": lookup_jobs_queued,
            "existing_edition_rows": existing_edition_rows,
            "budget_paused_rows": budget_paused_rows,
            # 口径补充：added_copies = 本次新增实体册总数（新书目/追加复本/手动入库之和）
            "appended_copies": appended_copies,
            "created_edition_copies": created_edition_copies,
            "manual_copies": manual_copies,
            "default_shelf_code": default_code or None,
            "file_format": parsed["format"],
        }
        after: dict[str, Any] = {
            **summary,
            "summary": dict(summary),
            "filename": filename,
            "edition_ids": edition_ids,
            "error_count": len(errors),
            "error_rows": [item["row_number"] for item in errors[:200]],
            "errors": [
                {"row_number": item["row_number"], "message": item["message"]} for item in errors[:50]
            ],
            "notes": [item["note"] for item in results if item.get("note")][:50],
        }
        record_audit(db, user.id, "import.commit", "import", None, after=after, request_id=request_id)
        db.commit()

    return {"summary": summary, "results": results, "errors": errors}


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
def _export_row(item: dict, edition: Edition, copies: list[Copy]) -> dict[str, Any]:
    on_shelf = sorted(
        [c for c in copies if c.status == COPY_ON_SHELF],
        key=lambda c: (c.shelf_level_code or "", c.shelf_order or 0, c.id),
    )
    first = on_shelf[0] if on_shelf else None
    # 分册标签按复本录入顺序（id）去重展示，便于与导入顺序对应。
    labels: list[str] = []
    for copy in copies:
        label = (copy.volume_label or "").strip()
        if label and label not in labels:
            labels.append(label)

    l1 = item.get("category_l1")
    l2 = item.get("category_l2")
    category = f"{l1}/{l2}" if l1 and l2 else (l1 or l2 or "")
    status_key = str(item.get("status_summary") or "")
    ebook_key = str(edition.ebook_status or item.get("ebook_status") or "missing")
    if copies:
        on_shelf_count = sum(1 for c in copies if c.status == COPY_ON_SHELF)
        sold_count = sum(1 for c in copies if c.status == COPY_SOLD)
        copy_count = len(copies)
    else:
        on_shelf_count = int(item.get("on_shelf_count") or 0)
        sold_count = int(item.get("sold_count") or 0)
        copy_count = int(item.get("copy_count") or 0)

    return {
        "书名": item.get("title") or "",
        "副标题": item.get("subtitle") or "",
        "作者": _format_authors(item.get("authors") or []),
        "ISBN": item.get("isbn13") or "",
        "版次": item.get("edition_statement") or "",
        "出版社": item.get("publisher") or "",
        "出版日期": item.get("publish_date") or "",
        "装帧": edition.binding or "",
        "页数": edition.pages or "",
        "定价": edition.price or "",
        "分类": category,
        "标签": "、".join(item.get("tags") or []),
        "架位": (first.shelf_level_code or "") if first is not None else "",
        "层内顺序": first.shelf_order if (first is not None and first.shelf_order is not None) else "",
        "收藏状态": _COPY_STATUS_CN.get(status_key, status_key),
        "重点": "是" if item.get("key_flag") else "否",
        "电子版状态": _EBOOK_STATUS_CN.get(ebook_key, ebook_key),
        "复本总数": copy_count,
        "在架册数": on_shelf_count,
        "已卖出册数": sold_count,
        "分册标签": "；".join(labels),
        "最近更新时间": _bj_time(item.get("updated_at") or edition.updated_at),
    }


def _collect_export_rows(db: Session, params: dict) -> list[dict[str, Any]]:
    """复用 list_editions 的筛选与排序，分页取全量后补齐导出所需字段。"""
    base = {key: params.get(key) for key in ("q", "filter", "status", "category_l1", "shelf", "key_flag", "has_ebook")}
    items: list[dict] = []
    page = 1
    while page <= 1000:
        page_result = list_editions(db, {**base, "page": page, "page_size": 100})
        batch = list(page_result.get("items") or [])
        if not batch:
            break
        items.extend(batch)
        total = int(page_result.get("total") or 0)
        if len(items) >= total:
            break
        page += 1
    if not items:
        return []

    ids = [int(item["id"]) for item in items]
    editions: dict[int, Edition] = {}
    copies_by_edition: dict[int, list[Copy]] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        for edition in db.scalars(select(Edition).where(Edition.id.in_(chunk))).all():
            editions[edition.id] = edition
        for copy in db.scalars(select(Copy).where(Copy.edition_id.in_(chunk)).order_by(Copy.id)).all():
            copies_by_edition.setdefault(copy.edition_id, []).append(copy)

    rows: list[dict[str, Any]] = []
    for item in items:
        edition = editions.get(int(item["id"]))
        if edition is None:
            continue
        rows.append(_export_row(item, edition, copies_by_edition.get(edition.id, [])))
    return rows


def _export_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(EXPORT_HEADERS)
    for row in rows:
        writer.writerow(["" if row.get(header) is None else row.get(header) for header in EXPORT_HEADERS])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def _export_xlsx_bytes(rows: list[dict[str, Any]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "藏书清单"
    header_fill = PatternFill("solid", fgColor="E9F5EF")
    header_font = Font(bold=True, color="171B19")
    for col_idx, header in enumerate(EXPORT_HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for row_idx, row in enumerate(rows, start=2):
        for col_idx, header in enumerate(EXPORT_HEADERS, start=1):
            value = row.get(header)
            if value == "":
                value = None
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            # 防止以 “=” 开头的用户文本被 Excel 当公式执行
            if isinstance(value, str) and value.startswith("="):
                cell.data_type = "s"
    for idx, width in enumerate(EXPORT_WIDTHS, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(EXPORT_HEADERS))}{len(rows) + 1}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_file(db: Session, params: dict) -> dict:
    """导出藏书清单，返回 {data, media_type, filename_ascii, filename_cn}。"""
    fmt = str(params.get("format") or "xlsx").strip().lower()
    if fmt not in ("xlsx", "csv"):
        raise AppError(
            422,
            "VALIDATION_ERROR",
            "导出格式仅支持 xlsx 或 csv",
            {"field": "format", "format": fmt},
        )
    rows = _collect_export_rows(db, params)
    date_str = _bj_now().strftime("%Y%m%d")
    if fmt == "csv":
        return {
            "data": _export_csv_bytes(rows),
            "media_type": "text/csv; charset=utf-8",
            "filename_ascii": f"yijiashu-export-{date_str}.csv",
            "filename_cn": f"一架书-藏书清单-{date_str}.csv",
        }
    return {
        "data": _export_xlsx_bytes(rows),
        "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "filename_ascii": f"yijiashu-export-{date_str}.xlsx",
        "filename_cn": f"一架书-藏书清单-{date_str}.xlsx",
    }


# ---------------------------------------------------------------------------
# 导入模板
# ---------------------------------------------------------------------------
_GUIDE_RULES: tuple[str, ...] = (
    "在「导入模板」sheet 填写数据：第 1 行为表头，请勿修改或删除；数据从第 2 行开始，空行会自动忽略。",
    "每行至少填写“ISBN”或“书名”之一；文件按行从上到下依次处理。",
    "ISBN 支持 10 位或 13 位（可带连字符/空格）。已有同 ISBN：追加复本，不覆盖已有资料；新 ISBN：新建书目（状态“查询中”）并入队资料查询任务；建库预算用完时改为“待补充”，不建任务。",
    "无 ISBN 但有书名：按手动无 ISBN 入库处理，不创建查询任务；核心字段（书名、作者、出版社、出版日期、版次）齐全则“已完善”，否则“待补充”。",
    "架位：优先使用行内“架位”，未填时使用导入时选择的默认层位；层位必须已存在（如 A01–E05）。",
    "复本数量：1–50 的整数，默认 1；多行重复 ISBN 与复本数量均会保留，不会静默去重。",
    "层内顺序：可选，1-based；填写时插入该层指定位置并重排（超出当前册数则放到末尾）；不填则追加到该层末尾。",
    "分册标签：写入该行创建的每一册复本；不同分册请拆成多行填写。",
    "分类：填写已有分类，如“医院管理”或“医院管理/医院运营”；未知分类会导致该行失败。",
    "标签：多个用“、”或“,”分隔，最多 8 个、每个不超过 20 字；作者：多个用“、”或“,”分隔，也可写成“张三 主编；李四 著”。",
    "备注：仅显示在导入结果与操作记录中，不写入书目资料。",
    "错误行不会落库：导入结果会返回错误行（含行号、原值、错误原因），可下载错误 CSV 修正后重新导入。",
    "限制：单个文件 ≤5MB、≤2000 行；支持 .xlsx 与 .csv（CSV 请使用 UTF-8 或 GB18030 编码）。",
)

_TEMPLATE_GUIDE: tuple[tuple[str, str, str, str], ...] = (
    ("ISBN", "与书名至少填一项", "10 位或 13 位 ISBN（978/979，可带连字符/空格），也支持 977 开头的期刊/杂志条码；已有同条码 → 追加复本；新 ISBN → 新建书目并自动查询资料；977 期刊条码新建书目但不自动查询，请手动完善资料。用 Excel 填写时建议将 ISBN 列设为文本格式，避免前导 0 丢失。", "9787117363310（仅示例）"),
    ("书名", "与 ISBN 至少填一项", "无 ISBN 时必填，按手动无 ISBN 入库（不联网查询）；有 ISBN 时可选填。", "医院评审实务（示例）"),
    ("作者", "选填", "多位作者用“、”或“,”分隔；也可写角色，如“张三 主编；李四 著”。", "张三 主编；李四 著"),
    ("出版社", "选填", "新建书目时写入；已有 ISBN 追加复本时不覆盖原资料。", "示例出版社"),
    ("出版日期", "选填", "建议 YYYY-MM 或 YYYY-MM-DD。", "2024-06"),
    ("版次", "选填", "如：第1版。", "第1版"),
    ("架位", "选填*", "未填时使用导入时选择的默认层位；必须为已有层位（如 A01）。", "A01"),
    ("层内顺序", "选填", "1-based；填写则插入该层指定位置并重排，不填则追加到末尾；超出当前册数则放到末尾。", "1"),
    ("分册标签", "选填", "写入该行创建的每一册复本，如：上册。", "上册"),
    ("复本数量", "选填", "1–50 的整数，默认 1。", "2"),
    ("备注", "选填", "仅进入导入结果与操作记录，不写入书目资料。", "示例行，请勿直接导入"),
    ("分类", "选填", "已有分类：“一级分类”或“一级分类/二级分类”；未知分类该行失败。", "医院管理/医院运营"),
    ("标签", "选填", "多个用“、”或“,”分隔，最多 8 个、每个不超过 20 字。", "医院评审、绩效管理"),
)

_TEMPLATE_EXAMPLE: tuple[str, ...] = (
    "9787117363310",
    "医院评审实务（示例）",
    "张三 主编；李四 著",
    "示例出版社",
    "2024-06",
    "第1版",
    "A01",
    "1",
    "",
    "2",
    "示例行，请勿直接导入",
    "医院管理/医院运营",
    "医院评审、绩效管理",
)


def build_template_xlsx() -> bytes:
    """生成导入模板：sheet「导入模板」仅表头；sheet「填写说明」含规则、列说明与示例行。"""
    wb = Workbook()
    header_fill = PatternFill("solid", fgColor="E9F5EF")
    header_font = Font(bold=True, color="171B19")

    ws = wb.active
    ws.title = TEMPLATE_DATA_SHEET
    for col_idx, label in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=label)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
    for idx, width in enumerate([18, 28, 22, 22, 12, 10, 10, 10, 12, 10, 26, 22, 22], start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.row_dimensions[1].height = 24
    ws.freeze_panes = "A2"
    # 复本数量 J 列：1–50 整数（提示用；后端仍会严格校验）
    validation = DataValidation(
        type="whole",
        operator="between",
        formula1="1",
        formula2="50",
        allow_blank=True,
        showErrorMessage=True,
        errorTitle="复本数量",
        error="复本数量应为 1–50 的整数",
    )
    ws.add_data_validation(validation)
    validation.add("J2:J2001")

    guide = wb.create_sheet(TEMPLATE_GUIDE_SHEET)
    guide.column_dimensions["A"].width = 16
    guide.column_dimensions["B"].width = 30
    guide.column_dimensions["C"].width = 72
    guide.column_dimensions["D"].width = 30
    for col in range(5, 14):
        guide.column_dimensions[get_column_letter(col)].width = 12

    guide["A1"] = "「一架书」导入模板 · 填写说明"
    guide["A1"].font = Font(bold=True, size=15, color="171B19")
    guide.merge_cells("A1:D1")

    row = 3
    for idx, text in enumerate(_GUIDE_RULES, start=1):
        guide.cell(row=row, column=1, value=f"{idx}.").font = Font(bold=True)
        cell = guide.cell(row=row, column=2, value=text)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        guide.merge_cells(start_row=row, start_column=2, end_row=row, end_column=4)
        guide.row_dimensions[row].height = 34
        row += 1

    row += 1
    guide.cell(row=row, column=1, value="列说明").font = Font(bold=True, size=12)
    row += 1
    for col, text in enumerate(("列名", "是否必填", "填写说明", "示例"), start=1):
        cell = guide.cell(row=row, column=col, value=text)
        cell.font = header_font
        cell.fill = header_fill
    row += 1
    for name, required, desc, example in _TEMPLATE_GUIDE:
        guide.cell(row=row, column=1, value=name)
        guide.cell(row=row, column=2, value=required)
        guide.cell(row=row, column=3, value=desc).alignment = Alignment(wrap_text=True, vertical="top")
        guide.cell(row=row, column=4, value=example).alignment = Alignment(wrap_text=True, vertical="top")
        guide.row_dimensions[row].height = 30
        row += 1

    row += 1
    guide.cell(row=row, column=1, value="示例行（仅用于说明，请勿直接导入）").font = Font(bold=True, size=12)
    row += 1
    example_header_row = row
    for col, label in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = guide.cell(row=row, column=col, value=label)
        cell.font = header_font
        cell.fill = header_fill
    row += 1
    for col, value in enumerate(_TEMPLATE_EXAMPLE, start=1):
        guide.cell(row=row, column=col, value=value)
    row += 2
    note = (
        "说明：示例中的 ISBN 9787117363310 仅用于演示填写格式，请勿把示例行直接作为数据导入；"
        "正式数据请在「导入模板」sheet 第 2 行起填写。"
    )
    guide.cell(row=row, column=1, value=note).alignment = Alignment(wrap_text=True, vertical="top")
    guide.merge_cells(start_row=row, start_column=1, end_row=row, end_column=4)
    guide.row_dimensions[row].height = 32
    # 示例表头行冻结（便于对照列名）
    guide.freeze_panes = guide.cell(row=example_header_row + 1, column=1).coordinate

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
