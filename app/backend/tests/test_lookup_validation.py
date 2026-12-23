"""服务端校验/清洗纯函数测试（不访问网络、不访问数据库）。"""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import test_lookup_fixtures as fx  # noqa: E402
from app.services import source_validation as sv  # noqa: E402
from app.services.deepseek import AIResponseError, extract_json_object  # noqa: E402


def make_sources(raw: list[dict] | None = None) -> list[dict]:
    return sv.build_sources_from_pool(
        raw if raw is not None else fx.fixture_sources(),
        max_sources=6,
        max_content_chars=4000,
        diversify=True,
    )


def empty_existing(**overrides) -> dict:
    base = {
        "info_status": "querying",
        "manual_fields": [],
        "authors": [],
        "fields": {},
        "old_sources": [],
        "old_evidence": [],
        "old_conflicts": [],
        "old_candidates": [],
        "has_facts": False,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# JSON 抽取（围栏/杂文字容错）
# ---------------------------------------------------------------------------
def test_extract_json_object_tolerates_fences_and_noise():
    ai = fx.make_model_output()
    raw = json.dumps(ai, ensure_ascii=False)
    assert extract_json_object(raw)["isbn13"] == fx.ISBN
    # Markdown 围栏
    assert extract_json_object(f"```json\n{raw}\n```")["isbn13"] == fx.ISBN
    assert extract_json_object(f"```\n{raw}\n```")["isbn13"] == fx.ISBN
    # 前后解释文字
    assert extract_json_object(f"好的，以下是结果：\n{raw}\n以上，请核对。")["isbn13"] == fx.ISBN
    # 围栏 + 解释文字
    fenced = f"结果如下：\n```json\n{raw}\n```\n（完）"
    assert extract_json_object(fenced)["match_status"] == "matched"
    # 字符串内花括号不影响
    nested = json.dumps({"match_status": "not_found", "isbn13": fx.ISBN, "note": "a { b } c", "book": None})
    assert extract_json_object(f"prefix {nested} suffix")["note"] == "a { b } c"


def test_extract_json_object_rejects_non_object_and_garbage():
    assert extract_json_object("") is None
    assert extract_json_object(None) is None
    assert extract_json_object("[1, 2, 3]") is None
    assert extract_json_object('"just a string"') is None
    assert extract_json_object("not json at all") is None
    assert extract_json_object('{"unclosed": ') is None
    # 顶层不是对象，但内容里嵌了对象 → 允许抽取内层对象（由结构校验再判定）
    inner = extract_json_object('prefix {"match_status": "not_found"} suffix')
    assert inner == {"match_status": "not_found"}


# ---------------------------------------------------------------------------
# URL 规范化与身份
# ---------------------------------------------------------------------------
def test_url_normalization_and_identity():
    assert sv.normalize_source_url("http://book.cppinfo.cn/x#1") == "http://book.cppinfo.cn/x"
    assert sv.normalize_source_url("//img.cppinfo.cn/a.jpg") == "https://img.cppinfo.cn/a.jpg"
    assert sv.normalize_source_url("HTTPS://Example.COM:443/a/") == "https://example.com/a/"
    assert sv.normalize_source_url("ftp://example.com/a") is None
    assert sv.normalize_source_url("javascript:alert(1)") is None
    assert sv.normalize_source_url("http://user:pass@example.com/a") is None
    assert sv.normalize_source_url("") is None

    # 身份比较：fragment / 末尾斜杠等价；协议、www、参数顺序、query 不同则不等价
    a = "https://thep.com.tw/order/query_book.php?book_no=1671079&scopy=0#1"
    b = "https://thep.com.tw/order/query_book.php?book_no=1671079&scopy=0"
    assert sv.url_identity(a) == sv.url_identity(b)
    assert sv.url_identity("https://x.com/a/") == sv.url_identity("https://x.com/a")
    assert sv.url_identity("http://x.com/a") != sv.url_identity("https://x.com/a")
    assert sv.url_identity("https://www.x.com/a") != sv.url_identity("https://x.com/a")
    assert sv.url_identity("https://x.com/a?x=1&y=2") != sv.url_identity("https://x.com/a?y=2&x=1")
    assert sv.url_identity("https://x.com/a?x=1") != sv.url_identity("https://x.com/a")
    assert sv.url_identity("not a url") == ""

    # 模型给出的 URL 引用清理
    assert sv.clean_url_ref(" <https://example.com/a.jpg> ") == "https://example.com/a.jpg"
    assert sv.clean_url_ref("`https://example.com/a.jpg`。") == "https://example.com/a.jpg"


# ---------------------------------------------------------------------------
# ISBN 相关性过滤与来源构建
# ---------------------------------------------------------------------------
def test_is_relevant_result_and_filter():
    assert sv.is_relevant_result({"content": "ISBN：9787117363310"}, fx.ISBN, fx.ISBN10)
    assert sv.is_relevant_result({"title": "978-7-117-36331-0 医学统计学"}, fx.ISBN, fx.ISBN10)
    assert sv.is_relevant_result({"summary": "ISBN 7117363310"}, fx.ISBN, fx.ISBN10)
    assert not sv.is_relevant_result({"title": "Photoshop 2026", "content": "教程"}, fx.ISBN, fx.ISBN10)
    # 只在 URL 中出现 ISBN 不算（避免泛化来源）
    assert not sv.is_relevant_result({"url": "https://x.com/9787117363310", "title": "无关"}, fx.ISBN, fx.ISBN10)

    raw = fx.fixture_search_results()
    rel = sv.filter_relevant_results(raw, fx.ISBN, fx.ISBN10)
    assert len(rel) == 6
    assert [r["title"] for r in rel] == [s["title"] for s in fx.fixture_sources()]


def test_build_sources_filters_by_relevance_only_when_asked():
    raw = fx.fixture_search_results()
    all_sources = sv.build_sources_from_pool(raw, max_sources=10, diversify=False)  # 不按 ISBN 过滤
    assert len(all_sources) == 8
    rel_sources = sv.build_sources_from_pool(
        sv.filter_relevant_results(raw, fx.ISBN, fx.ISBN10), max_sources=6, diversify=True
    )
    assert len(rel_sources) == 6
    # 编号 1 起始；fragment 去掉；source_type 由服务端 classify_source 决定
    assert [s["index"] for s in rel_sources] == [1, 2, 3, 4, 5, 6]
    assert rel_sources[0]["url"] == "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"
    types = [s["source_type"] for s in rel_sources]
    assert types == [
        "authoritative_bibliography",  # cppinfo
        "publisher_official",  # pmphmall
        "authoritative_bibliography",  # aijiaocai
        "bookseller",  # dangdang
        "authoritative_bibliography",  # thep
        "authoritative_bibliography",  # yuntaigo
    ]


def test_build_sources_dedupes_and_prefers_diversity_and_caps_content():
    raw = fx.fixture_sources()
    # 同一 URL（仅 fragment 不同）重复 → 合并，保留更长正文 / 更高 rerank
    dup = copy.deepcopy(raw[0])
    dup["url"] = raw[0]["url"].split("#")[0] + "#another"
    dup["content"] = raw[0]["content"] + "\n补充内容"
    dup["rerank_score"] = 1.0
    merged = sv.build_sources_from_pool([raw[0], dup] + raw[1:], max_sources=6, diversify=True)
    assert len(merged) == 6
    assert sum(1 for s in merged if "cppinfo" in s["url"]) == 1
    first = [s for s in merged if "cppinfo" in s["url"]][0]
    assert "补充内容" in first["content"]
    assert first["rerank_score"] == raw[0]["rerank_score"]  # 取更高 rerank

    # 空正文/正文超长截断
    long_raw = copy.deepcopy(fx.SOURCE_CPPINFO)
    long_raw["content"] = "标" * 9000 + "ISBN 9787117363310"
    s = sv.build_sources_from_pool([long_raw], max_sources=1, max_content_chars=500)
    assert len(s[0]["content"]) == 500

    # 非法 URL 被丢弃；非 http 丢弃
    bad = [{"url": "javascript:alert(1)", "title": "x", "content": fx.ISBN}, {"url": "", "title": "y"}]
    assert sv.build_sources_from_pool(bad, max_sources=6) == []

    # 站点多样性：6 条来源来自 6 个不同站点 → 按 rerank 顺序全部保留
    srcs = sv.build_sources_from_pool(fx.fixture_sources(), max_sources=6, diversify=True)
    assert [s["rerank_score"] for s in srcs] == sorted([s["rerank_score"] for s in srcs], reverse=True)


def test_collect_web_tool_sources_from_server_tool_calls():
    calls = fx.make_web_tool_calls(fx.fixture_sources(), queries=['"9787117363310" 图书', "9787117363310 医学统计学"], include_page=True)
    collected = sv.collect_web_tool_sources(calls)
    assert collected["tool_call_count"] == 2  # search + open_page
    assert collected["open_page_count"] == 1
    assert collected["queries"] == ['"9787117363310" 图书', "9787117363310 医学统计学"]
    assert len(collected["raw_sources"]) == 7  # 6 search sources + 1 page（URL 去重前）
    # 仅收集 calls[].sources / calls[].page 中的真实 URL；忽略空/非法
    bad_calls = [
        {
            "calls": [
                {"type": "deepseek_web_search", "action": {"type": "search", "queries": ["q"]}, "sources": [{"url": "javascript:x"}, {"url": "http://book.cppinfo.cn/a#1", "title": "t"}]},
                {"type": "deepseek_web_search", "action": {"type": "open_page"}, "page": {"url": "ftp://x", "title": "bad"}},
            ]
        }
    ]
    c2 = sv.collect_web_tool_sources(bad_calls)
    assert len(c2["raw_sources"]) == 1 and c2["raw_sources"][0]["url"] == "http://book.cppinfo.cn/a"
    assert sv.collect_web_tool_sources(None)["raw_sources"] == []


# ---------------------------------------------------------------------------
# 字段清洗
# ---------------------------------------------------------------------------
def test_clean_text_removes_html_script_and_bounds_length():
    assert sv.clean_text("<script>alert(1)</script><b>医学统计学</b>") == "医学统计学"
    assert sv.clean_text("&lt;script&gt;evil()&lt;/script&gt;标题") == "标题"
    assert sv.clean_text("a<!-- comment -->b") == "a b"
    assert sv.clean_text("<style>.x{color:red}</style>正文") == "正文"
    assert sv.clean_text("未知") is None
    assert sv.clean_text("暂无资料") is None
    assert sv.clean_text("  ") is None
    assert sv.clean_text("x" * 600, max_len=500) == "x" * 500
    assert sv.clean_text("第一行\n\n\n\n第二行", multiline=True) == "第一行\n\n第二行"
    assert sv.clean_text("第一行\n第二行", multiline=False) == "第一行 第二行"
    assert sv.clean_text("<script>bad</script>", max_len=100) is None
    assert sv.clean_text(None) is None


def test_clean_book_types_and_field_rules():
    raw = {
        "title": "<script>alert(1)</script><b>医学统计学</b>",
        "subtitle": "供基础、临床、预防、口腔医学类专业用",
        "edition_statement": "第 8 版",
        "authors": ["李康", {"name": "贺佳", "role": "著者"}, {"name": "李康", "role": "作者"}, {"name": "李康", "role": "主编"}],
        "publisher": "出版社：人民卫生出版社",
        "publish_date": "2024年5月",
        "binding": "平装",
        "pages": 204,
        "price": 58.0,
        "language": "中文",
        "set_name": "丛书名：全国高等学校五年制本科临床医学专业第十轮规划教材",
        "volume_label": "第1册",
        "volume_index": "1",
        "volume_total": "3册",
        "cover_url": "http://evil.example.com/cover.jpg",
        "description": "内容简介：<p>在第7版《医学统计学》内容和风格的基础上，做一定的调整。</p><script>evil()</script>",
        "author_bio": "作者简介\n李康，教授，博士生导师。",
        "toc": ["第一章 绪论", {"level": 2, "title": "第一节 医学统计学的作用 1"}, {"title": "Tk資 乱码条目"}],
    }
    book = sv.clean_book(raw)
    assert book["title"] == "医学统计学"
    assert book["edition_statement"] == "第8版"
    assert book["authors"] == [
        {"name": "李康", "role": "作者"},
        {"name": "贺佳", "role": "作者"},
        {"name": "李康", "role": "主编"},
    ]
    assert book["publisher"] == "人民卫生出版社"
    assert book["publish_date"] == "2024-05"
    assert book["pages"] == "204"
    assert book["price"] == "58.00"
    assert book["language"] == "zh-CN"
    assert book["set_name"] == "全国高等学校五年制本科临床医学专业第十轮规划教材"
    assert book["volume_index"] == 1 and book["volume_total"] == 3
    assert book["cover_url"] is None  # 不采用模型封面地址
    assert book["description"] == "在第7版《医学统计学》内容和风格的基础上，做一定的调整。"
    assert book["author_bio"] == "李康，教授，博士生导师。"  # 开头“作者简介”标签被剥离，多行正文保留
    assert book["toc"] == [
        {"level": 1, "title": "第一章 绪论"},
        {"level": 2, "title": "第一节 医学统计学的作用"},
    ]

    # 缺省/异常类型：不抛异常，统一为 None
    empty = sv.clean_book({"title": 123, "authors": "不是列表？", "toc": "第一章 绪论", "pages": "abc", "price": "免费"})
    assert empty["title"] == "123"
    assert empty["authors"] is not None  # 单个字符串作者可接受
    assert empty["toc"] == [{"level": 1, "title": "第一章 绪论"}]
    assert empty["pages"] is None and empty["price"] is None
    assert sv.clean_book(None)["title"] is None
    assert sv.clean_book({"title": "未知"})["title"] is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2024年05月", "2024-05"),
        ("2024年5月", "2024-05"),
        ("202405", "2024-05"),
        ("2024-05", "2024-05"),
        ("2024/05/01", "2024-05-01"),
        ("2024年05月01日", "2024-05-01"),
        ("2024", "2024"),
        ("2024-13", None),
        ("2024年05月第1版", "2024-05"),
        ("不详", None),
        ("2024-05-32", None),
        (202405, "2024-05"),
    ],
)
def test_clean_publish_date_variants(raw, expected):
    assert sv.clean_publish_date(raw) == expected


