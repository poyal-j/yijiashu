"""图书管理工具独立 DeepSeek API Key 的存取与解析。

设计目标（2026-12-23）：
- 图书管理工具只使用自己的 API Key，不再读取与 DSH 共用的 ``DEEPSEEK_API_KEY``；
- 优先级：界面配置（本机数据库 settings 表，键 ``ai_api_key``）> 专用环境变量 ``YIJIASHU_DEEPSEEK_API_KEY`` > 未配置；
- 明文 Key 只在服务端使用/保存，不进入日志、审计、API 响应；对外只给脱敏结果与来源。
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import Setting

SETTINGS_KEY_API_KEY = "ai_api_key"
API_KEY_ENV_NAME = "YIJIASHU_DEEPSEEK_API_KEY"
SHARED_ENV_NAME = "DEEPSEEK_API_KEY"
SOURCE_SETTINGS = "settings"
SOURCE_ENV = "env"
SOURCE_NONE = "none"


def normalize_api_key(value: str | None) -> str:
    return (value or "").strip()


def get_db_api_key(db: Session) -> str:
    row = db.get(Setting, SETTINGS_KEY_API_KEY)
    if row is None or not isinstance(row.value_json, dict):
        return ""
    return normalize_api_key(str(row.value_json.get("api_key") or ""))


def set_db_api_key(db: Session, api_key: str | None, actor_id: int | None = None) -> None:
    """保存界面配置的独立 Key；空字符串/None 表示清除（回退到专用环境变量）。"""
    key = normalize_api_key(api_key)
    row = db.get(Setting, SETTINGS_KEY_API_KEY)
    if not key:
        if row is not None:
            db.delete(row)
            db.flush()
        return
    if row is None:
        db.add(Setting(key=SETTINGS_KEY_API_KEY, value_json={"api_key": key}, updated_by=actor_id))
    else:
        row.value_json = {"api_key": key}
        row.updated_by = actor_id
    db.flush()


def resolve_api_key(db: Session | None = None, settings: object | None = None) -> tuple[str, str]:
    """返回 (明文 Key, 来源)。来源：settings / env / none。

    ``settings`` 可传入当前 Settings（worker 按任务传入；测试可注入专用 Key），
    不传时读取全局 get_settings()。
    """
    if db is not None:
        try:
            key = get_db_api_key(db)
        except Exception:  # 数据库异常时不阻塞环境变量回退
            key = ""
        if key:
            return key, SOURCE_SETTINGS
    current = settings if settings is not None else get_settings()
    env_key = normalize_api_key(getattr(current, "yijiashu_deepseek_api_key", "") or getattr(current, "deepseek_api_key", ""))
    if env_key:
        return env_key, SOURCE_ENV
    return "", SOURCE_NONE


def mask_api_key(key: str | None) -> str:
    raw = normalize_api_key(key)
    if not raw:
        return ""
    if len(raw) <= 8:
        return "••••••••"
    return f"{raw[:3]}{'•' * 8}{raw[-4:]}"


def api_key_source_label(source: str) -> str:
    return {
        SOURCE_SETTINGS: "界面配置（本工具独立 Key）",
        SOURCE_ENV: "专用环境变量 YIJIASHU_DEEPSEEK_API_KEY",
        SOURCE_NONE: "未配置",
    }.get(source, "未配置")


def key_configured(db: Session | None = None) -> bool:
    return bool(resolve_api_key(db)[0])
