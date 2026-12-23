"""web_tools 实验模式测试：来源 URL 必须与真实工具来源规范化后完全一致。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import test_lookup_fixtures as fx  # noqa: E402


def _queries() -> list[str]:
    return ['"9787117363310" 图书', "9787117363310 医学统计学"]


# ---------------------------------------------------------------------------
# 模型改写来源 URL → 全部剔除 → needs_review，不采纳任何事实
# ---------------------------------------------------------------------------
def test_web_tools_rewritten_urls_needs_review(tmp_path):
    case = fx.make_case(tmp_path, mode="web_tools")
    calls = fx.make_web_tool_calls(fx.fixture_sources(), queries=_queries(), include_page=True)
    ai_bad = fx.make_web_model_output(rewrite_urls=True)
    server = fx.FakeServer(
        chat_sequence=[fx.chat_body(json.dumps(ai_bad, ensure_ascii=False), server_tool_calls=calls)]
    )
    res = fx.run_worker(case, server, cover=False)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"
    assert res["match_status"] == "matched"

    # 请求：单次 Chat + 服务端联网工具；不使用 response_format；thinking disabled
    assert len(server.chat_requests) == 1 and server.search_requests == []
    payload = server.chat_requests[0]["payload"]
    assert payload["tools"] == [{"type": "deepseek_web_search"}]
    assert "response_format" not in payload
    assert payload["thinking"] == {"type": "disabled"}
    assert payload["temperature"] == 0.1 and payload["max_tokens"] == 6144
    assert payload["model"] == "deepseek-flash"
    system = payload["messages"][0]["content"]
    user = payload["messages"][1]["content"]
    assert "deepseek_web_search" in system and "不得改写" in system
    assert "web_tools" in system
    assert "9787117363310" in user and "联网搜索" in user
    # web_tools 提示词不要求 response_format，但仍要求只输出 JSON 且使用真实 URL
    assert "真实 URL" in user or "真实来源" in user
    assert "不要 Markdown 代码围栏" in user

    # 真实工具来源已被收集（6 条 + open_page 去重），但模型 URL 被改写 → 一律不可信
    ed = fx.db_edition(case)
    assert ed.info_status == "needs_review"
    assert ed.title is None and ed.publisher is None and ed.publish_date is None
    assert fx.authors_of(case) == [] and ed.toc_json is None
    assert ed.auto_filled is False
    assert ed.sources_json == []
    assert ed.search_evidence_json == []
    assert ed.candidates_json == [] and ed.conflicts_json == []
    assert ed.last_fetched_at == fx.NOW
    assert "title" in ed.missing_fields_json and "cover_url" in ed.missing_fields_json

    job = fx.db_job(case)
    assert job.status == "needs_review" and job.error is None
    assert job.result_json["match_status"] == "matched"
    assert job.result_json["info_status"] == "needs_review"
    assert job.result_json["mode"] == "web_tools"
    assert job.result_json["cost_estimate"] == 0.01

    lr = fx.latest_result(case)
    assert lr.mode == "web_tools" and lr.prompt_version == "book_lookup_web_v1"
    assert lr.status == "needs_review" and lr.cost_estimate == 0.01
    assert lr.provider == "deepseek" and lr.model == "deepseek-flash"
    assert lr.search_queries_json == _queries()
    # 真实工具来源仍被记录（供审计），但不在 edition 中当事实来源
    assert len(lr.sources_json) == 6
    assert all(s["url"].startswith(("http://", "https://")) for s in lr.sources_json)
    assert len(lr.raw_ai_json["server_tool_calls"]) >= 1
    assert lr.raw_ai_json["output"]["match_status"] == "matched"

    val = lr.validation_json
    assert val["mode"] == "web_tools" and val["prompt_version"] == "book_lookup_web_v1"
    assert val["model_match_status"] == "matched" and val["match_status"] == "matched"
    assert val["info_status"] == "needs_review"
    assert val["isbn_mismatch"] is False
    assert val["evidence_ok"] is False and val["core_sources_ok"] is False
    assert val["key_fields_unsourced"] == ["title", "authors", "publisher"]
    assert val["needs_review_reasons"]
    assert "no_search_evidence" in val["needs_review_reasons"]
    assert "key_field_unsourced:title" in val["needs_review_reasons"]
    assert val["sources_count"] == 6  # 真实工具来源已收集（只是模型引用被改写）
    assert val["facts_written"] == []
    assert any(w["code"] == "untrusted_source_url" for w in val["warnings"])
    assert any(w["code"] == "untrusted_evidence_url" for w in val["warnings"])
    assert val["checks"]["field_sources_valid"] == 0
    assert val["checks"]["field_sources_dropped"] == 13
    assert val["cover"]["downloaded"] is False

    # 用量：仅一次模型调用（purpose=lookup_web；服务端工具不另计费/不写 search 行）
    rows = fx.usage_rows(case)
    assert len(rows) == 1
    row = rows[0]
    assert row.purpose == "lookup_web"
    assert row.model == "deepseek-flash"
    assert row.input_tokens == 6000 and row.output_tokens == 1000
    assert row.search_requests == 0
    assert row.cost_estimate == 0.01
    assert row.budget_bucket == "first_build"
    assert row.price_snapshot_json["purpose"] == "lookup_web"
    assert "不另收工具费" in row.price_snapshot_json["billing_rule"]
    assert row.price_snapshot_json["tier"] == "off_peak"


# ---------------------------------------------------------------------------
# 模型逐字复制真实工具 URL（含 #1 归一化）→ 通过校验 → complete
# ---------------------------------------------------------------------------
def test_web_tools_real_urls_accepted_and_complete(tmp_path):
    case = fx.make_case(tmp_path, mode="web_tools")
    calls = fx.make_web_tool_calls(
        fx.fixture_sources(), queries=_queries(), include_page=True, rich_snippets=True
    )
    ai_real = fx.make_web_model_output(rewrite_urls=False)
    server = fx.FakeServer(
        chat_sequence=[fx.chat_body(json.dumps(ai_real, ensure_ascii=False), server_tool_calls=calls)]
    )
    res = fx.run_worker(case, server, cover=False)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "complete"
    assert res["match_status"] == "matched"

    ed = fx.db_edition(case)
    assert ed.info_status == "complete"
    assert ed.title == "医学统计学" and ed.publisher == "人民卫生出版社"
    # 同年月份按来源优先级取 pmphmall 2024-07（服务端兜底归一）
    assert ed.publish_date == "2024-07" and ed.edition_statement == "第8版"
    assert ed.binding == "平装" and ed.pages == "204" and ed.price == "58.00"
    assert ed.book_set is not None and ed.book_set.name == "全国高等学校五年制本科临床医学专业第十轮规划教材"
    assert ed.auto_filled is True
    assert ed.last_fetched_at == fx.NOW
    assert len(ed.toc_json) == 4 and ed.description and ed.author_bio
    assert len(ed.sources_json) == 13
    real_urls = {s["url"].split("#")[0] for s in fx.fixture_sources()}
    assert all(s["url"] in real_urls for s in ed.sources_json)
    assert len(ed.search_evidence_json) == 6
    assert all(e["url"] in real_urls for e in ed.search_evidence_json)
    assert ed.conflicts_json == [] and ed.candidates_json == []
    assert ed.cover_path is None  # 本次 cover=False
    assert "cover_url" in ed.missing_fields_json
    assert "subtitle" in ed.missing_fields_json

    job = fx.db_job(case)
    assert job.status == "succeeded" and job.error is None
    assert job.result_json["mode"] == "web_tools"
    assert job.result_json["match_status"] == "matched"
    assert job.result_json["cost_estimate"] == 0.01

    lr = fx.latest_result(case)
    assert lr.mode == "web_tools" and lr.status == "succeeded"
    assert lr.cost_estimate == 0.01
    assert len(lr.raw_ai_json["server_tool_calls"]) >= 1
    val = lr.validation_json
    assert val["evidence_ok"] is True and val["core_sources_ok"] is True
    assert val["needs_review_reasons"] == []
    assert val["checks"]["field_sources_valid"] == 13
    assert val["checks"]["field_sources_dropped"] == 0
    assert val["warnings"] == []
    assert val["sources_count"] == 6
    assert len(val["validated_field_sources"]) == 13
    assert all(m["verified_by"] in ("value", "quote", "server_resolved") for m in val["validated_field_sources"])
    # 同年月份差异被服务端按优先级解析并留痕（不阻断 complete）
    assert any(
        d["field"] == "publish_date" and d["chosen"] == "2024-07"
        for d in val["resolved_differences"]
    )
    assert val["conflicts"] == []
    # 用量：一次 lookup_web
    rows = fx.usage_rows(case)
    assert len(rows) == 1 and rows[0].purpose == "lookup_web" and rows[0].cost_estimate == 0.01
    # 工具查询词已记录
    assert lr.search_queries_json == _queries()


# ---------------------------------------------------------------------------
# 无真实工具检索证据：matched / not_found 都不得当作已完善或未匹配
# ---------------------------------------------------------------------------
def test_web_tools_without_tool_evidence_is_needs_review(tmp_path):
    # 模型说 matched，但没有任何 server_tool_calls
    (tmp_path / "matched").mkdir()
    (tmp_path / "not_found").mkdir()
    (tmp_path / "nf_with_tools").mkdir()
    case = fx.make_case(tmp_path / "matched", mode="web_tools")
    ai = fx.make_model_output()
    server = fx.FakeServer(chat_sequence=[fx.chat_body(json.dumps(ai, ensure_ascii=False))])
    res = fx.run_worker(case, server, cover=False)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"
    ed = fx.db_edition(case)
    assert ed.info_status == "needs_review"
    assert ed.title is None and ed.publisher is None and fx.authors_of(case) == []
    assert ed.auto_filled is False
    assert ed.sources_json == [] and ed.search_evidence_json == []
    lr = fx.latest_result(case)
    assert lr.status == "needs_review" and lr.mode == "web_tools"
    assert lr.sources_json == []
    val = lr.validation_json
    assert val["info_status"] == "needs_review"
    assert "no_real_tool_evidence" in val["needs_review_reasons"]
    assert val["evidence_ok"] is False
    assert val["sources_count"] == 0
    # 无来源时模型 source_index 全部无效（web_tools 下按 invalid_source_ref 记录）
    assert val["checks"]["field_sources_valid"] == 0
    assert any(w["code"] in ("invalid_source_index", "invalid_source_ref") for w in val["warnings"])

    # 模型说 not_found 且无任何真实工具检索证据 → 也不得直接判定 not_found，而是 needs_review
    case2 = fx.make_case(tmp_path / "not_found", mode="web_tools")
    nf = {"match_status": "not_found", "isbn13": fx.ISBN, "book": None, "field_sources": [], "search_evidence": []}
    server2 = fx.FakeServer(chat_sequence=[fx.chat_body(json.dumps(nf, ensure_ascii=False))])
    res2 = fx.run_worker(case2, server2, cover=False)[0]
    assert res2["status"] == "needs_review" and res2["info_status"] == "needs_review"
    ed2 = fx.db_edition(case2)
    assert ed2.info_status == "needs_review"
    assert ed2.title is None and ed2.auto_filled is False
    lr2 = fx.latest_result(case2)
    assert lr2.status == "needs_review"
    assert "no_real_tool_evidence" in lr2.validation_json["needs_review_reasons"]
    assert lr2.normalized_json["match_status"] == "not_found"

    # 有真实工具来源、模型判断 not_found（未引用具体证据）→ not_found（已实际联网检索）
    case3 = fx.make_case(tmp_path / "nf_with_tools", mode="web_tools")
    calls = fx.make_web_tool_calls(fx.fixture_sources(), queries=_queries())
    server3 = fx.FakeServer(
        chat_sequence=[fx.chat_body(json.dumps(nf, ensure_ascii=False), server_tool_calls=calls)]
    )
    res3 = fx.run_worker(case3, server3, cover=False)[0]
    assert res3["status"] == "succeeded" and res3["info_status"] == "not_found"
    ed3 = fx.db_edition(case3)
    assert ed3.info_status == "not_found"
    assert ed3.title is None and ed3.auto_filled is False
    assert ed3.search_evidence_json == []  # 模型未给出证据 → 不写入
    lr3 = fx.latest_result(case3)
    assert lr3.status == "succeeded"
    assert lr3.validation_json["info_status"] == "not_found"
    assert lr3.validation_json["sources_count"] == 6
    assert len(lr3.sources_json) == 6
