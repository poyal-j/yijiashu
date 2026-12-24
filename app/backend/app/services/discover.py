"""V1.1 发现：月度调研、推荐反馈、想买清单与 AI 重点候选。

设计要点（对应产品设计方案 5.7 / 6.7 / 11.3）：
- 月报由 AI 联网检索生成；每条正式推荐必须有可追溯来源 URL；不编造、不把重印当新版；
- 服务端做二次校验：类型白名单、URL 合法性、与馆藏/历史推荐/想买清单去重、关联馆藏校验；
- 月报写入 research_reports / recommendations；用户「想买/忽略」写入 recommendation_feedback 与 wishlist_items；
- AI 重点候选只进入 key_candidates，**绝不自动改 edition.key_flag**，必须由人确认才能设为重点；
- 资料查询用「首次建库预算」，月度调研用「月度预算」；超预算自动暂停并留下失败状态；
- 自动月报默认每月 1 日 02:00（北京时间）；worker 定期检查；同一月份 official 仅一条（DB 部分唯一索引 + 服务检查）。
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..constants import (
    BUDGET_BUCKET_MONTHLY,
    KEY_CANDIDATE_DISMISSED,
    KEY_CANDIDATE_KEYED,
    KEY_CANDIDATE_PENDING,
    PURPOSE_MONTHLY_RESEARCH,
    RECOMMENDATION_ACTIVE,
    RECOMMENDATION_IGNORED,
    RECOMMENDATION_WANTED,
    RESEARCH_REPORT_EMPTY,
    RESEARCH_REPORT_FAILED,
    RESEARCH_REPORT_RUNNING,
    RESEARCH_REPORT_SUCCEEDED,
    RESEARCH_TRIGGER_AUTO,
    RESEARCH_TRIGGER_MANUAL,
    COPY_ON_SHELF,
    RESEARCH_TYPE_LABELS,
    RESEARCH_TYPE_ORDER,
    WISHLIST_PURCHASED,
    WISHLIST_WANTED,
)
from ..db import SessionLocal, utcnow
from ..errors import AppError, bad_request, conflict, not_found
from ..models import (
    AiUsage,
    Copy,
    Edition,
    KeyCandidate,
    Recommendation,
    RecommendationFeedback,
    ResearchReport,
    ShelfLevel,
    User,
    WishlistItem,
)
from . import notify as notify_service
from .audit import record_audit
from .budget import get_ai_settings, get_budget_summary
from .deepseek import DeepSeekClient, DeepSeekError
from .pricing import price_model_usage
from .rules import compute_missing_fields, get_authors
from .serializers import _category_names, _cover_url, _tag_names, book_list_item, copy_dict

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
PROMPT_VERSION = "monthly_research_v1"
MAX_RECOMMENDATIONS = 20
MAX_KEY_CANDIDATES = 5
# 关注方向/候补池匹配时忽略过于宽泛、无区分度的分类与标签（否则“其他/综合类/教材”会占满候补池）
GENERIC_FOCUS_TERMS = {
    "其他",
    "其他类",
    "综合",
    "综合类",
    "综合图书",
    "未分类",
    "教材",
    "标准",
    "图书",
    "书籍",
    "读物",
    "考试",
    "习题",
    "其他版本",
}
RECOMMENDATION_TYPES = set(RESEARCH_TYPE_ORDER)
REPORT_STATUS_LABELS = {
    RESEARCH_REPORT_RUNNING: "生成中",
    RESEARCH_REPORT_SUCCEEDED: "已生成",
    RESEARCH_REPORT_EMPTY: "无新增推荐",
    RESEARCH_REPORT_FAILED: "生成失败",
}
TRIGGER_LABELS = {RESEARCH_TRIGGER_MANUAL: "手动生成", RESEARCH_TRIGGER_AUTO: "每月自动"}
WISHLIST_STATUS_LABELS = {WISHLIST_WANTED: "想买", WISHLIST_PURCHASED: "已购买"}
KEY_CANDIDATE_STATUS_LABELS = {
    KEY_CANDIDATE_PENDING: "待确认",
    KEY_CANDIDATE_KEYED: "已设为重点",
    KEY_CANDIDATE_DISMISSED: "已忽略",
}


# ---------------------------------------------------------------------------
# 小工具：时间、文本、URL、ISBN
# ---------------------------------------------------------------------------
def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def beijing_now(now: datetime | None = None) -> datetime:
    return _as_utc(now).astimezone(SHANGHAI_TZ)


def current_period(now: datetime | None = None) -> str:
    return beijing_now(now).strftime("%Y-%m")


def _clean_text(value: Any, *, limit: int = 500) -> str:
    if value is None:
        return ""
    text = "".join(ch if (ch >= " " or ch in "\n\t") else " " for ch in str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _normalize_key(text: Any) -> str:
    value = _clean_text(text, limit=300).lower()
    value = re.sub(r"[\s\u3000]+", "", value)
    value = re.sub(r"[《》〈〉\"'“”‘’·•,，.。:：;；!！?？()（）\[\]【】\-—_/\\]", "", value)
    return value


def _isbn_digits(value: Any) -> str:
    raw = re.sub(r"[^0-9Xx]", "", str(value or ""))
    return raw.upper()


def _valid_isbn13(value: str) -> str | None:
    digits = _isbn_digits(value)
    if len(digits) != 13 or not digits.isdigit() or not digits.startswith(("978", "979", "977")):
        return None
    total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(digits[:12]))
    check = (10 - total % 10) % 10
    return digits if check == int(digits[12]) else None


def _valid_source_url(value: Any) -> str | None:
    """只接受可公开访问的 http/https URL；拒绝内网/本机/带凭据/非标准协议的来源。"""
    raw = _clean_text(value, limit=500)
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".localdomain")):
        return None
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            return None
    except ValueError:
        # 非 IP 主机名：必须是含点的公网域名（或单标签测试域名由调用方测试桩使用？生产拒绝单标签）
        if "." not in host:
            return None
        if host.endswith((".example", ".test", ".invalid")):
            return None
    return raw


def _fingerprint(kind: str, title: str, authors: list[str], isbn13: str | None, edition: str | None) -> str:
    base = "|".join(
        [
            kind,
            _normalize_key(title),
            _normalize_key("、".join(authors)),
            isbn13 or "",
            _normalize_key(edition or ""),
        ]
    )
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:40]


def _source_hosts(urls: list[str]) -> list[str]:
    hosts: list[str] = []
    for url in urls:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
        if host and host not in hosts:
            hosts.append(host)
    return hosts[:8]


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------
def _author_names(edition: Edition) -> list[str]:
    return [str(item.get("name") or "").strip() for item in get_authors(edition) if str(item.get("name") or "").strip()]


def _edition_brief(edition: Edition) -> dict:
    names = _author_names(edition)
    return {
        "id": edition.id,
        "isbn13": edition.isbn13,
        "title": edition.title,
        "authors": names,
        "author_text": "、".join(names),
        "edition_statement": edition.edition_statement,
        "cover_url": _cover_url(edition, thumb=True),
        "key_flag": bool(edition.key_flag),
    }


def _report_summary(report: ResearchReport, *, created_by_name: str | None = None) -> dict:
    return {
        "id": report.id,
        "period": report.period,
        "trigger": report.trigger,
        "trigger_label": TRIGGER_LABELS.get(report.trigger, report.trigger),
        "is_official": bool(report.is_official),
        "status": report.status,
        "status_label": REPORT_STATUS_LABELS.get(report.status, report.status),
        "summary": report.summary,
        "model": report.model,
        "prompt_version": report.prompt_version,
        "cost_estimate": round(float(report.cost_estimate or 0.0), 6),
        "error": report.error,
        "counts": report.counts_json if isinstance(report.counts_json, dict) else {},
        "attempt_count": int(report.attempt_count or 1),
        "max_attempts": int(report.max_attempts or 1),
        "next_retry_at": report.next_retry_at,
        "failure_notified_at": report.failure_notified_at,
        "notify_error": report.notify_error,
        "created_by": report.created_by,
        "created_by_name": created_by_name,
        "created_at": report.created_at,
        "started_at": report.started_at,
        "finished_at": report.finished_at,
        "window_start": report.window_start,
        "window_end": report.window_end,
    }


def _recommendation_payload(
    rec: Recommendation,
    *,
    feedback: RecommendationFeedback | None,
    wishlist_item: WishlistItem | None,
    related: list[Edition],
) -> dict:
    return {
        "id": rec.id,
        "report_id": rec.report_id,
        "type": rec.type,
        "type_label": RESEARCH_TYPE_LABELS.get(rec.type, rec.type),
        "title": rec.title,
        "authors": rec.authors_json if isinstance(rec.authors_json, list) else [],
        "publisher": rec.publisher,
        "publish_date": rec.publish_date,
        "edition": rec.edition,
        "isbn13": rec.isbn13,
        "source_urls": rec.source_urls_json if isinstance(rec.source_urls_json, list) else [],
        "source_hosts": _source_hosts(rec.source_urls_json if isinstance(rec.source_urls_json, list) else []),
        "reason": rec.reason,
        "priority": rec.priority,
        "related_editions": [_edition_brief(edition) for edition in related],
        "status": rec.status,
        "feedback": feedback.decision if feedback is not None else None,
        "wishlist_item_id": wishlist_item.id if wishlist_item is not None else None,
        "wishlist_status": wishlist_item.status if wishlist_item is not None else None,
        "created_at": rec.created_at,
    }


def _key_candidate_payload(candidate: KeyCandidate, edition: Edition | None) -> dict:
    return {
        "id": candidate.id,
        "report_id": candidate.report_id,
        "edition_id": candidate.edition_id,
        "reason": candidate.reason,
        "source_urls": candidate.source_urls_json if isinstance(candidate.source_urls_json, list) else [],
        "status": candidate.status,
        "status_label": KEY_CANDIDATE_STATUS_LABELS.get(candidate.status, candidate.status),
        "decided_by": candidate.decided_by,
        "decided_at": candidate.decided_at,
        "created_at": candidate.created_at,
        "edition": (
            {**book_list_item(edition), "key_flag": bool(edition.key_flag)} if edition is not None else None
        ),
    }


def _wishlist_item_payload(item: WishlistItem, *, names: dict[int, str]) -> dict:
    return {
        "id": item.id,
        "source": item.source,
        "source_label": "月报推荐" if item.source == "monthly" else "手动添加",
        "recommendation_id": item.recommendation_id,
        "title": item.title,
        "authors": item.authors_json if isinstance(item.authors_json, list) else [],
        "publisher": item.publisher,
        "isbn13": item.isbn13,
        "source_url": item.source_url,
        "note": item.note,
        "status": item.status,
        "status_label": WISHLIST_STATUS_LABELS.get(item.status, item.status),
        "purchased_at": item.purchased_at,
        "purchased_by": item.purchased_by,
        "purchased_by_name": names.get(item.purchased_by) if item.purchased_by else None,
        "converted_edition_id": item.converted_edition_id,
        "converted_at": item.converted_at,
        "converted_by": item.converted_by,
        "converted_by_name": names.get(item.converted_by) if item.converted_by else None,
        "created_by": item.created_by,
        "created_by_name": names.get(item.created_by) if item.created_by else None,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _user_names(db: Session, rows: list[Any]) -> dict[int, str]:
    ids = {r.created_by for r in rows if getattr(r, "created_by", None)}
    ids |= {r.purchased_by for r in rows if getattr(r, "purchased_by", None)}
    ids |= {r.converted_by for r in rows if getattr(r, "converted_by", None)}
    if not ids:
        return {}
    users = db.scalars(select(User).where(User.id.in_(ids))).all()
    return {u.id: (u.display_name or u.username) for u in users}


def report_detail(db: Session, report: ResearchReport) -> dict:
    created_by_name = None
    if report.created_by:
        user = db.get(User, report.created_by)
        created_by_name = (user.display_name or user.username) if user else None
    recs = list(
        db.scalars(
            select(Recommendation).where(Recommendation.report_id == report.id).order_by(
                Recommendation.priority.asc(), Recommendation.id.asc()
            )
        ).all()
    )
    rec_ids = [r.id for r in recs]
    feedback_map: dict[int, RecommendationFeedback] = {}
    wishlist_map: dict[int, WishlistItem] = {}
    if rec_ids:
        for fb in db.scalars(select(RecommendationFeedback).where(RecommendationFeedback.recommendation_id.in_(rec_ids))).all():
            feedback_map[fb.recommendation_id] = fb
        for item in db.scalars(select(WishlistItem).where(WishlistItem.recommendation_id.in_(rec_ids))).all():
            if item.recommendation_id is not None:
                wishlist_map[item.recommendation_id] = item
    related_ids: set[int] = set()
    for rec in recs:
        if isinstance(rec.related_edition_ids_json, list):
            related_ids.update(int(x) for x in rec.related_edition_ids_json if isinstance(x, int) or str(x).isdigit())
    related_map: dict[int, Edition] = {}
    if related_ids:
        for edition in db.scalars(select(Edition).where(Edition.id.in_(related_ids), Edition.deleted_at.is_(None))).all():
            related_map[edition.id] = edition

    candidates = list(
        db.scalars(select(KeyCandidate).where(KeyCandidate.report_id == report.id).order_by(KeyCandidate.id.asc())).all()
    )
    candidate_editions: dict[int, Edition] = {}
    cand_edition_ids = [c.edition_id for c in candidates]
    if cand_edition_ids:
        for edition in db.scalars(
            select(Edition).where(Edition.id.in_(cand_edition_ids), Edition.deleted_at.is_(None))
        ).all():
            candidate_editions[edition.id] = edition

    return {
        "report": _report_summary(report, created_by_name=created_by_name),
        "recommendations": [
            _recommendation_payload(
                rec,
                feedback=feedback_map.get(rec.id),
                wishlist_item=wishlist_map.get(rec.id),
                related=[related_map[i] for i in (rec.related_edition_ids_json or []) if i in related_map],
            )
            for rec in recs
        ],
        "key_candidates": [
            _key_candidate_payload(candidate, candidate_editions.get(candidate.edition_id)) for candidate in candidates
        ],
    }


def _wishlist_counts(db: Session) -> dict:
    rows = db.execute(select(WishlistItem.status, func.count(WishlistItem.id)).group_by(WishlistItem.status)).all()
    counts = {WISHLIST_WANTED: 0, WISHLIST_PURCHASED: 0}
    for status, count in rows:
        counts[str(status)] = int(count)
    return counts


def _pending_key_candidates(db: Session) -> int:
    return int(
        db.scalar(select(func.count(KeyCandidate.id)).where(KeyCandidate.status == KEY_CANDIDATE_PENDING)) or 0
    )


def _monthly_summary(db: Session, now: datetime | None = None) -> dict:
    summary = get_budget_summary(db, now=now)
    ai = get_ai_settings(db)
    return {
        "monthly_budget_cny": summary["monthly_budget_cny"],
        "monthly_spent_cny": summary["monthly_spent_cny"],
        "monthly_calls": summary["monthly_calls"],
        "budget_paused": summary["budget_paused"]["monthly"],
        "research_enabled": ai["research_enabled"],
        "research_day": ai["research_day"],
        "research_hour": ai["research_hour"],
        "research_focuses": ai["research_focuses"],
    }


def discover_overview(db: Session, *, now: datetime | None = None) -> dict:
    reports = list(db.scalars(select(ResearchReport).order_by(ResearchReport.id.desc()).limit(12)).all())
    user_ids = {r.created_by for r in reports if r.created_by}
    names: dict[int, str] = {}
    if user_ids:
        for user in db.scalars(select(User).where(User.id.in_(user_ids))).all():
            names[user.id] = user.display_name or user.username
    summaries = [_report_summary(r, created_by_name=names.get(r.created_by) if r.created_by else None) for r in reports]
    current = reports[0] if reports else None
    return {
        "reports": summaries,
        "report": report_detail(db, current) if current is not None else None,
        "monthly": _monthly_summary(db, now=now),
        "wishlist_counts": _wishlist_counts(db),
        "pending_key_candidates": _pending_key_candidates(db),
    }


# ---------------------------------------------------------------------------
# 想买清单
# ---------------------------------------------------------------------------
def wishlist_list(db: Session) -> dict:
    items = list(db.scalars(select(WishlistItem).order_by(WishlistItem.id.desc())).all())
    names = _user_names(db, items)
    items.sort(key=lambda item: (0 if item.status == WISHLIST_WANTED else 1, -(item.id or 0)))
    return {
        "items": [_wishlist_item_payload(item, names=names) for item in items],
        "counts": _wishlist_counts(db),
    }


def _normalize_isbn_field(raw: Any) -> str | None:
    digits = _isbn_digits(raw)
    if not digits:
        return None
    return digits[:13]


def _clean_authors(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw_items = re.split(r"[、,，;；/\n]+", raw)
    elif isinstance(raw, (list, tuple)):
        raw_items = list(raw)
    else:
        return []
    result: list[str] = []
    for item in raw_items:
        text = _clean_text(item, limit=80)
        if text and text not in result:
            result.append(text)
        if len(result) >= 12:
            break
    return result


def wishlist_create(db: Session, user: User, payload: dict, *, request_id: str | None = None) -> dict:
    title = _clean_text(payload.get("title"), limit=300)
    if not title:
        raise bad_request("VALIDATION_ERROR", "想买书名不能为空", {"field": "title"})
    authors = _clean_authors(payload.get("authors"))
    publisher = _clean_text(payload.get("publisher"), limit=200) or None
    isbn_raw = payload.get("isbn13")
    isbn13 = _normalize_isbn_field(isbn_raw)
    if isbn_raw and isbn13 is None:
        raise bad_request("VALIDATION_ERROR", "ISBN 格式不正确（仅接受数字/连字符/X）", {"field": "isbn13"})
    source_url_raw = payload.get("source_url")
    source_url = None
    if source_url_raw:
        source_url = _valid_source_url(source_url_raw)
        if source_url is None:
            raise bad_request("VALIDATION_ERROR", "来源链接必须是可公开访问的 http/https 地址", {"field": "source_url"})
    note = _clean_text(payload.get("note"), limit=1000) or None
    # 轻量去重：同 ISBN 或同书名（规范化）且仍在「想买」→ 直接返回已有项，避免重复加购
    existing = None
    if isbn13:
        existing = db.scalar(
            select(WishlistItem).where(WishlistItem.isbn13 == isbn13, WishlistItem.status == WISHLIST_WANTED)
        )
    if existing is None:
        norm_title = _normalize_key(title)
        for item in db.scalars(select(WishlistItem).where(WishlistItem.status == WISHLIST_WANTED)).all():
            if _normalize_key(item.title) == norm_title and norm_title:
                existing = item
                break
    if existing is not None:
        return {"item": _wishlist_item_payload(existing, names=_user_names(db, [existing])), "created": False}
    item = WishlistItem(
        source="manual",
        recommendation_id=None,
        title=title,
        authors_json=authors,
        publisher=publisher,
        isbn13=isbn13,
        source_url=source_url,
        note=note,
        status=WISHLIST_WANTED,
        created_by=user.id,
    )
    db.add(item)
    db.flush()
    record_audit(
        db,
        user.id,
        "discover.wishlist.add",
        "wishlist",
        item.id,
        after={"title": item.title, "source": item.source, "isbn13": item.isbn13},
        request_id=request_id,
    )
    db.commit()
    return {"item": _wishlist_item_payload(item, names=_user_names(db, [item])), "created": True}


def wishlist_update(db: Session, user: User, item_id: int, payload: dict, *, request_id: str | None = None) -> dict:
    item = db.get(WishlistItem, item_id)
    if item is None:
        raise not_found("想买条目不存在")
    before = {"status": item.status, "note": item.note}
    patch = {k: v for k, v in payload.items() if v is not None or k == "note"}
    if "note" in patch:
        item.note = _clean_text(patch["note"], limit=1000) or None
    if "status" in patch and patch["status"] in {WISHLIST_WANTED, WISHLIST_PURCHASED}:
        new_status = patch["status"]
        if new_status == WISHLIST_PURCHASED and item.status != WISHLIST_PURCHASED:
            item.status = WISHLIST_PURCHASED
            item.purchased_at = utcnow()
            item.purchased_by = user.id
        elif new_status == WISHLIST_WANTED and item.status != WISHLIST_WANTED:
            item.status = WISHLIST_WANTED
            item.purchased_at = None
            item.purchased_by = None
    item.updated_at = utcnow()
    db.flush()
    record_audit(
        db,
        user.id,
        "discover.wishlist.update",
        "wishlist",
        item.id,
        before=before,
        after={"status": item.status, "note": item.note},
        request_id=request_id,
    )
    db.commit()
    return {"item": _wishlist_item_payload(item, names=_user_names(db, [item]))}


def wishlist_delete(db: Session, user: User, item_id: int, *, request_id: str | None = None) -> dict:
    item = db.get(WishlistItem, item_id)
    if item is None:
        raise not_found("想买条目不存在")
    rec = db.get(Recommendation, item.recommendation_id) if item.recommendation_id else None
    if rec is not None and rec.status == RECOMMENDATION_WANTED:
        # 从想买清单移除后，月报推荐恢复为未处理，允许重新加入
        rec.status = RECOMMENDATION_ACTIVE
        fb = db.scalar(select(RecommendationFeedback).where(RecommendationFeedback.recommendation_id == rec.id))
        if fb is not None:
            db.delete(fb)
    record_audit(
        db,
        user.id,
        "discover.wishlist.delete",
        "wishlist",
        item.id,
        before={"title": item.title, "status": item.status, "source": item.source},
        after={"deleted": True},
        request_id=request_id,
    )
    db.delete(item)
    db.commit()
    return {"deleted": True, "id": item_id}


def _wishlist_add_copy(db: Session, user: User, edition: Edition, item: WishlistItem, level_code: str) -> Copy:
    """为已购想买条目在指定架层追加一册（幂等：同一 wishlist 条目复用同一 client_uuid 的复本）。"""
    client_uuid = f"wishlist-{item.id}"
    existing = db.scalar(select(Copy).where(Copy.client_uuid == client_uuid))
    if existing is not None and existing.edition_id == edition.id:
        return existing
    max_order = db.scalar(
        select(func.max(Copy.shelf_order)).where(
            Copy.shelf_level_code == level_code, Copy.status == COPY_ON_SHELF
        )
    )
    copy = Copy(
        edition_id=edition.id,
        status=COPY_ON_SHELF,
        shelf_level_code=level_code,
        shelf_order=int(max_order or 0) + 1,
        acquired_at=utcnow(),
        created_by=user.id,
        client_uuid=client_uuid or f"wishlist-{item.id}-{edition.id}",
    )
    db.add(copy)
    db.flush()
    return copy


def wishlist_convert(
    db: Session, user: User, item_id: int, payload: dict, *, request_id: str | None = None
) -> dict:
    """已购想买条目转馆藏（幂等）。

    - 必须已标记「已购买」；可指定目标架层（在架），或留空=暂不入架（未收藏）；
    - 有合法 ISBN 且馆藏已有同 ISBN 书目：关联已有书目；选择架层时追加一册复本（不新建重复书目）；
    - 无可匹配书目：创建新书目（标题/作者/出版社/ISBN 来自想买条目；不自动调用 AI 查询，可在详情页按需重新获取资料）；
    - 转换成功后在想买条目上记录 converted_edition_id；重复调用直接返回已有书目，不会重复建书/加复本；
    - 转换不会删除想买条目、不自动改已购状态；清单中显示“已转馆藏”与查看入口。
    """
    from .editions import create_manual_edition

    item = db.get(WishlistItem, item_id)
    if item is None:
        raise not_found("想买条目不存在")
    if item.status != WISHLIST_PURCHASED:
        raise bad_request(
            "WISHLIST_NOT_PURCHASED",
            "请先把想买条目标记为「已购买」，再转为馆藏",
            {"field": "status", "current_status": item.status},
        )
    level_code = (payload.get("shelf_level_code") or "").strip().upper() or None
    if level_code:
        level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == level_code))
        if level is None:
            raise bad_request("VALIDATION_ERROR", f"架位 {level_code} 不存在", {"field": "shelf_level_code"})

    if item.converted_edition_id:
        existing = db.get(Edition, item.converted_edition_id)
        if existing is not None and existing.deleted_at is None:
            return {
                "item": _wishlist_item_payload(item, names=_user_names(db, [item])),
                "edition": _edition_brief(existing),
                "created": False,
                "linked_existing": True,
                "duplicate": True,
                "copy": None,
            }
        # 已关联书目被删除：允许重新转换
        item.converted_edition_id = None
        item.converted_at = None
        item.converted_by = None

    isbn13 = _valid_isbn13(item.isbn13) if item.isbn13 else None
    existing_edition: Edition | None = None
    if isbn13:
        existing_edition = db.scalar(
            select(Edition)
            .where(Edition.isbn13 == isbn13, Edition.deleted_at.is_(None))
            .order_by(Edition.id)
            .limit(1)
        )

    created = False
    linked_existing = False
    copy: Copy | None = None
    if existing_edition is not None:
        edition = existing_edition
        linked_existing = True
        if level_code:
            copy = _wishlist_add_copy(db, user, edition, item, level_code)
    else:
        authors = _clean_authors(item.authors_json)
        manual_payload: dict = {
            "title": item.title,
            "authors": [{"name": name, "role": None} for name in authors],
            "publisher": item.publisher,
            "shelf_level_code": level_code,
            "client_uuid": f"wishlist-{item.id}",
            "language": "zh-CN",
        }
        res = create_manual_edition(db, user, manual_payload, request_id=request_id)
        edition = db.get(Edition, res["edition"]["id"])
        assert edition is not None
        created = not bool(res.get("duplicate"))
        if res.get("copy"):
            copy_row = db.get(Copy, res["copy"]["id"])
            copy = copy_row
        if isbn13:
            edition.isbn13 = isbn13
            edition.raw_isbn = isbn13
            edition.isbn10 = None
            manual = list(edition.manual_fields_json or [])
            if "isbn13" not in manual:
                manual.append("isbn13")
            edition.manual_fields_json = sorted(set(manual))
            if item.source_url:
                sources = list(edition.sources_json or [])
                if not any(isinstance(src, dict) and src.get("url") == item.source_url for src in sources):
                    sources.append(
                        {
                            "type": "wishlist",
                            "url": item.source_url,
                            "title": "想买清单来源",
                            "retrieved_at": utcnow().isoformat(),
                        }
                    )
                    edition.sources_json = sources
            edition.missing_fields_json = compute_missing_fields(edition)
            edition.version = int(edition.version or 1) + 1
            edition.updated_at = utcnow()
            db.flush()

    before = {"converted_edition_id": None, "converted_at": None, "status": item.status}
    item.converted_edition_id = edition.id
    item.converted_at = utcnow()
    item.converted_by = user.id
    item.updated_at = utcnow()
    db.flush()
    record_audit(
        db,
        user.id,
        "discover.wishlist.convert",
        "wishlist",
        item.id,
        before=before,
        after={
            "converted_edition_id": edition.id,
            "created_edition": created,
            "linked_existing": linked_existing,
            "isbn13": isbn13,
            "shelf_level_code": level_code,
            "copy_id": copy.id if copy is not None else None,
            "note": "不自动调用 AI 查询；可在书目详情按需重新获取资料",
        },
        request_id=request_id,
    )
    db.commit()
    return {
        "item": _wishlist_item_payload(item, names=_user_names(db, [item])),
        "edition": _edition_brief(edition),
        "created": created,
        "linked_existing": linked_existing,
        "duplicate": False,
        "copy": copy_dict(copy) if copy is not None else None,
    }


# ---------------------------------------------------------------------------
# 推荐反馈
# ---------------------------------------------------------------------------
def feedback_recommendation(
    db: Session, user: User, recommendation_id: int, decision: str, *, request_id: str | None = None
) -> dict:
    if decision not in {"want", "ignore"}:
        raise bad_request("VALIDATION_ERROR", "decision 仅支持 want / ignore", {"field": "decision"})
    rec = db.get(Recommendation, recommendation_id)
    if rec is None:
        raise not_found("推荐条目不存在")
    report = db.get(ResearchReport, rec.report_id)
    if report is None:
        raise not_found("月报不存在")
    fb = db.scalar(select(RecommendationFeedback).where(RecommendationFeedback.recommendation_id == rec.id))
    wishlist_item = db.scalar(select(WishlistItem).where(WishlistItem.recommendation_id == rec.id))
    before = {"status": rec.status, "feedback": fb.decision if fb else None, "wishlist_status": wishlist_item.status if wishlist_item else None}

    if decision == "want":
        if wishlist_item is None:
            source_urls = rec.source_urls_json if isinstance(rec.source_urls_json, list) else []
            wishlist_item = WishlistItem(
                source="monthly",
                recommendation_id=rec.id,
                title=rec.title,
                authors_json=rec.authors_json if isinstance(rec.authors_json, list) else [],
                publisher=rec.publisher,
                isbn13=rec.isbn13,
                source_url=source_urls[0] if source_urls else None,
                note=None,
                status=WISHLIST_WANTED,
                created_by=user.id,
            )
            db.add(wishlist_item)
            db.flush()
        elif wishlist_item.status == WISHLIST_WANTED:
            pass
        rec.status = RECOMMENDATION_WANTED
        if fb is None:
            fb = RecommendationFeedback(recommendation_id=rec.id, decision="want", user_id=user.id)
            db.add(fb)
        else:
            fb.decision = "want"
            fb.user_id = user.id
            fb.updated_at = utcnow()
    else:
        # 忽略：不删除「已购买」记录；仍在想买中的联动条目移除，推荐恢复为已忽略
        if wishlist_item is not None and wishlist_item.status != WISHLIST_PURCHASED:
            db.delete(wishlist_item)
            wishlist_item = None
        rec.status = RECOMMENDATION_IGNORED
        if fb is None:
            fb = RecommendationFeedback(recommendation_id=rec.id, decision="ignore", user_id=user.id)
            db.add(fb)
        else:
            fb.decision = "ignore"
            fb.user_id = user.id
            fb.updated_at = utcnow()
    db.flush()
    record_audit(
        db,
        user.id,
        "discover.recommendation.feedback",
        "recommendation",
        rec.id,
        before=before,
        after={
            "decision": decision,
            "status": rec.status,
            "wishlist_item_id": wishlist_item.id if wishlist_item else None,
            "wishlist_status": wishlist_item.status if wishlist_item else None,
        },
        request_id=request_id,
    )
    db.commit()
    return {
        "report": report_detail(db, report),
        "wishlist_counts": _wishlist_counts(db),
    }


# ---------------------------------------------------------------------------
# 重点候选
# ---------------------------------------------------------------------------
def key_candidates_list(db: Session, *, status: str | None = None, limit: int = 30) -> dict:
    query = select(KeyCandidate).order_by(KeyCandidate.id.desc()).limit(max(1, min(limit, 100)))
    if status in {KEY_CANDIDATE_PENDING, KEY_CANDIDATE_KEYED, KEY_CANDIDATE_DISMISSED}:
        query = query.where(KeyCandidate.status == status)
    else:
        query = query.where(KeyCandidate.status.in_([KEY_CANDIDATE_PENDING, KEY_CANDIDATE_KEYED, KEY_CANDIDATE_DISMISSED]))
    candidates = list(db.scalars(query).all())
    edition_ids = [c.edition_id for c in candidates]
    editions: dict[int, Edition] = {}
    if edition_ids:
        for edition in db.scalars(
            select(Edition).where(Edition.id.in_(edition_ids), Edition.deleted_at.is_(None))
        ).all():
            editions[edition.id] = edition
    # 待确认优先，其次最近决定
    candidates.sort(key=lambda c: (0 if c.status == KEY_CANDIDATE_PENDING else 1, -(c.id or 0)))
    counts = {KEY_CANDIDATE_PENDING: 0, KEY_CANDIDATE_KEYED: 0, KEY_CANDIDATE_DISMISSED: 0}
    for row in db.execute(select(KeyCandidate.status, func.count(KeyCandidate.id)).group_by(KeyCandidate.status)).all():
        counts[str(row[0])] = int(row[1])
    return {
        "items": [_key_candidate_payload(c, editions.get(c.edition_id)) for c in candidates],
        "counts": counts,
        "pending_count": counts[KEY_CANDIDATE_PENDING],
    }


def decide_key_candidate(
    db: Session, user: User, candidate_id: int, decision: str, *, request_id: str | None = None
) -> dict:
    if decision not in {"key", "dismiss"}:
        raise bad_request("VALIDATION_ERROR", "decision 仅支持 key / dismiss", {"field": "decision"})
    candidate = db.get(KeyCandidate, candidate_id)
    if candidate is None:
        raise not_found("重点候选不存在")
    if candidate.status != KEY_CANDIDATE_PENDING:
        raise conflict("KEY_CANDIDATE_DECIDED", "该重点候选已处理，如需调整请到图书详情修改重点标记", {"candidate_id": candidate.id})
    edition = db.get(Edition, candidate.edition_id)
    if edition is None or edition.deleted_at is not None:
        raise not_found("候选关联的书目已不存在")
    before = {
        "candidate_status": candidate.status,
        "edition_key_flag": bool(edition.key_flag),
        "edition_key_source": edition.key_source,
    }
    key_changed = False
    if decision == "key":
        if not edition.key_flag:
            # 人工确认后才设为重点；来源记为 ai_candidate 便于审计区分（不自动改变星标）
            edition.key_flag = True
            edition.key_source = "ai_candidate"
            edition.version += 1
            edition.updated_at = utcnow()
            key_changed = True
        candidate.status = KEY_CANDIDATE_KEYED
    else:
        candidate.status = KEY_CANDIDATE_DISMISSED
    candidate.decided_by = user.id
    candidate.decided_at = utcnow()
    db.flush()
    if key_changed:
        record_audit(
            db,
            user.id,
            "edition.key",
            "edition",
            edition.id,
            before={"key_flag": False, "key_source": None, "via": "ai_candidate"},
            after={"key_flag": True, "key_source": "ai_candidate", "via": "ai_candidate"},
            request_id=request_id,
        )
    record_audit(
        db,
        user.id,
        "discover.key_candidate.decide",
        "key_candidate",
        candidate.id,
        before=before,
        after={
            "candidate_status": candidate.status,
            "edition_key_flag": bool(edition.key_flag),
            "edition_key_source": edition.key_source,
        },
        request_id=request_id,
    )
    db.commit()
    return {
        "candidate": _key_candidate_payload(candidate, edition),
        "edition": _edition_brief(edition),
        "pending_count": _pending_key_candidates(db),
    }


# ---------------------------------------------------------------------------
# 月度调研上下文与提示词
# ---------------------------------------------------------------------------
def _focus_terms(focuses: list[str]) -> list[str]:
    """把关注方向文本拆成可用于匹配的词：去权重/括号/前缀；如 '医院管理:5' → '医院管理'。"""
    terms: list[str] = []
    for raw in focuses or []:
        text = _clean_text(raw, limit=80)
        if not text:
            continue
        text = re.sub(r"[（(][^）)]*[）)]", " ", text)
        text = re.sub(r"[:：]\s*\d+(?:\.\d+)?\s*$", "", text).strip()
        prefix_split = re.match(r"^(?:重点图书|高频标签|关注方向)[:：]\s*(.+)$", text)
        if prefix_split:
            parts = re.split(r"[、,，;；]+", prefix_split.group(1))
        else:
            parts = [text]
        for part in parts:
            term = part.strip().lstrip("#")
            if term in GENERIC_FOCUS_TERMS:
                continue
            if len(term) >= 2 and term not in terms:
                terms.append(term)
    return terms


def _build_key_candidate_pool(
    editions: list[Edition], key_books: list[Edition], focuses: list[str]
) -> dict:
    """确定 AI 重点候选的候补池（非随机全馆藏）。

    规则（服务端确定性预筛，AI 只能从池中选 0–5 本并说明理由）：
    - 与用户已标注为重点的图书有明确关联：同作者 / 同丛书套装 / 同分类 / 同标签；
    - 或与「关注方向」文本匹配（书名 / 作者 / 分类 / 标签）；
    - 已是重点的书不再进入候选池；
    - 没有任何关联信号的书不进入池，避免 AI 随机挑书。
    """
    key_authors: dict[str, Edition] = {}
    key_tags: dict[str, Edition] = {}
    key_sets: dict[int, Edition] = {}
    key_categories: dict[str, Edition] = {}
    key_cat_ids: dict[int, Edition] = {}
    for key_book in key_books:
        for name in _author_names(key_book):
            key_authors.setdefault(_normalize_key(name), key_book)
        for tag in _tag_names(key_book):
            key_tags.setdefault(_normalize_key(tag), key_book)
        if key_book.set_id:
            key_sets.setdefault(key_book.set_id, key_book)
        l1, l2 = _category_names(key_book)
        for label in (l1, l2):
            if label:
                key_categories.setdefault(label, key_book)
        if key_book.category_id:
            key_cat_ids.setdefault(key_book.category_id, key_book)

    terms = _focus_terms(focuses)
    pool: list[dict] = []
    for edition in editions:
        if edition.key_flag:
            continue
        score = 0.0
        signals: list[str] = []
        authors = _author_names(edition)
        shared_authors = [name for name in authors if _normalize_key(name) in key_authors]
        if shared_authors:
            related = key_authors[_normalize_key(shared_authors[0])]
            score += 3.0 * min(2, len(shared_authors))
            signals.append(
                f"与重点图书《{_clean_text(related.title, limit=40)}》同作者（{'、'.join(shared_authors[:3])}）"
            )
        if edition.set_id and edition.set_id in key_sets:
            related = key_sets[edition.set_id]
            score += 2.0
            signals.append(f"与重点图书《{_clean_text(related.title, limit=40)}》同丛书/套装")
        l1, l2 = _category_names(edition)
        shared_categories = [label for label in (l1, l2) if label and label in key_categories]
        if shared_categories:
            related = key_categories[shared_categories[0]]
            score += 1.5
            signals.append(
                f"与重点图书《{_clean_text(related.title, limit=40)}》同分类（{'/'.join(shared_categories)}）"
            )
        elif edition.category_id and edition.category_id in key_cat_ids:
            related = key_cat_ids[edition.category_id]
            score += 1.5
            signals.append(f"与重点图书《{_clean_text(related.title, limit=40)}》同分类")
        tags = _tag_names(edition)
        shared_tags = [tag for tag in tags if _normalize_key(tag) in key_tags]
        if shared_tags:
            related = key_tags[_normalize_key(shared_tags[0])]
            score += 1.5 * min(3, len(shared_tags))
            signals.append(
                f"与重点图书《{_clean_text(related.title, limit=40)}》同标签："
                + "、".join(f"#{tag}" for tag in shared_tags[:4])
            )
        haystack = " ".join(
            [
                edition.title or "",
                " ".join(authors),
                l1 or "",
                l2 or "",
                " ".join(tags),
            ]
        ).lower()
        matched_terms = [term for term in terms if term.lower() in haystack]
        if matched_terms:
            score += 2.0 * min(2, len(matched_terms))
            signals.append("匹配关注方向：" + "、".join(matched_terms[:3]))
        if score <= 0 or not signals:
            continue
        pool.append(
            {
                "edition": edition,
                "edition_id": edition.id,
                "score": round(score, 2),
                "signals": signals,
                "matched_terms": matched_terms,
                "from_key_books": any(not signal.startswith("匹配关注方向") for signal in signals),
            }
        )
    pool.sort(
        key=lambda item: (
            -item["score"],
            0 if item["from_key_books"] else 1,
            item["edition"].id or 0,
        )
    )
    pool = pool[:20]
    return {
        "items": pool,
        "ids": [item["edition_id"] for item in pool],
        "key_book_count": len(key_books),
        "focus_terms": terms,
    }


def _catalog_context(db: Session, now: datetime) -> dict:
    editions = list(
        db.scalars(
            select(Edition)
            .where(Edition.deleted_at.is_(None))
            .order_by(Edition.key_flag.desc(), Edition.id.asc())
        ).all()
    )
    isbn_map: dict[str, Edition] = {}
    title_map: dict[str, list[Edition]] = {}
    key_books: list[Edition] = []
    cat_counter: Counter[str] = Counter()
    tag_counter: Counter[str] = Counter()
    lines: list[str] = []
    for edition in editions:
        authors = _author_names(edition)
        if edition.isbn13:
            isbn_map[edition.isbn13] = edition
        norm_title = _normalize_key(edition.title)
        if norm_title:
            title_map.setdefault(norm_title, []).append(edition)
        if edition.key_flag:
            key_books.append(edition)
        l1, l2 = _category_names(edition)
        if l1:
            cat_counter[l1] += 1
        if l2:
            cat_counter[l2] += 1
        for tag in _tag_names(edition):
            tag_counter[tag] += 1
        lines.append(
            " | ".join(
                [
                    f"E{edition.id}",
                    edition.isbn13 or "无ISBN",
                    _clean_text(edition.title or "（无书名）", limit=80),
                    "、".join(authors[:8]) or "佚名",
                    _clean_text(edition.edition_statement or "-", limit=20),
                    _clean_text(edition.publisher or "-", limit=30),
                    _clean_text(edition.publish_date or "-", limit=16),
                    f"重点={'是' if edition.key_flag else '否'}",
                    f"分类={l1 or '-'}/{l2 or '-'}",
                    f"标签={','.join(_tag_names(edition)[:6]) or '-'}",
                    f"电子版={edition.ebook_status}",
                ]
            )
        )
    focuses = get_ai_settings(db)["research_focuses"]
    derived_focuses = []
    if not focuses:
        derived_focuses = [f"{name}（{count} 本）" for name, count in cat_counter.most_common(6)]
        if key_books:
            derived_focuses.append("重点图书：" + "、".join(_clean_text(e.title, limit=30) for e in key_books[:8]))
        if tag_counter:
            derived_focuses.append("高频标签：" + "、".join(tag for tag, _ in tag_counter.most_common(8)))
    cutoff = _as_utc(now) - timedelta(days=180)
    recent_recs = list(
        db.scalars(
            select(Recommendation)
            .where(Recommendation.created_at >= cutoff)
            .order_by(Recommendation.id.desc())
            .limit(80)
        ).all()
    )
    recent_lines = [
        f"[{RESEARCH_TYPE_LABELS.get(r.type, r.type)}] {r.title} | 状态={r.status} | ISBN={r.isbn13 or '-'}"
        for r in recent_recs
    ]
    # 想买清单（已购/想买）也用于去重/提示
    wish_items = list(db.scalars(select(WishlistItem).order_by(WishlistItem.id.desc()).limit(60)).all())
    wish_lines = [
        f"{item.title} | {item.status} | ISBN={item.isbn13 or '-'}" for item in wish_items
    ]
    # 上次成功/空报告：默认回看 6 个月；否则上次成功前 14 天
    prev = db.scalar(
        select(ResearchReport)
        .where(
            ResearchReport.is_official.is_(True),
            ResearchReport.status.in_([RESEARCH_REPORT_SUCCEEDED, RESEARCH_REPORT_EMPTY]),
        )
        .order_by(ResearchReport.finished_at.desc(), ResearchReport.id.desc())
        .limit(1)
    )
    window_end = _as_utc(now)
    window_start = window_end - timedelta(days=180)
    if prev is not None and prev.finished_at is not None:
        # 上次成功运行前 14 天开始；但不早于 6 个月前且不晚于本次
        candidate_start = _as_utc(prev.finished_at) - timedelta(days=14)
        window_start = max(window_end - timedelta(days=180), min(candidate_start, window_end))
    # 默认推导的关注方向去掉“其他/综合类/教材/标准”等过宽项，避免候补池被无区分度书目占满；
    # 若过滤后为空，后续仍有高频标签/重点图书项可用。
    if not focuses:
        filtered: list[str] = []
        for label in derived_focuses:
            if label.startswith("重点图书："):
                filtered.append(label)
                continue
            matched = re.match(r"^(.*?)（\d+ 本）$", label)
            name = matched.group(1) if matched else label
            if name in GENERIC_FOCUS_TERMS:
                continue
            if label.startswith("高频标签："):
                tags_part = label.split("：", 1)[1]
                kept = [tag for tag in re.split(r"[、,，;；]+", tags_part) if tag.strip() and tag.strip() not in GENERIC_FOCUS_TERMS]
                if kept:
                    filtered.append("高频标签：" + "、".join(kept))
                continue
            filtered.append(label)
        derived_focuses = filtered or derived_focuses
    effective_focuses = focuses if focuses else derived_focuses
    candidate_pool = _build_key_candidate_pool(editions, key_books, effective_focuses)
    return {
        "editions": editions,
        "isbn_map": isbn_map,
        "title_map": title_map,
        "key_books": key_books,
        "focuses": effective_focuses,
        "remote_focuses_configured": bool(focuses),
        "candidate_pool": candidate_pool,
        "catalog_lines": lines,
        "recent_lines": recent_lines,
        "wish_lines": wish_lines,
        "recent_fingerprints": {r.fingerprint for r in recent_recs},
        "wish_keys": {
            *(f"isbn:{item.isbn13}" for item in wish_items if item.isbn13),
            *{f"title:{_normalize_key(item.title)}" for item in wish_items if item.title},
        },
        "window_start": window_start,
        "window_end": window_end,
        "prev_official": prev,
    }


def _build_messages(period: str, ctx: dict, now: datetime) -> list[dict]:
    window_start = ctx["window_start"].astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
    window_end = ctx["window_end"].astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
    focus_text = "\n".join(f"- {item}" for item in ctx["focuses"]) or "- 依据重点图书、馆藏高频分类/标签与重点作者推断"
    key_book_lines = [
        f"- E{e.id}《{_clean_text(e.title, limit=60)}》（{'、'.join(_author_names(e)[:4]) or '佚名'}）"
        for e in ctx["key_books"][:20]
    ] or ["- （暂无重点图书；按馆藏主题推断）"]
    catalog_text = "\n".join(ctx["catalog_lines"]) or "（馆藏为空）"
    recent_text = "\n".join(ctx["recent_lines"]) or "（近 6 个月暂无推荐记录）"
    wish_text = "\n".join(ctx["wish_lines"]) or "（想买清单为空）"
    pool = ctx.get("candidate_pool") or {"items": [], "ids": [], "key_book_count": 0, "focus_terms": []}
    pool_lines: list[str] = []
    for item in pool["items"]:
        edition = item["edition"]
        names = _author_names(edition)
        pool_lines.append(
            f"E{edition.id} | 《{_clean_text(edition.title, limit=60)}》 | {'、'.join(names[:4]) or '佚名'} | "
            f"关联信号：{'；'.join(item['signals'])} | 得分={item['score']}"
        )
    if pool_lines:
        pool_text = "\n".join(pool_lines)
        pool_rule = (
            "key_candidates 只能从上面的候补池中选 0–5 本（edition_id 必须是池中 E 编号）；"
            "候补池由用户的重点标注（同作者/同丛书/同分类/同标签）与关注方向确定性预筛，不是随机全馆藏；"
            "请优先选择与重点标注关联最强、且值得持续追踪的 1–3 本，并说明关联与理由；不要选池外书目。"
        )
    else:
        pool_text = "（无候补池：当前没有与重点标注/关注方向相关的非重点书目，或馆藏重点为空）"
        pool_rule = "无候补池时 key_candidates 必须返回 []，不要从全馆藏随机挑选。"
    system = (
        "你是「一架书」私人图书馆的新书调研助理。请使用联网搜索，调研最近值得关注的新书、新版与馆藏相关线索。"
        "必须只返回合法 JSON（不要 Markdown 围栏、不要解释文字），宁可少推荐也不编造。"
        "只有能给出真实、可公开访问的来源 URL 的条目才允许进入正式推荐；无法确认时不要推荐。"
    )
    user = f"""请为 {period} 生成一份月度调研（检索窗口 {window_start} 至 {window_end}，当前北京时间 {beijing_now(now).strftime('%Y-%m-%d %H:%M')}）。

