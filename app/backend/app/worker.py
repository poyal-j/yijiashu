"""独立 lookup worker：轮询 SQLite 中 queued 的图书资料查询任务并执行。

用法（在 app/backend 下）：
- ``python -m app.worker``：常驻轮询；
- ``python -m app.worker --once``：处理当前所有已到期（run_after<=now）的 queued 任务后退出；
- ``python -m app.worker --job-id 12``：仅执行指定任务（忽略 run_after，便于冒烟/联调）。

约定：
- 原子领取：``UPDATE jobs SET status='running', attempts=attempts+1, started_at=COALESCE(started_at, now)
  WHERE id=? AND status='queued'``，避免多 worker 重复执行；
- 每次尝试 attempts+1，最多 3 次；可重试错误（超时/传输/429/5xx/空内容/JSON 解析或结构校验失败）
  退避 5s、20s 后重试；不可重试错误（400/401/402/403 等）立即失败；
- 领取后检查首次建库预算（budget.is_lookup_budget_available），已满则任务直接失败并提示；
- 不修改 P0Sample；不写 audit_logs（由 Lead 的 API 层负责）；不覆盖 manual_fields；
- 每日自动备份（V1.0 补齐）：轮询循环每 60 秒在后台线程调用 ``maybe_run_scheduled_backup``，
  按北京时间判断 ``BACKUP_ENABLED`` / ``BACKUP_HOUR`` / 当日是否已有成功备份；启动即检查（可补做），
  备份失败只记录日志并在下一轮重试，不阻塞查询任务；备份历史见备份目录 ``backup_manifest.json``；
- 日志只记录 job/isbn/attempt/status/cost/耗时/错误摘要，不记录 API Key、完整提示词或模型原文。
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx
from sqlalchemy import case, select, update
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings, get_settings
from .constants import (
    JOB_FAILED,
    JOB_NEEDS_REVIEW,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    JOB_TYPE_LOOKUP,
)
from .db import SessionLocal, utcnow
from .models import Job
from .services import backup as backup_service
from .services import discover as discover_service
from .services import prompts
from .services.ai_key import resolve_api_key
from .services.deepseek import DeepSeekClient, DeepSeekError, redact_secret
from .services import lookup as lookup_service
from .services.lookup import LookupSetupError, edition_has_facts, finalize_failed_job

logger = logging.getLogger("yijiashu.worker")

RETRY_BACKOFF_SECONDS: tuple[int, ...] = (5, 20)
MAX_ATTEMPTS_CAP = 3


def _effective_api_key(db: Session | None = None, settings: Settings | None = None) -> str:
    """图书工具独立 API Key（界面配置优先，其次专用环境变量）；不读取共用 DEEPSEEK_API_KEY。"""
    try:
        return resolve_api_key(db, settings=settings)[0]
    except Exception:
        return ""


def _apply_effective_api_key(db: Session, deepseek: Any, settings: Settings | None = None) -> str:
    """把当前独立 Key 注入 DeepSeek 客户端（测试可传带 set_api_key 的假客户端）。"""
    key = _effective_api_key(db, settings=settings)
    setter = getattr(deepseek, "set_api_key", None)
    if callable(setter):
        setter(key)
    return key


def _key_configured_probe(settings: Settings | None = None) -> bool:
    """启动日志用：尝试从数据库读取界面配置的 Key，失败时回退到专用环境变量。"""
    try:
        probe = SessionLocal()
        try:
            return bool(_effective_api_key(probe, settings=settings))
        finally:
            probe.close()
    except Exception:
        return bool((settings or get_settings()).yijiashu_deepseek_api_key)


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return utcnow()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _max_attempts(job: Job, settings: Settings) -> int:
    raw = job.max_attempts or getattr(settings, "max_auto_attempts", 3) or 3
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = 3
    return max(1, min(value, MAX_ATTEMPTS_CAP))


def _backoff_for(attempts: int) -> int:
    """第 n 次尝试失败后的退避秒数：5s、20s（最多 3 次尝试，故最多 2 次退避）。"""
    idx = max(0, min(int(attempts) - 1, len(RETRY_BACKOFF_SECONDS) - 1))
    return RETRY_BACKOFF_SECONDS[idx]


# ---------------------------------------------------------------------------
# 原子领取
# ---------------------------------------------------------------------------
def claim_job(db: Session, *, job_id: int | None = None, now: datetime | None = None) -> Job | None:
    """原子领取一个 queued lookup 任务（attempts+1）；返回领取后的 Job 或 None。"""
    now = _as_utc(now)
    started_expr = case((Job.started_at.is_(None), now), else_=Job.started_at)

    if job_id is not None:
        result = db.execute(
            update(Job)
            .where(Job.id == int(job_id), Job.type == JOB_TYPE_LOOKUP, Job.status == JOB_QUEUED)
            .values(
                status=JOB_RUNNING,
                attempts=Job.attempts + 1,
                started_at=started_expr,
                updated_at=now,
            )
        )
        db.commit()
        if int(result.rowcount or 0) != 1:
            return None
        return db.get(Job, int(job_id))

    if job_id is not None:
        return None

    # 轮询：取一批已到期候选，逐个尝试原子领取（并发安全）
    candidate_ids = list(
        db.scalars(
            select(Job.id)
            .where(
                Job.type == JOB_TYPE_LOOKUP,
                Job.status == JOB_QUEUED,
                Job.run_after <= now,
            )
            .order_by(Job.run_after.asc(), Job.id.asc())
            .limit(10)
        ).all()
    )
    for cid in candidate_ids:
        result = db.execute(
            update(Job)
            .where(
                Job.id == int(cid),
                Job.type == JOB_TYPE_LOOKUP,
                Job.status == JOB_QUEUED,
                Job.run_after <= now,
            )
            .values(
                status=JOB_RUNNING,
                attempts=Job.attempts + 1,
                started_at=started_expr,
                updated_at=now,
            )
        )
        db.commit()
        if int(result.rowcount or 0) == 1:
            return db.get(Job, int(cid))
    return None


# ---------------------------------------------------------------------------
# 预算检查（首次建库一次性预算）
# ---------------------------------------------------------------------------
def _budget_available(db: Session) -> bool:
    try:
        from .services.budget import is_lookup_budget_available

        return bool(is_lookup_budget_available(db))
    except Exception as exc:  # 预算模块异常时不阻塞查询（避免误伤）
        logger.warning("首次建库预算检查失败，按可用处理 err=%s", type(exc).__name__)
        return True


# ---------------------------------------------------------------------------
# 单任务处理
# ---------------------------------------------------------------------------
def process_job(
    db: Session,
    job: Job,
    *,
    settings: Settings | None = None,
    deepseek: DeepSeekClient | None = None,
    http_client: httpx.Client | None = None,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    resolve_host: Callable[[str, int], list[str]] | None = None,
    cover_enabled: bool = True,
    budget_checker: Callable[[Session], bool] | None = None,
) -> dict:
    """执行一个已领取的（running）任务：成功/业务终态写回，可重试错误退避入队，不可重试/耗尽直接失败。

    ``now`` 为本次尝试开始时刻（仅作回退/无时钟时使用）；``clock`` 为时间源（默认 utcnow）。
    所有“完成时刻”均通过 ``clock()`` 在真正完成时取，避免把开始时刻写成 finished_at。
    """
    settings = settings or get_settings()
    # 每个任务开始时注入当前生效的独立 API Key（界面配置或专用环境变量，支持热切换，无需重启 worker）。
    if deepseek is not None:
        _apply_effective_api_key(db, deepseek, settings=settings)
    base_clock = clock or ((lambda: now) if now is not None else utcnow)

    def clock_fn() -> datetime:
        return _as_utc(base_clock())

    job_id = int(job.id)
    attempt = int(job.attempts or 0)
    max_attempts = _max_attempts(job, settings)
    mode = lookup_service.resolve_mode(job, settings)
    prompt_version = prompts.prompt_version_for_mode(mode)
    started_mono = time.monotonic()

    # 1) 首次建库预算（领取后、调用前检查；已满 → 直接失败，不重试）
    checker = budget_checker or _budget_available
    if not checker(db):
        elapsed_ms = int((time.monotonic() - started_mono) * 1000)
        result = finalize_failed_job(
            db,
            settings,
            job_id,
            now=clock_fn(),
            error_message="首次建库预算已用完，请提高预算后重试",
            error_code="budget_exhausted",
            retryable=False,
            attempts_exhausted=False,
            mode=mode,
            prompt_version=prompt_version,
            duration_ms=elapsed_ms,
        )
        result["retry_scheduled"] = False
        return result

    # 2) 执行检索/核对/物化（时间戳由 execute_lookup 在完成时通过 clock 取实际时刻）
    try:
        outcome = lookup_service.execute_lookup(
            db,
            settings,
            job,
            deepseek=deepseek,
            http_client=http_client,
            clock=clock_fn,
            resolve_host=resolve_host,
            cover_enabled=cover_enabled,
        )
        return {
            "job_id": job_id,
            "status": outcome.job_status,
            "info_status": outcome.info_status,
            "match_status": outcome.match_status,
            "lookup_result_id": outcome.lookup_result_id,
            "cost_estimate": outcome.cost_estimate,
            "duration_ms": outcome.duration_ms,
            "attempts": attempt,
            "max_attempts": max_attempts,
            "isbn13": lookup_service.clean_isbn(str(job.payload_json.get("isbn13") or "")) if isinstance(job.payload_json, dict) else "",
            "error": None,
            "retry_scheduled": False,
        }
    except DeepSeekError as exc:
        return _handle_failure(
            db,
            settings,
            job_id,
            exc,
            clock=clock_fn,
            attempt=attempt,
            max_attempts=max_attempts,
            started_mono=started_mono,
            mode=getattr(exc, "mode", None) or mode,
            prompt_version=getattr(exc, "prompt_version", None) or prompt_version,
        )
    except LookupSetupError as exc:
        return _handle_failure(
            db,
            settings,
            job_id,
            exc,
            clock=clock_fn,
            attempt=attempt,
            max_attempts=max_attempts,
            started_mono=started_mono,
            error_code=exc.code,
            error_message=exc.user_message,
            retryable=False,
            detail=str(exc),
            mode=mode,
            prompt_version=prompt_version,
        )
    except Exception as exc:  # noqa: BLE001 - 兜底：未预期异常按不可重试失败处理
        logger.exception("lookup 执行异常 job=%s err=%s", job_id, type(exc).__name__)
        return _handle_failure(
            db,
            settings,
            job_id,
            exc,
            clock=clock_fn,
            attempt=attempt,
            max_attempts=max_attempts,
            started_mono=started_mono,
            error_code="internal_error",
            error_message="资料查询处理失败，请稍后重试或联系管理员",
            retryable=False,
            detail=f"{type(exc).__name__}: {exc}",
            mode=mode,
            prompt_version=prompt_version,
        )


def _handle_failure(
    db: Session,
    settings: Settings,
    job_id: int,
    exc: BaseException | None,
    *,
    now: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    attempt: int,
    max_attempts: int,
    started_mono: float,
    error_code: str | None = None,
    error_message: str | None = None,
    retryable: bool | None = None,
    detail: str | None = None,
    mode: str | None = None,
    prompt_version: str | None = None,
) -> dict:
    """处理一次失败：可重试且未达上限 → 退避入队；否则写失败终态。

    完成/入队时刻在真正失败时通过 ``clock()`` 取（默认 utcnow），不使用尝试开始时刻。
    """
    base_clock = clock or ((lambda: now) if now is not None else utcnow)
    finished_at = _as_utc(base_clock())
    # 回滚本次尝试尚未提交的改动（已提交的 ai_usage 保留，用于累计成本）
    try:
        db.rollback()
    except Exception:
        pass
    # 脱敏用当前生效的独立 Key（数据库设置优先，其次专用环境变量）
    api_key = _effective_api_key(db, settings=settings)
    job = db.get(Job, job_id)
    if job is None:
        return {"job_id": job_id, "status": "missing", "error": "任务不存在", "retry_scheduled": False}

    attempts = int(job.attempts or attempt or 0)
    max_attempts = _max_attempts(job, settings)
    elapsed_ms = int((time.monotonic() - started_mono) * 1000)

    if isinstance(exc, DeepSeekError):
        retryable_flag = bool(exc.retryable) if retryable is None else bool(retryable)
        code = error_code or exc.code
        user_message = error_message or exc.user_message or exc.message or "资料查询失败"
        err_detail = detail or exc.detail or exc.message
        raw_ai_json = exc.raw_ai_json
        search_queries = list(exc.search_queries or [])
        sources_raw = list(exc.sources_raw or [])
        mode = mode or exc.mode
        prompt_version = prompt_version or exc.prompt_version
    else:
        retryable_flag = bool(retryable) if retryable is not None else False
        code = error_code or "lookup_failed"
        if error_message:
            user_message = error_message
        elif isinstance(exc, LookupSetupError):
            user_message = exc.user_message
        else:
            user_message = "资料查询失败，请稍后重试或联系管理员"
        err_detail = detail or (str(exc) if exc is not None else None)
        raw_ai_json = None
        search_queries = []
        sources_raw = []

    user_message = redact_secret(user_message, api_key).strip() or "资料查询失败"
    err_detail = redact_secret(err_detail, api_key) if err_detail else None

    # ---- 可重试且未达最大尝试次数：退避后重新入队 -------------------------
    if retryable_flag and attempts < max_attempts:
        backoff = _backoff_for(attempts)
        next_run = finished_at + timedelta(seconds=backoff)
        job.status = JOB_QUEUED
        job.run_after = next_run
        job.finished_at = None
        job.error = f"{user_message}（第 {attempts}/{max_attempts} 次尝试失败，{backoff} 秒后自动重试）"[:1000]
        job.updated_at = finished_at
        db.commit()
        cost = lookup_service._job_cost(db, job.id)
        logger.warning(
            "lookup retry scheduled job=%s attempt=%s/%s code=%s backoff=%ss cost=%.6f error=%s",
            job.id, attempts, max_attempts, code, backoff, cost, user_message,
        )
        return {
            "job_id": job.id,
            "status": JOB_QUEUED,
            "retry_scheduled": True,
            "attempts": attempts,
            "max_attempts": max_attempts,
            "next_run_after": next_run,
            "error": job.error,
            "error_code": code,
            "cost_estimate": cost,
            "duration_ms": elapsed_ms,
        }

    # ---- 终态失败 ----------------------------------------------------------
    attempts_exhausted = bool(retryable_flag and attempts >= max_attempts)
    result = finalize_failed_job(
        db,
        settings,
        job_id,
        now=finished_at,
        error_message=user_message,
        error_code=code,
        error_detail=err_detail,
        retryable=retryable_flag,
        attempts_exhausted=attempts_exhausted,
        raw_ai_json=raw_ai_json,
        search_queries=search_queries,
        sources_raw=sources_raw,
        mode=mode,
        prompt_version=prompt_version,
        duration_ms=elapsed_ms,
    )
    result["retry_scheduled"] = False
    result["max_attempts"] = max_attempts
    return result


# ---------------------------------------------------------------------------
# 轮询循环
# ---------------------------------------------------------------------------
def run_once(
    *,
    settings: Settings | None = None,
    job_id: int | None = None,
    session_factory: sessionmaker | Callable[[], Session] | None = None,
    deepseek: DeepSeekClient | None = None,
    http_client: httpx.Client | None = None,
    now_fn: Callable[[], datetime] | None = None,
    clock: Callable[[], datetime] | None = None,
    resolve_host: Callable[[str, int], list[str]] | None = None,
    max_jobs: int = 200,
    cover_enabled: bool = True,
) -> list[dict]:
    """处理任务：job_id 指定时仅处理该任务；否则处理所有已到期的 queued 任务。

    ``now_fn`` 为领取/到期的当前时刻；``clock`` 为完成时间源（默认与 now_fn 相同，
    生产环境即 utcnow；测试可注入固定时钟，使 finished_at 等可断言）。
    """
    settings = settings or get_settings()
    now_fn = now_fn or utcnow
    clock = clock or now_fn
    factory = session_factory or SessionLocal
    results: list[dict] = []

    if job_id is not None:
        db = factory()
        try:
            claimed = claim_job(db, job_id=int(job_id), now=now_fn())
            if claimed is None:
                existing = db.get(Job, int(job_id))
                status = existing.status if existing is not None else "missing"
                return [
                    {
                        "job_id": int(job_id),
                        "status": status,
                        "claimed": False,
                        "retry_scheduled": False,
                        "message": "任务不存在" if existing is None else f"任务当前状态为 {status}，不是 queued，未执行",
                    }
                ]
            res = process_job(
                db,
                claimed,
                settings=settings,
                deepseek=deepseek,
                http_client=http_client,
                now=now_fn(),
                clock=clock,
                resolve_host=resolve_host,
                cover_enabled=cover_enabled,
            )
            res["claimed"] = True
            return [res]
        finally:
            try:
                db.close()
            except Exception:  # pragma: no cover
                pass

    processed = 0
    limit = max(1, int(max_jobs))
    while processed < limit:
        db = factory()
        try:
            claimed = claim_job(db, now=now_fn())
            if claimed is None:
                break
            res = process_job(
                db,
                claimed,
                settings=settings,
                deepseek=deepseek,
                http_client=http_client,
                now=now_fn(),
                clock=clock,
                resolve_host=resolve_host,
                cover_enabled=cover_enabled,
            )
            res["claimed"] = True
            results.append(res)
            processed += 1
        finally:
            try:
                db.close()
            except Exception:  # pragma: no cover
                pass
    return results


# ---------------------------------------------------------------------------
# 每日自动备份检查（V1.0 补齐）
# ---------------------------------------------------------------------------
BEIJING_TZ = timezone(timedelta(hours=8))
BACKUP_CHECK_INTERVAL_SECONDS = 60.0
BACKUP_LOCK_TIMEOUT_SECONDS = 5.0
# V1.1 自动月报检查：默认检查间隔 60 秒；只有配置的日期/小时才真正触发
RESEARCH_CHECK_INTERVAL_SECONDS = 60.0


def maybe_run_scheduled_backup(
    *,
    now: datetime | None = None,
    settings: Settings | None = None,
    create_backup_fn: Callable[..., dict] | None = None,
) -> dict:
    """检查并执行当日自动备份（幂等；worker 每分钟调用一次，也可直接用于测试/冒烟）。

    判定（均按北京时间）：
    - ``BACKUP_ENABLED=false`` → 不执行；
    - 当前小时 < ``BACKUP_HOUR`` → 未到时间；
    - 当日（北京时间）已有成功落盘备份（auto/manual 均计，读取备份目录 manifest 并核对 zip 存在）→ 已备份；
    - 否则执行 ``create_backup(kind="auto", actor_name="系统")``；失败只记录日志/返回值，不抛异常。

    返回 ``{ran, reason, backup, error, now, local_date, local_time}``；``reason`` 为
    ``disabled`` / ``not_due`` / ``already_done`` / ``scheduled`` / ``error``。
    """
    settings = settings or get_settings()
    now_utc = _as_utc(now)
    now_bj = now_utc.astimezone(BEIJING_TZ)
    local_date = now_bj.date()
    result: dict[str, Any] = {
        "ran": False,
        "reason": "",
        "backup": None,
        "error": None,
        "now": now_utc.isoformat(timespec="seconds"),
        "local_date": local_date.isoformat(),
        "local_time": now_bj.isoformat(timespec="seconds"),
    }
    if not bool(getattr(settings, "backup_enabled", False)):
        result["reason"] = "disabled"
        logger.debug("自动备份检查：BACKUP_ENABLED=false，跳过")
        return result

    hour = backup_service.scheduled_hour(settings)
    if now_bj.hour < hour:
        result["reason"] = "not_due"
        logger.debug("自动备份检查：当前北京时间 %s 未到 %02d:00", now_bj.strftime("%H:%M"), hour)
        return result

    try:
        already_done = backup_service.has_backup_for_local_date(local_date, settings)
    except Exception as exc:  # noqa: BLE001 - 历史读取异常时按未备份处理，避免漏备份
        logger.warning("自动备份检查：读取备份历史失败，按当日未备份处理 err=%s", type(exc).__name__)
        already_done = False
    if already_done:
        result["reason"] = "already_done"
        logger.debug("自动备份检查：%s 已有备份，跳过", local_date.isoformat())
        return result

    runner = create_backup_fn or backup_service.create_backup
    try:
        summary = runner(
            kind="auto",
            reason="scheduled",
            actor_id=None,
            actor_name="系统",
            settings=settings,
            now=now_utc,
            lock_timeout=BACKUP_LOCK_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - 自动备份失败不影响查询任务，下一分钟重试
        logger.warning(
            "自动备份失败（%s 北京时间 %s），将在下一轮重试 err=%s: %s",
            local_date.isoformat(),
            now_bj.strftime("%H:%M"),
            type(exc).__name__,
            exc,
        )
        result["reason"] = "error"
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    result["ran"] = True
    result["reason"] = "scheduled"
    result["backup"] = summary
    logger.info(
        "自动备份完成 filename=%s size_bytes=%s tables=%s covers=%s ebooks=%s",
        (summary or {}).get("filename"),
        (summary or {}).get("size_bytes"),
        len(((summary or {}).get("contents") or {}).get("counts") or {}),
        ((summary or {}).get("contents") or {}).get("covers", {}).get("count"),
        ((summary or {}).get("contents") or {}).get("ebooks", {}).get("count"),
    )
    return result


def run_forever(
    *,
    settings: Settings | None = None,
    session_factory: sessionmaker | Callable[[], Session] | None = None,
    poll_interval: float | None = None,
    stop_event: Any | None = None,
    backup_check_interval: float | None = None,
) -> None:
    """常驻轮询；收到 SIGINT/SIGTERM 后优雅退出。

    每 ``BACKUP_CHECK_INTERVAL_SECONDS``（默认 60 秒）在后台线程检查一次每日自动备份：
    启动后立即检查（若已过 ``BACKUP_HOUR`` 且当日未备份则补做）；备份异常只记录日志，
    不阻塞/不影响查询任务。
    """
    settings = settings or get_settings()
    interval = float(poll_interval if poll_interval is not None else getattr(settings, "worker_poll_interval", 1.0) or 1.0)
    interval = max(0.2, interval)
    backup_interval = (
        BACKUP_CHECK_INTERVAL_SECONDS
        if backup_check_interval is None
        else max(0.0, float(backup_check_interval))
    )
    stop = {"flag": False}
    backup_state: dict[str, Any] = {"thread": None, "last_check": None}
    research_state: dict[str, Any] = {"thread": None, "last_check": None}

    def _start_research_check_if_due() -> None:
        """在后台线程检查自动月报（V1.1），避免长时间 AI 调用阻塞查询任务轮询。"""
        thread = research_state.get("thread")
        if thread is not None and thread.is_alive():
            return
        mono = time.monotonic()
        last = research_state.get("last_check")
        if last is not None and (mono - last) < RESEARCH_CHECK_INTERVAL_SECONDS:
            return
        research_state["last_check"] = mono

        def _runner() -> None:
            try:
                result = discover_service.maybe_run_scheduled_research(settings=settings)
                if result.get("ran"):
                    logger.info(
                        "自动月报尝试完成 period=%s report_id=%s attempt=%s/%s status=%s next_retry=%s notify_error=%s error=%s",
                        result.get("period"),
                        result.get("report_id"),
                        result.get("attempt_count"),
                        result.get("max_attempts"),
                        result.get("report_status"),
                        result.get("next_retry_at"),
                        result.get("notify_error"),
                        result.get("error"),
                    )
                elif result.get("reason") in {"error", "skipped"}:
                    logger.warning("自动月报调度异常：%s", result)
            except Exception:  # noqa: BLE001 - 自动月报异常绝不影响查询任务
                logger.exception("自动月报检查异常（不影响查询任务）")

        thread = threading.Thread(target=_runner, name="yijiashu-auto-research", daemon=True)
        research_state["thread"] = thread
        thread.start()

    def _start_backup_check_if_due() -> None:
        """在后台线程检查自动备份，避免大文件备份阻塞查询任务轮询。"""
        thread = backup_state.get("thread")
        if thread is not None and thread.is_alive():
            return
        mono = time.monotonic()
        last = backup_state.get("last_check")
        if last is not None and backup_interval > 0 and (mono - last) < backup_interval:
            return
        backup_state["last_check"] = mono

        def _runner() -> None:
            try:
                maybe_run_scheduled_backup(settings=settings)
            except Exception:  # noqa: BLE001 - 自动备份异常绝不影响查询任务
                logger.exception("自动备份检查异常（不影响查询任务）")

        thread = threading.Thread(target=_runner, name="yijiashu-auto-backup", daemon=True)
        backup_state["thread"] = thread
        thread.start()

    def _request_stop(signum, frame) -> None:  # noqa: ANN001
        stop["flag"] = True

    try:
        signal.signal(signal.SIGINT, _request_stop)
        signal.signal(signal.SIGTERM, _request_stop)
    except Exception:  # pragma: no cover - 非主线程/平台差异
        pass

    http_client = httpx.Client(
        timeout=httpx.Timeout(float(settings.lookup_timeout_seconds or 120.0), connect=10.0),
        follow_redirects=False,
    )
    deepseek = DeepSeekClient(settings, http_client=http_client)
    logger.info(
        "worker started db=%s mode=%s model=%s api_key_configured=%s poll=%.1fs retry_backoff=%s max_attempts=%s "
        "backup_enabled=%s backup_hour=%s backup_check_interval=%.0fs backup_dir=%s",
        getattr(settings, "db_path", "?"),
        getattr(settings, "lookup_mode", "search_api"),
        getattr(settings, "deepseek_model", "deepseek-flash"),
        _key_configured_probe(settings),
        interval,
        RETRY_BACKOFF_SECONDS,
        min(int(getattr(settings, "max_auto_attempts", 3) or 3), MAX_ATTEMPTS_CAP),
        bool(settings.backup_enabled),
        backup_service.scheduled_hour(settings),
        backup_interval,
        getattr(settings, "backup_path", "?"),
    )
    try:
        while not stop["flag"]:
            _start_backup_check_if_due()
            _start_research_check_if_due()
            try:
                results = run_once(
                    settings=settings,
                    session_factory=session_factory,
                    deepseek=deepseek,
                    http_client=http_client,
                    max_jobs=20,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("worker 轮询异常：%s", type(exc).__name__)
                time.sleep(interval)
                continue
            if results:
                for res in results:
                    _print_result(res)
            else:
                time.sleep(interval)
            if stop_event is not None and getattr(stop_event, "is_set", lambda: False)():
                break
    finally:
        backup_thread = backup_state.get("thread")
        if backup_thread is not None and backup_thread.is_alive():
            backup_thread.join(timeout=30.0)
            if backup_thread.is_alive():
                logger.warning(
                    "worker 退出时自动备份仍在执行，已停止等待（zip 为原子写入，未完成备份不会出现在 manifest；下次启动会重试）"
                )
        try:
            deepseek.close()
        except Exception:  # pragma: no cover
            pass
        try:
            http_client.close()
        except Exception:  # pragma: no cover
            pass
        logger.info("worker stopped")


def _print_result(res: dict) -> None:
    """把任务结果打印到 stdout（便于 --once/--job-id 冒烟查看；不含 Key/提示词）。"""
    job_id = res.get("job_id")
    status = res.get("status")
    if res.get("retry_scheduled"):
        print(
            f"job={job_id} status={status} retry_scheduled=True attempts={res.get('attempts')}/{res.get('max_attempts')} "
            f"next_run_after={res.get('next_run_after')} error={res.get('error')}"
        )
        return
    if not res.get("claimed", True):
        print(f"job={job_id} status={status} claimed=False message={res.get('message')}")
        return
    parts = [
        f"job={job_id}",
        f"status={status}",
        f"info_status={res.get('info_status')}",
        f"match_status={res.get('match_status')}",
        f"attempts={res.get('attempts')}",
        f"cost_estimate={res.get('cost_estimate')}",
        f"duration_ms={res.get('duration_ms')}",
        f"lookup_result_id={res.get('lookup_result_id')}",
    ]
    if res.get("error"):
        parts.append(f"error={res.get('error')}")
    print(" ".join(str(p) for p in parts))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.worker",
        description="一架书 · DeepSeek 图书资料查询 worker（轮询 queued 的 lookup 任务）",
    )
    parser.add_argument("--once", action="store_true", help="处理当前所有已到期 queued 任务后退出")
    parser.add_argument("--job-id", type=int, default=None, metavar="N", help="仅执行指定 job（忽略 run_after；便于冒烟/联调）")
    parser.add_argument("--poll-interval", type=float, default=None, help="轮询间隔秒数（默认取 settings.worker_poll_interval）")
    parser.add_argument(
        "--backup-check-interval",
        type=float,
        default=None,
        help="自动备份检查间隔秒数（默认 60；仅调试/冒烟时可调小）",
    )
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="日志级别")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    settings = get_settings()
    logger.info(
        "worker cli db=%s mode=%s model=%s api_key_configured=%s once=%s job_id=%s",
        settings.db_path,
        settings.lookup_mode,
        settings.deepseek_model,
        _key_configured_probe(settings),
        bool(args.once),
        args.job_id,
    )

    if args.job_id is None and not args.once:
        run_forever(
            settings=settings,
            poll_interval=args.poll_interval,
            backup_check_interval=args.backup_check_interval,
        )
        return 0

    http_client = httpx.Client(
        timeout=httpx.Timeout(float(settings.lookup_timeout_seconds or 120.0), connect=10.0),
        follow_redirects=False,
    )
    deepseek = DeepSeekClient(settings, http_client=http_client)
    try:
        results = run_once(
            settings=settings,
            job_id=args.job_id,
            deepseek=deepseek,
            http_client=http_client,
            max_jobs=1000,
        )
        for res in results:
            _print_result(res)
        if not results:
            print("没有待处理的 lookup 任务")
        return 0
    finally:
        try:
            deepseek.close()
        except Exception:  # pragma: no cover
            pass
        try:
            http_client.close()
        except Exception:  # pragma: no cover
            pass


if __name__ == "__main__":
    sys.exit(main())
