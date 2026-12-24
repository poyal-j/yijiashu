"""V1.2 书架整理：多模态识别调用（DeepSeek 图片输入）。

- 复用现有图书工具专用 Key / deepseek-flash，关闭思考模式，JSON 输出；
- 候选清单来自整理任务的应到快照（不显示当前所在层，避免按旧位置猜测）；
- 只发送裁剪后的目标层照片；保存原始响应与 token/费用估算；
- 任何模型结果都先进入草稿，人工校对后才能应用。
"""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from ..config import get_settings
from ..errors import AppError
from .ai_key import resolve_api_key

PROMPT_VERSION = "rearrange_v1"


def _author_text(item: dict) -> str:
    authors = item.get("authors") or []
    names: list[str] = []
    for a in authors:
        if isinstance(a, dict):
            name = str(a.get("name") or "").strip()
        else:
            name = str(a).strip()
        if name:
            names.append(name)
    return "、".join(names) or "—"


def candidate_lines(candidates: list[dict]) -> str:
    lines: list[str] = []
    for c in candidates:
        lines.append(
            f"E{c['edition_id']} | {c.get('title') or '（书名待补充）'} | 作者:{_author_text(c)} | "
            f"ISBN:{c.get('isbn13') or '—'} | 本范围登记册数:{c.get('copies', 1)}"
        )
    return "\n".join(lines)


def build_prompt(level_code: str, candidates: list[dict], *, part: str | None = None) -> str:
    part_text = ""
    if part:
        part_text = (
            f"\n- 这张照片是目标层 {level_code} 的其中一张（{part}）；同层有多张照片时按左→右顺序拍摄、相邻照片有重叠。"
            "只识别本张照片里可见的书脊，不要臆测照片外的书；重叠处由系统合并。"
        )
    return f"""你是图书馆书架整理助手。图书馆刚做过一次业务调整：书籍可能跨层、跨架移动，旧位置已不可靠。请只根据这张照片识别【目标层位 {level_code}】当前从左到右摆的是哪些书。

【目标层与照片】
- 这张照片已裁到目标层 {level_code} 这一层（画面里基本只有这一层书）；照片里仍可能残留少量邻层书脊，请忽略非目标层。
- 不要参考旧位置，也不要预设数量；请按实际照片逐本识别，不要漏、不要凑数、不要虚构。{part_text}

【本次整理候选书清单】（本范围调整前登记的书目，每个书目一行；同一书目只列一次；只能从这份清单里选候选，不能编造 ID 或书名）
{candidate_lines(candidates)}

【任务】
1. 从左到右逐个识别照片中的每一本实体书（书脊/书侧面），包括很薄、无字、被遮挡、反光的册子。
2. 对每个位置，尽量读出书脊上的文字（书名、作者、丛书/分册、出版社等），再从候选清单中选出最可能匹配的一本：
   - 只输出候选清单里的 ID（如 E407）；不要输出清单外的 ID。
   - 清晰匹配填 ID；字迹模糊但可推测也填 ID，confidence 降为 medium/low；信息不足/太薄无字/可能是馆藏外新书 → candidate_id=null，并在 unknown_reason 说明。
   - 同一候选书出现多次（多册同书）时，每个位置各列一行；按实际出现次数列出。
   - 严格按从左到右顺序；不要漏掉左端/右端/阴影里的书。
3. 只返回一个 JSON 对象，不要 Markdown 代码块或额外说明，结构如下：
{{
  "level": "{level_code}",
  "observed_count": <整数，本张照片识别到的位置数>,
  "books": [
    {{"position": 1, "spine_text": "书脊上读到的文字", "candidate_id": "E407" 或 null, "confidence": "high"|"medium"|"low", "is_thin": true/false, "unknown_reason": "", "bbox": [x1,y1,x2,y2]}}
  ],
  "notes": "漏识别、遮挡、相邻层、疑似馆藏外新书等说明（简短）"
}}
"""


def _parse_candidate_id(raw: Any, valid_ids: set[int]) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw in valid_ids else None
    text = str(raw).strip()
    match = re.fullmatch(r"E?(\d+)", text, flags=re.IGNORECASE)
    if not match:
        return None
    value = int(match.group(1))
    return value if value in valid_ids else None


