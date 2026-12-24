"""ISBN / EAN-13 / 期刊条码校验与归一化（设计方案 5.5.2 + V1.1 杂志支持）。

规则：
- 接受图书条码 978 / 979 开头的 EAN-13，以及期刊/杂志条码 977 开头的 EAN-13（ISSN 条码），
  统一校验 EAN-13 校验位；
- 977 期刊条码存入 `isbn13` 字段（长度 13，便于查重/展示），不转换 ISBN-10（isbn10=None）；
  业务层通过 `is_serial_barcode()` 识别，且不会为 977 自动创建 AI 资料查询任务；
- ISBN-10 可转换为 ISBN-13 后校验；
- 去掉连字符、空格等分隔符；保留原始输入由调用方写入 raw_isbn；
- 非图书/期刊条码、校验位错误、无法识别时返回明确错误，不创建记录。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, asdict

_DASHES = re.compile(r"[\s\-‐‑‒–—―−]+")


@dataclass
class IsbnValidation:
    valid: bool
    raw_isbn: str
    isbn13: str | None = None
    isbn10: str | None = None
    error_code: str | None = None
    error_message: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def clean_isbn(raw: str | None) -> str:
    if raw is None:
        return ""
    return _DASHES.sub("", str(raw)).strip().upper()


def _isbn10_check_digit(first9: str) -> str:
    total = sum((10 - i) * int(ch) for i, ch in enumerate(first9))
    rem = (11 - (total % 11)) % 11
    return "X" if rem == 10 else str(rem)


def isbn10_to_isbn13(isbn10: str) -> str | None:
    """把合法 ISBN-10 转成 ISBN-13；非法返回 None。"""
    s = clean_isbn(isbn10)
    if len(s) != 10 or not s[:9].isdigit() or not (s[9].isdigit() or s[9] == "X"):
        return None
    if _isbn10_check_digit(s[:9]) != s[9]:
        return None
    body = "978" + s[:9]
    total = sum((1 if i % 2 == 0 else 3) * int(ch) for i, ch in enumerate(body))
    check = (10 - (total % 10)) % 10
    return body + str(check)


def isbn13_to_isbn10(isbn13: str) -> str | None:
    """978 前缀的 ISBN-13 可转 ISBN-10；979 前缀无 ISBN-10。"""
    s = clean_isbn(isbn13)
    if len(s) != 13 or not s.isdigit() or not s.startswith("978"):
        return None
    body = s[3:12]
    check = _isbn10_check_digit(body)
    return body + check


def is_serial_barcode(value: str | None) -> bool:
    """是否为 977 开头的期刊/杂志 EAN-13 条码（ISSN 条码，不是图书 ISBN）。"""
    s = clean_isbn(value)
    return len(s) == 13 and s.isdigit() and s.startswith("977")


def ean13_check_digit(first12: str) -> str:
    if len(first12) != 12 or not first12.isdigit():
        raise ValueError("EAN-13 前 12 位必须为数字")
    total = sum((1 if i % 2 == 0 else 3) * int(ch) for i, ch in enumerate(first12))
    return str((10 - (total % 10)) % 10)


def validate_isbn(raw: str | None) -> IsbnValidation:
    """校验并归一化输入。支持 EAN-13（978/979 图书、977 期刊条码）、ISBN-13 与 ISBN-10。"""
    original = "" if raw is None else str(raw).strip()
    s = clean_isbn(raw)
    raw_keep = original if original else s

    if not s:
        return IsbnValidation(False, raw_keep, error_code="INVALID_ISBN", error_message="ISBN 为空，请重新扫描或手动输入")

    if len(s) == 10:
        if not s[:9].isdigit() or not (s[9].isdigit() or s[9] == "X"):
            return IsbnValidation(
                False, raw_keep, error_code="INVALID_ISBN", error_message="ISBN-10 格式不正确，应为 9 位数字加校验位"
            )
        expected = _isbn10_check_digit(s[:9])
        if s[9] != expected:
            return IsbnValidation(
                False,
                raw_keep,
                error_code="INVALID_ISBN",
                error_message="ISBN-10 校验位不正确，请确认条码是否完整",
            )
        isbn13 = isbn10_to_isbn13(s)
        return IsbnValidation(
            True, raw_keep, isbn13=isbn13, isbn10=s, error_code=None, error_message=None
        )

    if len(s) == 13:
        if not s.isdigit():
            return IsbnValidation(
                False, raw_keep, error_code="INVALID_ISBN", error_message="条码包含非数字字符，无法识别为图书 ISBN"
            )
        if not (s.startswith("978") or s.startswith("979") or s.startswith("977")):
            return IsbnValidation(
                False,
                raw_keep,
                error_code="NOT_BOOK_BARCODE",
                error_message="这不是图书/期刊条码（应以 978、979 图书 ISBN 或 977 期刊条码开头）",
            )
        expected = ean13_check_digit(s[:12])
        if s[12] != expected:
            return IsbnValidation(
                False,
                raw_keep,
                error_code="INVALID_ISBN",
                error_message="ISBN/期刊条码校验位不正确，请重新对准条码扫描",
            )
        return IsbnValidation(
            True,
            raw_keep,
            isbn13=s,
            isbn10=isbn13_to_isbn10(s),
            error_code=None,
            error_message=None,
        )

    if len(s) == 12 and s.isdigit():
        return IsbnValidation(
            False,
            raw_keep,
            error_code="INVALID_ISBN",
            error_message="条码只有 12 位，可能漏扫或未扫完整，请重新对准书背条形码",
        )

    return IsbnValidation(
        False,
        raw_keep,
        error_code="INVALID_ISBN",
        error_message="无法识别为 ISBN（应为 13 位 EAN-13 图书条码或 10 位 ISBN）",
    )
