"""服务端来源校验、字段清洗与状态判定（不信任模型输出）。

职责：
1. 清洗模型返回的文本/HTML/脚本，做类型与长度归一化；
2. 从 Search API 结果或 web_tools 的 server_tool_calls 中构建真实来源（只保留真实 URL）；
3. 校验 field_sources / search_evidence / conflicts / candidates：
   - search_api：模型只能给 source_index（1..N），服务端映射 URL；
   - web_tools：模型给 URL 时必须与真实来源规范化后完全一致，否则剔除；
   - quote 或字段值必须能在对应来源正文中找到（规范化：去空白/标点/大小写）；
   - 无法验证时尝试在其他来源中寻找唯一匹配并改映射，仍失败则剔除并记 warning；
   - title/authors/publisher 无来源不得采纳，不得 complete；
4. 根据 ISBN 一致性、match_status、冲突、证据、核心字段与关键来源给出 info_status 与审计数据。

本模块不访问数据库（纯函数），由 lookup.py 负责物化到 ORM。
"""
from __future__ import annotations

import html
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from ..constants import (
    BOOK_FIELDS,
    CORE_FIELDS,
    INFO_COMPLETE,
    INFO_NEEDS_REVIEW,
    INFO_NOT_FOUND,
    INFO_PENDING,
    INFO_QUERYING,
    KEY_FACT_FIELDS,
    SOURCE_TYPE_LABELS,
)
from . import rules
from .deepseek import AIResponseError
from .isbn import clean_isbn

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
FACT_FIELDS: list[str] = [f for f in BOOK_FIELDS if f != "cover_url"]
KEY_FIELDS: list[str] = list(KEY_FACT_FIELDS)  # title, authors, publisher
FIELD_SOURCE_FIELDS: set[str] = set(FACT_FIELDS) | {"isbn13"}
CONFLICTABLE_FIELDS: set[str] = set(FACT_FIELDS) | {"isbn13"}
# 允许仅凭 quote（值非逐字）通过验证的字段；关键事实与数值型字段不在此列
SOFT_QUOTE_FIELDS: set[str] = {
    "subtitle",
    "original_title",
    "edition_statement",
    "binding",
    "set_name",
    "volume_label",
    "description",
    "author_bio",
    "language",
}
SET_FIELDS: tuple[str, ...] = ("set_name", "volume_label", "volume_index", "volume_total")
FIELD_ALIASES: dict[str, str] = {
    "isbn": "isbn13",
    "isbn_13": "isbn13",
    "isbn13": "isbn13",
    "author": "authors",
    "authors": "authors",
    "title": "title",
    "book_title": "title",
    "publisher": "publisher",
    "publish_date": "publish_date",
    "publication_date": "publish_date",
    "binding": "binding",
    "pages": "pages",
    "page_count": "pages",
    "price": "price",
    "language": "language",
    "toc": "toc",
    "contents": "toc",
    "description": "description",
    "summary": "description",
    "author_bio": "author_bio",
    "set_name": "set_name",
    "series": "set_name",
    "volume_label": "volume_label",
    "volume_index": "volume_index",
    "volume_total": "volume_total",
    "edition": "edition_statement",
    "edition_statement": "edition_statement",
    "subtitle": "subtitle",
    "original_title": "original_title",
    "cover_url": "cover_url",
}
MTIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# 模型/来源中常见的“空值”占位
_NULLISH = {
    "未知", "暂无", "暂无资料", "暂无信息", "暂无数据", "不详", "无", "未提供", "未找到", "未收录",
    "待补充", "待核对", "n/a", "na", "null", "none", "nil", "undefined", "-", "--", "—", "—",
}
_ROLE_ALIASES = {
    "著者": "作者",
    "作者": "作者",
    "编": "编者",
    "编著": "编者",
    "编者": "编者",
    "主编": "主编",
    "副主编": "副主编",
    "译": "译者",
    "译者": "译者",
    "编译": "译者",
    "校": "校订",
    "校订": "校订",
    "审校": "审校",
    "绘": "绘者",
    "摄影": "摄影",
}
_GARBLED_TOKENS = (
    "Tk資", "Tk资", "uC訊", "b0v", "pajl", "锟斤拷", "ï¿½", "Ã", "Â", "â€", "�", "\ufffd", "□",
)
_ISBN_SEP_RE = re.compile(r"[\s\-‐‑‒–—―−]+")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_CDATA_RE = re.compile(r"<!\[CDATA\[.*?\]\]>", re.S)
_TAG_RE = re.compile(r"</?[A-Za-z!][^>]*>", re.S)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\ufeff\ufffd]")
_ELLIPSIS_RE = re.compile(r"……|\.{3,}|…|⋯+")
_TOC_PAGE_RE = re.compile(r"(?:[.．·…\s]{2,}|\s+)\d{1,4}\s*$")
_DATE_RE = re.compile(r"(?<!\d)((?:18|19|20)\d{2}|2100)\s*(?:[年\-/.]\s*(\d{1,2}))?\s*(?:[月\-/.]\s*(\d{1,2}))?")
_DIGITS6_RE = re.compile(r"^((?:18|19|20)\d{2})(0[1-9]|1[0-2])$")
_PRICE_REJECT_TOKENS = ("NT$", "HK$", "US$", "USD", "TWD", "HKD", "€", "£", "台币", "新台币", "港币", "美元", "日元", "日圆", "$", "￥台")
_PRICE_LIST_KW = ("定价", "原价", "单价", "零售价", "码洋")
_PRICE_PROMO_KW = ("售价", "促销", "折扣", "活动价", "优惠", "折后", "现价", "特价", "会员价", "到手价")


# ---------------------------------------------------------------------------
# 基础：时间、规范化、文本清洗
# ---------------------------------------------------------------------------
def format_utc(dt: datetime | None = None) -> str:
    """UTC 时间格式化为 ISO8601（Z 结尾）。"""
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(MTIME_FORMAT)


def normalize_for_match(text: Any) -> str:
    """用于“值是否出现在来源/引文中”的规范化：NFKC、小写、仅保留字母数字（含中文）。"""
    if text is None:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).lower()
    return "".join(ch for ch in s if ch.isalnum())


def compact_isbn_text(text: Any) -> str:
    """去掉空白/连字符等分隔符，便于在正文中匹配 ISBN。"""
    return _ISBN_SEP_RE.sub("", str(text or ""))


def strip_html(value: Any) -> str:
    """去除 script/style/注释/标签并解实体（两轮，防实体二次注入标签）。"""
    if value is None:
        return ""
    s = str(value)
    for _ in range(2):
        s = _SCRIPT_STYLE_RE.sub(" ", s)
        s = _COMMENT_RE.sub(" ", s)
        s = _CDATA_RE.sub(" ", s)
        s = _TAG_RE.sub(" ", s)
        s = html.unescape(s)
    return s


def _is_nullish(text: str) -> bool:
    key = text.strip().lower()
    return key in _NULLISH


