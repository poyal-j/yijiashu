"""task-3 校准测试：两段检索后的冲突语义、来源噪声过滤与字段归一化（纯函数/离线）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import test_lookup_fixtures as fx  # noqa: E402
from app.services import source_validation as sv  # noqa: E402
from app.services.deepseek import AIResponseError  # noqa: E402


def _sources(raw: list[dict], *, max_sources: int = 8) -> list[dict]:
    return sv.build_sources_from_pool(
        raw, max_sources=max_sources, max_content_chars=4000, diversify=False, prefer_quality=True
    )


def _empty_existing(**overrides) -> dict:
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


def _minimal_model(
    *,
    isbn: str,
    title: str,
    authors: list[dict],
    publisher: str,
    publish_date: str | None,
    edition: str | None = None,
    binding: str | None = None,
    pages: str | None = None,
    price: str | None = None,
    field_sources: list[dict],
    conflicts: list[dict] | None = None,
    evidence: list[dict] | None = None,
) -> dict:
    return {
        "match_status": "matched",
        "isbn13": isbn,
        "confidence": 0.9,
        "candidates": [],
        "book": {
            "title": title,
            "subtitle": None,
            "original_title": None,
            "edition_statement": edition,
            "authors": authors,
            "publisher": publisher,
            "publish_date": publish_date,
            "binding": binding,
            "pages": pages,
            "price": price,
            "language": "zh-CN",
            "set_name": None,
            "volume_label": None,
            "volume_index": None,
            "volume_total": None,
            "cover_url": None,
            "description": None,
            "author_bio": None,
            "toc": None,
        },
        "classification": {"category_l1": "医院管理", "category_l2": "医院运营", "tags": ["医院管理"], "ai_summary": "（ai_generated）测试摘要"},
        "missing_fields": [],
        "conflicts": conflicts or [],
        "field_sources": field_sources,
        "search_evidence": evidence or [{"source_index": 1, "supports": ["title"]}],
    }


# ---------------------------------------------------------------------------
# 归一化助手
# ---------------------------------------------------------------------------
def test_normalize_helpers():
    # 装帧同义归一
    assert sv.normalize_binding("平装-胶订") == "平装"
    assert sv.normalize_binding("胶订平装") == "平装"
    assert sv.normalize_binding("平装胶订") == "平装"
    assert sv.normalize_binding("平装") == "平装"
    assert sv.normalize_binding("硬精装") == "精装"
    assert sv.normalize_binding("精装") == "精装"
    assert sv.normalize_binding("暂无") is None

    # 版次归一：只接受明示写法；印次/正文不算
    assert sv.normalize_edition("版次：1") == "第1版"
    assert sv.normalize_edition("1") == "第1版"
    assert sv.normalize_edition("第 1 版") == "第1版"
    assert sv.normalize_edition("第2版") == "第2版"
    assert sv.normalize_edition("印次：2") is None or sv.normalize_edition("印次：2") == "印次：2"
    assert sv.clean_edition_statement("1") == "第1版"
    assert sv.clean_edition_statement("版次：2") == "第2版"
    # 轮次/届次/印次不是版次：绝不能把“第十轮规划教材”转成“第10版”
    assert sv.normalize_edition("第十轮规划教材") is None
    assert sv.normalize_edition("第10轮") is None
    assert sv.normalize_edition("第2次印刷") is None
    assert sv.normalize_edition("印次：2") is None
    assert sv.clean_edition_statement("第十轮规划教材") is None
    assert sv.clean_edition_statement("印次：2") is None
    assert sv.clean_edition_statement("第8版（第十轮规划教材）") == "第8版"
    assert sv._detect_field(
        {"title": "【第十轮临床教材】医学统计学", "content": "第十轮规划教材\n第10轮\n第3届\n第2次印刷\n印次：2"}, "edition_statement"
    ) == []

    # 作者解析：占位/括号角色/多作者/结尾独立角色词（“编”绝不能当人名）
    assert sv.parse_author_value("李康,贺佳 编") == [
        {"name": "李康", "role": "编者"},
        {"name": "贺佳", "role": "编者"},
    ]
    assert sv.parse_author_value("易利华主编") == [{"name": "易利华", "role": "主编"}]
    assert sv.parse_author_value("刘庭芳,马丽平 编") == [
        {"name": "刘庭芳", "role": "编者"},
        {"name": "马丽平", "role": "编者"},
    ]
    assert sv.parse_author_value("李为民（编）") == [{"name": "李为民", "role": "编者"}]
    assert all(a["name"] != "编" for a in sv.parse_author_value("李康 贺佳 编"))
    assert sv.parse_author_value("李为民（主编）") == [{"name": "李为民", "role": "主编"}]
    assert sv.parse_author_value("暂无著") == []
    assert sv.parse_author_value("暂无") == []
    assert sv.parse_author_value("毛瑛、高广颖、周尚成") == [
        {"name": "毛瑛", "role": "作者"},
        {"name": "高广颖", "role": "作者"},
        {"name": "周尚成", "role": "作者"},
    ]
    assert sv.parse_author_value("张三 主编") == [{"name": "张三", "role": "主编"}]
    assert sv.parse_author_value("李康,贺佳") == [{"name": "李康", "role": "作者"}, {"name": "贺佳", "role": "作者"}]

    # 标题核心/丛书拆分/营销词/版次标记
    info = sv.normalize_title_core("全国县级医院系列实用手册·院长手册")
    assert info["core"] == "院长手册" and info["series"] == "全国县级医院系列实用手册"
    info2 = sv.normalize_title_core("全国县级医院系列实用手册——医院院长手册")
    assert info2["core"] == "医院院长手册" and info2["series"] == "全国县级医院系列实用手册"
    assert sv.normalize_title_core("医院院长手册（第8版）")["core"] == "医院院长手册"
    assert sv.normalize_title_core("正版医学统计学(第8版)")["core"] == "医学统计学"
    assert sv.normalize_title_core("医学统计学")["core"] == "医学统计学"


# ---------------------------------------------------------------------------
# 噪声过滤
# ---------------------------------------------------------------------------
def test_noise_filter_rules_and_relax():
    isbn = fx.ISBN
    raw = [
        {"title": "医学统计学(第8版)", "url": "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874", "content": isbn},
        {"title": "医院评审与认证_网上馆配会", "url": "http://www.wsgph.com/bookshow.asp?id=2472070", "content": isbn},
        {"title": "医学统计学(第8版) - 图书详情", "url": "https://book.cnki.net/book/9787117363310", "content": isbn},
        {"title": "评《医学统计学》", "url": "https://kns.cnki.net/kcms/detail/9787117363310.html", "content": isbn},
        {"title": "医学统计学教学大纲", "url": "https://jwc.sanyau.edu.cn/upload/9787117363310.pdf", "content": isbn},
        {"title": "R1书目索引__中图法目录索引", "url": "http://hbzx.tsxcfw.com/clcbooks.asp?id=252&Page=172", "content": isbn},
        {"title": "教材选用公示", "url": "https://jwc.gxmu.edu.cn/info/9787117363310.htm", "content": isbn},
        {"title": "医学统计学 综述", "url": "https://www.wanfangdata.com.cn/periodical/9787117363310", "content": isbn},
        # 京东推荐位/二手书合集：标题是另一本书（另一 ISBN），正文顺带提到当前 ISBN → 必须排除
        {
            "title": "【用过的书】内科学第十版 第10版 葛均波 9787117365710 医学统计学",
            "url": "https://item.m.jd.com/product/10199327896878.html",
            "content": isbn + " 医学统计学 内科学第十版",
        },
        # 标题同时出现当前 ISBN 与另一 ISBN（搭配购买/推荐位）→ 仍属于噪声
        {
            "title": "内科学第十版 第10版 9787117365710 医学统计学 9787117363310",
            "url": "https://item.m.jd.com/product/10199327896879.html",
            "content": isbn + " 内科学第十版 第10版",
        },
        # 教务处课程教材清单（download.jsp 下载页）→ 噪声
        {
            "title": "专业 学期 序号 课程名称 教材信息",
            "url": "https://cj.xjtudlc.com/system/_content/download.jsp?urltype=news.DownloadAttachUrl",
            "content": isbn + " 课程名称 教材信息",
        },
    ]
    info = sv.filter_noise_results(raw, isbn13=isbn)
    kept_urls = [r["url"] for r in info["kept"]]
    assert kept_urls == [
        "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874",
        "http://www.wsgph.com/bookshow.asp?id=2472070",
        "https://book.cnki.net/book/9787117363310",
    ]
    reasons = {r["url"]: reason for r, reason in info["dropped"]}
    assert "cnki" in reasons["https://kns.cnki.net/kcms/detail/9787117363310.html"]
    assert "sanyau" in reasons["https://jwc.sanyau.edu.cn/upload/9787117363310.pdf"] or "pdf" in reasons["https://jwc.sanyau.edu.cn/upload/9787117363310.pdf"]
    assert "clcbooks" in reasons["http://hbzx.tsxcfw.com/clcbooks.asp?id=252&Page=172"]
    assert "gxmu" in reasons["https://jwc.gxmu.edu.cn/info/9787117363310.htm"] or "course" in reasons["https://jwc.gxmu.edu.cn/info/9787117363310.htm"]
    assert "wanfang" in reasons["https://www.wanfangdata.com.cn/periodical/9787117363310"]
    assert reasons["https://item.m.jd.com/product/10199327896878.html"] == "other_isbn_in_title"
    assert reasons["https://item.m.jd.com/product/10199327896879.html"] == "other_isbn_in_title"
    assert "download" in reasons["https://cj.xjtudlc.com/system/_content/download.jsp?urltype=news.DownloadAttachUrl"]
    assert info["relaxed"] is False

    # 合法来源不足 3 条 → 放宽保留低优先级源（kept 至少 3 条）
    relaxed = sv.filter_noise_results(
        [
            {"title": "医学统计学(第8版)", "url": "http://book.cppinfo.cn/a", "content": isbn},
            {"title": "评《医学统计学》", "url": "https://kns.cnki.net/x", "content": isbn},
            {"title": "教学大纲", "url": "https://jwc.sanyau.edu.cn/x.pdf", "content": isbn},
        ],
        isbn13=isbn,
    )
    assert relaxed["relaxed"] is True
    assert len(relaxed["kept"]) == 3

    # 与 ISBN 无关的结果不会进入 kept
    unrelated = sv.filter_noise_results(
        [{"title": "Photoshop 2026", "url": "https://item.winxuan.com/1", "content": "教程"}], isbn13=isbn
    )
    assert unrelated["kept"] == []


# ---------------------------------------------------------------------------
# 全链路归一：标题丛书/作者超集/同年月份/装帧/页数/定价/版次
# ---------------------------------------------------------------------------
def test_conflict_calibration_title_authors_date_binding_pages_price_edition():
    isbn = "9787117221627"
    raw = [
        {
            "title": "医院院长手册",
            "url": "http://book.cppinfo.cn/Encyclopedias/home/index?id=999001#1",
            "site_name": "cppinfo.cn",
            "authority": 4,
            "rerank_score": 2.0,
            "content": (
                "书名： 医院院长手册\n作者： 张三\n出版社： 人民卫生出版社\n出版时间： 2016年03月\n"
                "定价： 96.00\n装帧： 平装-胶订\n页数： 428\nISBN： 9787117221627\n版次： 1\n"
            ),
        },
        {
            "title": "全国县级医院系列实用手册·院长手册",
            "url": "https://www.pmphmall.com/gdsdetail/111-222#1",
            "site_name": "Pmphmall",
            "authority": 3,
            "rerank_score": 1.8,
            "content": (
                "全国县级医院系列实用手册·院长手册\n作者： 张三 主编\n出版社： 人民卫生出版社有限责任公司\n"
                "出版时间： 2016-04\n定价： 98.00\n装帧： 平装\n页数： 448\nISBN： 9787117221627\n"
                "版次： 1\n语种： 中文\n"
            ),
        },
        {
            "title": "医院院长手册（全国县级医院系列实用手册）",
            "url": "https://www.302edu.com/book/9787117221627#1",
            "site_name": "302edu",
            "authority": 3,
            "rerank_score": 1.5,
            "content": (
                "书名：医院院长手册\n丛书：全国县级医院系列实用手册\n作者：张三、李四、王五\n"
                "出版社：人民卫生出版社\n出版时间：2016-03\n页数：448\n定价：98.00\n装帧：平装\n"
                "ISBN：9787117221627\n版次：1\n"
            ),
        },
    ]
    sources = _sources(raw)
    assert [s["index"] for s in sources] == [1, 2, 3]
    assert sources[0]["source_type"] == "authoritative_bibliography"
    assert sources[1]["source_type"] == "publisher_official"
    assert sources[2]["source_type"] == "other_public"

    ai = _minimal_model(
        isbn=isbn,
        title="医院院长手册",
        authors=[{"name": "张三", "role": "主编"}],
        publisher="人民卫生出版社",
        publish_date="2016-03",
        edition=None,
        binding="平装-胶订",
        pages="428",
        price="96.00",
        field_sources=[
            {"field": "title", "source_index": 1, "quote": "书名： 医院院长手册"},
            {"field": "authors", "source_index": 1, "quote": "作者： 张三"},
            {"field": "publisher", "source_index": 1, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2016年03月"},
            {"field": "binding", "source_index": 1, "quote": "装帧： 平装-胶订"},
            {"field": "pages", "source_index": 1, "quote": "页数： 428"},
            {"field": "price", "source_index": 1, "quote": "定价： 96.00"},
            {"field": "language", "source_index": 2, "quote": "中文"},
        ],
        conflicts=[
            {"field": "title", "values": ["医院院长手册", "全国县级医院系列实用手册·院长手册"], "source_indices": [1, 2]},
            {"field": "authors", "values": ["张三", "张三、李四、王五"], "source_indices": [1, 3]},
            {"field": "publisher", "values": ["人民卫生出版社", "人民卫生出版社有限责任公司"], "source_indices": [1, 2]},
            {"field": "publish_date", "values": ["2016-03", "2016-04"], "source_indices": [1, 2]},
            {"field": "binding", "values": ["平装-胶订", "平装"], "source_indices": [1, 2]},
            {"field": "pages", "values": ["428", "448"], "source_indices": [1, 3]},
            {"field": "price", "values": ["96.00", "98.00"], "source_indices": [1, 2]},
            {"field": "edition_statement", "values": ["1", "第1版"], "source_indices": [1, 2]},
        ],
        evidence=[
            {"source_index": 1, "supports": ["title", "authors", "publisher", "publish_date", "price"]},
            {"source_index": 2, "supports": ["publish_date", "binding", "pages", "price", "language"]},
            {"source_index": 3, "supports": ["title", "authors", "pages"]},
        ],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())

    assert ev["info_status"] == "complete", ev["needs_review_reasons"]
    assert ev["conflicts"] == []  # 全部为可归一化差异，不进入 conflicts
    assert ev["needs_review_reasons"] == []
    assert ev["core_sources_ok"] is True and ev["evidence_ok"] is True

    # 标题取核心书名；从冲突值中提取丛书名写入 set_name
    assert ev["adopted_fields"]["title"] == "医院院长手册"
    assert ev["adopted_fields"]["set_name"] == "全国县级医院系列实用手册"
    # 作者取超集；保留模型给出的角色，其余默认“作者”
    assert ev["adopted_fields"]["authors"] == [
        {"name": "张三", "role": "主编"},
        {"name": "李四", "role": "作者"},
        {"name": "王五", "role": "作者"},
    ]
    # 出版社仅公司后缀差异 → 归一；同年月份按优先级取 2016-04（pmphmall）
    assert ev["adopted_fields"]["publisher"] == "人民卫生出版社"
    assert ev["adopted_fields"]["publish_date"] == "2016-04"
    # 装帧同义归一；页数/定价按来源优先级（pmphmall rank0 的 448 / 98.00）
    assert ev["adopted_fields"]["binding"] == "平装"
    assert ev["adopted_fields"]["pages"] == "448"
    assert ev["adopted_fields"]["price"] == "98.00"
    # 版次：来源明示“版次：1”→ 第1版（不是印次/正文推断）
    assert ev["adopted_fields"]["edition_statement"] == "第1版"
    assert ev["adopted_fields"]["language"] == "zh-CN"

    rd_fields = {d["field"] for d in ev["resolved_differences"]}
    assert {
        "title", "authors", "publisher", "publish_date", "binding", "pages", "price", "edition_statement",
    } <= rd_fields
    rd = {d["field"]: d for d in ev["resolved_differences"]}
    assert rd["publish_date"]["chosen"] == "2016-04" and rd["publish_date"]["rule"] == "same_year_priority"
    assert rd["publish_date"]["chosen_source"] == "https://www.pmphmall.com/gdsdetail/111-222"
    assert rd["binding"]["chosen"] == "平装" and rd["binding"]["rule"] == "binding_synonym"
    assert rd["pages"]["chosen"] == "448" and rd["pages"]["rule"] == "priority"
    assert rd["price"]["chosen"] == "98.00"
    assert rd["edition_statement"]["chosen"] == "第1版"
    assert rd["title"]["chosen"] == "医院院长手册"
    assert rd["authors"]["chosen"] == ["张三", "李四", "王五"]
    assert rd["publisher"]["chosen"] == "人民卫生出版社"
    # 所有来源映射仍指向真实来源 URL
    real_urls = {s["url"] for s in sources}
    for s in ev["sources_json"]:
        assert s["url"] in real_urls
        assert s["source_type"] in {"publisher_official", "authoritative_bibliography", "other_public"}
    src_fields = {s["field"] for s in ev["sources_json"]}
    assert {"title", "authors", "publisher", "publish_date", "binding", "pages", "price", "edition_statement", "set_name"} <= src_fields
    # 关键字段均有已验证来源
    assert ev["key_fields_sourced"] == {"title": "validated", "authors": "validated", "publisher": "validated"}
    # 服务端解析的映射标记
    assert ev["mappings_by_field"]["publish_date"]["verified_by"] == "server_resolved"
    assert ev["mappings_by_field"]["pages"]["verified_by"] == "server_resolved"
    assert ev["mappings_by_field"]["authors"]["url"] == "https://www.302edu.com/book/9787117221627"
    assert ev["checks"]["resolved_differences_count"] == len(ev["resolved_differences"])


# ---------------------------------------------------------------------------
# 占位作者 + 缺版次 → pending_info（不再因作者占位 needs_review）
# ---------------------------------------------------------------------------
def test_author_placeholder_ignored_and_missing_edition_is_pending_info():
    isbn = "9787567919365"
    raw = [
        {
            "title": "医院评审与认证",
            "url": "https://www.thep.com.tw/order/query_book.php?book_no=1#1",
            "site_name": "台灣高等教育出版社",
            "rerank_score": 2.0,
            "content": (
                "书名： 医院评审与认证\n作者： 李为民（主编）\n出版社： 中国协和医科大学出版社\n"
                "出版时间： 2022年07月\n定价： 87.00\n装帧： 平装\n页数： 298\nISBN： 9787567919365\n"
            ),
        },
        {
            "title": "医院评审与认证",
            "url": "https://product.dangdang.com/12400075355.html#1",
            "site_name": "当当网",
            "rerank_score": 1.8,
            "content": (
                "医院评审与认证 刘庭芳；马丽平\n作者：暂无著\n出版社：中国协和医科大学出版社\n出版时间：2022-07\n"
                "ISBN：9787567919365\n包 装：平装\n页数：298\n"
            ),
        },
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=isbn,
        title="医院评审与认证",
        authors=[{"name": "李为民", "role": "主编"}],
        publisher="中国协和医科大学出版社",
        publish_date="2022-07",
        edition=None,
        binding="平装",
        pages="298",
        price="87.00",
        field_sources=[
            {"field": "title", "source_index": 1, "quote": "书名： 医院评审与认证"},
            {"field": "authors", "source_index": 1, "quote": "作者： 李为民（主编）"},
            {"field": "publisher", "source_index": 1, "quote": "出版社： 中国协和医科大学出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2022年07月"},
            {"field": "binding", "source_index": 1, "quote": "装帧： 平装"},
            {"field": "pages", "source_index": 1, "quote": "页数： 298"},
            {"field": "price", "source_index": 1, "quote": "定价： 87.00"},
        ],
        conflicts=[{"field": "authors", "values": ["李为民（主编）", "暂无著"], "source_indices": [1, 2]}],
        evidence=[{"source_index": 1, "supports": ["title", "authors", "publisher"]}, {"source_index": 2, "supports": ["publisher"]}],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())
    assert ev["info_status"] == "pending_info"  # 只缺版次
    assert ev["needs_review_reasons"] == []
    assert ev["conflicts"] == []
    assert ev["adopted_fields"]["authors"] == [{"name": "李为民", "role": "主编"}]
    assert ev["key_fields_sourced"] == {"title": "validated", "authors": "validated", "publisher": "validated"}
    assert ev["core_missing"] == ["edition_statement"]
    assert "edition_statement" not in ev["adopted_fields"]
    # 作者占位差异进入 resolved_differences 审计
    assert any(d["field"] == "authors" and d["chosen"] == ["李为民"] for d in ev["resolved_differences"])


# ---------------------------------------------------------------------------
# 真正的版本关键冲突仍然阻断（不同作品/作者/出版社/年份/版次）
# ---------------------------------------------------------------------------
def test_real_version_conflicts_still_block():
    isbn = "9787117221627"
    raw = [
        {
            "title": "医院院长手册",
            "url": "http://book.cppinfo.cn/a#1",
            "site_name": "cppinfo.cn",
            "rerank_score": 2.0,
            "content": (
                "书名： 医院院长手册\n作者： 张三\n出版社： 人民卫生出版社\n出版时间： 2016年03月\n"
                "版次： 1\n定价： 96.00\n装帧： 平装\n页数： 428\nISBN： 9787117221627\n"
            ),
        },
        {
            "title": "临床路径管理",
            "url": "https://www.pmphmall.com/b#1",
            "site_name": "Pmphmall",
            "rerank_score": 1.8,
            "content": (
                "书名： 临床路径管理\n作者： 李四\n出版社： 协和出版社\n出版时间： 2025年01月\n"
                "版次： 2\n定价： 88.00\n装帧： 平装\n页数： 300\nISBN： 9787117221627\n"
            ),
        },
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=isbn,
        title="医院院长手册",
        authors=[{"name": "张三", "role": "作者"}],
        publisher="人民卫生出版社",
        publish_date="2016-03",
        edition="第1版",
        binding="平装",
        pages="428",
        price="96.00",
        field_sources=[
            {"field": "title", "source_index": 1, "quote": "书名： 医院院长手册"},
            {"field": "authors", "source_index": 1, "quote": "作者： 张三"},
            {"field": "publisher", "source_index": 1, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2016年03月"},
            {"field": "edition_statement", "source_index": 1, "quote": "版次： 1"},
            {"field": "binding", "source_index": 1, "quote": "装帧： 平装"},
            {"field": "pages", "source_index": 1, "quote": "页数： 428"},
            {"field": "price", "source_index": 1, "quote": "定价： 96.00"},
        ],
        conflicts=[
            {"field": "title", "values": ["医院院长手册", "临床路径管理"], "source_indices": [1, 2]},
            {"field": "authors", "values": ["张三", "李四"], "source_indices": [1, 2]},
            {"field": "publisher", "values": ["人民卫生出版社", "协和出版社"], "source_indices": [1, 2]},
            {"field": "publish_date", "values": ["2016-03", "2025-01"], "source_indices": [1, 2]},
            {"field": "edition_statement", "values": ["第1版", "第2版"], "source_indices": [1, 2]},
            {"field": "pages", "values": ["428", "300"], "source_indices": [1, 2]},
            {"field": "price", "values": ["96.00", "88.00"], "source_indices": [1, 2]},
        ],
        evidence=[{"source_index": 1, "supports": ["title"]}, {"source_index": 2, "supports": ["title"]}],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())
    assert ev["info_status"] == "needs_review"
    conflict_fields = {c["field"] for c in ev["conflicts"]}
    # 版本关键冲突：不同书名/作者/出版社/年份/版次全部保留
    assert {"title", "authors", "publisher", "publish_date", "edition_statement"} <= conflict_fields
    # 页数/定价不阻断，进入 resolved_differences
    assert "pages" not in conflict_fields and "price" not in conflict_fields
    rd_fields = {d["field"] for d in ev["resolved_differences"]}
    assert {"pages", "price"} <= rd_fields
    # 冲突字段不自动写入
    for f in ("title", "authors", "publisher", "publish_date", "edition_statement"):
        assert f not in ev["adopted_fields"], f
    assert ev["core_missing"] and set(ev["core_missing"]) >= {"title", "authors", "publisher", "publish_date", "edition_statement"}
    assert ev["core_sources_ok"] is False
    assert all(f"unresolved_conflict:{f}" in ev["needs_review_reasons"] for f in ("title", "authors", "publisher", "publish_date", "edition_statement"))
    # 未解决冲突来源必须是真实来源 URL
    real_urls = {s["url"] for s in sources}
    for c in ev["conflicts"]:
        assert all(u in real_urls for u in c["sources"])


# ---------------------------------------------------------------------------
# 年份差异中低质量来源可被忽略；高优先来源年份冲突仍阻断
# ---------------------------------------------------------------------------
def test_year_conflict_only_ignores_low_priority_sources():
    # 低优先（bookseller/other）给 2025，高优先（publisher/authoritative）给 2016 → 忽略低优先年份
    isbn = "9787117221627"
    raw = [
        {
            "title": "医院院长手册",
            "url": "http://book.cppinfo.cn/a#1",
            "site_name": "cppinfo.cn",
            "rerank_score": 2.0,
            "content": "书名： 医院院长手册\n作者： 张三\n出版社： 人民卫生出版社\n出版时间： 2016年03月\nISBN： 9787117221627\n",
        },
        {
            "title": "医院院长手册",
            "url": "https://www.pmphmall.com/b#1",
            "site_name": "Pmphmall",
            "rerank_score": 1.8,
            "content": "医院院长手册\n作者： 张三\n出版社： 人民卫生出版社\n出版时间： 2016-04\nISBN： 9787117221627\n",
        },
        {
            "title": "医院院长手册",
            "url": "https://product.dangdang.com/123.html#1",
            "site_name": "当当网",
            "rerank_score": 1.2,
            "content": "医院院长手册\n作者： 张三\n出版社： 人民卫生出版社\n出版时间： 2025-01\nISBN： 9787117221627\n",
        },
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=isbn,
        title="医院院长手册",
        authors=[{"name": "张三", "role": "作者"}],
        publisher="人民卫生出版社",
        publish_date="2016-03",
        edition="第1版",
        binding="平装",
        pages="428",
        price="96.00",
        field_sources=[
            {"field": "title", "source_index": 1, "quote": "书名： 医院院长手册"},
            {"field": "authors", "source_index": 1, "quote": "作者： 张三"},
            {"field": "publisher", "source_index": 1, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2016年03月"},
            {"field": "edition_statement", "source_index": 1, "quote": "版次： 1"},
        ],
        conflicts=[{"field": "publish_date", "values": ["2016-03", "2016-04", "2025-01"], "source_indices": [1, 2, 3]}],
        evidence=[{"source_index": 1, "supports": ["title"]}, {"source_index": 2, "supports": ["publish_date"]}],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())
    # 2025 仅由当当（bookseller，rank3）支持 → 被忽略；2016 由 pmphmall（publisher）与 cppinfo 支持
    assert ev["conflicts"] == []
    assert ev["adopted_fields"]["publish_date"] == "2016-04"
    rd = {d["field"]: d for d in ev["resolved_differences"]}
    assert rd["publish_date"]["chosen"] == "2016-04"
    assert rd["publish_date"]["rule"] == "ignored_low_priority_year"
    assert ev["info_status"] == "pending_info"  # 缺 edition_statement（本用例未提供版次来源）

    # 高优先来源之间年份不同（publisher 2025 vs authoritative 2016）→ 仍为未解决冲突
    raw2 = [dict(raw[0]), dict(raw[1])]
    raw2[1] = {**raw2[1], "content": raw2[1]["content"].replace("2016-04", "2025-01")}
    sources2 = _sources(raw2)
    ev2 = sv.evaluate_ai_result(ai=ai, sources=sources2, isbn13=isbn, existing=_empty_existing())
    assert any(c["field"] == "publish_date" for c in ev2["conflicts"])
    assert "publish_date" not in ev2["adopted_fields"]
    assert ev2["info_status"] == "needs_review"


# ---------------------------------------------------------------------------
# 版次不能由印次/正文推断；无明示版次保持 null
# ---------------------------------------------------------------------------
def test_edition_only_from_explicit_source_statement():
    raw = [
        {
            "title": "医学统计学",
            "url": "http://book.cppinfo.cn/x#1",
            "site_name": "cppinfo.cn",
            "rerank_score": 2.0,
            "content": (
                "书名： 医学统计学\n作者： 李康 贺佳\n出版社： 人民卫生出版社\n出版时间： 2024年05月\n"
                "印次： 2\n在第7版《医学统计学》基础上修订。\nISBN： 9787117363310\n"
            ),
        }
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=fx.ISBN,
        title="医学统计学",
        authors=[{"name": "李康", "role": "作者"}, {"name": "贺佳", "role": "作者"}],
        publisher="人民卫生出版社",
        publish_date="2024-05",
        edition=None,  # 模型没有明示版次
        field_sources=[
            {"field": "title", "source_index": 1, "quote": "书名： 医学统计学"},
            {"field": "authors", "source_index": 1, "quote": "作者： 李康 贺佳"},
            {"field": "publisher", "source_index": 1, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2024年05月"},
        ],
        evidence=[{"source_index": 1, "supports": ["title", "authors", "publisher"]}],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, existing=_empty_existing())
    # 来源只有“印次：2”和正文“第7版”（其他版次）→ 不得推断为本版版次
    assert "edition_statement" not in ev["adopted_fields"]
    assert ev["core_missing"] == ["edition_statement"]
    assert ev["info_status"] == "pending_info"
    assert ev["conflicts"] == []


# ---------------------------------------------------------------------------
# 作者：来源“李康,贺佳 编”的独立角色词“编”不得成为作者
# ---------------------------------------------------------------------------
def test_author_trailing_role_word_is_not_an_author():
    raw = fx.fixture_sources()
    raw[3] = {**raw[3], "content": raw[3]["content"] + "\n作者：李康,贺佳 编"}
    sources = _sources(raw)
    ai = fx.make_model_output()
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=_empty_existing())
    names = [a["name"] for a in ev["adopted_fields"]["authors"]]
    assert names == ["李康", "贺佳"]
    assert "编" not in names
    # 模型给出的角色保持不变
    assert [a["role"] for a in ev["adopted_fields"]["authors"]] == ["主编", "主编"]
    assert ev["info_status"] == "complete"


# ---------------------------------------------------------------------------
# publish_date：先按来源优先级，同优先级再取更精确（PMPH 2016-03 胜 2016-04-01）
# ---------------------------------------------------------------------------
def test_publish_date_priority_before_precision():
    isbn = "9787117221627"
    raw = [
        {
            "title": "医院院长手册",
            "url": "http://book.cppinfo.cn/a#1",
            "site_name": "cppinfo.cn",
            "rerank_score": 2.0,
            "content": (
                "书名： 医院院长手册\n作者： 易利华\n出版社： 人民卫生出版社\n出版时间： 2016年04月01日\n"
                "定价： 96.00\n装帧： 平装\nISBN： 9787117221627\n"
            ),
        },
        {
            "title": "医院院长手册",
            "url": "https://www.pmphmall.com/b#1",
            "site_name": "Pmphmall",
            "rerank_score": 1.8,
            "content": "医院院长手册\n全国县级医院系列实用手册——医院院长手册\n¥96.00\n易利华\n2016-03\n人民卫生出版社\nISBN：9787117221627\n装帧：平装\n",
        },
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=isbn,
        title="医院院长手册",
        authors=[{"name": "易利华", "role": "主编"}],
        publisher="人民卫生出版社",
        publish_date="2016-04-01",
        edition=None,
        binding="平装",
        pages=None,
        price="96.00",
        field_sources=[
            {"field": "title", "source_index": 1, "quote": "书名： 医院院长手册"},
            {"field": "authors", "source_index": 1, "quote": "作者： 易利华"},
            {"field": "publisher", "source_index": 1, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2016年04月01日"},
            {"field": "binding", "source_index": 2, "quote": "装帧：平装"},
            {"field": "price", "source_index": 1, "quote": "定价： 96.00"},
        ],
        conflicts=[{"field": "publish_date", "values": ["2016-04-01", "2016-03"], "source_indices": [1, 2]}],
        evidence=[{"source_index": 1, "supports": ["title", "authors", "publisher"]}, {"source_index": 2, "supports": ["publish_date"]}],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())
    # PMPH（publisher_official）2016-03 优先于权威书目 2016-04-01（即使后者更精确）
    assert ev["adopted_fields"]["publish_date"] == "2016-03"
    rd = {d["field"]: d for d in ev["resolved_differences"]}
    assert rd["publish_date"]["chosen"] == "2016-03"
    assert rd["publish_date"]["rule"] == "same_year_priority"
    assert rd["publish_date"]["chosen_source"] == "https://www.pmphmall.com/b"
    assert ev["mappings_by_field"]["publish_date"]["url"] == "https://www.pmphmall.com/b"

    # 同优先级（均 authoritative_bibliography）时取更精确：2016-03-15 胜过 2016-03
    raw2 = [
        {
            "title": "医院院长手册",
            "url": "http://book.cppinfo.cn/a#1",
            "site_name": "cppinfo.cn",
            "rerank_score": 2.0,
            "content": "书名： 医院院长手册\n作者： 易利华\n出版社： 人民卫生出版社\n出版时间： 2016年03月\nISBN： 9787117221627\n",
        },
        {
            "title": "医院院长手册",
            "url": "https://www.aijiaocai.com/b#1",
            "site_name": "新华国采",
            "rerank_score": 1.8,
            "content": "医院院长手册\n作者： 易利华\n出版社： 人民卫生出版社\n出版时间： 2016年03月15日\nISBN： 9787117221627\n",
        },
    ]
    sources2 = _sources(raw2)
    assert all(s["source_type"] == "authoritative_bibliography" for s in sources2)
    ai2 = _minimal_model(
        isbn=isbn,
        title="医院院长手册",
        authors=[{"name": "易利华", "role": "主编"}],
        publisher="人民卫生出版社",
        publish_date="2016-03",
        edition=None,
        binding=None,
        pages=None,
        price=None,
        field_sources=[
            {"field": "title", "source_index": 1, "quote": "书名： 医院院长手册"},
            {"field": "authors", "source_index": 1, "quote": "作者： 易利华"},
            {"field": "publisher", "source_index": 1, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2016年03月"},
        ],
        conflicts=[{"field": "publish_date", "values": ["2016-03", "2016-03-15"], "source_indices": [1, 2]}],
        evidence=[{"source_index": 1, "supports": ["title"]}, {"source_index": 2, "supports": ["publish_date"]}],
    )
    ev2 = sv.evaluate_ai_result(ai=ai2, sources=sources2, isbn13=isbn, existing=_empty_existing())
    assert ev2["adopted_fields"]["publish_date"] == "2016-03-15"
    rd2 = {d["field"]: d for d in ev2["resolved_differences"]}
    assert rd2["publish_date"]["rule"] == "precision"


# ---------------------------------------------------------------------------
# 302edu 丛书页（非本书详情）不得用于页数/装帧/版次；仅由它支持的值应丢弃
# ---------------------------------------------------------------------------
def test_series_page_excluded_from_noncore_fields_and_value_dropped():
    isbn = "9787117221627"
    raw = [
        {
            "title": "医院院长手册",
            "url": "https://www.pmphmall.com/a#1",
            "site_name": "Pmphmall",
            "rerank_score": 2.0,
            "content": "医院院长手册\n易利华 主编\n人民卫生出版社\n2016-03\n¥96.00\n装帧：平装\nISBN：9787117221627\n",
        },
        {
            "title": "医院院长手册",
            "url": "http://book.cppinfo.cn/b#1",
            "site_name": "cppinfo.cn",
            "rerank_score": 1.9,
            "content": "书名： 医院院长手册\n作者： 易利华\n出版社： 人民卫生出版社\n出版时间： 2016年03月\n定价： 96.00\nISBN： 9787117221627\n",
        },
        {
            "title": "全国县级医院系列实用手册",
            "url": "https://5ujruf891gtrlwrf.302edu.com/amp/books/detail/c7b6d909#1",
            "site_name": "302edu",
            "rerank_score": 1.7,
            "content": "全国县级医院系列实用手册\n页数 | 84\n装帧 | 精装\n版次 | 1版\n定价：50.0\nISBN：9787117221627\n",
        },
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=isbn,
        title="医院院长手册",
        authors=[{"name": "易利华", "role": "主编"}],
        publisher="人民卫生出版社",
        publish_date="2016-03",
        edition=None,
        binding="精装",  # 模型误信丛书页
        pages="84",  # 模型误信丛书页
        price="96.00",
        field_sources=[
            {"field": "title", "source_index": 2, "quote": "书名： 医院院长手册"},
            {"field": "authors", "source_index": 2, "quote": "作者： 易利华"},
            {"field": "publisher", "source_index": 2, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 2, "quote": "出版时间： 2016年03月"},
            {"field": "binding", "source_index": 3, "quote": "装帧 | 精装"},
            {"field": "pages", "source_index": 3, "quote": "页数 | 84"},
            {"field": "price", "source_index": 2, "quote": "定价： 96.00"},
        ],
        conflicts=[{"field": "binding", "values": ["精装", "平装"], "source_indices": [3, 1]}],
        evidence=[
            {"source_index": 1, "supports": ["title", "binding"]},
            {"source_index": 2, "supports": ["title", "authors", "publisher"]},
            {"source_index": 3, "supports": ["pages"]},
        ],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())
    # 丛书页被排除出非核心字段：binding 用 PMPH 的“平装”，pages 84 被丢弃，版次不采信“版次 | 1版”
    assert ev["adopted_fields"]["binding"] == "平装"
    assert "pages" not in ev["adopted_fields"]
    assert "edition_statement" not in ev["adopted_fields"]
    assert ev["conflicts"] == []
    rd = {d["field"]: d for d in ev["resolved_differences"]}
    assert rd["binding"]["rule"] == "priority"  # 平装 vs 精装 是不同装帧，不是同义词
    assert rd["binding"]["chosen"] == "平装"
    assert rd["pages"]["rule"] == "dropped_unreliable_source"
    assert rd["pages"]["chosen"] is None
    assert any(w["code"] == "unreliable_source_value_dropped" and w.get("field") == "pages" for w in ev["warnings"])
    # 84/精装 不出现在任何已采纳事实的来源映射中
    assert all(s["field"] not in ("pages", "binding") or "302edu" not in s["url"] for s in ev["sources_json"])
    assert ev["core_missing"] == ["edition_statement"]
    assert ev["info_status"] == "pending_info"


# ---------------------------------------------------------------------------
# 302edu 本书页（数据质量参差）低于 Suning 商品详情页；模型值有更高优先来源支持则保留
# ---------------------------------------------------------------------------
def test_suning_book_page_beats_302edu_and_higher_priority_model_value_kept():
    isbn = "9787117289436"
    raw = [
        {
            "title": "健康保障",
            "url": "https://aijiaocai.com/textbook/details?textbook_id=1#1",
            "site_name": "新华国采",
            "rerank_score": 2.0,
            "content": "健康保障\n作者： 毛瑛\n定价：￥48.00\n出版时间：2019-12\n出版社：人民卫生出版社\nISBN：9787117289436\n",
        },
        {
            "title": "健康保障",
            "url": "https://www.302edu.com/books/detail/720ed57e#1",
            "site_name": "302edu",
            "rerank_score": 1.8,
            "content": "健康保障\n毛瑛, 主编\n出版社：人民卫生出版社\n年代：2019\n定价：60.0\n页数 | 101\n装帧 | 平装\n版次 | 1版\nISBN：9787117289436\n",
        },
        {
            "title": "《健康保障》暂无著【摘要 书评 在线阅读】-苏宁易购图书",
            "url": "http://product.suning.com/0070067633/12355465296.html#1",
            "site_name": "苏宁易购",
            "rerank_score": 1.6,
            "content": "《健康保障》\n作者：暂无著\n出版社：人民卫生出版社\n页数：208\n装帧：平装\n版次：1\n印次：1\n定价：48.00\n出版时间：2019-12-01\nISBN：9787117289436\n",
        },
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=isbn,
        title="健康保障",
        authors=[{"name": "毛瑛", "role": "主编"}],
        publisher="人民卫生出版社",
        publish_date="2019-12",
        edition="第1版",
        binding="平装",
        pages="208",
        price="48.00",
        field_sources=[
            {"field": "title", "source_index": 1, "quote": "健康保障"},
            {"field": "authors", "source_index": 1, "quote": "作者： 毛瑛"},
            {"field": "publisher", "source_index": 1, "quote": "出版社：人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间：2019-12"},
            {"field": "binding", "source_index": 3, "quote": "装帧：平装"},
            {"field": "pages", "source_index": 3, "quote": "页数：208"},
            {"field": "price", "source_index": 1, "quote": "定价：￥48.00"},
            {"field": "edition_statement", "source_index": 3, "quote": "版次：1"},
        ],
        conflicts=[
            {"field": "pages", "values": ["208", "101"], "source_indices": [3, 2]},
            {"field": "price", "values": ["48.00", "60.0"], "source_indices": [1, 2]},
            {"field": "publish_date", "values": ["2019-12", "2019-12-01"], "source_indices": [1, 3]},
        ],
        evidence=[
            {"source_index": 1, "supports": ["title", "authors", "publisher", "price"]},
            {"source_index": 2, "supports": ["pages"]},
            {"source_index": 3, "supports": ["pages", "binding", "edition_statement"]},
        ],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())
    assert ev["info_status"] == "complete", ev["needs_review_reasons"]
    # Suning 本书商品页（rank0）胜过 302edu（rank2）：208 页 / 48.00 元；101/60 不采纳
    assert ev["adopted_fields"]["pages"] == "208"
    assert ev["adopted_fields"]["price"] == "48.00"
    assert ev["mappings_by_field"]["pages"]["url"].startswith("http://product.suning.com/")
    assert "302edu" not in ev["mappings_by_field"]["pages"]["url"]
    # 同年月份：先按优先级（aijiaocai authoritative 2019-12 > Suning other 2019-12-01）
    assert ev["adopted_fields"]["publish_date"] == "2019-12"
    assert ev["adopted_fields"]["edition_statement"] == "第1版"
    assert ev["adopted_fields"]["binding"] == "平装"
    rd = {d["field"]: d for d in ev["resolved_differences"]}
    assert rd["pages"]["chosen"] == "208"
    assert rd["price"]["chosen"] == "48.00"
    assert rd["publish_date"]["chosen"] == "2019-12"


# ---------------------------------------------------------------------------
# 版次回归：第十轮规划教材/推荐位“第10版”不得造成假冲突；真实第7版/第8版冲突仍阻断
# ---------------------------------------------------------------------------
def test_edition_round_and_other_book_title_do_not_conflict():
    isbn = fx.ISBN
    raw = [
        {
            "title": "【第十轮规划教材】医学统计学（第8版）",
            "url": "https://www.pmphmall.com/gdsdetail/653097-331694#1",
            "site_name": "Pmphmall",
            "rerank_score": 2.1,
            "content": (
                "第十轮规划教材\n医学统计学（第8版）\n第8版\n李康,贺佳 编\n人民卫生出版社\n"
                "出版时间： 2024年07月\nISBN： 9787117363310\n装帧：平装\n页数：204\n"
            ),
        },
        {
            "title": "医学统计学(第8版)",
            "url": "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874#1",
            "site_name": "cppinfo.cn",
            "rerank_score": 2.0,
            "content": (
                "书名： 医学统计学(第8版)\n作者： 李康 贺佳\n出版社： 人民卫生出版社\n出版时间： 2024年05月\n"
                "在上一版（第7版）基础上修订。\n定价： 58.00\nISBN： 9787117363310\n"
            ),
        },
        {
            # 推荐位/他书合集：标题是内科学第十版（另一 ISBN），正文顺带提到医学统计学和当前 ISBN
            "title": "【用过的书】内科学第十版 第10版 9787117365710 医学统计学 9787117363310",
            "url": "https://item.m.jd.com/product/10199327896878.html#1",
            "site_name": "京东",
            "rerank_score": 1.5,
            "content": "内科学第十版 第10版\n葛均波 9787117365710\n医学统计学 9787117363310\n",
        },
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=isbn,
        title="医学统计学",
        authors=[{"name": "李康", "role": "编者"}, {"name": "贺佳", "role": "编者"}],
        publisher="人民卫生出版社",
        publish_date="2024-07",
        edition="第8版",
        binding="平装",
        pages="204",
        price="58.00",
        field_sources=[
            {"field": "title", "source_index": 2, "quote": "书名： 医学统计学(第8版)"},
            {"field": "authors", "source_index": 2, "quote": "作者： 李康 贺佳"},
            {"field": "publisher", "source_index": 2, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 1, "quote": "出版时间： 2024年07月"},
            {"field": "edition_statement", "source_index": 1, "quote": "第8版"},
            {"field": "binding", "source_index": 1, "quote": "装帧：平装"},
            {"field": "pages", "source_index": 1, "quote": "页数：204"},
            {"field": "price", "source_index": 2, "quote": "定价： 58.00"},
        ],
        # 模型被“第十轮/第10版”误导，虚构了第10版冲突
        conflicts=[{"field": "edition_statement", "values": ["第8版", "第10版"], "source_indices": [1, 3]}],
        evidence=[
            {"source_index": 1, "supports": ["edition_statement", "publish_date", "binding"]},
            {"source_index": 2, "supports": ["title", "authors", "publisher"]},
            {"source_index": 3, "supports": ["title"]},
        ],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())
    assert ev["conflicts"] == []
    assert ev["info_status"] == "complete", ev["needs_review_reasons"]
    assert ev["adopted_fields"]["edition_statement"] == "第8版"
    assert ev["adopted_fields"]["title"] == "医学统计学"
    assert ev["adopted_fields"]["publish_date"] == "2024-07"
    rd = {d["field"]: d for d in ev["resolved_differences"]}
    assert rd["edition_statement"]["chosen"] == "第8版"
    assert rd["edition_statement"]["rule"] == "edition_normalized"
    # 第10版候选来自“第10版”/推荐位；来源不支持 → 不得进入 adopted/conflicts
    assert "第10版" not in json.dumps(ev["adopted_fields"], ensure_ascii=False)
    assert all("第10版" not in str(c.get("values")) for c in ev["conflicts"])
    # 映射只指向真实本书来源
    assert "jd.com" not in ev["mappings_by_field"]["edition_statement"]["url"]


def test_true_edition_conflict_7_vs_8_still_needs_review():
    isbn = fx.ISBN
    raw = [
        {
            "title": "医学统计学(第7版)",
            "url": "http://book.cppinfo.cn/Encyclopedias/home/index?id=4724874#1",
            "site_name": "cppinfo.cn",
            "rerank_score": 2.0,
            "content": "书名： 医学统计学(第7版)\n作者： 李康 贺佳\n出版社： 人民卫生出版社\n出版时间： 2024年05月\nISBN： 9787117363310\n",
        },
        {
            "title": "医学统计学（第8版）",
            "url": "https://www.aijiaocai.com/textbook/details?textbook_id=9223234#1",
            "site_name": "新华国采",
            "rerank_score": 1.9,
            "content": "医学统计学（第8版）\n作者： 李康 贺佳\n出版社： 人民卫生出版社\n出版时间： 2024年05月\nISBN： 9787117363310\n",
        },
        {
            "title": "【第十轮临床教材】医学统计学（第8版）",
            "url": "https://www.pmphmall.com/gdsdetail/653097-331694#1",
            "site_name": "Pmphmall",
            "rerank_score": 1.8,
            "content": "第十轮临床教材\n医学统计学（第8版）\n第8版\n出版时间： 2024年07月\nISBN： 9787117363310\n",
        },
    ]
    sources = _sources(raw)
    ai = _minimal_model(
        isbn=isbn,
        title="医学统计学",
        authors=[{"name": "李康", "role": "编者"}, {"name": "贺佳", "role": "编者"}],
        publisher="人民卫生出版社",
        publish_date="2024-07",
        edition="第8版",
        binding=None,
        pages=None,
        price=None,
        field_sources=[
            {"field": "title", "source_index": 3, "quote": "医学统计学（第8版）"},
            {"field": "authors", "source_index": 1, "quote": "作者： 李康 贺佳"},
            {"field": "publisher", "source_index": 1, "quote": "出版社： 人民卫生出版社"},
            {"field": "publish_date", "source_index": 3, "quote": "出版时间： 2024年07月"},
            {"field": "edition_statement", "source_index": 3, "quote": "第8版"},
        ],
        conflicts=[{"field": "edition_statement", "values": ["第7版", "第8版"], "source_indices": [1, 2]}],
        evidence=[
            {"source_index": 1, "supports": ["title", "authors", "publisher"]},
            {"source_index": 2, "supports": ["edition_statement"]},
            {"source_index": 3, "supports": ["edition_statement", "publish_date"]},
        ],
    )
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=isbn, existing=_empty_existing())
    assert ev["info_status"] == "needs_review"
    conflict = [c for c in ev["conflicts"] if c["field"] == "edition_statement"][0]
    assert set(conflict["values"]) == {"第7版", "第8版"}
    assert "第7版" in conf_text(conflict) or "第8版" in conf_text(conflict)
    assert "edition_statement" not in ev["adopted_fields"]
    assert ev["core_missing"] == ["edition_statement"]
    assert "unresolved_conflict:edition_statement" in ev["needs_review_reasons"]
    # 其余字段仍可采纳（title/authors/publisher/publish_date）
    assert ev["adopted_fields"]["title"] == "医学统计学"
    assert ev["adopted_fields"]["publish_date"] == "2024-07"


def conf_text(conflict: dict) -> str:
    return " ".join(str(v) for v in conflict.get("values") or [])


# ---------------------------------------------------------------------------
# 模型可选的 resolved_differences 仅作审计补充、不覆盖服务端决策
# ---------------------------------------------------------------------------
def test_model_resolved_differences_are_audit_only():
    sources = _sources([fx.SOURCE_CPPINFO, fx.SOURCE_PMPHMALL, fx.SOURCE_AIJIAOCAI, fx.SOURCE_DANGDANG, fx.SOURCE_THEP, fx.SOURCE_YUNTAIGO])
    ai = fx.make_model_output()
    # 模型把不存在的字段/值塞进 resolved_differences
    ai["resolved_differences"] = [
        {"field": "binding", "values": ["精装", "平装"], "chosen": "精装"},
        {"field": "publish_date", "values": ["2024-05", "2024-07"], "chosen": "2024-05"},
        {"field": "unknown_field", "values": ["a", "b"], "chosen": "a"},
    ]
    ev = sv.evaluate_ai_result(ai=ai, sources=sources, isbn13=fx.ISBN, isbn10=fx.ISBN10, existing=_empty_existing())
    # 服务端决策优先：binding 仍为 平装；publish_date 仍为 2024-07；未知字段忽略
    assert ev["adopted_fields"]["binding"] == "平装"
    assert ev["adopted_fields"]["publish_date"] == "2024-07"
    rd = {d["field"]: d for d in ev["resolved_differences"]}
    assert rd["publish_date"]["chosen"] == "2024-07"
    # 模型把 binding 写成“精装”（来源不支持）→ 审计补充被丢弃，不得覆盖服务端结论
    assert "binding" not in rd
    assert "unknown_field" not in rd

# ---------------------------------------------------------------------------
# 真实 A01 暴露的假版次冲突：公众号书单/搜索页混入其他书版次
# ---------------------------------------------------------------------------
def test_wechat_and_search_pages_are_noise():
    for url, title in [
        ("http://mp.weixin.qq.com/s?__biz=x", "一套好书带你走进真实的中医"),
        ("https://search.dangdang.com/author/%E8%82%96%E6%9D%A8%7C_9", "肖杨|作品_肖杨"),
        ("http://book.cppinfo.cn/so/home/qhsearch?keyword=x", "书目百科"),
    ]:
        assert sv.noise_reason({"url": url, "title": title, "content": ""}), url
    assert sv.noise_reason(
        {"url": "https://product.dangdang.com/12532578311.html", "title": "微权力下的项目管理（第3版）", "content": ""}
    ) is None


def test_false_edition_from_wechat_is_resolved_by_priority():
    sources = [
        {
            "index": 1,
            "url": "https://product.dangdang.com/12411893896.html",
            "title": "图解黄帝内经 灵枢",
            "content": "版次：1 印次：1 ISBN 9787515216270",
            "source_type": "bookseller",
        },
        {
            "index": 2,
            "url": "http://mp.weixin.qq.com/s?__biz=x",
            "title": "一套好书带你走进真实的中医",
            "content": "另一本书 版次：20",
            "source_type": "other_public",
        },
    ]
    r = sv._resolve_edition(["第1版", "第20版"], sources, [])
    assert r["kind"] == "resolved"
    assert r["chosen"] == "第1版"
    assert r["rule"] == "edition_priority"


def test_real_edition_conflict_between_detail_pages_stays_unresolved():
    sources = [
        {
            "index": 1,
            "url": "https://product.dangdang.com/111.html",
            "title": "某教材（第7版）",
            "content": "版次：7 ISBN 9787000000001",
            "source_type": "bookseller",
        },
        {
            "index": 2,
            "url": "https://www.pmphmall.com/gdsdetail/222-333",
            "title": "某教材（第8版）",
            "content": "版次：8 ISBN 9787000000001",
            "source_type": "publisher_official",
        },
    ]
    r = sv._resolve_edition(["第7版", "第8版"], sources, [])
    assert r["kind"] == "unresolved"
    assert set(r["values"]) == {"第7版", "第8版"}