def test_clean_pages_price_authors_toc_summary():
    assert sv.clean_pages("204页") == "204"
    assert sv.clean_pages(204) == "204"
    assert sv.clean_pages("约 204 页") == "204"
    assert sv.clean_pages("abc") is None
    assert sv.clean_pages(0) is None
    assert sv.clean_pages(999999) is None

    assert sv.clean_price("定价：￥58.00元") == "58.00"
    assert sv.clean_price("58") == "58.00"
    assert sv.clean_price(58.0) == "58.00"
    assert sv.clean_price("CNY 1,280.00") == "1280.00"
    assert sv.clean_price("NT$ 580") is None  # 台币不当作人民币定价
    assert sv.clean_price("US$ 12.99") is None
    assert sv.clean_price("免费") is None
    assert sv.clean_price(0) is None

    assert sv.clean_toc(["第一章 绪论", "Tk資 乱码", {"level": 9, "title": "第二章 定量数据的统计描述"}]) == [
        {"level": 1, "title": "第一章 绪论"},
        {"level": 4, "title": "第二章 定量数据的统计描述"},
    ]
    assert sv.clean_toc([]) is None
    assert sv.clean_toc("不是目录") == [{"level": 1, "title": "不是目录"}]  # 字符串容错为单条

    assert sv.clean_ai_summary("ai_generated：本书是统计学教材。") == "（ai_generated）本书是统计学教材。"
    assert sv.clean_ai_summary("（ai_generated）已有前缀") == "（ai_generated）已有前缀"
    assert sv.clean_ai_summary("<script>x</script>") is None
    assert sv.clean_ai_summary("") is None

    # 标签由 rules.normalize_tags 清洗（在 classification 中测试）；此处测作者角色归一
    assert sv.clean_authors([{"name": "李康", "role": "著者"}, {"name": "贺佳", "role": "编"}]) == [
        {"name": "李康", "role": "作者"},
        {"name": "贺佳", "role": "编者"},
    ]


