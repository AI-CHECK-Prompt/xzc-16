"""
设备-Lot 归因配对 worker (SPC 第二期, 2026-07-21 修订)

每 ATTR_INTERVAL 秒:
  1. 维护 lot_yield_rolling: 按 Lot 事件段 (gap-based) 聚合
     — 同 Lot+设备, 事件间隔 > LOT_SEG_GAP_MIN 分钟才切段.
     — 长 Lot (2h 量级) 不再被静态切桶, 整段持续良率下跌聚为 1 段.
  2. 找 Cpk 下降窗口 (< 1.33)
  3. 找 Lot 良率下降段 (mean < 90)
  4. 算每个 Lot 整体加工过程的良率峰谷差 (process_drop, 治本项)
  5. 时间窗相交 + Lot 使用过此设备 → 写入 attribution_results
     — UPSERT 保留最高分, 不再 DELETE+INSERT 覆盖根因设备的窗口.

打分 (2026-07-21 改造, 4 项):
  score = 0.50 * process_drop    (整 Lot 加工良率峰谷差, 治本项)
        + 0.20 * overlap_ratio   (Cpk 窗口与 Lot 段重叠度)
        + 0.20 * cpk_drop        (Cpk 跌幅)
        + 0.10 * yield_drop      (单段良率跌幅)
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
# Lot 事件段切分: 连续事件间隔 > 该阈值 (分钟) 才切段.
# 默认 30min 兼容 SPC "30min 滚动" 命名, 但语义是"事件段"非"整点桶".
SEG_GAP_MIN = int(os.getenv("LOT_SEG_GAP_MIN", "30"))


def _rebuild_lot_yield_rolling(conn, since):
    """
    按 Lot 事件段 (gap-based) 重建 lot_yield_rolling.
    同一 (tenant, lot, eqpt) 下, 事件间隔 > SEG_GAP_MIN 分钟视为不同段.
    一段内所有事件视为该 Lot 的"一段加工过程", 段内聚合 mean/min/std/event_n/span.
    """
    conn.execute(text("""
        INSERT INTO lot_yield_rolling
          (tenant_id, lot_id, eqpt_id, window_start, window_end,
           mean_yield, std_yield, min_yield, event_n, span_seconds)
        WITH events AS (
            SELECT tenant_id, lot_id, eqpt_id, ts, yield_pct,
                   LAG(ts) OVER (
                       PARTITION BY tenant_id, lot_id, eqpt_id ORDER BY ts
                   ) AS prev_ts
            FROM lot_yield_events
            WHERE ts >= :s
        ),
        seg AS (
            SELECT *,
                   SUM(CASE WHEN prev_ts IS NULL
                             OR ts - prev_ts > make_interval(mins => :gap)
                            THEN 1 ELSE 0 END)
                       OVER (PARTITION BY tenant_id, lot_id, eqpt_id
                             ORDER BY ts
                             ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                       ) AS seg_id
            FROM events
        )
        SELECT tenant_id, lot_id, eqpt_id,
               MIN(ts) AS window_start,
               MAX(ts) AS window_end,
               AVG(yield_pct) AS mean_yield,
               STDDEV_POP(yield_pct) AS std_yield,
               MIN(yield_pct) AS min_yield,
               COUNT(*)::INT AS event_n,
               EXTRACT(EPOCH FROM (MAX(ts) - MIN(ts)))::INT AS span_seconds
        FROM seg
        GROUP BY tenant_id, lot_id, eqpt_id, seg_id
        ON CONFLICT (tenant_id, lot_id, eqpt_id, window_start) DO UPDATE
          SET window_end    = EXCLUDED.window_end,
              mean_yield    = EXCLUDED.mean_yield,
              std_yield     = EXCLUDED.std_yield,
              min_yield     = EXCLUDED.min_yield,
              event_n       = EXCLUDED.event_n,
              span_seconds  = EXCLUDED.span_seconds
    """), {"s": since, "gap": SEG_GAP_MIN})


def _compute_lot_process_drop(conn, since):
    """
    算每个 Lot 24h 内整体加工的良率峰谷差.
    治本: 整 Lot 良率从峰值跌到谷底, 不论被切多少段都反映"完整下跌幅度".
    """
    rows = conn.execute(text("""
        SELECT tenant_id, lot_id,
               MAX(yield_pct) AS max_y,
               MIN(yield_pct) AS min_y
        FROM lot_yield_events
        WHERE ts >= :s
        GROUP BY tenant_id, lot_id
    """), {"s": since}).fetchall()
    out = {}
    for r in rows:
        if r.max_y and r.max_y > 0:
            # 分母 10% — 10% 良率下跌归一化到 1.0, 5~8% 下跌 → 0.5~0.8.
            out[(r.tenant_id, r.lot_id)] = min(1.0, (r.max_y - r.min_y) / 10.0)
        else:
            out[(r.tenant_id, r.lot_id)] = 0.0
    return out


def run_once():
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=24)
    written = 0
    with engine.begin() as conn:
        # 1) 维护 lot_yield_rolling — Lot 事件段聚合 (治切碎)
        _rebuild_lot_yield_rolling(conn, since)

        # 2) Cpk 下降窗口
        bad_cpk = conn.execute(text("""
            SELECT tenant_id, eqpt_id, param_name, window_start, window_end, cpk
            FROM cpk_results
            WHERE cpk < 1.33 AND window_end >= :s
            ORDER BY window_end DESC LIMIT 200
        """), {"s": since}).fetchall()

        # 3) Lot 良率下降段
        bad_yield = conn.execute(text("""
            SELECT tenant_id, lot_id, eqpt_id, window_start, window_end,
                   mean_yield, min_yield, event_n, span_seconds
            FROM lot_yield_rolling
            WHERE mean_yield < 90 AND window_end >= :s
            ORDER BY window_end DESC LIMIT 200
        """), {"s": since}).fetchall()

        # 4) Lot 整体加工良率峰谷差 (治本打分项)
        proc_drop = _compute_lot_process_drop(conn, since)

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
                # 综合分 (4 项)
                overlap_sec = (min(c.window_end, y.window_end) - max(c.window_start, y.window_start)).total_seconds()
                span_sec = max((c.window_end - c.window_start).total_seconds(), 1)
                overlap_ratio = min(1.0, overlap_sec / span_sec)
                cpk_drop = max(0.0, 1.33 - c.cpk) / 1.33
                yield_drop = max(0.0, 90 - y.mean_yield) / 90
                p_drop = proc_drop.get((c.tenant_id, y.lot_id), 0.0)
                score = round(0.50 * p_drop
                              + 0.20 * overlap_ratio
                              + 0.20 * cpk_drop
                              + 0.10 * yield_drop, 3)
                # UPSERT: 同 (lot, eqpt, param) 只保留最高分那条, 不覆盖
                conn.execute(text("""
                    INSERT INTO attribution_results
                      (tenant_id, lot_id, eqpt_id, param_name,
                       cpk_window_start, cpk_window_end,
                       lot_window_start, lot_window_end,
                       correlation_score, evidence_json)
                    VALUES (:t, :l, :e, :p, :cws, :cwe, :lws, :lwe, :sc, :ev::jsonb)
                    ON CONFLICT (tenant_id, lot_id, eqpt_id, param_name) DO UPDATE
                    SET cpk_window_start  = EXCLUDED.cpk_window_start,
                        cpk_window_end    = EXCLUDED.cpk_window_end,
                        lot_window_start  = EXCLUDED.lot_window_start,
                        lot_window_end    = EXCLUDED.lot_window_end,
                        correlation_score = EXCLUDED.correlation_score,
                        evidence_json     = EXCLUDED.evidence_json,
                        created_at        = now()
                    WHERE EXCLUDED.correlation_score > attribution_results.correlation_score
                """), {"t": c.tenant_id, "l": y.lot_id,
                       "e": c.eqpt_id, "p": c.param_name,
                       "cws": c.window_start, "cwe": c.window_end,
                       "lws": y.window_start, "lwe": y.window_end,
                       "sc": score,
                       "ev": json.dumps({
                           "cpk": c.cpk,
                           "mean_yield": y.mean_yield,
                           "min_yield": y.min_yield,
                           "process_drop": p_drop,
                           "overlap_ratio": overlap_ratio,
                           "lot_segment_span_s": y.span_seconds,
                       })})
                written += 1
                log.info(f"{c.eqpt_id}/{c.param_name} lot={y.lot_id} score={score:.3f} "
                         f"cpk={c.cpk:.2f} y={y.mean_yield:.1f} pdrop={p_drop:.2f}")
    if written == 0:
        log.info("tick done, no attribution")


def main():
    log.info(f"start, interval={INTERVAL}s, seg_gap={SEG_GAP_MIN}min")
    while True:
        try:
            run_once()
        except Exception as e:
            log.exception(f"err: {e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
