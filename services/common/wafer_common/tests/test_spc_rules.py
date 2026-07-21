"""直接 import 子模块, 绕过 wafer_common/__init__.py (含 3.10+ 语法)."""
import importlib.util, pathlib
_here = pathlib.Path(__file__).resolve()
_pkg = _here.parent.parent
_spec = importlib.util.spec_from_file_location("spc_rules", _pkg / "spc_rules.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
check_rules = _mod.check_rules

# 测试用基线: mean=10, std=1
BM, BS = 10.0, 1.0


def test_rule_1_3s():
    s = [10.0] * 5 + [13.5]  # 13.5 - 10 = 3.5 > 3*1
    a = check_rules(s, ["1-3s"], BM, BS)
    assert any(x["rule_code"] == "1-3s" for x in a), a


def test_rule_2_2s():
    s = [10.0] * 3 + [12.5, 12.6]  # 末两点超 +2σ
    a = check_rules(s, ["2-2s"], BM, BS)
    assert any(x["rule_code"] == "2-2s" for x in a), a


def test_rule_4_1s():
    s = [10.0] * 3 + [11.5, 11.6, 11.7, 11.8]  # 末 4 点超 +1σ
    a = check_rules(s, ["4-1s"], BM, BS)
    assert any(x["rule_code"] == "4-1s" for x in a), a


def test_rule_10x():
    s = [10.05 + 0.001 * i for i in range(10)]  # 末 10 点全在均值上
    a = check_rules(s, ["10-x"], BM, BS)
    assert any(x["rule_code"] == "10-x" for x in a), a


def test_rule_r4s():
    s = [10.0] * 5 + [10.0, 15.0]  # 末 2 点跨度 5 > 4
    a = check_rules(s, ["R-4s"], BM, BS)
    assert any(x["rule_code"] == "R-4s" for x in a), a


def test_no_alert():
    s = [10.0, 10.1, 9.9, 10.05, 9.95, 10.02, 10.0, 9.98, 10.01, 9.99, 10.0]
    a = check_rules(s, ["1-3s", "2-2s", "4-1s", "10-x", "R-4s"], BM, BS)
    assert a == [], a


def test_empty_series():
    assert check_rules([], ["1-3s"], BM, BS) == []


def test_disabled_rule():
    s = [10.0] * 5 + [13.5]
    a = check_rules(s, ["2-2s", "4-1s"], BM, BS)  # 1-3s 未启用
    assert a == [], a


def test_fallback_to_window_stats():
    """未传 baseline 时用 series 自身均值/σ"""
    s = [10.0] * 5 + [13.5]
    a = check_rules(s, ["1-3s"])  # 无 baseline
    # 自身 std 也会很大, 3.5 不会越 3σ, 因此不会告警(只是兜底)
    assert a == []


def test_low_baseline_std():
    """std=0 时直接不告警, 防止除零"""
    a = check_rules([10.0] * 10, ["1-3s"], BM, 0.0)
    assert a == []