def clean_text(
    value: Any,
    *,
    max_len: int = 500,
    multiline: bool = False,
    allow_nullish_check: bool = True,
) -> str | None:
    """清洗不可信模型文本：去 HTML/脚本/控制字符、压缩空白、限长；空值/占位词返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        s = str(value)
    elif isinstance(value, str):
        s = value
    else:
        return None
    s = strip_html(s)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _CONTROL_RE.sub("", s)
    if multiline:
        lines = [re.sub(r"[ \t\u3000]+", " ", ln).strip() for ln in s.split("\n")]
        s = "\n".join(lines)
        s = re.sub(r"\n{3,}", "\n\n", s).strip()
    else:
        s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return None
    if allow_nullish_check and _is_nullish(s):
        return None
    if not normalize_for_match(s):
        return None
    if len(s) > max_len:
        s = s[:max_len].rstrip()
        if not s or not normalize_for_match(s):
            return None
    return s


def clean_source_text(value: Any, *, max_len: int = 4000) -> str:
    """清洗检索来源正文：保留换行与可读内容，去脚本/标签/控制字符，限长。"""
    if value is None:
        return ""
    s = strip_html(value)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _CONTROL_RE.sub("", s)
    s = re.sub(r"[ \t\u3000]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if len(s) > max_len:
        s = s[:max_len].rstrip()
    return s


def _looks_garbled(text: str | None) -> bool:
    """明显的乱码/水印/占位内容判定。"""
    if not text:
        return True
    if any(tok in text for tok in _GARBLED_TOKENS):
        return True
    meaningful = sum(1 for ch in text if ch.isalnum())
    if len(text) >= 4 and meaningful / max(len(text), 1) < 0.3:
        return True
    return False


# ---------------------------------------------------------------------------
# URL 规范化与匹配
# ---------------------------------------------------------------------------
def normalize_source_url(url: Any) -> str | None:
    """规范化来源 URL：仅 http/https，去 fragment，主机小写，去默认端口，禁止 userinfo。"""
    if not isinstance(url, str):
        return None
    u = html.unescape(url).strip().strip("<>\"'`")
    if not u:
        return None
    if u.startswith("//"):
        u = "https:" + u
    try:
        parts = urlsplit(u)
    except Exception:
        return None
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    if not parts.netloc or "@" in parts.netloc:
        return None
    try:
        host = (parts.hostname or "").lower()
        port = parts.port
    except Exception:
        return None
    if not host:
        return None
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{netloc}:{port}"
    path = parts.path or "/"
    out = f"{scheme}://{netloc}{path}"
    if parts.query:
        out += f"?{parts.query}"
    return out


def clean_url_ref(raw: Any) -> str:
    """清理模型给出的 URL 引用文本（去引号/包裹符/末尾标点），不做语义改写。"""
    if not isinstance(raw, str):
        return ""
    s = html.unescape(raw).strip()
    wrap = "<>\"'`“”‘’「」【】"
    tail = ".,;。；、)]}>"
    for _ in range(2):
        s = s.strip(wrap)
        s = s.rstrip(tail)
    return s.strip()


def url_identity(url: Any) -> str:
    """来源身份标识：用于“是否同一真实来源”的精确比较（忽略 fragment 与末尾斜杠）。"""
    norm = normalize_source_url(clean_url_ref(url) if isinstance(url, str) else url)
    if not norm:
        return ""
    p = urlsplit(norm)
    path = p.path.rstrip("/") or "/"
    return f"{p.scheme}://{p.netloc}{path}" + (f"?{p.query}" if p.query else "")


def _host_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except Exception:
        return ""
    return host[4:] if host.startswith("www.") else host


# ---------------------------------------------------------------------------
# 来源相关性、构建与编号
# ---------------------------------------------------------------------------
def _result_blob(result: dict) -> str:
    return "\n".join(
        str(result.get(key) or "") for key in ("title", "summary", "snippet", "content")
    )


def is_relevant_result(result: Any, isbn13: str, isbn10: str | None = None) -> bool:
    """只保留标题/摘要/正文中确实出现输入 ISBN（或 ISBN-10）的结果。"""
    if not isinstance(result, dict) or not isbn13:
        return False
    blob = compact_isbn_text(_result_blob(result))
    if not blob:
        return False
    if isbn13 in blob:
        return True
    if isbn10 and isbn10 in blob:
        return True
    return False


def filter_relevant_results(raw_results: Any, isbn13: str, isbn10: str | None = None) -> list[dict]:
    """过滤出与输入 ISBN 相关的结果（保持原始顺序）。"""
    out: list[dict] = []
    for item in raw_results or []:
        if isinstance(item, dict) and is_relevant_result(item, isbn13, isbn10):
            out.append(item)
    return out


def noise_reason(raw: Any) -> str | None:
    """噪声来源识别：期刊/论文/教学大纲/PDF/列表索引页/无关课程页/推荐位等。返回原因或 None。"""
    if not isinstance(raw, dict):
        return "invalid"
    url = normalize_source_url(raw.get("url")) or ""
    if not url:
        return "invalid_url"
    low_url = url.lower()
    path = low_url
    try:
        parts = urlsplit(low_url)
        host = (parts.hostname or "").lower()
        path = (parts.path or "") + ("?" + parts.query if parts.query else "")
    except Exception:
        host = ""
    title = str(raw.get("title") or "")
    site = str(raw.get("site_name") or "")
    title_r = str(raw.get("title") or raw.get("summary") or raw.get("snippet") or "")

    # 1) 期刊/论文/文档站：book.cnki.net 是图书详情页，允许；其余知网/万方/维普/期刊等排除
    if "book.cnki.net" not in host:
        for tok in _NOISE_HOST_TOKENS:
            if tok == "periodical":
                if "periodical" in host or "periodical" in path:
                    return f"journal_site:{tok}"
                continue
            if tok in host:
                return f"journal_or_doc_site:{tok}"
    # 2) URL 特征：PDF / 列表页 / 教务处课程页 / 期刊文章
    hard_url_tokens = (
        ".pdf", "periodicalarticle", "openjournal", "clcbooks.asp", "cbs_zys_books.asp", "xuekebooks.asp",
        "booklist", "book_list", "searchresult", "search.asp", "list.asp", "category.asp", "/search/",
        "search/result", "result3", "so.asp", "/journals/", "/journal/", "/article/", "downloadfile",
        "download.aspx", "download.jsp", "_content/download", "down.jsp", "downfile",
        "book.cppinfo.cn/so", "/so/home/", "search.dangdang.com", "mp.weixin.qq.com",
    )
    for tok in _NOISE_URL_TOKENS:
        if tok in low_url:
            # .pdf 等直接排除；jwc 等仅当页面像教学/课程/列表时排除，避免误伤正常详情页
            if tok in hard_url_tokens:
                return f"noise_url:{tok}"
            if tok in ("jwc", "/jw/", "jwc.", "jwc_") and any(k in (title + path) for k in _TEACHING_HINT_TOKENS + ("课程", "教材", "培养", "教学")):
                return f"course_page:{tok}"
    # 3) 无关高校课程/教务页（仅罗列 ISBN 的页面）：域名命中且标题/路径像课程/教学/公示
    if any(tok in host for tok in ("sanyau", "gxmu", "gench")) and any(
        k in (title + path + site) for k in _TEACHING_HINT_TOKENS
    ):
        return "course_page:college"
    # 4) 标题特征：书评/论文/政策梳理/教学大纲/目录索引/汇总表等
    #    注意：主流销售/详情页（suning/dangdang/youzan 等）标题常带“书评/暂无著/在线阅读”等营销模板词，
    #    不能因此把正常商品详情页当噪声（实测苏宁商品页曾被误杀，导致漏掉版次/页数信息）。
    preferred_host = is_preferred_source({"url": url, "source_type": ""}) or any(
        tok in host for tok in ("suning", "dangdang", "jd.com", "youzan", "winxuan")
    )
    title_exempt = {"书评", "暂无著", "教材选用", "搜索结果", "网上馆配会"} if preferred_host else set()
    for tok in _NOISE_TITLE_TOKENS:
        if tok in title_r:
            if tok in title_exempt:
                continue
            # wsgph 详情页标题含“网上馆配会”但路径是 bookshow.asp，属于正常详情页：不按标题排除
            if tok in ("目录索引", "书目索引") and ("bookshow" in low_url or "/book/" in low_url or "book.action" in low_url):
                continue
            return f"noise_title:{tok}"
    # tsxcfw 的 clcbooks 列表页 / 中图法索引已在 URL/标题命中；网上馆配会列表页（无 bookshow）按标题排除
    if "网上馆配会" in title_r and "bookshow" not in low_url and "book.action" not in low_url:
        return "noise_title:网上馆配会列表"
    if "中图法" in title_r and "bookshow" not in low_url and "/book/" not in low_url:
        return "noise_title:中图法目录"
    return None


def _isbns_in_text(text: str) -> list[str]:
    """提取文本中的 ISBN-13（先去掉非数字再匹配，兼容“978-7-117-…”与紧邻数字干扰）。"""
    digits = re.sub(r"[^0-9]", "", text or "")
    return re.findall(r"97[89]\d{10}", digits)


def _title_has_other_isbn(source: dict, isbn13: str | None) -> bool:
    if not isbn13:
        return False
    found = _isbns_in_text(str(source.get("title") or ""))
    return bool(found) and any(x != isbn13 for x in found)


def filter_noise_results(raw_results: Any, *, isbn13: str | None = None, isbn10: str | None = None) -> dict:
    """过滤噪声来源；若剩余不足 3 条则放宽保留低优先级源（按原顺序补回）。

    返回 {"kept": [...], "dropped": [(raw, reason)], "relaxed": bool}
    """
    kept: list[dict] = []
    dropped: list[tuple[dict, str]] = []
    for item in raw_results or []:
        if not isinstance(item, dict):
            continue
        if isbn13 and not is_relevant_result(item, isbn13, isbn10):
            continue
        # 标题里出现“另一个 ISBN / 另一本书”（推荐位、搭配购买、二手书合集等）→ 噪声
        # 注意：即使标题同时也提到当前 ISBN（如“内科学第十版 978…710 … 医学统计学 978…310”），也属于推荐位噪声。
        if isbn13:
            title_isbns = _isbns_in_text(str(item.get("title") or ""))
            if title_isbns and any(x != isbn13 for x in title_isbns):
                dropped.append((item, "other_isbn_in_title"))
                continue
        reason = noise_reason(item)
        if reason:
            dropped.append((item, reason))
        else:
            kept.append(item)
    relaxed = False
    if len(kept) < 3 and dropped:
        for item, _reason in dropped:
            if len(kept) >= 3:
                break
            kept.append(item)
        relaxed = True
    return {"kept": kept, "dropped": dropped, "relaxed": relaxed}


def is_preferred_source(source_or_url: Any) -> bool:
    """是否属于优先来源（出版社/官方商城/主流详情页/图书馆 OPAC）。"""
    if isinstance(source_or_url, dict):
        url = str(source_or_url.get("url") or "")
        stype = str(source_or_url.get("source_type") or "")
    else:
        url = str(source_or_url or "")
        stype = ""
    host = _host_of(url)
    low = url.lower()
    if stype == "publisher_official" or stype == "library_catalog":
        return True
    if any(tok in host for tok in ("opac", "library", "lib.")):
        return True
    if any(tok in host for tok in _PREFERRED_DETAIL_TOKENS):
        return True
    return False


def source_from_result(raw: Any, *, max_content_chars: int = 4000, order: int = 0) -> dict | None:
    """把一条原始检索结果清洗为内部来源结构；URL 非法返回 None。"""
    if not isinstance(raw, dict):
        return None
    url = normalize_source_url(raw.get("url"))
    if not url:
        return None
    title = clean_text(raw.get("title"), max_len=300, multiline=False, allow_nullish_check=False) or ""
    site_name = clean_text(
        raw.get("site_name") or raw.get("site"), max_len=100, multiline=False, allow_nullish_check=False
    ) or ""
    snippet = clean_text(
        raw.get("snippet") or raw.get("summary"), max_len=600, multiline=True, allow_nullish_check=False
    ) or ""
    content_raw = raw.get("content")
    if not content_raw:
        content_raw = raw.get("summary") or raw.get("snippet") or ""
    content = clean_source_text(content_raw, max_len=max_content_chars)
    if not content and snippet:
        content = snippet[:max_content_chars]

    date_val = raw.get("date") or raw.get("published_at") or raw.get("publish_date")
    date = None
    if date_val:
        date = clean_text(str(date_val), max_len=40, allow_nullish_check=False)

    authority = None
    try:
        if raw.get("authority") is not None and not isinstance(raw.get("authority"), bool):
            authority = int(raw.get("authority"))
    except (TypeError, ValueError):
        authority = None
    try:
        rerank = float(raw.get("rerank_score") or 0.0)
    except (TypeError, ValueError):
        rerank = 0.0

    return {
        "url": url,
        "title": title,
        "site_name": site_name,
        "snippet": snippet,
        "content": content,
        "date": date,
        "authority": authority,
        "rerank_score": rerank,
        "source_type": rules.classify_source(url, site_name or None),
        "_order": order,
    }


def build_sources_from_pool(
    raw_results: Any,
    *,
    max_sources: int = 6,
    max_content_chars: int = 4000,
    diversify: bool = True,
    prefer_quality: bool = False,
    total_content_budget: int | None = None,
) -> list[dict]:
    """合并/去重/排序/截断并编号（1 起始）。

    - 候选须已按 ISBN 相关性过滤（或 web_tools 真实来源）；
    - 同 URL（规范化后）合并，保留更长正文与更高 rerank；
    - prefer_quality=True 时优先来源（出版社/官方商城/主流详情页/OPAC）排在前面，再按 rerank；
      否则按 rerank_score 降序、原始顺序升序；
    - diversify=True 时先在“不同站点”间取前 N（避免同一站点重复占满），不足再按序补齐；
    - total_content_budget 给出所有来源正文合计上限（按来源顺序分配，避免上下文/成本暴涨）。
    """
    entries: dict[str, dict] = {}
    for idx, raw in enumerate(raw_results or []):
        entry = source_from_result(raw, max_content_chars=max_content_chars, order=idx)
        if entry is None:
            continue
        key = url_identity(entry["url"])
        if not key:
            continue
        existing = entries.get(key)
        if existing is None:
            entries[key] = entry
            continue
        # 同 URL 合并：保留更丰富的内容与更高 rerank，保留最早出现顺序
        if len(entry["content"]) > len(existing["content"]):
            existing["content"] = entry["content"]
        if len(entry["snippet"]) > len(existing["snippet"]):
            existing["snippet"] = entry["snippet"]
        if (entry["rerank_score"] or 0.0) > (existing["rerank_score"] or 0.0):
            existing["rerank_score"] = entry["rerank_score"]
        if not existing["title"] and entry["title"]:
            existing["title"] = entry["title"]
        if not existing["date"] and entry["date"]:
            existing["date"] = entry["date"]
        if existing["authority"] is None:
            existing["authority"] = entry["authority"]
        if not existing["site_name"] and entry["site_name"]:
            existing["site_name"] = entry["site_name"]

    def _quality_key(e: dict) -> tuple:
        rerank = -(float(e.get("rerank_score") or 0.0))
        order = int(e.get("_order") or 0)
        if prefer_quality:
            preferred = 0 if is_preferred_source(e) else 1
            # 同优先级内仍按 rerank 降序、原始顺序
            return (preferred, rerank, order)
        return (rerank, order)

    items = sorted(entries.values(), key=_quality_key)
    limit = max(1, int(max_sources))
    if diversify:
        picked: list[dict] = []
        rest: list[dict] = []
        seen_hosts: set[str] = set()
        for entry in items:
            host = _host_of(entry["url"])
            if host and host not in seen_hosts:
                picked.append(entry)
                seen_hosts.add(host)
            else:
                rest.append(entry)
            if len(picked) >= limit:
                break
        if len(picked) < limit:
            for entry in rest:
                if len(picked) >= limit:
                    break
                picked.append(entry)
        selected = picked
    else:
        selected = items[:limit]

    # 总正文预算：按选取顺序分配（优先来源在前，先满足高优先来源）
    budget = int(total_content_budget) if total_content_budget else None
    remaining = budget
    sources: list[dict] = []
    for i, entry in enumerate(selected[:limit], start=1):
        item = {k: v for k, v in entry.items() if k != "_order"}
        if remaining is not None:
            if remaining < 500:
                break  # 预算用尽，不再塞入无正文的尾部来源
            cap = min(max_content_chars, remaining)
            content = item.get("content") or ""
            if len(content) > cap:
                item["content"] = content[:cap].rstrip()
            remaining -= len(item.get("content") or "")
        sources.append({"index": i, **item})
    return sources


def collect_web_tool_sources(
    server_tool_calls: Any,
    *,
    max_raw_sources: int = 60,
) -> dict:
    """从 web_tools 响应的 server_tool_calls 中收集真实来源与查询词。

    仅收集 calls[].sources（搜索返回）与 calls[].page（打开页面）；返回：
    {raw_sources, queries, tool_call_count, open_page_count}
    """
    raw_sources: list[dict] = []
    queries: list[str] = []
    tool_call_count = 0
    open_page_count = 0
    if not isinstance(server_tool_calls, list):
        return {"raw_sources": [], "queries": [], "tool_call_count": 0, "open_page_count": 0}

    def add_source(d: dict) -> None:
        if len(raw_sources) >= max_raw_sources:
            return
        url = normalize_source_url(d.get("url"))
        if not url:
            return
        raw_sources.append(
            {
                "url": url,
                "title": d.get("title"),
                "site_name": d.get("site_name"),
                "snippet": d.get("snippet") or d.get("summary"),
                "content": d.get("snippet") or d.get("summary") or "",
                "date": d.get("published_at") or d.get("date"),
                "authority": d.get("authority"),
            }
        )

    for stc in server_tool_calls:
        if not isinstance(stc, dict):
            continue
        calls = stc.get("calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            if not isinstance(call, dict):
                continue
            ctype = str(call.get("type") or "")
            if ctype == "deepseek_web_search" or call.get("kind"):
                tool_call_count += 1
            action = call.get("action")
            if isinstance(action, dict):
                qs = action.get("queries")
                if isinstance(qs, list):
                    for q in qs:
                        if isinstance(q, str) and q.strip() and q.strip() not in queries:
                            queries.append(q.strip())
                if action.get("type") == "open_page":
                    open_page_count += 1
            srcs = call.get("sources")
            if isinstance(srcs, list):
                for src in srcs:
                    if isinstance(src, dict):
                        add_source(src)
            page = call.get("page")
            if isinstance(page, dict):
                if not isinstance(action, dict) or action.get("type") != "open_page":
                    open_page_count += 1
                add_source(page)
    return {
        "raw_sources": raw_sources,
        "queries": queries,
        "tool_call_count": tool_call_count,
        "open_page_count": open_page_count,
    }


# ---------------------------------------------------------------------------
# 字段清洗
# ---------------------------------------------------------------------------
def clean_ai_summary(raw: Any, *, max_len: int = 1500) -> str | None:
    """清洗 AI 摘要并确保以“（ai_generated）”开头。"""
    text = clean_text(raw, max_len=max_len + 40, multiline=True)
    if not text:
        return None
    text = re.sub(
        r"^\s*(?:[（(]\s*ai[_ ]?generated\s*[）)]|ai[_ ]?generated\s*[:：]?|AI\s*生成\s*[:：]?)\s*",
        "",
        text,
        flags=re.I,
    ).strip()
    if not text:
        return None
    prefix = "（ai_generated）"
    remaining = text[: max(0, max_len - len(prefix))].rstrip()
    if not remaining:
        return None
    return prefix + remaining


def clean_authors(raw: Any) -> list[dict] | None:
    """清洗作者列表为 [{name, role}]；去重（同名同 role）、角色归一、限长。"""
    if raw is None:
        return None
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list):
        return None
    try:
        pairs = rules.authors_from_list(raw)
    except Exception:
        return None
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for name, role in pairs:
        clean_name = clean_text(name, max_len=80, multiline=False)
        if not clean_name or _looks_garbled(clean_name):
            continue
        role_text = clean_text(role, max_len=16, multiline=False) or "作者"
        role_text = _ROLE_ALIASES.get(role_text, role_text)
        role_text = _ROLE_NORMALIZE.get(role_text, role_text)
        if _looks_garbled(role_text):
            role_text = "作者"
        role_text = role_text[:16] or "作者"
        key = (clean_name.lower(), role_text)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": clean_name, "role": role_text})
        if len(out) >= 20:
            break
    return out or None


def clean_publish_date(raw: Any) -> str | None:
    """归一并校验出版日期：YYYY / YYYY-MM / YYYY-MM-DD（来源“2024年05月”→2024-05）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        s = str(int(raw))
    elif isinstance(raw, str):
        s = clean_text(raw, max_len=40, multiline=False) or ""
    else:
        return None
    if not s:
        return None
    compact = re.sub(r"\s+", "", s)
    m6 = _DIGITS6_RE.match(compact)
    if m6:
        year, month = m6.group(1), m6.group(2)
        return f"{year}-{month}"
    match = _DATE_RE.search(s)
    if not match:
        return None
    year = match.group(1)
    month = match.group(2)
    day = match.group(3)
    try:
        y = int(year)
    except ValueError:
        return None
    if y < 1800 or y > 2100:
        return None
    if month is not None:
        mi = int(month)
        if not (1 <= mi <= 12):
            return None
        if day is not None:
            di = int(day)
            if not (1 <= di <= 31):
                return None
            out = f"{y:04d}-{mi:02d}-{di:02d}"
        else:
            out = f"{y:04d}-{mi:02d}"
    else:
        out = f"{y:04d}"
    return out if rules.published_date_valid(out) else None


def clean_pages(raw: Any) -> str | None:
    """页数归一为纯数字字符串（如 “204页”/204 → "204"）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            v = int(raw)
        except (TypeError, ValueError):
            return None
        return str(v) if 0 < v <= 50000 else None
    if isinstance(raw, str):
        s = clean_text(raw, max_len=40, multiline=False) or ""
        m = re.search(r"\d{1,5}", s)
        if not m:
            return None
        v = int(m.group())
        return str(v) if 0 < v <= 50000 else None
    return None


def clean_price(raw: Any) -> str | None:
    """定价归一为两位小数字符串；只接受人民币价格（含台币/港币/美元等标记则拒绝）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return None
        return f"{v:.2f}" if 0 < v <= 100000 else None
    if not isinstance(raw, str):
        return None
    s = clean_text(raw, max_len=64, multiline=False) or ""
    if not s:
        return None
    if any(tok in s for tok in _PRICE_REJECT_TOKENS):
        return None
    m = re.search(r"\d+(?:\.\d+)?", s.replace(",", ""))
    if not m:
        return None
    try:
        v = float(m.group())
    except ValueError:
        return None
    if not (0 < v <= 100000):
        return None
    return f"{v:.2f}"


def clean_int(raw: Any, *, min_value: int = 1, max_value: int = 999) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            v = int(raw)
        except (TypeError, ValueError):
            return None
    elif isinstance(raw, str):
        m = re.search(r"\d{1,4}", clean_text(raw, max_len=32, multiline=False) or "")
        if not m:
            return None
        v = int(m.group())
    else:
        return None
    return v if min_value <= v <= max_value else None


def clean_edition_statement(raw: Any) -> str | None:
    text = clean_text(raw, max_len=120, multiline=False)
    if not text:
        return None
    # 轮次/届次/印次/第X次印刷不是版次
    if re.search(r"(?:第\s*[\d一二三四五六七八九十]+\s*(?:轮|届|次|批)|印次)", text) and not re.search(
        r"(?:版次\s*[:：]?\s*\d{1,2}|第\s*\d{1,2}\s*版)", text
    ):
        return None
    norm = normalize_edition(text)
    if norm:
        return norm[:120]
    text = re.sub(r"第\s*(\d+)\s*版", r"第\1版", text)
    text = re.sub(r"^(\d+)\s*版$", r"第\1版", text)
    return text[:120]


def clean_language(raw: Any) -> str | None:
    text = clean_text(raw, max_len=32, multiline=False)
    if not text:
        return None
    s = text.strip()
    low = s.lower().replace("_", "-")
    if any(k in s for k in ("繁体", "繁體", "台灣", "台湾", "繁體中文")) or low in ("zh-tw", "zh-hk", "cht"):
        return "zh-TW"
    if any(k in s for k in ("中文", "汉语", "漢語", "简体", "簡體")) or low in ("zh", "zh-cn", "chi", "chs", "chinese"):
        return "zh-CN"
    if any(k in s for k in ("英文", "英语", "英語")) or low in ("en", "en-us", "en-gb", "eng", "english"):
        return "en"
    if re.match(r"^[a-z]{2}(?:-[a-z]{2})?$", low):
        return s[:32]
    return None


def _strip_toc_page_no(title: str) -> str:
    """去掉目录条目末尾的页码（如“第一章 绪论 1”“第一章 绪论……1”）。"""
    t = title.strip()
    candidate = _TOC_PAGE_RE.sub("", t).strip()
    if len(candidate) >= 2 and normalize_for_match(candidate):
        return candidate
    return t


def clean_toc(raw: Any) -> list[dict] | None:
    """清洗目录为 [{level, title}]；剔乱码/水印/页码/纯数字项；调用 rules.sanitize_toc。"""
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return None
    items: list[dict] = []
    for item in raw:
        if isinstance(item, str):
            level: Any = 1
            title: Any = item
        elif isinstance(item, dict):
            level = item.get("level", 1)
            title = item.get("title") if item.get("title") is not None else item.get("name")
        else:
            continue
        if title is None:
            continue
        if isinstance(title, (int, float)) and not isinstance(title, bool):
            title = str(title)
        if not isinstance(title, str):
            continue
        t = clean_text(title, max_len=120, multiline=False)
        if not t:
            continue
        t = _strip_toc_page_no(t)
        if not t or len(t) > 120:
            continue
        if _looks_garbled(t):
            continue
        if re.fullmatch(r"[\d\s.\-—…·]+", t):
            continue
        try:
            lv = int(level)
        except (TypeError, ValueError):
            lv = 1
        lv = min(max(lv, 1), 4)
        items.append({"level": lv, "title": t})
    sanitized = rules.sanitize_toc(items)
    return sanitized or None


def _strip_label(text: str, labels: tuple[str, ...]) -> str:
    for label in labels:
        pattern = rf"^\s*{re.escape(label)}\s*[:：]?\s*"
        new = re.sub(pattern, "", text, count=1)
        if new != text and new.strip():
            return new.strip()
    return text


def clean_book(raw_book: Any) -> dict:
    """按字段清洗模型返回的 book 对象；返回含所有 FACT_FIELDS 键的 dict（缺失为 None）。"""
    raw = raw_book if isinstance(raw_book, dict) else {}
    out: dict[str, Any] = {f: None for f in FACT_FIELDS}

    title = clean_text(raw.get("title"), max_len=500, multiline=False)
    if title:
        title = _strip_label(title, ("书名", "正书名", "题名"))
    out["title"] = title
    out["subtitle"] = clean_text(raw.get("subtitle"), max_len=500, multiline=False)
    out["original_title"] = clean_text(raw.get("original_title"), max_len=500, multiline=False)
    out["edition_statement"] = clean_edition_statement(raw.get("edition_statement"))
    out["authors"] = clean_authors(raw.get("authors"))
    publisher = clean_text(raw.get("publisher"), max_len=200, multiline=False)
    if publisher:
        publisher = _strip_label(publisher, ("出版社", "出版者", "出版单位"))
    out["publisher"] = publisher
    out["publish_date"] = clean_publish_date(raw.get("publish_date"))
    out["binding"] = normalize_binding(raw.get("binding")) or clean_text(raw.get("binding"), max_len=64, multiline=False)
    out["pages"] = clean_pages(raw.get("pages"))
    out["price"] = clean_price(raw.get("price"))
    out["language"] = clean_language(raw.get("language"))
    set_name = clean_text(raw.get("set_name"), max_len=200, multiline=False)
    if set_name:
        set_name = _strip_label(set_name, ("丛书名", "丛书", "系列名", "套装名"))
    out["set_name"] = set_name
    out["volume_label"] = clean_text(raw.get("volume_label"), max_len=64, multiline=False)
    out["volume_index"] = clean_int(raw.get("volume_index"), min_value=0, max_value=999)
    out["volume_total"] = clean_int(raw.get("volume_total"), min_value=1, max_value=999)

    description = clean_text(raw.get("description"), max_len=3000, multiline=True)
    if description:
        description = _strip_label(description, ("内容简介", "内容提要", "内容介绍"))
    out["description"] = description
    author_bio = clean_text(raw.get("author_bio"), max_len=3000, multiline=True)
    if author_bio:
        author_bio = _strip_label(author_bio, ("作者简介", "作者介绍"))
    out["author_bio"] = author_bio
    out["toc"] = clean_toc(raw.get("toc"))
    # cover_url 不采用模型值（封面由服务端抓取）
    out["cover_url"] = None
    return out