def _normalize_books(parsed: dict, candidates: list[dict]) -> list[dict]:
    valid_ids = {int(c["edition_id"]) for c in candidates}
    raw_books = parsed.get("books")
    if not isinstance(raw_books, list):
        return []
    normalized: list[dict] = []
    for idx, book in enumerate(raw_books):
        if not isinstance(book, dict):
            continue
        cid = _parse_candidate_id(book.get("candidate_id"), valid_ids)
        unknown_reason = str(book.get("unknown_reason") or "").strip()
        if book.get("candidate_id") is not None and cid is None and not unknown_reason:
            unknown_reason = "模型返回了候选清单之外的 ID，已作待确认处理"
        confidence = str(book.get("confidence") or "").strip().lower()
        if confidence not in {"high", "medium", "low"}:
            confidence = "low" if cid is None else "medium"
        bbox = book.get("bbox")
        if not (isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox)):
            bbox = None
        else:
            bbox = [max(0, min(1000, int(v))) for v in bbox]
        normalized.append(
            {
                "position": int(book.get("position") or (idx + 1)),
                "spine_text": str(book.get("spine_text") or "")[:1000],
                "candidate_id": cid,
                "confidence": confidence,
                "is_thin": bool(book.get("is_thin")),
                "unknown_reason": unknown_reason[:500],
                "bbox": bbox,
            }
        )
    normalized.sort(key=lambda b: (b["position"],))
    for i, b in enumerate(normalized, start=1):
        b["position"] = i
    return normalized


def _estimate_cost(usage: dict) -> float:
    settings = get_settings()
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    return round(
        prompt / 1_000_000 * settings.rearrange_input_price_per_m_cny
        + completion / 1_000_000 * settings.rearrange_output_price_per_m_cny,
        6,
    )


def recognize(
    db: Session,
    image_bytes: bytes,
    level_code: str,
    candidates: list[dict],
    *,
    part: str | None = None,
) -> dict:
    """调用视觉模型识别一张裁剪图；返回规范化 books、usage、cost、model、prompt_version、raw。"""
    settings = get_settings()
    key, source = resolve_api_key(db, settings)
    if not key:
        raise AppError(
            422,
            "REARRANGE_AI_KEY_MISSING",
            "尚未配置 AI API Key，无法识别层位照片；请先到「我的 → AI 服务与用量」配置独立 API Key",
        )
    prompt = build_prompt(level_code, candidates, part=part)
    b64 = base64.b64encode(image_bytes).decode("ascii")
    payload = {
        "model": settings.deepseek_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"}},
                ],
            }
        ],
        "temperature": 0.1,
        "max_tokens": int(settings.rearrange_vision_max_tokens),
        "response_format": {"type": "json_object"},
        # 必须关闭思考模式：默认开启会消耗大量 reasoning tokens，可能输出被截断、拿不到 JSON
        "thinking": {"type": "disabled"},
    }
    url = settings.deepseek_base_url.rstrip("/") + "/chat/completions"
    last_error = ""
    data: dict | None = None
    for attempt in range(2):
        try:
            with httpx.Client(timeout=settings.rearrange_recognize_timeout_seconds) as client:
                resp = client.post(url, json=payload, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
            if resp.status_code != 200:
                last_error = f"HTTP {resp.status_code}: {resp.text[:300]}"
                if resp.status_code in {400, 401, 403, 404}:
                    break
                time.sleep(1.2)
                continue
            data = resp.json()
            break
        except (httpx.TimeoutException, httpx.NetworkError, httpx.HTTPError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt == 0:
                time.sleep(1.2)
                continue
            break
    if data is None:
        raise AppError(502, "REARRANGE_RECOGNIZE_FAILED", f"识别服务暂时不可用，请稍后重试（{last_error[:160]}）")
    content = ""
    try:
        content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        parsed = json.loads(content)
    except Exception as exc:  # noqa: BLE001
        raise AppError(
            502,
            "REARRANGE_RECOGNIZE_BAD_JSON",
            "识别结果格式异常，请重试或调整照片后再识别",
            {"finish_reason": (data.get("choices") or [{}])[0].get("finish_reason"), "error": str(exc)[:200]},
        )
    if not isinstance(parsed, dict):
        raise AppError(502, "REARRANGE_RECOGNIZE_BAD_JSON", "识别结果不是结构化对象，请重试")
    books = _normalize_books(parsed, candidates)
    usage = data.get("usage") or {}
    return {
        "books": books,
        "observed_count": parsed.get("observed_count"),
        "notes": str(parsed.get("notes") or "")[:2000],
        "usage": usage,
        "cost_cny": _estimate_cost(usage),
        "model": settings.deepseek_model,
        "prompt_version": PROMPT_VERSION,
        "raw": {"choices": data.get("choices"), "usage": usage, "model": data.get("model")},
    }


def image_bytes_for_path(path: Path) -> bytes:
    return path.read_bytes()