【工作关注方向（可含权重；空则按馆藏推导）】
{focus_text}

【重点图书】
{chr(10).join(key_book_lines)}

【馆藏摘要】（格式：id | ISBN | 书名 | 作者 | 版次 | 出版社 | 出版日期 | 是否重点 | 分类 | 标签 | 电子版状态）
{catalog_text}

【重点候选候补池】（由你的重点图书标注与关注方向预筛；仅用于 key_candidates，不是新书推荐）
{pool_text}

【近 6 个月已推荐记录（避免重复；已忽略/已购买的也不要再推荐）】
{recent_text}

【想买清单（已想买/已购买，避免重复推荐）】
{wish_text}

【任务】分别检索并核对以下五类线索，合并去重后返回：
1. new_edition：已收藏图书的新版本或实质性修订版（重印不算新版；已有同 ISBN/同版次不推荐）；
2. author_new_work：馆藏作者的新作品；
3. subject_new_book：与关注方向、馆藏主题相关的新书；
4. series_new_volume：馆藏丛书/套装的新分册；
5. ebook_available：馆藏图书出现的正版电子版线索（优先关联已有书目）。

【硬性规则】
1. 每条 items 必须有 type、title、authors、publisher、publish_date、source_urls[]、reason、priority(1 高/2 中/3 普通)；source_urls 至少 1 条真实 http/https 链接，优先出版社/图书馆/正规书店/权威书目；不要编造链接。
2. 已有同 ISBN 的书（ebook_available 除外）不得推荐；已有同书名/同版次的不要推荐；近 6 个月已推荐过的不要重复；想买清单中已有或已购买的不要重复。
3. 与馆藏的关系写清楚（related_edition_ids 只能使用上面馆藏摘要中的 E 编号；可空数组，但不要编造编号）；ebook_available 必须关联馆藏 E 编号。
4. 重印不得标为 new_edition；无法确认版本时不要推荐；不要为了凑数编造。
5. 最多 20 条 items；按 priority 从高到低排列。检索不到可靠结果时 items 返回 []。
6. 另请给出 key_candidates（AI 重点候选）：{pool_rule} 每项必须包含真实 edition_id（池中 E 编号）、reason（说明与重点图书/关注方向的关联及为何值得设为重点）、至少 1 条真实 source_urls；只提案，不会自动改星标；没有合适书目返回 []（不要硬凑、不要选池外书目）。
7. 只输出一个 JSON 对象，结构：
{{
  "period": "{period}",
  "summary": "本期 1–3 句概述（说明检索到的方向与可信度；无结果时明确写未检索到可靠新书）",
  "items": [
    {{"type": "new_edition|author_new_work|subject_new_book|series_new_volume|ebook_available",
      "title": "书名", "authors": ["作者"], "publisher": "出版社", "publish_date": "YYYY-MM-DD|YYYY-MM|YYYY|null",
      "edition": "版次或null", "isbn13": "13位ISBN或null",
      "source_urls": ["https://..."], "reason": "为什么推荐/与馆藏关系",
      "related_edition_ids": [123], "priority": 1}}
  ],
  "key_candidates": [
    {{"edition_id": 123, "reason": "为什么值得设为重点", "source_urls": ["https://..."]}}
  ],
  "unresolved": [{{"note": "未能核实的信息", "source_urls": ["https://..."]}}]
}}"""
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _parse_json_object(text: str) -> dict:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("AI 返回内容为空")
    fenced = re.search(r"```(?:json)?\s*(.*?)```", raw, flags=re.S | re.I)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    if start >= 0:
        try:
            value, _ = json.JSONDecoder().raw_decode(raw[start:])
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
    raise ValueError("AI 返回内容不是合法 JSON 对象")


def _validate_recommendations(
    raw_items: Any, ctx: dict, *, period: str
) -> tuple[list[dict], dict[str, int]]:
    dropped: dict[str, int] = {}
    result: list[dict] = []
    seen_fp: set[str] = set()
    existing_isbn = ctx["isbn_map"]
    existing_titles = ctx["title_map"]
    catalog_ids = {e.id for e in ctx["editions"] if e.id is not None}

    def drop(reason: str) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1

    if not isinstance(raw_items, list):
        return [], {"invalid_items": 1}
    for raw in raw_items:
        if not isinstance(raw, dict):
            drop("invalid_item")
            continue
        if len(result) >= MAX_RECOMMENDATIONS:
            drop("over_limit")
            break
        kind = _clean_text(raw.get("type"), limit=24)
        if kind not in RECOMMENDATION_TYPES:
            drop("invalid_type")
            continue
        title = _clean_text(raw.get("title"), limit=300)
        if not title:
            drop("missing_title")
            continue
        authors = _clean_authors(raw.get("authors"))
        publisher = _clean_text(raw.get("publisher"), limit=200) or None
        publish_date = _clean_text(raw.get("publish_date"), limit=32) or None
        edition_statement = _clean_text(raw.get("edition"), limit=100) or None
        isbn_raw = raw.get("isbn13")
        isbn13 = _valid_isbn13(str(isbn_raw)) if isbn_raw else None
        if isbn_raw and isbn13 is None:
            # AI 给的 ISBN 校验失败：不信任该字段，但若没有其它去重依据也不因此丢弃整条
            isbn13 = None
        reason = _clean_text(raw.get("reason"), limit=1000)
        if not reason:
            drop("missing_reason")
            continue
        raw_sources = raw.get("source_urls")
        if not isinstance(raw_sources, list):
            raw_sources = [raw_sources] if raw_sources else []
        sources: list[str] = []
        for value in raw_sources:
            url = _valid_source_url(value)
            if url and url not in sources:
                sources.append(url)
            if len(sources) >= 6:
                break
        if not sources:
            drop("invalid_source" if raw_sources else "missing_source")
            continue
        related_ids_raw = raw.get("related_edition_ids")
        related_ids: list[int] = []
        if isinstance(related_ids_raw, list):
            for value in related_ids_raw:
                try:
                    edition_id = int(value)
                except (TypeError, ValueError):
                    continue
                if edition_id in catalog_ids and edition_id not in related_ids:
                    related_ids.append(edition_id)
        # 去重：已有馆藏 / 想买清单 / 历史推荐
        matched_existing: Edition | None = None
        if isbn13 and isbn13 in existing_isbn:
            matched_existing = existing_isbn[isbn13]
        norm_title = _normalize_key(title)
        same_title_editions = existing_titles.get(norm_title, []) if norm_title else []
        if kind == "ebook_available":
            # 必须关联到馆藏；优先 ISBN，其次 related_edition_ids，再次同名书目
            if matched_existing is not None:
                if matched_existing.id not in related_ids:
                    related_ids.append(matched_existing.id)
            elif related_ids:
                for rid in related_ids:
                    if rid in catalog_ids:
                        for edition in ctx["editions"]:
                            if edition.id == rid:
                                matched_existing = edition
                                break
                    if matched_existing is not None:
                        break
            elif same_title_editions:
                matched_existing = same_title_editions[0]
                if matched_existing.id not in related_ids:
                    related_ids.append(matched_existing.id)
            if matched_existing is None:
                drop("ebook_no_related_edition")
                continue
            if matched_existing.ebook_status == "have":
                drop("ebook_already_have")
                continue
        else:
            if matched_existing is not None:
                drop("already_in_catalog")
                continue
            if same_title_editions:
                if kind == "new_edition":
                    norm_edition = _normalize_key(edition_statement or "")
                    existing_editions = {_normalize_key(e.edition_statement or "") for e in same_title_editions}
                    if norm_edition == "" or norm_edition in existing_editions:
                        drop("already_in_catalog")
                        continue
                else:
                    drop("already_in_catalog")
                    continue
            if isbn13 and f"isbn:{isbn13}" in ctx["wish_keys"]:
                drop("in_wishlist")
                continue
            if norm_title and f"title:{norm_title}" in ctx["wish_keys"]:
                drop("in_wishlist")
                continue
        fp = _fingerprint(kind, title, authors, isbn13, edition_statement)
        if fp in seen_fp:
            drop("duplicate_in_report")
            continue
        if fp in ctx["recent_fingerprints"]:
            drop("already_recommended")
            continue
        seen_fp.add(fp)
        # 只有 ebook_available 允许关联已有书目；其它类型清理不存在的 related IDs
        related_ids = [rid for rid in related_ids if rid in catalog_ids]
        priority = raw.get("priority", 2)
        try:
            priority = max(1, min(int(priority), 3))
        except (TypeError, ValueError):
            priority = 2
        result.append(
            {
                "type": kind,
                "fingerprint": fp,
                "title": title,
                "authors": authors,
                "publisher": publisher,
                "publish_date": publish_date,
                "edition": edition_statement,
                "isbn13": isbn13,
                "source_urls": sources,
                "reason": reason,
                "related_edition_ids": related_ids,
                "priority": priority,
            }
        )
    return result, dropped


def _validate_key_candidates(raw_candidates: Any, ctx: dict) -> tuple[list[dict], dict[str, int]]:
    dropped: dict[str, int] = {}
    result: list[dict] = []
    by_id = {e.id: e for e in ctx["editions"] if e.id is not None}

    def drop(reason: str) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1

    if not isinstance(raw_candidates, list):
        return [], {"invalid_candidates": 1}
    pool_ids = set((ctx.get("candidate_pool") or {}).get("ids") or [])
    seen: set[int] = set()
    for raw in raw_candidates:
        if not isinstance(raw, dict):
            drop("invalid_candidate")
            continue
        if len(result) >= MAX_KEY_CANDIDATES:
            drop("over_limit")
            break
        try:
            edition_id = int(raw.get("edition_id"))
        except (TypeError, ValueError):
            drop("invalid_edition_id")
            continue
        edition = by_id.get(edition_id)
        if edition is None:
            drop("edition_not_found")
            continue
        if edition.key_flag:
            drop("already_key")
            continue
        # 关键约束：只能从服务端按重点标注/关注方向预筛出的候补池中选择，拒绝 AI 随机挑选
        if edition_id not in pool_ids:
            drop("not_in_shortlist")
            continue
        if edition_id in seen:
            drop("duplicate_candidate")
            continue
        raw_sources = raw.get("source_urls")
        if not isinstance(raw_sources, list):
            raw_sources = [raw_sources] if raw_sources else []
        sources = []
        for value in raw_sources:
            url = _valid_source_url(value)
            if url and url not in sources:
                sources.append(url)
        if not sources:
            drop("invalid_source" if raw_sources else "missing_source")
            continue
        reason = _clean_text(raw.get("reason"), limit=600)
        if not reason:
            drop("missing_reason")
            continue
        seen.add(edition_id)
        result.append({"edition_id": edition_id, "reason": reason, "source_urls": sources[:4]})
    return result, dropped


# ---------------------------------------------------------------------------
# 生成月报
# ---------------------------------------------------------------------------
def _safe_error(exc: Exception, api_key: str | None = None) -> str:
    message = getattr(exc, "user_message", None) or getattr(exc, "message", None) or str(exc) or type(exc).__name__
    text = _clean_text(message, limit=300)
    if api_key:
        text = text.replace(api_key, "***")
    return text


def _fail_report(
    db: Session,
    report: ResearchReport,
    error: str,
    *,
    actor_id: int | None,
    request_id: str | None,
) -> dict:
    """将报告置为失败并审计。多次尝试时保留累计费用；重试/邮件由自动调度包装层处理。"""
    report.status = RESEARCH_REPORT_FAILED
    report.error = error
    report.finished_at = utcnow()
    report.next_retry_at = None
    report.counts_json = {**(report.counts_json or {}), "items": 0, "key_candidates": 0}
    db.flush()
    record_audit(
        db,
        actor_id,
        "discover.report.generate",
        "research_report",
        report.id,
        after={
            "period": report.period,
            "trigger": report.trigger,
            "status": report.status,
            "error": error,
            "attempt_count": int(report.attempt_count or 1),
            "max_attempts": int(report.max_attempts or 1),
            "cost_estimate": round(float(report.cost_estimate or 0.0), 6),
        },
        request_id=request_id,
    )
    db.commit()
    return report_detail(db, report)


def _record_research_usage(db: Session, report: ResearchReport, chat: Any, settings: Settings, now: datetime) -> float:
    usage = getattr(chat, "usage", None) or {}
    priced = price_model_usage(usage, now, purpose=PURPOSE_MONTHLY_RESEARCH)
    row = AiUsage(
        job_id=None,
        edition_id=None,
        provider="deepseek",
        model=getattr(chat, "model", None) or settings.deepseek_model,
        purpose=PURPOSE_MONTHLY_RESEARCH,
        budget_bucket=BUDGET_BUCKET_MONTHLY,
        input_tokens=int(priced["input_tokens"]),
        output_tokens=int(priced["output_tokens"]),
        cached_tokens=int(priced["cached_tokens"]),
        reasoning_tokens=int(priced["reasoning_tokens"]),
        search_requests=0,
        cost_estimate=round(float(priced["cost"]), 6),
        currency="CNY",
        price_snapshot_json=priced["price_snapshot"],
        created_at=now,
    )
    db.add(row)
    report.model = row.model
    # 自动月报可能重试：费用按尝试累计到报告（失败也保留已发生费用）
    report.cost_estimate = round(float(report.cost_estimate or 0.0) + float(priced["cost"]), 6)
    db.commit()
    return float(priced["cost"])


def _execute_report_generation(
    db: Session,
    report: ResearchReport,
    *,
    settings: Settings,
    deepseek: Any | None,
    now: datetime,
    request_id: str | None,
    actor_id: int | None,
) -> dict:
    """执行一次月报生成（报告行已处于 running）。AI 失败/未配置 Key/预算不足 → failed 报告。"""
    key, _source = resolve_api_key_safe(db)
    if not key:
        return _fail_report(
            db,
            report,
            "未配置 DeepSeek API Key：请到「我的 → AI 服务与用量」配置图书工具独立 API Key，或设置 YIJIASHU_DEEPSEEK_API_KEY",
            actor_id=actor_id,
            request_id=request_id,
        )
    budget = get_budget_summary(db, now=now)
    if budget["budget_paused"]["monthly"]:
        return _fail_report(
            db,
            report,
            f"月度预算已用尽（已用约 ¥{budget['monthly_spent_cny']:.4f} / 预算 ¥{budget['monthly_budget_cny']:.2f}），请到「我的 → AI 服务与用量」提高月度预算后重试",
            actor_id=actor_id,
            request_id=request_id,
        )

    ctx = _catalog_context(db, now)
    report.window_start = ctx["window_start"]
    report.window_end = ctx["window_end"]
    db.commit()
    messages = _build_messages(report.period, ctx, now)

    client = deepseek
    owns_client = False
    chat = None
    try:
        if client is None:
            client = DeepSeekClient(settings)
            owns_client = True
            client.set_api_key(key)
        chat = client.chat_web_tools(messages, max_tokens=4096, temperature=0.2)
    except Exception as exc:  # noqa: BLE001 - AI 异常转成失败报告，不泄漏 Key
        error = _safe_error(exc, key)
        return _fail_report(db, report, error, actor_id=actor_id, request_id=request_id)
    finally:
        if owns_client and client is not None:
            try:
                client.close()
            except Exception:  # pragma: no cover
                pass

    try:
        _record_research_usage(db, report, chat, settings, now)
    except Exception as exc:  # noqa: BLE001 - 用量记录失败也不能让报告悬空
        return _fail_report(db, report, f"记录 AI 用量失败：{_safe_error(exc, key)}", actor_id=actor_id, request_id=request_id)

    try:
        parsed = _parse_json_object(getattr(chat, "content", "") or "")
    except ValueError as exc:
        return _fail_report(db, report, str(exc), actor_id=actor_id, request_id=request_id)

    summary = _clean_text(parsed.get("summary"), limit=2000) or "本期未返回概述。"
    recommendations, dropped_items = _validate_recommendations(parsed.get("items"), ctx, period=report.period)
    key_candidates, dropped_candidates = _validate_key_candidates(parsed.get("key_candidates"), ctx)
    by_type = Counter(rec["type"] for rec in recommendations)
    pool = ctx.get("candidate_pool") or {"ids": []}
    counts = {
        "items": len(recommendations),
        "by_type": {key: int(by_type.get(key, 0)) for key in RESEARCH_TYPE_ORDER},
        "key_candidates": len(key_candidates),
        "key_candidate_pool": len(pool.get("ids") or []),
        "dropped": {**dropped_items, **{f"candidate_{k}": v for k, v in dropped_candidates.items()}},
        "window_start": ctx["window_start"].isoformat(),
        "window_end": ctx["window_end"].isoformat(),
    }
    # 重试场景：先清理该报告可能残留的推荐/候选（失败报告正常为空，这里做防御）
    db.execute(delete(KeyCandidate).where(KeyCandidate.report_id == report.id))
    db.execute(delete(Recommendation).where(Recommendation.report_id == report.id))
    for rec in recommendations:
        db.add(
            Recommendation(
                report_id=report.id,
                type=rec["type"],
                fingerprint=rec["fingerprint"],
                title=rec["title"],
                authors_json=rec["authors"],
                publisher=rec["publisher"],
                publish_date=rec["publish_date"],
                edition=rec["edition"],
                isbn13=rec["isbn13"],
                source_urls_json=rec["source_urls"],
                reason=rec["reason"],
                related_edition_ids_json=rec["related_edition_ids"],
                priority=rec["priority"],
                status=RECOMMENDATION_ACTIVE,
                created_at=utcnow(),
            )
        )
    for candidate in key_candidates:
        db.add(
            KeyCandidate(
                report_id=report.id,
                edition_id=candidate["edition_id"],
                reason=candidate["reason"],
                source_urls_json=candidate["source_urls"],
                status=KEY_CANDIDATE_PENDING,
                created_at=utcnow(),
            )
        )
    report.summary = summary
    report.counts_json = counts
    report.error = None
    report.notify_error = None
    report.next_retry_at = None
    report.status = RESEARCH_REPORT_SUCCEEDED if (recommendations or key_candidates) else RESEARCH_REPORT_EMPTY
    report.finished_at = utcnow()
    db.flush()
    record_audit(
        db,
        actor_id,
        "discover.report.generate",
        "research_report",
        report.id,
        after={
            "period": report.period,
            "trigger": report.trigger,
            "status": report.status,
            "items": len(recommendations),
            "key_candidates": len(key_candidates),
            "key_candidate_pool": len(pool.get("ids") or []),
            "attempt_count": int(report.attempt_count or 1),
            "max_attempts": int(report.max_attempts or 1),
            "cost_estimate": round(float(report.cost_estimate or 0.0), 6),
            "dropped": counts["dropped"],
        },
        request_id=request_id,
    )
    db.commit()
    return report_detail(db, report)


def generate_monthly_report(
    db: Session,
    *,
    user: User | None = None,
    trigger: str = RESEARCH_TRIGGER_MANUAL,
    confirm: bool = False,
    settings: Settings | None = None,
    deepseek: Any | None = None,
    now: datetime | None = None,
    request_id: str | None = None,
) -> dict:
    """手动生成月报（同步执行；失败不自动重试，由用户决定是否重新生成）。"""
    settings = settings or get_settings()
    now_utc = _as_utc(now)
    period = current_period(now_utc)
    if trigger != RESEARCH_TRIGGER_MANUAL:
        raise bad_request("VALIDATION_ERROR", "自动月报由 worker 调度器负责，不能通过手动接口以 auto 触发")
    if not confirm:
        raise bad_request("CONFIRM_REQUIRED", "生成月报会调用 AI 并产生费用，请确认后再生成", {"field": "confirm"})
    actor_id = user.id if user is not None else None

    # 同一时间只允许一个生成任务；自动月报重试也走 official 报告，不允许并发
    running = db.scalar(
        select(ResearchReport)
        .where(
            ResearchReport.period == period,
            ResearchReport.status == RESEARCH_REPORT_RUNNING,
            ResearchReport.started_at >= now_utc - timedelta(minutes=10),
        )
        .order_by(ResearchReport.id.desc())
        .limit(1)
    )
    if running is not None:
        raise conflict("RESEARCH_RUNNING", "本月月报正在生成中，请稍候刷新", {"report_id": running.id})

    report = ResearchReport(
        period=period,
        trigger=RESEARCH_TRIGGER_MANUAL,
        is_official=False,
        status=RESEARCH_REPORT_RUNNING,
        prompt_version=PROMPT_VERSION,
        counts_json={},
        cost_estimate=0.0,
        attempt_count=1,
        max_attempts=1,
        created_by=actor_id,
        created_at=utcnow(),
        started_at=now_utc,
    )
    db.add(report)
    db.commit()
    report = db.get(ResearchReport, report.id)
    assert report is not None
    return _execute_report_generation(
        db,
        report,
        settings=settings,
        deepseek=deepseek,
        now=now_utc,
        request_id=request_id,
        actor_id=actor_id,
    )


def resolve_api_key_safe(db: Session) -> tuple[str | None, str]:
    """延迟导入避免与 settings/budget 循环；返回当前有效独立 Key 及来源。"""
    from .ai_key import resolve_api_key

    return resolve_api_key(db)


# ---------------------------------------------------------------------------
# 自动月报：失败重试 + 连续失败 3 次邮件通知
# ---------------------------------------------------------------------------
def _notify_failure_if_needed(
    db: Session, report: ResearchReport, settings: Settings, *, now: datetime
) -> bool:
    """连续失败达到上限后发送一次邮件通知；已通知/已尝试过则不再重复发送。"""
    if report.failure_notified_at is not None:
        return False
    result = notify_service.send_research_failure_email(settings, report)
    report.failure_notified_at = now
    report.notify_error = None if result.get("sent") else (result.get("error") or "邮件通知未发送")
    db.flush()
    record_audit(
        db,
        None,
        "discover.report.notify",
        "research_report",
        report.id,
        after={
            "period": report.period,
            "attempt_count": int(report.attempt_count or 1),
            "max_attempts": int(report.max_attempts or 1),
            "sent": bool(result.get("sent")),
            "skipped": bool(result.get("skipped")),
            "recipients": len(result.get("to") or []),
            "error": report.notify_error,
        },
        request_id=None,
    )
    db.commit()
    return True


def _handle_auto_failure(
    db: Session, report: ResearchReport, *, settings: Settings, now: datetime
) -> None:
    """自动月报失败后的分支：未达上限 → 安排重试；达到上限 → 邮件通知。"""
    attempts = int(report.attempt_count or 1)
    max_attempts = int(report.max_attempts or 1)
    if attempts >= max_attempts:
        report.next_retry_at = None
        db.flush()
        _notify_failure_if_needed(db, report, settings, now=now)
        return
    delay = max(1, int(get_ai_settings(db).get("research_retry_delay_minutes") or 15))
    report.next_retry_at = now + timedelta(minutes=delay)
    db.commit()


def run_auto_monthly_attempt(
    db: Session,
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
    deepseek: Any | None = None,
    request_id: str | None = None,
) -> dict:
    """执行一次自动月报尝试（首次或重试）：同月复用同一条 official 报告。

    返回 report_detail；若已成功/正在运行/仍在等待重试/已达上限，则直接返回当前详情。
    """
    settings = settings or get_settings()
    now_utc = _as_utc(now)
    period = current_period(now_utc)
    ai = get_ai_settings(db)
    official = db.scalar(
        select(ResearchReport).where(ResearchReport.period == period, ResearchReport.is_official.is_(True))
    )
    report: ResearchReport | None = None
    if official is None:
        report = ResearchReport(
            period=period,
            trigger=RESEARCH_TRIGGER_AUTO,
            is_official=True,
            status=RESEARCH_REPORT_RUNNING,
            prompt_version=PROMPT_VERSION,
            counts_json={},
            cost_estimate=0.0,
            attempt_count=1,
            max_attempts=max(1, min(int(ai["research_max_attempts"]), 5)),
            created_by=None,
            created_at=utcnow(),
            started_at=now_utc,
        )
        db.add(report)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            report = db.scalar(
                select(ResearchReport).where(ResearchReport.period == period, ResearchReport.is_official.is_(True))
            )
            if report is None:
                raise conflict("RESEARCH_ALREADY_DONE", "本月自动月报已存在")
    else:
        report = official
        if report.status in (RESEARCH_REPORT_SUCCEEDED, RESEARCH_REPORT_EMPTY):
            return report_detail(db, report)
        if report.status == RESEARCH_REPORT_RUNNING:
            return report_detail(db, report)
        if report.status != RESEARCH_REPORT_FAILED:
            return report_detail(db, report)
        if int(report.attempt_count or 1) >= int(report.max_attempts or 1):
            _notify_failure_if_needed(db, report, settings, now=now_utc)
            return report_detail(db, report)
        if report.next_retry_at is not None and now_utc < _as_utc(report.next_retry_at):
            return report_detail(db, report)
        # 开始下一次重试（复用同一条 official 报告，保留累计费用）
        report.attempt_count = int(report.attempt_count or 1) + 1
        report.status = RESEARCH_REPORT_RUNNING
        report.started_at = now_utc
        report.finished_at = None
        report.error = None
        report.notify_error = None
        report.next_retry_at = None
        report.counts_json = {}
        db.execute(delete(KeyCandidate).where(KeyCandidate.report_id == report.id))
        db.execute(delete(Recommendation).where(Recommendation.report_id == report.id))
        db.commit()

    assert report is not None
    report_id = report.id
    try:
        _execute_report_generation(
            db,
            report,
            settings=settings,
            deepseek=deepseek,
            now=now_utc,
            request_id=request_id,
            actor_id=None,
        )
    except Exception as exc:  # noqa: BLE001 - 未预期异常也必须让报告落失败并进入重试/通知
        db.rollback()
        current = db.get(ResearchReport, report_id)
        if current is not None and current.status == RESEARCH_REPORT_RUNNING:
            _fail_report(db, current, _safe_error(exc), actor_id=None, request_id=request_id)
    current = db.get(ResearchReport, report_id)
    if current is None:
        raise conflict("RESEARCH_ALREADY_DONE", "本月自动月报记录不存在")
    if current.status == RESEARCH_REPORT_FAILED:
        _handle_auto_failure(db, current, settings=settings, now=now_utc)
        db.refresh(current)
    return report_detail(db, current)


def maybe_run_scheduled_research(
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
    session_factory: Any | None = None,
) -> dict:
    """自动月报调度（worker 每分钟调用）。

    - 首次：仅在配置日期的设定时间后触发；错过当天不补跑（避免启动即产生费用）。
    - 失败：按重试间隔自动重跑，最多 max_attempts 次（含首次）；达到上限发邮件通知并停止。
    - 重试不受“配置日期”限制（首次失败后的当次重试可跨到次日继续完成）。
    - 已成功/空结果/已达上限：不重复生成；邮件只发一次。
    """
    settings = settings or get_settings()
    factory = session_factory or SessionLocal
    now_utc = _as_utc(now)
    now_bj = now_utc.astimezone(SHANGHAI_TZ)
    period = now_bj.strftime("%Y-%m")
    result: dict[str, Any] = {
        "ran": False,
        "reason": "",
        "period": period,
        "report_id": None,
        "report_status": None,
        "error": None,
        "attempt_count": None,
        "max_attempts": None,
        "next_retry_at": None,
        "notify_error": None,
        "now": now_utc.isoformat(timespec="seconds"),
        "local_time": now_bj.isoformat(timespec="seconds"),
    }

    def _fill(report: ResearchReport | None) -> None:
        if report is None:
            return
        result["report_id"] = report.id
        result["report_status"] = report.status
        result["error"] = report.error
        result["attempt_count"] = int(report.attempt_count or 1)
        result["max_attempts"] = int(report.max_attempts or 1)
        result["next_retry_at"] = report.next_retry_at.isoformat() if report.next_retry_at else None
        result["notify_error"] = report.notify_error

    db = factory()
    try:
        ai = get_ai_settings(db)
        if not ai["research_enabled"]:
            result["reason"] = "disabled"
            return result
        official = db.scalar(
            select(ResearchReport).where(ResearchReport.period == period, ResearchReport.is_official.is_(True))
        )
        action = "initial"
        if official is None:
            if now_bj.day != int(ai["research_day"]) or now_bj.hour < int(ai["research_hour"]):
                result["reason"] = "not_due"
                return result
        else:
            _fill(official)
            if official.status in (RESEARCH_REPORT_SUCCEEDED, RESEARCH_REPORT_EMPTY):
                result["reason"] = "already_done"
                return result
            if official.status == RESEARCH_REPORT_RUNNING:
                result["reason"] = "running"
                return result
            if official.status == RESEARCH_REPORT_FAILED:
                if int(official.attempt_count or 1) >= int(official.max_attempts or 1):
                    _notify_failure_if_needed(db, official, settings, now=now_utc)
                    db.refresh(official)
                    _fill(official)
                    result["reason"] = "retry_exhausted"
                    return result
                if official.next_retry_at is not None and now_utc < _as_utc(official.next_retry_at):
                    result["reason"] = "retry_waiting"
                    return result
                action = "retry"
            else:
                result["reason"] = "already_done"
                return result

        payload = run_auto_monthly_attempt(db, now=now_utc, settings=settings)
        report = (payload or {}).get("report") if isinstance(payload, dict) else None
        if not isinstance(report, dict):
            result["reason"] = "error"
            result["error"] = "月报生成未返回结果"
            return result
        result["ran"] = True
        result["reason"] = "generated" if action == "initial" else "retried"
        result["report_id"] = report.get("id")
        result["report_status"] = report.get("status")
        result["error"] = report.get("error")
        result["attempt_count"] = report.get("attempt_count")
        result["max_attempts"] = report.get("max_attempts")
        result["next_retry_at"] = report.get("next_retry_at")
        result["notify_error"] = report.get("notify_error")
        return result
    except AppError as exc:
        result["reason"] = "skipped"
        result["error"] = exc.message
        return result
    except Exception as exc:  # noqa: BLE001 - 调度失败不影响 worker 主循环，下轮重试
        result["reason"] = "error"
        result["error"] = _safe_error(exc)
        return result
    finally:
        try:
            db.close()
        except Exception:  # pragma: no cover
            pass