# ---------------------------------------------------------------------------
# 值是否出现在来源中（字段级比较器）
# ---------------------------------------------------------------------------
def _source_full_text(source: dict) -> str:
    return "\n".join(
        str(source.get(k) or "") for k in ("title", "snippet", "content")
    )


def _source_norm(source: dict) -> str:
    return normalize_for_match(_source_full_text(source))


def _date_in_text(value: str, text: str) -> bool:
    m = re.match(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?$", value.strip())
    if not m:
        return False
    y = m.group(1)
    mo = m.group(2)
    d = m.group(3)
    if mo is None:
        return bool(re.search(rf"(?<!\d){y}(?!\d)", text))
    mi = str(int(mo))
    if d is None:
        pat = rf"(?<!\d){y}\s*(?:年|[-/.])\s*0?{mi}(?!\d)|(?<!\d){y}0?{mi}(?!\d)"
        return bool(re.search(pat, text))
    di = str(int(d))
    pat = rf"(?<!\d){y}\s*(?:年|[-/.])\s*0?{mi}\s*(?:月|[-/.])\s*0?{di}(?!\d)"
    return bool(re.search(pat, text))


def _price_quote_ok(quote: str | None) -> bool:
    """定价 quote 必须指向“定价/原价/单价”，若只出现促销/售价/折扣则拒绝。"""
    if not quote:
        return True
    if any(k in quote for k in _PRICE_PROMO_KW) and not any(k in quote for k in _PRICE_LIST_KW):
        return False
    return True


def _price_in_text(value: str, text: str) -> bool:
    m = re.search(r"\d+(?:\.\d+)?", value.replace(",", ""))
    if not m:
        return False
    try:
        target = float(m.group())
    except ValueError:
        return False
    for num in re.findall(r"\d{1,6}(?:[.,]\d{1,2})?", text):
        try:
            v = float(num.replace(",", ""))
        except ValueError:
            continue
        if abs(v - target) < 1e-6:
            return True
    return False


def _pages_in_text(value: str, text: str) -> bool:
    return bool(re.search(rf"(?<!\d){re.escape(str(value))}(?!\d)", text))


def _authors_in_text(authors: Any, text_norm: str) -> bool:
    if not isinstance(authors, list) or not authors:
        return False
    names: list[str] = []
    for item in authors:
        if isinstance(item, dict):
            n = normalize_for_match(item.get("name"))
        else:
            n = normalize_for_match(item)
        if n:
            names.append(n)
    if not names:
        return False
    return all(n in text_norm for n in names)


def _publisher_in_text(value: str, text_norm: str) -> bool:
    vnorm = normalize_for_match(value)
    if not vnorm:
        return False
    if vnorm in text_norm:
        return True
    for suffix in ("有限责任公司", "股份有限公司", "有限公司", "公司", "集团", "出版社"):
        if value.endswith(suffix):
            stripped = normalize_for_match(value[: -len(suffix)])
            if len(stripped) >= 4 and stripped in text_norm:
                return True
    return False


def _volume_in_text(field: str, value: int, text: str) -> bool:
    n = int(value)
    if field == "volume_index":
        patterns = [
            rf"第\s*{n}\s*[册卷]",
            rf"(?<!\d){n}\s*[册卷]",
            rf"(?i)vol\.?\s*{n}(?!\d)",
            rf"(?i)volume\s*{n}(?!\d)",
        ]
    else:
        patterns = [
            rf"共\s*{n}\s*[册卷]",
            rf"[全共]\s*{n}\s*[册卷]",
            rf"(?<!\d){n}\s*册",
            rf"(?<!\d){n}\s*卷",
            rf"共\s*{n}(?!\d)",
            rf"(?i)total\s*{n}(?!\d)",
        ]
    return any(re.search(p, text) for p in patterns)


def _language_in_text(value: str, text: str) -> bool:
    v = value.lower()
    if v in ("zh-cn", "zh"):
        if any(k in text for k in ("中文", "汉语", "漢語", "简体", "簡體", "CHI", "Chinese")):
            return True
        return bool(re.search(r"[\u4e00-\u9fff]", text))
    if v in ("zh-tw", "zh-hk"):
        return any(k in text for k in ("繁体", "繁體", "台灣", "台湾", "CHT"))
    if v.startswith("en"):
        return any(k in text for k in ("英文", "英语", "英語", "English", "ENG"))
    return normalize_for_match(value) in normalize_for_match(text)


def _long_text_in_source(value: str, text_norm: str) -> bool:
    """长文本（简介/作者简介）校验：整段出现，或按省略号分段后每段都出现。"""
    val_norm = normalize_for_match(value)
    if not val_norm:
        return False
    if val_norm in text_norm:
        return True
    segs = [normalize_for_match(seg) for seg in _ELLIPSIS_RE.split(value)]
    segs = [s for s in segs if len(s) >= 8]
    if len(segs) >= 2 and all(s in text_norm for s in segs):
        return True
    return False


def _generic_in_text(field: str, value: str, text_norm: str) -> bool:
    vnorm = normalize_for_match(value)
    if not vnorm:
        return False
    if vnorm in text_norm:
        return True
    if field == "edition_statement":
        alt = re.sub(r"^第", "", vnorm)
        if alt and alt != vnorm and alt in text_norm:
            return True
    return False


def _toc_in_source(items: Any, text_norm: str) -> list[dict]:
    """返回在来源中真实出现的目录条目（保持原顺序）。"""
    if not isinstance(items, list):
        return []
    found: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = normalize_for_match(item.get("title"))
        if title and title in text_norm:
            found.append(item)
    return found


def _verify_field_value(field: str, value: Any, source: dict, quote: str | None) -> dict:
    """校验某字段值/引文是否能在指定来源中得到支持。

    返回 {ok, verified_by, quote_ok, value, reason, coverage}。
    """
    text = _source_full_text(source)
    text_norm = normalize_for_match(text)
    quote_norm = normalize_for_match(quote)
    quote_ok = bool(quote_norm) and quote_norm in text_norm
    base = {"ok": False, "verified_by": None, "quote_ok": quote_ok, "value": value, "reason": ""}

    if value is None or value == "" or value == []:
        base["reason"] = "value_missing"
        return base

    if field in ("description", "author_bio"):
        if _long_text_in_source(str(value), text_norm):
            return {**base, "ok": True, "verified_by": "value"}
        if quote_ok:
            return {**base, "ok": True, "verified_by": "quote", "reason": "value_not_verbatim"}
        base["reason"] = "value_not_in_source"
        return base

    if field == "toc":
        items = value if isinstance(value, list) else []
        if not items:
            base["reason"] = "toc_empty"
            return base
        found = _toc_in_source(items, text_norm)
        coverage = len(found) / len(items)
        if not found:
            base["reason"] = "toc_items_not_in_source"
            return base
        if coverage < 0.5:
            base["reason"] = "toc_mostly_unverified"
            base["coverage"] = round(coverage, 3)
            base["filtered"] = found
            return base
        return {**base, "ok": True, "verified_by": "value", "value": found, "filtered": found, "coverage": round(coverage, 3)}

    if field == "price":
        if not _price_quote_ok(quote):
            base["reason"] = "price_quote_not_list_price"
            return base
        if _price_in_text(str(value), text):
            return {**base, "ok": True, "verified_by": "value"}
        base["reason"] = "price_not_in_source"
        return base

    if field == "publish_date":
        if _date_in_text(str(value), text):
            return {**base, "ok": True, "verified_by": "value"}
        base["reason"] = "date_not_in_source"
        return base

    if field == "pages":
        if _pages_in_text(str(value), text):
            return {**base, "ok": True, "verified_by": "value"}
        base["reason"] = "pages_not_in_source"
        return base

    if field == "authors":
        if _authors_in_text(value, text_norm):
            return {**base, "ok": True, "verified_by": "value"}
        base["reason"] = "authors_not_in_source"
        return base

    if field == "publisher":
        if _publisher_in_text(str(value), text_norm):
            return {**base, "ok": True, "verified_by": "value"}
        base["reason"] = "publisher_not_in_source"
        return base

    if field in ("volume_index", "volume_total"):
        if _volume_in_text(field, int(value), text):
            return {**base, "ok": True, "verified_by": "value"}
        base["reason"] = "volume_not_in_source"
        return base

    if field == "language":
        if _language_in_text(str(value), text):
            return {**base, "ok": True, "verified_by": "value"}
        if quote_ok:
            return {**base, "ok": True, "verified_by": "quote", "reason": "value_not_verbatim"}
        base["reason"] = "language_not_in_source"
        return base

    if field == "isbn13":
        if _isbn_in_source(str(value), source):
            return {**base, "ok": True, "verified_by": "value"}
        base["reason"] = "isbn_not_in_source"
        return base

    # 其余文本字段（title/subtitle/original_title/edition_statement/binding/set_name/volume_label）
    if _generic_in_text(field, str(value), text_norm):
        return {**base, "ok": True, "verified_by": "value"}
    if field in SOFT_QUOTE_FIELDS and quote_ok:
        return {**base, "ok": True, "verified_by": "quote", "reason": "value_not_verbatim"}
    base["reason"] = "value_not_in_source"
    return base


def _isbn_in_source(isbn13: str, source: dict) -> bool:
    blob = compact_isbn_text(_source_full_text(source))
    return bool(isbn13) and isbn13 in blob


def _warn(code: str, message: str, **extra: Any) -> dict:
    item: dict[str, Any] = {"code": code, "message": message}
    for k, v in extra.items():
        if v is not None:
            item[k] = v
    return item


# ---------------------------------------------------------------------------
# 结构校验
# ---------------------------------------------------------------------------
def normalize_match_status(raw: Any) -> str:
    s = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if s in ("not_found", "notfound", "not_found_result"):
        return "not_found"
    if s in ("ambiguous", "ambigous", "ambiguous_result"):
        return "ambiguous"
    if s in ("matched", "match", "exact", "matched_result"):
        return "matched"
    return s


def validate_ai_structure(ai: Any) -> None:
    """模型输出的最小结构校验；不通过抛 AIResponseError（可重试）。"""
    if not isinstance(ai, dict):
        raise AIResponseError(
            "模型输出不是 JSON 对象",
            code="schema_error",
            retryable=True,
            user_message="模型返回的 JSON 结构不符合约定",
        )
    ms = normalize_match_status(ai.get("match_status"))
    if ms not in ("matched", "ambiguous", "not_found"):
        raise AIResponseError(
            f"模型输出的 match_status 非法：{ai.get('match_status')!r}",
            code="schema_error",
            retryable=True,
            user_message="模型返回的 JSON 结构不符合约定",
        )
    book = ai.get("book")
    if ms == "matched":
        if not isinstance(book, dict):
            raise AIResponseError(
                "match_status=matched 但缺少 book 对象",
                code="schema_error",
                retryable=True,
                user_message="模型返回的 JSON 结构不符合约定",
            )
    elif book is not None and not isinstance(book, dict):
        raise AIResponseError(
            "book 字段类型错误",
            code="schema_error",
            retryable=True,
            user_message="模型返回的 JSON 结构不符合约定",
        )
    for key in ("field_sources", "search_evidence", "conflicts", "candidates"):
        value = ai.get(key)
        if value is not None and not isinstance(value, list):
            raise AIResponseError(
                f"{key} 字段应为数组",
                code="schema_error",
                retryable=True,
                user_message="模型返回的 JSON 结构不符合约定",
            )


# ---------------------------------------------------------------------------
# 引用解析
# ---------------------------------------------------------------------------
def _parse_index(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else None
    if isinstance(raw, str):
        s = raw.strip().lstrip("#").strip()
        if s.isdigit():
            return int(s)
    return None


def _resolve_source_ref(entry: dict, sources: list[dict], mode: str) -> tuple[dict | None, str | None, str | None]:
    """解析字段/证据引用的来源；返回 (source, ref_kind, error_code)。

    search_api：只接受 1..N 的 source_index；web_tools：优先 URL（必须与真实来源规范化后一致），
    其次 source_index。
    """
    raw_index = entry.get("source_index")
    if raw_index is None:
        raw_index = entry.get("sourceIndex", entry.get("index"))
    raw_url = entry.get("url")
    if raw_url is None:
        raw_url = entry.get("source_url", entry.get("sourceUrl"))

    if mode == "web_tools":
        if isinstance(raw_url, str) and raw_url.strip():
            key = url_identity(clean_url_ref(raw_url))
            if key:
                for src in sources:
                    if url_identity(src.get("url")) == key:
                        return src, "url", None
            return None, None, "untrusted_source_url"
        idx = _parse_index(raw_index)
        if idx is not None and 1 <= idx <= len(sources):
            return sources[idx - 1], "source_index", None
        return None, None, "invalid_source_ref"

    idx = _parse_index(raw_index)
    if idx is not None and 1 <= idx <= len(sources):
        return sources[idx - 1], "source_index", None
    return None, None, "invalid_source_index"


def _iter_urls(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, dict):
        vals = []
        for k in ("url", "source_url"):
            if isinstance(raw.get(k), str):
                vals.append(raw[k])
        return vals
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            out.extend(_iter_urls(item))
        return out
    return []


def _resolve_conflict_sources(entry: dict, sources: list[dict], mode: str) -> tuple[list[str], list[int], list[dict]]:
    """解析冲突来源引用：source_indices（优先）与 urls/sources（仅真实来源才接受）。"""
    urls: list[str] = []
    indices: list[int] = []
    warnings: list[dict] = []

    raw_indices = entry.get("source_indices")
    if raw_indices is None:
        raw_indices = entry.get("sourceIndices", entry.get("indices"))
    if raw_indices is None:
        raw_indices = entry.get("source_index")
    if isinstance(raw_indices, (int, float, str)):
        raw_indices = [raw_indices]
    if isinstance(raw_indices, list):
        for item in raw_indices:
            idx = _parse_index(item)
            if idx is not None and 1 <= idx <= len(sources):
                src = sources[idx - 1]
                u = src.get("url")
                if u and u not in urls:
                    urls.append(u)
                if idx not in indices:
                    indices.append(idx)
            else:
                warnings.append(_warn("invalid_conflict_source_index", f"冲突来源编号无效：{item!r}", source_index=str(item)))

    raw_urls = entry.get("urls")
    if raw_urls is None:
        raw_urls = entry.get("sources", entry.get("url"))
    for raw_url in _iter_urls(raw_urls):
        key = url_identity(clean_url_ref(raw_url))
        if not key:
            warnings.append(_warn("invalid_conflict_source_url", "冲突来源 URL 无法识别", url=str(raw_url)[:120]))
            continue
        matched = None
        for i, src in enumerate(sources, start=1):
            if url_identity(src.get("url")) == key:
                matched = (src, i)
                break
        if matched is None:
            warnings.append(_warn("untrusted_conflict_source_url", "冲突来源 URL 不在真实检索来源中，已忽略", url=str(raw_url)[:120]))
            continue
        src, idx = matched
        u = src.get("url")
        if u and u not in urls:
            urls.append(u)
        if idx not in indices:
            indices.append(idx)
    return urls, indices, warnings


# ---------------------------------------------------------------------------
# 字段来源校验
# ---------------------------------------------------------------------------
def _canonical_field(raw: Any) -> str:
    key = str(raw or "").strip().lower().replace(" ", "_").replace("-", "_")
    return FIELD_ALIASES.get(key, key)


def _resolve_via_refs(entry: dict, sources: list[dict], mode: str, warnings: list[dict]) -> dict | None:
    source, ref_kind, err = _resolve_source_ref(entry, sources, mode)
    if source is not None:
        return source
    if err == "invalid_source_index":
        warnings.append(
            _warn(
                "invalid_source_index",
                f"字段来源的 source_index 无效（{entry.get('source_index')!r}），已剔除",
                field=_canonical_field(entry.get("field")),
                source_index=str(entry.get("source_index")),
            )
        )
    elif err == "untrusted_source_url":
        warnings.append(
            _warn(
                "untrusted_source_url",
                "字段来源 URL 不在真实检索来源中，已剔除",
                field=_canonical_field(entry.get("field")),
                url=str(entry.get("url"))[:120],
            )
        )
    else:
        warnings.append(
            _warn(
                "invalid_source_ref",
                "字段来源引用无效，已剔除",
                field=_canonical_field(entry.get("field")),
            )
        )
    return None


def validate_field_mappings(
    ai: dict,
    sources: list[dict],
    cleaned_book: dict,
    *,
    isbn13: str,
    mode: str = "search_api",
) -> dict:
    """校验 field_sources：source_index/URL、quote 与字段值、唯一改映射与剔除。"""
    warnings: list[dict] = []
    raw_list = ai.get("field_sources")
    if raw_list is None:
        raw_list = []
    if not isinstance(raw_list, list):
        raw_list = []
    if not raw_list:
        warnings.append(_warn("no_field_sources", "模型未提供 field_sources，事实字段无法获得来源映射"))

    mappings: list[dict] = []
    by_field: dict[str, dict] = {}
    dropped: list[dict] = []

    for entry in raw_list:
        if not isinstance(entry, dict):
            warnings.append(_warn("invalid_field_source_entry", "field_sources 条目不是对象，已忽略"))
            continue
        field = _canonical_field(entry.get("field"))
        if field == "cover_url":
            warnings.append(_warn("cover_source_ignored", "封面由服务端抓取，模型提供的 cover_url 来源已忽略", field=field))
            continue
        if field not in FIELD_SOURCE_FIELDS:
            warnings.append(_warn("unknown_field_source", f"field_sources 含未知字段 {field!r}，已忽略", field=field))
            continue
        if field in by_field:
            warnings.append(_warn("duplicate_field_source", f"字段 {field} 存在多条来源映射，仅采用第一条有效映射", field=field))
            continue

        if field == "isbn13":
            value: Any = isbn13
        else:
            value = cleaned_book.get(field)
        if value in (None, "", []):
            warnings.append(_warn("field_value_missing", f"字段 {field} 没有可校验的值，来源映射已忽略", field=field))
            dropped.append({"field": field, "reason": "value_missing"})
            continue

        quote_raw = entry.get("quote")
        quote = None
        if isinstance(quote_raw, str):
            quote = clean_text(quote_raw, max_len=500, multiline=True, allow_nullish_check=False)
        elif quote_raw is not None:
            quote = None

        source = _resolve_via_refs(entry, sources, mode, warnings)
        if source is None:
            dropped.append({"field": field, "reason": "invalid_source_ref"})
            continue

        result = _verify_field_value(field, value, source, quote)
        remapped = False
        remap_from: int | None = None
        if not result.get("ok"):
            # 无法验证：尝试在其他来源中寻找“唯一”匹配并改映射
            candidates: list[tuple[dict, dict]] = []
            src_identity = url_identity(source.get("url"))
            for other in sources:
                if url_identity(other.get("url")) == src_identity:
                    continue
                r = _verify_field_value(field, value, other, quote)
                if r.get("ok"):
                    candidates.append((other, r))
            if len(candidates) == 1:
                other, other_result = candidates[0]
                remap_from = source.get("index")
                source = other
                result = other_result
                remapped = True
                warnings.append(
                    _warn(
                        "source_remapped",
                        f"字段 {field} 在原来源中无法验证，已在其他来源中找到唯一匹配并改映射（{remap_from} → {source.get('index')}）",
                        field=field,
                        from_source_index=remap_from,
                        source_index=source.get("index"),
                    )
                )
            else:
                reason = result.get("reason") or "unverifiable"
                warnings.append(
                    _warn(
                        "unverifiable_field_source",
                        f"字段 {field} 的 quote/值无法在来源 {source.get('index')} 中验证（{reason}），已剔除该来源映射",
                        field=field,
                        source_index=source.get("index"),
                        reason=reason,
                        remap_candidates=len(candidates),
                    )
                )
                dropped.append(
                    {
                        "field": field,
                        "reason": reason,
                        "source_index": source.get("index"),
                        "remap_candidates": len(candidates),
                    }
                )
                continue

        quote_ok = bool(result.get("quote_ok"))
        verified_by = result.get("verified_by") or "value"
        final_value = result.get("value", value)

        if not quote and verified_by == "value":
            warnings.append(_warn("quote_missing", f"字段 {field} 缺少 quote，但字段值已在来源中验证", field=field))
        elif quote and not quote_ok:
            warnings.append(
                _warn(
                    "quote_not_verified",
                    f"字段 {field} 的 quote 未在来源中逐字找到，但字段值已通过验证，已忽略该 quote",
                    field=field,
                    source_index=source.get("index"),
                )
            )
        if verified_by == "quote" and field not in ("description", "author_bio", "language"):
            warnings.append(
                _warn(
                    "value_verified_by_quote_only",
                    f"字段 {field} 的值未逐字出现在来源中，仅凭 quote 验证",
                    field=field,
                    source_index=source.get("index"),
                )
            )
        if field == "toc" and isinstance(final_value, list):
            original_items = value if isinstance(value, list) else []
            if len(final_value) < len(original_items):
                warnings.append(
                    _warn(
                        "toc_items_dropped",
                        f"目录中有 {len(original_items) - len(final_value)} 条未在来源中出现，已剔除",
                        field="toc",
                        source_index=source.get("index"),
                        dropped=len(original_items) - len(final_value),
                    )
                )

        mapping = {
            "field": field,
            "source_index": source.get("index"),
            "url": source.get("url"),
            "source_type": source.get("source_type"),
            "title": source.get("title") or "",
            "quote": quote if quote_ok else None,
            "quote_raw": (quote or None),
            "quote_ok": quote_ok,
            "verified_by": verified_by,
            "remapped": remapped,
            "remap_from": remap_from,
            "value": final_value,
            "reason": result.get("reason") or "",
            "coverage": result.get("coverage"),
        }
        mappings.append(mapping)
        by_field[field] = mapping

    return {
        "mappings": mappings,
        "by_field": by_field,
        "warnings": warnings,
        "dropped": dropped,
    }


# ---------------------------------------------------------------------------
# 冲突 / 候选 / 证据
# ---------------------------------------------------------------------------
def _conflict_value_text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict):
                txt = item.get("name") or item.get("title") or item.get("value")
            else:
                txt = item
            if txt is not None:
                s = clean_text(str(txt), max_len=60, multiline=False, allow_nullish_check=False)
                if s:
                    parts.append(s)
        if not parts:
            return None
        return clean_text("、".join(parts), max_len=160, multiline=False, allow_nullish_check=False)
    if isinstance(value, dict):
        for key in ("name", "title", "value"):
            if value.get(key) is not None:
                return _conflict_value_text(value.get(key))
        return None
    return clean_text(str(value), max_len=160, multiline=False, allow_nullish_check=False)


def validate_conflicts(
    ai: dict,
    sources: list[dict],
    *,
    mode: str = "search_api",
    manual_fields: set[str] | None = None,
) -> dict:
    """校验冲突列表：字段合法、至少两个不同取值、来源映射到真实 URL。"""
    manual = set(manual_fields or set())
    warnings: list[dict] = []
    raw_list = ai.get("conflicts")
    if not isinstance(raw_list, list):
        raw_list = []
    conflicts: list[dict] = []
    seen_fields: set[str] = set()

    for entry in raw_list:
        if not isinstance(entry, dict):
            warnings.append(_warn("invalid_conflict_entry", "conflicts 条目不是对象，已忽略"))
            continue
        field = _canonical_field(entry.get("field"))
        if field not in CONFLICTABLE_FIELDS or field == "cover_url":
            warnings.append(_warn("unknown_conflict_field", f"conflicts 含未知字段 {field!r}，已忽略", field=field))
            continue
        if field in manual:
            warnings.append(
                _warn("conflict_resolved_by_manual", f"字段 {field} 已由人工锁定，冲突视为已解决并忽略", field=field)
            )
            continue
        if field in seen_fields:
            warnings.append(_warn("duplicate_conflict_field", f"字段 {field} 存在多条冲突，仅采用第一条", field=field))
            continue

        raw_values = entry.get("values")
        if raw_values is None:
            raw_values = entry.get("value")
        if not isinstance(raw_values, list):
            raw_values = [raw_values]
        values: list[str] = []
        seen_norm: set[str] = set()
        for rv in raw_values:
            text = _conflict_value_text(rv)
            if not text:
                continue
            norm = normalize_for_match(text)
            if not norm or norm in seen_norm:
                continue
            seen_norm.add(norm)
            values.append(text)
            if len(values) >= 5:
                break
        if len(values) < 2:
            warnings.append(
                _warn("conflict_needs_multiple_values", f"字段 {field} 的冲突取值不足两个不同值，已忽略", field=field)
            )
            continue

        urls, indices, ref_warnings = _resolve_conflict_sources(entry, sources, mode)
        warnings.extend(ref_warnings)
        if not urls:
            warnings.append(
                _warn(
                    "conflict_without_valid_sources",
                    f"字段 {field} 的冲突未提供可验证的真实来源，已保留冲突并强制待核对",
                    field=field,
                )
            )
        conflicts.append({"field": field, "values": values, "sources": urls})
        seen_fields.add(field)
        if len(conflicts) >= 10:
            break

    return {"conflicts": conflicts, "warnings": warnings}


def validate_candidates(
    ai: dict,
    sources: list[dict],
    *,
    isbn13: str,
    enabled: bool,
    mode: str = "search_api",
    main_title: str | None = None,
    main_edition: str | None = None,
) -> dict:
    """校验候选版本：仅 ambiguous / isbn_mismatch 时保留；必须能在真实来源中找到依据。"""
    warnings: list[dict] = []
    raw_list = ai.get("candidates")
    if not isinstance(raw_list, list):
        raw_list = []
    if not enabled:
        if raw_list:
            warnings.append(_warn("candidates_ignored", "非 ambiguous/isbn_mismatch 结果中的 candidates 已忽略"))
        return {"candidates": [], "warnings": warnings}

    candidates: list[dict] = []
    seen: set[str] = set()
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        cand_isbn_raw = item.get("isbn13") or item.get("isbn")
        cand_isbn = clean_isbn(str(cand_isbn_raw)) if cand_isbn_raw else ""
        if cand_isbn and not (len(cand_isbn) in (10, 13) and cand_isbn[:3] in ("978", "979")):
            cand_isbn = ""
        title = clean_text(item.get("title"), max_len=500, multiline=False)
        publisher = clean_text(item.get("publisher"), max_len=200, multiline=False)
        edition = clean_edition_statement(item.get("edition_statement"))
        authors = clean_authors(item.get("authors")) or []
        if not cand_isbn and not title:
            continue

        # 过滤“输入 ISBN 自身”的重复候选（若确实给出了不同的版次/题名信息则保留）
        distinguishing = bool(
            (edition and edition != (main_edition or ""))
            or (title and normalize_for_match(title) != normalize_for_match(main_title or ""))
        )
        if cand_isbn == isbn13 and not distinguishing:
            continue
        if not cand_isbn and not distinguishing:
            continue

        # 真实依据：候选带 ISBN 时该 ISBN 必须出现在真实来源中；未带 ISBN 时要求候选标题出现在来源中
        matched_sources: list[dict] = []
        title_norm = normalize_for_match(title)
        for src in sources:
            blob_digits = compact_isbn_text(_source_full_text(src))
            src_norm = _source_norm(src)
            hit = False
            if cand_isbn:
                hit = cand_isbn in blob_digits
            elif title_norm:
                hit = title_norm in src_norm
            if hit:
                matched_sources.append(src)
        if not matched_sources:
            warnings.append(
                _warn(
                    "candidate_unverified",
                    f"候选 {cand_isbn or title!r} 无法在真实来源中找到依据，已剔除",
                    field="candidates",
                )
            )
            continue

        # 候选自带来源引用时优先用真实映射；否则使用命中的真实来源
        raw_urls: list[str] = []
        raw_indices = item.get("source_indices")
        if raw_indices is None:
            raw_indices = item.get("source_index")
        if isinstance(raw_indices, (int, float, str)):
            raw_indices = [raw_indices]
        urls, _idx, ref_warn = _resolve_conflict_sources(
            {"source_indices": raw_indices if isinstance(raw_indices, list) else [],
             "urls": item.get("urls") or item.get("sources") or item.get("url")},
            sources,
            mode,
        )
        warnings.extend(ref_warn)
        raw_urls = urls
        if not raw_urls:
            raw_urls = [s.get("url") for s in matched_sources[:3] if s.get("url")]
        raw_urls = raw_urls[:3]

        key = cand_isbn or title_norm
        if key in seen:
            continue
        seen.add(key)
        candidates.append(
            {
                "isbn13": cand_isbn or None,
                "title": title,
                "publisher": publisher,
                "edition_statement": edition,
                "authors": authors,
                "sources": raw_urls,
            }
        )
        if len(candidates) >= 5:
            break

    return {"candidates": candidates, "warnings": warnings}


def validate_search_evidence(
    ai: dict,
    sources: list[dict],
    *,
    mode: str = "search_api",
) -> dict:
    """校验 search_evidence：来源必须真实；URL 不在真实来源中一律丢弃并记 warning。"""
    warnings: list[dict] = []
    raw_list = ai.get("search_evidence")
    if not isinstance(raw_list, list):
        raw_list = []

    merged: dict[str, dict] = {}
    order: list[str] = []
    dropped = 0
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        source, ref_kind, err = _resolve_source_ref(entry, sources, mode)
        if source is None:
            dropped += 1
            if err == "untrusted_source_url":
                warnings.append(
                    _warn(
                        "untrusted_evidence_url",
                        "search_evidence 引用的 URL 不在真实检索来源中，已丢弃",
                        url=str(entry.get("url"))[:120],
                    )
                )
            else:
                warnings.append(
                    _warn(
                        "invalid_evidence_source",
                        "search_evidence 的来源引用无效，已丢弃",
                        source_index=str(entry.get("source_index")),
                    )
                )
            continue

        url = source.get("url") or ""
        key = url_identity(url)
        if not key:
            continue
        supports_raw = entry.get("supports")
        if supports_raw is None:
            supports_raw = entry.get("support")
        if not isinstance(supports_raw, list):
            supports_raw = [supports_raw] if supports_raw is not None else []
        supports: list[str] = []
        for sp in supports_raw:
            text = clean_text(sp, max_len=40, multiline=False, allow_nullish_check=False)
            if text and text not in supports:
                supports.append(text)
            if len(supports) >= 12:
                break

        if key not in merged:
            merged[key] = {
                "url": url,
                "title": source.get("title") or source.get("site_name") or "来源",
                "source_type": source.get("source_type") or rules.classify_source(url),
                "supports": [],
            }
            order.append(key)
        bucket = merged[key]
        for sp in supports:
            if sp not in bucket["supports"]:
                bucket["supports"].append(sp)

    evidence = [merged[k] for k in order][:30]
    if raw_list and not evidence:
        warnings.append(_warn("no_valid_search_evidence", "search_evidence 中没有任何可映射到真实来源的条目"))
    elif dropped:
        warnings.append(_warn("evidence_entries_dropped", f"search_evidence 中有 {dropped} 条来源无法映射到真实来源，已丢弃", dropped=dropped))
    return {"evidence": evidence, "warnings": warnings, "dropped": dropped}


# ---------------------------------------------------------------------------
# 分类/标签清洗
# ---------------------------------------------------------------------------
def _taxonomy_roots() -> dict[str, list[str]]:
    from ..constants import TAXONOMY

    return {l1: list(children) for l1, children in TAXONOMY}


def clean_classification(raw: Any) -> dict:
    """清洗分类/标签/摘要，并按 TAXONOMY 精确校验（无效记 warning）。"""
    raw = raw if isinstance(raw, dict) else {}
    warnings: list[dict] = []
    taxonomy = _taxonomy_roots()

    raw_l1 = clean_text(raw.get("category_l1"), max_len=64, multiline=False)
    raw_l2 = clean_text(raw.get("category_l2"), max_len=64, multiline=False)
    l1 = None
    l2 = None
    if raw_l1:
        if raw_l1 in taxonomy:
            l1 = raw_l1
            if raw_l2:
                if raw_l2 in taxonomy[raw_l1]:
                    l2 = raw_l2
                else:
                    warnings.append(
                        _warn(
                            "category_l2_invalid",
                            f"二级分类“{raw_l2}”不属于一级分类“{raw_l1}”，已忽略（采用一级分类）",
                            field="category_l2",
                        )
                    )
        else:
            warnings.append(
                _warn(
                    "category_l1_invalid",
                    f"一级分类“{raw_l1}”不在分类表中，已忽略（不自动新建分类）",
                    field="category_l1",
                )
            )
    elif raw_l2:
        warnings.append(_warn("category_l2_without_l1", "只给出二级分类、缺少合法一级分类，已忽略", field="category_l2"))

    raw_tags = raw.get("tags")
    if raw_tags is None:
        raw_tags = []
    if isinstance(raw_tags, str):
        raw_tags = [raw_tags]
    if not isinstance(raw_tags, list):
        raw_tags = []
    tags = rules.normalize_tags(raw_tags)
    tags = [t for t in tags if not _looks_garbled(t)][:8]

    ai_summary = clean_ai_summary(raw.get("ai_summary") or raw.get("summary"))

    return {
        "category_l1": l1,
        "category_l2": l2,
        "raw_category_l1": raw_l1,
        "raw_category_l2": raw_l2,
        "tags": tags,
        "ai_summary": ai_summary,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 冲突归一化与解析（v2：区分 version-critical 冲突与可解决差异）
# ---------------------------------------------------------------------------
# 非版本字段：差异不算冲突，按来源优先级取，写入 resolved_differences
NON_VERSION_DIFF_FIELDS: set[str] = {
    "binding", "pages", "price", "description", "author_bio", "toc", "language", "subtitle", "original_title",
}
# 版本关键字段：真正不同才冲突；可归一化（丛书前缀/作者子集/同年月份/装帧同义/版次写法）则解决
VERSION_CONFLICT_FIELDS: set[str] = {
    "title", "authors", "publisher", "publish_date", "edition_statement", "isbn13", "set_name", "volume_label",
    "volume_index", "volume_total",
}
_MARKETING_WORDS = (
    "正版图书", "全新正版", "官方正版", "正版", "包邮", "现货", "全新", "官方", "旗舰店", "速发", "当当", "京东",
    "自营", "新华书店", "支持发票", "可开发票", "当天发货", "假一赔十", "赠品", "套装", "任选",
)
_AUTHOR_PLACEHOLDERS = {
    "暂无著", "暂无作者", "暂无", "未知", "佚名", "无", "待定", "待补", "不详", "未署名", "未提供", "n/a", "na",
    "none", "null", "-", "--", "—",
}
_AUTHOR_ROLE_WORDS = (
    "副主编", "主编", "编著", "编译", "编委", "编者", "作者", "译者", "著者", "校订", "审校", "绘者", "编", "著",
)
_ROLE_NORMALIZE = {
    "编": "编者", "著": "作者", "编著": "编著", "编译": "编译", "编委": "编委", "主编": "主编",
    "副主编": "副主编", "编者": "编者", "作者": "作者", "著者": "作者", "译者": "译者",
}
# 结尾独立角色词（“李康,贺佳 编”“易利华主编”）：只作角色，绝不当人名
_TRAILING_ROLE_RE = re.compile(r"[\s,，、;；/|]*(副主编|主编|编著|编译|编委|编者|译者|著者|作者|编|著)\s*$")
_PUBLISHER_SUFFIXES = ("有限责任公司", "股份有限公司", "有限公司", "公司", "集团")
# 解析/选源时的高优先级详情页（与 Lead 的“优先来源”清单一致；仍以 source_type 的官方/图书馆优先）
_PREFERRED_DETAIL_TOKENS = (
    "pmphmall", "pmph.com", "302edu", "suning", "cppinfo", "aijiaocai", "thep.com.tw", "yuntaigo", "wsgph",
    "dangdang", "douban", "youzan", "winxuan", "book.cnki.net", "bookschina", "bookmall", "jd.com", "kongfz",
    "megbook", "book1993", "tsxcfw", "sanmin", "books.com.tw", "xhsd", "winshare", "dushu",
)
# 噪声来源识别（期刊/论文/教学大纲/PDF/列表索引页/无关课程页）
_NOISE_HOST_TOKENS = (
    "cnki.net", "cnki.com.cn", "wanfangdata", "wanfang", "cqvip", "coaa.istic", "istic.ac.cn", "doc88", "docin",
    "book118", "wenku.baidu", "xueshu.baidu", "scholar.google", "researchgate", "semanticscholar",
    "zhangqiaokeyan", "qikan", "periodical", "sanyau", "gxmu", "gench",
    # 公众号文章（常见“一套好书/书单”推荐文，正文会提到其他书/其他版次，不能作为本书版次证据）
    "mp.weixin.qq.com", "weixin.qq.com",
    # 搜索/作者页/书目检索结果页（可能混入同作者其他版次，不能作为本书版次/字段证据）
    "search.dangdang.com", "book.cppinfo.cn/so/",
)
_NOISE_URL_TOKENS = (
    "periodicalarticle", "openjournal", "clcbooks.asp", "cbs_zys_books.asp", "xuekebooks.asp", "booklist",
    "book_list", "searchresult", "search.asp", "list.asp", "category.asp", "/search/", "search/result",
    "result3", "so.asp", "/journals/", "/journal/", "/article/", "downloadfile", "download.aspx", "download.jsp",
    "_content/download", "down.jsp", "downfile", "uploadfile", ".pdf", "jwc", "/jw/", "jwc.", "jwc_",
    "book.cppinfo.cn/so", "/so/home/", "search.dangdang.com", "mp.weixin.qq.com",
)
_NOISE_TITLE_TOKENS = (
    "评《", "研究——评", "政策梳理", "书评", "读后感", "期刊", "论文", "征稿", "投稿", "教学大纲", "教学计划",
    "培养方案", "课程公示", "课程大纲", "教学日历", "汇总表", "目录索引", "书目索引", "中图法", "采购目录",
    "图书列表", "搜索结果", "开题报告", "文献综述", "课程表", "教学安排", "教材选用", "教材征订", "课程名称",
    "教材信息", "开课", "教学班", "学期",
)
_TEACHING_HINT_TOKENS = ("课程", "教学", "大纲", "培养方案", "教材", "公示", "选课", "教务", "开课")


def normalize_binding(value: Any) -> str | None:
    """装帧同义归一：平装-胶订/胶订平装/平装胶订/平装 → 平装；硬精装/精装 → 精装。"""
    s = clean_text(value, max_len=24, multiline=False)
    if not s:
        return None
    s2 = s.replace(" ", "").replace("－", "-").replace("—", "-").replace("–", "-")
    s2 = re.sub(r"^[（(]|[）)]$", "", s2)
    if "精装" in s2 or "硬壳" in s2 or "硬面" in s2:
        return "精装"
    if "平装" in s2 or "胶订" in s2 or "胶装" in s2:
        return "平装"
    if len(s2) <= 6:
        return s2
    return None


def normalize_edition(value: Any) -> str | None:
    """版次归一：'1' / '版次：1' / '第1版' / '第 1 版' → '第1版'；其他形态保留清洗结果。"""
    s = clean_text(value, max_len=60, multiline=False)
    if not s:
        return None
    # “第X轮/第X届/第X次印刷/印次”不是版次；不得把“第十轮规划教材”等当成“第10版”
    if re.search(r"(?:第\s*[\d一二三四五六七八九十]+\s*(?:轮|届|次|批)|印次)", s) and not re.search(
        r"(?:版次\s*[:：]?\s*\d{1,2}|第\s*\d{1,2}\s*版)", s
    ):
        return None
    s = re.sub(r"^版次\s*[:：]?\s*", "", s)
    m = re.search(r"第\s*(\d{1,2})\s*版", s)
    if m:
        return f"第{int(m.group(1))}版"
    m = re.match(r"^(\d{1,2})(?:\s*版)?$", s)
    if m:
        return f"第{int(m.group(1))}版"
    return s[:20]


def _norm_edition(value: Any) -> str | None:
    return normalize_edition(value)


def _strip_marketing_title(text: str) -> str:
    s = text
    for word in _MARKETING_WORDS:
        s = s.replace(word, " ")
    # 去掉版次/印次标记（版次由 edition_statement 承载）
    s = re.sub(r"[（(]\s*(?:第\s*)?\d{1,2}\s*版\s*[）)]", " ", s)
    s = re.sub(r"\s*第\s*\d{1,2}\s*版\s*", " ", s)
    s = re.sub(r"\s*第\s*\d{1,2}\s*次印刷\s*", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" -—–·•|:：,，。;；")
    return s


def _split_series_title(text: str) -> tuple[str | None, str]:
    """拆分“丛书/系列名 + 核心书名”：仅当分隔符前含 系列/丛书/教材/规划/套装/文库 时拆分。"""
    m = re.search(r"\s*(——|—|–|\||：|:|·|•|/)\s*", text)
    if not m:
        return None, text
    prefix = text[: m.start()].strip(" -—–·•|:：,，。;；")
    rest = text[m.end():].strip(" -—–·•|:：,，。;；")
    if not prefix or not rest:
        return None, text
    if any(k in prefix for k in ("系列", "丛书", "教材", "规划", "套装", "文库")) and len(prefix) >= 4:
        return prefix, rest
    return None, text


def normalize_title_core(title: Any) -> dict:
    """标题归一：去营销词/版次标记/丛书前缀，返回 {raw, core, series, cleaned}。"""
    cleaned = clean_text(title, max_len=500, multiline=False)
    if not cleaned:
        return {"raw": "", "core": "", "series": None, "cleaned": ""}
    cleaned = _strip_label(cleaned, ("书名", "正书名", "题名"))
    marked = _strip_marketing_title(cleaned)
    series, remainder = _split_series_title(marked)
    core = _strip_marketing_title(remainder if series else marked)
    core = re.sub(r"\s+", " ", core).strip(" -—–·•|:：,，。;；")
    return {"raw": cleaned, "core": core or marked or cleaned, "series": series, "cleaned": marked or cleaned}


def _title_compatible(cores: list[str]) -> bool:
    norms = [normalize_for_match(c) for c in cores if normalize_for_match(c)]
    if len(norms) <= 1:
        return True
    for i in range(len(norms)):
        for j in range(i + 1, len(norms)):
            a, b = norms[i], norms[j]
            if a not in b and b not in a:
                return False
    return True


def _source_title_cores(source: dict) -> list[str]:
    cores: list[str] = []
    title = source.get("title") or ""
    if title:
        cores.append(normalize_for_match(normalize_title_core(title)["core"]))
    for line in _source_full_text(source).splitlines()[:15]:
        line = line.strip()
        if not line or len(line) > 120:
            continue
        m = re.search(r"(?:书名|题名|正书名)\s*[:：]\s*(.+)$", line)
        if m:
            cores.append(normalize_for_match(normalize_title_core(m.group(1))["core"]))
    return [c for c in cores if c]


def parse_author_value(raw: Any) -> list[dict]:
    """解析作者值（字符串/列表/含角色括号/占位符），返回 [{name, role}]；占位符忽略。"""
    tokens: list[Any] = []
    if raw is None:
        return []
    if isinstance(raw, str):
        text = clean_text(raw, max_len=300, multiline=False)
        if not text:
            return []
        text = re.sub(r"^(?:副主编|主编|编著|编译|编者|作者|著者|译者)\s*[:：]\s*", "", text).strip()
        default_role = "作者"
        m_role = _TRAILING_ROLE_RE.search(text)
        if m_role:
            head = text[: m_role.start()].strip(" ,，、;；/|")
            # 括号角色（“李为民（主编）”）留给逐 token 解析；纯结尾角色词（“李康,贺佳 编”）统一作默认角色
            if head:
                default_role = _ROLE_NORMALIZE.get(m_role.group(1), m_role.group(1))
                text = head
        for part in re.split(r"[、,，;；/|]+|\s{2,}", text):
            part = part.strip()
            if not part:
                continue
            # 中文姓名常以单个空格分隔（“李康 贺佳”“毛瑛 高广颖 周尚成”“易利华 主编”）
            if " " in part and not re.search(r"[（(]", part):
                sub = part.split()
                if len(sub) >= 2 and all(re.fullmatch(r"[\u4e00-\u9fff·]{1,6}", x) or x in _AUTHOR_ROLE_WORDS for x in sub):
                    i = 0
                    while i < len(sub):
                        if sub[i] in _AUTHOR_ROLE_WORDS and tokens:
                            tokens[-1] = f"{tokens[-1]}（{sub[i]}）"
                        else:
                            tokens.append(sub[i])
                        i += 1
                    continue
            tokens.append(part)
    elif isinstance(raw, dict):
        tokens = [raw]
    elif isinstance(raw, list):
        tokens = raw
    else:
        return []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in tokens:
        name = ""
        role = ""
        if isinstance(item, dict):
            name = clean_text(item.get("name"), max_len=80, multiline=False) or ""
            role = clean_text(item.get("role"), max_len=16, multiline=False) or ""
        elif isinstance(item, str):
            s = item.strip()
            if s in _AUTHOR_ROLE_WORDS:
                continue
            m = re.match(r"^(.+?)\s*[（(]\s*([^）)]{1,12})\s*[）)]\s*$", s)
            if m:
                name, role = m.group(1).strip(), m.group(2).strip()
            else:
                m2 = re.match(r"^(.+?)\s*(副主编|主编|编者|编著|作者|译者|编译|著者|校订|审校)$", s)
                if m2:
                    name, role = m2.group(1).strip(), m2.group(2).strip()
                else:
                    name = s
        if not name:
            continue
        name = re.sub(r"^(?:作者|著者)\s*[:：]\s*", "", name).strip()
        if not name or name.lower() in _AUTHOR_PLACEHOLDERS:
            continue
        if any(p in name for p in ("暂无", "未知", "佚名", "待定", "未署名")) and len(name) <= 8:
            continue
        if role:
            role = _ROLE_ALIASES.get(role, role)
            role = _ROLE_NORMALIZE.get(role, role)
        if not role:
            role = default_role
        key = (name.lower(), role)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "role": role})
        if len(out) >= 20:
            break
    return out


