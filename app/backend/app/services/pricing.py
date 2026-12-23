"""DeepSeek 价格、峰谷时段与成本估算（估算值，以服务商账单为准）。

口径（见 constants.PRICING_2026_12）：
- 计费时段按北京时间（Asia/Shanghai）：
  工作日（周一至周五）09:00–12:00、14:00–18:00 为高峰；其余时段与周末、法定节假日为空闲。
- 法定节假日可通过环境变量 ``CN_HOLIDAYS`` 配置（逗号分隔的 YYYY-MM-DD，视为空闲日）。
- 模型：输入缓存未命中 = prompt - cached；缓存命中按 cache hit 单价；输出按 output 单价。
  reasoning_tokens 已包含在 completion_tokens 中，不重复计费。
- Search API：每次成功请求（HTTP 200 且 results 非空）0.005 元；服务端联网工具不另收工具费。
"""
from __future__ import annotations

import os
import re
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from ..constants import DEFAULT_TIMEZONE, PRICING_2026_12

SHANGHAI_TZ = ZoneInfo(DEFAULT_TIMEZONE)

# 高峰时段（北京时间，左闭右开）
PEAK_WINDOWS: tuple[tuple[time, time], ...] = (
    (time(9, 0), time(12, 0)),
    (time(14, 0), time(18, 0)),
)

PRICING_VERSION = "2026-12"
_DEFAULT_SEARCH_PRICE = 0.005
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ---------------------------------------------------------------------------
# 时段
# ---------------------------------------------------------------------------
def _as_utc(dt: datetime | None) -> datetime:
    """把输入时间统一成 aware UTC；naive 时间按 UTC 处理。"""
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_holidays() -> set[str]:
    """读取环境变量 CN_HOLIDAYS（逗号/分号分隔的 YYYY-MM-DD），非法项忽略。"""
    raw = os.environ.get("CN_HOLIDAYS", "") or ""
    result: set[str] = set()
    for part in re.split(r"[,;，；\s]+", raw):
        item = part.strip()
        if _DATE_RE.match(item):
            result.add(item)
    return result


def is_holiday(now_utc: datetime | None = None, *, holidays: set[str] | None = None) -> bool:
    """判断北京时间当天是否为配置的空闲日（法定节假日）。"""
    local = _as_utc(now_utc).astimezone(SHANGHAI_TZ)
    days = holidays if holidays is not None else get_holidays()
    return local.strftime("%Y-%m-%d") in days


def is_peak_time(now_utc: datetime | None = None) -> bool:
    """是否处于高峰计费时段（北京时间工作日 9:00–12:00、14:00–18:00，节假日除外）。"""
    dt = _as_utc(now_utc)
    local = dt.astimezone(SHANGHAI_TZ)
    if is_holiday(dt):
        return False
    if local.weekday() >= 5:  # 周六、周日为空闲
        return False
    now_t = local.timetz().replace(tzinfo=None)
    return any(start <= now_t < end for start, end in PEAK_WINDOWS)


def determine_tier(now_utc: datetime | None = None) -> str:
    """返回 "peak" 或 "off_peak"。"""
    return "peak" if is_peak_time(now_utc) else "off_peak"


# ---------------------------------------------------------------------------
# 价格表
# ---------------------------------------------------------------------------
def prices_for_tier(tier: str) -> dict:
    """返回指定时段的价格表副本；tier 非法时回退为空闲价。"""
    table = PRICING_2026_12.get(tier) if tier in ("peak", "off_peak") else None
    if not isinstance(table, dict):
        table = PRICING_2026_12["off_peak"]
    return dict(table)


def search_price_per_request(tier: str = "off_peak") -> float:
    price = prices_for_tier(tier).get("search_per_request")
    try:
        value = float(price)
    except (TypeError, ValueError):
        value = _DEFAULT_SEARCH_PRICE
    return value if value > 0 else _DEFAULT_SEARCH_PRICE


def search_cost(results_count: int = 1, *, requests: int | None = None, tier: str | None = None) -> float:
    """Search API 成本估算。

    - ``results_count``：本次搜索结果条数；HTTP 200 且 results 非空才计费一次（0.005 元）。
    - ``requests``：显式指定成功请求次数（用于一次任务多次搜索汇总），优先于 results_count。
    - ``tier``：兼容参数（Search API 峰谷同价，均为 0.005 元/次）。
    """
    unit = search_price_per_request(tier or "off_peak")
    if requests is not None:
        n = max(0, int(requests))
        return round(unit * n, 6)
    try:
        count = int(results_count or 0)
    except (TypeError, ValueError):
        count = 0
    return round(unit, 6) if count > 0 else 0.0