# ---------------------------------------------------------------------------
# 结构校验
# ---------------------------------------------------------------------------
def test_validate_ai_structure_errors_are_retryable():
    with pytest.raises(AIResponseError) as exc:
        sv.validate_ai_structure([])
    assert exc.value.retryable is True and exc.value.code == "schema_error"

    with pytest.raises(AIResponseError):
        sv.validate_ai_structure({"match_status": "maybe", "isbn13": fx.ISBN, "book": {}})

    with pytest.raises(AIResponseError):
        sv.validate_ai_structure({"match_status": "matched", "isbn13": fx.ISBN})  # 缺 book

    with pytest.raises(AIResponseError):
        sv.validate_ai_structure({"match_status": "matched", "isbn13": fx.ISBN, "book": {}, "field_sources": {}})

    with pytest.raises(AIResponseError):
        sv.validate_ai_structure({"match_status": "matched", "isbn13": fx.ISBN, "book": {}, "search_evidence": "x"})

    # ambiguous / not_found 允许 book 缺失或 null
    sv.validate_ai_structure({"match_status": "ambiguous", "isbn13": fx.ISBN})
    sv.validate_ai_structure({"match_status": "not_found", "isbn13": fx.ISBN, "book": None})
    sv.validate_ai_structure(fx.make_model_output())


