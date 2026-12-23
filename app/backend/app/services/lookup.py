"""DeepSeek 图书资料查询编排：检索 → 结构化核对 → 服务端校验 → 物化写入。

一次 lookup 任务的完整流程与落库职责：
- search_api：Search API（引用检索，必要时一次补充查询）→ 编号来源 → Chat JSON 模式核对；
- web_tools：Chat + deepseek_web_search 服务端工具（实验）→ 收集真实工具来源 → 同一套校验；
- 记录 ai_usage（Search 0.005 元/次成功请求；模型 token 按峰谷价）；
- 服务端校验通过后写入 Edition / Contributor / Tag / BookSet / Category / 封面 / 冲突 / 候选 / 来源；
- 写 LookupResult 与 Job 终态；失败由 worker 调用 finalize_failed_job 写入。

不修改 P0Sample（由 Lead 的 P0 API 按 edition/job/lookup_results/ai_usage 动态派生）。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import Settings, get_settings
from ..constants import (
    BUDGET_BUCKET_FIRST_BUILD,
    INFO_COMPLETE,
    INFO_NEEDS_REVIEW,
    INFO_NOT_FOUND,
    INFO_PENDING,
    INFO_QUERYING,
    JOB_FAILED,
    JOB_NEEDS_REVIEW,
    JOB_SUCCEEDED,
    KEY_FACT_FIELDS,
)
from ..db import utcnow
from ..models import (
    AiUsage,
    BookSet,
    Category,
    Contributor,
    Edition,
    EditionContributor,
    EditionTag,
    Job,
    LookupResult,
    Tag,
)
from . import cover as cover_service
from . import pricing, prompts, rules
from . import source_validation as sv
from .deepseek import (
    AIResponseError,
    ChatResult,
    DeepSeekClient,
    DeepSeekError,
    extract_json_object,
    redact_secret,
)
from .isbn import clean_isbn, isbn13_to_isbn10, validate_isbn

logger = logging.getLogger("yijiashu.lookup")

PROVIDER = "deepseek"
PURPOSE_SEARCH = "lookup_search"
PURPOSE_EXTRACT = "lookup_extract"
PURPOSE_WEB = "lookup_web"
SEARCH_COUNT = 8
SEARCH_CACHE_KEY = "_search_cache"
SEARCH_CACHE_TTL_SECONDS = 1800
WEB_TOOLS_MAX_SOURCES = 60
COVER_TOTAL_BUDGET_SECONDS = 7.0  # 封面抓取整体时间预算（秒）；失败仅 warning
COVER_REQUEST_TIMEOUT_CAP = 5.0  # 单个来源页/图片请求超时上限（秒）；避免个别站点拖垮单本耗时


# ---------------------------------------------------------------------------
# 异常与结果
# ---------------------------------------------------------------------------
class LookupSetupError(Exception):
    """任务配置/目标错误（不可重试，直接失败）。"""

    def __init__(self, message: str, *, code: str = "lookup_setup_error", user_message: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.user_message = user_message or message
        self.retryable = False
        self.detail = None
        self.raw_ai_json: dict | None = None
        self.search_queries: list[str] = []
        self.sources_raw: list[dict] = []
        self.prompt_version: str | None = None
        self.mode: str | None = None


@dataclass
class LookupOutcome:
    info_status: str
    match_status: str
    job_status: str
    lookup_result_id: int
    cost_estimate: float
    duration_ms: int
    auto_filled: bool
    error: str | None = None


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _job_status_for_info(info_status: str) -> str:
    if info_status in (INFO_COMPLETE, INFO_PENDING, INFO_NOT_FOUND):
        return JOB_SUCCEEDED
    return JOB_NEEDS_REVIEW


def _present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


# ---------------------------------------------------------------------------
# 快照与成本
# ---------------------------------------------------------------------------
def edition_has_facts(edition: Edition | None) -> bool:
    """书目是否已有事实数据（不含封面；语言默认值不算）。"""
    if edition is None:
        return False
    try:
        if rules.get_authors(edition):
            return True
    except Exception:
        pass
    for field in sv.FACT_FIELDS:
        if field in ("authors", "language"):
            continue
        if field == "toc":
            if edition.toc_json:
                return True
            continue
        if field == "set_name":
            try:
                if edition.book_set is not None:
                    return True
            except Exception:
                pass
            continue
        if _present(getattr(edition, field, None)):
            return True
    return False


def edition_snapshot(edition: Edition) -> dict:
    """记录评估前的书目状态快照（供 evaluate_ai_result 纯函数使用）。"""
    try:
        authors = rules.get_authors(edition)
    except Exception:
        authors = []
    fields: dict[str, Any] = {}
    for field in sv.FACT_FIELDS:
        if field == "authors":
            continue
        if field == "toc":
            fields[field] = edition.toc_json
        elif field == "set_name":
            try:
                fields[field] = edition.book_set.name if edition.book_set is not None else None
            except Exception:
                fields[field] = None
        else:
            fields[field] = getattr(edition, field, None)
    return {
        "info_status": edition.info_status or INFO_QUERYING,
        "manual_fields": list(edition.manual_fields_json or []),
        "authors": authors,
        "fields": fields,
        "old_sources": list(edition.sources_json or []),
        "old_evidence": list(edition.search_evidence_json or []),
        "old_conflicts": list(edition.conflicts_json or []),
        "old_candidates": list(edition.candidates_json or []),
        "has_facts": edition_has_facts(edition),
        "cover_path": edition.cover_path,
        "cover_source_url": edition.cover_source_url,
    }


def _compute_missing_fields(edition: Edition, authors: list[dict] | None = None) -> list[str]:
    """计算缺项。

    注意：当前 rules.compute_missing_fields 用 getattr(edition, "set_name") 判断套书名，
    而 Edition 上并无 set_name 列（套书名在 book_set.name），会把 set_name 永远判为缺项。
    这里在 worker 侧做本地兜底：已关联 BookSet 时移除 set_name 缺项。
    （已同步给 Lead 在 rules.py 修复；修复后本兜底无副作用。）
    """
    missing = rules.compute_missing_fields(edition, authors)
    if "set_name" in missing:
        try:
            if edition.set_id is not None or edition.book_set is not None:
                missing = [f for f in missing if f != "set_name"]
        except Exception:
            pass
    return missing


def _job_cost(db: Session, job_id: int | None) -> float:
    if not job_id:
        return 0.0
    val = db.scalar(
        select(func.coalesce(func.sum(AiUsage.cost_estimate), 0.0)).where(AiUsage.job_id == job_id)
    )
    return round(float(val or 0.0), 6)


def _total_elapsed_ms(job: Job, now: datetime) -> int:
    base = job.created_at or job.started_at or now
    try:
        return max(0, int((now - base).total_seconds() * 1000))
    except Exception:
        return 0


def _record_search_usage(
    db: Session, settings: Settings, job: Job, edition: Edition, *, now: datetime, query: str | None = None
) -> float:
    priced = pricing.price_search_request(now)
    snapshot = dict(priced["price_snapshot"])
    if query:
        snapshot["query"] = query
    row = AiUsage(
        job_id=job.id,
        edition_id=edition.id,
        provider=PROVIDER,
        model=None,
        purpose=PURPOSE_SEARCH,
        budget_bucket=BUDGET_BUCKET_FIRST_BUILD,
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        reasoning_tokens=0,
        search_requests=1,
        cost_estimate=round(float(priced["cost"]), 6),
        currency="CNY",
        price_snapshot_json=snapshot,
        created_at=now,
    )
    db.add(row)
    db.commit()
    return round(float(priced["cost"]), 6)


def _record_model_usage(
    db: Session,
    settings: Settings,
    job: Job,
    edition: Edition,
    usage: dict | None,
    *,
    purpose: str,
    now: datetime,
    model: str | None = None,
) -> dict:
    priced = pricing.price_model_usage(usage, now, purpose=purpose)
    row = AiUsage(
        job_id=job.id,
        edition_id=edition.id,
        provider=PROVIDER,
        model=model or settings.deepseek_model,
        purpose=purpose,
        budget_bucket=BUDGET_BUCKET_FIRST_BUILD,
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
    db.commit()
    return priced


# ---------------------------------------------------------------------------
# 检索缓存（同一 job 重试时复用已取来源，避免重复 Search API 费用）
# ---------------------------------------------------------------------------
def _get_cached_search(job: Job, isbn13: str) -> dict | None:
    payload = job.payload_json if isinstance(job.payload_json, dict) else {}
    cache = payload.get(SEARCH_CACHE_KEY)
    if not isinstance(cache, dict):
        return None
    if cache.get("isbn13") != isbn13:
        return None
    ts = cache.get("ts")
    if isinstance(ts, (int, float)) and (time.time() - float(ts)) > SEARCH_CACHE_TTL_SECONDS:
        return None
    sources = cache.get("sources")
    if not isinstance(sources, list) or not sources:
        return None
    queries = cache.get("search_queries")
    return {
        "sources": [s for s in sources if isinstance(s, dict)],
        "search_queries": [str(q) for q in (queries or []) if isinstance(q, str)],
        "raw_counts": cache.get("raw_counts") or {},
        "noise_dropped": cache.get("noise_dropped") or [],
    }


def _store_search_cache(
    db: Session,
    job: Job,
    *,
    isbn13: str,
    sources: list[dict],
    search_queries: list[str],
    raw_counts: dict,
    now: datetime,
    noise_dropped: list[dict] | None = None,
) -> None:
    payload = dict(job.payload_json or {})
    payload[SEARCH_CACHE_KEY] = {
        "isbn13": isbn13,
        "sources": sources,
        "search_queries": search_queries,
        "raw_counts": raw_counts,
        "noise_dropped": noise_dropped or [],
        "ts": time.time(),
        "created_at": sv.format_utc(now),
    }
    job.payload_json = payload
    db.add(job)
    db.commit()


# ---------------------------------------------------------------------------
# 提示词/来源辅助
# ---------------------------------------------------------------------------
def resolve_mode(job: Job, settings: Settings) -> str:
    payload = job.payload_json if isinstance(job.payload_json, dict) else {}
    mode = str(payload.get("mode") or "").strip()
    if mode in prompts.MODES:
        return mode
    fallback = str(getattr(settings, "lookup_mode", "") or "").strip()
    return fallback if fallback in prompts.MODES else "search_api"


def existing_tags_for_prompt(db: Session, limit: int = prompts.MAX_EXISTING_TAGS) -> list[str]:
    """取已有标签：confirmed 优先，其后为全部标签，最多 20 个。"""
    rows = db.execute(select(Tag.name, Tag.confirmed).order_by(Tag.confirmed.desc(), Tag.id.asc())).all()
    names: list[str] = []
    for name, _confirmed in rows:
        text = str(name or "").strip()
        if text and text not in names:
            names.append(text)
        if len(names) >= limit:
            break
    return names


def _parse_ai_output(content: str, *, mode: str = "search_api", server_tool_calls: Any = None) -> dict:
    """解析模型 content 并进行最小结构校验；失败抛可重试的 AIResponseError 并附带原始输出。"""
    parsed = extract_json_object(content)
    if parsed is None:
        exc = AIResponseError(
            "模型返回内容不是合法 JSON",
            code="invalid_json",
            retryable=True,
            user_message="模型返回内容不是合法 JSON",
            raw_content=(content or "")[:4000],
        )
        exc.raw_ai_json = {"content_excerpt": (content or "")[:4000]}
        if mode == "web_tools":
            exc.raw_ai_json["server_tool_calls"] = server_tool_calls or []
        raise exc
    try:
        sv.validate_ai_structure(parsed)
    except AIResponseError as exc:
        exc.raw_ai_json = {"output": parsed}
        if mode == "web_tools":
            exc.raw_ai_json["server_tool_calls"] = server_tool_calls or []
        raise
    return parsed


def _compact_sources(sources: list[dict] | None) -> list[dict]:
    out: list[dict] = []
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        out.append(
            {
                "index": s.get("index"),
                "title": s.get("title") or "",
                "url": s.get("url") or "",
                "site_name": s.get("site_name") or "",
                "source_type": s.get("source_type") or "",
                "authority": s.get("authority"),
                "rerank_score": s.get("rerank_score"),
                "date": s.get("date"),
                "content_chars": len(s.get("content") or ""),
                "snippet": (s.get("snippet") or "")[:300],
            }
        )
    return out


def _compact_mappings(mappings: list[dict] | None) -> list[dict]:
    out: list[dict] = []
    for m in mappings or []:
        if not isinstance(m, dict):
            continue
        out.append(
            {
                "field": m.get("field"),
                "source_index": m.get("source_index"),
                "url": m.get("url"),
                "source_type": m.get("source_type"),
                "quote": m.get("quote"),
                "verified_by": m.get("verified_by"),
                "remapped": bool(m.get("remapped")),
                "reason": m.get("reason") or "",
            }
        )
    return out


# ---------------------------------------------------------------------------
# 物化辅助
# ---------------------------------------------------------------------------
def _dedupe_sources(sources: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for s in sources:
        if not isinstance(s, dict):
            continue
        field = str(s.get("field") or "").strip()
        url = str(s.get("url") or "").strip()
        if not field or not url.startswith(("http://", "https://")):
            continue
        key = (field, url)
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def _resolve_category_id(db: Session, l1: str | None, l2: str | None) -> int | None:
    """按种子分类精确查找；找不到不新建（返回 None 或退化到一级）。"""
    if not l1:
        return None
    root = db.scalar(select(Category).where(Category.name == l1, Category.parent_id.is_(None)))
    if root is None:
        return None
    if l2:
        child = db.scalar(select(Category).where(Category.name == l2, Category.parent_id == root.id))
        if child is not None:
            return child.id
    return root.id


def _replace_authors(db: Session, edition: Edition, authors: list[dict]) -> list[dict]:
    """替换作者关联：Contributor 按 normalized_name 查找/创建；同名同 role 去重。"""
    pairs = rules.authors_from_list(authors)
    db.execute(delete(EditionContributor).where(EditionContributor.edition_id == edition.id))
    db.flush()
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    order = 0
    for name, role in pairs:
        normalized = rules.normalize_name(name)
        if not normalized:
            continue
        role_text = (role or "作者")[:16] or "作者"
        key = (normalized, role_text)
        if key in seen:
            continue
        seen.add(key)
        contributor = db.scalar(select(Contributor).where(Contributor.normalized_name == normalized))
        if contributor is None:
            contributor = Contributor(name=name, normalized_name=normalized)
            db.add(contributor)
            db.flush()
        db.add(
            EditionContributor(
                edition_id=edition.id,
                contributor_id=contributor.id,
                role=role_text,
                sort_order=order,
            )
        )
        out.append({"name": name, "role": role_text})
        order += 1
    db.flush()
    try:
        db.expire(edition, ["contributor_links"])
    except Exception:
        pass
    return out


def _replace_tags(db: Session, edition: Edition, tags: list[str]) -> list[str]:
    """清空并重建 edition_tags；已有 Tag 复用，新 Tag 创建为 confirmed=False, source='ai'。"""
    names = rules.normalize_tags(tags)
    db.execute(delete(EditionTag).where(EditionTag.edition_id == edition.id))
    db.flush()
    out: list[str] = []
    for name in names:
        tag = db.scalar(select(Tag).where(Tag.name == name))
        if tag is None:
            tag = Tag(name=name, confirmed=False, source="ai")
            db.add(tag)
            db.flush()
        db.add(EditionTag(edition_id=edition.id, tag_id=tag.id))
        out.append(name)
    db.flush()
    try:
        db.expire(edition, ["tag_links"])
    except Exception:
        pass
    return out


def _find_or_create_set(db: Session, name: str, volume_total: int | None = None) -> BookSet:
    book_set = db.scalar(select(BookSet).where(BookSet.name == name))
    if book_set is None:
        book_set = BookSet(name=name, total_volumes=volume_total)
        db.add(book_set)
        db.flush()
    elif volume_total is not None and book_set.total_volumes is None:
        book_set.total_volumes = volume_total
        db.flush()
    return book_set


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def execute_lookup(
    db: Session,
    settings: Settings,
    job: Job,
    *,
    deepseek: DeepSeekClient | None = None,
    http_client: httpx.Client | None = None,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    resolve_host: Callable[[str, int], list[str]] | None = None,
    cover_enabled: bool = True,
    cover_fetcher: Callable[..., cover_service.CoverResult] | None = None,
) -> LookupOutcome:
    """执行一次已领取（status=running）的 lookup 任务，写入终态并返回结果。

    技术性失败（DeepSeekError / LookupSetupError / 其他异常）向上抛出，由 worker 负责重试/失败写回。
    成功/待核对/未匹配等业务终态在此函数内写回 job、edition、lookup_results。

    时间语义：``clock`` 为时间源（默认 utcnow；测试可注入固定时钟）。ai_usage.created_at 用调用时刻，
    finished_at / last_fetched_at / updated_at / lookup_result.created_at / total_ms 用**实际完成时刻**；
    lookup_result.duration_ms 用 time.monotonic 计算的本次 processing 耗时。
    """
    base_clock = clock or ((lambda: now) if now is not None else utcnow)

    def clock_fn() -> datetime:
        return _as_utc(base_clock())

    started_mono = time.monotonic()
    payload = job.payload_json if isinstance(job.payload_json, dict) else {}

    edition = db.get(Edition, job.target_id) if job.target_id else None
    if edition is None or edition.deleted_at is not None:
        raise LookupSetupError(
            "目标任务对应的书目不存在或已删除",
            code="edition_not_found",
            user_message="目标任务对应的书目不存在，无法执行资料查询",
        )

    # ---- 输入 ISBN / 原始条码 / 提示词 -----------------------------------
    isbn_candidates = [edition.isbn13, payload.get("isbn13")]
    isbn13 = ""
    for cand in isbn_candidates:
        if not cand:
            continue
        cleaned = clean_isbn(str(cand))
        if validate_isbn(cleaned).valid and len(cleaned) == 13:
            isbn13 = cleaned
            break
    if not isbn13:
        raise LookupSetupError(
            "书目缺少有效 ISBN-13，无法执行资料查询",
            code="invalid_isbn",
            user_message="书目缺少有效的 ISBN-13，无法执行资料查询",
        )
    isbn10 = edition.isbn10 or isbn13_to_isbn10(isbn13)
    raw_barcode = str(edition.raw_isbn or payload.get("raw_barcode") or isbn13).strip() or isbn13
    title_hint = sv.clean_text(payload.get("title_hint"), max_len=200, multiline=False)
    mode = resolve_mode(job, settings)
    prompt_version = prompts.prompt_version_for_mode(mode)
    max_sources = max(1, int(getattr(settings, "lookup_max_sources", 6) or 6))
    max_content_chars = max(500, int(getattr(settings, "lookup_max_content_chars", 4000) or 4000))

    # 共享 HTTP 客户端（可注入 MockTransport；DeepSeek 与封面共用，连接复用）
    owns_client = False
    client: httpx.Client | None = http_client
    ds: DeepSeekClient | None = deepseek
    if client is None and ds is not None:
        client = getattr(ds, "http_client", None)
    if client is None:
        client = httpx.Client(
            timeout=httpx.Timeout(float(settings.lookup_timeout_seconds or 120.0), connect=10.0),
            follow_redirects=False,
        )
        owns_client = True
    if ds is None:
        ds = DeepSeekClient(settings, http_client=client)

    search_queries: list[str] = []
    sources: list[dict] = []
    raw_ai_storage: dict | None = None
    chat: ChatResult | None = None
    parsed: dict | None = None

    try:
        # ================= 阶段一：检索 + 结构化核对 =================
        if mode == "web_tools":
            messages = prompts.build_messages(
                "web_tools",
                isbn13=isbn13,
                raw_barcode=raw_barcode,
                title_hint=title_hint,
                existing_tags=existing_tags_for_prompt(db),
            )
            chat = ds.chat_web_tools(messages)
            _record_model_usage(
                db, settings, job, edition, chat.usage, purpose=PURPOSE_WEB, now=clock_fn(), model=chat.model
            )
            parsed = _parse_ai_output(
                chat.content, mode="web_tools", server_tool_calls=chat.server_tool_calls
            )
            collected = sv.collect_web_tool_sources(chat.server_tool_calls)
            search_queries = list(collected.get("queries") or [])
            sources = sv.build_sources_from_pool(
                collected.get("raw_sources") or [],
                max_sources=WEB_TOOLS_MAX_SOURCES,
                max_content_chars=max_content_chars,
                diversify=False,
            )
            raw_ai_storage = {
                "output": parsed,
                "server_tool_calls": chat.server_tool_calls or [],
                "model": chat.model,
                "usage": chat.usage,
                "finish_reason": chat.finish_reason,
                "collected_queries": search_queries,
                "real_sources_count": len(sources),
            }
        else:
            # 两段检索（v2）：主查询 `"<isbn>"` + 辅助查询 `"<isbn>" 版次`；两段都做，合并去重。
            # 每次 HTTP 200 且 results 非空的查询各计 0.005 元；空结果不计费。
            cached = _get_cached_search(job, isbn13)
            raw_counts: dict[str, int] = {}
            noise_dropped: list[dict] = []
            if cached is not None:
                sources = cached["sources"]
                search_queries = list(cached["search_queries"])
                raw_counts = dict(cached.get("raw_counts") or {})
                noise_dropped = list(cached.get("noise_dropped") or [])
                logger.info(
                    "lookup search cache reused job=%s isbn=%s sources=%s", job.id, isbn13, len(sources)
                )
            else:
                ori_question = f"查询 ISBN {isbn13} 对应的图书资料"
                queries = [f'"{isbn13}"', f'"{isbn13}" 版次']
                merged_raw: list[dict] = []
                for q in queries:
                    search_queries.append(q)
                    raw_results = ds.search(
                        q, count=SEARCH_COUNT, need_content=True, ori_question=ori_question
                    )
                    raw_counts[f"raw:{q}"] = len(raw_results)
                    if raw_results:
                        _record_search_usage(db, settings, job, edition, now=clock_fn(), query=q)
                    relevant = sv.filter_relevant_results(raw_results, isbn13, isbn10)
                    raw_counts[f"relevant:{q}"] = len(relevant)
                    # 合并去重（按 url identity），保留先出现顺序；后续 build_sources 会再次合并
                    seen_keys = {sv.url_identity(r.get("url")) for r in merged_raw if isinstance(r, dict)}
                    for item in relevant:
                        key = sv.url_identity(item.get("url"))
                        if key and key not in seen_keys:
                            seen_keys.add(key)
                            merged_raw.append(item)

                # 噪声过滤（期刊/论文/PDF/教学大纲/列表索引页/无关课程页…）；不足 3 条时放宽保留
                noise_info = sv.filter_noise_results(merged_raw, isbn13=isbn13, isbn10=isbn10)

                # 两段检索 + 噪声过滤后来源仍不足 6 条，且已有相关结果 → 追加一次无引号 ISBN 补充查询
                # （仅此场景 +0.005 元；空结果不计费；正常 6+ 条时严格保持两段检索上限 0.01 元）
                def _kept_keys(info: dict) -> set[str]:
                    return {sv.url_identity(r.get("url")) for r in info.get("kept") or [] if sv.url_identity(r.get("url"))}

                if len(_kept_keys(noise_info)) < 6 and merged_raw:
                    sup_query = isbn13
                    search_queries.append(sup_query)
                    sup_raw = ds.search(sup_query, count=SEARCH_COUNT, need_content=True, ori_question=ori_question)
                    raw_counts[f"raw:{sup_query}"] = len(sup_raw)
                    if sup_raw:
                        _record_search_usage(db, settings, job, edition, now=clock_fn(), query=sup_query)
                    sup_rel = sv.filter_relevant_results(sup_raw, isbn13, isbn10)
                    raw_counts[f"relevant:{sup_query}"] = len(sup_rel)
                    seen_keys = {sv.url_identity(r.get("url")) for r in merged_raw if isinstance(r, dict)}
                    for item in sup_rel:
                        key = sv.url_identity(item.get("url"))
                        if key and key not in seen_keys:
                            seen_keys.add(key)
                            merged_raw.append(item)
                    noise_info = sv.filter_noise_results(merged_raw, isbn13=isbn13, isbn10=isbn10)

                kept_raw = noise_info["kept"]
                noise_dropped = [
                    {"url": r.get("url"), "title": (r.get("title") or "")[:120], "reason": reason}
                    for r, reason in noise_info["dropped"]
                ]
                raw_counts["noise_dropped"] = len(noise_dropped)
                raw_counts["noise_relaxed"] = 1 if noise_info["relaxed"] else 0
                raw_counts["kept_after_noise"] = len(kept_raw)

                # 每源正文上限：兼顾 8 条来源与总正文预算（≤ 28000 字符），避免 token/成本暴涨
                total_content_budget = 28000
                per_source_cap = min(
                    max_content_chars, max(1200, total_content_budget // max(1, max_sources))
                )
                sources = sv.build_sources_from_pool(
                    kept_raw,
                    max_sources=max_sources,
                    max_content_chars=per_source_cap,
                    diversify=True,
                    prefer_quality=True,
                    total_content_budget=total_content_budget,
                )
                if sources:
                    _store_search_cache(
                        db,
                        job,
                        isbn13=isbn13,
                        sources=sources,
                        search_queries=search_queries,
                        raw_counts=raw_counts,
                        now=clock_fn(),
                        noise_dropped=noise_dropped,
                    )

            if not sources:
                # 没有任何与 ISBN 相关的结果：不调用模型，不填事实
                return _finalize_not_found(
                    db,
                    settings,
                    job,
                    edition,
                    edition_snapshot(edition),
                    isbn13=isbn13,
                    mode=mode,
                    prompt_version=prompt_version,
                    search_queries=search_queries,
                    now=clock_fn(),
                    started_mono=started_mono,
                    raw_counts=raw_counts,
                )

            messages = prompts.build_messages(
                "search_api",
                isbn13=isbn13,
                raw_barcode=raw_barcode,
                title_hint=title_hint,
                sources=sources,
                existing_tags=existing_tags_for_prompt(db),
            )
            chat = ds.chat_json(messages)
            _record_model_usage(
                db, settings, job, edition, chat.usage, purpose=PURPOSE_EXTRACT, now=clock_fn(), model=chat.model
            )
            parsed = _parse_ai_output(chat.content, mode="search_api")
            raw_ai_storage = {
                "output": parsed,
                "model": chat.model,
                "usage": chat.usage,
                "finish_reason": chat.finish_reason,
            }

        # ================= 阶段二：服务端校验 =================
        snapshot = edition_snapshot(edition)
        retrieved_at = sv.format_utc(clock_fn())
        evaluation = sv.evaluate_ai_result(
            ai=parsed,
            sources=sources,
            isbn13=isbn13,
            isbn10=isbn10,
            mode=mode,
            existing=snapshot,
            retrieved_at=retrieved_at,
            raw_barcode=raw_barcode,
        )

        # ================= 阶段三：封面抓取（失败不影响状态） =================
        cover_result: cover_service.CoverResult | None = None
        cover_warnings: list[str] = []
        # 用户手动上传/拍摄的封面（cover_source_url=manual...）始终优先，自动查询不再覆盖
        manual_cover = str(edition.cover_source_url or "").startswith("manual")
        if cover_enabled and sources and evaluation["match_status"] in ("matched", "ambiguous") and not manual_cover:
            fetcher = cover_fetcher or cover_service.fetch_cover
            try:
                cover_result = fetcher(
                    edition.id,
                    sources,
                    covers_path=settings.covers_path,
                    isbn13=isbn13,
                    max_bytes=int(getattr(settings, "cover_max_bytes", 8 * 1024 * 1024)),
                    timeout=min(
                        float(getattr(settings, "cover_timeout_seconds", 10.0) or 10.0), COVER_REQUEST_TIMEOUT_CAP
                    ),
                    # 封面总时间预算：避免个别站点 403/超时把单本耗时拖到 15s 以上（失败不影响状态）
                    total_budget=min(float(getattr(settings, "cover_timeout_seconds", 10.0) or 10.0), COVER_TOTAL_BUDGET_SECONDS),
                    client=client,
                    resolve_host=resolve_host,
                    existing_path=edition.cover_path,
                    existing_source_url=edition.cover_source_url,
                )
            except Exception as exc:  # 封面失败不影响入库
                logger.warning("封面抓取异常 job=%s err=%s", job.id, type(exc).__name__)
                cover_result = cover_service.CoverResult(warnings=[f"封面抓取异常：{type(exc).__name__}"])
            cover_warnings = list(cover_result.warnings or [])
            if cover_result.pages_attempted or cover_result.images_attempted or cover_result.warnings:
                logger.info(
                    "cover job=%s pages=%s images=%s downloaded=%s kept=%s warnings=%s",
                    job.id,
                    cover_result.pages_attempted,
                    cover_result.images_attempted,
                    cover_result.downloaded,
                    cover_result.kept_existing,
                    len(cover_warnings),
                )

        # ================= 阶段四：物化写入 =================
        # 关键：使用实际完成时刻写 finished_at / last_fetched_at / updated_at / lookup_result.created_at，
        # 而不是任务开始时刻；processing 耗时仍用 time.monotonic 差值。
        return _finalize_matched_or_review(
            db,
            settings,
            job,
            edition,
            evaluation,
            snapshot=snapshot,
            sources=sources,
            search_queries=search_queries,
            raw_ai_storage=raw_ai_storage or {},
            chat=chat,
            mode=mode,
            prompt_version=prompt_version,
            isbn13=isbn13,
            now=clock_fn(),
            started_mono=started_mono,
            cover_result=cover_result,
            cover_warnings=cover_warnings,
        )
    except DeepSeekError as exc:
        # 附带失败上下文，供 worker 写失败的 LookupResult（不写日志原文/Key）
        if not exc.search_queries:
            exc.search_queries = list(search_queries)
        if not exc.sources_raw:
            exc.sources_raw = list(sources)
        if exc.mode is None:
            exc.mode = mode
        if exc.prompt_version is None:
            exc.prompt_version = prompt_version
        raise
    finally:
        if owns_client and client is not None:
            try:
                client.close()
            except Exception:  # pragma: no cover
                pass


# ---------------------------------------------------------------------------
# 未匹配（检索无相关结果，未调用模型）
# ---------------------------------------------------------------------------
def _finalize_not_found(
    db: Session,
    settings: Settings,
    job: Job,
    edition: Edition,
    snapshot: dict,
    *,
    isbn13: str,
    mode: str,
    prompt_version: str,
    search_queries: list[str],
    now: datetime,
    started_mono: float,
    raw_counts: dict,
) -> LookupOutcome:
    has_old = bool(snapshot.get("has_facts"))
    info_status = INFO_NEEDS_REVIEW if has_old else INFO_NOT_FOUND
    reasons = ["not_found_keep_old_facts"] if has_old else []
    job_status = _job_status_for_info(info_status)

    # 保留旧事实/旧来源/旧冲突/旧候选/旧封面；新书目保持空
    auto_filled = bool(edition.auto_filled) if has_old else False
    edition.info_status = info_status
    edition.last_fetched_at = now
    edition.updated_at = now
    edition.version = int(edition.version or 0) + 1
    edition.auto_filled = auto_filled
    edition.missing_fields_json = _compute_missing_fields(edition, snapshot.get("authors") or [])

    warnings = [
        {
            "code": "no_relevant_sources",
            "message": "检索结果中没有任何与输入 ISBN 相关且可追溯的来源，未调用模型",
        }
    ]
    validation = {
        "mode": mode,
        "prompt_version": prompt_version,
        "isbn_input": isbn13,
        "isbn_model": None,
        "isbn_mismatch": False,
        "model_match_status": "not_found",
        "match_status": "not_found",
        "info_status": info_status,
        "auto_filled": auto_filled,
        "previous_info_status": snapshot.get("info_status"),
        "needs_review_reasons": reasons,
        "key_fields_sourced": {k: None for k in KEY_FACT_FIELDS},
        "core_sources_ok": False,
        "evidence_ok": False,
        "checks": {
            "isbn_match": True,
            "effective_match_status": "not_found",
            "sources_count": 0,
            "search_evidence_count": 0,
            "field_sources_valid": 0,
            "conflicts_count": 0,
            "candidates_count": 0,
            "resolved_differences_count": 0,
            "evidence_ok": False,
            "core_sources_ok": False,
            "facts_adopted": [],
            "facts_kept": [],
            "search_raw_counts": raw_counts,
            "no_model_call": True,
        },
        "warnings": warnings,
        "conflicts": [],
        "resolved_differences": [],
        "search_queries": list(search_queries),
        "facts_written": [],
        "facts_kept": [],
    }
    normalized = {
        "isbn13": isbn13,
        "info_status": info_status,
        "match_status": "not_found",
        "adopted_fields": {},
        "facts_written": [],
        "facts_kept": [],
        "missing_fields": edition.missing_fields_json,
        "conflicts": edition.conflicts_json or [],
        "resolved_differences": [],
        "candidates": edition.candidates_json or [],
        "sources": edition.sources_json or [],
        "search_evidence": edition.search_evidence_json or [],
        "auto_filled": auto_filled,
        "needs_review_reasons": reasons,
        "warnings": ["no_relevant_sources"],
    }

    duration_ms = max(1, int((time.monotonic() - started_mono) * 1000))
    cost = _job_cost(db, job.id)
    lookup_result = LookupResult(
        edition_id=edition.id,
        job_id=job.id,
        isbn13=isbn13,
        provider=PROVIDER,
        model=settings.deepseek_model,
        mode=mode,
        prompt_version=prompt_version,
        status=job_status,
        search_queries_json=list(search_queries),
        sources_json=[],
        raw_ai_json=None,
        normalized_json=normalized,
        validation_json=validation,
        error=None,
        duration_ms=duration_ms,
        cost_estimate=cost,
        created_at=now,
    )
    db.add(lookup_result)
    db.flush()

    total_ms = _total_elapsed_ms(job, now)
    job.status = job_status
    job.error = None
    job.finished_at = now
    job.updated_at = now
    job.result_json = {
        "info_status": info_status,
        "match_status": "not_found",
        "lookup_result_id": lookup_result.id,
        "cost_estimate": cost,
        "duration_ms": total_ms,
        "isbn13": isbn13,
        "mode": mode,
        "attempt": job.attempts,
        "cover_path": edition.cover_path,
        "sources_count": 0,
        "error_code": None,
        "reason": "no_relevant_sources",
    }
    db.commit()
    logger.info(
        "lookup not_found job=%s isbn=%s attempt=%s status=%s info_status=%s cost=%.6f duration_ms=%s reasons=%s",
        job.id, isbn13, job.attempts, job_status, info_status, cost, duration_ms, reasons,
    )
    return LookupOutcome(
        info_status=info_status,
        match_status="not_found",
        job_status=job_status,
        lookup_result_id=lookup_result.id,
        cost_estimate=cost,
        duration_ms=duration_ms,
        auto_filled=auto_filled,
    )


# ---------------------------------------------------------------------------
# 模型结果物化（matched / ambiguous / isbn_mismatch / not_found（模型判定））
# ---------------------------------------------------------------------------
def _finalize_matched_or_review(
    db: Session,
    settings: Settings,
    job: Job,
    edition: Edition,
    evaluation: dict,
    *,
    snapshot: dict,
    sources: list[dict],
    search_queries: list[str],
    raw_ai_storage: dict,
    chat: ChatResult | None,
    mode: str,
    prompt_version: str,
    isbn13: str,
    now: datetime,
    started_mono: float,
    cover_result: cover_service.CoverResult | None,
    cover_warnings: list[str],
) -> LookupOutcome:
    effective = evaluation["match_status"]
    adopted: dict[str, Any] = dict(evaluation.get("adopted_fields") or {})
    manual_fields = list(snapshot.get("manual_fields") or [])
    manual_set = set(manual_fields)
    old_sources = list(snapshot.get("old_sources") or [])
    old_evidence = list(snapshot.get("old_evidence") or [])
    old_conflicts = list(snapshot.get("old_conflicts") or [])
    old_candidates = list(snapshot.get("old_candidates") or [])
    old_authors = list(snapshot.get("authors") or [])
    has_old_facts = bool(snapshot.get("has_facts"))

    written_fields: list[str] = []
    current_authors: list[dict] = old_authors

    # ---- 1) 采纳的事实字段写入（跳过 manual / 冲突 / 无来源） ----------------
    if effective == "matched":
        for field, value in adopted.items():
            if field in ("authors", "set_name", "volume_label", "volume_index", "volume_total"):
                continue
            if field == "toc":
                edition.toc_json = value
            else:
                setattr(edition, field, value)
            written_fields.append(field)

        if "authors" in adopted:
            current_authors = _replace_authors(db, edition, adopted["authors"])
            written_fields.append("authors")

        if any(f in adopted for f in sv.SET_FIELDS):
            if "set_name" in adopted:
                book_set = _find_or_create_set(
                    db, str(adopted["set_name"]), volume_total=adopted.get("volume_total")
                )
                edition.set_id = book_set.id
                written_fields.append("set_name")
            for f in ("volume_label", "volume_index", "volume_total"):
                if f in adopted:
                    setattr(edition, f, adopted[f])
                    written_fields.append(f)

    # ---- 2) 分类 / 标签 / AI 摘要 -----------------------------------------
    classification = evaluation.get("classification") or {}
    class_warnings = list(classification.get("warnings") or [])
    cat_locked = ("category_l1" in manual_set) or ("category_l2" in manual_set)
    tags_locked = "tags" in manual_set
    summary_locked = "ai_summary" in manual_set
    applied_category: dict | None = None
    applied_tags: list[str] = []
    applied_summary: str | None = None

    if effective == "matched":
        if not cat_locked:
            l1 = classification.get("category_l1")
            l2 = classification.get("category_l2")
            if l1:
                cat_id = _resolve_category_id(db, l1, l2)
                if cat_id is not None:
                    edition.category_id = cat_id
                    applied_category = {"category_l1": l1, "category_l2": l2, "category_id": cat_id}
                else:
                    class_warnings.append(
                        {"code": "category_lookup_failed", "message": f"分类“{l1}”在分类表中未找到对应记录，未写入分类"}
                    )
        if not tags_locked:
            tags = list(classification.get("tags") or [])
            if tags:
                applied_tags = _replace_tags(db, edition, tags)
            else:
                class_warnings.append(
                    {"code": "tags_empty", "message": "模型未给出标签，保留原标签/不写入标签"}
                )
        if not summary_locked and classification.get("ai_summary"):
            edition.ai_summary = classification["ai_summary"]
            applied_summary = classification["ai_summary"]

    classification_audit = {
        "category_l1": classification.get("category_l1"),
        "category_l2": classification.get("category_l2"),
        "raw_category_l1": classification.get("raw_category_l1"),
        "raw_category_l2": classification.get("raw_category_l2"),
        "tags": list(classification.get("tags") or []),
        "ai_summary": classification.get("ai_summary"),
        "applied": {
            "category": applied_category,
            "tags": applied_tags,
            "ai_summary": bool(applied_summary),
            "category_locked": cat_locked,
            "tags_locked": tags_locked,
            "ai_summary_locked": summary_locked,
        },
        "warnings": class_warnings,
        "mode": mode,
        "updated_at": sv.format_utc(now),
    }
    if effective == "matched" or not edition.classification_json:
        if (
            effective == "matched"
            or classification.get("raw_category_l1")
            or classification.get("raw_category_l2")
            or classification.get("tags")
            or classification.get("ai_summary")
            or class_warnings
        ):
            edition.classification_json = classification_audit

    # ---- 3) 冲突 / 候选 / 证据 / 来源 / 封面 --------------------------------
    new_conflicts = list(evaluation.get("conflicts") or [])
    new_candidates = list(evaluation.get("candidates") or [])
    new_evidence = list(evaluation.get("search_evidence") or [])
    new_sources = list(evaluation.get("sources_json") or [])

    # 任务执行期间用户可能刚上传/拍摄了封面（本 ORM 对象是旧快照）；应用封面结果前再查一次库，
    # 手动封面绝不被后台任务覆盖。
    fresh_cover_source = db.scalar(select(Edition.cover_source_url).where(Edition.id == edition.id))
    manual_cover_now = str(fresh_cover_source or "").startswith("manual")

    if effective == "matched":
        adopted_set = set(adopted.keys())
        kept_old_sources = [
            s
            for s in old_sources
            if isinstance(s, dict) and str(s.get("field") or "") not in adopted_set
        ]
        edition.sources_json = _dedupe_sources(new_sources + kept_old_sources)
        edition.search_evidence_json = new_evidence
        edition.conflicts_json = new_conflicts
        edition.candidates_json = []
        if cover_result is not None and cover_result.cover_path and not manual_cover_now:
            edition.cover_path = cover_result.cover_path
            edition.cover_source_url = cover_result.cover_source_url
    elif effective in ("ambiguous", "isbn_mismatch"):
        # 不采纳新事实；保留旧事实与旧来源；保存候选/冲突/证据供人工核对
        edition.sources_json = old_sources
        edition.search_evidence_json = new_evidence if new_evidence else old_evidence
        edition.conflicts_json = new_conflicts
        edition.candidates_json = new_candidates
        if cover_result is not None and cover_result.cover_path and not edition.cover_path and not manual_cover_now:
            edition.cover_path = cover_result.cover_path
            edition.cover_source_url = cover_result.cover_source_url
    else:  # effective == "not_found"
        # 保留旧事实/旧来源/旧冲突/旧候选/旧证据/旧封面，不改成 complete
        edition.sources_json = old_sources
        edition.search_evidence_json = old_evidence
        edition.conflicts_json = old_conflicts
        edition.candidates_json = old_candidates

    # ---- 4) auto_filled / 时间戳 / 版本 / 缺项 ------------------------------
    if adopted:
        edition.auto_filled = True
    elif has_old_facts:
        edition.auto_filled = bool(edition.auto_filled)
    else:
        edition.auto_filled = False
    auto_filled = bool(edition.auto_filled)

    edition.last_fetched_at = now
    edition.updated_at = now
    edition.version = int(edition.version or 0) + 1
    edition.missing_fields_json = _compute_missing_fields(edition, current_authors)

    # ---- 5) 状态与告警 ------------------------------------------------------
    info_status = evaluation["info_status"]
    match_status = effective
    job_status = _job_status_for_info(info_status)
    # 关键：把最终状态写回 Edition（complete / pending_info / needs_review / not_found）
    # 覆盖 matched（含冲突→needs_review）、ambiguous、isbn_mismatch、模型判定 not_found 各分支。
    edition.info_status = info_status

    warnings: list[dict] = list(evaluation.get("warnings") or [])
    for w in cover_warnings:
        warnings.append({"code": "cover_fetch", "message": str(w)})
    manual_skipped = [f for f in sv.FACT_FIELDS if (evaluation.get("skipped_fields") or {}).get(f) == "manual"]
    if manual_skipped:
        warnings.append(
            {
                "code": "manual_fields_skipped",
                "message": "已跳过人工锁定字段：" + "、".join(manual_skipped),
                "fields": manual_skipped,
            }
        )
    if effective == "matched" and not new_evidence:
        warnings.append(
            {"code": "no_search_evidence", "message": "模型未给出可映射到真实来源的 search_evidence，不能判定为已完善"}
        )
    if effective == "isbn_mismatch":
        warnings.append(
            {
                "code": "isbn_mismatch",
                "message": f"模型返回的 ISBN（{evaluation.get('model_isbn') or '空'}）与输入 ISBN（{isbn13}）不一致，未采纳任何事实字段",
            }
        )
    if effective == "ambiguous":
        warnings.append({"code": "ambiguous", "message": "来源对应多个候选或核心事实无法确定，未自动采纳事实"})
    if effective == "not_found":
        warnings.append({"code": "model_not_found", "message": "模型判断没有与输入 ISBN 对应的来源，未采纳事实"})
    if effective == "matched" and not evaluation.get("evidence_ok") and not any(
        w.get("code") == "no_search_evidence" for w in warnings
    ):
        warnings.append({"code": "no_search_evidence", "message": "证据不足，不能判定为已完善"})

    cover_summary = {
        "attempted_pages": cover_result.pages_attempted if cover_result else 0,
        "attempted_images": cover_result.images_attempted if cover_result else 0,
        "downloaded": bool(cover_result.downloaded) if cover_result else False,
        "kept_existing": bool(cover_result.kept_existing) if cover_result else False,
        "source_page_url": cover_result.source_page_url if cover_result else None,
        "cover_source_url": cover_result.cover_source_url if cover_result else None,
        "warnings": cover_warnings,
        "cover_path": edition.cover_path,
    }
    checks = dict(evaluation.get("checks") or {})
    checks["cover"] = {
        k: cover_summary[k]
        for k in ("attempted_pages", "attempted_images", "downloaded", "kept_existing")
    }
    checks["facts_written"] = written_fields
    checks["facts_kept"] = list(evaluation.get("facts_kept") or [])
    resolved_differences = list(evaluation.get("resolved_differences") or [])
    checks["resolved_differences_count"] = len(resolved_differences)
    checks["resolved_differences_fields"] = [d.get("field") for d in resolved_differences]
    checks["search_queries"] = list(search_queries)
    checks["warnings_total"] = len(warnings)
    checks["auto_filled"] = auto_filled
    checks["info_status"] = info_status
    checks["match_status"] = match_status
    checks["needs_review_reasons"] = list(evaluation.get("needs_review_reasons") or [])
    if chat is not None:
        checks["finish_reason"] = chat.finish_reason
        checks["model"] = chat.model

    validation = {
        "mode": mode,
        "prompt_version": prompt_version,
        "isbn_input": isbn13,
        "isbn_model": evaluation.get("model_isbn"),
        "isbn_mismatch": bool(evaluation.get("isbn_mismatch")),
        "model_match_status": evaluation.get("model_match_status"),
        "match_status": match_status,
        "info_status": info_status,
        "auto_filled": auto_filled,
        "previous_info_status": snapshot.get("info_status"),
        "needs_review_reasons": list(evaluation.get("needs_review_reasons") or []),
        "key_fields_sourced": evaluation.get("key_fields_sourced") or {},
        "key_fields_missing": evaluation.get("key_fields_missing") or [],
        "key_fields_unsourced": evaluation.get("key_fields_unsourced") or [],
        "core_missing": evaluation.get("core_missing") or [],
        "core_sources_ok": bool(evaluation.get("core_sources_ok")),
        "evidence_ok": bool(evaluation.get("evidence_ok")),
        "checks": checks,
        "warnings": warnings,
        "conflicts": edition.conflicts_json or [],
        "resolved_differences": resolved_differences,
        "facts_written": written_fields,
        "facts_kept": list(evaluation.get("facts_kept") or []),
        "manual_fields": manual_fields,
        "skipped_fields": evaluation.get("skipped_fields") or {},
        "search_queries": list(search_queries),
        "sources_count": len(sources),
        "validated_field_sources": _compact_mappings(evaluation.get("mappings")),
        "dropped_field_sources": evaluation.get("dropped_mappings") or [],
        "cover": cover_summary,
        "classification": {
            "raw_category_l1": classification.get("raw_category_l1"),
            "raw_category_l2": classification.get("raw_category_l2"),
            "category_l1": classification.get("category_l1"),
            "category_l2": classification.get("category_l2"),
            "tags": classification.get("tags") or [],
            "applied_category": applied_category,
            "applied_tags": applied_tags,
            "ai_summary_applied": bool(applied_summary),
            "warnings": class_warnings,
        },
    }

    normalized = {
        "isbn13": isbn13,
        "info_status": info_status,
        "match_status": match_status,
        "model_match_status": evaluation.get("model_match_status"),
        "adopted_fields": adopted if effective == "matched" else {},
        "facts_written": written_fields,
        "facts_kept": list(evaluation.get("facts_kept") or []),
        "authors": current_authors,
        "category": applied_category,
        "tags": applied_tags,
        "ai_summary": applied_summary,
        "missing_fields": edition.missing_fields_json,
        "conflicts": edition.conflicts_json or [],
        "resolved_differences": [
            {k: d.get(k) for k in ("field", "values", "chosen", "chosen_source", "rule")}
            for d in resolved_differences
        ],
        "candidates": edition.candidates_json or [],
        "sources": edition.sources_json or [],
        "search_evidence": edition.search_evidence_json or [],
        "cover_path": edition.cover_path,
        "cover_source_url": edition.cover_source_url,
        "auto_filled": auto_filled,
        "needs_review_reasons": list(evaluation.get("needs_review_reasons") or []),
        "warnings": [w.get("code") for w in warnings if isinstance(w, dict)],
    }

    duration_ms = max(1, int((time.monotonic() - started_mono) * 1000))
    cost = _job_cost(db, job.id)
    lookup_result = LookupResult(
        edition_id=edition.id,
        job_id=job.id,
        isbn13=isbn13,
        provider=PROVIDER,
        model=(chat.model if chat is not None else None) or settings.deepseek_model,
        mode=mode,
        prompt_version=prompt_version,
        status=job_status,
        search_queries_json=list(search_queries),
        sources_json=_compact_sources(sources),
        raw_ai_json=raw_ai_storage,
        normalized_json=normalized,
        validation_json=validation,
        error=None,
        duration_ms=duration_ms,
        cost_estimate=cost,
        created_at=now,
    )
    db.add(lookup_result)
    db.flush()

    total_ms = _total_elapsed_ms(job, now)
    job.status = job_status
    job.error = None
    job.finished_at = now
    job.updated_at = now
    job.result_json = {
        "info_status": info_status,
        "match_status": match_status,
        "lookup_result_id": lookup_result.id,
        "cost_estimate": cost,
        "duration_ms": total_ms,
        "isbn13": isbn13,
        "mode": mode,
        "attempt": job.attempts,
        "cover_path": edition.cover_path,
        "sources_count": len(edition.search_evidence_json or []),
        "error_code": None,
    }
    db.commit()
    logger.info(
        "lookup done job=%s isbn=%s mode=%s attempt=%s status=%s info_status=%s match=%s cost=%.6f duration_ms=%s sources=%s evidence=%s facts=%s warnings=%s",
        job.id,
        isbn13,
        mode,
        job.attempts,
        job_status,
        info_status,
        match_status,
        cost,
        duration_ms,
        len(sources),
        len(edition.search_evidence_json or []),
        len(written_fields),
        len(warnings),
    )
    return LookupOutcome(
        info_status=info_status,
        match_status=match_status,
        job_status=job_status,
        lookup_result_id=lookup_result.id,
        cost_estimate=cost,
        duration_ms=duration_ms,
        auto_filled=auto_filled,
    )


# ---------------------------------------------------------------------------
# 失败终态写回（worker 在重试耗尽 / 不可重试错误 / 预算耗尽时调用）
# ---------------------------------------------------------------------------
def finalize_failed_job(
    db: Session,
    settings: Settings,
    job_id: int,
    *,
    now: datetime | None = None,
    error_message: str,
    error_code: str = "lookup_failed",
    error_detail: str | None = None,
    retryable: bool = False,
    attempts_exhausted: bool = False,
    raw_ai_json: dict | None = None,
    search_queries: list[str] | None = None,
    sources_raw: list[dict] | None = None,
    mode: str | None = None,
    prompt_version: str | None = None,
    duration_ms: int | None = None,
) -> dict:
    """写任务失败终态：job.failed、失败 LookupResult、必要时把空书目置为 pending_info。

    - 不修改 P0Sample；不覆盖已有事实字段（仅当书目为 querying 且无任何事实时改为 pending_info）；
    - error 为面向用户的中文摘要（已脱敏，不含 Key）；详细错误只进 validation_json 的 error.detail。
    """
    now = _as_utc(now)
    job = db.get(Job, job_id)
    if job is None:
        return {"job_id": job_id, "status": "missing", "error": "任务不存在"}
    payload = job.payload_json if isinstance(job.payload_json, dict) else {}
    edition = db.get(Edition, job.target_id) if job.target_id else None

    resolved_mode = mode if mode in prompts.MODES else resolve_mode(job, settings)
    resolved_prompt = prompt_version or prompts.prompt_version_for_mode(resolved_mode)
    api_key = settings.deepseek_api_key or ""
    error_text = redact_secret(error_message or "资料查询失败", api_key).strip()[:800] or "资料查询失败"
    if retryable and attempts_exhausted:
        error_text = f"{error_text}（已自动重试 {job.attempts} 次仍失败，请稍后重试）"
    detail = redact_secret(error_detail, api_key)[:500] if error_detail else None
    isbn13 = ""
    if edition is not None:
        isbn13 = clean_isbn(str(edition.isbn13 or payload.get("isbn13") or ""))
    else:
        isbn13 = clean_isbn(str(payload.get("isbn13") or ""))

    if edition is not None:
        facts = edition_has_facts(edition)
        if not facts and edition.info_status == INFO_QUERYING:
            edition.info_status = INFO_PENDING
            edition.version = int(edition.version or 0) + 1
            edition.updated_at = now
            try:
                edition.missing_fields_json = _compute_missing_fields(edition)
            except Exception:
                pass
        # 有旧事实或无事实但非 querying：保留原状态与数据（不改成 complete）

    job.status = JOB_FAILED
    job.error = error_text
    job.finished_at = now
    job.updated_at = now

    cost = _job_cost(db, job.id)
    total_ms = _total_elapsed_ms(job, now)
    attempt_ms = int(duration_ms) if duration_ms is not None else total_ms

    lookup_result: LookupResult | None = None
    if edition is not None:
        normalized = {
            "isbn13": isbn13,
            "info_status": edition.info_status,
            "match_status": None,
            "adopted_fields": {},
            "facts_written": [],
            "error_code": error_code,
            "error": error_text,
            "auto_filled": bool(edition.auto_filled),
            "missing_fields": list(edition.missing_fields_json or []),
        }
        validation = {
            "mode": resolved_mode,
            "prompt_version": resolved_prompt,
            "isbn_input": isbn13 or None,
            "isbn_model": None,
            "isbn_mismatch": False,
            "model_match_status": None,
            "match_status": None,
            "info_status": edition.info_status,
            "auto_filled": bool(edition.auto_filled),
            "error": {
                "code": error_code,
                "message": error_text,
                "detail": detail,
                "retryable": bool(retryable),
                "attempts": int(job.attempts or 0),
                "attempts_exhausted": bool(attempts_exhausted),
            },
            "warnings": [
                {
                    "code": error_code,
                    "message": error_text,
                }
            ],
            "checks": {
                "isbn_match": True,
                "sources_count": len(sources_raw or []),
                "evidence_ok": False,
                "core_sources_ok": False,
                "facts_adopted": [],
                "facts_kept": [],
                "search_queries": list(search_queries or []),
            },
            "search_queries": list(search_queries or []),
            "facts_written": [],
            "facts_kept": [],
            "cover": {"attempted_pages": 0, "attempted_images": 0, "downloaded": False, "kept_existing": False},
        }
        lookup_result = LookupResult(
            edition_id=edition.id,
            job_id=job.id,
            isbn13=isbn13 or None,
            provider=PROVIDER,
            model=settings.deepseek_model,
            mode=resolved_mode,
            prompt_version=resolved_prompt,
            status="failed",
            search_queries_json=list(search_queries or []),
            sources_json=_compact_sources(sources_raw or []),
            raw_ai_json=raw_ai_json,
            normalized_json=normalized,
            validation_json=validation,
            error=error_text,
            duration_ms=max(0, attempt_ms),
            cost_estimate=cost,
            created_at=now,
        )
        db.add(lookup_result)
        db.flush()

    job.result_json = {
        "info_status": edition.info_status if edition is not None else None,
        "match_status": None,
        "lookup_result_id": lookup_result.id if lookup_result is not None else None,
        "cost_estimate": cost,
        "duration_ms": total_ms,
        "isbn13": isbn13 or None,
        "mode": resolved_mode,
        "attempt": int(job.attempts or 0),
        "error_code": error_code,
        "retryable": bool(retryable),
        "attempts_exhausted": bool(attempts_exhausted),
    }
    db.commit()
    logger.warning(
        "lookup failed job=%s isbn=%s mode=%s attempts=%s/%s code=%s error=%s cost=%.6f",
        job.id, isbn13 or "-", resolved_mode, job.attempts, job.max_attempts, error_code, error_text,
        cost,
    )
    return {
        "job_id": job.id,
        "status": JOB_FAILED,
        "error": error_text,
        "error_code": error_code,
        "attempts": int(job.attempts or 0),
        "lookup_result_id": lookup_result.id if lookup_result is not None else None,
        "info_status": edition.info_status if edition is not None else None,
        "cost_estimate": cost,
        "duration_ms": total_ms,
        "isbn13": isbn13 or None,
        "mode": resolved_mode,
    }
