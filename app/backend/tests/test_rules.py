from app.models import BookSet, Edition
from app.services.rules import (
    classify_source,
    compute_missing_fields,
    normalize_tags,
    sanitize_toc,
)


def test_set_name_missing_field_uses_book_set():
    e = Edition(isbn13="9787117363310")
    missing = compute_missing_fields(e, authors=[])
    assert "set_name" in missing

    e.book_set = BookSet(name="全国高等学校五年制本科临床医学专业第十轮规划教材")
    missing = compute_missing_fields(e, authors=[])
    assert "set_name" not in missing


def test_compute_missing_fields_cover_and_toc():
    e = Edition(isbn13="9787117363310", cover_path="cover_1_abc.jpg", toc_json=[{"level": 1, "title": "第一章"}])
    missing = compute_missing_fields(e, authors=[{"name": "李康", "role": "主编"}])
    assert "authors" not in missing
    assert "cover_url" not in missing
    assert "toc" not in missing
    assert "title" in missing and "publisher" in missing


def test_normalize_tags():
    tags = normalize_tags(["#医院评审", " 医疗质量 ", "医院评审", "", "x" * 30, "数据治理"])
    assert tags == ["医院评审", "医疗质量", "数据治理"]
    assert len(normalize_tags([f"标签{i}" for i in range(20)])) == 8


def test_sanitize_toc_filters_garbage_and_dedupes():
    raw = [
        {"level": 1, "title": "第一章 绪论"},
        {"level": 2, "title": " 第一节 医学统计学的作用 "},
        {"level": 1, "title": "第一章 绪论"},
        {"level": 2, "title": "一本Tk資uC訊b0v由pajl台HN灣qPa高ChH等DbFo教ak育yvGU出VKDm版DA社7kb取Wu得Jjf"},
        {"level": 3, "title": ""},
        "not-a-dict",
    ]
    toc = sanitize_toc(raw)
    assert toc == [
        {"level": 1, "title": "第一章 绪论"},
        {"level": 2, "title": "第一节 医学统计学的作用"},
    ]


def test_classify_source():
    assert classify_source("https://www.pmphmall.com/gdsdetail/1") == "publisher_official"
    assert classify_source("http://book.cppinfo.cn/Encyclopedias/home/index?id=1") == "authoritative_bibliography"
    assert classify_source("https://product.dangdang.com/123.html") == "bookseller"
    assert classify_source("https://opac.imicams.ac.cn/opac/openlink.php?x=1") == "library_catalog"
    assert classify_source("https://example.org/book") == "other_public"
