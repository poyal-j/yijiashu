"""只读查看当前 P0 批次进度、指标、样本状态与阻断原因。

用法（在任意目录）：
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\p0_status.py [--batch-id 1] [--limit 20]

说明：
- 只读，不修改数据库/不触发查询；不输出 API Key 或会话信息。
- 用于 P0 过程监控：看 7 类进度、待核对/待补充/查询失败原因、人工干预与费用。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
BACKEND = APP_ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from sqlalchemy import select  # noqa: E402

from app.constants import CORE_FIELDS, INFO_STATUS_LABELS, P0_SAMPLE_TYPES, P0_TARGET_TOTAL  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import P0Batch, P0Sample  # noqa: E402
from app.services.p0 import get_active_batch, get_batch_detail, list_batches  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-id", type=int, default=None)
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()

    with SessionLocal() as db:
        batch = db.get(P0Batch, args.batch_id) if args.batch_id else get_active_batch(db)
        if batch is None and not args.batch_id:
            batches = list_batches(db)
            if batches:
                batch = db.get(P0Batch, batches[0]["id"])
        if batch is None:
            print("没有 P0 批次")
            return
        detail = get_batch_detail(db, batch.id)
        rows = db.execute(
            select(P0Sample)
            .where(P0Sample.batch_id == batch.id)
            .order_by(P0Sample.id.desc())
            .limit(max(1, args.limit))
        ).scalars().all()

        c = detail["counts"]
        m = detail["metrics"]
        con = detail["conclusion"]
        mode = detail.get("mode") or "category"
        target = int(detail.get("target_total") or P0_TARGET_TOTAL)
        shelf_level = detail.get("shelf_level_code")
        print(f"批次 #{batch.id} {batch.name}｜状态 {batch.status}｜模式 {mode}" + (f"（{shelf_level}）" if shelf_level else ""))
        print(f"进度：已核对 {c['verified']}/{target}｜已录入 {c['total_scanned']}｜待查询 {c['pending_lookup']}｜待核对 {c['ready']}｜失败 {c['failed']}")
        rate = lambda v: "—" if v is None else f"{v * 100:.1f}%"
        money = lambda v: "—" if v is None else f"{v:.4f} 元"
        print(
            "指标："
            f"正确版本率 {rate(m['correct_version_rate'])}｜"
            f"自动错误版本 {m['wrong_auto_accepted_count']}｜"
            f"人工干预率 {rate(m['intervention_rate'])}｜"
            f"均费 {money(m['avg_cost_cny'])}"
        )
        print(f"结论：{con['title']}（{con['status']}，isbn_api={con['isbn_api']}）")
        print("")
        if mode == "shelf":
            print(f"验证范围：{shelf_level} 全部入库书籍（按层内位置顺序）")
            print(f"  {shelf_level} 实体册：{detail.get('shelf_copies_count')}；唯一书目/验证样本：{target}；已核对：{c['verified']}/{target}")
        else:
            print("7 类进度：")
            for t in detail["types"]:
                print(f"  {t['label']}: 已扫 {t['scanned']}/{t['target']}，已核对 {t['verified']}/{t['target']}，剩余 {max(0, t['target']-t['verified'])}")
        reasons = Counter()
        for s in detail["samples"]:
            if s.get("status") == "pending":
                reasons["查询中"] += 1
            elif s.get("status") == "failed":
                reasons["查询失败"] += 1
            elif s.get("info_status"):
                reasons[INFO_STATUS_LABELS.get(s["info_status"], str(s["info_status"]))] += 1
        print("")
        print("样本信息状态：" + "，".join(f"{k} {v}" for k, v in reasons.items()))
        print("")
        print(f"最近 {len(rows)} 条（新→旧）：")
        for s in rows:
            row = db.get(P0Sample, s.id)
            ed = row.edition if row else None
            missing = []
            if ed and ed.missing_fields_json:
                raw = ed.missing_fields_json
                if isinstance(raw, str):
                    try:
                        missing = list(json.loads(raw))
                    except (TypeError, ValueError):
                        missing = []
                elif isinstance(raw, (list, tuple)):
                    missing = list(raw)
            core_missing = [f for f in CORE_FIELDS if f in missing]
            title = (ed.title if ed else None) or "—"
            print(
                f"  #{s.id:02d} {s.sample_type} {s.isbn13} | {s.info_status_snapshot or '—'} | "
                f"{title} | 核对={'✓' if s.correct_version is True else ('✗' if s.correct_version is False else '待')} | "
                f"干预={'是' if s.intervention_required else '否'}{'（人工）' if s.intervention_override is not None else ''} | "
                f"缺核心={','.join(core_missing) or '无'} | 费用={s.cost_estimate if s.cost_estimate is not None else '—'}"
            )
            if s.error:
                print(f"     错误：{s.error[:160]}")


if __name__ == "__main__":
    main()
