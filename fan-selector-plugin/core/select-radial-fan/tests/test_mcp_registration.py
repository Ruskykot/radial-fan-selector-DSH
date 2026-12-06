"""Проверка регистрации инструментов/ресурсов MCP-сервера (реальный SDK `mcp`).

Импортирует настоящий `mcp_server.server` (без подмены `sys.modules` заглушкой) и
проверяет, что зарегистрированы ровно 3 инструмента и 5 ресурсов с ожидаемыми
именами/URI. Логику самих инструментов проверяет tests/test_mcp.py.

Без установленного MCP SDK тест не падает и не «проходит» — он SKIP:
`pip install -r requirements-mcp.txt` (или `pip install "mcp[cli]>=2.0"`).

Запуск (из корня пакета select-radial-fan):
    python tests/test_mcp_registration.py
    pytest tests/test_mcp_registration.py   # SKIP без SDK
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Имена и URI, которые сервер обязан зарегистрировать (сверено с
# mcp_server/server.py: декораторы tool()/resource()).
EXPECTED_TOOLS = ["fan_chart", "lookup_catalog", "select_fan"]
EXPECTED_RESOURCES = [
    "fan://data/catalog",
    "fan://data/config",
    "fan://data/fans",
    "fan://data/impellers",
    "fan://data/motors",
]


def _skip_missing_sdk() -> None:
    """Пропустить тест, если MCP SDK не установлен (SKIP, не PASS и не FAIL).

    Проверяется только сам SDK: pytest не обязателен, иначе без него тест
    молча пропускался бы даже при установленном SDK.
    """
    try:
        import mcp  # noqa: F401
    except ImportError:
        print("SKIP mcp SDK не установлен (pip install -r requirements-mcp.txt)")
        raise SystemExit(0)


_skip_missing_sdk()

from mcp import Client  # noqa: E402
from mcp_server import server  # noqa: E402


async def _list_all():
    """Имена инструментов и URI ресурсов через публичный клиентский API SDK
    (тот же вызов, что в tests/test_mcp_transport.py)."""
    async with Client(server.mcp) as client:
        tools = sorted(t.name for t in (await client.list_tools()).tools)
        resources = sorted(str(r.uri) for r in (await client.list_resources()).resources)
    return tools, resources


def test_server_registration():
    """Сервер реально регистрирует ожидаемые инструменты и ресурсы."""
    assert server.mcp.name == "fan-selector"

    tools, resources = asyncio.run(_list_all())
    assert tools == EXPECTED_TOOLS, tools
    assert sorted(resources) == EXPECTED_RESOURCES, resources


if __name__ == "__main__":
    failures = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as e:
                failures.append((name, e))
                print("FAIL", name, "->", repr(e))
    if failures:
        print("\n%d failed" % len(failures))
        sys.exit(1)
    print("\nMCP registration test passed.")
