"""search_api 端到端流水线测试（MockTransport；真实 worker + SQLite 临时库）。"""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import test_lookup_fixtures as fx  # noqa: E402
from app.models import (  # noqa: E402
    BookSet,
    Category,
    Contributor,
    EditionContributor,
    EditionTag,
    P0Batch,
    P0Sample,
    Tag,
)
from app.services import source_validation as sv  # noqa: E402
from app.services.lookup import edition_has_facts  # noqa: E402


# ---------------------------------------------------------------------------
# 成功基线（含封面、成本、P0 样本不被修改）
# ---------------------------------------------------------------------------
def test_search_api_complete_success_with_cover_usage_and_p0_untouched(tmp_path):
    case = fx.make_case(tmp_path)
    # 预先挂一个 P0 样本：worker 不得修改 P0Sample（由 Lead 的 P0 API 派生）
    batch = P0Batch(name="测试批次", status="active")
    case.db.add(batch)
    case.db.flush()
    sample = P0Sample(
        batch_id=batch.id,
        sample_type="medical_textbook",
        isbn13=fx.ISBN,
        raw_barcode=fx.ISBN,
        edition_id=case.edition.id,
        job_id=case.job.id,
    )
    case.db.add(sample)
    case.db.commit()
    sample_id = sample.id
    edition_id = case.edition.id

    server = fx.FakeServer().default_ok(with_cover=True)
    results = fx.run_worker(case, server, cover=True)
    assert len(results) == 1
    res = results[0]
    assert res["status"] == "succeeded" and res["info_status"] == "complete"
    assert res["match_status"] == "matched" and res["claimed"] is True

    # ---- job ----
    job = fx.db_job(case)
    assert job.status == "succeeded"
    assert job.attempts == 1 and job.max_attempts == 3
    assert job.error is None
    assert job.started_at == fx.NOW and job.finished_at == fx.NOW
    assert job.run_after == fx.NOW
    assert job.result_json["info_status"] == "complete"
    assert job.result_json["match_status"] == "matched"
    assert job.result_json["cost_estimate"] == 0.02  # 两段 Search（0.01）+ 模型（0.01）
    assert job.result_json["isbn13"] == fx.ISBN
    assert job.result_json["lookup_result_id"] == res["lookup_result_id"]

    # ---- edition ----
    ed = fx.db_edition(case)
    assert ed.info_status == "complete"
    assert ed.isbn13 == fx.ISBN and ed.isbn10 == fx.ISBN10 and ed.raw_isbn == fx.ISBN
    assert ed.title == "医学统计学"
    assert ed.edition_statement == "第8版"
    assert ed.publisher == "人民卫生出版社"
    # 同年不同月按来源优先级取：pmphmall（publisher_official）2024-07 胜过 cppinfo 2024-05，不再报冲突
    assert ed.publish_date == "2024-07"
    assert ed.binding == "平装"
    assert ed.pages == "204"
    assert ed.price == "58.00"
    assert ed.language == "zh-CN"
    assert ed.book_set is not None and ed.book_set.name == "全国高等学校五年制本科临床医学专业第十轮规划教材"
    assert ed.description.startswith("在第7版《医学统计学》")
    assert ed.author_bio.startswith("李康，教授")
    assert len(ed.toc_json) == 4
    assert ed.ai_summary.startswith("（ai_generated）")
    assert ed.auto_filled is True
    assert ed.last_fetched_at == fx.NOW
    assert ed.version == 2  # 初始 1 → 查询完成后 +1
    assert ed.category is not None
    assert ed.category.name == "医学统计" and ed.category.parent.name == "医学科研"
    assert fx.authors_of(case) == [{"name": "李康", "role": "主编"}, {"name": "贺佳", "role": "主编"}]
    assert set(fx.tags_of(case)) == {"医学统计", "医学教材", "医院评审"}
    # 新标签为 confirmed=False/source=ai；已有种子标签“医院评审”保持原样
    new_tag = case.db.scalar(select(Tag).where(Tag.name == "医学统计"))
    assert new_tag is not None and new_tag.confirmed is False and new_tag.source == "ai"
    seed_tag = case.db.scalar(select(Tag).where(Tag.name == "医院评审"))
    assert seed_tag is not None and seed_tag.confirmed is True and seed_tag.source == "seed"

    # ---- 来源 / 证据 / 缺项 / 封面 ----
    assert len(ed.sources_json) == 13
    src_fields = {s["field"] for s in ed.sources_json}
    assert {"title", "authors", "publisher", "publish_date", "description", "toc"} <= src_fields
    assert all(s["url"].startswith(("http://", "https://")) and "#" not in s["url"] for s in ed.sources_json)
    assert all(s["retrieved_at"] == "2026-12-17T12:00:00Z" for s in ed.sources_json)
    title_src = [s for s in ed.sources_json if s["field"] == "title"][0]
    assert title_src["url"] == "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"
    assert title_src["source_type"] == "authoritative_bibliography"
    assert title_src["quote"] == "书名： 医学统计学(第8版)"
    # publish_date 采用服务端按优先级解析后的真实来源（pmphmall）
    pub_src = [s for s in ed.sources_json if s["field"] == "publish_date"][0]
    assert pub_src["url"] == "https://www.pmphmall.com/gdsdetail/653097-331694"
    assert pub_src["source_type"] == "publisher_official"
    assert pub_src["quote"] == "2024-07"

    assert len(ed.search_evidence_json) == 6
    ev0 = ed.search_evidence_json[0]
    assert ev0["url"] == "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"
    assert ev0["title"] == "医学统计学(第8版)"
    assert ev0["source_type"] == "authoritative_bibliography"
    assert "title" in ev0["supports"]
    assert all(e["url"].startswith(("http://", "https://")) for e in ed.search_evidence_json)
    assert ed.conflicts_json == [] and ed.candidates_json == []

    # 封面：来自 pmphmall 商品图（`_250x250!.jpg` 取原图），保存为相对文件名
    jpeg = fx.jpeg_bytes()
    expected_name = f"cover_{edition_id}_{hashlib.sha1(jpeg).hexdigest()[:10]}.jpg"
    assert ed.cover_path == expected_name
    assert ed.cover_source_url == "https://image.pmphmall.com/imageServer/image/abc123.jpg"
    cover_file = case.settings.covers_path / expected_name
    assert cover_file.is_file()
    with Image.open(cover_file) as im:
        assert im.format == "JPEG"
        assert im.width >= 150 and im.height >= 150
        assert 0.35 <= im.width / im.height <= 2.2
    assert server.page_requests[0] == "https://www.pmphmall.com/gdsdetail/653097-331694"
    assert server.image_requests[0] == "https://image.pmphmall.com/imageServer/image/abc123.jpg"

    assert ed.missing_fields_json == ["subtitle", "original_title", "volume_label", "volume_index", "volume_total"]

    # ---- LookupResult ----
    lr = fx.latest_result(case)
    assert lr is not None
    assert lr.status == "succeeded" and lr.provider == "deepseek" and lr.model == "deepseek-flash"
    assert lr.mode == "search_api" and lr.prompt_version == "book_lookup_search_v2"
    assert lr.isbn13 == fx.ISBN and lr.job_id == job.id and lr.edition_id == edition_id
    assert lr.search_queries_json == ['"9787117363310"', '"9787117363310" 版次']
    assert len(lr.sources_json) == 6
    assert lr.sources_json[0]["url"] == "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"
    assert lr.raw_ai_json["output"]["match_status"] == "matched"
    assert lr.raw_ai_json["usage"]["prompt_tokens"] == 6000
    assert lr.cost_estimate == 0.02
    assert lr.duration_ms is not None and lr.duration_ms >= 1
    assert lr.created_at == fx.NOW
    assert lr.error is None
    norm = lr.normalized_json
    assert norm["info_status"] == "complete" and norm["match_status"] == "matched"
    assert norm["auto_filled"] is True
    assert norm["adopted_fields"]["title"] == "医学统计学"
    assert norm["adopted_fields"]["publish_date"] == "2024-07"
    assert norm["category"] == {"category_l1": "医学科研", "category_l2": "医学统计", "category_id": ed.category_id}
    assert norm["tags"] == ["医学统计", "医学教材", "医院评审"]
    assert norm["missing_fields"] == ed.missing_fields_json
    assert len(norm["sources"]) == 13 and len(norm["search_evidence"]) == 6
    # resolved_differences 审计摘要：publish_date 同年月份差异已按优先级解决
    rd = norm["resolved_differences"]
    assert len(rd) == 1 and rd[0]["field"] == "publish_date"
    assert rd[0]["chosen"] == "2024-07" and rd[0]["rule"] == "same_year_priority"
    assert rd[0]["chosen_source"] == "https://www.pmphmall.com/gdsdetail/653097-331694"
    val = lr.validation_json
    assert val["mode"] == "search_api" and val["prompt_version"] == "book_lookup_search_v2"
    assert val["isbn_mismatch"] is False and val["model_match_status"] == "matched"
    assert val["match_status"] == "matched" and val["info_status"] == "complete"
    assert val["key_fields_sourced"] == {"title": "validated", "authors": "validated", "publisher": "validated"}
    assert val["core_sources_ok"] is True and val["evidence_ok"] is True
    assert val["needs_review_reasons"] == []
    assert val["facts_written"] and "title" in val["facts_written"] and "publish_date" in val["facts_written"]
    assert val["cover"]["downloaded"] is True and val["cover"]["attempted_pages"] == 1
    assert val["warnings"] == []
    assert len(val["validated_field_sources"]) == 13
    assert val["sources_count"] == 6
    assert val["search_queries"] == ['"9787117363310"', '"9787117363310" 版次']
    assert val["resolved_differences"][0]["field"] == "publish_date"
    assert val["checks"]["resolved_differences_count"] == 1
    assert val["checks"]["resolved_differences_fields"] == ["publish_date"]
    assert val["conflicts"] == [] and val["checks"]["conflicts_count"] == 0

    # ---- ai_usage：两段 Search（0.005×2）+ extract 0.010（空闲价）----
    rows = fx.usage_rows(case)
    assert len(rows) == 3
    assert [r.purpose for r in rows] == ["lookup_search", "lookup_search", "lookup_extract"]
    search_rows = [r for r in rows if r.purpose == "lookup_search"]
    assert len(search_rows) == 2
    for search_row in search_rows:
        assert search_row.search_requests == 1
        assert search_row.input_tokens == 0 and search_row.output_tokens == 0
        assert search_row.cost_estimate == 0.005
        assert search_row.budget_bucket == "first_build"
        assert search_row.job_id == job.id and search_row.edition_id == edition_id
        assert search_row.price_snapshot_json["tier"] == "off_peak"
        assert search_row.price_snapshot_json["search_per_request"] == 0.005
        assert "results 非空" in search_row.price_snapshot_json["billing_rule"]
    assert search_rows[0].price_snapshot_json["query"] == '"9787117363310"'
    assert search_rows[1].price_snapshot_json["query"] == '"9787117363310" 版次'

    extract_row = [r for r in rows if r.purpose == "lookup_extract"][0]
    assert extract_row.model == "deepseek-flash"
    assert extract_row.input_tokens == 6000 and extract_row.output_tokens == 1000
    assert extract_row.cached_tokens == 0 and extract_row.reasoning_tokens == 0
    assert extract_row.search_requests == 0
    assert extract_row.cost_estimate == 0.01
    assert extract_row.budget_bucket == "first_build"
    assert extract_row.price_snapshot_json["tier"] == "off_peak"
    assert extract_row.price_snapshot_json["applied"]["input_cache_miss_per_m"] == 1.0
    assert extract_row.price_snapshot_json["raw_usage"]["prompt_tokens"] == 6000
    assert sum(r.cost_estimate for r in rows) == 0.02

    # ---- HTTP 请求内容（payload / 提示词 / 认证头）----
    assert len(server.search_requests) == 2
    assert [r["payload"]["query"] for r in server.search_requests] == [
        '"9787117363310"',
        '"9787117363310" 版次',
    ]
    for req in server.search_requests:
        sp = req["payload"]
        assert sp["count"] == 8 and sp["need_content"] is True
        assert sp["ori_question"] == "查询 ISBN 9787117363310 对应的图书资料"
        assert req["headers"]["authorization"] == "Bearer test-key"

    assert len(server.chat_requests) == 1
    cp = server.chat_requests[0]["payload"]
    assert cp["model"] == "deepseek-flash"
    assert cp["thinking"] == {"type": "disabled"}
    assert cp["response_format"] == {"type": "json_object"}
    assert cp["temperature"] == 0.1
    assert cp["max_tokens"] == 6144
    assert cp["stream"] is False
    messages = cp["messages"]
    assert [m["role"] for m in messages] == ["system", "user"]
    system, user = messages[0]["content"], messages[1]["content"]
    assert "只依据给定的真实检索来源" in system and "禁止" in system
    assert "source_index" in system and "quote" in system and "（ai_generated）" in system
    assert "category_l1 必须" in system and "定价/原价" in system
    assert "9787117363310" in user and "原始扫描条码" in user
    assert "医学科研：医学统计" in user  # 完整分类表
    assert "【已有标签】" in user and "医院评审" in user and "数据治理" in user
    assert "[来源 1]" in user and "标题：医学统计学(第8版)" in user
    assert "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874" in user
    assert "书名： 医学统计学(第8版)" in user
    assert "test-key" not in system and "test-key" not in user

    # ---- P0 样本未被 worker 修改 ----
    case.db.expire_all()
    s = case.db.get(P0Sample, sample_id)
    assert s is not None
    assert s.auto_filled is False and s.auto_completed is False
    assert s.info_status_snapshot is None
    assert s.intervention_required is True and s.intervention_override is None
    assert s.cost_estimate is None and s.duration_ms is None
    assert s.error is None and s.cover_obtained is False and s.toc_obtained is False
    assert s.core_sources_ok is False and s.evidence_ok is False


