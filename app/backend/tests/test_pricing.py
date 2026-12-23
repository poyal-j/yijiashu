"""价格/峰谷时段/成本估算测试（不依赖真实 API）。"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services import pricing  # noqa: E402

BJ = ZoneInfo("Asia/Shanghai")


def bj(*args: int) -> datetime:
    """北京时间 → UTC aware datetime。"""
    return datetime(*args, tzinfo=BJ).astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# 峰谷时段
# ---------------------------------------------------------------------------
def test_peak_windows_on_weekday(monkeypatch):
    monkeypatch.delenv("CN_HOLIDAYS", raising=False)
    # 2026-12-17 周四
    assert pricing.is_peak_time(bj(2026, 12, 17, 8, 59)) is False
    assert pricing.is_peak_time(bj(2026, 12, 17, 9, 0)) is True
    assert pricing.is_peak_time(bj(2026, 12, 17, 10, 30)) is True
    assert pricing.is_peak_time(bj(2026, 12, 17, 11, 59)) is True
    assert pricing.is_peak_time(bj(2026, 12, 17, 12, 0)) is False
    assert pricing.is_peak_time(bj(2026, 12, 17, 13, 59)) is False
    assert pricing.is_peak_time(bj(2026, 12, 17, 14, 0)) is True
    assert pricing.is_peak_time(bj(2026, 12, 17, 17, 59)) is True
    assert pricing.is_peak_time(bj(2026, 12, 17, 18, 0)) is False
    assert pricing.is_peak_time(bj(2026, 12, 17, 23, 0)) is False


def test_weekends_are_off_peak(monkeypatch):
    monkeypatch.delenv("CN_HOLIDAYS", raising=False)
    # 2026-12-19 周六 / 2026-12-20 周日
    assert pricing.is_peak_time(bj(2026, 12, 19, 10, 0)) is False
    assert pricing.is_peak_time(bj(2026, 12, 19, 15, 0)) is False
    assert pricing.is_peak_time(bj(2026, 12, 20, 10, 0)) is False
    assert pricing.determine_tier(bj(2026, 12, 19, 10, 0)) == "off_peak"


def test_timezone_conversion_and_naive_utc():
    # UTC 02:00 = 北京 10:00（周四）→ 高峰
    assert pricing.is_peak_time(datetime(2026, 12, 17, 2, 0, tzinfo=timezone.utc)) is True
    # naive 时间按 UTC 处理
    assert pricing.is_peak_time(datetime(2026, 12, 17, 2, 0)) is True
    assert pricing.is_peak_time(datetime(2026, 12, 17, 4, 0)) is False  # 北京 12:00
    assert pricing.determine_tier(bj(2026, 12, 17, 10, 0)) == "peak"


def test_cn_holidays_env(monkeypatch):
    monkeypatch.setenv("CN_HOLIDAYS", "2026-12-17, 2026-12-18, not-a-date;2026-01-01")
    holidays = pricing.get_holidays()
    assert holidays == {"2026-12-17", "2026-12-18", "2026-01-01"}
    # 工作日但为节假日 → 空闲
    assert pricing.is_peak_time(bj(2026, 12, 17, 10, 0)) is False
    assert pricing.is_peak_time(bj(2026, 12, 18, 15, 0)) is False
    # 非节假日的工作日仍为高峰
    assert pricing.is_peak_time(bj(2026, 12, 16, 10, 0)) is True
    # 节假日仅在空闲日生效，周末本来就是空闲
    assert pricing.is_peak_time(bj(2026, 12, 17, 20, 0)) is False


# ---------------------------------------------------------------------------
# 模型成本
# ---------------------------------------------------------------------------
def test_compute_model_cost_off_peak_and_peak():
    usage = {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}
    off = pricing.compute_model_cost(usage, "off_peak")
    assert off["input_cache_miss_cost"] == 1.0
    assert off["input_cache_hit_cost"] == 0.0
    assert off["output_cost"] == 4.0
    assert off["cost"] == 5.0
    assert off["input_tokens"] == 1_000_000 and off["output_tokens"] == 1_000_000

    peak = pricing.compute_model_cost(usage, "peak")
    assert peak["input_cache_miss_cost"] == 2.0
    assert peak["output_cost"] == 8.0
    assert peak["cost"] == 10.0
    assert peak["tier"] == "peak"


def test_cached_tokens_not_double_billed():
    # 输入 1,000,000：命中 400,000，未命中 600,000；输出 1,000,000
    usage = {
        "prompt_tokens": 1_000_000,
        "completion_tokens": 1_000_000,
        "prompt_tokens_details": {"cached_tokens": 400_000},
    }
    off = pricing.compute_model_cost(usage, "off_peak")
    # 0.6*1 + 0.4*0.02 + 4.0 = 4.608
    assert off["cache_miss_tokens"] == 600_000
    assert off["cached_tokens"] == 400_000
    assert off["input_cache_miss_cost"] == 0.6
    assert off["input_cache_hit_cost"] == 0.008
    assert off["cost"] == 4.608

    peak = pricing.compute_model_cost(usage, "peak")
    # 0.6*2 + 0.4*0.04 + 8.0 = 9.216
    assert peak["cost"] == 9.216
    # 命中部分没有按全价重复计费
    assert peak["cost"] < pricing.compute_model_cost(
        {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}, "peak"
    )["cost"]


def test_usage_key_variants_and_cached_fallbacks():
    # input_tokens/output_tokens + prompt_cache_hit_tokens
    usage = {
        "input_tokens": 1000,
        "output_tokens": 500,
        "prompt_cache_hit_tokens": 200,
    }
    calc = pricing.compute_model_cost(usage, "off_peak")
    assert calc["input_tokens"] == 1000 and calc["output_tokens"] == 500
    assert calc["cached_tokens"] == 200 and calc["cache_miss_tokens"] == 800
    # 800/1e6*1 + 200/1e6*0.02 + 500/1e6*4 = 0.0008 + 0.000004 + 0.002 = 0.002804
    assert calc["cost"] == 0.002804

    # prompt_tokens_details 优先于 prompt_cache_hit_tokens
    usage2 = {
        "prompt_tokens": 1000,
        "completion_tokens": 0,
        "prompt_tokens_details": {"cached_tokens": 600},
        "prompt_cache_hit_tokens": 100,
    }
    assert pricing.extract_usage(usage2)["cached_tokens"] == 600

    # cached 超过 prompt 时截断，未命中不为负
    usage3 = {
        "prompt_tokens": 100,
        "completion_tokens": 0,
        "prompt_tokens_details": {"cached_tokens": 999},
    }
    t = pricing.extract_usage(usage3)
    assert t["cached_tokens"] == 100 and t["cache_miss_tokens"] == 0


def test_reasoning_tokens_included_in_completion_not_extra():
    usage = {
        "prompt_tokens": 0,
        "completion_tokens": 100,
        "completion_tokens_details": {"reasoning_tokens": 50},
    }
    calc = pricing.compute_model_cost(usage, "off_peak")
    assert calc["reasoning_tokens"] == 50
    assert calc["output_tokens"] == 100
    assert calc["cost"] == 0.0004  # 100/1e6*4；reasoning 不额外计费


def test_rounding_and_empty_usage():
    calc = pricing.compute_model_cost({"prompt_tokens": 1234, "completion_tokens": 567}, "off_peak")
    # 0.001234 + 0.002268 = 0.003502
    assert calc["cost"] == 0.003502
    assert calc["cost"] == round(calc["cost"], 6)
    assert pricing.compute_model_cost({}, "off_peak")["cost"] == 0.0
    assert pricing.compute_model_cost(None, "off_peak")["cost"] == 0.0
    # 非法 tier 回退空闲价
    assert pricing.compute_model_cost({"prompt_tokens": 1_000_000}, "weird")["cost"] == 1.0


# ---------------------------------------------------------------------------
# Search API 成本
# ---------------------------------------------------------------------------
def test_search_cost_rules():
    assert pricing.search_cost(0) == 0.0
    assert pricing.search_cost(1) == 0.005
    assert pricing.search_cost(6) == 0.005  # 单次成功请求固定 0.005，与结果数无关
    assert pricing.search_cost(1, requests=2) == 0.01
    assert pricing.search_cost(0, requests=0) == 0.0
    # 峰谷同价
    assert pricing.search_cost(1, tier="peak") == 0.005
    assert pricing.search_cost(1, tier="off_peak") == 0.005
    assert pricing.search_price_per_request("peak") == 0.005


# ---------------------------------------------------------------------------
# 快照与组合
# ---------------------------------------------------------------------------
def test_price_model_usage_snapshot_and_tier(monkeypatch):
    monkeypatch.delenv("CN_HOLIDAYS", raising=False)
    off_usage = {"prompt_tokens": 6000, "completion_tokens": 1000}
    off = pricing.price_model_usage(off_usage, bj(2026, 12, 17, 20, 0))
    assert off["tier"] == "off_peak"
    assert off["cost"] == 0.01
    snap = off["price_snapshot"]
    assert snap["tier"] == "off_peak"
    assert snap["applied"]["input_cache_miss_per_m"] == 1.0
    assert snap["peak"]["input_cache_miss_per_m"] == 2.0
    assert snap["raw_usage"] == off_usage
    assert snap["currency"] == "CNY"

    peak = pricing.price_model_usage(off_usage, bj(2026, 12, 17, 10, 0))
    assert peak["tier"] == "peak"
    # 6000/1e6*2 + 1000/1e6*8 = 0.012 + 0.008 = 0.02
    assert peak["cost"] == 0.02
    assert peak["price_snapshot"]["applied"]["output_per_m"] == 8.0


def test_price_search_request_and_billing_notes():
    now = bj(2026, 12, 17, 10, 0)  # 周四高峰
    priced = pricing.price_search_request(now)
    assert priced["tier"] == "peak"
    assert priced["cost"] == 0.005
    snap = priced["price_snapshot"]
    assert snap["purpose"] == "lookup_search"
    assert snap["search_per_request"] == 0.005
    assert "results 非空" in snap["billing_rule"]

    web_snap = pricing.build_price_snapshot("off_peak", purpose="lookup_web")
    assert "不另收工具费" in web_snap["billing_rule"]
    model_snap = pricing.build_price_snapshot("peak", purpose="lookup_extract", usage={"prompt_tokens": 1})
    assert model_snap["raw_usage"] == {"prompt_tokens": 1}
    assert model_snap["applied"]["output_per_m"] == 8.0


def test_is_peak_time_none_does_not_crash():
    # 不传时间时按当前时刻判断，只校验返回布尔值
    assert isinstance(pricing.is_peak_time(None), bool)
    assert pricing.determine_tier(None) in ("peak", "off_peak")
