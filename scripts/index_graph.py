"""Построить локальный граф текущей выгрузки для браузера."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import load_config  # noqa: E402
from vector.graph import build_graph  # noqa: E402


if __name__ == "__main__":
    print(json.dumps(build_graph(load_config()), ensure_ascii=False), flush=True)
