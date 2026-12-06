"""Тонкий REST-фолбэк (только stdlib).

Эндпоинты:
- POST /select, /chart, /compare, /catalog — расчётное ядро;
- GET /health — проверка живости;
- GET/POST/DELETE /history — локальная история подборов этого REST-сервера
  (GET поддерживает ?limit=&offset=).
  Файл `.fan-selector-history.json` в корне проекта, лимит 50 записей, путь
  переопределяется FAN_HISTORY_PATH. Хранилище независимое — плагин DSH ведёт
  свою историю (`~/.fan-selector-history.json`, лимит 5000) через инструмент
  `fan_selector_history`.

Лимиты (локальный сервис; защита от расхода ресурсов):
- тело не больше FAN_REST_MAX_BODY байт (по умолчанию 65536) → 413;
- тайм-аут чтения запроса FAN_REST_READ_TIMEOUT секунд (по умолчанию 10) → 408;
- одновременно обслуживается не больше FAN_REST_MAX_WORKERS запросов
  (по умолчанию 16), остальные сразу получают 503;
- POST обязан иметь Content-Type: application/json → иначе 415;
- Host и Origin (если есть) должны быть локальными; дополнительные Origin —
  через запятую в FAN_REST_ALLOWED_ORIGINS → иначе 403.

Порт 8001 (переопределяется FAN_REST_PORT).
"""
from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from fan_selector.repositories import data_dir
from fan_selector.select import run_selection, run_comparison, catalog_lookup, chart_selection

PORT = int(os.environ.get("FAN_REST_PORT", "8001"))
HISTORY_CAP = 50
MAX_ENTRY_BYTES = 64 * 1024
MAX_BODY_BYTES = int(os.environ.get("FAN_REST_MAX_BODY", str(64 * 1024)))
READ_TIMEOUT_S = float(os.environ.get("FAN_REST_READ_TIMEOUT", "10"))
MAX_WORKERS = int(os.environ.get("FAN_REST_MAX_WORKERS", "16"))
DEFAULT_PAGE = 1000
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
EXTRA_ORIGINS = {
    o.strip() for o in os.environ.get("FAN_REST_ALLOWED_ORIGINS", "").split(",") if o.strip()
}

POST_ROUTES = {
    "/select": run_selection,
    "/chart": chart_selection,
    "/compare": run_comparison,
    "/catalog": catalog_lookup,
}


# ---------------------------------------------------------------------------
# История
# ---------------------------------------------------------------------------
# История живёт в корне рабочей области (не в data/ — каталог справочных данных
# доступен только для чтения). Переопределяется через FAN_HISTORY_PATH.
def history_path() -> str:
    """Путь к файлу истории: FAN_HISTORY_PATH или корень рабочей области."""
    env_path = os.environ.get("FAN_HISTORY_PATH")
    if env_path:
        return env_path
    return os.path.join(
        os.path.dirname(os.path.dirname(data_dir())), ".fan-selector-history.json"
    )


_HISTORY_LOCK = threading.Lock()


