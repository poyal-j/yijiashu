"""兼容入口：立即执行一次备份（等价于 app/backend/scripts/backup_now.py）。

用法（在任意目录；必须用 backend/.venv 的 Python）：
  app\\backend\\.venv\\Scripts\\python.exe app\\scripts\\backup_now.py [--kind manual|auto] [--json]
实现与说明见 app/backend/scripts/backup_now.py；本文件只做路径解析与转发，供 README / 计划任务使用。
脚本按自身位置定位 backend 与配置，不依赖当前工作目录；备份输出目录取 BACKUP_DIR 或 data/backups。
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = APP_ROOT / "backend"
TARGET = BACKEND_DIR / "scripts" / "backup_now.py"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

if __name__ == "__main__":
    runpy.run_path(str(TARGET), run_name="__main__")
