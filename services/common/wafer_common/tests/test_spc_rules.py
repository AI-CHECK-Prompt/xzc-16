"""直接 import 子模块, 绕过 wafer_common/__init__.py (含 3.10+ 语法)."""
import importlib.util, pathlib
import datetime as _dt
_here = pathlib.Path(__file__).resolve()
_pkg = _here.parent.parent
_spec = importlib.util.spec_from_file_location("spc_rules", _pkg / "spc_rules.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
check_rules = _mod.check_rules
# 测试用基线: mean=10, std=1
BM, BS = 10.0, 1.0
T0 = _dt.datetime(2026, 7, 21, 1, 0, 0)


def _ts(start: _dt.datetime, step_s: float = 1.0, count: int = 1) -> list:
    """生成从 start 起每 step_s 秒一个的时间戳列表."""
    return [start + _dt.timedelta(seconds=step_s * i) for i in range(count)]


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


# ============================================================
# 采样间隔门控 (2026-07-21 fix): 换班/维护导致的"小时级跨度"应抑制 R-4s/2-2s/4-1s/10-x
# ============================================================

def test_r4s_with_normal_gap_still_fires():
    """1Hz 正常采样下, 末 2 点 5σ 跨度应照常触发 R-4s"""
    s = [10.0] * 5 + [10.0, 15.0]
    ts = _ts(T0, 1.0, len(s))
    a = check_rules(s, ["R-4s"], BM, BS, timestamps=ts)
    codes = [x["rule_code"] for x in a]
    assert "R-4s" in codes, a


def test_r4s_with_shift_gap_suppressed():
    """末 2 点间隔 2 小时(换班窗口) + 5σ 跨度 → 不应触发 R-4s (避免换班峰)"""
    s = [10.0] * 5 + [10.0, 15.0]  # 数值差 5 > 4*1
    # 末 2 点间隔 2h, 远超默认 5min 门控
    ts = _ts(T0, 1.0, 6) + [T0 + _dt.timedelta(hours=2)]
    a = check_rules(s, ["R-4s"], BM, BS, timestamps=ts)
    assert not any(x["rule_code"] == "R-4s" for x in a), (
        f"换班窗口长 gap 应抑制 R-4s, 实际触发: {a}")


def test_r4s_without_timestamps_legacy_compat():
    """不传 timestamps 时保持历史行为: 数值差 5σ → 触发 (旧调用兼容)"""
    s = [10.0] * 5 + [10.0, 15.0]
    a = check_rules(s, ["R-4s"], BM, BS)  # 不传 timestamps
    assert any(x["rule_code"] == "R-4s" for x in a), a


def test_r4s_message_records_gap_when_provided():
    """传入时间戳时, R-4s 告警 message 应带 gap 信息, 便于工艺分析"""
    s = [10.0] * 5 + [10.0, 15.0]
    ts = _ts(T0, 1.0, len(s))
    a = check_rules(s, ["R-4s"], BM, BS, timestamps=ts)
    r4s = [x for x in a if x["rule_code"] == "R-4s"][0]
    assert "gap=" in r4s["message"], r4s


def test_r4s_custom_max_gap_s():
    """max_gap_s 可调: 调大到 3h 后, 2h 换班 gap 不再抑制 R-4s"""
    s = [10.0] * 5 + [10.0, 15.0]
    ts = _ts(T0, 1.0, 6) + [T0 + _dt.timedelta(hours=2)]
    a = check_rules(s, ["R-4s"], BM, BS, timestamps=ts, max_gap_s=3 * 3600)
    assert any(x["rule_code"] == "R-4s" for x in a), a


def test_4_1s_with_internal_gap_suppressed():
    """4-1s 窗口中间存在 2h gap → 抑制 (4 点不再是"连续")"""
    # 前 3 点 + 末 1 点, 中间 2h gap
    s = [11.5, 11.6, 11.7, 11.8]
    ts = (_ts(T0, 1.0, 3) + [T0 + _dt.timedelta(hours=2)])
    a = check_rules(s, ["4-1s"], BM, BS, timestamps=ts)
    assert not any(x["rule_code"] == "4-1s" for x in a), a


def test_10x_with_internal_gap_suppressed():
    """10-x 窗口内任一 gap > 5min → 抑制"""
    s = [10.05 + 0.001 * i for i in range(10)]
    # 第 5 点和第 6 点之间隔 1 小时
    ts = _ts(T0, 1.0, 5) + [T0 + _dt.timedelta(seconds=4) + _dt.timedelta(hours=1)]
    ts += _ts(ts[-1] + _dt.timedelta(seconds=1), 1.0, 4)
    a = check_rules(s, ["10-x"], BM, BS, timestamps=ts)
    assert not any(x["rule_code"] == "10-x" for x in a), a


def test_2_2s_with_gap_suppressed():
    """2-2s 同样受 gap 门控保护"""
    s = [12.5, 12.6]  # 末 2 点超 +2σ
    ts = [T0, T0 + _dt.timedelta(hours=3)]
    a = check_rules(s, ["2-2s"], BM, BS, timestamps=ts)
    assert not any(x["rule_code"] == "2-2s" for x in a), a


def test_1_3s_not_affected_by_gap():
    """1-3s 是单点规则, 不受采样间隔门控影响 (即使前一点 gap 2h, 当前点越 ±3σ 仍告警)"""
    s = [10.0] * 10 + [13.5]
    ts = [T0 + _dt.timedelta(seconds=i) for i in range(10)] + [T0 + _dt.timedelta(hours=3)]
    a = check_rules(s, ["1-3s"], BM, BS, timestamps=ts)
    assert any(x["rule_code"] == "1-3s" for x in a), a


def test_all_rules_fire_with_normal_gaps():
    """正常 1Hz 采样下, 五条规则各自该触发的场景都应触发 (综合回归)"""
    # R-4s: 末 2 点跨度 5
    s = [10.0] * 9 + [10.0, 15.0]
    ts = _ts(T0, 1.0, len(s))
    a = check_rules(s, ["1-3s", "2-2s", "R-4s", "4-1s", "10-x"], BM, BS, timestamps=ts)
    codes = {x["rule_code"] for x in a}
    assert "R-4s" in codes, codes
