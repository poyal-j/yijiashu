"""兼容入口：恢复演练 / 部署端真实恢复（等价于 app/backend/scripts/restore_backup.py）。

用法（必须用 backend/.venv 的 Python；示例假定已 cd app\\backend，--backup/--target 相对路径按当前工作目录解析）：
  # 演练（非破坏性）
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\restore_backup.py --backup data\\backups\\backup-YYYYMMDD-HHMMSS.zip --drill
  # 真实恢复（先停写；必须 --yes + --target）
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\restore_backup.py --backup data\\backups\\backup-YYYYMMDD-HHMMSS.zip --target data --yes
实现与安全说明见 app/backend/scripts/restore_backup.py；本文件只做路径解析与转发。
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = APP_ROOT / "backend"
TARGET = BACKEND_DIR / "scripts" / "restore_backup.py"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

if __name__ == "__main__":
    runpy.run_path(str(TARGET), run_name="__main__")
