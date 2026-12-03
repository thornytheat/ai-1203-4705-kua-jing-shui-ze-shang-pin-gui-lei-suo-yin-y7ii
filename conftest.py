"""pytest 运行兜底：无论是否显式设置 PYTHONPATH，都将 src/ 加入模块导入路径。

unittest 发现仍按 README 使用 ``PYTHONPATH=src python3 -m unittest discover``；
本文件仅被 pytest 加载，不影响标准库 unittest 流程。
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