_AUTHOR_INSTITUTION_TOKENS = (
    "出版社", "大学", "学院", "医院", "公司", "中心", "委员会", "编辑部", "编委会", "研究所", "协会", "学会",
)
_AUTHOR_LABEL_RE = re.compile(r"(?:^|\n)\s*(?:作者|著者|编者|主编|副主编|译者|编)\s*[:：|]\s*([^\n]{1,120})")


def _detect_authors_from_source(source: dict) -> list[tuple[str, list[dict]]]:
    """从来源页中按“作者/著者/编者/主编：”标签检测作者列表（用于作者超集兜底）。"""
    text = _source_full_text(source)
    out: list[tuple[str, list[dict]]] = []
    seen: set[frozenset[str]] = set()
    for m in _AUTHOR_LABEL_RE.finditer(text):
        raw = m.group(1).strip()
        raw = re.split(r"[|｜]|\s*(?:出版社|出版时间|出版年月|ISBN|定价|页数|页码|裝幀|装帧|开本)\s*[:：]?", raw)[0].strip()
        if not raw:
            continue
        parsed = [
            a
            for a in parse_author_value(raw)
            if len(a["name"]) <= 8 and not any(k in a["name"] for k in _AUTHOR_INSTITUTION_TOKENS)
        ]
        if not parsed:
            continue
        key = frozenset(a["name"].lower() for a in parsed)
        if key in seen:
            continue
        seen.add(key)
        out.append((raw, parsed))
    return out


