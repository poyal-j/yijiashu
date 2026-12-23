"""DeepSeek HTTP 客户端：Search API + Chat Completions（JSON 模式 / 服务端联网工具）。

要点：
- API Key 只从图书管理工具自己的配置读取（界面配置或专用环境变量 YIJIASHU_DEEPSEEK_API_KEY；worker 按任务注入），
  绝不写入日志、异常文本或响应；不读取与 DSH 共用的 DEEPSEEK_API_KEY；
- 复用 httpx.Client（可由 worker 注入一个共享客户端，便于连接复用与测试 MockTransport）；
- 错误分级：超时 / 传输 / 429 / 5xx / 响应解析失败 / 空内容 / JSON 解析失败 / 结构校验失败可重试；
  400 / 401 / 402 / 403 / 404 等不可重试，直接失败；
- 不记录完整提示词与响应原文到日志。
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..config import Settings

logger = logging.getLogger("yijiashu.deepseek")

DEFAULT_MAX_TOKENS = 6144
DEFAULT_TEMPERATURE = 0.1
DEFAULT_SEARCH_COUNT = 8
DEFAULT_USER_AGENT = "yijiashu-backend/1.0 (+book-lookup)"

_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------
class DeepSeekError(Exception):
    """DeepSeek 调用或模型输出错误（带重试分类与面向用户的中文说明）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "deepseek_error",
        retryable: bool = False,
        status_code: int | None = None,
        user_message: str | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.retryable = bool(retryable)
        self.status_code = status_code
        self.user_message = user_message or message
        self.detail = detail
        # 失败时由 lookup 附加，供 worker 写失败的 LookupResult（不参与日志）
        self.raw_ai_json: dict | None = None
        self.search_queries: list[str] = []
        self.sources_raw: list[dict] = []
        self.prompt_version: str | None = None
        self.mode: str | None = None

    def __repr__(self) -> str:  # pragma: no cover - 调试友好
        return f"DeepSeekError(code={self.code!r}, retryable={self.retryable}, status={self.status_code!r})"


class AIResponseError(DeepSeekError):
    """模型返回内容层面的错误（空内容 / JSON 解析失败 / 结构校验失败），默认可重试。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_response",
        retryable: bool = True,
        user_message: str | None = None,
        raw_content: str | None = None,
    ) -> None:
        super().__init__(message, code=code, retryable=retryable, user_message=user_message)
        self.raw_content = raw_content


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def redact_secret(text: str | None, secret: str | None) -> str:
    """把文本中可能出现的 API Key 替换为 ***（日志/错误摘要兜底）。"""
    out = "" if text is None else str(text)
    if secret and len(secret) >= 6:
        out = out.replace(secret, "***")
    return out


def _join_url(base_url: str, path: str) -> str:
    base = (base_url or "https://api.deepseek.com").strip().rstrip("/")
    if not base:
        base = "https://api.deepseek.com"
    if base.endswith("/v1") and path.startswith("/v1/"):
        base = base[: -len("/v1")]
    if not path.startswith("/"):
        path = "/" + path
    return base + path


def _content_to_text(content: Any) -> str:
    """把 message.content 转成纯文本（兼容字符串与多段 content 数组）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return str(content)


def _try_json(text: str) -> dict | None:
    if not text or not text.strip():
        return None
    try:
        obj = json.loads(text)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def extract_json_object(text: str | None) -> dict | None:
    """从模型输出中尽力提取 JSON 对象。

    容忍：Markdown 代码围栏（```json ... ```）、前后解释文字、BOM/空白。
    返回 dict；无法解析或顶层不是对象时返回 None。
    """
    if not isinstance(text, str):
        return None
    s = text.strip().lstrip("\ufeff")
    if not s:
        return None

    # 1) 直接解析
    obj = _try_json(s)
    if obj is not None:
        return obj

    # 2) Markdown 围栏内容
    for match in _FENCE_RE.finditer(s):
        obj = _try_json(match.group(1).strip())
        if obj is not None:
            return obj

    # 3) 从每个 '{' 起尝试 raw_decode（容忍前后杂文字）
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        pos = s.find("{", idx)
        if pos < 0:
            break
        try:
            obj, _end = decoder.raw_decode(s, pos)
        except Exception:
            idx = pos + 1
            continue
        if isinstance(obj, dict):
            return obj
        idx = pos + 1
    return None


