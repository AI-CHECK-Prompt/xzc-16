"""
设备-Lot 归因配对 worker (SPC 第二期)

每 ATTR_INTERVAL 秒:
  1. 找 Cpk 下降窗口(< 1.33) + Lot 良率滚动下降窗口(< 90%)
  2. 时间窗相交 + Lot 使用过此设备 → 写入 attribution_results
  3. correlation_score = 0.4*overlap + 0.3*cpk_drop + 0.3*yield_drop
"""
import os
import time
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from sqlalchemy import create_engine, text

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas",
)
engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)

log = logging.getLogger("spc.attr")
log.setLevel(logging.INFO)
h = logging.StreamHandler(sys.stdout)
h.setFormatter(logging.Formatter("%(asctime)s 【SPC-ATTR】 %(levelname)s %(message)s"))
log.addHandler(h)

INTERVAL = int(os.getenv("ATTR_INTERVAL", "300"))


def run_once():
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=24)
    written = 0
    with engine.begin() as conn:
        # 1) 维护 lot_yield_rolling (基于 lot_yield_events)
        # 计算每 Lot 每 30min 滚动均值
        conn.execute(text("""
            INSERT INTO lot_yield_rolling
              (tenant_id, lot_id, eqpt_id, window_start, window_end, mean_yield, std_yield)
            SELECT tenant_id, lot_id, eqpt_id,
                   date_trunc('hour', ts) AS ws,
                   date_trunc('hour', ts) + interval '30 min' AS we,
                   AVG(yield_pct), STDDEV_POP(yield_pct)
            FROM lot_yield_events
            WHERE ts >= :s
            GROUP BY tenant_id, lot_id, eqpt_id, ws
            ON CONFLICT DO NOTHING
        """), {"s": since})
        # 2) 找 Cpk 下降窗口
        bad_cpk = conn.execute(text("""
            SELECT tenant_id, eqpt_id, param_name, window_start, window_end, cpk
            FROM cpk_results
            WHERE cpk < 1.33 AND window_end >= :s
            ORDER BY window_end DESC LIMIT 200
        """), {"s": since}).fetchall()
        # 3) 找 Lot 良率下降窗口
        bad_yield = conn.execute(text("""
            SELECT tenant_id, lot_id, eqpt_id, window_start, window_end, mean_yield
            FROM lot_yield_rolling
            WHERE mean_yield < 90 AND window_end >= :s
            ORDER BY window_end DESC LIMIT 200
        """), {"s": since}).fetchall()
        for c in bad_cpk:
            for y in bad_yield:
                if c.tenant_id != y.tenant_id:
                    continue
                # 时间窗相交
                if c.window_end < y.window_start or c.window_start > y.window_end:
                    continue
                # Lot 是否用过此设备
                used = conn.execute(text("""
                    SELECT 1 FROM lot_yield_events
                    WHERE tenant_id=:t AND lot_id=:l AND eqpt_id=:e LIMIT 1
                """), {"t": c.tenant_id, "l": y.lot_id, "e": c.eqpt_id}).fetchone()
                if not used:
                    continue
                # 综合分
                overlap_sec = (min(c.window_end, y.window_end) - max(c.window_start, y.window_start)).total_seconds()
                span_sec = max((c.window_end - c.window_start).total_seconds(), 1)
                overlap_ratio = min(1.0, overlap_sec / span_sec)
                cpk_drop = max(0.0, 1.33 - c.cpk) / 1.33
                yield_drop = max(0.0, 90 - y.mean_yield) / 90
                score = round(0.4 * overlap_ratio + 0.3 * cpk_drop + 0.3 * yield_drop, 3)
                # 去重: 同 (lot, eqpt, param) 24h 内只一条
                conn.execute(text("""
                    DELETE FROM attribution_results
                    WHERE tenant_id=:t AND lot_id=:l AND eqpt_id=:e AND param_name=:p
                      AND created_at >= :s
                """), {"t": c.tenant_id, "l": y.lot_id,
                       "e": c.eqpt_id, "p": c.param_name, "s": since})
                conn.execute(text("""
                    INSERT INTO attribution_results
                      (tenant_id, lot_id, eqpt_id, param_name,
                       cpk_window_start, cpk_window_end, lot_window_start, lot_window_end,
                       correlation_score, evidence_json)
                    VALUES (:t, :l, :e, :p, :cws, :cwe, :lws, :lwe, :sc, :ev::jsonb)
                """), {"t": c.tenant_id, "l": y.lot_id,
                       "e": c.eqpt_id, "p": c.param_name,
                       "cws": c.window_start, "cwe": c.window_end,
                       "lws": y.window_start, "lwe": y.window_end,
                       "sc": score,
                       "ev": json.dumps({"cpk": c.cpk, "mean_yield": y.mean_yield,
                                          "overlap_ratio": overlap_ratio})})
                written += 1
                log.info(f"{c.eqpt_id} lot={y.lot_id} score={score:.2f} cpk={c.cpk:.2f} y={y.mean_yield:.1f}")
    if written == 0:
        log.info("tick done, no attribution")


def main():
    log.info(f"start, interval={INTERVAL}s")
    while True:
        try:
            run_once()
        except Exception as e:
            log.exception(f"err: {e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
