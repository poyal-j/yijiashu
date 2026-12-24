"""AI 设置、预算与任务入队。"""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import (
    BUDGET_BUCKET_FIRST_BUILD,
    BUDGET_BUCKET_MONTHLY,
    DEFAULT_TIMEZONE,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_STATUSES,
    JOB_TARGET_EDITION,
    JOB_TYPE_LOOKUP,
    PRICING_2026_12,
)
from ..db import utcnow
from ..errors import conflict
from ..models import AiUsage, Edition, Job, Setting, User
from .ai_key import (
    API_KEY_ENV_NAME,
    api_key_source_label,
    mask_api_key,
    resolve_api_key,
)
from .notify import notify_email_summary

SETTINGS_KEY = "ai_settings"

DEFAULT_LOOKUP_MODES = [
    {"value": "search_api", "label": "Search API 检索 + 结构化核对（推荐）"},
    {"value": "web_tools", "label": "服务端联网工具 + 单次核对（实验）"},
]


def _clean_research_focuses(raw: object) -> list[str]:
    """关注方向：去空白/去重/限长，最多 12 条；支持“方向:权重”或纯方向文本。"""
    if isinstance(raw, str):
        raw_items = raw.replace("，", "\n").replace(",", "\n").splitlines()
    elif isinstance(raw, (list, tuple)):
        raw_items = [str(item) for item in raw]
    else:
        return []
    result: list[str] = []
    for item in raw_items:
        text = " ".join(item.split()).strip()
        if not text:
            continue
        text = text[:60]
        if text not in result:
            result.append(text)
        if len(result) >= 12:
            break
    return result


def _default_ai_settings() -> dict:
    s = get_settings()
    return {
        "monthly_budget_cny": float(s.default_monthly_budget_cny),
        "first_build_budget_cny": float(s.default_first_build_budget_cny),
        "lookup_mode": s.lookup_mode if s.lookup_mode in {"search_api", "web_tools"} else "search_api",
        # V1.1 月度调研：默认每月 1 日 02:00（北京时间）自动生成；关注方向为空时由馆藏重点推导
        "research_enabled": True,
        "research_day": 1,
        "research_hour": 2,
        "research_focuses": [],
        # 自动月报失败重试：含首次共 max_attempts 次，连续失败达到上限发邮件通知
        "research_max_attempts": max(1, min(int(getattr(s, "research_max_attempts", 3) or 3), 5)),
        "research_retry_delay_minutes": max(1, min(int(getattr(s, "research_retry_delay_minutes", 15) or 15), 1440)),
    }


def get_ai_settings(db: Session) -> dict:
    row = db.get(Setting, SETTINGS_KEY)
    base = _default_ai_settings()
    if row and isinstance(row.value_json, dict):
        for k in (
            "monthly_budget_cny",
            "first_build_budget_cny",
            "lookup_mode",
            "research_enabled",
            "research_day",
            "research_hour",
            "research_focuses",
            "research_max_attempts",
            "research_retry_delay_minutes",
        ):
            if k in row.value_json and row.value_json[k] is not None:
                base[k] = row.value_json[k]
    base["monthly_budget_cny"] = float(base["monthly_budget_cny"])
    base["first_build_budget_cny"] = float(base["first_build_budget_cny"])
    if base["lookup_mode"] not in {"search_api", "web_tools"}:
        base["lookup_mode"] = "search_api"
    base["research_enabled"] = bool(base["research_enabled"])
    try:
        base["research_day"] = max(1, min(int(base["research_day"]), 28))
    except (TypeError, ValueError):
        base["research_day"] = 1
    try:
        base["research_hour"] = max(0, min(int(base["research_hour"]), 23))
    except (TypeError, ValueError):
        base["research_hour"] = 2
    base["research_focuses"] = _clean_research_focuses(base["research_focuses"])
    try:
        base["research_max_attempts"] = max(1, min(int(base["research_max_attempts"]), 5))
    except (TypeError, ValueError):
        base["research_max_attempts"] = 3
    try:
        base["research_retry_delay_minutes"] = max(1, min(int(base["research_retry_delay_minutes"]), 1440))
    except (TypeError, ValueError):
        base["research_retry_delay_minutes"] = 15
    return base