@dataclass
class ChatResult:
    content: str = ""
    usage: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)
    finish_reason: str | None = None
    server_tool_calls: list | None = None
    reasoning_content: str | None = None
    model: str | None = None


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------
class DeepSeekClient:
    """DeepSeek API 客户端（Search API + Chat Completions）。

    - 传入 ``http_client`` 时复用它且不负责关闭；否则自行创建/关闭 ``httpx.Client``。
    - ``transport`` 仅便于测试（httpx.MockTransport）；生产不传。
    """

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._api_key = (settings.deepseek_api_key or "").strip()
        self.base_url = settings.deepseek_base_url or "https://api.deepseek.com"
        self.model = settings.deepseek_model or "deepseek-flash"
        self._owns_client = http_client is None
        if http_client is not None:
            self.http_client = http_client
        else:
            timeout = httpx.Timeout(float(settings.lookup_timeout_seconds or 120.0), connect=10.0)
            kwargs: dict[str, Any] = {
                "timeout": timeout,
                "follow_redirects": False,
                "headers": {"User-Agent": DEFAULT_USER_AGENT},
            }
            if transport is not None:
                kwargs["transport"] = transport
            self.http_client = httpx.Client(**kwargs)

    # -- 生命周期 ---------------------------------------------------------
    def close(self) -> None:
        if self._owns_client:
            try:
                self.http_client.close()
            except Exception:  # pragma: no cover - 关闭失败不影响主流程
                pass

    def __enter__(self) -> "DeepSeekClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- 配置 -------------------------------------------------------------
    def set_api_key(self, api_key: str | None) -> None:
        """运行时更新 Key（worker 每个任务从数据库/专用环境变量解析后注入，无需重启）。"""
        self._api_key = (api_key or "").strip()

    @property
    def api_key_configured(self) -> bool:
        return bool(self._api_key)

    def _default_max_tokens(self) -> int:
        raw = getattr(self.settings, "lookup_max_tokens", None)
        if raw is None:
            raw = os.environ.get("LOOKUP_MAX_TOKENS")
        try:
            value = int(raw) if raw is not None else DEFAULT_MAX_TOKENS
        except (TypeError, ValueError):
            value = DEFAULT_MAX_TOKENS
        return min(max(value, 256), 16384)

    def _default_temperature(self) -> float:
        raw = getattr(self.settings, "lookup_temperature", None)
        if raw is None:
            raw = os.environ.get("LOOKUP_TEMPERATURE")
        try:
            value = float(raw) if raw is not None else DEFAULT_TEMPERATURE
        except (TypeError, ValueError):
            value = DEFAULT_TEMPERATURE
        return min(max(value, 0.0), 1.0)

    # -- 底层请求 ---------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": DEFAULT_USER_AGENT,
        }

    def _timeout_for(self, kind: str) -> float:
        if kind == "search":
            value = float(getattr(self.settings, "search_timeout_seconds", 30.0) or 30.0)
        else:
            value = float(getattr(self.settings, "lookup_timeout_seconds", 120.0) or 120.0)
        return max(1.0, value)

    def _raise_http(self, resp: httpx.Response, *, kind: str) -> None:
        status = int(resp.status_code)
        code = ""
        detail = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                err = body.get("error")
                if isinstance(err, dict):
                    code = str(err.get("code") or err.get("type") or "")
                    detail = str(err.get("message") or "")
                elif err:
                    detail = str(err)
                if not detail:
                    detail = str(body.get("message") or "")
        except Exception:
            try:
                detail = resp.text[:200]
            except Exception:
                detail = ""
        detail = redact_secret(detail, self._api_key)[:300]
        suffix = f"（{code or status}）" if (code or status) else ""
        logger.warning(
            "DeepSeek HTTP 错误 kind=%s status=%s code=%s detail=%s", kind, status, code or "-", detail or "-"
        )

        if status in (401, 403):
            raise DeepSeekError(
                f"AI 服务鉴权失败（HTTP {status}）",
                code="auth_failed",
                retryable=False,
                status_code=status,
                user_message="AI 服务鉴权失败，请检查图书管理工具独立 API Key（我的 → AI 服务与用量，或专用环境变量 YIJIASHU_DEEPSEEK_API_KEY；不再读取共用的 DEEPSEEK_API_KEY）",
                detail=detail,
            )
        if status == 402:
            raise DeepSeekError(
                "AI 服务账户余额不足（HTTP 402）",
                code="insufficient_balance",
                retryable=False,
                status_code=status,
                user_message="AI 服务账户余额不足，请检查 DeepSeek 账户余额后重试",
                detail=detail,
            )
        if status == 400:
            raise DeepSeekError(
                f"AI 服务请求参数错误（HTTP 400）{suffix}",
                code="bad_request",
                retryable=False,
                status_code=status,
                user_message="AI 服务请求参数错误（400），请稍后重试或联系管理员",
                detail=detail,
            )
        if status in (404, 405):
            raise DeepSeekError(
                f"AI 服务接口不存在（HTTP {status}）",
                code="endpoint_not_found",
                retryable=False,
                status_code=status,
                user_message="AI 服务接口不可用，请检查服务端 DEEPSEEK_BASE_URL 配置",
                detail=detail,
            )
        if status in (408, 409, 425, 429):
            if status == 429:
                msg = "AI 服务请求过于频繁（429）"
                user_msg = "AI 服务请求过于频繁（429），请稍后重试"
            else:
                msg = f"AI 服务请求暂时失败（HTTP {status}）"
                user_msg = msg
            raise DeepSeekError(
                msg, code="rate_limited" if status == 429 else "retryable_http", retryable=True,
                status_code=status, user_message=user_msg, detail=detail,
            )
        if 500 <= status < 600:
            raise DeepSeekError(
                f"AI 服务暂时不可用（HTTP {status}）",
                code="server_error",
                retryable=True,
                status_code=status,
                user_message=f"AI 服务暂时不可用（{status}），请稍后重试",
                detail=detail,
            )
        raise DeepSeekError(
            f"AI 服务请求失败（HTTP {status}）",
            code="http_error",
            retryable=False,
            status_code=status,
            user_message=f"AI 服务请求失败（{status}），请稍后重试或联系管理员",
            detail=detail,
        )

    def _post(self, path: str, payload: dict, *, kind: str, timeout: float | None = None) -> dict:
        if not self._api_key:
            raise DeepSeekError(
                "图书管理工具未配置独立 API Key（设置项或 YIJIASHU_DEEPSEEK_API_KEY）",
                code="not_configured",
                retryable=False,
                user_message="未配置图书管理工具独立 API Key，请在「我的 → AI 服务与用量」配置新的专用 Key（或设置 YIJIASHU_DEEPSEEK_API_KEY；不再读取与 DSH 共用的 DEEPSEEK_API_KEY）",
            )
        url = _join_url(self.base_url, path)
        req_timeout = timeout if timeout is not None else self._timeout_for(kind)
        try:
            resp = self.http_client.post(url, json=payload, headers=self._headers(), timeout=req_timeout)
        except httpx.TimeoutException as exc:
            logger.warning("DeepSeek 请求超时 kind=%s timeout=%s", kind, req_timeout)
            raise DeepSeekError(
                f"AI 服务请求超时（{kind}，{req_timeout:g}s）",
                code="timeout",
                retryable=True,
                user_message="AI 服务响应超时",
            ) from exc
        except httpx.TransportError as exc:
            logger.warning("DeepSeek 传输错误 kind=%s err=%s", kind, type(exc).__name__)
            raise DeepSeekError(
                f"无法连接 AI 服务（{type(exc).__name__}）",
                code="transport_error",
                retryable=True,
                user_message="无法连接 AI 服务，请检查网络后重试",
            ) from exc
        except httpx.HTTPError as exc:  # pragma: no cover - 兜底
            logger.warning("DeepSeek HTTP 客户端错误 kind=%s err=%s", kind, type(exc).__name__)
            raise DeepSeekError(
                f"AI 服务请求失败（{type(exc).__name__}）",
                code="transport_error",
                retryable=True,
                user_message="AI 服务请求失败，请稍后重试",
            ) from exc

        if resp.status_code != 200:
            self._raise_http(resp, kind=kind)

        try:
            data = resp.json()
        except Exception as exc:
            logger.warning("DeepSeek 响应不是合法 JSON kind=%s", kind)
            raise AIResponseError(
                "AI 服务返回的响应不是合法 JSON",
                code="invalid_response",
                retryable=True,
                user_message="AI 服务返回了无法解析的响应",
            ) from exc
        if not isinstance(data, dict):
            raise AIResponseError(
                "AI 服务响应结构异常（顶层不是对象）",
                code="invalid_response",
                retryable=True,
                user_message="AI 服务返回了无法解析的响应",
            )
        return data

    # -- Search API -------------------------------------------------------
    def search(
        self,
        query: str,
        *,
        count: int = DEFAULT_SEARCH_COUNT,
        need_content: bool = True,
        ori_question: str | None = None,
    ) -> list[dict]:
        """调用 DeepSeek Search API（POST /v1/tools/search），返回 results 列表。

        - HTTP 200 且 results 非空 = 一次成功请求（由调用方写 ai_usage 0.005 元）；
        - results 为空列表时返回 []，调用方按 not_found 处理且不计费。
        """
        payload: dict[str, Any] = {
            "query": query,
            "count": int(count),
            "need_content": bool(need_content),
        }
        if ori_question:
            payload["ori_question"] = ori_question
        data = self._post("/v1/tools/search", payload, kind="search")
        results = data.get("results")
        if results is None:
            raise AIResponseError(
                "Search API 响应缺少 results 字段",
                code="invalid_response",
                retryable=True,
                user_message="AI 检索服务返回了无法解析的响应",
            )
        if not isinstance(results, list):
            raise AIResponseError(
                "Search API 响应的 results 不是数组",
                code="invalid_response",
                retryable=True,
                user_message="AI 检索服务返回了无法解析的响应",
            )
        return [item for item in results if isinstance(item, dict)]

    # -- Chat Completions --------------------------------------------------
    def _chat(
        self,
        messages: list[dict],
        *,
        response_format: dict | None = None,
        tools: list[dict] | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> ChatResult:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "thinking": {"type": "disabled"},
            "temperature": self._default_temperature() if temperature is None else float(temperature),
            "max_tokens": self._default_max_tokens() if max_tokens is None else int(max_tokens),
            "stream": False,
        }
        if response_format is not None:
            payload["response_format"] = response_format
        if tools is not None:
            payload["tools"] = tools

        data = self._post("/chat/completions", payload, kind="chat")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise AIResponseError(
                "AI 服务响应缺少 choices",
                code="invalid_response",
                retryable=True,
                user_message="AI 服务返回了无法解析的响应",
            )
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        content = _content_to_text(message.get("content"))
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        server_tool_calls = message.get("server_tool_calls")
        if not isinstance(server_tool_calls, list):
            server_tool_calls = None
        reasoning = message.get("reasoning_content")
        return ChatResult(
            content=content,
            usage=usage,
            raw=data,
            finish_reason=choice.get("finish_reason"),
            server_tool_calls=server_tool_calls,
            reasoning_content=reasoning if isinstance(reasoning, str) else None,
            model=str(data.get("model") or self.model),
        )

    def chat_json(
        self,
        messages: list[dict],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> ChatResult:
        """结构化核对（JSON Output）：response_format=json_object，thinking disabled。"""
        result = self._chat(
            messages,
            response_format={"type": "json_object"},
            max_tokens=max_tokens,
            temperature=temperature,
        )
        if not (result.content or "").strip():
            raise AIResponseError(
                "模型返回内容为空",
                code="empty_content",
                retryable=True,
                user_message="模型返回内容为空",
                raw_content="",
            )
        return result

    def chat_web_tools(
        self,
        messages: list[dict],
        *,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> ChatResult:
        """实验模式：服务端联网搜索工具 + 单次核对（不使用 response_format）。"""
        result = self._chat(
            messages,
            tools=[{"type": "deepseek_web_search"}],
            response_format=None,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        if not (result.content or "").strip():
            raise AIResponseError(
                "模型返回内容为空",
                code="empty_content",
                retryable=True,
                user_message="模型返回内容为空",
                raw_content=result.content or "",
            )
        return result
