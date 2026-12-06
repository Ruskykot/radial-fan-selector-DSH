"""Тесты валидации входа и контракта ошибок (P0).

Проверяют, что мусорные значения отклоняются кодом INVALID_INPUT, границы
config.json применяются, а отсутствие или порча справочников дают DATA_ERROR,
а не исключение наружу.

Тесты порчи данных кладут копию справочников в reports/ и подменяют
FAN_DATA_DIR; если записать не удалось — подменяют загрузчик JSON.
Поведение run_selection в обоих случаях одинаково.

Запуск (из корня пакета select-radial-fan):
    python tests/test_validation.py
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fan_selector import repositories  # noqa: E402
from fan_selector.select import run_selection  # noqa: E402

DATA_FILES = ("config.json", "motors.json", "vfd.json", "impellers.json", "catalog.json")


def _error(payload):
    res = run_selection(payload)
    assert "error" in res, (payload, res.get("summary"))
    return res["error"]


REPORTS = ROOT / "reports"  # игнорируется git (см. .gitignore) и доступен на запись


def _temp_dir(prefix):
    """Каталог для тестовых справочников (в reports/, очищается вызывающим)."""
    REPORTS.mkdir(exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=prefix, dir=REPORTS))


@contextlib.contextmanager
def _data_dir(path):
    """Подменить каталог справочников через FAN_DATA_DIR — его читает data_dir()."""
    old = os.environ.get("FAN_DATA_DIR")
    os.environ["FAN_DATA_DIR"] = str(path)
    repositories.clear_cache()
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("FAN_DATA_DIR", None)
        else:
            os.environ["FAN_DATA_DIR"] = old
        repositories.clear_cache()


def _broken_copy(fans_payload):
    """Копия справочников с испорченным fans.json или None, если каталог недоступен на запись."""
    tmp = _temp_dir("fs-bad-data-")
    try:
        for name in DATA_FILES:
            shutil.copy(os.path.join(repositories.data_dir(), name), os.path.join(tmp, name))
        with open(os.path.join(tmp, "fans.json"), "w", encoding="utf-8") as f:
            f.write(fans_payload)
        return tmp
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
        return None


class _BrokenLoader:
    """Подмена загрузчика JSON для сред, где нельзя писать файлы."""

    def __init__(self, original, payload=None):
        self.original = original
        self.payload = payload

    def __call__(self, filename):
        if filename != "fans.json":
            return self.original(filename)
        if self.payload is None:
            raise json.JSONDecodeError("Expecting ',' delimiter", '{"broken"', 10)
        return json.loads(self.payload)


def _with_broken_fans(payload, use_loader_error):
    original_loader = repositories._load_json
    tmp = _broken_copy(payload)
    try:
        if tmp is not None:
            with _data_dir(tmp):
                return _error({"q_req": 7500.0, "p_req": 700.0})
        repositories._load_json = _BrokenLoader(original_loader, None if use_loader_error else payload)
        return _error({"q_req": 7500.0, "p_req": 700.0})
    finally:
        repositories._load_json = original_loader
        repositories.clear_cache()
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def test_reference_point_ok():
    """Эталонная точка считается и не выдаёт ошибок."""
    res = run_selection({"q_req": 7500.0, "p_req": 700.0})
    assert "error" not in res, res.get("error")
    assert res["summary"]["passed"] == 6, res["summary"]


def test_non_finite_rejected():
    """NaN и бесконечность отклоняются как INVALID_INPUT."""
    for field, value in (
        ("q_req", float("nan")),
        ("q_req", float("inf")),
        ("p_req", float("nan")),
        ("p_req", float("-inf")),
        ("d_reg_max", float("nan")),
    ):
        payload = {"q_req": 7500.0, "p_req": 700.0}
        payload[field] = value
        err = _error(payload)
        assert err["code"] == "INVALID_INPUT", (field, value, err)


def test_out_of_range_rejected():
    """Границы config.validation применяются ко входу."""
    for payload in (
        {"q_req": 1e9, "p_req": 700.0},
        {"q_req": -5.0, "p_req": 700.0},
        {"q_req": 50.0, "p_req": 700.0},
        {"q_req": 7500.0, "p_req": -5.0},
        {"q_req": 7500.0, "p_req": 5.0},
        {"q_req": 7500.0, "p_req": 10001.0},
    ):
        err = _error(payload)
        assert err["code"] == "INVALID_INPUT", (payload, err)


def test_typo_in_enums_rejected():
    """Опечатка в перечислении не превращается в молчаливый дефолт."""
    assert _error({"q_req": 7500.0, "p_req": 700.0, "pressure_type": "Полн"})["code"] == "INVALID_INPUT"
    assert _error({"q_req": 7500.0, "p_req": 700.0, "pressure_type": ""})["code"] == "INVALID_INPUT"
    assert _error({"q_req": 7500.0, "p_req": 700.0, "regulation_mode": "vdf"})["code"] == "INVALID_INPUT"
    assert _error({"q_req": 7500.0, "p_req": 700.0, "regulation_mode": "COMPARE"})["code"] == "INVALID_INPUT"


def test_enum_aliases_accepted():
    """Канонические значения и документированные синонимы принимаются."""
    for value, expected in (
        ("FULL", "Полное"),
        ("full", "Полное"),
        ("Полное", "Полное"),
        ("STATIC", "Статическое"),
        ("static", "Статическое"),
        ("Статическое", "Статическое"),
    ):
        res = run_selection({"q_req": 7500.0, "p_req": 700.0, "pressure_type": value})
        assert "error" not in res, (value, res.get("error"))
        assert res["query"]["pressure_type"] == expected, (value, res["query"])

    for value in ("THROTTLE", "throttle", "дроссельное", "VFD", "vfd", "частотное", "чрп"):
        res = run_selection({
            "q_req": 7500.0, "p_req": 700.0,
            "regulation_mode": value, "freq_min_hz": 30, "freq_max_hz": 60,
        })
        assert "error" not in res, (value, res.get("error"))


def test_missing_field_rejected():
    """Отсутствие обязательных полей — INVALID_INPUT, а не исключение."""
    assert _error({"q_req": 7500.0})["code"] == "INVALID_INPUT"
    assert _error({"p_req": 700.0})["code"] == "INVALID_INPUT"
    assert _error({})["code"] == "INVALID_INPUT"
    assert _error("не объект")["code"] == "INVALID_INPUT"


def test_freq_range_rejected():
    """Некорректный диапазон частоты отклоняется."""
    err = _error({
        "q_req": 7500.0, "p_req": 700.0, "regulation_mode": "VFD",
        "freq_min_hz": 60.0, "freq_max_hz": 50.0,
    })
    assert err["code"] == "INVALID_INPUT", err


def test_negative_d_reg_rejected():
    """Отрицательное дорегулирование отклоняется."""
    err = _error({"q_req": 7500.0, "p_req": 700.0, "d_reg_max": -1.0})
    assert err["code"] == "INVALID_INPUT", err


def test_data_error_on_missing_files():
    """Отсутствующие справочники дают DATA_ERROR (контракт: без исключений)."""
    tmp = _temp_dir("fs-no-data-")
    try:
        with _data_dir(tmp):
            assert _error({"q_req": 7500.0, "p_req": 700.0})["code"] == "DATA_ERROR"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_data_error_on_corrupted_files():
    """Битый JSON справочника даёт DATA_ERROR, а не падение."""
    assert _with_broken_fans('{"broken": [1, 2, 3', use_loader_error=True)["code"] == "DATA_ERROR"


def test_data_error_on_wrong_model():
    """Справочник с чужими полями (TypeError при сборке модели) — тоже DATA_ERROR."""
    payload = '[{"type": "Радиальный", "unknown_field": true}]'
    assert _with_broken_fans(payload, use_loader_error=False)["code"] == "DATA_ERROR"


def test_broken_copy_is_real():
    """Файловая ветка тестов реально создаёт копию справочников, а не подмену загрузчика."""
    tmp = _broken_copy("[]")
    assert tmp is not None, "не удалось создать копию справочников в reports/"
    assert (Path(tmp) / "fans.json").read_text(encoding="utf-8") == "[]"
    shutil.rmtree(tmp, ignore_errors=True)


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
    print("\nAll validation tests passed.")