# ---------------------------------------------------------------------------
# evaluate_ai_result：成功基线
# ---------------------------------------------------------------------------
def test_evaluate_complete_baseline():
    sources = make_sources()
    ai = fx.make_model_output()
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())

    assert ev["info_status"] == "complete"
    assert ev["match_status"] == "matched"
    assert ev["isbn_mismatch"] is False
    assert ev["needs_review_reasons"] == []
    assert ev["core_missing"] == []
    assert ev["key_fields_sourced"] == {"title": "validated", "authors": "validated", "publisher": "validated"}
    assert ev["key_fields_unsourced"] == []
    assert ev["core_sources_ok"] is True
    assert ev["evidence_ok"] is True
    assert ev["warnings"] == []

    expected_fields = {
        "title", "edition_statement", "authors", "publisher", "publish_date", "binding",
        "pages", "price", "language", "set_name", "description", "author_bio", "toc",
    }
    assert set(ev["adopted_fields"].keys()) == expected_fields
    assert ev["adopted_fields"]["title"] == "医学统计学"
    assert ev["adopted_fields"]["pages"] == "204"
    assert ev["adopted_fields"]["price"] == "58.00"
    # 同年不同月（2024-05 vs 2024-07）不再算冲突：按来源优先级取（publisher_official pmphmall=2024-07）
    assert ev["adopted_fields"]["publish_date"] == "2024-07"
    assert ev["adopted_fields"]["authors"] == [{"name": "李康", "role": "主编"}, {"name": "贺佳", "role": "主编"}]
    assert len(ev["adopted_fields"]["toc"]) == 4

    # 来源映射：13 条有效；作者简介凭 quote（繁体原文）通过；书名/出版社等靠字段值通过
    assert len(ev["sources_json"]) == 13
    assert {s["field"] for s in ev["sources_json"]} == expected_fields
    by_field = ev["mappings_by_field"]
    assert by_field["title"]["verified_by"] == "value"
    assert by_field["title"]["quote"] == "书名： 医学统计学(第8版)"
    assert by_field["title"]["quote_ok"] is True
    assert by_field["author_bio"]["verified_by"] == "quote"  # 值（简体）非逐字，但 quote（繁体）在来源中
    assert by_field["toc"]["verified_by"] == "value"
    assert by_field["language"]["verified_by"] == "value"
    assert by_field["description"]["quote_ok"] is True
    # 同年月份差异由服务端按来源优先级解析：publish_date 取 pmphmall 的 2024-07
    assert by_field["publish_date"]["verified_by"] == "server_resolved"
    assert by_field["publish_date"]["source_index"] == 2
    assert by_field["publish_date"]["url"] == "https://www.pmphmall.com/gdsdetail/653097-331694"
    assert by_field["publish_date"]["value"] == "2024-07"

    # resolved_differences 审计：publish_date 已解决，不进入 conflicts
    assert ev["conflicts"] == []
    assert len(ev["resolved_differences"]) == 1
    rd = ev["resolved_differences"][0]
    assert rd["field"] == "publish_date"
    assert rd["chosen"] == "2024-07"
    assert rd["values"] == ["2024-05", "2024-07"]
    assert rd["chosen_source"] == "https://www.pmphmall.com/gdsdetail/653097-331694"
    assert rd["rule"] == "same_year_priority"
    assert ev["checks"]["resolved_differences_fields"] == ["publish_date"]

    # 每条来源映射都带 1..N 的 source_index 与真实 URL
    for m in ev["mappings"]:
        assert 1 <= m["source_index"] <= 6
        assert m["url"].startswith(("http://", "https://"))
        assert "#" not in m["url"]
    for s in ev["sources_json"]:
        assert s["url"].startswith(("http://", "https://"))
        assert s["source_type"] in {
            "publisher_official", "library_catalog", "authoritative_bibliography", "bookseller", "other_public",
        }
        assert s["retrieved_at"]
    pub_src = [s for s in ev["sources_json"] if s["field"] == "publish_date"][0]
    assert pub_src["url"] == "https://www.pmphmall.com/gdsdetail/653097-331694"
    assert pub_src["source_type"] == "publisher_official"
    assert pub_src["quote"] == "2024-07"

    # 证据来自真实来源（标题/类型/URL 均由服务端物化）
    assert len(ev["search_evidence"]) == 6
    assert ev["search_evidence"][0]["url"] == "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"
    assert ev["search_evidence"][0]["source_type"] == "authoritative_bibliography"
    assert ev["search_evidence"][0]["title"] == "医学统计学(第8版)"
    assert "title" in ev["search_evidence"][0]["supports"]

    cls = ev["classification"]
    assert cls["category_l1"] == "医学科研" and cls["category_l2"] == "医学统计"
    assert cls["tags"] == ["医学统计", "医学教材", "医院评审"]
    assert cls["ai_summary"].startswith("（ai_generated）")
    assert cls["warnings"] == []
    assert ev["conflicts"] == [] and ev["candidates"] == []