def save_ai_settings(db: Session, patch: dict, actor_id: int | None = None) -> dict:
    row = db.get(Setting, SETTINGS_KEY)
    current = get_ai_settings(db)
    for k in ("monthly_budget_cny", "first_build_budget_cny", "lookup_mode"):
        if k in patch and patch[k] is not None:
            current[k] = patch[k]
    if "research_enabled" in patch and patch["research_enabled"] is not None:
        current["research_enabled"] = bool(patch["research_enabled"])
    if "research_day" in patch and patch["research_day"] is not None:
        try:
            current["research_day"] = max(1, min(int(patch["research_day"]), 28))
        except (TypeError, ValueError):
            pass
    if "research_hour" in patch and patch["research_hour"] is not None:
        try:
            current["research_hour"] = max(0, min(int(patch["research_hour"]), 23))
        except (TypeError, ValueError):
            pass
    if "research_focuses" in patch and patch["research_focuses"] is not None:
        current["research_focuses"] = _clean_research_focuses(patch["research_focuses"])
    if "research_max_attempts" in patch and patch["research_max_attempts"] is not None:
        try:
            current["research_max_attempts"] = max(1, min(int(patch["research_max_attempts"]), 5))
        except (TypeError, ValueError):
            pass
    if "research_retry_delay_minutes" in patch and patch["research_retry_delay_minutes"] is not None:
        try:
            current["research_retry_delay_minutes"] = max(1, min(int(patch["research_retry_delay_minutes"]), 1440))
        except (TypeError, ValueError):
            pass
    if row is None:
        row = Setting(key=SETTINGS_KEY, value_json=current, updated_by=actor_id)
        db.add(row)
    else:
        row.value_json = current
        row.updated_by = actor_id
    db.flush()
    return current


