# -*- coding: utf-8 -*-
"""sr04 测试引导：把 backend/ 放入 sys.path（评测以 PYTHONPATH=/app/backend 运行时同样无害）。"""
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if _BACKEND.is_dir() and str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
