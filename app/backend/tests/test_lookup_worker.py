"""worker 重试/退避/错误分类/预算/缓存复用测试（MockTransport；真实 worker + 临时 SQLite）。"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import test_lookup_fixtures as fx  # noqa: E402
from app import worker  # noqa: E402
from app.constants import JOB_QUEUED  # noqa: E402
from app.models import Job  # noqa: E402


def at(seconds: int):
    return fx.NOW + timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# 超时重试 → 退避 5s/20s → 3 次后失败
# ---------------------------------------------------------------------------
def test_timeout_retries_with_backoff_then_fails(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(search_sequence=[httpx.ReadTimeout("mock timeout")], chat_sequence=[])
    edition_id = case.edition.id

    # 第 1 次尝试：超时 → 5 秒后退避重试
    r1 = fx.run_worker(case, server, now=fx.NOW, job_id=None)
    assert len(r1) == 1 and r1[0]["retry_scheduled"] is True
    assert r1[0]["status"] == JOB_QUEUED and r1[0]["attempts"] == 1
    job = fx.db_job(case)
    assert job.status == "queued" and job.attempts == 1
    assert job.run_after == at(5)
    assert job.finished_at is None and job.started_at == fx.NOW
    assert "超时" in (job.error or "") and "5 秒后自动重试" in (job.error or "")
    assert len(server.search_requests) == 1
    assert fx.usage_rows(case) == []
    assert fx.lookup_results(case) == []  # 重试中不写终态结果
    # 退避未到：轮询不应领取
    r_early = fx.run_worker(case, server, now=at(1), job_id=None)
    assert r_early == []
    assert fx.db_job(case).attempts == 1 and len(server.search_requests) == 1

    # 第 2 次尝试（NOW+5s）：再次超时 → 20 秒后退避
    r2 = fx.run_worker(case, server, now=at(5), job_id=None)
    assert len(r2) == 1 and r2[0]["retry_scheduled"] is True and r2[0]["attempts"] == 2
    job = fx.db_job(case)
    assert job.status == "queued" and job.attempts == 2
    assert job.run_after == at(25)
    assert job.started_at == fx.NOW  # 首次开始时间保留（P0 duration = finished - started）
    assert "20 秒后自动重试" in (job.error or "")
    assert len(server.search_requests) == 2
    assert fx.run_worker(case, server, now=at(10), job_id=None) == []

    # 第 3 次尝试（NOW+25s）：达到上限 → 失败
    r3 = fx.run_worker(case, server, now=at(25), job_id=None)
    assert len(r3) == 1 and r3[0]["retry_scheduled"] is False
    assert r3[0]["status"] == "failed" and r3[0]["attempts"] == 3
    job = fx.db_job(case)
    assert job.status == "failed" and job.attempts == 3
    assert job.finished_at == at(25)
    assert job.started_at == fx.NOW
    assert "超时" in (job.error or "") and "已自动重试 3 次" in (job.error or "")
    assert job.result_json["info_status"] == "pending_info"
    assert job.result_json["error_code"] == "timeout"
    assert job.result_json["retryable"] is True
    assert job.result_json["attempts_exhausted"] is True
    assert job.result_json["cost_estimate"] == 0.0
    assert len(server.search_requests) == 3
    assert len(server.chat_requests) == 0
    assert fx.usage_rows(case) == []
    assert fx.db_edition(case).info_status == "pending_info"
    assert fx.db_edition(case).last_fetched_at is None

    lrs = fx.lookup_results(case)
    assert len(lrs) == 1
    lr = lrs[0]
    assert lr.status == "failed" and lr.cost_estimate == 0.0
    assert lr.error == job.error
    assert lr.raw_ai_json is None
    assert lr.validation_json["error"]["code"] == "timeout"
    assert lr.validation_json["error"]["retryable"] is True
    assert lr.validation_json["error"]["attempts"] == 3
    assert lr.validation_json["error"]["attempts_exhausted"] is True

    # 已失败任务不会被再次领取/执行
    again = fx.run_worker(case, server, now=at(60), job_id=case.job.id)
    assert again and again[0]["claimed"] is False and again[0]["status"] == "failed"
    assert len(server.search_requests) == 3


# ---------------------------------------------------------------------------
# 429 可重试 + 成功后时间戳语义（started_at 首次、finished_at 实际完成）
# ---------------------------------------------------------------------------
def test_429_then_success_and_timestamp_semantics(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(
        search_sequence=[429, fx.search_body(fx.fixture_search_results())],
        chat_sequence=[fx.chat_json_body(fx.make_model_output())],
    )
    r1 = fx.run_worker(case, server, now=fx.NOW, job_id=None)
    assert r1[0]["retry_scheduled"] is True and r1[0]["attempts"] == 1
    job = fx.db_job(case)
    assert job.status == "queued" and job.run_after == at(5)
    assert "429" in (job.error or "")
    assert len(server.search_requests) == 1 and len(server.chat_requests) == 0
    assert fx.usage_rows(case) == []  # 429 不计费
    assert fx.lookup_results(case) == []

    r2 = fx.run_worker(case, server, now=at(5), job_id=None)
    assert len(r2) == 1
    assert r2[0]["status"] == "succeeded" and r2[0]["info_status"] == "complete"
    assert r2[0]["attempts"] == 2

    job = fx.db_job(case)
    assert job.status == "succeeded" and job.attempts == 2
    assert job.started_at == fx.NOW  # 首次开始
    assert job.finished_at == at(5)  # 实际完成（第二次尝试结束时）
    # 入队到完成的总耗时：NOW → NOW+5s = 5000ms
    assert job.result_json["duration_ms"] == 5000
    assert job.result_json["info_status"] == "complete"
    assert job.error is None
    # 第 2 次尝试：两段检索（主 + 版次）各 0.005 + 模型 0.01 = 0.02
    assert len(server.search_requests) == 3 and len(server.chat_requests) == 1

    rows = fx.usage_rows(case)
    assert [r.purpose for r in rows] == ["lookup_search", "lookup_search", "lookup_extract"]
    assert sum(r.cost_estimate for r in rows) == 0.02
    assert all(r.created_at == at(5) for r in rows)

    lr = fx.latest_result(case)
    assert lr.status == "succeeded" and lr.cost_estimate == 0.02
    assert lr.created_at == at(5)  # 完成时刻，而非任务开始时刻
    assert lr.duration_ms is not None and 1 <= lr.duration_ms < 5000  # processing 时间（非排队）
    ed = fx.db_edition(case)
    assert ed.info_status == "complete"
    assert ed.last_fetched_at == at(5)  # 完成时刻
    assert ed.updated_at == at(5)
    assert ed.version == 2


# ---------------------------------------------------------------------------
# 401 / 402 不可重试，立即失败
# ---------------------------------------------------------------------------
def test_401_non_retryable_fails_immediately_without_key_leak(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(
        search_sequence=[fx.search_body(fx.fixture_search_results())],
        chat_sequence=[401],
    )
    r = fx.run_worker(case, server, now=fx.NOW)[0]
    assert r["status"] == "failed" and r["retry_scheduled"] is False
    job = fx.db_job(case)
    assert job.status == "failed" and job.attempts == 1
    assert job.finished_at == fx.NOW
    assert job.run_after == fx.NOW  # 未重新入队
    assert "鉴权" in (job.error or "") and "DEEPSEEK_API_KEY" in (job.error or "")
    assert "test-key" not in (job.error or "")  # 不泄露 Key
    assert job.result_json["error_code"] == "auth_failed"
    assert job.result_json["retryable"] is False
    assert job.result_json["info_status"] == "pending_info"

    assert len(server.search_requests) == 2 and len(server.chat_requests) == 1
    rows = fx.usage_rows(case)
    assert len(rows) == 2
    assert all(r.purpose == "lookup_search" and r.cost_estimate == 0.005 for r in rows)
    assert job.result_json["cost_estimate"] == 0.01

    ed = fx.db_edition(case)
    assert ed.info_status == "pending_info"  # 空书目失败 → 待补充（不是 querying）
    assert ed.last_fetched_at is None
    assert ed.title is None

    lrs = fx.lookup_results(case)
    assert len(lrs) == 1 and lrs[0].status == "failed"
    assert lrs[0].cost_estimate == 0.01
    assert "鉴权" in (lrs[0].error or "")
    assert lrs[0].validation_json["error"]["code"] == "auth_failed"
    assert lrs[0].validation_json["error"]["retryable"] is False

    # 不会自动重试：再次执行也不会重新调用
    again = fx.run_worker(case, server, now=at(30), job_id=case.job.id)
    assert again[0]["claimed"] is False
    assert len(server.search_requests) == 2 and len(server.chat_requests) == 1


def test_402_non_retryable_on_search(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(search_sequence=[402], chat_sequence=[])
    r = fx.run_worker(case, server, now=fx.NOW)[0]
    assert r["status"] == "failed" and r["retry_scheduled"] is False
    job = fx.db_job(case)
    assert job.status == "failed" and job.attempts == 1
    assert "余额不足" in (job.error or "")
    assert job.result_json["error_code"] == "insufficient_balance"
    assert job.result_json["retryable"] is False
    assert len(server.search_requests) == 1 and len(server.chat_requests) == 0
    assert fx.usage_rows(case) == []  # 失败请求不计费
    assert job.result_json["cost_estimate"] == 0.0
    lr = fx.latest_result(case)
    assert lr.status == "failed" and lr.cost_estimate == 0.0
    assert lr.validation_json["error"]["code"] == "insufficient_balance"
    assert fx.db_edition(case).info_status == "pending_info"


# ---------------------------------------------------------------------------
# JSON 解析失败重试：复用已取来源（不再重复 Search 费用）
# ---------------------------------------------------------------------------
def test_json_parse_retry_then_success_reuses_search_cache(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(
        search_sequence=[fx.search_body(fx.fixture_search_results())],
        chat_sequence=[fx.chat_body("模型今天不想输出 JSON"), fx.chat_json_body(fx.make_model_output())],
    )
    r1 = fx.run_worker(case, server, now=fx.NOW)[0]
    assert r1["retry_scheduled"] is True and r1["attempts"] == 1
    job = fx.db_job(case)
    assert job.status == "queued" and job.run_after == at(5)
    assert "JSON" in (job.error or "") and "5 秒后自动重试" in (job.error or "")
    # 已发生的真实调用都已计费：两段 Search（0.01）+ 失败那次模型（0.01）
    assert len(server.search_requests) == 2 and len(server.chat_requests) == 1
    rows = fx.usage_rows(case)
    assert [r.purpose for r in rows] == ["lookup_search", "lookup_search", "lookup_extract"]
    assert sum(r.cost_estimate for r in rows) == 0.02
    assert fx.lookup_results(case) == []
    # 已取来源缓存进 job.payload_json，供重试复用
    assert "_search_cache" in (job.payload_json or {})
    assert len(job.payload_json["_search_cache"]["sources"]) == 6
    assert job.payload_json["_search_cache"]["isbn13"] == fx.ISBN
    assert job.payload_json["_search_cache"]["search_queries"] == ['"9787117363310"', '"9787117363310" 版次']

    # 第二次尝试：复用缓存来源（不再调用 Search API），仅重试模型抽取
    r2 = fx.run_worker(case, server, now=at(5), job_id=case.job.id)[0]
    assert r2["status"] == "succeeded" and r2["info_status"] == "complete"
    assert r2["attempts"] == 2
    assert len(server.search_requests) == 2  # 两段检索只发生一次（各一次），重试不重复
    assert len(server.chat_requests) == 2
    job = fx.db_job(case)
    assert job.status == "succeeded" and job.finished_at == at(5)
    assert job.run_after == at(5)  # 成功不改 run_after
    # 成本累计：2 次 Search + 2 次模型 = 0.01 + 0.02 = 0.03
    rows = fx.usage_rows(case)
    assert [r.purpose for r in rows] == [
        "lookup_search", "lookup_search", "lookup_extract", "lookup_extract",
    ]
    assert sum(r.cost_estimate for r in rows) == 0.03
    assert job.result_json["cost_estimate"] == 0.03
    lrs = fx.lookup_results(case)
    assert len(lrs) == 1  # 每个 job 终态只写 1 条 LookupResult
    lr = lrs[0]
    assert lr.status == "succeeded" and lr.cost_estimate == 0.03
    assert lr.raw_ai_json["output"]["match_status"] == "matched"
    assert fx.db_edition(case).info_status == "complete"


def test_json_parse_failure_exhausts_three_attempts(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(
        search_sequence=[fx.search_body(fx.fixture_search_results())],
        chat_sequence=[fx.chat_body("not json")],
    )
    r1 = fx.run_worker(case, server, now=fx.NOW)[0]
    assert r1["retry_scheduled"] is True and r1["attempts"] == 1
    r2 = fx.run_worker(case, server, now=at(5))[0]
    assert r2["retry_scheduled"] is True and r2["attempts"] == 2
    assert fx.db_job(case).run_after == at(25)
    r3 = fx.run_worker(case, server, now=at(25))[0]
    assert r3["retry_scheduled"] is False and r3["status"] == "failed" and r3["attempts"] == 3

    job = fx.db_job(case)
    assert job.status == "failed" and job.attempts == 3
    assert job.finished_at == at(25)
    assert "JSON" in (job.error or "") and "已自动重试 3 次" in (job.error or "")
    assert job.result_json["error_code"] == "invalid_json"
    assert job.result_json["retryable"] is True and job.result_json["attempts_exhausted"] is True
    # 两段检索各成功一次（缓存复用），模型调用 3 次
    assert len(server.search_requests) == 2
    assert len(server.chat_requests) == 3
    rows = fx.usage_rows(case)
    assert [r.purpose for r in rows] == [
        "lookup_search", "lookup_search", "lookup_extract", "lookup_extract", "lookup_extract",
    ]
    assert sum(r.cost_estimate for r in rows) == 0.04
    assert job.result_json["cost_estimate"] == 0.04

    lrs = fx.lookup_results(case)
    assert len(lrs) == 1
    lr = lrs[0]
    assert lr.status == "failed" and lr.cost_estimate == 0.04
    assert lr.raw_ai_json["content_excerpt"] == "not json"
    assert lr.validation_json["error"]["code"] == "invalid_json"
    assert lr.validation_json["error"]["retryable"] is True
    assert lr.validation_json["error"]["attempts_exhausted"] is True
    ed = fx.db_edition(case)
    assert ed.info_status == "pending_info"
    assert ed.last_fetched_at is None and ed.title is None


def test_schema_error_is_retryable_and_recovers(tmp_path):
    case = fx.make_case(tmp_path)
    bad = fx.chat_json_body({"match_status": "maybe", "isbn13": fx.ISBN, "book": {}})
    server = fx.FakeServer(
        search_sequence=[fx.search_body(fx.fixture_search_results())],
        chat_sequence=[bad, fx.chat_json_body(fx.make_model_output())],
    )
    r1 = fx.run_worker(case, server, now=fx.NOW)[0]
    assert r1["retry_scheduled"] is True
    job = fx.db_job(case)
    assert "结构" in (job.error or "") or "JSON" in (job.error or "")
    r2 = fx.run_worker(case, server, now=at(5))[0]
    assert r2["status"] == "succeeded" and r2["info_status"] == "complete"
    assert len(server.search_requests) == 2  # 两段检索各一次；重试复用缓存
    assert len(server.chat_requests) == 2
    rows = fx.usage_rows(case)
    assert sum(r.cost_estimate for r in rows) == 0.03
    lr = fx.latest_result(case)
    assert lr.status == "succeeded" and lr.cost_estimate == 0.03
    assert fx.db_edition(case).info_status == "complete"


# ---------------------------------------------------------------------------
# 首次建库预算耗尽：直接失败、不调用任何 API
# ---------------------------------------------------------------------------
def test_budget_exhausted_fails_without_any_api_call(tmp_path):
    case = fx.make_case(tmp_path, first_build_budget=0.0)
    server = fx.FakeServer(search_sequence=[], chat_sequence=[])
    r = fx.run_worker(case, server, now=fx.NOW)[0]
    assert r["status"] == "failed" and r["retry_scheduled"] is False
    job = fx.db_job(case)
    assert job.status == "failed" and job.attempts == 1
    assert job.error == "首次建库预算已用完，请提高预算后重试"
    assert job.finished_at == fx.NOW
    assert job.run_after == fx.NOW
    assert job.result_json["error_code"] == "budget_exhausted"
    assert job.result_json["retryable"] is False
    assert job.result_json["cost_estimate"] == 0.0
    assert server.search_requests == [] and server.chat_requests == []
    assert fx.usage_rows(case) == []

    ed = fx.db_edition(case)
    assert ed.info_status == "pending_info"
    assert ed.last_fetched_at is None and ed.title is None
    lr = fx.latest_result(case)
    assert lr.status == "failed" and lr.cost_estimate == 0.0
    assert lr.error == "首次建库预算已用完，请提高预算后重试"
    assert lr.validation_json["error"]["code"] == "budget_exhausted"


def test_budget_exhausted_when_spent_reaches_limit(tmp_path):
    case = fx.make_case(tmp_path, first_build_budget=0.004)
    # 模拟此前已花费 0.005（>= 0.004 预算）
    from app.models import AiUsage

    case.db.add(
        AiUsage(
            job_id=None,
            edition_id=None,
            provider="deepseek",
            model=None,
            purpose="lookup_search",
            budget_bucket="first_build",
            search_requests=1,
            cost_estimate=0.005,
            currency="CNY",
            price_snapshot_json={},
        )
    )
    case.db.commit()
    server = fx.FakeServer(search_sequence=[], chat_sequence=[])
    r = fx.run_worker(case, server, now=fx.NOW)[0]
    assert r["status"] == "failed"
    assert fx.db_job(case).error == "首次建库预算已用完，请提高预算后重试"
    assert server.search_requests == [] and server.chat_requests == []


# ---------------------------------------------------------------------------
# 刷新失败保留旧事实；轮询多任务；--job-id 语义
# ---------------------------------------------------------------------------
def test_failed_refresh_keeps_old_facts_and_status(tmp_path):
    case = fx.make_case(
        tmp_path,
        edition_fields={"title": "旧书名", "publisher": "旧出版社", "publish_date": "2020-01", "edition_statement": "第1版"},
        info_status="complete",
    )
    ed = case.db.get(type(case.edition), case.edition.id)
    ed.auto_filled = True
    ed.sources_json = [
        {"field": "title", "url": "https://old.example.com/book", "source_type": "other_public", "retrieved_at": "2026-01-01T00:00:00Z", "quote": "旧书名"}
    ]
    case.db.commit()
    server = fx.FakeServer(search_sequence=[fx.search_body(fx.fixture_search_results())], chat_sequence=[401])
    r = fx.run_worker(case, server, now=fx.NOW)[0]
    assert r["status"] == "failed"
    ed = fx.db_edition(case)
    # 有旧事实：保留旧状态/旧字段/旧来源，不清空、不改 pending/complete
    assert ed.info_status == "complete"
    assert ed.title == "旧书名" and ed.publisher == "旧出版社"
    assert ed.publish_date == "2020-01" and ed.edition_statement == "第1版"
    assert ed.auto_filled is True
    assert ed.sources_json and ed.sources_json[0]["url"] == "https://old.example.com/book"
    assert ed.last_fetched_at is None
    job = fx.db_job(case)
    assert job.status == "failed"
    assert job.result_json["info_status"] == "complete"
    lr = fx.latest_result(case)
    assert lr.status == "failed"
    assert lr.normalized_json["info_status"] == "complete"
    # 两段检索成功各计费 0.005（共 0.01）；401 模型调用不计费
    rows = fx.usage_rows(case)
    assert [r.purpose for r in rows] == ["lookup_search", "lookup_search"]
    assert sum(r.cost_estimate for r in rows) == 0.01
    assert lr.cost_estimate == 0.01


def test_poll_mode_processes_multiple_ready_jobs(tmp_path):
    case = fx.make_case(tmp_path)
    fixture_job = case.job
    second_job = fx.enqueue_second_job(case)
    assert second_job.id != fixture_job.id

    server = fx.FakeServer(
        search_sequence=[fx.search_body(fx.fixture_search_results())],
        chat_sequence=[fx.chat_json_body(fx.make_model_output())],
    )
    results = fx.run_worker(case, server, now=fx.NOW, job_id=None)
    assert len(results) == 2
    assert {r["job_id"] for r in results} == {fixture_job.id, second_job.id}
    assert all(r["claimed"] is True and r["status"] == "succeeded" for r in results)
    assert len(server.search_requests) == 4  # 两个 job 各自两段检索（缓存按任务隔离）
    assert len(server.chat_requests) == 2
    assert fx.db_job(case, fixture_job.id).status == "succeeded"
    assert fx.db_job(case, second_job.id).status == "succeeded"
    assert len(fx.usage_rows(case, fixture_job.id)) == 3  # 2 search + 1 extract
    assert len(fx.usage_rows(case, second_job.id)) == 3
    # 轮询模式下没有到期任务时返回空
    assert fx.run_worker(case, server, now=fx.NOW, job_id=None) == []


def test_run_once_job_id_unknown_and_non_queued(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(
        search_sequence=[fx.search_body(fx.fixture_search_results())],
        chat_sequence=[fx.chat_json_body(fx.make_model_output())],
    )
    # 不存在的 job
    r = fx.run_worker(case, server, now=fx.NOW, job_id=999999)
    assert r == [
        {
            "job_id": 999999,
            "status": "missing",
            "claimed": False,
            "retry_scheduled": False,
            "message": "任务不存在",
        }
    ]
    assert server.search_requests == []
    # 正常执行一次
    r = fx.run_worker(case, server, now=fx.NOW, job_id=case.job.id)
    assert r[0]["claimed"] is True and r[0]["status"] == "succeeded"
    assert len(server.search_requests) == 2  # 主查询 + 版次辅助查询
    # 已成功任务不会被重复执行
    r = fx.run_worker(case, server, now=fx.NOW, job_id=case.job.id)
    assert r[0]["claimed"] is False and r[0]["status"] == "succeeded"
    assert len(server.search_requests) == 2


def test_claim_job_is_atomic_and_increments_attempts(tmp_path):
    case = fx.make_case(tmp_path)
    db = case.SessionLocal()
    try:
        claimed = worker.claim_job(db, now=fx.NOW)
        assert claimed is not None and claimed.id == case.job.id
        assert claimed.status == "running" and claimed.attempts == 1
        assert claimed.started_at == fx.NOW and claimed.finished_at is None
        # 再领取：没有其它 queued 任务 → None；同一任务不会被重复领取
        assert worker.claim_job(db, now=fx.NOW) is None
        assert worker.claim_job(db, job_id=case.job.id, now=fx.NOW) is None
        job = db.get(Job, case.job.id)
        assert job.attempts == 1 and job.status == "running"
    finally:
        db.close()