def _author_names(authors: Any) -> list[str]:
    out: list[str] = []
    for item in authors or []:
        if isinstance(item, dict):
            n = clean_text(item.get("name"), max_len=80, multiline=False)
        else:
            n = clean_text(item, max_len=80, multiline=False)
        if n and n not in out:
            out.append(n)
    return out


def source_resolution_rank(source: dict) -> int:
    """解析差异时的来源优先级：官方/官方商城(0) > 图书馆/高优先详情页(1) > 权威书目(2) > 销售平台(3) > 其他(4)。"""
    st = str(source.get("source_type") or "")
    host = _host_of(str(source.get("url") or ""))
    if st == "publisher_official":
        return 0
    if any(tok in host for tok in ("302edu", "suning")):
        return 0
    if st == "library_catalog":
        return 1
    if any(tok in host for tok in _PREFERRED_DETAIL_TOKENS):
        return 1
    if st == "authoritative_bibliography":
        return 2
    if st == "bookseller":
        return 3
    return 4


def rank_for_field(source: dict, field: str | None = None) -> int:
    """按字段用途取来源优先级。

    - publish_date（同年月份）严格按 rules 优先级：出版社官网 > 图书馆 > 权威书目 > 销售平台 > 其他；
    - 其它字段：出版社官方 > 图书馆/苏宁自营商品详情页 > 高优先详情页(权威书目/主流销售/馆配) >
      302edu（数据质量参差，降级）> 其它权威书目 > 其他销售 > 其他公开。
      注：302edu/Suning 的“丛书页/非本书页”会在 resolve_conflicts 中按书名核心/ISBN 识别并排除出非核心字段。
    """
    st = str(source.get("source_type") or "")
    host = _host_of(str(source.get("url") or ""))
    if field == "publish_date":
        return {"publisher_official": 0, "library_catalog": 1, "authoritative_bibliography": 2, "bookseller": 3}.get(st, 4)
    if st == "publisher_official":
        return 0
    if st == "library_catalog":
        return 1
    if "suning" in host:
        return 0
    if "302edu" in host:
        return 2
    if any(tok in host for tok in _PREFERRED_DETAIL_TOKENS):
        return 1
    if st == "authoritative_bibliography":
        return 2
    if st == "bookseller":
        return 3
    return 4


def _is_nonbook_302edu_or_suning(source: dict, isbn13: str | None, core_norm: str) -> bool:
    """识别 302edu/Suning 的“丛书页/非本书详情页”：用于在非核心字段上降级/排除。

    仅当页面标题含本书书名核心，或 URL/标题含当前 ISBN 时，才视为本书详情页。
    """
    url = str(source.get("url") or "")
    host = _host_of(url)
    if not ("302edu" in host or "suning" in host):
        return False
    title = str(source.get("title") or "")
    title_norm = normalize_for_match(title)
    url_norm = normalize_for_match(url)
    if isbn13 and (isbn13 in url_norm or isbn13 in title_norm):
        return False
    if core_norm and core_norm in title_norm:
        return False
    return True


def _rank_of(sources: list[dict], url: str) -> int:
    key = url_identity(url)
    for src in sources:
        if url_identity(src.get("url")) == key:
            return source_resolution_rank(src)
    return 9


def _best_source(sources: list[dict], predicate: Callable[[dict], bool]) -> dict | None:
    matches = [s for s in sources if predicate(s)]
    if not matches:
        return None
    matches.sort(key=lambda s: (source_resolution_rank(s), int(s.get("index") or 0)))
    return matches[0]