# ---------------------------------------------------------------------------
# ISBN 不一致 / ambiguous / not_found
# ---------------------------------------------------------------------------
def test_evaluate_isbn_mismatch_no_facts():
    err = "9787117363290"
    sources = make_sources()
    ai = fx.make_model_output()
    ai["isbn13"] = err
    ai["candidates"] = [
        {"isbn13": err, "title": "医学统计学", "publisher": "人民卫生出版社", "edition_statement": "第8版", "authors": ["李康"]}
    ]
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert ev["isbn_mismatch"] is True
    assert ev["isbn13"] == fx.ISBN  # 输入 ISBN 不变
    assert ev["model_isbn"] == err
    assert ev["match_status"] == "isbn_mismatch"
    assert ev["info_status"] == "needs_review"
    assert ev["adopted_fields"] == {}
    assert ev["sources_json"] == []
    assert "isbn_mismatch" in ev["needs_review_reasons"]
    assert any(r.startswith("model_isbn:") for r in ev["needs_review_reasons"])
    # 保留候选与来源供人工核对；候选须在真实来源中有依据（否则被剔除）
    assert ev["candidates"] == []
    # 候选 ISBN 在来源 1 正文中不出现 → 被剔除；若在来源中出现则保留
    raw = fx.fixture_sources()
    raw[0]["content"] += f"\n同系列第7版 ISBN：{err}"
    sources2 = make_sources(raw)
    ev2 = sv.evaluate_ai_result(ai=ai, sources=sources2, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert len(ev2["candidates"]) == 1
    assert ev2["candidates"][0]["isbn13"] == err
    assert ev2["candidates"][0]["authors"] == [{"name": "李康", "role": "作者"}]
    assert len(ev2["candidates"][0]["sources"]) >= 1
    # 证据仍保留真实来源（供人工核对），但事实不采纳
    assert len(ev2["search_evidence"]) == 6


def test_evaluate_ambiguous_candidates_and_conflicts():
    raw = fx.fixture_sources()
    raw[0]["content"] += "\n同系列第7版：医学统计学（第7版） ISBN 9787117363290"
    sources = make_sources(raw)
    ai = fx.make_model_output()
    ai["match_status"] = "ambiguous"
    ai["candidates"] = [
        {
            "isbn13": "9787117363290",
            "title": "医学统计学（第7版）",
            "publisher": "人民卫生出版社",
            "edition_statement": "第7版",
            "authors": [{"name": "李康", "role": "主编"}],
        },
        {"isbn13": fx.ISBN, "title": "医学统计学", "publisher": "人民卫生出版社"},  # 输入 ISBN 自身 → 过滤
        {"isbn13": "9780000000000", "title": "完全虚构的书", "publisher": "不存在出版社"},  # 无来源依据 → 剔除
    ]
    ai["conflicts"] = [{"field": "publish_date", "values": ["2024-05", "2024-07"], "source_indices": [1, 2]}]
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())

    assert ev["match_status"] == "ambiguous"
    assert ev["info_status"] == "needs_review"
    assert ev["adopted_fields"] == {}  # ambiguous 不自动填事实
    assert ev["sources_json"] == []
    assert "match_status_ambiguous" in ev["needs_review_reasons"]
    assert len(ev["candidates"]) == 1
    cand = ev["candidates"][0]
    assert cand["isbn13"] == "9787117363290"
    assert cand["title"] == "医学统计学（第7版）"
    assert cand["edition_statement"] == "第7版"
    assert cand["authors"] == [{"name": "李康", "role": "主编"}]
    assert cand["sources"] and "cppinfo" in cand["sources"][0]
    assert any(w["code"] == "candidate_unverified" for w in ev["warnings"])
    # 同年月份差异已归一为 resolved_differences，不再进入 conflicts；ambiguous 仍由 match_status 阻断
    assert ev["conflicts"] == []
    assert [d["field"] for d in ev["resolved_differences"]] == ["publish_date"]
    assert len(ev["search_evidence"]) == 6
    assert ev["evidence_ok"] is True


def test_evaluate_not_found_fresh_and_refresh():
    sources = make_sources()
    ai = {"match_status": "not_found", "isbn13": fx.ISBN, "book": None, "field_sources": [], "search_evidence": []}
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert ev["info_status"] == "not_found"
    assert ev["match_status"] == "not_found"
    assert ev["adopted_fields"] == {} and ev["sources_json"] == [] and ev["search_evidence"] == []
    assert ev["needs_review_reasons"] == []

    old_fields = {"title": "旧书名", "publisher": "旧出版社", "publish_date": "2020-01", "edition_statement": "第1版"}
    existing = empty_existing(
        info_status="complete",
        has_facts=True,
        fields=old_fields,
        old_sources=[{"field": "title", "url": "https://old.example.com/1", "source_type": "other_public", "retrieved_at": "2026-01-01T00:00:00Z", "quote": "旧书名"}],
        old_evidence=[{"url": "https://old.example.com/1", "title": "旧来源", "source_type": "other_public", "supports": ["title"]}],
    )
    ev2 = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=existing)
    assert ev2["info_status"] == "needs_review"
    assert ev2["needs_review_reasons"] == ["not_found_keep_old_facts"]
    assert ev2["match_status"] == "not_found"
    assert ev2["adopted_fields"] == {}
    assert ev2["key_fields_sourced"]["title"] == "retained_old_source"


# ---------------------------------------------------------------------------
# 冲突 / 缺项 / 关键来源
# ---------------------------------------------------------------------------
def test_evaluate_different_year_publish_date_still_conflicts():
    # 年份不同（2020 vs 2024）才是版本冲突：保留 conflicts、不写入 publish_date、needs_review
    raw = fx.fixture_sources()
    raw[0]["content"] = raw[0]["content"].replace("出版时间： 2024年05月", "出版时间： 2020年05月")
    sources = make_sources(raw)
    ai = fx.make_model_output()
    ai["book"]["publish_date"] = "2020-05"
    ai["conflicts"] = [{"field": "publish_date", "values": ["2020-05", "2024-07"], "source_indices": [1, 2]}]
    for fs in ai["field_sources"]:
        if fs["field"] == "publish_date":
            fs["quote"] = "出版时间： 2020年05月"
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())

    assert ev["info_status"] == "needs_review"
    assert ev["match_status"] == "matched"
    assert "publish_date" not in ev["adopted_fields"]
    assert ev["skipped_fields"]["publish_date"] == "unresolved_conflict"
    assert "publish_date" in ev["core_missing"]
    assert "publish_date" not in {s["field"] for s in ev["sources_json"]}
    assert ev["needs_review_reasons"] == ["unresolved_conflict:publish_date"]
    assert ev["core_sources_ok"] is True  # 关键三字段仍均有来源
    conflict = [c for c in ev["conflicts"] if c["field"] == "publish_date"][0]
    # 检出 2020-05（cppinfo）与 2024-05/2024-07（其余来源），年份不同 → 未解决
    assert {"2020-05", "2024-07"} <= set(conflict["values"])
    assert any("cppinfo" in u for u in conflict["sources"])
    assert any("pmphmall" in u for u in conflict["sources"])
    assert all(d["field"] != "publish_date" for d in ev["resolved_differences"])
    assert len(ev["adopted_fields"]) == 12  # 其余非冲突字段照常采纳


def test_evaluate_missing_core_fields_pending_info():
    sources = make_sources()
    ai = fx.make_model_output()
    ai["book"]["publish_date"] = None
    ai["book"]["edition_statement"] = None
    ai["book"]["publisher"] = None
    ai["field_sources"] = [
        fs for fs in ai["field_sources"] if fs["field"] not in ("publish_date", "edition_statement", "publisher")
    ]
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert ev["info_status"] == "pending_info"
    assert ev["needs_review_reasons"] == []
    assert ev["key_fields_missing"] == ["publisher"]
    assert ev["key_fields_unsourced"] == []
    # 服务端兜底：来源明确给出日期（同年择优）与版次（标题“第8版”）→ 自动补齐；publisher 无来源仍缺
    assert ev["core_missing"] == ["publisher"]
    assert ev["core_sources_ok"] is False
    assert ev["evidence_ok"] is True
    assert ev["adopted_fields"]["title"] == "医学统计学"
    assert ev["adopted_fields"]["publish_date"] == "2024-07"
    assert ev["adopted_fields"]["edition_statement"] == "第8版"
    assert "publisher" not in ev["adopted_fields"]
    # 只是模型没提供 → 属于核心缺项 pending_info，而不是关键来源不足 needs_review
    assert ev["info_status"] != "needs_review"


