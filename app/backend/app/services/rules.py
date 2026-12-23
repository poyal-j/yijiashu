"""书目数据规则与共享辅助：缺项、来源类型、分类文本、标签规范化。

供 API 层与 lookup worker 共用，确保 P0 指标口径一致。
"""
from __future__ import annotations

import re
from urllib.parse import urlparse

from ..constants import (
    BOOK_FIELDS,
    CORE_FIELDS,
    KEY_FACT_FIELDS,
    SOURCE_BIBLIO,
    SOURCE_BOOKSELLER,
    SOURCE_LIBRARY,
    SOURCE_OTHER,
    SOURCE_PUBLISHER,
    TAXONOMY,
)
from ..models import Edition

_TAG_STRIP = re.compile(r"^[#＃\s]+")
_WS = re.compile(r"\s+")


def normalize_text(value: str | None) -> str:
    if value is None:
        return ""
    return _WS.sub(" ", str(value)).strip()


def normalize_name(value: str | None) -> str:
    return normalize_text(value).lower()


def taxonomy_prompt_text() -> str:
    lines = []
    for l1, children in TAXONOMY:
        lines.append(f"- {l1}：{'、'.join(children)}")
    return "\n".join(lines)


def get_authors(edition: Edition) -> list[dict]:
    """从 edition.contributor_links 读取作者列表（需 session 可加载关系）。"""
    result = []
    for link in getattr(edition, "contributor_links", []) or []:
        if link.contributor is not None:
            result.append({"name": link.contributor.name, "role": link.role})
    return result


def compute_missing_fields(edition: Edition, authors: list[dict] | None = None) -> list[str]:
    """按设计方案 6.4 字段表计算缺项；覆盖核心与可选字段。"""
    if authors is None:
        authors = get_authors(edition)
    missing: list[str] = []
    for field in BOOK_FIELDS:
        if field == "authors":
            if not authors:
                missing.append("authors")
        elif field == "cover_url":
            if not edition.cover_path:
                missing.append("cover_url")
        elif field == "toc":
            if not edition.toc_json:
                missing.append("toc")
        elif field == "set_name":
            # 套书名存在 sets 表，通过 edition.book_set 关联；Edition 无 set_name 列
            book_set = getattr(edition, "book_set", None)
            if book_set is None or not (book_set.name or "").strip():
                missing.append("set_name")
        else:
            value = getattr(edition, field, None)
            if value is None or (isinstance(value, str) and not value.strip()):
                missing.append(field)
    return missing


def core_missing_fields(edition: Edition, authors: list[dict] | None = None) -> list[str]:
    if authors is None:
        authors = get_authors(edition)
    missing = []
    for field in CORE_FIELDS:
        if field == "authors":
            if not authors:
                missing.append("authors")
        else:
            value = getattr(edition, field, None)
            if value is None or (isinstance(value, str) and not value.strip()):
                missing.append(field)
    return missing


def published_date_valid(value: str | None) -> bool:
    if not value:
        return False
    return bool(re.match(r"^\d{4}(-\d{2}(-\d{2})?)?$", value.strip()))


