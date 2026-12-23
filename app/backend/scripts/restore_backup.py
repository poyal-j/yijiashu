"""备份恢复演练 / 真实恢复（仅部署端执行；网页端不提供覆盖入口）。

用法（在任意目录；推荐用项目根下的兼容入口 ``app/scripts/restore_backup.py``）：

1) 恢复演练（非破坏性，推荐先做；恢复到系统临时目录/空目录并校验）：
     app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\restore_backup.py --backup data\\backups\\backup-YYYYMMDD-HHMMSS.zip --drill
   校验 SQLite integrity_check、表计数、封面/电子书文件与 sha256、数据库 sha256，
   并把演练结果写回原备份目录的 backup_manifest.json（last_restore_drill）。

2) 真实恢复（会覆盖目标 data 目录中的数据库/封面/电子书；必须停写 + --yes + --target）：
     # 先停止 API 与 worker 进程（不要有写入）
     app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\restore_backup.py ^
       --backup data\\backups\\backup-YYYYMMDD-HHMMSS.zip --target data --yes
   安全行为：
   - 未加 --yes / 目标非空未加 --yes：直接拒绝（退出码 2），不改动任何文件；
   - 解压到目标同级暂存目录并完整校验通过后，才替换目标目录的 library.sqlite3、covers/、ebooks/；
   - 目标目录原有文件先移入同级 ``<target>.pre-restore-<时间>`` 安全副本目录（含旧库/旧封面/旧电子书与 restore-manifest.json）；
   - 目标目录中的其他文件（如 backups/）保持不变；中途失败尽力回滚；
   - 恢复记录写回备份目录 manifest 的 ``last_restore``（不写 last_restore_drill）。

路径约定：``--backup`` / ``--target`` 的相对路径按“当前工作目录”解析；推荐先 ``cd app\\backend``
再执行上面示例（此时 ``data\\backups\\...`` 与 ``data`` 即为后端数据目录）。脚本本身按
``__file__`` 定位 ``app/backend``，不依赖当前工作目录；必须使用 ``app/backend/.venv`` 的 Python。

退出码：0 成功；1 校验/恢复失败；2 被安全策略拒绝（缺少 --yes/--target、目标非空/非法等）。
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
        prog="restore_backup.py",
        description="一架书 · 备份恢复演练（--drill）或部署端真实恢复（--target DIR --yes）",
    )
    parser.add_argument("--backup", required=True, help="备份 zip 路径（backup-YYYYMMDD-HHMMSS.zip 或副本）")
    parser.add_argument(
        "--target",
        default=None,
        help="恢复目标数据目录（真实恢复必须；--drill 时可选，必须为空目录；不传则用系统临时目录）",
    )
    parser.add_argument("--drill", action="store_true", help="非破坏性恢复演练：解压到临时/空目录并校验，不覆盖现有 data")
    parser.add_argument("--yes", action="store_true", help="真实恢复二次确认（--drill 时忽略）；未提供则拒绝覆盖")
    parser.add_argument("--json", action="store_true", help="仅向 stdout 输出 JSON 结果（便于自动化/留档）")
    parser.add_argument("--log-level", default="WARNING", choices=["DEBUG", "INFO", "WARNING", "ERROR"], help="日志级别")
    return parser


def _stop_warning() -> None:
    print(
        "停写提示：真实恢复前请先停止 API（uvicorn）与 worker 进程，确认没有任何写入；"
        "脚本会先完整校验备份，再把目标目录现有 library.sqlite3/covers/ebooks 移入 pre-restore 安全副本目录。",
        file=sys.stderr,
    )


def _print_drill(record: dict) -> None:
    if record.get("ok"):
        print(f"恢复演练通过：{record.get('backup_filename')}")
    else:
        print(f"恢复演练失败：{record.get('backup_filename')} —— {record.get('error') or '校验未通过'}")
    print(
        "  备份："
        f"创建于 {record.get('backup_created_at') or '-'} / 类型 {record.get('backup_kind') or '-'} / 版本 {record.get('backup_app_version') or '-'}"
    )
    print(
        "  SQLite integrity_check："
        f"{record.get('integrity_check')}；表计数：{'一致' if record.get('counts_match') else '不一致'}"
        f"（{len(record.get('counts_actual') or record.get('counts_expected') or {})} 张表）"
    )
    covers = record.get("covers") or {}
    ebooks = record.get("ebooks") or {}
    print(
        f"  封面：{covers.get('actual', 0)}/{covers.get('expected', 0)}（{'一致' if covers.get('match') else '不一致'}）；"
        f"电子书：{ebooks.get('actual', 0)}/{ebooks.get('expected', 0)}（{'一致' if ebooks.get('match') else '不一致'}）；"
        f"数据库 sha256：{'一致' if record.get('db_sha256_match') else '不一致'}"
    )
    print(f"  已逐文件校验：{record.get('files_verified', 0)} 个；耗时：{record.get('duration_ms', 0)} ms")
    if record.get("target_kept") and record.get("target"):
        print(f"  演练目录（保留）：{record.get('target')}")
    elif record.get("target_removed"):
        print("  演练目录：临时目录已清理（未触碰任何现有数据）")
    if record.get("recorded"):
        print(f"  演练记录：已写回原备份目录 manifest 的 last_restore_drill（{record.get('backup_filename')} 所在目录）")
    else:
        print(f"  演练记录：未写回（{record.get('record_error') or '未知原因'}）")
    if not record.get("ok") and record.get("counts_match") is False:
        print(f"  计数差异：期望 {record.get('counts_expected')}；实际 {record.get('counts_actual')}")


def _print_restore(result: dict) -> None:
    print(f"恢复完成：{result.get('backup_filename')} → {result.get('target')}")
    print(
        f"  SQLite integrity_check：{result.get('integrity_check')}；表计数：{'一致' if result.get('counts_match') else '不一致'}"
        f"（{len(result.get('counts') or {})} 张表）；封面 {result.get('covers', {}).get('actual', 0)} 个、"
        f"电子书 {result.get('ebooks', {}).get('actual', 0)} 个；数据库 sha256：{'一致' if result.get('db_sha256_match') else '不一致'}"
    )
    print(f"  已逐文件校验：{result.get('files_verified', 0)} 个；耗时：{result.get('duration_ms', 0)} ms")
    if result.get("safety_dir"):
        print(f"  原数据安全副本：{result.get('safety_dir')}")
        print("  如需回退：停止服务后，把安全副本中的 library.sqlite3、covers/、ebooks/ 复制回目标目录即可。")
    else:
        print("  原数据安全副本：无（目标目录原为空）")
    if result.get("target_is_current_data_dir"):
        print("  注意：目标为当前配置的 DATA_DIR；请确认 API 与 worker 已停止并重启服务。")
    if result.get("recorded"):
        print("  恢复记录：已写回备份目录 manifest 的 last_restore（非演练记录）")
    else:
        print(f"  恢复记录：未写回（{result.get('record_error') or '未知原因'}）")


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
            "（如 app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\restore_backup.py）。",
            file=sys.stderr,
        )
        return 2

    settings = get_settings()

    if args.drill:
        if args.yes:
            print("提示：--drill 为非破坏性演练，--yes 将被忽略（不会覆盖任何现有数据）。", file=sys.stderr)
        record = backup_service.run_restore_drill(args.backup, args.target, settings=settings)
        if args.json:
            print(json.dumps(record, ensure_ascii=False, indent=2, default=str))
        else:
            _print_drill(record)
        if not record.get("recorded"):
            print(f"警告：演练记录未写回原备份目录 manifest：{record.get('record_error')}", file=sys.stderr)
        return 0 if record.get("ok") else 1

    _stop_warning()
    try:
        result = backup_service.restore_backup(args.backup, args.target, yes=args.yes, settings=settings)
    except backup_service.BackupRefusedError as exc:
        print(f"已拒绝恢复：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 校验/恢复失败统一输出
        print(f"恢复失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        _print_restore(result)
    if not result.get("recorded"):
        print(f"警告：恢复记录未写回备份目录 manifest：{result.get('record_error')}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