def test_evaluate_key_field_value_without_source_needs_review():
    sources = make_sources()
    ai = fx.make_model_output()
    ai["field_sources"] = [fs for fs in ai["field_sources"] if fs["field"] != "publisher"]
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert ev["info_status"] == "needs_review"
    assert "publisher" not in ev["adopted_fields"]  # 无来源不写
    assert ev["key_fields_unsourced"] == ["publisher"]
    assert "key_field_unsourced:publisher" in ev["needs_review_reasons"]
    assert ev["core_sources_ok"] is False
    assert "publisher" not in {s["field"] for s in ev["sources_json"]}
    assert ev["adopted_fields"]["title"] == "医学统计学"  # 其它已校验字段可写入
    assert any(w["code"] == "field_not_adopted" and w.get("field") == "publisher" for w in ev["warnings"])


def test_evaluate_authors_with_fabricated_member_needs_review():
    sources = make_sources()
    ai = fx.make_model_output()
    ai["book"]["authors"] = [{"name": "李康", "role": "主编"}, {"name": "张三", "role": "主编"}]
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    # 作者值仅部分在来源中 → 映射无法验证，且其他来源也无唯一匹配 → 剔除
    assert "authors" not in ev["adopted_fields"]
    assert ev["key_fields_unsourced"] == ["authors"]
    assert ev["info_status"] == "needs_review"
    assert ev["core_missing"] == ["authors"]


