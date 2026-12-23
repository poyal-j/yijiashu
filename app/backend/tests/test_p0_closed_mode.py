"""P0 验证关闭后的行为：P0 专属 API/扫码入口禁用，已验收数据保留且不受后续编辑影响。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.errors import AppError
from app.models import P0Batch, P0Sample, User
from app.services.p0 import get_batch_detail, sync_shelf_validation_batch
from app.services.scan import create_session
from app.services.serializers import edition_detail
from tests.conftest import CSRF
from tests.test_p0_shelf_mode import _make_edition


def _closed_settings():
    return SimpleNamespace(p0_validation_enabled=False)


def test_p0_summary_disabled(monkeypatch, db):
    from app.api import meta as meta_api

    monkeypatch.setattr(meta_api, "get_settings", _closed_settings)
    summary = meta_api._p0_summary(db)
    assert summary["enabled"] is False
    assert summary["active_batch"] is None


def test_p0_scan_mode_rejected_when_closed(db):
    user = db.scalar(select(User).where(User.username == "lin"))
    with patch("app.services.scan.get_settings", _closed_settings):
        with pytest.raises(AppError) as exc_info:
            create_session(
                db,
                user,
                {"mode": "p0", "p0_batch_id": 1, "target_level_code": None, "device_id": "pytest"},
            )
    assert exc_info.value.code == "P0_CLOSED"
    assert "连续录入" in exc_info.value.message


def test_edition_detail_hides_p0_links_when_closed(db):
    user = db.scalar(select(User).where(User.username == "lin"))
    ed, _ = _make_edition(db, user, "9787117363310", "测试书一", 1)
    db.commit()
    sync_shelf_validation_batch(db, "A01", user)
    db.commit()
    with patch("app.services.serializers.get_settings", lambda: SimpleNamespace(p0_validation_enabled=True)):
        shown = edition_detail(db, ed)
    assert shown["p0_sample_ids"], "P0 开启时详情应保留 P0 关联提示"
    with patch("app.services.serializers.get_settings", _closed_settings):
        hidden = edition_detail(db, ed)
    assert hidden["p0_sample_ids"] == []


def test_closed_mode_keeps_archive_data_readable(auth_client, db):
    """关闭 P0 只停接口/入口，不删除批次；归档脚本/报告仍可读取历史数据。"""
    user = db.scalar(select(User).where(User.username == "lin"))
    ed, _ = _make_edition(db, user, "9787117363310", "测试书一", 1)
    db.commit()
    batch, _ = sync_shelf_validation_batch(db, "A01", user)
    db.commit()
    detail = get_batch_detail(db, batch.id)
    sample = detail["samples"][0]
    r = auth_client.patch(
        f"/api/p0/samples/{sample['id']}",
        json={"correct_version": True},
        headers=CSRF,
    )
    assert r.status_code == 200, r.text
    # 读取批次会按已核对样本更新批次状态为 completed
    archived_http = auth_client.get(f"/api/p0/batches/{batch.id}").json()
    assert archived_http["batch"]["status"] == "completed"
    db.expire_all()
    assert db.get(P0Batch, batch.id).status == "completed"
    assert db.scalars(select(P0Sample).where(P0Sample.batch_id == batch.id)).all()
    archived = get_batch_detail(db, batch.id)
    assert archived["batch"]["status"] == "completed"
    assert archived["counts"]["verified"] == 1