# ---------------------------------------------------------------------------
# 用量解析与模型成本
# ---------------------------------------------------------------------------
def _to_int(value, default: int = 0) -> int:
    try:
        if value is None or isinstance(value, bool):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def extract_usage(usage: dict | None) -> dict:
    """从 API 返回的 usage 中提取原始 token 数。

    兼容 prompt_tokens/completion_tokens 与 input_tokens/output_tokens；
    cached 取 prompt_tokens_details.cached_tokens 或 prompt_cache_hit_tokens。
    """
    usage = usage if isinstance(usage, dict) else {}
    prompt = usage.get("prompt_tokens")
    if prompt is None:
        prompt = usage.get("input_tokens", 0)
    output = usage.get("completion_tokens")
    if output is None:
        output = usage.get("output_tokens", 0)
    prompt = max(0, _to_int(prompt))
    output = max(0, _to_int(output))

    cached = None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        cached = _to_int(details.get("cached_tokens"))
    if cached is None:
        cached = _to_int(usage.get("prompt_cache_hit_tokens"))
    cached = max(0, min(cached, prompt))

    reasoning = 0
    c_details = usage.get("completion_tokens_details")
    if isinstance(c_details, dict):
        reasoning = max(0, _to_int(c_details.get("reasoning_tokens")))
    if reasoning == 0:
        reasoning = max(0, _to_int(usage.get("reasoning_tokens")))

    return {
        "input_tokens": prompt,
        "output_tokens": output,
        "cached_tokens": cached,
        "cache_miss_tokens": prompt - cached,
        "reasoning_tokens": reasoning,
        "total_tokens": prompt + output,
    }


def compute_model_cost(usage: dict | None, tier: str) -> dict:
    """按返回用量与时段计算模型调用成本（元，保留 6 位小数）。

    未命中输入 = prompt - cached；命中输入按 cache hit 单价；输出按 output 单价。
    返回包含 token 原始数、各项费用、合计与价格快照字段。
    """
    tier = tier if tier in ("peak", "off_peak") else "off_peak"
    prices = prices_for_tier(tier)
    tokens = extract_usage(usage)
    miss = tokens["cache_miss_tokens"]
    hit = tokens["cached_tokens"]
    out = tokens["output_tokens"]

    miss_price = float(prices["input_cache_miss_per_m"])
    hit_price = float(prices["input_cache_hit_per_m"])
    out_price = float(prices["output_per_m"])

    miss_cost = miss / 1_000_000 * miss_price
    hit_cost = hit / 1_000_000 * hit_price
    out_cost = out / 1_000_000 * out_price
    total = miss_cost + hit_cost + out_cost

    return {
        "tier": tier,
        "currency": PRICING_2026_12.get("currency", "CNY"),
        "model": PRICING_2026_12.get("model", "deepseek-flash"),
        "input_tokens": tokens["input_tokens"],
        "output_tokens": tokens["output_tokens"],
        "cached_tokens": tokens["cached_tokens"],
        "cache_miss_tokens": miss,
        "reasoning_tokens": tokens["reasoning_tokens"],
        "total_tokens": tokens["total_tokens"],
        "input_cache_miss_cost": round(miss_cost, 6),
        "input_cache_hit_cost": round(hit_cost, 6),
        "output_cost": round(out_cost, 6),
        "cost": round(total, 6),
        "prices": prices,
    }


def build_price_snapshot(tier: str, *, purpose: str = "model", usage: dict | None = None) -> dict:
    """生成写入 ai_usage.price_snapshot_json 的价格快照（含时段与适用单价）。"""
    tier = tier if tier in ("peak", "off_peak") else "off_peak"
    prices = prices_for_tier(tier)
    base = PRICING_2026_12
    snapshot = {
        "pricing_version": PRICING_VERSION,
        "currency": base.get("currency", "CNY"),
        "model": base.get("model", "deepseek-flash"),
        "tier": tier,
        "purpose": purpose,
        "peak": dict(base.get("peak") or {}),
        "off_peak": dict(base.get("off_peak") or {}),
        "applied": prices,
        "search_per_request": prices.get("search_per_request"),
        "fetch_per_request": prices.get("fetch_per_request"),
        "timezone": DEFAULT_TIMEZONE,
        "note": base.get("note", ""),
    }
    if purpose == "lookup_search":
        snapshot["billing_rule"] = "Search API 每次成功请求（HTTP 200 且 results 非空）计 0.005 元；空结果不计费"
    elif purpose == "lookup_web":
        snapshot["billing_rule"] = "服务端联网搜索/抓取不另收工具费；仅按模型 token 计费（搜索结果计入输入 token）"
    else:
        snapshot["billing_rule"] = "按模型返回 usage 计费：未命中输入=prompt-cached，命中输入按 cache hit，输出按 output"
    if usage is not None:
        snapshot["raw_usage"] = usage
    return snapshot


def price_model_usage(usage: dict | None, now_utc: datetime | None = None, *, purpose: str = "lookup_extract") -> dict:
    """一次性完成：时段判定 + 成本计算 + 价格快照。"""
    tier = determine_tier(now_utc)
    calc = compute_model_cost(usage, tier)
    calc["price_snapshot"] = build_price_snapshot(tier, purpose=purpose, usage=usage if isinstance(usage, dict) else None)
    return calc


def price_search_request(now_utc: datetime | None = None) -> dict:
    """Search API 单次成功请求的计费信息（tier/price/snapshot）。"""
    tier = determine_tier(now_utc)
    price = search_cost(1, tier=tier)
    return {
        "tier": tier,
        "cost": price,
        "price_snapshot": build_price_snapshot(tier, purpose="lookup_search"),
    }