# ---------------------------------------------------------------------------
# 来源映射：非法 source_index、唯一改映射、quote/值校验
# ---------------------------------------------------------------------------
def test_invalid_source_index_and_remap_unique():
    sources = make_sources()

    # A) 非法 source_index → 剔除；证据里的非法 source_index 也剔除
    ai = fx.make_model_output()
    for fs in ai["field_sources"]:
        if fs["field"] == "title":
            fs["source_index"] = 99
    ai["search_evidence"][-1]["source_index"] = 99
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert "title" not in ev["adopted_fields"]
    assert ev["key_fields_unsourced"] == ["title"]
    assert ev["info_status"] == "needs_review"
    assert len(ev["search_evidence"]) == 5
    assert any(w["code"] == "invalid_source_index" and w.get("field") == "title" for w in ev["warnings"])
    assert any(w["code"] == "invalid_evidence_source" for w in ev["warnings"])

    # B) 唯一改映射：set_name 错标到来源 1；仅来源 3 含该值 → 自动改映射到来源 3
    ai2 = fx.make_model_output()
    for fs in ai2["field_sources"]:
        if fs["field"] == "set_name":
            fs["source_index"] = 1
    ev2 = sv.evaluate_ai_result(ai=ai2, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert ev2["adopted_fields"]["set_name"] == "全国高等学校五年制本科临床医学专业第十轮规划教材"
    m = ev2["mappings_by_field"]["set_name"]
    assert m["source_index"] == 3 and m["remapped"] is True and m["remap_from"] == 1
    assert m["url"] == "https://aijiaocai.com/textbook/details?textbook_id=9223234"
    assert any(w["code"] == "source_remapped" and w.get("field") == "set_name" for w in ev2["warnings"])
    assert ev2["info_status"] == "complete"

    # C) 多来源都可匹配（不唯一）→ 不改映射并剔除：binding“平装”在来源 4 与 6 都出现
    ai3 = fx.make_model_output()
    for fs in ai3["field_sources"]:
        if fs["field"] == "binding":
            fs["source_index"] = 2
            fs["quote"] = ""
    ev3 = sv.evaluate_ai_result(ai=ai3, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert "binding" not in ev3["adopted_fields"]
    assert any(
        w["code"] == "unverifiable_field_source" and w.get("field") == "binding" and w.get("remap_candidates") == 2
        for w in ev3["warnings"]
    )
    assert ev3["info_status"] == "complete"  # binding 是可选字段，不影响核心完整


def test_quote_verification_failure_drops_field():
    sources = make_sources()
    ai = fx.make_model_output()
    ai["book"]["title"] = "内科学"
    for fs in ai["field_sources"]:
        if fs["field"] == "title":
            fs["quote"] = "书名： 内科学"
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert "title" not in ev["adopted_fields"]
    assert ev["key_fields_unsourced"] == ["title"]
    assert ev["info_status"] == "needs_review"
    assert any(
        w["code"] == "unverifiable_field_source" and w.get("field") == "title" and w.get("reason") == "value_not_in_source"
        for w in ev["warnings"]
    )


def test_quote_or_value_rule_and_price_list_price_rule():
    sources = make_sources()

    # A) quote 不匹配，但字段值确实在来源中 → 采纳（值已验证），忽略不可信 quote
    ai = fx.make_model_output()
    for fs in ai["field_sources"]:
        if fs["field"] == "price":
            fs["quote"] = "定价： ￥ 99.00"
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert ev["adopted_fields"]["price"] == "58.00"
    m = ev["mappings_by_field"]["price"]
    assert m["verified_by"] == "value" and m["quote_ok"] is False and m["quote"] is None
    assert any(w["code"] == "quote_not_verified" and w.get("field") == "price" for w in ev["warnings"])
    assert ev["info_status"] == "complete"

    # B) 定价 quote 指向“售价”而非“定价/原价” → 即使数值在来源中也拒绝
    ai2 = fx.make_model_output()
    for fs in ai2["field_sources"]:
        if fs["field"] == "price":
            fs["quote"] = "售价： ￥ 58.00"
    ev2 = sv.evaluate_ai_result(ai=ai2, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert "price" not in ev2["adopted_fields"]
    assert any(
        w["code"] == "unverifiable_field_source" and w.get("field") == "price" and w.get("reason") == "price_quote_not_list_price"
        for w in ev2["warnings"]
    )
    assert ev2["info_status"] == "complete"  # price 可选

    # C) description：值非逐字（概括），但 quote 在来源中 → 凭 quote 通过，记录 verified_by=quote
    ai3 = fx.make_model_output()
    ai3["book"]["description"] = "本书是面向临床医学本科生的统计学教材。"
    ev3 = sv.evaluate_ai_result(ai=ai3, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert ev3["adopted_fields"]["description"] == "本书是面向临床医学本科生的统计学教材。"
    assert ev3["mappings_by_field"]["description"]["verified_by"] == "quote"
    assert ev3["info_status"] == "complete"


def test_toc_only_real_items_kept_and_incomplete_dropped():
    sources = make_sources()

    # A) 4 条里 2 条真实 → 覆盖率 50% → 仅保留真实条目
    ai = fx.make_model_output()
    ai["book"]["toc"] = [
        {"level": 1, "title": "第一章 绪论"},
        {"level": 2, "title": "第一节 医学统计学的作用"},
        {"level": 1, "title": "不存在的章节"},
        {"level": 1, "title": "另一个虚构章节"},
    ]
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert ev["adopted_fields"]["toc"] == [
        {"level": 1, "title": "第一章 绪论"},
        {"level": 2, "title": "第一节 医学统计学的作用"},
    ]
    assert any(w["code"] == "toc_items_dropped" and w.get("dropped") == 2 for w in ev["warnings"])
    assert ev["info_status"] == "complete"

    # B) 3 条里仅 1 条真实 → 严重不完整 → 整个 toc 不采纳
    ai2 = fx.make_model_output()
    ai2["book"]["toc"] = [
        {"level": 1, "title": "第一章 绪论"},
        {"level": 1, "title": "虚构章节甲"},
        {"level": 1, "title": "虚构章节乙"},
    ]
    ev2 = sv.evaluate_ai_result(ai=ai2, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    assert "toc" not in ev2["adopted_fields"]
    assert any(
        w["code"] == "unverifiable_field_source" and w.get("field") == "toc" and w.get("reason") == "toc_mostly_unverified"
        for w in ev2["warnings"]
    )
    assert ev2["info_status"] == "complete"  # toc 可选；核心字段齐全

    # C) 全部真实但映射写错来源 → 其它来源中唯一匹配（来源 6）→ 改映射
    ai3 = fx.make_model_output()
    for fs in ai3["field_sources"]:
        if fs["field"] == "toc":
            fs["source_index"] = 1
            fs["quote"] = "第一章 绪论"
    ev3 = sv.evaluate_ai_result(ai=ai3, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=empty_existing())
    m = ev3["mappings_by_field"]["toc"]
    assert m["source_index"] == 6 and m["remapped"] is True
    assert len(ev3["adopted_fields"]["toc"]) == 4


# ---------------------------------------------------------------------------
# manual_fields / 分类 / 冲突边界
# ---------------------------------------------------------------------------
def test_manual_key_fields_count_as_human_source():
    sources = make_sources()
    ai = fx.make_model_output()  # 模型给的书名/出版社与人工不同
    old_fields = {
        "title": "我的人工书名",
        "publisher": "我的人工出版社",
        "publish_date": None,
        "edition_statement": None,
    }
    existing = empty_existing(
        info_status="complete",
        manual_fields=["title", "publisher"],
        has_facts=True,
        fields=old_fields,
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=existing)
    assert "title" not in ev["adopted_fields"] and "publisher" not in ev["adopted_fields"]
    assert ev["key_fields_sourced"] == {"title": "manual", "authors": "validated", "publisher": "manual"}
    assert ev["core_missing"] == []
    assert ev["core_sources_ok"] is True
    assert ev["info_status"] == "complete"  # 人工字段视为已提供来源；其余核心字段由本次采纳
    assert ev["skipped_fields"]["title"] == "manual" and ev["skipped_fields"]["publisher"] == "manual"
    assert ev["facts_kept"] == ["title", "publisher"]
    assert "title" not in {s["field"] for s in ev["sources_json"]}
    assert "authors" in {s["field"] for s in ev["sources_json"]}


def test_manual_field_skips_adoption_even_when_model_matches():
    sources = make_sources()
    ai = fx.make_model_output()
    existing = empty_existing(
        info_status="complete",
        manual_fields=["title", "tags", "category_l1"],
        has_facts=True,
        fields={"title": "医学统计学", "publisher": "人民卫生出版社"},
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=existing)
    assert "title" not in ev["adopted_fields"]
    assert "publisher" in ev["adopted_fields"]  # 未锁定字段照常采纳
    assert ev["info_status"] == "complete"


def test_classification_validation_and_tag_normalization():
    cls = sv.clean_classification(
        {
            "category_l1": "医学",
            "category_l2": "医学统计学",
            "tags": ["#医学统计", "医学统计", "  临床教材 ", "x" * 25, "", None, "A", "B", "C", "D", "E", "F", "G", "H"],
            "ai_summary": "ai_generated：摘要内容",
        }
    )
    assert cls["category_l1"] is None and cls["category_l2"] is None
    assert cls["raw_category_l1"] == "医学"
    assert any(w["code"] == "category_l1_invalid" for w in cls["warnings"])
    assert len(cls["tags"]) <= 8
    assert cls["tags"][:2] == ["医学统计", "临床教材"]
    assert "x" * 25 not in cls["tags"]
    assert cls["ai_summary"].startswith("（ai_generated）")

    # 一级合法、二级不属于该一级（如“医学统计学”不在“医学科研”表内）→ 退化到一级
    cls2 = sv.clean_classification({"category_l1": "医学科研", "category_l2": "医学统计学", "tags": [], "ai_summary": None})
    assert cls2["category_l1"] == "医学科研" and cls2["category_l2"] is None
    assert any(w["code"] == "category_l2_invalid" for w in cls2["warnings"])

    cls3 = sv.clean_classification({"category_l1": "医学科研", "category_l2": "医学统计"})
    assert cls3["category_l1"] == "医学科研" and cls3["category_l2"] == "医学统计"
    assert cls3["warnings"] == []


def test_validate_conflicts_edge_cases():
    sources = make_sources()

    # 取值不足两个不同值 → 忽略
    r = sv.validate_conflicts(
        {"conflicts": [{"field": "publish_date", "values": ["2024-05", "2024-05"], "source_indices": [1, 2]}]},
        sources,
    )
    assert r["conflicts"] == []
    assert any(w["code"] == "conflict_needs_multiple_values" for w in r["warnings"])

    # 人工锁定的字段冲突视为已解决
    r2 = sv.validate_conflicts(
        {"conflicts": [{"field": "publish_date", "values": ["2024-05", "2024-07"], "source_indices": [1, 2]}]},
        sources,
        manual_fields={"publish_date"},
    )
    assert r2["conflicts"] == []
    assert any(w["code"] == "conflict_resolved_by_manual" for w in r2["warnings"])

    # 非法 source_index + 未知字段
    r3 = sv.validate_conflicts(
        {
            "conflicts": [
                {"field": "publish_date", "values": ["2024-05", "2024-07"], "source_indices": [99]},
                {"field": "unknown_field", "values": ["a", "b"], "source_indices": [1]},
            ]
        },
        sources,
    )
    assert len(r3["conflicts"]) == 1
    assert r3["conflicts"][0]["field"] == "publish_date"
    assert r3["conflicts"][0]["sources"] == []  # 无真实来源映射，但仍保留冲突并强制待核对
    assert any(w["code"] == "invalid_conflict_source_index" for w in r3["warnings"])
    assert any(w["code"] == "conflict_without_valid_sources" for w in r3["warnings"])
    assert any(w["code"] == "unknown_conflict_field" for w in r3["warnings"])

    # 用真实 URL 提供冲突来源（兼容旧格式）→ 映射为真实来源 URL；被改写的 URL 不采信
    real = "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"
    r4 = sv.validate_conflicts(
        {
            "conflicts": [
                {
                    "field": "publish_date",
                    "values": ["2024-05", "2024-07"],
                    "sources": [real, "https://www.cppinfo.cn/"],
                }
            ]
        },
        sources,
    )
    assert r4["conflicts"][0]["sources"] == [real]
    assert any(w["code"] == "untrusted_conflict_source_url" for w in r4["warnings"])


# ---------------------------------------------------------------------------
# web_tools URL 校验
# ---------------------------------------------------------------------------
def test_web_tools_url_matching_and_rewrite_rejection():
    calls = fx.make_web_tool_calls(fx.fixture_sources(), queries=['"9787117363310" 图书'], include_page=True, rich_snippets=True)
    collected = sv.collect_web_tool_sources(calls)
    sources = sv.build_sources_from_pool(
        collected["raw_sources"], max_sources=60, max_content_chars=4000, diversify=False
    )
    assert len(sources) == 6
    assert sources[0]["url"] == "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874"

    # 真实 URL（含/不含 #1 片段）→ 全部通过 → complete
    ai_real = fx.make_web_model_output(rewrite_urls=False)
    ev = sv.evaluate_ai_result(
        ai=ai_real, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, mode="web_tools", existing=empty_existing()
    )
    assert ev["info_status"] == "complete"
    assert ev["match_status"] == "matched"
    assert ev["adopted_fields"]["title"] == "医学统计学"
    assert ev["core_sources_ok"] is True and ev["evidence_ok"] is True
    assert len(ev["sources_json"]) == 13
    assert len(ev["search_evidence"]) == 6
    assert all(s["url"] in {x["url"] for x in sources} for s in ev["sources_json"])

    # 模型改写 URL → field_sources / search_evidence 全部不可信 → 不采纳事实 → needs_review
    ai_bad = fx.make_web_model_output(rewrite_urls=True)
    ev_bad = sv.evaluate_ai_result(
        ai=ai_bad, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, mode="web_tools", existing=empty_existing()
    )
    assert ev_bad["match_status"] == "matched"
    assert ev_bad["info_status"] == "needs_review"
    assert ev_bad["adopted_fields"] == {}
    assert ev_bad["sources_json"] == []
    assert ev_bad["search_evidence"] == []
    assert ev_bad["evidence_ok"] is False
    assert ev_bad["key_fields_unsourced"] == ["title", "authors", "publisher"]
    assert any(w["code"] == "untrusted_source_url" for w in ev_bad["warnings"])
    assert any(w["code"] == "untrusted_evidence_url" for w in ev_bad["warnings"])
    assert "no_search_evidence" in ev_bad["needs_review_reasons"]

    # 无真实工具来源（无 server_tool_calls / 收集不到来源）→ 即使模型说 matched/not_found 也 needs_review
    ev_no = sv.evaluate_ai_result(
        ai=fx.make_model_output(), sources=[], isbn13=fx.ISBN, isbn10=fx.ISBN10, mode="web_tools", existing=empty_existing()
    )
    assert ev_no["info_status"] == "needs_review"
    assert ev_no["adopted_fields"] == {}
    assert "no_real_tool_evidence" in ev_no["needs_review_reasons"]

    ev_nf = sv.evaluate_ai_result(
        ai={"match_status": "not_found", "isbn13": fx.ISBN, "book": None},
        sources=[],
        isbn13=fx.ISBN,
        isbn10=fx.ISBN10,
        mode="web_tools",
        existing=empty_existing(),
    )
    assert ev_nf["info_status"] == "needs_review"
    assert "no_real_tool_evidence" in ev_nf["needs_review_reasons"]

    # search_api 模式下不接受用 URL 代替 source_index（严格按契约）
    ai_url_only = fx.make_web_model_output(rewrite_urls=False)
    ev_sa = sv.evaluate_ai_result(
        ai=ai_url_only, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, mode="search_api", existing=empty_existing()
    )
    assert ev_sa["adopted_fields"] == {}
    assert ev_sa["info_status"] == "needs_review"
    assert any(w["code"] == "invalid_source_index" for w in ev_sa["warnings"])
