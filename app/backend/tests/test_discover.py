"""V1.1 发现：月报生成/校验/去重、反馈、想买清单、重点候选、预算与自动调度。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models import AiUsage, AuditLog, Edition, KeyCandidate, Recommendation, ResearchReport, WishlistItem
from app.services import discover as discover_service
from tests.conftest import CSRF

BEIJING = timezone(timedelta(hours=8))
PUBLIC_URL = "https://www.pmph.com/books/10001"
PUBLIC_URL_2 = "https://www.cp.com.cn/books/20002"
PUBLIC_URL_3 = "https://book.douban.com/subject/30003"


def _isbn13(base12: str) -> str:
    total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(base12))
    return base12 + str((10 - total % 10) % 10)


ISBN_A = _isbn13("978711700001")
ISBN_B = _isbn13("978711700002")
ISBN_C = _isbn13("978711700003")
ISBN_D = _isbn13("978711700004")


def _create_edition(client, title: str) -> int:
    r = client.post("/api/editions/manual", json={"title": title, "shelf_level_code": "A01"}, headers=CSRF)
    assert r.status_code == 200, r.text
    return int(r.json()["edition"]["id"])


def _install_fake_ai(
    monkeypatch,
    *,
    content: dict | list | str | None = None,
    error: Exception | None = None,
    usage: dict | None = None,
    sequence: list[dict | str | Exception] | None = None,
):
    calls: list[dict] = []

    class FakeClient:
        def __init__(self, settings):
            self.settings = settings
            self.api_key = ""
            self.closed = False

        def set_api_key(self, key):
            self.api_key = key

        def chat_web_tools(self, messages, **kwargs):
            calls.append({"messages": messages, "kwargs": kwargs, "api_key": self.api_key})
            if sequence is not None:
                item = sequence[min(len(calls) - 1, len(sequence) - 1)]
                if isinstance(item, Exception):
                    raise item
                payload = item
            elif error is not None:
                raise error
            else:
                payload = content if content is not None else {}
            return SimpleNamespace(
                content=payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
                usage=usage or {"prompt_tokens": 2000, "completion_tokens": 500, "prompt_cache_hit_tokens": 0},
                model="deepseek-flash",
            )

        def close(self):
            self.closed = True

    monkeypatch.setattr(discover_service, "DeepSeekClient", FakeClient)
    return calls


def _report_body(items=None, key_candidates=None, summary="本期检索到若干值得关注的新书与线索。") -> dict:
    return {
        "period": "2026-12",
        "summary": summary,
        "items": items or [],
        "key_candidates": key_candidates or [],
        "unresolved": [],
    }


def _generate(client, *, confirm: bool = True):
    return client.post("/api/discover/reports", json={"confirm": confirm}, headers=CSRF)


def _prepare_editions(client, db):
    e_existing = _create_edition(client, "医院管理导论")
    e_key = _create_edition(client, "医疗质量管理")
    e_have = _create_edition(client, "医院信息化")
    e_normal = _create_edition(client, "卫生经济学")
    db.expire_all()
    existing = db.get(Edition, e_existing)
    existing.isbn13 = ISBN_A
    key_ed = db.get(Edition, e_key)
    key_ed.key_flag = True
    key_ed.key_source = "manual"
    have_ed = db.get(Edition, e_have)
    have_ed.isbn13 = ISBN_C
    have_ed.ebook_status = "have"
    normal = db.get(Edition, e_normal)
    normal.isbn13 = ISBN_D
    db.commit()
    return e_existing, e_key, e_have, e_normal


def test_discover_requires_login(client):
    assert client.get("/api/discover").status_code == 401
    assert client.post("/api/discover/reports", json={"confirm": True}, headers=CSRF).status_code == 401


def test_generate_monthly_report_validates_filters_dedupes_and_never_auto_keys(auth_client, db, monkeypatch):
    e_existing, e_key, e_have, e_normal = _prepare_editions(auth_client, db)
    # 关注方向“卫生经济学”使 e_normal 进入重点候选候补池；e_existing 不在池中（不应被 AI 随机选中）
    auth_client.patch("/api/settings/ai", json={"research_focuses": ["卫生经济学:3"]}, headers=CSRF)
    calls = _install_fake_ai(
        monkeypatch,
        content=_report_body(
            summary="本期聚焦医院管理新版与卫生经济学主题。",
            items=[
                {
                    "type": "new_edition",
                    "title": "医院管理导论（第2版）",
                    "authors": ["张三", "李四"],
                    "publisher": "人民卫生出版社",
                    "publish_date": "2026-11",
                    "edition": "第2版",
                    "isbn13": ISBN_B,
                    "source_urls": [PUBLIC_URL],
                    "reason": "馆藏《医院管理导论》的实质性修订版，新增 DRG 与绩效章节。",
                    "related_edition_ids": [e_existing, 99999],
                    "priority": 1,
                },
                {
                    "type": "author_new_work",
                    "title": "医院运营新论",
                    "authors": ["王五"],
                    "publisher": "中国协和医科大学出版社",
                    "publish_date": "2026-10-01",
                    "edition": None,
                    "isbn13": None,
                    "source_urls": [PUBLIC_URL_2],
                    "reason": "馆藏重点作者王五的新作，与医院运营方向相关。",
                    "related_edition_ids": [],
                    "priority": 2,
                },
                {
                    "type": "ebook_available",
                    "title": "卫生经济学（正版电子版）",
                    "authors": ["赵六"],
                    "publisher": "人民卫生出版社",
                    "publish_date": "2025",
                    "edition": None,
                    "isbn13": ISBN_D,
                    "source_urls": [PUBLIC_URL_3],
                    "reason": "馆藏《卫生经济学》已有出版社正版电子版线索。",
                    "related_edition_ids": [e_normal],
                    "priority": 2,
                },
                # 以下都应被服务端过滤
                {
                    "type": "subject_new_book",
                    "title": "无来源新书",
                    "authors": ["佚名"],
                    "publisher": None,
                    "publish_date": None,
                    "edition": None,
                    "isbn13": None,
                    "source_urls": [],
                    "reason": "没有来源，不可信",
                    "related_edition_ids": [],
                    "priority": 1,
                },
                {
                    "type": "subject_new_book",
                    "title": "医院管理导论",
                    "authors": ["张三"],
                    "publisher": None,
                    "publish_date": None,
                    "edition": "第2版",
                    "isbn13": None,
                    "source_urls": [PUBLIC_URL],
                    "reason": "已有同书名",
                    "related_edition_ids": [],
                    "priority": 2,
                },
                {
                    "type": "author_new_work",
                    "title": "另一本同名不同书",
                    "authors": ["张三"],
                    "publisher": None,
                    "publish_date": None,
                    "edition": None,
                    "isbn13": ISBN_A,
                    "source_urls": [PUBLIC_URL],
                    "reason": "已有同 ISBN",
                    "related_edition_ids": [],
                    "priority": 2,
                },
                {
                    "type": "subject_new_book",
                    "title": "内网来源新书",
                    "authors": ["张三"],
                    "publisher": None,
                    "publish_date": None,
                    "edition": None,
                    "isbn13": None,
                    "source_urls": ["http://192.168.1.5/book"],
                    "reason": "内网 URL 不接受",
                    "related_edition_ids": [],
                    "priority": 2,
                },
                {
                    "type": "new_edition",
                    "title": "医院管理导论（第2版）",
                    "authors": ["张三", "李四"],
                    "publisher": "人民卫生出版社",
                    "publish_date": "2026-11",
                    "edition": "第2版",
                    "isbn13": ISBN_B,
                    "source_urls": [PUBLIC_URL],
                    "reason": "重复条目",
                    "related_edition_ids": [e_existing],
                    "priority": 2,
                },
                {
                    "type": "ebook_available",
                    "title": "医院信息化（电子版）",
                    "authors": [],
                    "publisher": None,
                    "publish_date": None,
                    "edition": None,
                    "isbn13": ISBN_C,
                    "source_urls": [PUBLIC_URL],
                    "reason": "已有电子版，不应再推荐",
                    "related_edition_ids": [e_have],
                    "priority": 2,
                },
            ],
            key_candidates=[
                {"edition_id": e_normal, "reason": "馆藏卫生经济学重要且与本月关注方向一致。", "source_urls": [PUBLIC_URL]},
                {"edition_id": e_existing, "reason": "与重点标注/关注方向无关，应被候补池拒绝。", "source_urls": [PUBLIC_URL]},
                {"edition_id": e_key, "reason": "已是重点，不应重复候选。", "source_urls": [PUBLIC_URL]},
                {"edition_id": 99999, "reason": "不存在的书目。", "source_urls": [PUBLIC_URL]},
                {"edition_id": e_normal, "reason": "重复候选。", "source_urls": [PUBLIC_URL]},
            ],
        ),
    )
    r = _generate(auth_client)
    assert r.status_code == 200, r.text
    data = r.json()
    report = data["report"]
    assert report["status"] == "succeeded"
    assert report["trigger"] == "manual" and report["is_official"] is False
    assert report["counts"]["items"] == 3
    assert report["counts"]["by_type"]["new_edition"] == 1
    assert report["counts"]["by_type"]["author_new_work"] == 1
    assert report["counts"]["by_type"]["ebook_available"] == 1
    assert report["cost_estimate"] > 0
    assert report["summary"].startswith("本期聚焦")
    dropped = report["counts"]["dropped"]
    assert dropped["missing_source"] == 1
    assert dropped["invalid_source"] == 1
    assert dropped["already_in_catalog"] >= 2
    assert dropped["duplicate_in_report"] == 1
    assert dropped["ebook_already_have"] == 1
    assert dropped["candidate_already_key"] == 1
    assert dropped["candidate_not_in_shortlist"] == 1
    assert dropped["candidate_edition_not_found"] == 1
    assert dropped["candidate_duplicate_candidate"] == 1
    assert report["counts"]["key_candidate_pool"] == 1

    recs = data["recommendations"]
    assert len(recs) == 3
    by_title = {rec["title"]: rec for rec in recs}
    nv = by_title["医院管理导论（第2版）"]
    assert nv["source_urls"] == [PUBLIC_URL] and nv["source_hosts"] == ["www.pmph.com"]
    assert nv["related_editions"][0]["id"] == e_existing
    assert nv["priority"] == 1 and nv["status"] == "active"
    assert {r["type"] for r in recs} == {"new_edition", "author_new_work", "ebook_available"}
    assert all(rec["source_urls"] for rec in recs)

    # 重点候选：只有有效的一条进入 pending；生成月报绝不自动改星标
    candidates = data["key_candidates"]
    assert len(candidates) == 1
    assert candidates[0]["edition_id"] == e_normal
    assert candidates[0]["status"] == "pending"
    assert candidates[0]["edition"]["title"] == "卫生经济学"
    db.expire_all()
    normal = db.get(Edition, e_normal)
    assert normal.key_flag is False and normal.key_source is None
    assert db.get(Edition, e_key).key_flag is True

    # AI 调用注入独立 Key，并带联网工具与馆藏上下文
    assert len(calls) == 1
    assert calls[0]["api_key"] == "sk-test-not-a-real-key"
    assert calls[0]["kwargs"].get("max_tokens") == 4096
    prompt_text = "\n".join(m["content"] for m in calls[0]["messages"])
    assert "医院管理导论" in prompt_text and "卫生经济学" in prompt_text
    assert "key_candidates" in prompt_text and "source_urls" in prompt_text

    # 用量记入月度桶（purpose=monthly_research），审计记录（无密钥）
    usage = db.scalars(select(AiUsage).where(AiUsage.purpose == "monthly_research")).all()
    assert len(usage) == 1
    assert usage[0].budget_bucket == "monthly" and usage[0].job_id is None
    assert abs(float(usage[0].cost_estimate) - float(report["cost_estimate"])) < 1e-9
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "discover.report.generate")).all()
    assert len(audit) == 1
    assert audit[0].after_json["status"] == "succeeded"
    assert "sk-test" not in json.dumps(audit[0].after_json, ensure_ascii=False)

    # 再次手动生成：不自动变成 official；与上一次重复的推荐会被去重
    r2 = _generate(auth_client)
    assert r2.status_code == 200, r2.text
    report2 = r2.json()["report"]
    assert report2["id"] != report["id"] and report2["is_official"] is False
    assert report2["status"] in {"empty", "succeeded"}
    # 上次有效的 3 条指纹全部重复；候选已过期但唯一有效候选的 edition 仍未 key → 可能仍进入候选
    assert report2["counts"]["dropped"].get("already_recommended", 0) >= 3
    # 报告列表与概览
    overview = auth_client.get("/api/discover").json()
    assert overview["report"]["report"]["id"] == report2["id"]
    assert len(overview["reports"]) == 2
    assert overview["monthly"]["monthly_spent_cny"] >= report["cost_estimate"]
    assert overview["pending_key_candidates"] >= 1


def test_key_candidate_pool_is_based_on_key_annotations_and_focus(auth_client, db, monkeypatch):
    """重点候选不是随机全馆藏：候补池按重点图书的同作者/同标签/同分类 + 关注方向预筛。"""
    def _create(title: str, authors: list[dict], category_l1: str, tags: list[str]) -> int:
        r = auth_client.post(
            "/api/editions/manual",
            json={
                "title": title,
                "shelf_level_code": "A01",
                "authors": authors,
                "category_l1": category_l1,
                "tags": tags,
            },
            headers=CSRF,
        )
        assert r.status_code == 200, r.text
        return int(r.json()["edition"]["id"])

    key_ed = _create("医院管理导论", [{"name": "张三", "role": "主编"}], "医院管理", ["医院评审"])
    related = _create("医院评审实务", [{"name": "张三", "role": "作者"}], "医院管理", ["医院评审"])
    unrelated = _create("Python 入门", [{"name": "李四", "role": "作者"}], "其他", ["编程"])
    r_key = auth_client.post(f"/api/editions/{key_ed}/key", json={"key_flag": True}, headers=CSRF)
    assert r_key.status_code == 200, r_key.text
    auth_client.patch("/api/settings/ai", json={"research_focuses": ["医院管理:5"]}, headers=CSRF)

    calls = _install_fake_ai(
        monkeypatch,
        content=_report_body(
            items=[],
            key_candidates=[
                {"edition_id": related, "reason": "与重点图书《医院管理导论》同作者、同标签，建议重点追踪。", "source_urls": [PUBLIC_URL]},
                {"edition_id": unrelated, "reason": "与重点标注无关，应被候补池拒绝。", "source_urls": [PUBLIC_URL]},
                {"edition_id": key_ed, "reason": "已是重点，不应重复候选。", "source_urls": [PUBLIC_URL]},
            ],
        ),
    )
    r = _generate(auth_client)
    assert r.status_code == 200, r.text
    data = r.json()
    report = data["report"]
    assert report["status"] == "succeeded"
    assert report["counts"]["key_candidate_pool"] == 1
    assert report["counts"]["dropped"]["candidate_not_in_shortlist"] == 1
    assert report["counts"]["dropped"]["candidate_already_key"] == 1
    candidates = data["key_candidates"]
    assert len(candidates) == 1 and candidates[0]["edition_id"] == related
    prompt_text = "\n".join(m["content"] for m in calls[0]["messages"])
    assert "重点候选候补池" in prompt_text
    assert "同作者" in prompt_text and "同标签" in prompt_text
    assert "《医院评审实务》" in prompt_text
    assert "Python 入门" not in prompt_text.split("【重点候选候补池】")[1].split("【近 6 个月已推荐记录】")[0]
    # 仍不会自动改星标：相关书在决定前 key_flag 保持 False
    db.expire_all()
    assert db.get(Edition, related).key_flag is False
    assert db.get(Edition, unrelated).key_flag is False


def test_report_feedback_wishlist_and_key_candidate_flow(auth_client, db, monkeypatch):
    e_existing, e_key, e_have, e_normal = _prepare_editions(auth_client, db)
    auth_client.patch("/api/settings/ai", json={"research_focuses": ["卫生经济学:3"]}, headers=CSRF)
    _install_fake_ai(
        monkeypatch,
        content=_report_body(
            items=[
                {
                    "type": "new_edition",
                    "title": "医院管理导论（第2版）",
                    "authors": ["张三"],
                    "publisher": "人民卫生出版社",
                    "publish_date": "2026-11",
                    "edition": "第2版",
                    "isbn13": ISBN_B,
                    "source_urls": [PUBLIC_URL],
                    "reason": "修订版",
                    "related_edition_ids": [e_existing],
                    "priority": 1,
                },
                {
                    "type": "author_new_work",
                    "title": "医院运营新论",
                    "authors": ["王五"],
                    "publisher": "中国协和医科大学出版社",
                    "publish_date": "2026-10",
                    "edition": None,
                    "isbn13": None,
                    "source_urls": [PUBLIC_URL_2],
                    "reason": "作者新作",
                    "related_edition_ids": [],
                    "priority": 2,
                },
            ],
            key_candidates=[
                {"edition_id": e_normal, "reason": "值得设为重点", "source_urls": [PUBLIC_URL]},
            ],
        ),
    )
    r = _generate(auth_client)
    assert r.status_code == 200, r.text
    data = r.json()
    rec1, rec2 = data["recommendations"]
    candidate = data["key_candidates"][0]

    # 想买 → 推荐 wanted + 想买清单新增 + 审计
    want = auth_client.post(
        f"/api/discover/recommendations/{rec1['id']}/feedback", json={"decision": "want"}, headers=CSRF
    )
    assert want.status_code == 200, want.text
    wdata = want.json()
    assert wdata["report"]["recommendations"][0]["status"] == "wanted"
    assert wdata["report"]["recommendations"][0]["feedback"] == "want"
    assert wdata["report"]["recommendations"][0]["wishlist_item_id"] is not None
    assert wdata["wishlist_counts"]["wanted"] == 1
    assert "sk-test" not in want.text  # 响应不含 API Key
    wish = auth_client.get("/api/discover/wishlist").json()
    assert len(wish["items"]) == 1
    item = wish["items"][0]
    assert item["source"] == "monthly" and item["recommendation_id"] == rec1["id"]
    assert item["status"] == "wanted" and item["title"] == "医院管理导论（第2版）"
    assert item["source_url"] == PUBLIC_URL

    # 忽略 → 推荐 ignored；已购买联动保留（这里还是 wanted，所以移除想买项）
    ignore = auth_client.post(
        f"/api/discover/recommendations/{rec1['id']}/feedback", json={"decision": "ignore"}, headers=CSRF
    )
    assert ignore.status_code == 200, ignore.text
    ignore_data = ignore.json()
    assert ignore_data["report"]["recommendations"][0]["status"] == "ignored"
    assert ignore_data["report"]["recommendations"][0]["wishlist_item_id"] is None
    assert ignore_data["wishlist_counts"]["wanted"] == 0
    assert db.scalars(select(WishlistItem).where(WishlistItem.recommendation_id == rec1["id"])).all() == []

    # 再想买 → 重新创建清单项；然后已购买
    want2 = auth_client.post(
        f"/api/discover/recommendations/{rec1['id']}/feedback", json={"decision": "want"}, headers=CSRF
    )
    assert want2.status_code == 200
    item_id = want2.json()["report"]["recommendations"][0]["wishlist_item_id"]
    assert item_id is not None
    patch = auth_client.patch(f"/api/discover/wishlist/{item_id}", json={"status": "purchased", "note": "已下单"}, headers=CSRF)
    assert patch.status_code == 200, patch.text
    assert patch.json()["item"]["status"] == "purchased"
    assert patch.json()["item"]["purchased_by_name"]
    # 已购买后再忽略：清单项保留（已购记录）
    ignore2 = auth_client.post(
        f"/api/discover/recommendations/{rec1['id']}/feedback", json={"decision": "ignore"}, headers=CSRF
    )
    assert ignore2.status_code == 200
    assert ignore2.json()["report"]["recommendations"][0]["status"] == "ignored"
    assert ignore2.json()["report"]["recommendations"][0]["wishlist_status"] == "purchased"
    assert db.get(WishlistItem, item_id) is not None

    # 忽略另一条
    r_ignore = auth_client.post(
        f"/api/discover/recommendations/{rec2['id']}/feedback", json={"decision": "ignore"}, headers=CSRF
    )
    assert r_ignore.status_code == 200
    assert r_ignore.json()["report"]["recommendations"][1]["status"] == "ignored"

    # 重点候选：待确认 → 设为重点（人工决定后才改星标，来源 ai_candidate）
    cands = auth_client.get("/api/discover/key-candidates").json()
    assert cands["pending_count"] == 1
    assert cands["items"][0]["edition"]["title"] == "卫生经济学"
    decided = auth_client.post(
        f"/api/discover/key-candidates/{candidate['id']}/decide", json={"decision": "key"}, headers=CSRF
    )
    assert decided.status_code == 200, decided.text
    ddata = decided.json()
    assert ddata["candidate"]["status"] == "keyed"
    assert ddata["edition"]["key_flag"] is True
    assert ddata["pending_count"] == 0
    db.expire_all()
    normal = db.get(Edition, e_normal)
    assert normal.key_flag is True and normal.key_source == "ai_candidate"
    assert normal.version >= 2
    key_audit = db.scalars(select(AuditLog).where(AuditLog.action == "edition.key")).all()
    assert len(key_audit) == 1 and key_audit[0].after_json["via"] == "ai_candidate"
    # 已处理候选不可重复决定
    again = auth_client.post(
        f"/api/discover/key-candidates/{candidate['id']}/decide", json={"decision": "key"}, headers=CSRF
    )
    assert again.status_code == 409 and again.json()["code"] == "KEY_CANDIDATE_DECIDED"

    # 另建一条待确认候选测试“忽略”
    db.expire_all()
    report = db.scalars(select(ResearchReport)).first()
    other = KeyCandidate(
        report_id=report.id, edition_id=e_existing, reason="可忽略候选", source_urls_json=[PUBLIC_URL], status="pending"
    )
    db.add(other)
    db.commit()
    dismiss = auth_client.post(
        f"/api/discover/key-candidates/{other.id}/decide", json={"decision": "dismiss"}, headers=CSRF
    )
    assert dismiss.status_code == 200, dismiss.text
    assert dismiss.json()["candidate"]["status"] == "dismissed"
    db.expire_all()
    assert db.get(Edition, e_existing).key_flag is False

    # 发现审计有记录（不含 Key）
    actions = {row.action for row in db.scalars(select(AuditLog)).all()}
    assert {"discover.recommendation.feedback", "discover.wishlist.update", "discover.key_candidate.decide"} <= actions


def test_wishlist_manual_crud_and_validation(auth_client, db):
    # 手动添加 + 重复轻量去重
    r = auth_client.post(
        "/api/discover/wishlist",
        json={
            "title": "医院战略管理",
            "authors": ["阿明"],
            "publisher": "人民卫生出版社",
            "isbn13": "978-7-117-00000-1",
            "source_url": PUBLIC_URL,
            "note": "同事推荐",
        },
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    assert r.json()["created"] is True
    item = r.json()["item"]
    assert item["source"] == "manual" and item["status"] == "wanted"
    assert item["authors"] == ["阿明"] and item["isbn13"] == "9787117000001"
    dup = auth_client.post("/api/discover/wishlist", json={"title": " 医院战略管理 "}, headers=CSRF)
    assert dup.status_code == 200 and dup.json()["created"] is False
    assert dup.json()["item"]["id"] == item["id"]

    # 已购买（再改回想买）
    p = auth_client.patch(f"/api/discover/wishlist/{item['id']}", json={"status": "purchased"}, headers=CSRF)
    assert p.status_code == 200 and p.json()["item"]["status"] == "purchased"
    assert p.json()["item"]["purchased_at"] is not None
    back = auth_client.patch(f"/api/discover/wishlist/{item['id']}", json={"status": "wanted"}, headers=CSRF)
    assert back.status_code == 200 and back.json()["item"]["purchased_at"] is None

    # 校验
    bad_url = auth_client.post(
        "/api/discover/wishlist", json={"title": "X", "source_url": "javascript:alert(1)"}, headers=CSRF
    )
    assert bad_url.status_code == 400 and bad_url.json()["code"] == "VALIDATION_ERROR"
    bad_isbn = auth_client.post("/api/discover/wishlist", json={"title": "Y", "isbn13": "abc"}, headers=CSRF)
    assert bad_isbn.status_code == 400
    empty = auth_client.post("/api/discover/wishlist", json={"title": "   "}, headers=CSRF)
    assert empty.status_code == 400 and empty.json()["code"] == "VALIDATION_ERROR"

    # 删除
    d = auth_client.delete(f"/api/discover/wishlist/{item['id']}", headers=CSRF)
    assert d.status_code == 200 and d.json()["deleted"] is True
    assert auth_client.get("/api/discover/wishlist").json()["items"] == []
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "discover.wishlist.delete")).all()
    assert len(audit) == 1


def test_report_empty_and_failed_states(auth_client, db, monkeypatch):
    _install_fake_ai(monkeypatch, content=_report_body(items=[], key_candidates=[], summary="本月未检索到可靠新书。"))
    r = _generate(auth_client)
    assert r.status_code == 200, r.text
    assert r.json()["report"]["status"] == "empty"
    assert r.json()["recommendations"] == [] and r.json()["key_candidates"] == []
    assert r.json()["report"]["summary"].startswith("本月未检索")

    # AI 抛错：失败报告保留；错误信息脱敏（不泄漏 Key）
    _install_fake_ai(monkeypatch, error=RuntimeError("upstream boom, key=sk-test-not-a-real-key"))
    r2 = _generate(auth_client)
    assert r2.status_code == 200, r2.text
    report = r2.json()["report"]
    assert report["status"] == "failed"
    assert "boom" in (report["error"] or "")
    assert "sk-test-not-a-real-key" not in json.dumps(r2.json(), ensure_ascii=False)
    assert report["cost_estimate"] == 0
    assert r2.json()["recommendations"] == []

    # 非法 JSON
    _install_fake_ai(monkeypatch, content="这不是 JSON，只是一段说明")
    r3 = _generate(auth_client)
    assert r3.status_code == 200
    assert r3.json()["report"]["status"] == "failed"
    assert "JSON" in (r3.json()["report"]["error"] or "")


def test_report_budget_and_key_preconditions(auth_client, db, monkeypatch):
    _install_fake_ai(monkeypatch, content=_report_body(items=[], key_candidates=[]))
    # 未确认 → 400，且未创建报告/未调用 AI
    r = _generate(auth_client, confirm=False)
    assert r.status_code == 400 and r.json()["code"] == "CONFIRM_REQUIRED"
    assert db.scalars(select(ResearchReport)).all() == []
    assert db.scalars(select(AiUsage)).all() == []

    # 月度预算 0 → 失败报告，不调用 AI
    patch = auth_client.patch("/api/settings/ai", json={"monthly_budget_cny": 0}, headers=CSRF)
    assert patch.status_code == 200, patch.text
    r2 = _generate(auth_client)
    assert r2.status_code == 200, r2.text
    report = r2.json()["report"]
    assert report["status"] == "failed" and "月度预算" in report["error"]
    assert report["cost_estimate"] == 0
    assert db.scalars(select(AiUsage)).all() == []

    # 恢复预算，但未配置 Key → 失败报告
    auth_client.patch("/api/settings/ai", json={"monthly_budget_cny": 10}, headers=CSRF)
    monkeypatch.setattr(discover_service, "resolve_api_key_safe", lambda session: (None, "none"))
    r3 = _generate(auth_client)
    assert r3.status_code == 200, r3.text
    assert r3.json()["report"]["status"] == "failed"
    assert "API Key" in r3.json()["report"]["error"]


def test_research_settings_patch_and_validation(auth_client):
    current = auth_client.get("/api/settings/ai").json()
    assert current["research_enabled"] is True
    assert current["research_day"] == 1 and current["research_hour"] == 2
    assert current["research_focuses"] == []
    assert current["research_max_attempts"] == 3
    assert current["research_retry_delay_minutes"] == 15
    # 邮件通知配置在测试环境未配置；只暴露状态，不暴露任何密码
    assert current["notify_email_configured"] is False
    assert "smtp_password" not in current
    patch = auth_client.patch(
        "/api/settings/ai",
        json={
            "research_enabled": True,
            "research_day": 15,
            "research_hour": 3,
            "research_focuses": [" 医院管理:5 ", "医疗政策", "医院管理:5", "", "医疗信息化:3"],
            "research_max_attempts": 4,
            "research_retry_delay_minutes": 20,
        },
        headers=CSRF,
    )
    assert patch.status_code == 200, patch.text
    body = patch.json()
    assert body["research_day"] == 15 and body["research_hour"] == 3
    assert body["research_focuses"] == ["医院管理:5", "医疗政策", "医疗信息化:3"]
    assert body["research_max_attempts"] == 4
    assert body["research_retry_delay_minutes"] == 20
    # 越界校验
    for bad_payload in (
        {"research_day": 29},
        {"research_hour": 24},
        {"research_max_attempts": 0},
        {"research_max_attempts": 6},
        {"research_retry_delay_minutes": 0},
        {"research_retry_delay_minutes": 1441},
    ):
        bad = auth_client.patch("/api/settings/ai", json=bad_payload, headers=CSRF)
        assert bad.status_code == 422, bad_payload
    # 关闭自动月报
    off = auth_client.patch("/api/settings/ai", json={"research_enabled": False}, headers=CSRF)
    assert off.json()["research_enabled"] is False


def test_notify_test_endpoint_reports_skipped_or_sent(auth_client, db, monkeypatch):
    # 默认未配置 SMTP → skipped，不抛异常，并写审计
    r = auth_client.post("/api/settings/notify/test", headers=CSRF)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sent"] is False and body["skipped"] is True
    assert "SMTP" in (body["error"] or "")
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "settings.notify.test")).all()
    assert len(audit) == 1 and audit[0].after_json["skipped"] is True

    # 配置 SMTP 后（用假发送器）→ sent；审计仅记录数量/结果，不记录密码
    captured = {}

    def fake_send(settings, subject, body_text):
        captured["subject"] = subject
        captured["body"] = body_text
        return {"sent": True, "skipped": False, "error": None, "to": ["owner@example.com"], "from": "bot@example.com"}

    monkeypatch.setattr(discover_service.notify_service, "send_email", fake_send)
    r2 = auth_client.post("/api/settings/notify/test", headers=CSRF)
    assert r2.status_code == 200, r2.text
    assert r2.json()["sent"] is True and r2.json()["skipped"] is False
    assert "邮件通知测试" in captured["subject"]
    assert "sk-test" not in captured["body"] and "password" not in captured["body"].lower()


def test_auto_scheduler_due_once_and_respects_disabled(auth_client, db, monkeypatch):
    # 确保只测试调度逻辑：使用假 AI
    _install_fake_ai(monkeypatch, content=_report_body(items=[], key_candidates=[], summary="自动月报测试"))
    settings = get_settings()
    due = datetime(2026, 12, 1, 2, 5, tzinfo=BEIJING)
    # 12 月 1 日 01:00 未到时间
    early = discover_service.maybe_run_scheduled_research(now=due.replace(hour=1), settings=settings)
    assert early["ran"] is False and early["reason"] == "not_due"
    # 12 月 2 日不补跑
    next_day = discover_service.maybe_run_scheduled_research(now=due + timedelta(days=1), settings=settings)
    assert next_day["ran"] is False and next_day["reason"] == "not_due"
    # 到点生成 official 报告
    run = discover_service.maybe_run_scheduled_research(now=due, settings=settings)
    assert run["ran"] is True and run["reason"] == "generated", run
    assert run["report_status"] == "empty"
    report = db.get(ResearchReport, run["report_id"])
    assert report is not None and report.is_official is True and report.trigger == "auto"
    assert report.created_by is None and report.period == "2026-12"
    # 同月再次检查：already_done，不重复调用 AI
    run2 = discover_service.maybe_run_scheduled_research(now=due + timedelta(minutes=5), settings=settings)
    assert run2["ran"] is False and run2["reason"] == "already_done"
    assert len(db.scalars(select(ResearchReport)).all()) == 1

    # 关闭自动月报后跳过（用新的月份避免 already_done 干扰；修改配置 day=1，仍选下一月 1 日）
    auth_client.patch("/api/settings/ai", json={"research_enabled": False}, headers=CSRF)
    disabled = discover_service.maybe_run_scheduled_research(now=datetime(2027, 1, 1, 3, 0, tzinfo=BEIJING), settings=settings)
    assert disabled["ran"] is False and disabled["reason"] == "disabled"


def test_auto_scheduler_budget_failure_is_visible_and_marks_official(auth_client, db, monkeypatch):
    fake_emails = []

    def fake_send(settings, subject, body_text):
        fake_emails.append({"subject": subject, "body": body_text})
        return {"sent": True, "skipped": False, "error": None, "to": ["owner@example.com"], "from": "bot@example.com"}

    monkeypatch.setattr(discover_service.notify_service, "send_email", fake_send)
    calls = _install_fake_ai(monkeypatch, content=_report_body(items=[], key_candidates=[]))
    auth_client.patch(
        "/api/settings/ai",
        json={"monthly_budget_cny": 0, "research_max_attempts": 3, "research_retry_delay_minutes": 15},
        headers=CSRF,
    )
    settings = get_settings()
    t0 = datetime(2026, 12, 1, 2, 5, tzinfo=BEIJING)
    # 首次失败：不调用 AI（预算用尽），安排重试；连续失败未达 3 次不发邮件
    run = discover_service.maybe_run_scheduled_research(now=t0, settings=settings)
    assert run["ran"] is True and run["report_status"] == "failed", run
    assert "月度预算" in (run["error"] or "")
    assert run["attempt_count"] == 1 and run["max_attempts"] == 3
    assert run["next_retry_at"] is not None and run["notify_error"] is None
    assert fake_emails == [] and calls == []
    report = db.get(ResearchReport, run["report_id"])
    assert report is not None and report.is_official is True and report.status == "failed"
    assert report.attempt_count == 1 and report.failure_notified_at is None

    # 未到重试时间：等待，不重复生成
    waiting = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=1), settings=settings)
    assert waiting["ran"] is False and waiting["reason"] == "retry_waiting"
    assert fake_emails == [] and calls == []

    # 第 2 次尝试失败 → 仍安排重试
    run2 = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=15), settings=settings)
    assert run2["ran"] is True and run2["reason"] == "retried", run2
    assert run2["report_id"] == run["report_id"] and run2["attempt_count"] == 2
    assert run2["report_status"] == "failed" and run2["next_retry_at"] is not None
    assert fake_emails == [] and calls == []

    # 第 3 次尝试失败 → 达到上限，发邮件通知并停止重试
    run3 = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=30), settings=settings)
    assert run3["ran"] is True and run3["reason"] == "retried", run3
    assert run3["report_id"] == run["report_id"] and run3["attempt_count"] == 3
    assert run3["report_status"] == "failed" and run3["next_retry_at"] is None
    assert len(fake_emails) == 1
    assert "连续失败 3 次" in fake_emails[0]["subject"] and "2026-12" in fake_emails[0]["subject"]
    assert "月度预算" in fake_emails[0]["body"]
    assert fake_emails[0]["body"].find("API Key") >= 0
    db.expire_all()
    report = db.get(ResearchReport, run["report_id"])
    assert report is not None and report.failure_notified_at is not None and report.notify_error is None
    assert report.next_retry_at is None
    notify_audits = db.scalars(select(AuditLog).where(AuditLog.action == "discover.report.notify")).all()
    assert len(notify_audits) == 1
    assert notify_audits[0].after_json["sent"] is True and notify_audits[0].after_json["attempt_count"] == 3
    assert calls == []
    assert len(db.scalars(select(ResearchReport)).all()) == 1

    # 达到上限后再次检查：不再尝试、不重复发邮件
    exhausted = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=31), settings=settings)
    assert exhausted["ran"] is False and exhausted["reason"] == "retry_exhausted"
    assert len(fake_emails) == 1 and calls == []


def test_auto_retry_succeeds_after_transient_failures(auth_client, db, monkeypatch):
    """连续失败自动重跑：第 1、2 次失败，第 3 次成功；同一 official 报告，不重复建报告、不邮件。"""
    seq = [
        RuntimeError("临时网络错误 1"),
        RuntimeError("临时网络错误 2"),
        _report_body(items=[], key_candidates=[], summary="第三次重试成功"),
    ]
    calls = _install_fake_ai(monkeypatch, sequence=seq)
    fake_emails = []

    def fake_send(settings, subject, body_text):
        fake_emails.append(subject)
        return {"sent": True, "skipped": False, "error": None, "to": ["owner@example.com"], "from": "bot@example.com"}

    monkeypatch.setattr(discover_service.notify_service, "send_email", fake_send)
    auth_client.patch(
        "/api/settings/ai",
        json={"research_max_attempts": 3, "research_retry_delay_minutes": 10},
        headers=CSRF,
    )
    settings = get_settings()
    t0 = datetime(2026, 12, 1, 2, 5, tzinfo=BEIJING)
    r1 = discover_service.maybe_run_scheduled_research(now=t0, settings=settings)
    assert r1["ran"] is True and r1["report_status"] == "failed" and r1["attempt_count"] == 1
    assert r1["next_retry_at"] is not None and len(calls) == 1
    # 未到重试时间不触发
    w = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=5), settings=settings)
    assert w["ran"] is False and w["reason"] == "retry_waiting" and len(calls) == 1
    # 第 2 次失败，继续安排重试
    r2 = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=10), settings=settings)
    assert r2["ran"] is True and r2["reason"] == "retried" and r2["report_status"] == "failed"
    assert r2["report_id"] == r1["report_id"] and r2["attempt_count"] == 2 and len(calls) == 2
    # 第 3 次成功：同一报告变为 empty，重试时间清空
    r3 = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=20), settings=settings)
    assert r3["ran"] is True and r3["reason"] == "retried" and r3["report_id"] == r1["report_id"]
    assert r3["report_status"] == "empty" and r3["attempt_count"] == 3
    assert r3["next_retry_at"] is None and r3["error"] is None and len(calls) == 3
    report = db.get(ResearchReport, r1["report_id"])
    assert report is not None
    assert report.status == "empty" and report.attempt_count == 3 and report.error is None
    assert report.next_retry_at is None and report.failure_notified_at is None
    assert report.summary.startswith("第三次重试成功")
    assert fake_emails == []
    assert len(db.scalars(select(ResearchReport)).all()) == 1
    # 成功后再检查不重复生成
    again = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=25), settings=settings)
    assert again["ran"] is False and again["reason"] == "already_done" and len(calls) == 3


def test_auto_consecutive_failures_email_redacts_key_and_notifies_once(auth_client, db, monkeypatch):
    seq = [
        RuntimeError("upstream error key=sk-test-not-a-real-key"),
        RuntimeError("upstream error key=sk-test-not-a-real-key"),
        RuntimeError("upstream error key=sk-test-not-a-real-key"),
    ]
    calls = _install_fake_ai(monkeypatch, sequence=seq)
    emails = []

    def fake_send(settings, subject, body_text):
        emails.append({"subject": subject, "body": body_text})
        return {"sent": True, "skipped": False, "error": None, "to": ["owner@example.com"], "from": "bot@example.com"}

    monkeypatch.setattr(discover_service.notify_service, "send_email", fake_send)
    auth_client.patch(
        "/api/settings/ai",
        json={"research_max_attempts": 3, "research_retry_delay_minutes": 5},
        headers=CSRF,
    )
    settings = get_settings()
    t0 = datetime(2026, 12, 1, 2, 5, tzinfo=BEIJING)
    discover_service.maybe_run_scheduled_research(now=t0, settings=settings)
    discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=5), settings=settings)
    r3 = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=10), settings=settings)
    assert r3["ran"] is True and r3["attempt_count"] == 3 and r3["report_status"] == "failed"
    assert r3["next_retry_at"] is None
    assert len(calls) == 3 and len(emails) == 1
    assert "sk-test-not-a-real-key" not in emails[0]["subject"]
    assert "sk-test-not-a-real-key" not in emails[0]["body"]
    assert "连续失败 3 次" in emails[0]["subject"]
    report = db.get(ResearchReport, r3["report_id"])
    assert report is not None and report.failure_notified_at is not None and report.notify_error is None
    assert "sk-test-not-a-real-key" not in (report.error or "")
    # 再次检查不再重试、不再发邮件
    again = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=11), settings=settings)
    assert again["ran"] is False and again["reason"] == "retry_exhausted"
    assert len(calls) == 3 and len(emails) == 1
    notify_audits = db.scalars(select(AuditLog).where(AuditLog.action == "discover.report.notify")).all()
    assert len(notify_audits) == 1
    assert notify_audits[0].after_json["recipients"] == 1


def test_auto_retry_email_unconfigured_is_visible_and_does_not_crash(auth_client, db, monkeypatch):
    """未配置 SMTP 时：3 次失败仍停止重试，但明确记录“邮件未发送：未配置”，不抛异常。"""
    _install_fake_ai(monkeypatch, sequence=[RuntimeError("boom 1"), RuntimeError("boom 2"), RuntimeError("boom 3")])
    auth_client.patch(
        "/api/settings/ai",
        json={"research_max_attempts": 3, "research_retry_delay_minutes": 1},
        headers=CSRF,
    )
    settings = get_settings()
    t0 = datetime(2026, 12, 1, 2, 5, tzinfo=BEIJING)
    discover_service.maybe_run_scheduled_research(now=t0, settings=settings)
    discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=1), settings=settings)
    r3 = discover_service.maybe_run_scheduled_research(now=t0 + timedelta(minutes=2), settings=settings)
    assert r3["report_status"] == "failed" and r3["attempt_count"] == 3
    assert r3["notify_error"] and "SMTP" in r3["notify_error"]
    report = db.get(ResearchReport, r3["report_id"])
    assert report is not None and report.failure_notified_at is not None and report.notify_error
    assert report.next_retry_at is None
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "discover.report.notify")).all()
    assert len(audit) == 1 and audit[0].after_json["sent"] is False
    assert audit[0].after_json["skipped"] is True


def test_wishlist_convert_purchased_to_edition_with_copy_and_idempotency(auth_client, db):
    from app.models import Copy

    # 未购买不可转馆藏
    w = auth_client.post(
        "/api/discover/wishlist",
        json={"title": "医院运营管理（想买转馆藏）", "authors": ["张三", "李四"], "publisher": "人民卫生出版社", "isbn13": ISBN_B, "source_url": PUBLIC_URL, "note": "已下单"},
        headers=CSRF,
    )
    assert w.status_code == 200, w.text
    item_id = w.json()["item"]["id"]
    not_bought = auth_client.post(
        f"/api/discover/wishlist/{item_id}/convert", json={"shelf_level_code": "A01"}, headers=CSRF
    )
    assert not_bought.status_code == 400 and not_bought.json()["code"] == "WISHLIST_NOT_PURCHASED"
    # 标记已购买
    p = auth_client.patch(f"/api/discover/wishlist/{item_id}", json={"status": "purchased"}, headers=CSRF)
    assert p.status_code == 200
    # 非法架位
    bad = auth_client.post(f"/api/discover/wishlist/{item_id}/convert", json={"shelf_level_code": "Z99"}, headers=CSRF)
    assert bad.status_code == 400 and bad.json()["code"] == "VALIDATION_ERROR"

    before_editions = len(db.scalars(select(Edition)).all())
    r = auth_client.post(
        f"/api/discover/wishlist/{item_id}/convert", json={"shelf_level_code": "A01"}, headers=CSRF
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["duplicate"] is False and data["created"] is True and data["linked_existing"] is False
    edition_id = data["edition"]["id"]
    assert data["edition"]["title"] == "医院运营管理（想买转馆藏）"
    assert data["edition"]["isbn13"] == ISBN_B
    assert data["edition"]["author_text"] == "张三、李四"
    assert data["copy"]["shelf_level_code"] == "A01" and data["copy"]["status"] == "on_shelf"
    assert data["item"]["converted_edition_id"] == edition_id
    assert data["item"]["converted_at"] is not None and data["item"]["converted_by_name"]
    assert len(db.scalars(select(Edition)).all()) == before_editions + 1
    ed = db.get(Edition, edition_id)
    assert ed is not None and ed.isbn13 == ISBN_B and ed.raw_isbn == ISBN_B
    assert "isbn13" in (ed.manual_fields_json or [])
    assert any(isinstance(src, dict) and src.get("type") == "wishlist" for src in (ed.sources_json or []))
    copy_count = len(db.scalars(select(Copy).where(Copy.edition_id == edition_id)).all())
    assert copy_count == 1

    # 重复调用幂等：不建重复书、不加复本
    r2 = auth_client.post(
        f"/api/discover/wishlist/{item_id}/convert", json={"shelf_level_code": "A02"}, headers=CSRF
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["duplicate"] is True and r2.json()["edition"]["id"] == edition_id
    assert len(db.scalars(select(Edition)).all()) == before_editions + 1
    assert len(db.scalars(select(Copy).where(Copy.edition_id == edition_id)).all()) == 1
    # 清单保留并标记已转馆藏；审计记录
    wl = auth_client.get("/api/discover/wishlist").json()
    target = next(i for i in wl["items"] if i["id"] == item_id)
    assert target["converted_edition_id"] == edition_id and target["converted_by_name"]
    audit = db.scalars(select(AuditLog).where(AuditLog.action == "discover.wishlist.convert")).all()
    assert len(audit) == 1 and audit[0].after_json["created_edition"] is True
    hist = auth_client.get("/api/history", params={"action": "discover", "limit": 20}).json()
    assert any("想买转馆藏" in (row.get("action_label") or "") for row in (hist.get("items") or []))


def test_wishlist_convert_links_existing_isbn_edition_and_adds_copy(auth_client, db):
    from app.models import Copy

    # 已有同 ISBN 书目（直接写 isbn，模拟扫码/AI 入库）
    existing_id = _create_edition(auth_client, "医院战略管理（已有书目）")
    db.expire_all()
    ed = db.get(Edition, existing_id)
    ed.isbn13 = ISBN_C
    db.commit()
    before_editions = len(db.scalars(select(Edition)).all())

    w = auth_client.post(
        "/api/discover/wishlist",
        json={"title": "医院战略管理（已有书目）", "isbn13": ISBN_C},
        headers=CSRF,
    )
    assert w.status_code == 200
    item_id = w.json()["item"]["id"]
    auth_client.patch(f"/api/discover/wishlist/{item_id}", json={"status": "purchased"}, headers=CSRF)
    r = auth_client.post(f"/api/discover/wishlist/{item_id}/convert", json={"shelf_level_code": "A01"}, headers=CSRF)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["linked_existing"] is True and data["created"] is False
    assert data["edition"]["id"] == existing_id
    assert data["copy"]["shelf_level_code"] == "A01" and data["copy"]["edition_id"] == existing_id
    assert len(db.scalars(select(Edition)).all()) == before_editions  # 未新建书目
    assert len(db.scalars(select(Copy).where(Copy.edition_id == existing_id)).all()) >= 1

    # 不选架位：仅关联已有书目，不新增复本
    existing2_id = _create_edition(auth_client, "医院运营新论（已有书目）")
    db.expire_all()
    ed2 = db.get(Edition, existing2_id)
    ed2.isbn13 = ISBN_D
    db.commit()
    w2 = auth_client.post("/api/discover/wishlist", json={"title": "医院运营新论（已有书目）", "isbn13": ISBN_D}, headers=CSRF)
    item2 = w2.json()["item"]["id"]
    auth_client.patch(f"/api/discover/wishlist/{item2}", json={"status": "purchased"}, headers=CSRF)
    copies_before = len(db.scalars(select(Copy).where(Copy.edition_id == existing2_id)).all())
    r2 = auth_client.post(f"/api/discover/wishlist/{item2}/convert", json={"shelf_level_code": None}, headers=CSRF)
    assert r2.status_code == 200, r2.text
    assert r2.json()["linked_existing"] is True and r2.json()["copy"] is None
    assert len(db.scalars(select(Copy).where(Copy.edition_id == existing2_id)).all()) == copies_before


def test_focus_terms_ignore_generic_categories_and_tags():
    """关注方向/候补池匹配忽略“其他、综合类、教材、标准”等过宽项，避免候补池被无区分度书目占满。"""
    terms = discover_service._focus_terms(
        [
            "其他（125 本）",
            "综合类（86 本）",
            "医院管理（108 本）",
            "高频标签：教材、标准、医院评审、医疗质量",
            "教材",
            "标准",
            "医疗政策:5",
        ]
    )
    assert terms == ["医院管理", "医院评审", "医疗质量", "医疗政策"]
    assert "其他" not in terms and "综合类" not in terms and "教材" not in terms and "标准" not in terms
