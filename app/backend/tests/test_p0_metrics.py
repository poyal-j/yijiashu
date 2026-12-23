from __future__ import annotations

from app.constants import P0_SAMPLE_TYPES
from app.services.p0 import compute_conclusion, compute_metrics, compute_types


def make_items(
    *,
    correct=True,
    wrong_first_auto=True,
    intervention=False,
    cost=0.03,
    pending_last=False,
    auto_completed=True,
    auto_filled=True,
    evidence=True,
):
    items = []
    idx = 0
    for t in P0_SAMPLE_TYPES:
        for _ in range(t["target"]):
            item = {
                "sample_type": t["key"],
                "correct_version": True,
                "auto_filled": auto_filled,
                "auto_completed": auto_completed,
                "intervention_required": intervention and idx < 6,
                "status": "verified",
                "cost_estimate": cost,
                "duration_ms": 6000,
                "evidence_ok": evidence,
                "core_sources_ok": evidence,
                "cover_obtained": True,
                "toc_obtained": True,
                "info_status": "complete",
                "error": None,
            }
            if pending_last and idx == 49:
                item.update(
                    {
                        "correct_version": None,
                        "status": "pending",
                        "auto_completed": False,
                        "auto_filled": False,
                        "intervention_required": True,
                        "info_status": "querying",
                        "duration_ms": None,
                    }
                )
            items.append(item)
            idx += 1
    if not correct:
        items[0]["correct_version"] = False
        items[0]["auto_filled"] = wrong_first_auto
    return items


def evaluate(items):
    types = compute_types(items)
    metrics = compute_metrics(items, types)
    conclusion = compute_conclusion(metrics)
    return types, metrics, conclusion


def test_pass_all_criteria_met():
    items = make_items(cost=0.03)
    types, m, c = evaluate(items)
    assert len(items) == 50
    assert m["categories_complete"] is True
    assert m["correct_version_rate"] == 1.0
    assert m["wrong_auto_accepted_count"] == 0
    assert m["intervention_rate"] == 0.0
    assert m["avg_cost_cny"] == 0.03
    assert c["eligible"] is True
    assert c["status"] == "pass"
    assert c["isbn_api"] == "not_needed"
    assert all(x["met"] for x in c["criteria"])


def test_wrong_auto_accepted_fails():
    items = make_items(correct=False, wrong_first_auto=True)
    _, m, c = evaluate(items)
    assert m["wrong_version_count"] == 1
    assert m["wrong_auto_accepted_count"] == 1
    assert m["correct_version_rate"] == 0.98
    assert c["status"] == "fail"
    assert c["eligible"] is True
    assert c["isbn_api"] == "optimize_first"
    crit = {x["key"]: x for x in c["criteria"]}
    assert crit["wrong_auto_accepted_count"]["met"] is False
    assert crit["correct_version_rate"]["met"] is True


def test_wrong_not_auto_filled_still_passes_if_rate_ok():
    items = make_items(correct=False, wrong_first_auto=False)
    _, m, c = evaluate(items)
    assert m["wrong_version_count"] == 1
    assert m["wrong_auto_accepted_count"] == 0
    assert m["correct_version_rate"] == 0.98
    assert c["status"] == "pass"


def test_correct_rate_below_95_fails():
    items = make_items()
    for i in range(4):
        items[i]["correct_version"] = False
        items[i]["auto_filled"] = False
    _, m, c = evaluate(items)
    assert m["correct_version_rate"] == 0.92
    assert c["status"] == "fail"
    crit = {x["key"]: x for x in c["criteria"]}
    assert crit["correct_version_rate"]["met"] is False


def test_intervention_above_10_percent_fails():
    items = make_items(intervention=True)
    _, m, c = evaluate(items)
    assert m["intervention_count"] == 6
    assert m["intervention_rate"] == 0.12
    assert c["status"] == "fail"
    crit = {x["key"]: x for x in c["criteria"]}
    assert crit["intervention_rate"]["met"] is False


def test_intervention_exactly_10_percent_passes():
    items = make_items()
    for i in range(5):
        items[i]["intervention_required"] = True
    _, m, c = evaluate(items)
    assert m["intervention_rate"] == 0.1
    assert c["status"] == "pass"


def test_cost_limit():
    _, m, c = evaluate(make_items(cost=0.11))
    assert c["status"] == "fail"
    crit = {x["key"]: x for x in c["criteria"]}
    assert crit["avg_cost_cny"]["met"] is False
    _, m2, c2 = evaluate(make_items(cost=0.10))
    assert m2["avg_cost_cny"] == 0.1
    assert c2["status"] == "pass"


def test_incomplete_categories_is_in_progress():
    items = make_items(pending_last=True)
    _, m, c = evaluate(items)
    assert m["verified_count"] == 49
    assert m["categories_complete"] is False
    assert c["eligible"] is False
    assert c["status"] == "in_progress"
    assert c["isbn_api"] == "undecided"
    assert all(not x["met"] for x in c["criteria"])


def test_category_targets_required_even_with_50_verified():
    """50 本已核对但某类不足目标 → 不能判定通过。"""
    items = make_items()
    # 把 1 本 medical_textbook 改成 general_management：general=11, medical=9
    for it in items:
        if it["sample_type"] == "medical_textbook":
            it["sample_type"] = "general_management"
            break
    types, m, c = evaluate(items)
    assert len(items) == 50
    assert m["verified_count"] == 50
    assert m["categories_complete"] is False
    assert c["status"] == "in_progress"


def test_metrics_snapshot_denominators():
    items = make_items(cost=0.02)
    # 2 本尚在查询、未产生快照
    for it in items[:2]:
        it.update(
            {
                "status": "pending",
                "correct_version": None,
                "auto_completed": False,
                "auto_filled": False,
                "evidence_ok": False,
                "core_sources_ok": False,
                "cover_obtained": False,
                "toc_obtained": False,
                "cost_estimate": 0.0,
                "duration_ms": None,
                "info_status": "querying",
            }
        )
    types = compute_types(items)
    m = compute_metrics(items, types)
    assert m["scanned_count"] == 50
    assert m["lookup_done_count"] == 48
    assert m["verified_count"] == 48
    assert m["auto_complete_rate"] == 1.0  # 以已出结果样本为分母
    assert m["avg_cost_cny"] == round((48 * 0.02) / 50, 6)
    assert m["status_distribution"]["querying"] == 2
