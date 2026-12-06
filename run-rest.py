"""Запуск REST-фолбэка ядра fan_selector на заданном порту (для DSH-плагина).

    python run-rest.py 8100

Пакет fan_selector ищется через FAN_SELECTOR_CORE, рядом
(fan-selector-plugin/core/select-radial-fan/) или как установленный pip-пакет.
"""
import os
import sys
from pathlib import Path

_core = os.environ.get("FAN_SELECTOR_CORE")
if _core and Path(_core).is_dir():
    sys.path.insert(0, _core)
else:
    # Раскладка монорепозитория: ядро внутри пакета плагина.
    _local = Path(__file__).resolve().parent / "fan-selector-plugin" / "core" / "select-radial-fan"
    if _local.is_dir():
        sys.path.insert(0, str(_local))

from mcp_server.rest import make_server  # noqa: E402

port = int(sys.argv[1]) if len(sys.argv) > 1 else 8100
print(f"fan-selector REST on http://127.0.0.1:{port}", flush=True)
make_server(port).serve_forever()