# ---------------------------------------------------------------------------
# 两段检索（主查询 + “版次”辅助查询）合并、成本与噪声过滤
# ---------------------------------------------------------------------------
def test_two_query_search_merges_and_costs_one_cent(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(
        search_sequence=[
            fx.search_body([fx.IRRELEVANT_PHOTOSHOP]),  # 主查询无相关结果
            fx.search_body(fx.fixture_search_results()),  # “版次”辅助查询有 6 条相关
        ],
        chat_sequence=[fx.chat_json_body(fx.make_model_output())],
    )
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "complete"

    assert len(server.search_requests) == 2
    assert [r["payload"]["query"] for r in server.search_requests] == [
        '"9787117363310"',
        '"9787117363310" 版次',
    ]
    assert len(server.chat_requests) == 1
    lr = fx.latest_result(case)
    assert lr.search_queries_json == ['"9787117363310"', '"9787117363310" 版次']
    rows = fx.usage_rows(case)
    assert [r.purpose for r in rows] == ["lookup_search", "lookup_search", "lookup_extract"]
    assert [r.cost_estimate for r in rows if r.purpose == "lookup_search"] == [0.005, 0.005]
    assert sum(r.cost_estimate for r in rows) == 0.02
    assert lr.cost_estimate == 0.02
    ed = fx.db_edition(case)
    assert ed.info_status == "complete" and len(ed.sources_json) == 13
    assert len(lr.sources_json) == 6
    # 主查询的无关结果不会进入来源（只保留含 ISBN 的 6 条）
    assert all("winxuan" not in s["url"] for s in ed.sources_json)


def test_two_query_second_empty_bills_only_one_search(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(
        search_sequence=[
            fx.search_body(fx.fixture_search_results()),  # 主查询成功（计费 0.005）
            fx.search_body([]),  # 辅助查询空结果（不计费）
        ],
        chat_sequence=[fx.chat_json_body(fx.make_model_output())],
    )
    res = fx.run_worker(case, server)[0]
    assert res["info_status"] == "complete"
    assert len(server.search_requests) == 2
    rows = fx.usage_rows(case)
    assert [r.purpose for r in rows] == ["lookup_search", "lookup_extract"]
    assert sum(r.cost_estimate for r in rows) == 0.015
    assert fx.db_job(case).result_json["cost_estimate"] == 0.015
    assert fx.latest_result(case).cost_estimate == 0.015
    assert fx.latest_result(case).search_queries_json == ['"9787117363310"', '"9787117363310" 版次']


def test_conditional_third_query_when_filtered_sources_sparse(tmp_path):
    """两段检索+噪声过滤后来源仍不足 6 条且有相关结果 → 追加一次无引号 ISBN 补充查询（+0.005）。"""
    case = fx.make_case(tmp_path)
    first = fx.fixture_search_results()[0]
    server = fx.FakeServer(
        search_sequence=[
            fx.search_body([first]),  # 主查询：仅 1 条相关
            fx.search_body([first]),  # “版次”辅助查询：同 1 条
            fx.search_body(fx.fixture_search_results()),  # 无引号 ISBN 补充查询：补齐 6 条
        ],
        chat_sequence=[fx.chat_json_body(fx.make_model_output())],
    )
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "complete"
    assert [r["payload"]["query"] for r in server.search_requests] == [
        '"9787117363310"', '"9787117363310" 版次', "9787117363310",
    ]
    lr = fx.latest_result(case)
    assert lr.search_queries_json == ['"9787117363310"', '"9787117363310" 版次', "9787117363310"]
    rows = fx.usage_rows(case)
    assert [r.purpose for r in rows] == ["lookup_search", "lookup_search", "lookup_search", "lookup_extract"]
    assert sum(r.cost_estimate for r in rows) == 0.025  # 3×0.005 + 0.01
    assert lr.cost_estimate == 0.025
    assert len(lr.sources_json) == 6


def test_noise_sources_are_filtered_before_prompt(tmp_path):
    case = fx.make_case(tmp_path)
    noise = [
        {
            "title": "医学统计学教学大纲",
            "url": "https://jwc.sanyau.edu.cn/upload/9787117363310.pdf",
            "site_name": "三亚学院教务处",
            "content": "教学大纲 课程 9787117363310",
            "snippet": "教学大纲 9787117363310",
            "rerank_score": 9.9,
        },
        {
            "title": "评《医学统计学》",
            "url": "https://kns.cnki.net/kcms/detail/9787117363310.html",
            "site_name": "知网",
            "content": "书评 期刊 论文 9787117363310",
            "snippet": "书评 9787117363310",
            "rerank_score": 9.8,
        },
        {
            "title": "R1书目索引__中图法目录索引_网上馆配会",
            "url": "http://hbzx.tsxcfw.com/clcbooks.asp?id=252&Page=172",
            "site_name": "网上馆配会",
            "content": "9787117363310 医学统计学 列表",
            "snippet": "9787117363310",
            "rerank_score": 9.7,
        },
        {
            "title": "教材选用公示",
            "url": "https://jwc.gxmu.edu.cn/info/9787117363310.htm",
            "site_name": "广西医科大学教务处",
            "content": "课程 教材 9787117363310",
            "snippet": "教材 9787117363310",
            "rerank_score": 9.6,
        },
    ]
    results = fx.fixture_search_results() + noise
    server = fx.FakeServer(
        search_sequence=[fx.search_body(results)],
        chat_sequence=[fx.chat_json_body(fx.make_model_output())],
    )
    res = fx.run_worker(case, server)[0]
    assert res["info_status"] == "complete"
    user = server.chat_requests[0]["payload"]["messages"][1]["content"]
    # 噪声来源（知网/万方/PDF/教学大纲/列表页/课程页）不进入提示词与来源
    for token in ("cnki.net", "clcbooks.asp", "jwc.sanyau", "jwc.gxmu", ".pdf", "书目索引"):
        assert token not in user
    ed = fx.db_edition(case)
    assert len(ed.search_evidence_json) == 6
    assert all("cnki" not in e["url"] and "clcbooks" not in e["url"] and ".pdf" not in e["url"] for e in ed.search_evidence_json)
    assert len(fx.latest_result(case).sources_json) == 6


# ---------------------------------------------------------------------------
# ISBN 不一致 / ambiguous
# ---------------------------------------------------------------------------
def test_isbn_mismatch_needs_review_and_original_isbn_unchanged(tmp_path):
    case = fx.make_case(tmp_path)
    raw = fx.fixture_sources()
    raw[0]["content"] += "\n同系列第7版：医学统计学（第7版） ISBN 9787117363290"
    ai = fx.make_model_output()
    ai["isbn13"] = "9787117363290"
    ai["candidates"] = [
        {"isbn13": "9787117363290", "title": "医学统计学（第7版）", "publisher": "人民卫生出版社", "edition_statement": "第7版", "authors": ["李康"]}
    ]
    server = fx.FakeServer(
        search_sequence=[fx.search_body(raw)],
        chat_sequence=[fx.chat_json_body(ai)],
    )
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"
    assert res["match_status"] == "isbn_mismatch"

    ed = fx.db_edition(case)
    assert ed.isbn13 == fx.ISBN  # 原 ISBN 永久不变
    assert ed.info_status == "needs_review"
    assert ed.title is None and ed.publisher is None and fx.authors_of(case) == []  # 不采纳任何事实
    assert ed.auto_filled is False
    assert ed.sources_json == []
    assert ed.conflicts_json == []
    assert len(ed.candidates_json) == 1
    assert ed.candidates_json[0]["isbn13"] == "9787117363290"
    assert ed.candidates_json[0]["edition_statement"] == "第7版"
    assert ed.candidates_json[0]["authors"] == [{"name": "李康", "role": "作者"}]
    assert ed.candidates_json[0]["sources"]
    assert len(ed.search_evidence_json) == 6  # 真实证据保留供人工核对
    assert ed.last_fetched_at == fx.NOW
    assert "title" in ed.missing_fields_json and "publish_date" in ed.missing_fields_json

    job = fx.db_job(case)
    assert job.status == "needs_review" and job.error is None
    assert job.result_json["match_status"] == "isbn_mismatch"
    assert job.result_json["info_status"] == "needs_review"
    lr = fx.latest_result(case)
    assert lr.status == "needs_review"
    assert lr.normalized_json["adopted_fields"] == {}
    assert lr.normalized_json["facts_written"] == []
    val = lr.validation_json
    assert val["isbn_mismatch"] is True and val["isbn_model"] == "9787117363290"
    assert val["isbn_input"] == fx.ISBN
    assert lr.cost_estimate == 0.02  # 两段 Search + 一次模型


def test_ambiguous_saves_candidates_conflicts_and_fills_no_facts(tmp_path):
    case = fx.make_case(tmp_path)
    raw = fx.fixture_sources()
    raw[0]["content"] += "\n同系列第7版：医学统计学（第7版） ISBN 9787117363290"
    ai = fx.make_model_output()
    ai["match_status"] = "ambiguous"
    ai["candidates"] = [
        {"isbn13": "9787117363290", "title": "医学统计学（第7版）", "publisher": "人民卫生出版社", "edition_statement": "第7版", "authors": [{"name": "李康", "role": "主编"}]},
        {"isbn13": fx.ISBN, "title": "医学统计学", "publisher": "人民卫生出版社"},
        {"isbn13": "9780000000000", "title": "虚构候选", "publisher": "不存在出版社"},
    ]
    ai["conflicts"] = [{"field": "publish_date", "values": ["2024-05", "2024-07"], "source_indices": [1, 2]}]
    server = fx.FakeServer(search_sequence=[fx.search_body(raw)], chat_sequence=[fx.chat_json_body(ai)])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"
    assert res["match_status"] == "ambiguous"

    ed = fx.db_edition(case)
    assert ed.info_status == "needs_review"
    assert ed.title is None and ed.publisher is None and ed.publish_date is None  # 不自动填事实
    assert fx.authors_of(case) == []
    assert ed.auto_filled is False
    assert ed.sources_json == []
    assert len(ed.candidates_json) == 1
    assert ed.candidates_json[0]["isbn13"] == "9787117363290"
    assert ed.candidates_json[0]["title"] == "医学统计学（第7版）"
    assert ed.candidates_json[0]["sources"]
    # 同年月份差异已归一为 resolved_differences，不进入 conflicts；ambiguous 仍由 match_status 阻断
    assert ed.conflicts_json == []
    assert len(ed.search_evidence_json) == 6
    assert ed.last_fetched_at == fx.NOW
    job = fx.db_job(case)
    assert job.status == "needs_review"
    assert job.result_json["match_status"] == "ambiguous"
    lr = fx.latest_result(case)
    assert lr.status == "needs_review"
    val = lr.validation_json
    assert val["model_match_status"] == "ambiguous" and val["match_status"] == "ambiguous"
    assert "match_status_ambiguous" in val["needs_review_reasons"]
    assert [d["field"] for d in val["resolved_differences"]] == ["publish_date"]
    assert lr.normalized_json["adopted_fields"] == {}
    assert lr.cost_estimate == 0.02


# ---------------------------------------------------------------------------
# not_found：新书目 / 空结果 / 刷新保留旧事实
# ---------------------------------------------------------------------------
def test_not_found_fresh_calls_no_model_and_bills_search(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(
        search_sequence=[fx.search_body([fx.IRRELEVANT_PHOTOSHOP, fx.IRRELEVANT_AI])],
        chat_sequence=[],  # 不应被调用
    )
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "not_found"
    assert res["match_status"] == "not_found"
    assert server.chat_requests == []  # 不调用模型
    assert len(server.search_requests) == 2  # 主查询 + “版次”辅助查询（均无相关结果）
    assert [r["payload"]["query"] for r in server.search_requests] == [
        '"9787117363310"',
        '"9787117363310" 版次',
    ]

    ed = fx.db_edition(case)
    assert ed.info_status == "not_found"
    assert ed.title is None and ed.publisher is None and fx.authors_of(case) == []
    assert ed.auto_filled is False
    assert ed.last_fetched_at == fx.NOW
    assert ed.version == 2
    assert ed.sources_json == [] and ed.search_evidence_json == []
    assert ed.conflicts_json == [] and ed.candidates_json == []
    assert "title" in ed.missing_fields_json and "cover_url" in ed.missing_fields_json

    # 两次成功的 Search API 请求（HTTP 200 且 results 非空）各计 0.005
    rows = fx.usage_rows(case)
    assert len(rows) == 2
    assert all(r.purpose == "lookup_search" and r.cost_estimate == 0.005 for r in rows)
    assert sum(r.cost_estimate for r in rows) == 0.01

    job = fx.db_job(case)
    assert job.status == "succeeded" and job.error is None
    assert job.result_json["info_status"] == "not_found"
    assert job.result_json["match_status"] == "not_found"
    assert job.result_json["cost_estimate"] == 0.01
    assert job.result_json["reason"] == "no_relevant_sources"
    lr = fx.latest_result(case)
    assert lr.status == "succeeded" and lr.error is None
    assert lr.raw_ai_json is None
    assert lr.cost_estimate == 0.01
    assert lr.search_queries_json == ['"9787117363310"', '"9787117363310" 版次']
    assert lr.validation_json["checks"]["no_model_call"] is True
    assert lr.validation_json["info_status"] == "not_found"
    assert lr.normalized_json["info_status"] == "not_found"
    assert lr.normalized_json["adopted_fields"] == {}


def test_not_found_empty_search_results_is_not_billed(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer(search_sequence=[fx.search_body([])], chat_sequence=[])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "not_found"
    assert len(server.search_requests) == 2
    assert fx.usage_rows(case) == []  # HTTP 200 但 results 为空 → 不计费
    job = fx.db_job(case)
    assert job.result_json["cost_estimate"] == 0.0
    lr = fx.latest_result(case)
    assert lr.cost_estimate == 0.0 and lr.status == "succeeded"
    assert fx.db_edition(case).info_status == "not_found"


def test_not_found_refresh_preserves_old_facts_and_sources(tmp_path):
    case = fx.make_case(
        tmp_path,
        edition_fields={
            "title": "旧书名",
            "publisher": "旧出版社",
            "publish_date": "2020-01",
            "edition_statement": "第1版",
            "binding": "平装",
            "pages": "100",
            "price": "10.00",
            "description": "旧简介",
            "toc_json": [{"level": 1, "title": "旧目录"}],
        },
        info_status="complete",
    )
    old_contributor = Contributor(name="旧作者", normalized_name="旧作者")
    case.db.add(old_contributor)
    case.db.flush()
    case.db.add(
        EditionContributor(
            edition_id=case.edition.id, contributor_id=old_contributor.id, role="作者", sort_order=0
        )
    )
    old_sources = [
        {
            "field": "title",
            "url": "https://old.example.com/book",
            "source_type": "other_public",
            "retrieved_at": "2026-01-01T00:00:00Z",
            "quote": "旧书名",
        }
    ]
    old_evidence = [
        {"url": "https://old.example.com/book", "title": "旧来源", "source_type": "other_public", "supports": ["title"]}
    ]
    old_conflicts = [{"field": "pages", "values": ["100", "120"], "sources": ["https://old.example.com/book"]}]
    old_candidates = [{"isbn13": "9780000000000", "title": "旧候选", "publisher": None, "edition_statement": None, "authors": [], "sources": []}]
    edition = case.db.get(type(case.edition), case.edition.id)
    edition.sources_json = old_sources
    edition.search_evidence_json = old_evidence
    edition.conflicts_json = old_conflicts
    edition.candidates_json = old_candidates
    edition.auto_filled = True
    edition.missing_fields_json = []
    edition.version = 4
    case.db.commit()

    server = fx.FakeServer(search_sequence=[fx.search_body([fx.IRRELEVANT_PHOTOSHOP])], chat_sequence=[])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"
    assert res["match_status"] == "not_found"
    assert server.chat_requests == []

    ed = fx.db_edition(case)
    assert ed.info_status == "needs_review"  # 旧事实保留 → 不改 not_found / complete
    assert ed.title == "旧书名" and ed.publisher == "旧出版社"
    assert ed.publish_date == "2020-01" and ed.edition_statement == "第1版"
    assert ed.description == "旧简介" and ed.toc_json == [{"level": 1, "title": "旧目录"}]
    assert [a["name"] for a in fx.authors_of(case)] == ["旧作者"]
    assert ed.sources_json == old_sources
    assert ed.search_evidence_json == old_evidence
    assert ed.conflicts_json == old_conflicts
    assert ed.candidates_json == old_candidates
    assert ed.auto_filled is True
    assert ed.version == 5
    assert ed.last_fetched_at == fx.NOW
    assert "title" not in (ed.missing_fields_json or [])

    job = fx.db_job(case)
    assert job.status == "needs_review" and job.error is None
    assert job.result_json["match_status"] == "not_found"
    assert job.result_json["info_status"] == "needs_review"
    lr = fx.latest_result(case)
    assert lr.status == "needs_review"
    assert "not_found_keep_old_facts" in lr.validation_json["needs_review_reasons"]
    assert lr.normalized_json["info_status"] == "needs_review"


# ---------------------------------------------------------------------------
# 冲突 / 缺核心字段 / 关键字段无来源
# ---------------------------------------------------------------------------
def test_same_year_publish_date_resolved_no_conflict(tmp_path):
    """同年不同月（2024-05 vs 2024-07）不再算冲突：按来源优先级取 pmphmall 的 2024-07。"""
    case = fx.make_case(tmp_path)
    ai = fx.make_model_output()
    ai["conflicts"] = [{"field": "publish_date", "values": ["2024-05", "2024-07"], "source_indices": [1, 2]}]
    server = fx.FakeServer(search_sequence=[fx.search_body(fx.fixture_search_results())], chat_sequence=[fx.chat_json_body(ai)])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "complete"
    assert res["match_status"] == "matched"

    ed = fx.db_edition(case)
    assert ed.info_status == "complete"
    assert ed.publish_date == "2024-07"
    assert ed.conflicts_json == []  # 同年差异不进入 conflicts
    assert len(ed.sources_json) == 13
    pub_src = [s for s in ed.sources_json if s["field"] == "publish_date"][0]
    assert pub_src["url"] == "https://www.pmphmall.com/gdsdetail/653097-331694"
    assert pub_src["source_type"] == "publisher_official"
    assert "publish_date" not in ed.missing_fields_json
    job = fx.db_job(case)
    assert job.status == "succeeded"
    lr = fx.latest_result(case)
    assert lr.status == "succeeded"
    val = lr.validation_json
    assert val["needs_review_reasons"] == []
    assert val["conflicts"] == []
    rd = val["resolved_differences"]
    assert any(d["field"] == "publish_date" and d["chosen"] == "2024-07" and d["rule"] == "same_year_priority" for d in rd)
    assert val["facts_written"] and "publish_date" in val["facts_written"]


def test_different_year_publish_date_conflict_still_needs_review(tmp_path):
    """年份不同（2020 vs 2024）才是版本冲突：保留 conflicts、不写 publish_date、needs_review。"""
    case = fx.make_case(tmp_path)
    raw = fx.fixture_sources()
    raw[0]["content"] = raw[0]["content"].replace("出版时间： 2024年05月", "出版时间： 2020年05月")
    ai = fx.make_model_output()
    ai["book"]["publish_date"] = "2020-05"
    ai["conflicts"] = [{"field": "publish_date", "values": ["2020-05", "2024-07"], "source_indices": [1, 2]}]
    for fs in ai["field_sources"]:
        if fs["field"] == "publish_date":
            fs["quote"] = "出版时间： 2020年05月"
    server = fx.FakeServer(search_sequence=[fx.search_body(raw)], chat_sequence=[fx.chat_json_body(ai)])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"
    assert res["match_status"] == "matched"

    ed = fx.db_edition(case)
    assert ed.info_status == "needs_review"
    assert ed.publish_date is None  # 未解决冲突字段不自动写入
    assert ed.title == "医学统计学" and ed.publisher == "人民卫生出版社"
    assert ed.edition_statement == "第8版" and fx.authors_of(case)
    assert ed.auto_filled is True
    assert "publish_date" not in {s["field"] for s in ed.sources_json}
    assert len(ed.sources_json) == 12
    conflict = [c for c in ed.conflicts_json if c["field"] == "publish_date"][0]
    assert {"2020-05", "2024-07"} <= set(conflict["values"])
    assert any("cppinfo" in u for u in conflict["sources"]) and any("pmphmall" in u for u in conflict["sources"])
    assert "publish_date" in ed.missing_fields_json
    job = fx.db_job(case)
    assert job.status == "needs_review"
    lr = fx.latest_result(case)
    assert lr.status == "needs_review"
    val = lr.validation_json
    assert "unresolved_conflict:publish_date" in val["needs_review_reasons"]
    assert val["core_missing"] == ["publish_date"]
    assert val["core_sources_ok"] is True and val["evidence_ok"] is True
    assert val["facts_written"] and "publish_date" not in val["facts_written"]
    assert all(d["field"] != "publish_date" for d in val["resolved_differences"])


def test_missing_core_fields_pending_info(tmp_path):
    case = fx.make_case(tmp_path)
    ai = fx.make_model_output()
    ai["book"]["publisher"] = None
    ai["book"]["publish_date"] = None
    ai["book"]["edition_statement"] = None
    ai["field_sources"] = [
        fs for fs in ai["field_sources"] if fs["field"] not in ("publisher", "publish_date", "edition_statement")
    ]
    server = fx.FakeServer(search_sequence=[fx.search_body(fx.fixture_search_results())], chat_sequence=[fx.chat_json_body(ai)])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "pending_info"
    assert res["match_status"] == "matched"

    ed = fx.db_edition(case)
    assert ed.info_status == "pending_info"
    assert ed.title == "医学统计学"
    # 服务端兜底：来源明确给出日期（同年择优）与版次（标题“第8版”）→ 自动补齐；publisher 无来源仍缺
    assert ed.publisher is None
    assert ed.publish_date == "2024-07"
    assert ed.edition_statement == "第8版"
    assert ed.auto_filled is True
    assert "publisher" in ed.missing_fields_json
    assert "publish_date" not in ed.missing_fields_json and "edition_statement" not in ed.missing_fields_json
    job = fx.db_job(case)
    assert job.status == "succeeded"
    lr = fx.latest_result(case)
    assert lr.status == "succeeded"
    val = lr.validation_json
    assert val["info_status"] == "pending_info"
    assert val["needs_review_reasons"] == []
    assert val["key_fields_missing"] == ["publisher"]
    assert val["key_fields_unsourced"] == []
    assert val["core_missing"] == ["publisher"]
    assert val["core_sources_ok"] is False
    assert val["evidence_ok"] is True


def test_publisher_value_without_source_is_not_written_and_needs_review(tmp_path):
    case = fx.make_case(tmp_path)
    ai = fx.make_model_output()
    ai["field_sources"] = [fs for fs in ai["field_sources"] if fs["field"] != "publisher"]
    server = fx.FakeServer(search_sequence=[fx.search_body(fx.fixture_search_results())], chat_sequence=[fx.chat_json_body(ai)])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"

    ed = fx.db_edition(case)
    assert ed.info_status == "needs_review"
    assert ed.publisher is None  # 无来源的关键字段不写
    assert ed.title == "医学统计学" and fx.authors_of(case)
    assert ed.auto_filled is True
    assert "publisher" not in {s["field"] for s in ed.sources_json}
    assert "publisher" in ed.missing_fields_json
    lr = fx.latest_result(case)
    assert lr.status == "needs_review"
    val = lr.validation_json
    assert val["key_fields_unsourced"] == ["publisher"]
    assert "key_field_unsourced:publisher" in val["needs_review_reasons"]
    assert val["core_sources_ok"] is False


# ---------------------------------------------------------------------------
# 非法 source_index / quote 校验失败
# ---------------------------------------------------------------------------
def test_invalid_source_index_dropped_and_needs_review(tmp_path):
    case = fx.make_case(tmp_path)
    ai = fx.make_model_output()
    for fs in ai["field_sources"]:
        if fs["field"] == "title":
            fs["source_index"] = 99
    ai["search_evidence"][-1]["source_index"] = 99
    server = fx.FakeServer(search_sequence=[fx.search_body(fx.fixture_search_results())], chat_sequence=[fx.chat_json_body(ai)])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"
    ed = fx.db_edition(case)
    assert ed.title is None  # 非法 source_index → 映射剔除，不采纳书名
    assert ed.publisher == "人民卫生出版社" and fx.authors_of(case)
    assert "title" in ed.missing_fields_json
    assert len(ed.search_evidence_json) == 5
    assert "title" not in {s["field"] for s in ed.sources_json}
    val = fx.latest_result(case).validation_json
    assert val["key_fields_unsourced"] == ["title"]
    assert any(w["code"] == "invalid_source_index" and w.get("field") == "title" for w in val["warnings"])
    assert any(w["code"] == "invalid_evidence_source" for w in val["warnings"])


def test_quote_and_value_failure_drops_title_and_needs_review(tmp_path):
    case = fx.make_case(tmp_path)
    ai = fx.make_model_output()
    ai["book"]["title"] = "内科学"
    for fs in ai["field_sources"]:
        if fs["field"] == "title":
            fs["quote"] = "书名： 内科学"
    server = fx.FakeServer(search_sequence=[fx.search_body(fx.fixture_search_results())], chat_sequence=[fx.chat_json_body(ai)])
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "needs_review" and res["info_status"] == "needs_review"
    ed = fx.db_edition(case)
    assert ed.title is None  # quote 与字段值都无法在来源中验证 → 不采纳
    assert ed.publisher == "人民卫生出版社"
    val = fx.latest_result(case).validation_json
    assert val["key_fields_unsourced"] == ["title"]
    assert any(
        w["code"] == "unverifiable_field_source" and w.get("field") == "title" for w in val["warnings"]
    )


# ---------------------------------------------------------------------------
# manual_fields 不被覆盖 / 分类与标签锁定
# ---------------------------------------------------------------------------
def test_manual_fields_not_overwritten_and_locks_respected(tmp_path):
    case = fx.make_case(
        tmp_path,
        edition_fields={"title": "我的人工书名", "publisher": "我的人工出版社", "description": "我的人工简介"},
        info_status="complete",
    )
    db = case.db
    edition = db.get(type(case.edition), case.edition.id)
    edition.manual_fields_json = ["title", "publisher", "tags", "category_l1", "category_l2", "set_name", "description"]
    root = db.scalar(select(Category).where(Category.name == "医院管理", Category.parent_id.is_(None)))
    assert root is not None
    edition.category_id = root.id
    manual_tag = Tag(name="人工标签", confirmed=True, source="manual")
    db.add(manual_tag)
    db.flush()
    db.add(EditionTag(edition_id=edition.id, tag_id=manual_tag.id))
    book_set = BookSet(name="人工套书")
    db.add(book_set)
    db.flush()
    edition.set_id = book_set.id
    edition.auto_filled = True
    db.commit()

    server = fx.FakeServer().default_ok()
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "complete"

    ed = fx.db_edition(case)
    # 人工字段完全保留（即使模型给出了不同值且来源可验证）
    assert ed.title == "我的人工书名"
    assert ed.publisher == "我的人工出版社"
    assert ed.description == "我的人工简介"
    assert fx.tags_of(case) == ["人工标签"]
    assert ed.category is not None and ed.category.name == "医院管理" and ed.category.parent is None
    assert ed.book_set is not None and ed.book_set.name == "人工套书"
    assert set(ed.manual_fields_json) == {
        "title", "publisher", "tags", "category_l1", "category_l2", "set_name", "description",
    }
    # 非人工字段照常写入（AI 事实确有写入；人工关键字段视为人工来源 → complete）
    assert ed.edition_statement == "第8版"
    assert ed.publish_date == "2024-07"  # 同年月份按来源优先级取 pmphmall
    assert ed.binding == "平装" and ed.pages == "204" and ed.price == "58.00"
    assert fx.authors_of(case) == [{"name": "李康", "role": "主编"}, {"name": "贺佳", "role": "主编"}]
    assert ed.auto_filled is True
    assert ed.info_status == "complete"
    # 人工字段不写入 AI 来源映射；标签/分类未被 AI 改写
    src_fields = {s["field"] for s in ed.sources_json}
    assert not ({"title", "publisher", "description", "set_name", "tags"} & src_fields)
    assert "authors" in src_fields
    cls = ed.classification_json
    assert cls["applied"]["category"] is None and cls["applied"]["category_locked"] is True
    assert cls["applied"]["tags"] == [] and cls["applied"]["tags_locked"] is True
    val = fx.latest_result(case).validation_json
    assert any(w["code"] == "manual_fields_skipped" for w in val["warnings"])
    skipped = [w for w in val["warnings"] if w["code"] == "manual_fields_skipped"][0]
    assert {"title", "publisher", "description", "set_name"} <= set(skipped["fields"])
    # 既有标签未被新建/修改
    tags_in_db = {t.name: t for t in db.scalars(select(Tag)).all()}
    assert tags_in_db["人工标签"].source == "manual"
    assert "医学统计" not in tags_in_db


# ---------------------------------------------------------------------------
# 封面失败不影响状态；字段清洗与类型容错
# ---------------------------------------------------------------------------
def test_cover_failure_does_not_affect_status(tmp_path):
    case = fx.make_case(tmp_path)
    server = fx.FakeServer().default_ok(with_cover=False)  # 页面请求默认 404 → 封面失败
    res = fx.run_worker(case, server, cover=True)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "complete"
    ed = fx.db_edition(case)
    assert ed.info_status == "complete"
    assert ed.cover_path is None and ed.cover_source_url is None
    assert "cover_url" in ed.missing_fields_json
    # 尝试了前 4 个来源页后放弃，且不因封面失败而降低资料状态
    assert len(server.page_requests) == 4
    lr = fx.latest_result(case)
    assert lr.status == "succeeded"
    val = lr.validation_json
    assert val["cover"]["downloaded"] is False
    assert val["cover"]["attempted_pages"] == 4
    assert any(w["code"] == "cover_fetch" for w in val["warnings"])
    assert val["info_status"] == "complete" and val["evidence_ok"] is True


def test_sanitization_type_coercion_and_ai_summary_prefix(tmp_path):
    case = fx.make_case(tmp_path)
    ai = fx.make_model_output()
    ai["book"]["title"] = "<script>alert(1)</script><b>医学统计学</b>"
    ai["book"]["publisher"] = "人民卫生出版社<script>x()</script>"
    ai["book"]["pages"] = 204
    ai["book"]["price"] = 58.0
    ai["book"]["publish_date"] = "2024年05月"
    ai["book"]["authors"] = ["李康", "贺佳"]
    ai["classification"]["ai_summary"] = "ai_generated：本书是统计学教材。<script>evil()</script>"
    ai["classification"]["tags"] = ["#医学统计", "医学统计", "数据治理", "A", "B", "C", "D", "E", "F", "G"]
    server = fx.FakeServer(search_sequence=[fx.search_body(fx.fixture_search_results())], chat_sequence=[fx.chat_json_body(ai)])
    res = fx.run_worker(case, server)[0]
    assert res["info_status"] == "complete"

    ed = fx.db_edition(case)
    assert ed.title == "医学统计学" and "<" not in ed.title and "script" not in ed.title
    assert ed.publisher == "人民卫生出版社"
    assert ed.pages == "204" and ed.price == "58.00"
    assert ed.publish_date == "2024-07"
    assert fx.authors_of(case) == [{"name": "李康", "role": "作者"}, {"name": "贺佳", "role": "作者"}]
    assert ed.ai_summary.startswith("（ai_generated）")
    assert ed.ai_summary.count("（ai_generated）") == 1
    assert "<script>" not in ed.ai_summary and "evil" not in ed.ai_summary
    tags = fx.tags_of(case)
    assert len(tags) == 8
    assert {"医学统计", "数据治理"} <= set(tags)
    assert "#" not in "".join(tags)


def test_fenced_json_response_is_tolerated(tmp_path):
    case = fx.make_case(tmp_path)
    ai = fx.make_model_output()
    fenced = "好的，结果如下：\n```json\n" + __import__("json").dumps(ai, ensure_ascii=False) + "\n```\n请核对。"
    server = fx.FakeServer(
        search_sequence=[fx.search_body(fx.fixture_search_results())],
        chat_sequence=[fx.chat_body(fenced)],
    )
    res = fx.run_worker(case, server)[0]
    assert res["status"] == "succeeded" and res["info_status"] == "complete"
    assert fx.db_edition(case).title == "医学统计学"
