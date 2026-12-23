"""按架层真实入库记录创建/同步「入库验证」批次（不改变实体册与层内顺序）。

用法（在任意目录）：
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\sync_shelf_validation.py --level A01 --user lin

说明：
- 样本 = 该层全部在架实体册对应的唯一 ISBN；样本顺序 = 实体册 `shelf_order`（扫码入库顺序）。
- 同一 ISBN 多册只生成一个验证样本；报告会同时列出实体册数与唯一书目数。
- 可重复执行：只补新增书目，不重排、不改已核对样本；旧的 7 类批次会被归档。
- 执行后刷新 P0 页面即可看到 A01 入库验证清单。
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

from app.db import SessionLocal  # noqa: E402
from app.models import User  # noqa: E402
from app.services.p0 import get_batch_detail, sync_shelf_validation_batch  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--level", default="A01", help="架层编码，如 A01")
    parser.add_argument("--user", default="lin", help="操作人账号（用于审计/创建记录）")
    parser.add_argument("--name", default=None, help="批次名称，默认“A01 入库验证”")
    args = parser.parse_args()

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == args.user)) or db.scalar(
            select(User).order_by(User.id).limit(1)
        )
        if user is None:
            print("未找到用户；请先执行 seed")
            return
        batch, info = sync_shelf_validation_batch(db, args.level, user, name=args.name)
        db.commit()
        detail = get_batch_detail(db, batch.id)
        c = detail["counts"]
        target = detail.get("target_total", 0)
        copies = detail.get("shelf_copies_count")
        print(f"批次 #{batch.id} {batch.name}（mode={detail.get('mode')}, level={detail.get('shelf_level_code')}）")
        print(f"A01 实体册：{copies if copies is not None else '—'}；唯一书目/验证样本：{target}；已核对：{c['verified']}/{target}")
        print(f"新建批次：{info['created']}；本次新增样本：{info['new_samples']}；归档旧 active 批次")
        if target:
            print(f"P0 链接：/p0?batch={batch.id}")


if __name__ == "__main__":
    main()
