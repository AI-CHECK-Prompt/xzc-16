"""
设备健康度预测 worker (SPC 第二期)

每 FORECAST_INTERVAL 秒:
  1. 选每台设备每个 cpk_config 关键参数
  2. 拉最近 90 天小时均值(数据不足则小时原始聚合)
  3. 调 Prophet 训练 + 7 天预测
  4. 写 forecast_models + forecast_results
"""
import os
import time
import json
import logging
import sys
from datetime import datetime, timezone, timedelta
from sqlalchemy import create_engine, text

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas",
)
engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)

# 内嵌 Prophet 封装, 避免 import 路径问题
try:
    from prophet import Prophet
    import pandas as pd
    _PROPHET = True
except ImportError:
    _PROPHET = False

log = logging.getLogger("spc.forecast")
log.setLevel(logging.INFO)
h = logging.StreamHandler(sys.stdout)
h.setFormatter(logging.Formatter("%(asctime)s 【SPC-FCST】 %(levelname)s %(message)s"))
log.addHandler(h)

INTERVAL = int(os.getenv("FORECAST_INTERVAL", "3600"))  # 1h
HORIZON_DAYS = int(os.getenv("HORIZON_DAYS", "7"))


def _train_and_forecast(series, horizon_days=7):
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


def _compute_rul_and_risk(forecast, usl, lsl):
    if not forecast:
        return {"risk_score": 0, "rul_days": 365}
    danger = 0
    near = 0
    span = max(usl - lsl, 1e-9)
    for _, y, lo, hi in forecast:
        if y > usl or y < lsl:
            danger += 1
        elif abs(y - usl) / span < 0.1 or abs(y - lsl) / span < 0.1:
            near += 1
    total = len(forecast)
    risk_score = min(100, int((danger * 100 + near * 30) / max(total, 1)))
    if danger > 0:
        first = next(i for i, (_, y, _, _) in enumerate(forecast) if y > usl or y < lsl)
        rul_days = max(0, int(first / 24))
    else:
        rul_days = 365
    return {"risk_score": risk_score, "rul_days": rul_days}


def run_once():
    if not _PROPHET:
        log.error("prophet 未安装, 跳过本次训练")
        return
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        pairs = conn.execute(text("""
            SELECT DISTINCT p.tenant_id, p.eqpt_id, p.param_name
            FROM eqpt_params p
            JOIN cpk_config c
              ON c.tenant_id = p.tenant_id AND c.param_name = p.param_name
            WHERE p.ts >= now() - interval '7 days'
        """)).fetchall()
        trained = 0
        for p in pairs:
            try:
                rows = conn.execute(text("""
                    SELECT date_trunc('hour', ts) AS h, AVG(value) AS v
                    FROM eqpt_params
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:pn
                      AND ts >= now() - interval '7 days'
                    GROUP BY 1 ORDER BY 1
                """), {"t": p.tenant_id, "e": p.eqpt_id, "pn": p.param_name}).fetchall()
                if len(rows) < 24:
                    continue
                series = [(r[0], float(r[1])) for r in rows]
                cfg = conn.execute(text("""
                    SELECT usl, lsl FROM cpk_config
                    WHERE tenant_id=:t AND param_name=:pn LIMIT 1
                """), {"t": p.tenant_id, "pn": p.param_name}).fetchone()
                if not cfg:
                    continue
                usl, lsl = cfg[0], cfg[1]
                result = _train_and_forecast(series, horizon_days=HORIZON_DAYS)
                ver = conn.execute(text("""
                    SELECT COALESCE(MAX(version), 0) + 1 FROM forecast_models
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name}).scalar() or 1
                mid = conn.execute(text("""
                    INSERT INTO forecast_models
                      (tenant_id, eqpt_id, param_name, version, trained_at, metrics_json)
                    VALUES (:t, :e, :p, :v, :ta, :m::jsonb) RETURNING id
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name,
                       "v": ver, "ta": now,
                       "m": json.dumps({"horizon_days": HORIZON_DAYS})}).scalar()
                rul = _compute_rul_and_risk(result["forecast"], usl, lsl)
                # 只写最近一次预测 (避免膨胀)
                conn.execute(text("""
                    DELETE FROM forecast_results
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name})
                for ts, pred, lo, hi in result["forecast"]:
                    conn.execute(text("""
                        INSERT INTO forecast_results
                          (tenant_id, eqpt_id, param_name, model_id, ts, predicted, lower, upper, risk_score, rul_days)
                        VALUES (:t, :e, :p, :m, :ts, :pr, :lo, :hi, :rs, :rd)
                    """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name, "m": mid,
                           "ts": ts, "pr": pred, "lo": lo, "hi": hi,
                           "rs": rul["risk_score"], "rd": rul["rul_days"]})
                trained += 1
                log.info(f"{p.eqpt_id} {p.param_name} v{ver} risk={rul['risk_score']} rul={rul['rul_days']}d")
            except Exception as e:
                log.exception(f"{p.eqpt_id} {p.param_name} err: {e}")
        if trained == 0:
            log.info("tick done, no model trained (data 可能不足)")


def main():
    log.info(f"start, interval={INTERVAL}s, horizon={HORIZON_DAYS}d")
    while True:
        try:
            run_once()
        except Exception as e:
            log.exception(f"err: {e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
