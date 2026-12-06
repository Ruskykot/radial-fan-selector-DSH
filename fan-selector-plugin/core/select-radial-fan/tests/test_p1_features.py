"""Тесты поведения этапа P1: ЧРП в статике, сортировка, предупреждения, шум.

Проверяют то, что изменилось по решениям P1:
- режим ЧРП учитывает `pressure_type` (STATIC ≠ FULL);
- сортировка ЧРП — по `n_in_w`, а не по частоте;
- в результате есть `warnings` (перекрут > 50 Гц, мало точек кривой);
- шум удалён: `noise_body_dba` = null, `noise_by_rpm` отсутствует;
- `repositories.data_dir()` и `Config.data_dir` читают FAN_DATA_DIR на каждом вызове.

Запуск (из корня пакета select-radial-fan):
    python tests/test_p1_features.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fan_selector import repositories  # noqa: E402
from fan_selector.config import load_config  # noqa: E402
from fan_selector.core import curve_warnings  # noqa: E402
from fan_selector.repositories import load_fans  # noqa: E402
from fan_selector.select import catalog_lookup, parse_request, run_selection  # noqa: E402

VFD_QUERY = {"q_req": 7500.0, "p_req": 700.0, "regulation_mode": "VFD",
             "freq_min_hz": 30.0, "freq_max_hz": 60.0}


def test_vfd_static_differs_from_full():
    """STATIC в ЧРП считается по статическому давлению, а не как FULL."""
    full = run_selection(dict(VFD_QUERY, pressure_type="FULL"))
    static = run_selection(dict(VFD_QUERY, pressure_type="STATIC"))
    assert "error" not in full and "error" not in static
    full_by_model = {r["model"]: r for r in full["results"] if r["passed"]}
    static_by_model = {r["model"]: r for r in static["results"] if r["passed"]}
    common = set(full_by_model) & set(static_by_model)
    assert common, "нет общих моделей для сравнения"
    diffs = [abs(full_by_model[m]["f_hz"] - static_by_model[m]["f_hz"]) for m in common]
    assert max(diffs) > 0.5, diffs
    # статика требует большего полного давления -> мощность не ниже
    assert max(static_by_model[m]["n_shaft_with_margin_w"] for m in common) > \
        max(full_by_model[m]["n_shaft_with_margin_w"] for m in common)


def test_vfd_sorted_by_input_power():
    """Сортировка ЧРП — по n_in_w (частота вторична)."""
    res = run_selection(VFD_QUERY)
    passed = [r for r in res["results"] if r["passed"]]
    powers = [r["n_in_w"] for r in passed]
    assert powers == sorted(powers), powers
    assert passed[0]["model"] == "ВР 86-77-6.3(0.9DN)-Y-X/1500", passed[0]["model"]
    assert abs(passed[0]["n_in_w"] - 2556.25) < 0.01, passed[0]["n_in_w"]
    # самый медленный вариант не первый
    slowest = min(passed, key=lambda r: r["f_hz"])
    assert slowest["model"] != passed[0]["model"]


def test_warnings_over_nominal_frequency():
    """При f_hz > 50 в warnings есть предупреждение о перекруте."""
    res = run_selection(VFD_QUERY)
    for r in res["results"]:
        if r["f_hz"] is not None and r["f_hz"] > 50.0:
            assert any("Перекрут" in w for w in r["warnings"]), (r["model"], r["warnings"])
        if r["f_hz"] is not None and r["f_hz"] <= 50.0:
            assert not any("Перекрут" in w for w in r["warnings"]), (r["model"], r["warnings"])


def test_warnings_about_curve_points():
    """Порог min_points_for_degree из конфигурации управляет предупреждением."""
    cfg = load_config()
    fan = load_fans()[0]
    strict = SimpleNamespace(min_points_for_degree=99, poly_degree=cfg.poly_degree)
    loose = SimpleNamespace(min_points_for_degree=2, poly_degree=cfg.poly_degree)
    assert curve_warnings(fan, strict), "ожидалось предупреждение о числе точек"
    assert not curve_warnings(fan, loose), "при низком пороге предупреждений быть не должно"
    # и в реальном результате предупреждение присутствует хотя бы у одной карточки
    res = run_selection({"q_req": 7500.0, "p_req": 700.0})
    assert any(any("Кривая содержит" in w for w in r["warnings"]) for r in res["results"])


def test_noise_removed():
    """Шум удалён из контракта и каталога."""
    res = run_selection({"q_req": 7500.0, "p_req": 700.0})
    for r in res["results"]:
        assert r["noise_body_dba"] is None, r["noise_body_dba"]
        assert "noise_by_rpm" not in r, r["model"]
    item = catalog_lookup({"series": ["ВР 86-77"], "dn": 6.3})["items"][0]
    assert "noise_by_rpm" not in item
    assert not hasattr(load_fans()[0], "noise_body")


def test_data_dir_is_dynamic():
    """Смена FAN_DATA_DIR действует без перезапуска, Config.data_dir — тот же путь."""
    cfg = load_config()
    original = os.environ.get("FAN_DATA_DIR")
    try:
        target = repositories.data_dir()
        os.environ["FAN_DATA_DIR"] = target
        assert repositories.data_dir() == target
        assert cfg.data_dir == target
        cfg2 = load_config()
        assert cfg2.data_dir == target
    finally:
        if original is None:
            os.environ.pop("FAN_DATA_DIR", None)
        else:
            os.environ["FAN_DATA_DIR"] = original


def test_q_display_from_config():
    """Дефолт q_display берётся из config.json, а не из литерала в модели."""
    cfg = load_config()
    req = parse_request({"q_req": 7500.0, "p_req": 700.0}, cfg)
    assert req.q_display == cfg.default_q_display, (req.q_display, cfg.default_q_display)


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
    print("\nAll P1 feature tests passed.")
