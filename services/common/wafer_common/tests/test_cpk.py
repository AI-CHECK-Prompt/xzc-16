"""直接 import 子模块, 绕过 wafer_common/__init__.py (含 3.10+ 语法)."""
import importlib.util, pathlib
_here = pathlib.Path(__file__).resolve()
_pkg = _here.parent.parent
_spec = importlib.util.spec_from_file_location("cpk", _pkg / "cpk.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
compute_cpk = _mod.compute_cpk


def test_compute_cpk_basic():
    r = compute_cpk([10, 11, 9, 10.2, 9.8, 10.1, 9.9], usl=12, lsl=8, target=10)
    assert r["n"] == 7
    assert r["cp"] > 0
    assert r["cpk"] > 0


def test_compute_cpk_cpkm():
    r = compute_cpk([10.3, 10.4, 10.5, 10.4, 10.5, 10.3, 10.4], usl=12, lsl=8, target=10)
    assert r["cpkm"] < r["cpk"]
    assert r["cpkm"] > 0


def test_compute_cpk_low_std_high_cpk():
    r = compute_cpk([10.0] * 7, usl=12, lsl=8, target=10)
    assert r["std"] == 0 or r["cpk"] > 100


def test_compute_cpk_one_point():
    r = compute_cpk([10.0], usl=12, lsl=8, target=10)
    assert r["n"] == 1
    assert r["std"] == 0
