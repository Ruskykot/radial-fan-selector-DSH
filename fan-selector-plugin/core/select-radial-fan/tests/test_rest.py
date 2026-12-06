"""Smoke-тест REST-фолбэка (mcp_server/rest.py) — in-process.

Поднимает сервер на свободном порту в потоке и проверяет: /select (эталон),
/catalog, ошибочные входы, лимиты (тело, тайм-аут, число запросов, Origin,
Content-Type) и историю (запись, чтение страницами, удаление).

Запуск (из корня пакета select-radial-fan):
    python tests/test_rest.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mcp_server import rest  # noqa: E402

BENCHMARK = {"q_req": 7500.0, "p_req": 700.0, "pressure_type": "FULL"}


def _server(**kwargs):
    """Сервер на свободном порту (0) в фоновом потоке."""
    srv = rest.make_server(0, **kwargs)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _stop(srv) -> None:
    srv.shutdown()
    srv.server_close()


def _base(srv) -> str:
    return "http://127.0.0.1:%d" % srv.server_address[1]


def _request(srv, method, path, payload=None, headers=None, raw=None):
    """Вернуть (статус, JSON или текст). HTTP-ошибки не бросает."""
    if raw is not None:
        body = raw
    elif payload is not None:
        body = json.dumps(payload).encode("utf-8")
    else:
        body = None
    hdrs = dict(headers or {})
    if body is not None and "Content-Type" not in hdrs:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(_base(srv) + path, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(text)
        except json.JSONDecodeError:
            return e.code, text


def _raw_status(srv, data: bytes) -> int:
    """Отправить байты «как есть» и вернуть HTTP-статус ответа сервера."""
    with socket.create_connection(srv.server_address, timeout=5) as s:
        s.sendall(data)
        head = b""
        while b"\r\n\r\n" not in head:
            part = s.recv(4096)
            if not part:
                break
            head += part
    text = head.decode("utf-8", "replace")
    # Без строки версии в запросе сервер отвечает HTTP/1.0 — важен только код.
    return int(text.split(" ", 2)[1])


def _wait_active(srv, expected: int) -> None:
    for _ in range(200):
        if srv.active_workers() == expected:
            return
        time.sleep(0.02)
    raise AssertionError("сервер не занял слот: %r" % srv.active_workers())


def _history_dir() -> Path:
    reports = ROOT / "reports"  # игнорируется git
    reports.mkdir(exist_ok=True)
    d = reports / ("rest-test-%d" % time.time_ns())
    d.mkdir()
    return d


class _HistoryEnv:
    """История тестов — во временном файле, а не в пользовательском."""

    def __init__(self):
        self.dir = _history_dir()
        self.old = os.environ.get("FAN_HISTORY_PATH")
        os.environ["FAN_HISTORY_PATH"] = str(self.dir / "history.json")

    def close(self):
        if self.old is None:
            os.environ.pop("FAN_HISTORY_PATH", None)
        else:
            os.environ["FAN_HISTORY_PATH"] = self.old
        shutil.rmtree(self.dir, ignore_errors=True)


def _headers(**extra) -> bytes:
    base = b"POST /select HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Type: application/json\r\n"
    for name, value in extra.items():
        base += ("%s: %s\r\n" % (name, value)).encode("utf-8")
    return base + b"\r\n"


def test_rest_select_benchmark():
    srv = _server()
    try:
        status, res = _request(srv, "POST", "/select", BENCHMARK)
        assert status == 200, status
        assert res["summary"]["total"] == 10
        assert res["summary"]["passed"] == 6
        assert res["summary"]["best_model"] == "ВР 86-77-8(0.9DN)-Y-X/1000"
        assert res["summary"]["best_d_reg_pa"] == 125.09
    finally:
        _stop(srv)


def test_rest_catalog_filter():
    srv = _server()
    try:
        status, res = _request(srv, "POST", "/catalog", {"series": ["ВР 86-77"], "dn": 6.3})
        assert status == 200, status
        assert res["count"] >= 1
        for it in res["items"]:
            assert it["series"] == "ВР 86-77"
            assert abs(it["dn"] - 6.3) < 1e-6
    finally:
        _stop(srv)


def test_rest_missing_field_returns_error():
    srv = _server()
    try:
        status, res = _request(srv, "POST", "/select", {"q_req": 7500.0})
        assert status == 200 and res["error"]["code"] == "INVALID_INPUT", res
    finally:
        _stop(srv)


def test_rest_invalid_json_400():
    srv = _server()
    try:
        status, res = _request(srv, "POST", "/select", raw=b"{bad json")
        assert status == 400 and res["error"]["code"] == "INVALID_INPUT", res
    finally:
        _stop(srv)


def test_rest_unknown_path_404():
    srv = _server()
    try:
        status, res = _request(srv, "GET", "/nope")
        assert status == 404 and res["error"]["code"] == "NOT_FOUND", res
    finally:
        _stop(srv)


def test_rest_body_too_large_413():
    srv = _server()
    try:
        # только заголовки: сервер отвечает, не читая тело
        assert _raw_status(srv, _headers(**{"Content-Length": "1000000"})) == 413
    finally:
        _stop(srv)


def test_rest_wrong_content_type_415():
    srv = _server()
    try:
        status, res = _request(srv, "POST", "/select", raw=b"{}", headers={"Content-Type": "text/plain"})
        assert status == 415 and res["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE", res
    finally:
        _stop(srv)


def test_rest_foreign_origin_403_and_local_ok():
    srv = _server()
    try:
        status, res = _request(srv, "POST", "/select", BENCHMARK, headers={"Origin": "https://evil.example"})
        assert status == 403 and res["error"]["code"] == "FORBIDDEN", res
        status, res = _request(srv, "POST", "/select", BENCHMARK, headers={"Origin": "http://127.0.0.1:5173"})
        assert status == 200, res
    finally:
        _stop(srv)


def test_rest_missing_host_403():
    srv = _server()
    try:
        assert _raw_status(srv, b"GET /health HTTP/1.1\r\n\r\n") == 403
    finally:
        _stop(srv)


def test_rest_slow_body_408():
    old_timeout = rest.READ_TIMEOUT_S
    rest.READ_TIMEOUT_S = 0.5
    srv = _server()
    try:
        assert _raw_status(srv, _headers(**{"Content-Length": "50"}) + b"{") == 408
    finally:
        rest.READ_TIMEOUT_S = old_timeout
        _stop(srv)


def test_rest_overload_503():
    srv = _server(max_workers=1)
    slow = None
    try:
        slow = socket.create_connection(srv.server_address, timeout=5)
        slow.sendall(_headers(**{"Content-Length": "40"}) + b"{")
        _wait_active(srv, 1)
        status, res = _request(srv, "GET", "/health")
        assert status == 503 and res["error"]["code"] == "BUSY", res
    finally:
        if slow is not None:
            slow.close()
        _stop(srv)


def test_rest_history_roundtrip():
    env = _HistoryEnv()
    srv = _server()
    try:
        entry = {"id": "t1", "kind": "single", "q": 7500, "p": 700}
        status, res = _request(srv, "POST", "/history", entry)
        assert status == 200 and res["items"][0]["id"] == "t1" and res["total"] == 1, res
        status, res = _request(srv, "POST", "/history", {"kind": "single"})
        assert status == 400 and res["error"]["code"] == "INVALID_INPUT", res
        status, res = _request(srv, "POST", "/history", {"id": "big", "comment": "x" * (70 * 1024)})
        assert status == 413, res
        status, res = _request(srv, "GET", "/history")
        assert res["total"] == 1, res
        status, res = _request(srv, "DELETE", "/history?id=t1")
        assert res["total"] == 0, res
    finally:
        _stop(srv)
        env.close()


def test_rest_history_paging():
    env = _HistoryEnv()
    srv = _server()
    try:
        for i in range(3):
            _request(srv, "POST", "/history", {"id": "e%d" % i})
        status, res = _request(srv, "GET", "/history?limit=1")
        assert (res["count"], res["total"], res["items"][0]["id"]) == (1, 3, "e2"), res
        status, res = _request(srv, "GET", "/history?limit=2&offset=1")
        assert [e["id"] for e in res["items"]] == ["e1", "e0"], res
    finally:
        _stop(srv)
        env.close()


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
    print("\nAll REST smoke tests passed.")
