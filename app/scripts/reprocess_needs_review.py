"""重新查询 A01 入库验证中 `needs_review` 的书目（使用最新提示词/噪声过滤/版次规则）。

用法（在任意目录）：
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\reprocess_needs_review.py --level A01 --user lin

说明：
- 只对出现在该架层在架实体册、且当前 `info_status = needs_review` 的书目重新入队查询；
- 保留人工编辑过的字段（`manual_fields_json`），不会覆盖人工修正；
- 只入队，不等待；请确认 worker 已用最新代码启动，并在查询完成后重新同步验证清单。
- 适用场景：P0 前发现假冲突（如公众号书单/搜索页混入其他版次）后，用新规则复跑受影响书目。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
BACKEND = APP_ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from sqlalchemy import select  # noqa: E402

from app.constants import COPY_ON_SHELF, INFO_NEEDS_REVIEW  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import Copy, Edition, User  # noqa: E402
from app.services.editions import refresh_edition  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--level", default="A01")
    parser.add_argument("--user", default="lin")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    level = args.level.strip().upper()

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == args.user)) or db.scalar(
            select(User).order_by(User.id).limit(1)
        )
        if user is None:
            print("未找到用户；请先执行 seed")
            return
        edition_ids = list(
            db.scalars(
                select(Edition.id)
                .join(Copy, Copy.edition_id == Edition.id)
                .where(
                    Copy.shelf_level_code == level,
                    Copy.status == COPY_ON_SHELF,
                    Edition.info_status == INFO_NEEDS_REVIEW,
                )
                .distinct()
                .order_by(Edition.id)
            ).all()
        )
        print(f"{level} needs_review 书目：{len(edition_ids)} 本 -> {edition_ids}")
        if args.dry_run:
            return
        for eid in edition_ids:
            ed = db.get(Edition, eid)
            if ed is None:
                continue
            try:
                res = refresh_edition(db, user, eid)
                job = res["job"]
                manual = [str(f) for f in (ed.manual_fields_json or []) if f]
                print(f"  edition {eid} {ed.isbn13} -> job {job['id']} {job['status']}" + (f"；保留人工字段 {manual}" if manual else ""))
            except Exception as exc:  # pragma: no cover - CLI 容错
                print(f"  edition {eid} 重查失败：{type(exc).__name__} {exc}")
        print("已入队；请等待 worker 完成，然后重新运行 sync_shelf_validation.py 或 P0 页“同步 A01 新增入库”。")


if __name__ == "__main__":
    main()
