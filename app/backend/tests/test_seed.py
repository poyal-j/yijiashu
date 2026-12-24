"""种子初始化边界：只在新库创建 A～E 默认书架/层；绝不恢复用户已删除的书架/层。"""
from __future__ import annotations

from sqlalchemy import select

from app.models import Shelf, ShelfLevel
from app.seed import seed_all
from tests.conftest import CSRF


def _codes(db) -> list[str]:
    return [lv.code for lv in db.scalars(select(ShelfLevel).order_by(ShelfLevel.code)).all()]


def _shelf_codes(db) -> list[str]:
    return [s.code for s in db.scalars(select(Shelf).order_by(Shelf.code)).all()]


def test_seed_initial_baseline_has_default_shelves_and_levels(db):
    """首次初始化（库中无书架）仍应创建 A～E 与 5 层，保证新安装可用。"""
    assert _shelf_codes(db)[:5] == ["A", "B", "C", "D", "E"]
    codes = set(_codes(db))
    for shelf in "ABCDE":
        for no in range(1, 6):
            assert f"{shelf}{no:02d}" in codes


def test_seed_does_not_restore_user_deleted_levels_or_shelves(auth_client, db):
    """用户删除 A/B 的 4、5 层及空书架 E 后，再次 seed/重启绝不能把它们补回来。"""
    # 前置：初始为 5 层
    for shelf, code in (("A", "A05"), ("A", "A04"), ("B", "B05"), ("B", "B04")):
        r = auth_client.delete(f"/api/shelves/{shelf}/levels/{code}", headers=CSRF)
        assert r.status_code == 200, r.text
    r = auth_client.delete("/api/shelves/E", headers=CSRF)
    assert r.status_code == 200, r.text
    db.expire_all()
    before_codes = _codes(db)
    before_shelves = _shelf_codes(db)
    assert "A04" not in before_codes and "A05" not in before_codes
    assert "B04" not in before_codes and "B05" not in before_codes
    assert "E" not in before_shelves
    # 模拟 API 重启时的 seed（旧实现会重新补出 A04/A05/B04/B05，甚至重建 E 架）
    created = seed_all()
    db.expire_all()
    assert created["levels"] == 0 and created["shelves"] == 0
    assert _codes(db) == before_codes
    assert _shelf_codes(db) == before_shelves
    a_levels = [lv.level_no for lv in db.scalars(select(ShelfLevel).join(Shelf).where(Shelf.code == "A").order_by(ShelfLevel.level_no)).all()]
    b_levels = [lv.level_no for lv in db.scalars(select(ShelfLevel).join(Shelf).where(Shelf.code == "B").order_by(ShelfLevel.level_no)).all()]
    assert a_levels == [1, 2, 3]
    assert b_levels == [1, 2, 3]
    # 再次 seed 仍稳定（幂等）
    created2 = seed_all()
    db.expire_all()
    assert created2["levels"] == 0 and created2["shelves"] == 0
    assert _codes(db) == before_codes
