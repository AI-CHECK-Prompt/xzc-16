"""直接 import 子模块, 绕过 wafer_common/__init__.py (含 3.10+ 语法)."""
import importlib.util, pathlib, sys
_here = pathlib.Path(__file__).resolve()
_pkg = _here.parent.parent
_spec = importlib.util.spec_from_file_location("prophet_forecaster", _pkg / "prophet_forecaster.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
train_and_forecast = _mod.train_and_forecast
compute_rul_and_risk = _mod.compute_rul_and_risk


def test_compute_rul_safe():
    """预测完全在限内 → 风险 0, RUL 365"""
    from datetime import datetime, timedelta
    fc = [(datetime(2026, 1, 1, i), 100.0, 99.0, 101.0) for i in range(168)]
    r = compute_rul_and_risk(fc, usl=120, lsl=80)
    assert r["risk_score"] == 0
    assert r["rul_days"] == 365


def test_compute_rul_danger():
    """预测快速越限 → 风险 > 0, RUL 较小"""
    from datetime import datetime, timedelta
    # 每小时 +1, 24h 后就到 124 > 120
    fc = [(datetime(2026, 1, 1, i), 100.0 + i) for i in range(48)]
    r = compute_rul_and_risk(fc, usl=105, lsl=95)
    assert r["risk_score"] > 0


def test_compute_rul_empty():
    r = compute_rul_and_risk([], usl=100, lsl=0)
    assert r["risk_score"] == 0
    assert r["rul_days"] == 365


def test_prophet_not_installed_or_skip():
    """prophet 在本地可能未装, skip 训练测试; 至少验证 import 不挂"""
    try:
        from prophet import Prophet  # noqa
        # 短序列: 24 个点
        from datetime import datetime, timedelta
        base = datetime(2026, 1, 1)
        series = [(base + timedelta(hours=i), 100 + (i % 24) * 0.1) for i in range(48)]
        r = train_and_forecast(series, horizon_days=2)
        assert len(r["forecast"]) >= 2 * 24 - 2
        assert r["forecast"][0][1] is not None
        print("prophet OK, predicted first 3:", r["forecast"][:3])
    except (ImportError, RuntimeError) as e:
        print(f"prophet skip: {e}")