def has_sourced_fields(sources: list[dict] | None, fields: list[str] | None = None) -> dict[str, bool]:
    """检查哪些关键字段有来源映射（来源必须带非空 URL）。"""
    fields = fields or KEY_FACT_FIELDS
    found: dict[str, bool] = {f: False for f in fields}
    for src in sources or []:
        if not isinstance(src, dict):
            continue
        url = (src.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        field = src.get("field")
        if field in found:
            found[field] = True
    return found


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


# 来源类型分类（优先级仅作展示与人工核对参考；不改变事实本身）
_PUBLISHER_HOSTS = {
    "pmphmall.com",
    "pmph.com",
    "phei.com.cn",
    "cip.com.cn",
    "hep.com.cn",
    "tsinghua.edu.cn",
    "pup.cn",
    "crup.com.cn",
    "ecustpress.com",
    "sstp.com.cn",
    "sciencep.com",
    "cspm.com.cn",
    "ccpress.com",
    "bjmcpress.com",
    "shcscn.com",
    "sinobook.com",
}
_LIBRARY_HINTS = (
    "opac",
    "webpac",
    "library",
    "lib.",
    "nlc.cn",
    "calis",
    "worldcat",
    "imicams.ac.cn",
    "library.sh.cn",
    "opac.",
)
_BIBLIO_HOSTS = {
    "cppinfo.cn",
    "aijiaocai.com",
    "bookschina.com",
    "tsxcfw.com",
    "jcxzwsx.com",
    "wsgph.com",
    "megbook.com.tw",
    "megbook.hk",
    "thep.com.tw",
    "yuntaigo.com",
    "book1993.com",
    "bookmall.com.cn",
    "winxuan.com",
    "dushu.com",
}
_BOOKSELLER_HOSTS = {
    "dangdang.com",
    "jd.com",
    "youzan.com",
    "pinduoduo.com",
    "taobao.com",
    "tmall.com",
    "kongfz.com",
    "bookschina.com",
    "winxuan.com",
    "bookmall.com.cn",
    "yuntaigo.com",
    "thep.com.tw",
    "megbook.com.tw",
    "megbook.hk",
    "book1993.com",
    "dushu.com",
    "winshare.com.cn",
    "xhsd.com",
    "books.com.tw",
    "sanmin.com.tw",
}


def classify_source(url: str, site_name: str | None = None) -> str:
    """按域名与站点名给来源分类；未知归 other_public。"""
    u = (url or "").lower()
    host = _host(u)
    site = (site_name or "").lower()
    if any(host == h or host.endswith("." + h) for h in _PUBLISHER_HOSTS) or ("出版社" in site and "高等教育" not in site and "协和" not in site and "人民卫生" not in site and "大学" not in site):
        # 仅对明确官方域名或出版社自营站点判定；普通书店名称含“出版社”不直接归 publisher
        if any(host == h or host.endswith("." + h) for h in _PUBLISHER_HOSTS):
            return SOURCE_PUBLISHER
    for hint in _LIBRARY_HINTS:
        if hint in host or hint in u:
            return SOURCE_LIBRARY
    if any(host == h or host.endswith("." + h) for h in _BIBLIO_HOSTS):
        return SOURCE_BIBLIO
    if any(host == h or host.endswith("." + h) for h in _BOOKSELLER_HOSTS):
        return SOURCE_BOOKSELLER
    if "library" in site or "图书馆" in site or "国家图书馆" in site:
        return SOURCE_LIBRARY
    if "出版社" in site and any(k in site for k in ("官网", "官方", "旗舰")):
        return SOURCE_PUBLISHER
    return SOURCE_OTHER


def normalize_tags(tags: list | None) -> list[str]:
    """清洗 AI/人工标签：去 #、去重、trim、最多 8 个、忽略空值与过长值。"""
    result: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        if raw is None:
            continue
        name = _TAG_STRIP.sub("", normalize_text(str(raw)))
        if not name or len(name) > 20:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(name)
        if len(result) >= 8:
            break
    return result


def sanitize_toc(toc) -> list[dict] | None:
    """清洗目录为 [{level, title}]；剔除空项/明显乱码/过长项，限制条目数。"""
    if not isinstance(toc, list):
        return None
    out: list[dict] = []
    seen: set[tuple[int, str]] = set()
    for item in toc:
        if not isinstance(item, dict):
            continue
        title = normalize_text(item.get("title"))
        if not title or len(title) > 120:
            continue
        # 过滤含明显乱码/水印的条目
        if any(bad in title for bad in ("Tk資", "Tk资", "uC訊", "b0v", "pajl")):
            continue
        try:
            level = int(item.get("level", 1))
        except Exception:
            level = 1
        level = min(max(level, 1), 4)
        key = (level, title)
        if key in seen:
            continue
        seen.add(key)
        out.append({"level": level, "title": title})
        if len(out) >= 200:
            break
    return out or None


def authors_from_list(authors: list | None) -> list[tuple[str, str]]:
    """规范化 [{name, role}]，返回 (name, role) 列表。"""
    result: list[tuple[str, str]] = []
    for item in authors or []:
        if isinstance(item, str):
            name, role = normalize_text(item), "作者"
        elif isinstance(item, dict):
            name = normalize_text(item.get("name"))
            role = normalize_text(item.get("role")) or "作者"
        else:
            continue
        if not name or len(name) > 80:
            continue
        role = role[:16] or "作者"
        result.append((name, role))
    return result
