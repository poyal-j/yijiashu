"""图书管理工具独立 DeepSeek API Key：专用环境变量、界面配置、脱敏、优先级、worker 注入。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
from sqlalchemy import select

from app.config import Settings
from app.db import SessionLocal
from app.models import AuditLog
from app.services import ai_key as ai_key_module
from app.services.ai_key import (
    get_db_api_key,
    mask_api_key,
    resolve_api_key,
    set_db_api_key,
)
from app.services.deepseek import DeepSeekClient
from app.worker import _apply_effective_api_key
from tests.conftest import CSRF


def test_config_reads_only_dedicated_env_not_shared(monkeypatch):
    """不再读取与 DSH 共用的 DEEPSEEK_API_KEY；只认 YIJIASHU_DEEPSEEK_API_KEY。"""
    monkeypatch.delenv("YIJIASHU_DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-shared-with-dsh")
    s = Settings(_env_file=None)
    assert s.yijiashu_deepseek_api_key == "" and s.deepseek_api_key == ""

    monkeypatch.setenv("YIJIASHU_DEEPSEEK_API_KEY", "sk-dedicated-only")
    s = Settings(_env_file=None)
    assert s.yijiashu_deepseek_api_key == "sk-dedicated-only" and s.deepseek_api_key == "sk-dedicated-only"

    # 测试/脚本按专用字段名初始化
    s = Settings(_env_file=None, yijiashu_deepseek_api_key="sk-explicit")
    assert s.deepseek_api_key == "sk-explicit"


def test_resolve_api_key_priority_db_env_none(db, monkeypatch):
    monkeypatch.setattr(
        ai_key_module,
        "get_settings",
        lambda: SimpleNamespace(deepseek_api_key="sk-env-key-12345678"),
    )
    assert resolve_api_key(db) == ("sk-env-key-12345678", "env")

    set_db_api_key(db, "sk-db-key-12345678", actor_id=1)
    db.commit()
    assert resolve_api_key(db) == ("sk-db-key-12345678", "settings")

    set_db_api_key(db, "", actor_id=1)
    db.commit()
    assert resolve_api_key(db) == ("sk-env-key-12345678", "env")

    monkeypatch.setattr(ai_key_module, "get_settings", lambda: SimpleNamespace(deepseek_api_key=""))
    assert resolve_api_key(db) == ("", "none")
    assert mask_api_key("") == ""
    assert mask_api_key("short") == "••••••••"
    assert mask_api_key("sk-1234567890abcdef") == "sk-••••••••cdef"


def test_worker_applies_db_key_to_client(db, monkeypatch):
    monkeypatch.setattr(
        ai_key_module,
        "get_settings",
        lambda: SimpleNamespace(deepseek_api_key="sk-env-key-12345678"),
    )
    set_db_api_key(db, "sk-db-key-abcdefgh", actor_id=1)
    db.commit()

    class DummyClient:
        def __init__(self) -> None:
            self.key: str | None = None

        def set_api_key(self, key: str | None) -> None:
            self.key = key

    dummy = DummyClient()
    applied = _apply_effective_api_key(db, dummy)
    assert applied == "sk-db-key-abcdefgh"
    assert dummy.key == "sk-db-key-abcdefgh"

    set_db_api_key(db, "", actor_id=1)
    db.commit()
    assert _apply_effective_api_key(db, dummy) == "sk-env-key-12345678"


def test_deepseek_client_can_hot_swap_key():
    settings = Settings(_env_file=None, yijiashu_deepseek_api_key="sk-env-key")
    client = DeepSeekClient(settings, transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})))
    try:
        assert client.api_key_configured is True
        client.set_api_key("sk-new-db-key")
        assert client.api_key_configured is True
        client.set_api_key("")
        assert client.api_key_configured is False
    finally:
        client.close()


def test_ai_settings_api_key_config_is_masked_persisted_and_audited(auth_client):
    c = auth_client
    r = c.get("/api/settings/ai")
    assert r.status_code == 200, r.text
    initial = r.json()
    assert initial["api_key_configured"] is True  # 测试环境专用环境变量已配置
    assert initial["api_key_source"] in {"settings", "env"}
    assert initial["api_key_source_label"]
    assert initial["api_key_env_name"] == "YIJIASHU_DEEPSEEK_API_KEY"
    assert initial["api_key_shared_env_ignored"] is True
    assert "total_spent_cny" in initial and "total_calls" in initial

    key = "sk-independent-test-key-9876543210"
    r = c.patch("/api/settings/ai", json={"api_key": key}, headers=CSRF)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["api_key_configured"] is True
    assert data["api_key_source"] == "settings"
    assert data["api_key_masked"].startswith("sk-") and data["api_key_masked"].endswith("3210")
    assert key not in r.text and "9876543210" not in r.text

    with SessionLocal() as s:
        assert get_db_api_key(s) == key
        audit = s.scalar(select(AuditLog).where(AuditLog.action == "settings.ai.update").order_by(AuditLog.id.desc()))
        assert audit is not None
        before_text = json.dumps(audit.before_json or {}, ensure_ascii=False)
        after_text = json.dumps(audit.after_json or {}, ensure_ascii=False)
        assert key not in before_text and key not in after_text
        assert (audit.after_json or {}).get("api_key_configured") is True
        assert (audit.after_json or {}).get("api_key_source") == "settings"
        assert (audit.after_json or {}).get("api_key_changed") is True

    # 含空格/换行的 Key 拒绝；原 Key 不受影响
    r = c.patch("/api/settings/ai", json={"api_key": "sk-bad key-with-space"}, headers=CSRF)
    assert r.status_code == 422 and r.json()["code"] == "VALIDATION_ERROR"
    r = c.patch("/api/settings/ai", json={"api_key": "sk-bad\nkey"}, headers=CSRF)
    assert r.status_code == 422
    with SessionLocal() as s:
        assert get_db_api_key(s) == key

    # 只改预算不会清空 Key
    r = c.patch("/api/settings/ai", json={"first_build_budget_cny": 50}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["api_key_source"] == "settings"

    # 空字符串清除界面 Key → 回退专用环境变量
    r = c.patch("/api/settings/ai", json={"api_key": ""}, headers=CSRF)
    assert r.status_code == 200, r.text
    assert r.json()["api_key_source"] == "env"
    with SessionLocal() as s:
        assert get_db_api_key(s) == ""

    # meta 也能看到独立 Key 已配置
    r = c.get("/api/meta")
    assert r.status_code == 200
    assert r.json()["ai"]["configured"] is True