def _read_history_file() -> list:
    try:
        with open(history_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return []
    if not isinstance(data, list):
        return []
    return [e for e in data if isinstance(e, dict) and isinstance(e.get("id"), str)]


def _write_history_file(entries: list) -> None:
    """Атомарная запись: временный файл, затем замена поверх старого."""
    target = history_path()
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
    os.replace(tmp, target)


def _load_history() -> list:
    with _HISTORY_LOCK:
        return _read_history_file()


def _mutate_history(change) -> list:
    """Прочитать, изменить и записать под одним замком — без потери параллельных обновлений."""
    with _HISTORY_LOCK:
        entries = change(_read_history_file())[:HISTORY_CAP]
        _write_history_file(entries)
        return entries


def _page(entries: list) -> dict:
    items = entries[:DEFAULT_PAGE]
    return {"items": items, "count": len(items), "total": len(entries)}


def _int_arg(values, default, lo, hi):
    try:
        n = int((values or [None])[0])
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


class _Reject(Exception):
    """Отказ запроса с HTTP-статусом."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _add_history_entry(entry: dict) -> list:
    if not isinstance(entry.get("id"), str) or not entry["id"].strip():
        raise _Reject(400, "INVALID_INPUT", "у записи истории должно быть непустое поле id (строка)")
    if len(json.dumps(entry, ensure_ascii=False).encode("utf-8")) > MAX_ENTRY_BYTES:
        raise _Reject(413, "PAYLOAD_TOO_LARGE", "запись истории превышает 64 КБ")

    def change(entries: list) -> list:
        return [entry] + [e for e in entries if e.get("id") != entry["id"]]

    return _mutate_history(change)


# ---------------------------------------------------------------------------
# Расчётное ядро
# ---------------------------------------------------------------------------
def _call(func, payload):
    """Вызвать эндпоинт и вернуть ошибочный конверт вместо обрыва соединения."""
    try:
        return func(payload)
    except (OSError, ValueError, TypeError, KeyError) as e:
        return {
            "schema": "fan-error/v1",
            "error": {
                "code": "DATA_ERROR",
                "message": "%s: %s" % (type(e).__name__, e),
            },
        }


class Handler(BaseHTTPRequestHandler):
    server_version = "fan-selector-rest"

    def setup(self) -> None:
        super().setup()
        # Тайм-аут на чтение: «медленный» клиент не удерживает поток.
        self.connection.settimeout(READ_TIMEOUT_S)

    def _json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, status: int, code: str, message: str) -> None:
        self.close_connection = True
        self._json({"error": {"code": code, "message": message}}, status)

    def _hostname(self, value: str):
        try:
            return urlparse(value).hostname
        except ValueError:
            return None

    def _check_client(self) -> bool:
        """Запрос только на локальный адрес и из локальной страницы (или без Origin)."""
        host = self._hostname("http://" + (self.headers.get("Host") or "").strip())
        if host not in LOCAL_HOSTS:
            self._fail(403, "FORBIDDEN", "запросы принимаются только на локальный адрес")
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin and origin not in EXTRA_ORIGINS and self._hostname(origin) not in LOCAL_HOSTS:
            self._fail(403, "FORBIDDEN", "источник запроса не разрешён")
            return False
        return True

    def _read_json_body(self):
        """JSON-объект из тела; None, если уже отправлен ответ с ошибкой."""
        if "Transfer-Encoding" in self.headers:
            self._fail(411, "LENGTH_REQUIRED", "укажите Content-Length")
            return None
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if not raw_len.isdigit():
            self._fail(411, "LENGTH_REQUIRED", "укажите Content-Length")
            return None
        length = int(raw_len)
        if length > MAX_BODY_BYTES:
            self._fail(413, "PAYLOAD_TOO_LARGE", "тело запроса превышает %d байт" % MAX_BODY_BYTES)
            return None
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._fail(415, "UNSUPPORTED_MEDIA_TYPE", "ожидается Content-Type: application/json")
            return None
        try:
            raw = self.rfile.read(length)
        except TimeoutError:
            self._fail(408, "REQUEST_TIMEOUT", "тело запроса не получено вовремя")
            return None
        if len(raw) != length:
            self._fail(400, "INVALID_INPUT", "тело запроса короче Content-Length")
            return None
        try:
            payload = json.loads(raw) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._fail(400, "INVALID_INPUT", "invalid json")
            return None
        if not isinstance(payload, dict):
            self._fail(400, "INVALID_INPUT", "ожидается JSON-объект")
            return None
        return payload

    def do_OPTIONS(self) -> None:
        if not self._check_client():
            return
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "POST, GET, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self) -> None:
        if not self._check_client():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            self._json({"ok": True})
        elif parsed.path == "/history":
            qs = parse_qs(parsed.query)
            limit = _int_arg(qs.get("limit"), DEFAULT_PAGE, 1, HISTORY_CAP)
            offset = _int_arg(qs.get("offset"), 0, 0, HISTORY_CAP)
            entries = _load_history()
            page = entries[offset:offset + limit]
            self._json({"items": page, "count": len(page), "total": len(entries)})
        else:
            self._fail(404, "NOT_FOUND", "not found")

    def do_POST(self) -> None:
        if not self._check_client():
            return
        route = self.path.split("?", 1)[0]
        if route not in POST_ROUTES and route != "/history":
            self._fail(404, "NOT_FOUND", "not found")
            return
        payload = self._read_json_body()
        if payload is None:
            return
        if route == "/history":
            try:
                self._json(_page(_add_history_entry(payload)))
            except _Reject as e:
                self._fail(e.status, e.code, str(e))
            except OSError as e:
                self._fail(500, "HISTORY_ERROR", "не удалось записать историю: %s" % e)
            return
        self._json(_call(POST_ROUTES[route], payload))

    def do_DELETE(self) -> None:
        if not self._check_client():
            return
        parsed = urlparse(self.path)
        if parsed.path != "/history":
            self._fail(404, "NOT_FOUND", "not found")
            return
        entry_id = parse_qs(parsed.query).get("id", [None])[0]

        def change(entries: list) -> list:
            if entry_id:
                return [e for e in entries if e.get("id") != entry_id]
            return []

        try:
            self._json(_page(_mutate_history(change)))
        except OSError as e:
            self._fail(500, "HISTORY_ERROR", "не удалось записать историю: %s" % e)

    def log_message(self, *args) -> None:  # тихо
        pass


class _BusyHandler(Handler):
    """Ответ 503 запросу, которому не досталось слота.

    Заголовки запроса читаются: закрытие сокета с непрочитанными данными
    даёт сброс соединения, и клиент не увидел бы ответ.
    """

    def handle(self) -> None:
        self.connection.settimeout(min(2.0, READ_TIMEOUT_S))
        try:
            for _ in range(100):
                line = self.rfile.readline(65537)
                if not line or line in (b"\r\n", b"\n"):
                    break
        except (TimeoutError, OSError):
            pass
        # Запрос не разбирался штатно — send_response обращается к этим полям.
        self.requestline = ""
        self.request_version = self.protocol_version
        self._fail(503, "BUSY", "server busy")


class FanHTTPServer(ThreadingHTTPServer):
    """HTTP-сервер с пределом одновременно обслуживаемых запросов."""

    daemon_threads = True
    request_queue_size = 16

    def __init__(self, address, handler=Handler, max_workers: int = MAX_WORKERS):
        self._slots = threading.BoundedSemaphore(max(1, int(max_workers)))
        self._count_lock = threading.Lock()
        self._active = 0
        super().__init__(address, handler)

    def active_workers(self) -> int:
        with self._count_lock:
            return self._active

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            # Отказ обрабатывается синхронно (без слота и без потока): обработчик
            # прочитает заголовки и ответит 503.
            try:
                _BusyHandler(request, client_address, self)
            except Exception:
                self.handle_error(request, client_address)
            finally:
                self.shutdown_request(request)
            return
        try:
            threading.Thread(target=self._serve, args=(request, client_address), daemon=True).start()
        except RuntimeError:  # поток не удалось запустить — слот возвращаем
            self._slots.release()
            self.shutdown_request(request)

    def _serve(self, request, client_address):
        with self._count_lock:
            self._active += 1
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)
            with self._count_lock:
                self._active -= 1
            self._slots.release()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError)):
            return  # обрыв или медленный клиент — не ошибка сервера
        super().handle_error(request, client_address)


def make_server(port=None, *, address: str = "127.0.0.1", max_workers: int = MAX_WORKERS) -> FanHTTPServer:
    """Собрать сервер (port=0 — свободный порт; удобно в тестах)."""
    return FanHTTPServer((address, PORT if port is None else port), Handler, max_workers)


if __name__ == "__main__":
    make_server().serve_forever()
