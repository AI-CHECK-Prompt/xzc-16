"""
Prophet 时序预测封装 + RUL/风险评分 (SPC 第二期)

- train_and_forecast(series, horizon_days): 训练并返回预测
- compute_rul_and_risk(forecast, usl, lsl): 估算 7 天越限风险与 RUL
- 模型不落盘(避免容器内文件系统依赖), 内存训练
"""
from __future__ import annotations
from typing import Optional

try:
    from prophet import Prophet
    import pandas as pd
    _AVAILABLE = True
except ImportError:
    _AVAILABLE = False


def _check():
    if not _AVAILABLE:
        raise RuntimeError("prophet 未安装, 请 pip install prophet pandas")


def train_and_forecast(series: list[tuple], horizon_days: int = 7) -> dict:
    """
    series: [(datetime, float), ...] 时间序列(按时间升序)
    返回: {"forecast": [(ts, predicted, lower, upper), ...], "metrics": dict}
    """
    _check()
    df = pd.DataFrame(series, columns=["ds", "y"])
    m = Prophet(daily_seasonality=True, weekly_seasonality=True, interval_width=0.95)
    m.fit(df)
    future = m.make_future_dataframe(periods=horizon_days * 24, freq="H")
    fcst = m.predict(future)
    forecast = [
        (row["ds"].to_pydatetime(), float(row["yhat"]),
         float(row["yhat_lower"]), float(row["yhat_upper"]))
        for _, row in fcst.tail(horizon_days * 24).iterrows()
    ]
    return {"forecast": forecast, "metrics": {"horizon_days": horizon_days}}


def compute_rul_and_risk(forecast: list[tuple], usl: float, lsl: float) -> dict:
    """
    基于 7 天预测估算 RUL (Remaining Useful Life, 天) 与风险评分 (0-100)
    forecast: [(ts, predicted, lower, upper), ...]
    """
    if not forecast:
        return {"risk_score": 0, "rul_days": 365}
    # 越限(predicted 超 USL/LSL)
    danger = 0
    near = 0
    span = max(usl - lsl, 1e-9)
    for _, y, lo, hi in forecast:
        if y > usl or y < lsl:
            danger += 1
        elif abs(y - usl) / span < 0.1 or abs(y - lsl) / span < 0.1:
            near += 1
    total = len(forecast)
    # 风险 = 越限点权重 100 + 接近权重 30
    risk_score = min(100, int((danger * 100 + near * 30) / max(total, 1)))
    if danger > 0:
        first_danger_idx = next(i for i, (_, y, _, _) in enumerate(forecast)
                                if y > usl or y < lsl)
        rul_days = max(0, int(first_danger_idx / 24))
    else:
        rul_days = 365
    return {"risk_score": risk_score, "rul_days": rul_days}