# -- 字段候选检测（用于服务端兜底解析与 resolved_differences） ---------------
def _detect_field(source: dict, field: str) -> list[tuple[str, str]]:
    """在单个来源中检测字段候选值（仅明确标注的，避免误抓正文/推荐位），返回 [(value, quote)]。"""
    text = _source_full_text(source)
    out: list[tuple[str, str]] = []
    if field == "binding":
        for m in re.finditer(r"(?:装帧|裝幀|装订|裝訂|包装|包\s*装|binding)\s*[:：]?\s*([^\n，。；;、]{1,24})", text, re.I):
            norm = normalize_binding(m.group(1))
            if norm:
                out.append((norm, m.group(0).strip()[:60]))
                break
        if not out:
            for m in re.finditer(r"(平装[-\s]?胶订|胶订平装|平装胶订|平装|精装|硬精装|平装本|精装本)", text):
                norm = normalize_binding(m.group(1))
                if norm:
                    out.append((norm, m.group(0)))
                    break
    elif field == "pages":
        for m in re.finditer(r"(?:页数|頁數|页码|頁碼|总页数|總頁數|pages?)\s*[:：|]?\s*(\d{1,5})", text, re.I):
            v = clean_pages(m.group(1))
            if v:
                out.append((v, m.group(0).strip()[:60]))
                break
        if not out:
            for m in re.finditer(r"(\d{2,5})\s*页", text):
                v = clean_pages(m.group(1))
                if v:
                    out.append((v, m.group(0).strip()[:60]))
                    break
    elif field == "price":
        for m in re.finditer(
            r"(?:定价|定價|原价|原價|单价|單價|零售价|码洋)\s*[:：]?\s*(?:人民币|RMB|CNY|￥|¥)?\s*(\d+(?:\.\d+)?)",
            text,
            re.I,
        ):
            v = clean_price(m.group(1))
            if v:
                out.append((v, m.group(0).strip()[:60]))
                break
    elif field == "publish_date":
        pats = [
            r"(?:出版时间|出版年月|出版日期|出版年)\s*[:：|]?\s*((?:18|19|20)\d{2}(?:0[1-9]|1[0-2])|(?:18|19|20)\d{2}(?:\s*[年\-/.]\s*\d{1,2})?(?:\s*[月\-/.]\s*\d{1,2})?)",
            r"((?:18|19|20)\d{2})\s*年\s*(\d{1,2})\s*月",
            r"((?:18|19|20)\d{2})\s*[-/.]\s*(\d{1,2})(?:\s*[-/.]\s*(\d{1,2}))?",
        ]
        for pat in pats:
            for m in re.finditer(pat, text):
                raw = m.group(0)
                if pat == pats[0]:
                    cand = m.group(1)
                elif pat == pats[1]:
                    cand = f"{m.group(1)}-{m.group(2)}"
                else:
                    cand = m.group(0)
                v = clean_publish_date(cand)
                if v:
                    out.append((v, raw.strip()[:60]))
                    break
            if out:
                break
    elif field == "edition_statement":
        # 只认可“版次：X”“第X版”“YYYY年M月第X版”；不把正文“第7版《…》”当成本书版次
        for m in re.finditer(r"版次\s*[:：]?\s*(\d{1,2})", text):
            out.append((f"第{int(m.group(1))}版", m.group(0).strip()))
            break
        if not out:
            title = clean_text(source.get("title"), max_len=300, multiline=False) or ""
            m = re.search(r"第\s*(\d{1,2})\s*版", title)
            if m:
                out.append((f"第{int(m.group(1))}版", title))
        if not out:
            m = re.search(r"\d{4}\s*年\s*\d{1,2}\s*月\s*第\s*(\d{1,2})\s*版", text)
            if m:
                out.append((f"第{int(m.group(1))}版", m.group(0).strip()))
    return out


def _support_sources(field: str, value: Any, sources: list[dict]) -> list[dict]:
    """找出支持某候选值的真实来源（按来源优先级排序）。"""
    matched: list[dict] = []
    for src in sources:
        text = _source_full_text(src)
        ok = False
        if field in ("binding", "pages", "price", "publish_date", "edition_statement"):
            detected = [v for v, _q in _detect_field(src, field)]
            if field == "publish_date":
                ok = str(value) in detected or _date_in_text(str(value), text)
            elif field == "binding":
                ok = normalize_binding(value) in detected if detected else normalize_binding(value) == normalize_binding(src.get("title"))
            elif field == "pages":
                ok = str(value) in detected or _pages_in_text(str(value), text)
            elif field == "price":
                if detected:
                    try:
                        target = float(str(value))
                        ok = any(abs(float(v) - target) < 1e-6 for v in detected)
                    except ValueError:
                        ok = False
                if not ok:
                    ok = _price_in_text(str(value), text)
            elif field == "edition_statement":
                ok = normalize_edition(value) in detected
        elif field == "title":
            ok = _generic_in_text("title", str(value), normalize_for_match(text))
        elif field == "authors":
            ok = _authors_in_text(value, normalize_for_match(text))
        elif field == "publisher":
            ok = _publisher_in_text(str(value), normalize_for_match(text))
        elif field == "set_name":
            ok = _generic_in_text("set_name", str(value), normalize_for_match(text))
        else:
            ok = _verify_field_value(field, value, src, None).get("ok", False)
        if ok:
            matched.append(src)
    matched.sort(key=lambda s: (rank_for_field(s, field), int(s.get("index") or 0)))
    return matched


def _quote_for_value(field: str, value: Any, source: dict) -> str | None:
    text = _source_full_text(source)
    if field in ("binding", "pages", "price", "publish_date", "edition_statement"):
        detected = _detect_field(source, field)
        for v, q in detected:
            same = False
            if field == "publish_date":
                same = v == str(value)
            elif field == "binding":
                same = normalize_binding(v) == normalize_binding(value)
            elif field == "price":
                same = v == str(value) or _price_in_text(str(value), v)
            else:
                same = v == str(value)
            if same and q:
                return q[:200]
        return (str(value) if isinstance(value, str) and value in text else None)
    if field == "title":
        core = normalize_for_match(normalize_title_core(value)["core"])
        title = clean_text(source.get("title"), max_len=300, multiline=False) or ""
        if title and core and core == normalize_for_match(normalize_title_core(title)["core"]):
            return title[:200]
        for line in text.splitlines():
            line = line.strip()
            if line and core and core in normalize_for_match(line):
                return line[:200]
        return None
    if field == "authors":
        names = [normalize_for_match(n) for n in _author_names(value)]
        if names:
            for line in text.splitlines():
                line = line.strip()
                if line and all(n in normalize_for_match(line) for n in names):
                    return line[:200]
        return None
    if field in ("publisher", "set_name"):
        vnorm = normalize_for_match(value)
        if vnorm:
            for line in text.splitlines():
                line = line.strip()
                if line and vnorm in normalize_for_match(line):
                    return line[:200]
        return None
    return None


def _server_mapping(field: str, value: Any, source: dict | None, *, rule: str, quote: str | None = None) -> dict | None:
    if source is None:
        return None
    return {
        "field": field,
        "source_index": source.get("index"),
        "url": source.get("url"),
        "source_type": source.get("source_type"),
        "title": source.get("title") or "",
        "quote": quote if quote is not None else _quote_for_value(field, value, source),
        "quote_raw": quote if quote is not None else _quote_for_value(field, value, source),
        "quote_ok": True,
        "verified_by": "server_resolved",
        "remapped": False,
        "remap_from": None,
        "value": value,
        "reason": rule,
        "coverage": None,
    }


