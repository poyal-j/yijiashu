"""立即执行一次完整备份（SQLite 一致性快照 + 封面 + 电子书 + manifest）。

用法（在任意目录；推荐用项目根下的兼容入口 ``app/scripts/backup_now.py``）：
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\backup_now.py
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\backup_now.py --kind manual --json

说明：
- 必须使用 ``app/backend/.venv`` 的 Python（依赖与配置都在其中）；脚本按自身位置定位
  ``app/backend``，不依赖当前工作目录；若用错 Python，会提示改用 venv 的 python.exe；
- 读取 ``app/backend/.env`` / 环境变量：``BACKUP_DIR``（空则 ``data/backups``）、
  ``BACKUP_KEEP_DAYS``、``DATA_DIR``、``DATABASE_URL`` 等；
- 输出 ``backup-YYYYMMDD-HHMMSS.zip``（北京时间命名），原子写入；按保留天数清理旧备份；
- 备份历史记录在备份目录的 ``backup_manifest.json``；
- 适合手动执行或由 Windows 计划任务调用；API 的“立即备份”按钮走 ``POST /api/backup/run``
  并额外写审计 ``backup.create``；本脚本只写备份目录 manifest（操作人：命令行/系统）。
- 不会修改业务数据库或当前 data 内容（只读快照）。恢复请使用 ``restore_backup.py``。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backup_now.py",
        description="一架书 · 立即执行一次备份（SQLite 一致性快照 + 封面 + 电子书 + manifest）",
    )
    parser.add_argument(
        "--kind",
        default="manual",
        choices=["manual", "auto"],
        help="备份类型：manual（默认，手动）或 auto（计划任务/自动）",
    )
    parser.add_argument("--actor-name", default=None, help="操作人显示名（默认：manual=命令行；auto=系统）")
    parser.add_argument("--reason", default=None, help="备份原因/来源（默认：manual=cli；auto=scheduled）")
    parser.add_argument("--json", action="store_true", help="仅向 stdout 输出 JSON 摘要（便于脚本/计划任务解析）")
    parser.add_argument("--log-level", default="WARNING", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="日志级别")
    return parser


def _print_summary(summary: dict) -> None:
    contents = summary.get("contents") or {}
    counts = contents.get("counts") or {}
    covers = contents.get("covers") or {}
    ebooks = contents.get("ebooks") or {}
    removed = summary.get("removed") or []
    print(f"备份完成：{summary.get('filename')}")
    print(f"  类型：{summary.get('kind')}    操作人：{summary.get('actor_name') or '-'}    原因：{summary.get('reason') or '-'}")
    print(f"  时间：{summary.get('created_at_local') or summary.get('created_at')}（北京时间）")
    print(f"  大小：{summary.get('size_bytes')} 字节    备份文件数：{summary.get('files_count')}")
    print(f"  内容：数据库（{len(counts)} 张表，{sum(int(v) for v in counts.values())} 行）、封面 {covers.get('count', 0)} 个、电子书 {ebooks.get('count', 0)} 个")
    location = Path(summary.get("backup_dir") or "") / str(summary.get("filename") or "")
    print(f"  位置：{location}")
    print(f"  旧备份清理：{len(removed)} 个" + (f"（{', '.join(removed)}）" if removed else ""))
    print("提示：恢复只能在部署端用 restore_backup.py 执行（先停写，默认拒绝覆盖，支持 --drill 演练）。")


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    import logging

    logging.basicConfig(
        level=getattr(logging, args.log_level, logging.WARNING),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    try:
        from app.config import get_settings
        from app.services import backup as backup_service
    except ModuleNotFoundError as exc:  # 例如误用系统 Python（缺 fastapi/pydantic-settings）
        print(
            f"缺少依赖（{exc.name or exc}）：请使用 app/backend/.venv 的 python.exe 运行本脚本"
            "（如 app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\backup_now.py）。",
            file=sys.stderr,
        )
        return 2

    settings = get_settings()
    kind = args.kind
    actor_name = args.actor_name or ("系统" if kind == "auto" else "命令行")
    reason = args.reason or ("scheduled" if kind == "auto" else "cli")
    try:
        summary = backup_service.create_backup(
            kind=kind,
            reason=reason,
            actor_id=None,
            actor_name=actor_name,
            settings=settings,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 统一输出错误摘要并返回非 0
        print(f"备份失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    else:
        _print_summary(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