def _month_bounds_utc(now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or utcnow()
    tz = ZoneInfo(DEFAULT_TIMEZONE)
    local_now = now.astimezone(tz)
    start_local = local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start_local.month == 12:
        end_local = start_local.replace(year=start_local.year + 1, month=1)
    else:
        end_local = start_local.replace(month=start_local.month + 1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def get_budget_summary(db: Session, now: datetime | None = None) -> dict:
    ai = get_ai_settings(db)
    month_start, month_end = _month_bounds_utc(now)

    first_spent = db.scalar(
        select(func.coalesce(func.sum(AiUsage.cost_estimate), 0.0)).where(
            AiUsage.budget_bucket == BUDGET_BUCKET_FIRST_BUILD
        )
    ) or 0.0
    first_jobs = db.scalar(
        select(func.count(func.distinct(AiUsage.job_id))).where(
            AiUsage.budget_bucket == BUDGET_BUCKET_FIRST_BUILD, AiUsage.job_id.is_not(None)
        )
    ) or 0

    month_spent = db.scalar(
        select(func.coalesce(func.sum(AiUsage.cost_estimate), 0.0)).where(
            AiUsage.budget_bucket == BUDGET_BUCKET_MONTHLY,
            AiUsage.created_at >= month_start,
            AiUsage.created_at < month_end,
        )
    ) or 0.0
    month_jobs = db.scalar(
        select(func.count(func.distinct(AiUsage.job_id))).where(
            AiUsage.budget_bucket == BUDGET_BUCKET_MONTHLY,
            AiUsage.job_id.is_not(None),
            AiUsage.created_at >= month_start,
            AiUsage.created_at < month_end,
        )
    ) or 0

    first_budget = float(ai["first_build_budget_cny"])
    monthly_budget = float(ai["monthly_budget_cny"])
    return {
        "monthly_budget_cny": monthly_budget,
        "first_build_budget_cny": first_budget,
        "monthly_spent_cny": round(float(month_spent), 6),
        "first_build_spent_cny": round(float(first_spent), 6),
        "monthly_calls": int(month_jobs),
        "first_build_calls": int(first_jobs),
        "budget_paused": {
            "monthly": float(month_spent) >= monthly_budget,
            "first_build": float(first_spent) >= first_budget,
        },
    }


def is_lookup_budget_available(db: Session) -> bool:
    summary = get_budget_summary(db)
    return not summary["budget_paused"]["first_build"]


def active_job_for_edition(db: Session, edition_id: int) -> Job | None:
    return db.scalar(
        select(Job)
        .where(
            Job.target_type == JOB_TARGET_EDITION,
            Job.target_id == edition_id,
            Job.type == JOB_TYPE_LOOKUP,
            Job.status.in_([JOB_QUEUED, JOB_RUNNING]),
        )
        .order_by(Job.id.desc())
        .limit(1)
    )


def latest_job_for_edition(db: Session, edition_id: int) -> Job | None:
    return db.scalar(
        select(Job)
        .where(
            Job.target_type == JOB_TARGET_EDITION,
            Job.target_id == edition_id,
            Job.type == JOB_TYPE_LOOKUP,
        )
        .order_by(Job.id.desc())
        .limit(1)
    )


def latest_lookup_result(db: Session, edition_id: int):
    from ..models import LookupResult

    return db.scalar(
        select(LookupResult)
        .where(LookupResult.edition_id == edition_id)
        .order_by(LookupResult.id.desc())
        .limit(1)
    )


def enqueue_lookup_job(
    db: Session,
    edition: Edition,
    *,
    created_by: int | None = None,
    title_hint: str | None = None,
    mode: str | None = None,
) -> tuple[Job | None, bool, bool]:
    """入队资料查询任务。

    返回 (job, created, budget_paused)。若已有 queued/running 任务则复用，created=False。
    预算已用尽时返回 (None, False, True)。
    """
    existing = active_job_for_edition(db, edition.id)
    if existing is not None:
        return existing, False, False

    # 977 期刊/杂志条码不做 AI 资料查询（由扫码/导入/手动刷新等入口直接入库待补充）
    if edition.isbn13 and edition.isbn13.startswith("977"):
        return None, False, False

    if not is_lookup_budget_available(db):
        return None, False, True

    ai = get_ai_settings(db)
    chosen_mode = mode if mode in {"search_api", "web_tools"} else ai["lookup_mode"]
    payload = {
        "isbn13": edition.isbn13,
        "raw_barcode": edition.raw_isbn or edition.isbn13,
        "title_hint": title_hint,
        "mode": chosen_mode,
    }
    job = Job(
        type=JOB_TYPE_LOOKUP,
        status=JOB_QUEUED,
        target_type=JOB_TARGET_EDITION,
        target_id=edition.id,
        payload_json=payload,
        attempts=0,
        max_attempts=get_settings().max_auto_attempts,
        run_after=utcnow(),
        created_by=created_by,
    )
    db.add(job)
    db.flush()
    return job, True, False


def usage_recent(db: Session, limit: int = 20) -> list[dict]:
    rows = db.scalars(select(AiUsage).order_by(AiUsage.id.desc()).limit(limit)).all()
    return [
        {
            "id": r.id,
            "purpose": r.purpose,
            "model": r.model,
            "input_tokens": r.input_tokens,
            "output_tokens": r.output_tokens,
            "cached_tokens": r.cached_tokens,
            "search_requests": r.search_requests,
            "cost_estimate": round(float(r.cost_estimate or 0), 6),
            "job_id": r.job_id,
            "created_at": r.created_at,
        }
        for r in rows
    ]


def ai_settings_payload(db: Session) -> dict:
    s = get_settings()
    ai = get_ai_settings(db)
    summary = get_budget_summary(db)
    key, key_source = resolve_api_key(db)
    total_spent = db.scalar(select(func.coalesce(func.sum(AiUsage.cost_estimate), 0.0))) or 0.0
    total_calls = db.scalar(select(func.count(AiUsage.id))) or 0
    return {
        "provider": "deepseek",
        "base_url": s.deepseek_base_url,
        "model": s.deepseek_model,
        "lookup_mode": ai["lookup_mode"],
        "lookup_modes": DEFAULT_LOOKUP_MODES,
        "api_key_configured": bool(key),
        "api_key_masked": mask_api_key(key),
        "api_key_source": key_source,
        "api_key_source_label": api_key_source_label(key_source),
        "api_key_env_name": API_KEY_ENV_NAME,
        "api_key_shared_env_ignored": True,
        "monthly_budget_cny": summary["monthly_budget_cny"],
        "first_build_budget_cny": summary["first_build_budget_cny"],
        "monthly_spent_cny": summary["monthly_spent_cny"],
        "first_build_spent_cny": summary["first_build_spent_cny"],
        "monthly_calls": summary["monthly_calls"],
        "first_build_calls": summary["first_build_calls"],
        # V1.1 月度调研自动生成设置
        "research_enabled": ai["research_enabled"],
        "research_day": ai["research_day"],
        "research_hour": ai["research_hour"],
        "research_focuses": ai["research_focuses"],
        "research_max_attempts": ai["research_max_attempts"],
        "research_retry_delay_minutes": ai["research_retry_delay_minutes"],
        **notify_email_summary(),
        "total_spent_cny": round(float(total_spent), 6),
        "total_calls": int(total_calls),
        "budget_paused": summary["budget_paused"],
        "peak_pricing": _is_peak_now(),
        "pricing": PRICING_2026_12,
        "recent_usage": usage_recent(db),
        "note": (
            "图书资料查询使用首次建库一次性预算；月度预算用于后续月度调研等任务。所有金额为估算，以服务商账单为准。"
            "本工具只使用自己的 DeepSeek API Key（界面配置或专用环境变量 YIJIASHU_DEEPSEEK_API_KEY），"
            "不再读取与 DSH 共用的 DEEPSEEK_API_KEY；历史用量包含切换前使用旧 Key 的估算金额。"
        ),
    }


def _is_peak_now() -> bool:
    try:
        from .pricing import is_peak_time

        return bool(is_peak_time(utcnow()))
    except Exception:
        now_bj = utcnow().astimezone(ZoneInfo(DEFAULT_TIMEZONE))
        return now_bj.weekday() < 5 and (9 <= now_bj.hour < 12 or 14 <= now_bj.hour < 18)