def _dedupe_values(values: list[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for v in values:
        s = clean_text(v, max_len=200, multiline=False, allow_nullish_check=False) if not isinstance(v, (dict, list)) else None
        if s is None:
            continue
        key = normalize_for_match(s)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= 8:
            break
    return out


def _sources_for_values(field: str, values: list[str], sources: list[dict], extra_urls: list[str]) -> list[str]:
    urls: list[str] = []

    def add(u: str | None) -> None:
        if u and u.startswith(("http://", "https://")) and u not in urls:
            urls.append(u)

    for v in values:
        for src in _support_sources(field, v, sources):
            add(src.get("url"))
    for u in extra_urls or []:
        add(u)
    return urls[:8]


def _resolve_publish_date(values: list[str], sources: list[dict], extra_urls: list[str]) -> dict:
    parsed: list[dict] = []
    for v in values:
        m = re.match(r"^(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?$", v.strip())
        if not m:
            continue
        year = int(m.group(1))
        precision = 3 if m.group(3) else (2 if m.group(2) else 1)
        sup = _support_sources("publish_date", v, sources)
        best = sup[0] if sup else None
        parsed.append(
            {
                "value": v,
                "year": year,
                "precision": precision,
                "rank": rank_for_field(best, "publish_date") if best else 99,
                "source": best,
            }
        )
    if not parsed:
        return {"kind": "ignored"}
    by_year: dict[int, list[dict]] = {}
    for p in parsed:
        by_year.setdefault(p["year"], []).append(p)
    supported_years = [y for y, items in by_year.items() if any(i["source"] is not None for i in items)]
    if not supported_years:
        return {"kind": "ignored"}
    high_years = [y for y in supported_years if min(i["rank"] for i in by_year[y]) <= 2]
    all_urls = _sources_for_values("publish_date", values, sources, extra_urls)
    if len(supported_years) > 1:
        if len(high_years) == 1:
            chosen_year = high_years[0]
            items = by_year[chosen_year]
            # 同年内：先按来源优先级（publisher_official > library > authoritative > bookseller > other），
            # 同优先级再取更精确（YYYY-MM-DD > YYYY-MM > YYYY）。Lead 校准：PMPH 2016-03 胜过权威库 2016-04-01。
            chosen = sorted(items, key=lambda p: (p["rank"], -p["precision"]))[0]
            return {
                "kind": "resolved",
                "chosen": chosen["value"],
                "chosen_source": chosen["source"],
                "values": values,
                "sources": all_urls,
                "rule": "ignored_low_priority_year",
                "override": True,
            }
        return {
            "kind": "unresolved",
            "values": [p["value"] for p in parsed],
            "sources": all_urls,
            "rule": "year_diff",
        }
    chosen_year = supported_years[0]
    items = by_year[chosen_year]
    chosen = sorted(items, key=lambda p: (p["rank"], -p["precision"]))[0]
    same_rank = [p for p in items if p["rank"] == chosen["rank"]]
    rule = (
        "precision"
        if len(same_rank) > 1 and chosen["precision"] > min(p["precision"] for p in same_rank)
        else "same_year_priority"
    )
    return {
        "kind": "resolved",
        "chosen": chosen["value"],
        "chosen_source": chosen["source"],
        "values": values,
        "sources": all_urls,
        "rule": rule,
        "override": True,
    }


def _resolve_simple_priority(field: str, values: list[str], sources: list[dict], extra_urls: list[str]) -> dict:
    """binding/pages/price：非版本字段；按来源优先级取，不阻断。"""
    candidates: list[dict] = []
    norm_fn = {"binding": normalize_binding, "pages": lambda v: clean_pages(v), "price": lambda v: clean_price(v)}.get(field)
    for v in values:
        nv = norm_fn(v) if norm_fn else v
        if nv in (None, ""):
            continue
        sup = _support_sources(field, nv, sources)
        best = sup[0] if sup else None
        candidates.append(
            {
                "raw": v,
                "value": str(nv),
                "rank": source_resolution_rank(best) if best else 99,
                "source": best,
            }
        )
    if not candidates:
        return {"kind": "ignored"}
    # 同值合并：按 (rank, index) 选最佳来源
    candidates.sort(key=lambda c: (c["rank"], int(c["source"].get("index") or 0) if c["source"] else 99))
    chosen = candidates[0]
    urls = _sources_for_values(field, [c["value"] for c in candidates], sources, extra_urls)
    # “平装 vs 精装”不是同义：只有归一后相同（平装-胶订/胶订平装/平装胶订 → 平装）才记 binding_synonym
    raw_norms = {normalize_binding(v) for v in values if normalize_binding(v)}
    rule = "binding_synonym" if (field == "binding" and len(raw_norms) == 1) else "priority"
    return {
        "kind": "resolved",
        "chosen": chosen["value"],
        "chosen_source": chosen["source"],
        "values": [c["raw"] for c in candidates],
        "sources": urls,
        "rule": rule,
        "override": True,
    }


def _resolve_edition(values: list[str], sources: list[dict], extra_urls: list[str]) -> dict:
    norms: list[str] = []
    for v in values:
        nv = normalize_edition(v)
        if nv:
            norms.append(nv)
    norms = list(dict.fromkeys(norms))
    if not norms:
        return {"kind": "ignored"}
    # 只认真实来源支持的版次候选：模型把“第十轮/第10轮”误读成“第10版”或来自推荐位/他书页的候选应被忽略
    supports = {n: _support_sources("edition_statement", n, sources) for n in norms}
    supported = [n for n in norms if supports.get(n)]
    if supported:
        norms = supported
    all_urls = _sources_for_values("edition_statement", norms, sources, extra_urls)
    if len(norms) > 1:
        # 若只有一个候选得到较高优先级来源（出版社/图书馆/权威书目/主流销售详情页）支持，
        # 其余候选只来自低优先级/推荐位页面（如公众号书单、其他公开文章），则按优先级取信，
        # 避免“另一本书的版次”造成假冲突；两个候选都有详情页支持时仍保持待核对。
        strong = [
            n
            for n in norms
            if any(source_resolution_rank(s) <= 3 for s in supports.get(n, []))
        ]
        if len(strong) == 1:
            chosen = strong[0]
            sup = supports.get(chosen, [])
            return {
                "kind": "resolved",
                "chosen": chosen,
                "chosen_source": sup[0] if sup else None,
                "values": values,
                "sources": all_urls,
                "rule": "edition_priority",
                "override": True,
            }
        return {"kind": "unresolved", "values": norms, "sources": all_urls, "rule": "edition_diff"}
    chosen = norms[0]
    sup = _support_sources("edition_statement", chosen, sources)
    return {
        "kind": "resolved",
        "chosen": chosen,
        "chosen_source": sup[0] if sup else None,
        "values": values,
        "sources": all_urls,
        "rule": "edition_normalized",
        "override": True,
    }


def _resolve_title(values: list[str], sources: list[dict], extra_urls: list[str], model_title: str | None) -> dict:
    raws: list[str] = [v for v in values if v and normalize_for_match(v)]
    if model_title and normalize_for_match(model_title) and model_title not in raws:
        raws.append(model_title)
    if not raws:
        return {"kind": "ignored"}
    infos = [normalize_title_core(raw) for raw in raws]
    cores = [i["core"] for i in infos if i["core"]]
    if not cores:
        return {"kind": "ignored"}
    all_urls = _sources_for_values("title", cores, sources, extra_urls)
    if not _title_compatible(cores):
        return {"kind": "unresolved", "values": raws, "sources": all_urls, "rule": "title_diff"}
    # 仅保留在真实来源中可验证的 core
    verified: list[str] = []
    for core in cores:
        if core not in verified and _support_sources("title", core, sources):
            verified.append(core)
    if not verified:
        verified = cores
    # 优先采用模型给出的核心书名（若可验证）；否则取较短核心书名
    model_info = normalize_title_core(model_title) if model_title else None
    chosen = None
    if model_info and model_info["core"] in verified:
        chosen = model_info["core"]
    else:
        src_cores = set()
        for src in sources:
            src_cores.update(_source_title_cores(src))
        exact = [c for c in verified if normalize_for_match(c) in src_cores]
        pool = exact or verified
        chosen = sorted(pool, key=lambda c: (len(normalize_for_match(c)), c))[0]
    sup = _support_sources("title", chosen, sources)
    # 丛书名提取（优先取模型标题/冲突值中的系列前缀）
    series_candidates: list[str] = []
    for info in infos:
        s = info.get("series")
        if s and s not in series_candidates:
            series_candidates.append(s)
    series = None
    for cand in series_candidates:
        if _support_sources("set_name", cand, sources):
            series = cand
            break
    return {
        "kind": "resolved",
        "chosen": chosen,
        "chosen_source": sup[0] if sup else None,
        "values": raws,
        "sources": all_urls,
        "rule": "title_series_or_marketing",
        "override": True,
        "series": series,
    }


def _resolve_authors(values: list[Any], sources: list[dict], extra_urls: list[str], model_authors: list[dict] | None) -> dict:
    candidates: list[list[dict]] = []
    raw_texts: list[str] = []
    for v in values:
        parsed = parse_author_value(v)
        if parsed:
            candidates.append(parsed)
            raw_texts.append(str(v))
    model_parsed = parse_author_value(model_authors) if model_authors else []
    if model_parsed:
        candidates.append(model_parsed)
        raw_texts.append("、".join(a["name"] for a in model_parsed))
    # 去重（按姓名集合）
    unique: list[list[dict]] = []
    seen_sets: set[frozenset[str]] = set()
    for parsed in candidates:
        names = frozenset(a["name"].lower() for a in parsed)
        if not names or names in seen_sets:
            continue
        seen_sets.add(names)
        unique.append(parsed)
    if not unique:
        return {"kind": "ignored"}
    sets = [frozenset(a["name"].lower() for a in parsed) for parsed in unique]
    comparable = True
    for i in range(len(sets)):
        for j in range(i + 1, len(sets)):
            if not (sets[i] <= sets[j] or sets[j] <= sets[i]):
                comparable = False
                break
        if not comparable:
            break
    all_names = list(dict.fromkeys(a["name"] for parsed in unique for a in parsed))
    all_urls = _sources_for_values("authors", all_names, sources, extra_urls)
    if not comparable:
        return {"kind": "unresolved", "values": raw_texts, "sources": all_urls, "rule": "author_diff"}
    # 取超集：并集；角色优先保留模型给出的角色，其次冲突值中解析出的角色
    role_map: dict[str, str] = {}
    for a in model_parsed or []:
        role_map.setdefault(a["name"].lower(), a["role"] or "作者")
    for parsed in unique:
        for a in parsed:
            role_map.setdefault(a["name"].lower(), a["role"] or "作者")
    # 模型作者顺序优先，其次冲突值顺序
    ordered_names = _author_names(model_parsed) if model_parsed else []
    for n in all_names:
        if n.lower() not in {x.lower() for x in ordered_names}:
            ordered_names.append(n)
    chosen = [{"name": n, "role": role_map.get(n.lower(), "作者")} for n in ordered_names if n]
    sup = _support_sources("authors", chosen, sources)
    return {
        "kind": "resolved",
        "chosen": chosen,
        "chosen_source": sup[0] if sup else None,
        "values": raw_texts,
        "sources": all_urls,
        "rule": "author_superset_or_placeholder",
        "override": True,
    }


def _resolve_publisher(values: list[str], sources: list[dict], extra_urls: list[str], model_publisher: str | None) -> dict:
    raws = [v for v in values if v and normalize_for_match(v)]
    if model_publisher and model_publisher not in raws:
        raws.append(model_publisher)
    if not raws:
        return {"kind": "ignored"}

    def norm_pub(v: str) -> str:
        s = re.sub(r"\s+", "", v)
        for suf in _PUBLISHER_SUFFIXES:
            if s.endswith(suf) and len(s) > len(suf) + 3:
                s = s[: -len(suf)]
        return normalize_for_match(s)

    norms = {norm_pub(v) for v in raws if norm_pub(v)}
    all_urls = _sources_for_values("publisher", raws, sources, extra_urls)
    if len(norms) > 1:
        return {"kind": "unresolved", "values": raws, "sources": all_urls, "rule": "publisher_diff"}
    # 同出版社（含公司后缀差异）：优先模型值（若可验证），否则取可验证且较短的名称
    chosen = None
    if model_publisher and _support_sources("publisher", model_publisher, sources):
        chosen = model_publisher
    if chosen is None:
        verified = [v for v in raws if _support_sources("publisher", v, sources)]
        pool = verified or raws
        chosen = sorted(pool, key=lambda v: (len(v), v))[0]
    sup = _support_sources("publisher", chosen, sources)
    return {
        "kind": "resolved",
        "chosen": chosen,
        "chosen_source": sup[0] if sup else None,
        "values": raws,
        "sources": all_urls,
        "rule": "publisher_normalized",
        "override": True,
    }


def _resolve_set(values: list[str], sources: list[dict], extra_urls: list[str], model_value: str | None) -> dict:
    raws = [v for v in values if v and normalize_for_match(v)]
    if model_value and model_value not in raws:
        raws.append(model_value)
    if not raws:
        return {"kind": "ignored"}
    norms = [normalize_for_match(v) for v in raws]
    all_urls = _sources_for_values("set_name", raws, sources, extra_urls)
    compatible = True
    for i in range(len(norms)):
        for j in range(i + 1, len(norms)):
            if norms[i] not in norms[j] and norms[j] not in norms[i]:
                compatible = False
    if not compatible:
        return {"kind": "unresolved", "values": raws, "sources": all_urls, "rule": "set_diff"}
    verified = [v for v in raws if _support_sources("set_name", v, sources)]
    pool = verified or raws
    chosen = sorted(pool, key=lambda v: (len(normalize_for_match(v)), v))[0]
    sup = _support_sources("set_name", chosen, sources)
    return {
        "kind": "resolved",
        "chosen": chosen,
        "chosen_source": sup[0] if sup else None,
        "values": raws,
        "sources": all_urls,
        "rule": "set_normalized",
        "override": True,
    }


def _resolve_volume(field: str, values: list[str], sources: list[dict], extra_urls: list[str]) -> dict:
    vals: list[str] = []
    for v in values:
        nv = clean_int(v, min_value=0, max_value=999)
        if nv is not None and str(nv) not in vals:
            vals.append(str(nv))
    if not vals:
        return {"kind": "ignored"}
    all_urls = _sources_for_values(field, vals, sources, extra_urls)
    if len(vals) > 1:
        return {"kind": "unresolved", "values": vals, "sources": all_urls, "rule": "volume_diff"}
    return {"kind": "resolved", "chosen": vals[0], "chosen_source": None, "values": vals, "sources": all_urls, "rule": "volume_same", "override": False}


def resolve_conflicts(
    raw_conflicts: list[dict],
    *,
    sources: list[dict],
    cleaned_book: dict,
    model_authors: list[dict] | None = None,
    isbn13: str | None = None,
    allow_overrides: bool = True,
) -> dict:
    """对模型声明的 conflicts + 服务端检测差异做归一化。

    返回 {unresolved: [...], resolved_differences: [...], overrides: {field: {...}}, warnings: [...]}。
    - version-critical 且真正不同 → unresolved；
    - 非版本字段 / 可归一化差异 → resolved_differences，不阻断；
    - overrides 给出服务端选择的最终值 + 真实来源映射（供物化）。
    """
    diff_map: dict[str, dict] = {}

    def add_diff(field: str, values: list[Any], urls: list[str]) -> None:
        entry = diff_map.setdefault(field, {"values": [], "sources": []})
        for v in values:
            if not isinstance(v, (dict, list)):
                s = clean_text(v, max_len=200, multiline=False, allow_nullish_check=False)
                if s and s not in entry["values"]:
                    entry["values"].append(s)
        for u in urls or []:
            if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in entry["sources"]:
                entry["sources"].append(u)

    for c in raw_conflicts or []:
        if isinstance(c, dict):
            add_diff(_canonical_field(c.get("field")), list(c.get("values") or []), list(c.get("sources") or []))

    # 非核心字段（装帧/页数/定价/日期/版次）的来源池：
    # 1) 排除 302edu/Suning 的丛书页/非本书页（如“全国县级医院系列实用手册”系列页的“页数 84 / 装帧 精装”不能当《医院院长手册》的数据）；
    # 2) 排除标题明确是另一本书（另一 ISBN）的推荐位/合集页（如京东“内科学第十版 978…710 … 医学统计学”）。
    core_norm = normalize_for_match(normalize_title_core(cleaned_book.get("title"))["core"])
    excluded_noncore = {
        s.get("index")
        for s in sources
        if _is_nonbook_302edu_or_suning(s, isbn13, core_norm) or _title_has_other_isbn(s, isbn13)
    }
    noncore_sources = [s for s in sources if s.get("index") not in excluded_noncore]

    # 服务端补充检测：非版本字段 + 同日期的年份/精度 + 版次
    for field in ("binding", "pages", "price", "publish_date", "edition_statement"):
        per_value: dict[str, list[dict]] = {}
        for src in noncore_sources:
            for v, _q in _detect_field(src, field):
                key = v
                per_value.setdefault(key, []).append(src)
        model_val = cleaned_book.get(field)
        if field == "publish_date":
            model_norm = clean_publish_date(model_val) if model_val else None
            if model_norm and model_norm not in per_value:
                sup = _support_sources("publish_date", model_norm, noncore_sources)
                if sup:
                    per_value.setdefault(model_norm, []).extend(sup)
            if len(per_value) >= 2 or (model_norm and per_value and model_norm not in per_value):
                add_diff(field, list(per_value.keys()), [s.get("url") for srcs in per_value.values() for s in srcs])
        elif field == "edition_statement":
            model_norm = normalize_edition(model_val) if model_val else None
            if model_norm and model_norm not in per_value:
                sup = _support_sources("edition_statement", model_norm, noncore_sources)
                if sup:
                    per_value.setdefault(model_norm, []).extend(sup)
            if len(per_value) >= 2 or (model_norm is None and per_value):
                add_diff(field, list(per_value.keys()), [s.get("url") for srcs in per_value.values() for s in srcs])
        else:
            norm_fn = {"binding": normalize_binding, "pages": lambda v: clean_pages(v), "price": lambda v: clean_price(v)}[field]
            model_norm = norm_fn(model_val) if model_val else None
            if model_norm and model_norm not in per_value:
                sup = _support_sources(field, model_norm, noncore_sources)
                if sup:
                    per_value.setdefault(model_norm, []).extend(sup)
            if len(per_value) >= 2 or (model_norm is None and per_value):
                add_diff(field, list(per_value.keys()), [s.get("url") for srcs in per_value.values() for s in srcs])

    # 模型值仅由被排除的 302edu/Suning 丛书页/非本书页支持 → 也纳入差异解析，以便丢弃（如 84 页/精装）
    for field in ("binding", "pages", "price"):
        model_val = cleaned_book.get(field)
        if model_val in (None, ""):
            continue
        norm_fn = {"binding": normalize_binding, "pages": lambda v: clean_pages(v), "price": lambda v: clean_price(v)}[field]
        model_norm = norm_fn(model_val)
        if not model_norm:
            continue
        if _support_sources(field, model_norm, noncore_sources):
            continue
        excluded_support = _support_sources(field, model_norm, sources)
        if excluded_support:
            add_diff(field, [str(model_val)], [s.get("url") for s in excluded_support])

    # 服务端作者兜底：模型作者是来源作者集合的真子集（漏作者/占位）时升级为超集
    model_authors_clean = model_authors if model_authors is not None else (cleaned_book.get("authors") or [])
    model_names = {
        str(a.get("name") or "").lower() for a in (model_authors_clean or []) if isinstance(a, dict) and a.get("name")
    }
    if model_names:
        supersets: list[tuple[dict, str, list[dict], frozenset[str]]] = []
        for src in sources:
            for raw_text, parsed in _detect_authors_from_source(src):
                names = frozenset(a["name"].lower() for a in parsed)
                if len(names) > len(model_names) and model_names < names and len(names) <= 6:
                    supersets.append((src, raw_text, parsed, names))
        if supersets:
            names_sets = [s[3] for s in supersets]
            comparable = all(
                a <= b or b <= a for i, a in enumerate(names_sets) for b in names_sets[i + 1 :]
            )
            if comparable:
                supersets.sort(key=lambda s: (rank_for_field(s[0], "authors"), int(s[0].get("index") or 0)))
                raw_texts = ["、".join(str(a.get("name")) for a in model_authors_clean if isinstance(a, dict))]
                raw_texts += [s[1] for s in supersets]
                add_diff("authors", raw_texts, [s[0].get("url") for s in supersets])

    unresolved: list[dict] = []
    resolved: list[dict] = []
    overrides: dict[str, dict] = {}
    warnings: list[dict] = []

    for field, diff in diff_map.items():
        values = [v for v in diff["values"] if v is not None]
        urls = list(diff["sources"])
        if not values:
            continue
        model_val = cleaned_book.get(field)

        if field in NON_VERSION_DIFF_FIELDS:
            # 非版本字段：永不阻断
            chosen = None
            chosen_src = None
            rule = "kept_model"
            if field in ("binding", "pages", "price"):
                norm_fn = {"binding": normalize_binding, "pages": lambda v: clean_pages(v), "price": lambda v: clean_price(v)}[field]
                model_norm = norm_fn(model_val) if model_val else None
                # 把模型原值也纳入候选（用于判断“平装 vs 精装”是真差异，以及识别仅由丛书页支持的值）
                resolve_values = list(values)
                if model_val not in (None, "") and str(model_val) not in resolve_values:
                    resolve_values.append(str(model_val))
                r = _resolve_simple_priority(field, resolve_values, noncore_sources, urls)
                if r.get("kind") == "resolved":
                    chosen = r["chosen"]
                    chosen_src = r.get("chosen_source")
                    urls = r["sources"]
                    rule = r["rule"]
                model_supported = _support_sources(field, model_norm, noncore_sources) if model_norm else []
                # 模型值有“更严格更高优先级”来源支持时，不被低优先级来源覆盖
                if chosen and model_norm and model_supported:
                    chosen_rank = rank_for_field(chosen_src, field) if isinstance(chosen_src, dict) else 99
                    model_rank = rank_for_field(model_supported[0], field)
                    if model_rank < chosen_rank:
                        chosen = model_norm
                        chosen_src = model_supported[0]
                        rule = "model_value_higher_priority"
                chosen_supported = (
                    bool(_support_sources(field, chosen, noncore_sources)) if chosen is not None else False
                )
                if chosen is not None and not chosen_supported:
                    chosen = None
                    chosen_src = None
                if chosen is None:
                    # 模型值无任何“本书详情页”支持（只来自被排除的丛书页/非本书页）→ 丢弃，避免 84 页/精装误写
                    if model_val not in (None, "") and not model_supported:
                        rule = "dropped_unreliable_source"
                        warnings.append(
                            {
                                "code": "unreliable_source_value_dropped",
                                "message": f"字段 {field} 仅由丛书页/非本书源支持，已丢弃（不写入）",
                                "field": field,
                            }
                        )
                        if allow_overrides:
                            overrides[field] = {"drop": True, "value": None, "mapping": None, "rule": rule}
                    else:
                        chosen = model_norm if model_supported else None
                        chosen_src = model_supported[0] if model_supported else None
                        rule = "kept_model" if chosen else "no_reliable_source"
                entry = {
                    "field": field,
                    "values": values,
                    "sources": urls[:8],
                    "chosen": chosen,
                    "chosen_source": (chosen_src or {}).get("url") if isinstance(chosen_src, dict) else None,
                    "rule": rule,
                    "model_value": model_val if not isinstance(model_val, (dict, list)) else None,
                }
                resolved.append(entry)
                if allow_overrides and chosen not in (None, ""):
                    mapping = _server_mapping(field, chosen, chosen_src, rule=rule)
                    if mapping is not None:
                        overrides[field] = {"value": chosen, "mapping": mapping, "rule": rule}
                continue
            chosen = clean_text(model_val, max_len=300, multiline=True) if isinstance(model_val, str) else None
            entry = {
                "field": field,
                "values": values,
                "sources": urls[:8],
                "chosen": chosen,
                "chosen_source": None,
                "rule": rule,
                "model_value": model_val if not isinstance(model_val, (dict, list)) else None,
            }
            resolved.append(entry)
            continue

        # ---- version-critical 字段 ----
        if field == "title":
            r = _resolve_title(values, sources, urls, clean_text(model_val, max_len=500, multiline=False) if model_val else None)
        elif field == "authors":
            r = _resolve_authors(values, sources, urls, model_authors if model_authors is not None else cleaned_book.get("authors"))
        elif field == "publisher":
            r = _resolve_publisher(values, sources, urls, clean_text(model_val, max_len=200, multiline=False) if model_val else None)
        elif field == "publish_date":
            r = _resolve_publish_date(values, noncore_sources, urls)
        elif field == "edition_statement":
            r = _resolve_edition(values, noncore_sources, urls)
        elif field == "set_name":
            r = _resolve_set(values, sources, urls, clean_text(model_val, max_len=200, multiline=False) if model_val else None)
        elif field in ("volume_index", "volume_total"):
            r = _resolve_volume(field, values, sources, urls)
        elif field == "volume_label":
            raws = [v for v in values if normalize_for_match(v)]
            r = {"kind": "resolved", "chosen": raws[0], "chosen_source": None, "values": raws, "sources": urls, "rule": "volume_same", "override": False} if len({normalize_for_match(v) for v in raws}) <= 1 else {"kind": "unresolved", "values": raws, "sources": urls, "rule": "volume_label_diff"}
        elif field == "isbn13":
            cleaned_isbns = [clean_isbn(v) for v in values]
            if isbn13 and all(x == isbn13 for x in cleaned_isbns if x):
                r = {"kind": "resolved", "chosen": isbn13, "chosen_source": None, "values": values, "sources": urls, "rule": "isbn_same", "override": False}
            else:
                r = {"kind": "unresolved", "values": values, "sources": urls, "rule": "isbn_diff"}
        else:
            r = {"kind": "unresolved", "values": values, "sources": urls, "rule": "version_diff"}

        if r.get("kind") == "unresolved":
            unresolved.append({"field": field, "values": r.get("values") or values, "sources": r.get("sources") or urls})
            continue
        if r.get("kind") != "resolved":
            continue

        chosen = r.get("chosen")
        chosen_src = r.get("chosen_source")
        rule = r.get("rule") or "resolved"
        entry = {
            "field": field,
            "values": r.get("values") or values,
            "sources": (r.get("sources") or urls)[:8],
            "chosen": chosen if not isinstance(chosen, (dict, list)) else [a["name"] for a in chosen],
            "chosen_source": (chosen_src or {}).get("url") if isinstance(chosen_src, dict) else None,
            "rule": rule,
            "model_value": model_val if not isinstance(model_val, (dict, list)) else None,
        }
        resolved.append(entry)
        if r.get("series") and not cleaned_book.get("set_name"):
            series = r["series"]
            series_src = _best_source(sources, lambda s, sv=series: bool(_support_sources("set_name", sv, [s])))
            mapping = _server_mapping("set_name", series, series_src, rule="title_series_extracted")
            if mapping is not None:
                overrides["set_name"] = {"value": series, "mapping": mapping, "rule": "title_series_extracted"}
        if not allow_overrides or not r.get("override"):
            continue
        value = chosen
        if value in (None, "", []):
            continue
        if field == "authors":
            mapping = _server_mapping("authors", value, chosen_src or _best_source(sources, lambda s, v=value: _authors_in_text(v, _source_norm(s))), rule=rule)
        elif field == "title":
            mapping = _server_mapping("title", value, chosen_src or _best_source(sources, lambda s, v=value: _generic_in_text("title", v, _source_norm(s))), rule=rule)
        elif field == "publisher":
            mapping = _server_mapping("publisher", value, chosen_src or _best_source(sources, lambda s, v=value: _publisher_in_text(v, _source_norm(s))), rule=rule)
        elif field in ("binding", "pages", "price", "publish_date", "edition_statement"):
            mapping = _server_mapping(field, value, chosen_src or _best_source(sources, lambda s, f=field, v=value: bool(_support_sources(f, v, [s]))), rule=rule)
        elif field == "set_name":
            mapping = _server_mapping("set_name", value, chosen_src or _best_source(sources, lambda s, v=value: _generic_in_text("set_name", v, _source_norm(s))), rule=rule)
        else:
            mapping = None
        overrides[field] = {"value": value, "mapping": mapping, "rule": rule}

    return {
        "unresolved": unresolved,
        "resolved_differences": resolved,
        "overrides": overrides,
        "warnings": warnings,
    }


def _sanitize_model_resolved(ai: dict, sources: list[dict], existing_fields: set[str]) -> list[dict]:
    """清洗模型可选的 resolved_differences，仅作审计补充（不参与决策）。"""
    raw_list = ai.get("resolved_differences")
    if not isinstance(raw_list, list):
        return []
    out: list[dict] = []
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        field = _canonical_field(entry.get("field"))
        if field in existing_fields or field not in (NON_VERSION_DIFF_FIELDS | VERSION_CONFLICT_FIELDS):
            continue
        values = _dedupe_values(entry.get("values") or [])
        if not values:
            continue
        chosen = entry.get("chosen")
        chosen_text = clean_text(chosen, max_len=200, multiline=False, allow_nullish_check=False) if not isinstance(chosen, (dict, list)) else None
        # 仅作审计补充：chosen 必须能在真实来源中找到依据，否则丢弃（不覆盖服务端决策）
        if chosen_text and not _support_sources(field, chosen_text, sources):
            continue
        urls = [u for u in _iter_urls(entry.get("sources") or entry.get("urls")) if url_identity(u)]
        out.append(
            {
                "field": field,
                "values": values,
                "sources": urls[:6],
                "chosen": chosen_text,
                "chosen_source": None,
                "rule": "model_declared",
                "model_value": chosen_text,
            }
        )
        if len(out) >= 6:
            break
    return out


# ---------------------------------------------------------------------------
# 主评估函数
# ---------------------------------------------------------------------------
def _bool_present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def evaluate_ai_result(
    *,
    ai: dict,
    sources: list[dict],
    isbn13: str,
    isbn10: str | None = None,
    mode: str = "search_api",
    existing: dict | None = None,
    retrieved_at: str | None = None,
    raw_barcode: str | None = None,
) -> dict:
    """校验模型输出并给出可采用字段、状态、证据与审计信息（不访问数据库）。

    ``existing`` 快照键：info_status、manual_fields、authors、fields、old_sources、
    old_evidence、old_conflicts、old_candidates、has_facts。
    """
    validate_ai_structure(ai)
    warnings: list[dict] = []
    existing = existing or {}
    old_fields: dict = existing.get("fields") or {}
    old_authors: list = existing.get("authors") or []
    manual_fields: list[str] = [str(x) for x in (existing.get("manual_fields") or []) if x]
    manual_set = set(manual_fields)
    old_sources: list[dict] = [s for s in (existing.get("old_sources") or []) if isinstance(s, dict)]
    old_source_fields: set[str] = set()
    for src in old_sources:
        u = str(src.get("url") or "").strip()
        fld = _canonical_field(src.get("field"))
        if u.startswith(("http://", "https://")) and fld in FIELD_SOURCE_FIELDS:
            old_source_fields.add(fld)
    prev_status = str(existing.get("info_status") or INFO_QUERYING)
    has_old_facts = bool(existing.get("has_facts"))
    stamp = retrieved_at or format_utc()

    model_match_status = normalize_match_status(ai.get("match_status"))
    if model_match_status not in ("matched", "ambiguous", "not_found"):
        raise AIResponseError(
            f"模型输出的 match_status 非法：{ai.get('match_status')!r}",
            code="schema_error",
            retryable=True,
            user_message="模型返回的 JSON 结构不符合约定",
        )

    raw_model_isbn = ai.get("isbn13")
    model_isbn = clean_isbn(str(raw_model_isbn)) if raw_model_isbn is not None else ""
    isbn_mismatch = model_isbn != isbn13

    raw_book = ai.get("book")
    cleaned_book = clean_book(raw_book if isinstance(raw_book, dict) else {})

    # 字段来源校验（即使不采纳也保留审计）
    mapping_info = validate_field_mappings(ai, sources, cleaned_book, isbn13=isbn13, mode=mode)
    warnings.extend(mapping_info["warnings"])
    mappings_by_field: dict[str, dict] = mapping_info["by_field"]
    mappings: list[dict] = mapping_info["mappings"]

    conflict_info = validate_conflicts(ai, sources, mode=mode, manual_fields=manual_set)
    raw_conflicts: list[dict] = conflict_info["conflicts"]
    warnings.extend(conflict_info["warnings"])

    if isbn_mismatch:
        effective = "isbn_mismatch"
    elif model_match_status == "ambiguous":
        effective = "ambiguous"
    elif model_match_status == "not_found":
        effective = "not_found"
    else:
        effective = "matched"

    cand_info = validate_candidates(
        ai,
        sources,
        isbn13=isbn13,
        enabled=effective in ("ambiguous", "isbn_mismatch"),
        mode=mode,
        main_title=cleaned_book.get("title"),
        main_edition=cleaned_book.get("edition_statement"),
    )
    candidates: list[dict] = cand_info["candidates"]
    warnings.extend(cand_info["warnings"])

    evidence_info = validate_search_evidence(ai, sources, mode=mode)
    search_evidence: list[dict] = evidence_info["evidence"]
    warnings.extend(evidence_info["warnings"])

    classification = clean_classification(ai.get("classification"))
    warnings.extend(classification["warnings"])

    # ---- 冲突归一化/差异解析（v2） -----------------------------------------
    # 只有 version-critical 且真正不同才保留为未解决冲突；装帧/页数/定价/同年月份/作者占位或子集/
    # 丛书前缀标题等进入 resolved_differences，不阻断 complete。服务端兜底，不只依赖模型自觉。
    allow_overrides = len([m for m in mappings if m.get("field") != "isbn13"]) > 0
    resolution = resolve_conflicts(
        raw_conflicts,
        sources=sources,
        cleaned_book=cleaned_book,
        model_authors=cleaned_book.get("authors"),
        isbn13=isbn13,
        allow_overrides=allow_overrides,
    )
    conflicts: list[dict] = resolution["unresolved"]
    resolved_differences: list[dict] = resolution["resolved_differences"]
    overrides: dict[str, dict] = resolution["overrides"]
    warnings.extend(resolution["warnings"])
    conflict_fields: set[str] = {c["field"] for c in conflicts}

    # 模型标题含丛书前缀且 set_name 为空 → 提取丛书名写入（需在来源中可验证；人工锁定则跳过）
    if (
        effective == "matched"
        and not cleaned_book.get("set_name")
        and not any(f in manual_set for f in SET_FIELDS)
        and "set_name" not in conflict_fields
        and "set_name" not in overrides
    ):
        title_info = normalize_title_core(cleaned_book.get("title"))
        series = title_info.get("series")
        if series:
            series_src = _best_source(sources, lambda s, sv=series: _generic_in_text("set_name", sv, _source_norm(s)))
            mapping = _server_mapping("set_name", series, series_src, rule="title_series_extracted")
            if mapping is not None:
                overrides["set_name"] = {"value": series, "mapping": mapping, "rule": "title_series_extracted"}

    # 模型可选的 resolved_differences：仅作审计补充，不参与决策
    existing_diff_fields = {d["field"] for d in resolved_differences} | {c["field"] for c in conflicts}
    resolved_differences.extend(_sanitize_model_resolved(ai, sources, existing_diff_fields))

    # ---- 采纳字段 --------------------------------------------------------
    adopted: dict[str, Any] = {}
    skipped: dict[str, str] = {}
    facts_kept: list[str] = []

    if effective == "matched":
        for field in FACT_FIELDS:
            value = cleaned_book.get(field)
            if field in manual_set:
                skipped[field] = "manual"
                if _bool_present(old_fields.get(field)) or (field == "authors" and old_authors):
                    facts_kept.append(field)
                continue
            if field in conflict_fields:
                skipped[field] = "unresolved_conflict"
                if _bool_present(old_fields.get(field)) or (field == "authors" and old_authors):
                    facts_kept.append(field)
                continue
            if value in (None, "", []):
                skipped[field] = "no_value"
                continue
            mapping = mappings_by_field.get(field)
            if mapping is None:
                skipped[field] = "no_verified_source"
                warnings.append(
                    _warn(
                        "field_not_adopted",
                        f"字段 {field} 缺少可核验来源映射，未采纳",
                        field=field,
                    )
                )
                continue
            final_value = mapping.get("value", value)
            if final_value in (None, "", []):
                skipped[field] = "no_value"
                continue
            adopted[field] = final_value

        # 套书相关字段：任一被人工锁定则整组跳过
        if any(f in manual_set for f in SET_FIELDS):
            for f in SET_FIELDS:
                if f in adopted:
                    skipped[f] = "manual_set"
                    adopted.pop(f, None)

        # 服务端归一化/优先级结果覆盖（如作者取超集、标题取核心、同年月份按优先级、装帧/页数/定价取高优先来源、版次明示值、丛书名提取）
        for field, ov in overrides.items():
            if field in manual_set or field in conflict_fields:
                continue
            if field in SET_FIELDS and any(f in manual_set for f in SET_FIELDS):
                continue
            if ov.get("drop"):
                # 模型值仅由丛书页/非本书源支持 → 丢弃，不写入事实，也不保留其来源映射
                adopted.pop(field, None)
                mappings_by_field.pop(field, None)
                mappings = [m for m in mappings if m.get("field") != field]
                skipped[field] = "unreliable_source"
                continue
            value = ov.get("value")
            mapping = ov.get("mapping")
            if value in (None, "", []):
                continue
            if mapping is None:
                continue
            adopted[field] = value
            mappings_by_field[field] = mapping
            mappings = [m for m in mappings if m.get("field") != field]
            mappings.append(mapping)
            skipped.pop(field, None)
        # 被覆盖字段不再提示 field_not_adopted
        if overrides:
            warnings = [
                w
                for w in warnings
                if not (w.get("code") == "field_not_adopted" and w.get("field") in overrides)
            ]

    # ---- 关键字段来源/缺失 ------------------------------------------------
    def old_key_present(kf: str) -> bool:
        if kf == "authors":
            return bool(old_authors)
        return _bool_present(old_fields.get(kf))

    def effective_present(field: str) -> bool:
        if field == "authors":
            if "authors" in adopted:
                return _bool_present(adopted.get("authors"))
            return bool(old_authors)
        if field in adopted:
            return _bool_present(adopted.get(field))
        return _bool_present(old_fields.get(field))

    key_fields_sourced: dict[str, str | None] = {}
    for kf in KEY_FIELDS:
        if kf in adopted and kf in mappings_by_field:
            key_fields_sourced[kf] = "validated"
        elif kf in manual_set and old_key_present(kf):
            key_fields_sourced[kf] = "manual"
        elif old_key_present(kf) and kf in old_source_fields:
            key_fields_sourced[kf] = "retained_old_source"
        else:
            key_fields_sourced[kf] = None

    key_fields_missing = [kf for kf in KEY_FIELDS if not effective_present(kf)]
    key_fields_unsourced: list[str] = []
    for kf in KEY_FIELDS:
        if kf in conflict_fields:
            continue
        if effective_present(kf) and key_fields_sourced.get(kf) is None:
            key_fields_unsourced.append(kf)
            continue
        model_value = cleaned_book.get(kf)
        if (
            effective == "matched"
            and _bool_present(model_value)
            and kf not in manual_set
            and kf not in adopted
        ):
            key_fields_unsourced.append(kf)

    core_missing = [f for f in CORE_FIELDS if not effective_present(f)]
    evidence_ok = bool(search_evidence)
    core_sources_ok = all(key_fields_sourced.get(kf) is not None and effective_present(kf) for kf in KEY_FIELDS)

    # ---- 状态判定 ----------------------------------------------------------
    needs_review_reasons: list[str] = []
    if effective == "matched":
        for field in [c["field"] for c in conflicts]:
            needs_review_reasons.append(f"unresolved_conflict:{field}")
        if not evidence_ok:
            needs_review_reasons.append("no_search_evidence")
        for kf in key_fields_unsourced:
            needs_review_reasons.append(f"key_field_unsourced:{kf}")
        if needs_review_reasons:
            info_status = INFO_NEEDS_REVIEW
        elif core_missing:
            info_status = INFO_PENDING
        else:
            info_status = INFO_COMPLETE
    elif effective == "ambiguous":
        info_status = INFO_NEEDS_REVIEW
        needs_review_reasons.append("match_status_ambiguous")
        if not evidence_ok:
            needs_review_reasons.append("no_search_evidence")
    elif effective == "isbn_mismatch":
        info_status = INFO_NEEDS_REVIEW
        needs_review_reasons.append("isbn_mismatch")
        if model_isbn:
            needs_review_reasons.append(f"model_isbn:{model_isbn}")
        if not evidence_ok:
            needs_review_reasons.append("no_search_evidence")
    else:  # not_found
        if mode == "web_tools" and not sources:
            info_status = INFO_NEEDS_REVIEW
            needs_review_reasons.append("no_real_tool_evidence")
        elif has_old_facts:
            info_status = INFO_NEEDS_REVIEW
            needs_review_reasons.append("not_found_keep_old_facts")
        else:
            info_status = INFO_NOT_FOUND

    # 无真实工具来源的 web_tools：没有任何真实检索来源时一定待核对（不是 complete / not_found）
    if mode == "web_tools" and not sources:
        if "no_real_tool_evidence" not in needs_review_reasons:
            needs_review_reasons.append("no_real_tool_evidence")
        info_status = INFO_NEEDS_REVIEW

    # ---- sources_json（仅已采纳事实字段的来源映射） --------------------------
    sources_json: list[dict] = []
    if effective == "matched":
        for field in FACT_FIELDS:
            if field not in adopted:
                continue
            mapping = mappings_by_field.get(field)
            if not mapping:
                continue
            sources_json.append(
                {
                    "field": field,
                    "url": mapping.get("url"),
                    "source_type": mapping.get("source_type") or rules.classify_source(mapping.get("url") or ""),
                    "retrieved_at": stamp,
                    "quote": mapping.get("quote"),
                }
            )

    # ---- 审计输出 ---------------------------------------------------------
    validation_checks = {
        "isbn_input": isbn13,
        "isbn_model": model_isbn or None,
        "isbn_match": not isbn_mismatch,
        "model_match_status": model_match_status,
        "effective_match_status": effective,
        "sources_count": len(sources),
        "search_evidence_count": len(search_evidence),
        "field_sources_valid": len([m for m in mappings if m["field"] != "isbn13"]),
        "field_sources_dropped": len(mapping_info["dropped"]),
        "conflicts_count": len(conflicts),
        "conflict_fields": [c["field"] for c in conflicts],
        "resolved_differences_count": len(resolved_differences),
        "resolved_differences_fields": [d["field"] for d in resolved_differences],
        "candidates_count": len(candidates),
        "key_fields_sourced": key_fields_sourced,
        "key_fields_missing": key_fields_missing,
        "key_fields_unsourced": key_fields_unsourced,
        "core_missing": core_missing,
        "evidence_ok": evidence_ok,
        "core_sources_ok": core_sources_ok,
        "facts_adopted": [f for f in FACT_FIELDS if f in adopted],
        "facts_kept": facts_kept,
        "manual_fields": manual_fields,
        "skipped_fields": skipped,
        "previous_info_status": prev_status,
        "existing_has_facts": has_old_facts,
        "mode": mode,
    }

    return {
        "match_status": effective,
        "model_match_status": model_match_status,
        "isbn_mismatch": isbn_mismatch,
        "model_isbn": model_isbn or None,
        "isbn13": isbn13,
        "info_status": info_status,
        "needs_review_reasons": needs_review_reasons,
        "adopted_fields": adopted,
        "skipped_fields": skipped,
        "facts_kept": facts_kept,
        "sources_json": sources_json,
        "mappings": mappings,
        "mappings_by_field": mappings_by_field,
        "dropped_mappings": mapping_info["dropped"],
        "conflicts": conflicts,
        "resolved_differences": resolved_differences,
        "candidates": candidates,
        "search_evidence": search_evidence,
        "classification": classification,
        "key_fields_sourced": key_fields_sourced,
        "key_fields_missing": key_fields_missing,
        "key_fields_unsourced": key_fields_unsourced,
        "core_missing": core_missing,
        "core_sources_ok": core_sources_ok,
        "evidence_ok": evidence_ok,
        "warnings": warnings,
        "checks": validation_checks,
        "previous_info_status": prev_status,
        "existing_has_facts": has_old_facts,
        "retrieved_at": stamp,
    }
