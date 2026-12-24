"""pytest 公共夹具：独立临时 SQLite + 隔离数据目录，不触碰 data/library.sqlite3。"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP_DIR = Path(tempfile.mkdtemp(prefix="yijiashu_test_"))
os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP_DIR / 'test.sqlite3').as_posix()}"
os.environ["DATA_DIR"] = str(_TMP_DIR)
os.environ["AUTO_SEED"] = "false"
# 图书工具专用 Key（不再使用与 DSH 共用的 DEEPSEEK_API_KEY）
os.environ["YIJIASHU_DEEPSEEK_API_KEY"] = "sk-test-not-a-real-key"
os.environ.pop("DEEPSEEK_API_KEY", None)
os.environ["DEV_SHOW_CREDENTIALS"] = "false"
os.environ["SEED_MEMBER_PASSWORD"] = "test-password-2026"
os.environ["COOKIE_SECURE"] = "false"
# 生产 .env 已在 P0 结束后关闭 P0；测试保留 P0 能力以回归历史接口/冻结逻辑
os.environ["P0_VALIDATION_ENABLED"] = "true"
# V1.2 书架整理：测试环境开启（生产默认关闭，入口不显示）
os.environ["REARRANGE_ENABLED"] = "true"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.security import login_limiter  # noqa: E402
from app.seed import seed_all  # noqa: E402

CSRF = {"X-Yijiashu-Request": "1"}


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    try:
        shutil.rmtree(_TMP_DIR, ignore_errors=True)
    except Exception:
        pass


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    seed_all()
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client(db):
    login_limiter._failures.clear()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def auth_client(client):
    r = client.post(
        "/api/auth/login",
        json={"username": "lin", "password": "test-password-2026"},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    return client


def login(client, username="lin", password="test-password-2026"):
    return client.post("/api/auth/login", json={"username": username, "password": password}, headers=CSRF)
