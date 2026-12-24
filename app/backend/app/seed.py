"""初始化种子数据（幂等；不会恢复用户已删除的书架/层）。

- 3 个成员账号（权限一致；不开放注册）
- **仅当数据库尚无任何书架（首次初始化）时**创建 A～E 书架及 A01～E05 五层；
  已有书架的库不会补齐或重建被用户删除的书架/层（避免重启时“已删层又出现”）；
- 14 个一级分类及全部二级分类
- 种子标签
- 默认 AI 设置（预算、查询模式）
- 首个 P0 验证批次
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .constants import SEED_TAGS, TAXONOMY
from .db import SessionLocal
from .models import Category, P0Batch, Setting, Shelf, ShelfLevel, Tag, User
from .security import hash_password
from .services.budget import SETTINGS_KEY, _default_ai_settings

SEED_MEMBERS = [
    ("lin", "小林"),
    ("zhou", "小周"),
    ("chen", "小陈"),
]
SHELF_CODES = ["A", "B", "C", "D", "E"]
LEVELS_PER_SHELF = 5
P0_BATCH_NAME = "V1.0 P0 真实验证"


def seed_all(db: Session | None = None) -> dict:
    own_session = db is None
    if own_session:
        db = SessionLocal()
    settings = get_settings()
    created = {"users": 0, "shelves": 0, "levels": 0, "categories": 0, "tags": 0, "settings": 0, "p0_batches": 0}

    try:
        # 账号
        for username, display_name in SEED_MEMBERS:
            existing = db.scalar(select(User).where(User.username == username))
            if existing is None:
                db.add(
                    User(
                        username=username,
                        display_name=display_name,
                        password_hash=hash_password(settings.seed_member_password),
                        active=True,
                    )
                )
                created["users"] += 1
        db.flush()

        # 书架与层：只在全新库（尚无任何书架）时初始化 A～E + 5 层。
        # 关键：已有书架的库绝不补齐/重建缺失层——用户可能有意删除了某些层或整个书架；
        # 旧实现每次 seed 都把 A01～E05 缺的层补回来，导致 API 重启后“已删层重新出现”。
        existing_shelf = db.scalar(select(Shelf.id).limit(1))
        if existing_shelf is None:
            for s_idx, code in enumerate(SHELF_CODES, start=1):
                shelf = db.scalar(select(Shelf).where(Shelf.code == code))
                if shelf is None:
                    shelf = Shelf(code=code, name=f"{code} 号书架", sort_order=s_idx)
                    db.add(shelf)
                    db.flush()
                    created["shelves"] += 1
                for level_no in range(1, LEVELS_PER_SHELF + 1):
                    lv_code = f"{code}{level_no:02d}"
                    lv = db.scalar(select(ShelfLevel).where(ShelfLevel.code == lv_code))
                    if lv is None:
                        db.add(ShelfLevel(shelf_id=shelf.id, level_no=level_no, code=lv_code))
                        created["levels"] += 1
            db.flush()

        # 分类（两级）
        for idx, (l1_name, l2_list) in enumerate(TAXONOMY, start=1):
            root = db.scalar(select(Category).where(Category.name == l1_name, Category.parent_id.is_(None)))
            if root is None:
                root = Category(name=l1_name, parent_id=None, sort_order=idx)
                db.add(root)
                db.flush()
                created["categories"] += 1
            for j, l2_name in enumerate(l2_list, start=1):
                child = db.scalar(
                    select(Category).where(Category.name == l2_name, Category.parent_id == root.id)
                )
                if child is None:
                    db.add(Category(name=l2_name, parent_id=root.id, sort_order=j))
                    created["categories"] += 1
        db.flush()

        # 标签
        for name in SEED_TAGS:
            if db.scalar(select(Tag).where(Tag.name == name)) is None:
                db.add(Tag(name=name, confirmed=True, source="seed"))
                created["tags"] += 1
        db.flush()

        # AI 设置
        if db.get(Setting, SETTINGS_KEY) is None:
            db.add(Setting(key=SETTINGS_KEY, value_json=_default_ai_settings()))
            created["settings"] += 1
        db.flush()

        # P0 批次
        if db.scalar(select(P0Batch.id).limit(1)) is None:
            first_user = db.scalar(select(User).order_by(User.id).limit(1))
            db.add(
                P0Batch(
                    name=P0_BATCH_NAME,
                    status="active",
                    created_by=first_user.id if first_user else None,
                )
            )
            created["p0_batches"] += 1
        db.commit()
    finally:
        if own_session:
            db.close()
    return created


def main() -> None:
    result = seed_all()
    print("seed done:", result)
    settings = get_settings()
    print(
        "初始账号："
        + "、".join(f"{u}（{n}）" for u, n in SEED_MEMBERS)
        + f"；初始密码来自 SEED_MEMBER_PASSWORD（当前{'已配置' if settings.seed_member_password else '未配置'}）"
    )


if __name__ == "__main__":
    main()
