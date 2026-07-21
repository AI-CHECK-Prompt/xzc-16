"""
Cpk 滚动计算 worker (SPC 第二期)

每 INTERVAL 秒:
  1. 读 cpk_config (product+step+param 维度)
  2. 拉最近 window_min 的 eqpt_params
  3. 调 compute_cpk
  4. 写 cpk_results (去重: 同 (eqpt, param, bucket) 删除后插入)
"""
import os
import time
import logging
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, text

# 直接连 DB, 不走 wafer_common 包 (容器内可能无 wafer_common 路径)
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas",
)
engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)

# 纯标准库 Cpk 实现, 避免 import wafer_common
import math
def _compute_cpk(values, usl, lsl, target=None):
    n = len(values)
    if n < 2:
        return {"mean": float(values[0]) if n else 0.0, "std": 0.0, "n": n,
                "cp": 0.0, "cpk": 0.0, "cpkm": 0.0}
    mean = sum(values) / n
    var = sum((x - mean) ** 2 for x in values) / (n - 1)
    std = math.sqrt(var) if var > 0 else 0.0
    if std == 0:
        v = 999.0 if (lsl <= mean <= usl) else 0.0
        return {"mean": mean, "std": 0.0, "n": n, "cp": v, "cpk": v, "cpkm": v}
    cp = (usl - lsl) / (6 * std)
    cpu = (usl - mean) / (3 * std)
    cpl = (mean - lsl) / (3 * std)
    cpk = min(cpu, cpl)
    if target is not None:
        cpkm = cpk * (1 - abs(mean - target) / ((usl - lsl) / 2))
    else:
        cpkm = cpk
    return {"mean": mean, "std": std, "n": n, "cp": cp, "cpk": cpk, "cpkm": cpkm}

log = logging.getLogger("spc.cpk")
log.setLevel(logging.INFO)
h = logging.StreamHandler(sys.stdout)
h.setFormatter(logging.Formatter("%(asctime)s 【SPC-CPK】 %(levelname)s %(message)s"))
log.addHandler(h)

INTERVAL = int(os.getenv("CPK_INTERVAL", "30"))


def run_once():
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        # 取该租户下所有 cpk_config
        configs = conn.execute(text("""
            SELECT tenant_id, param_name, usl, lsl, target, window_min
            FROM cpk_config WHERE enabled_rules IS NOT NULL
        """)).fetchall()
        # 取近 2h 有数据的设备
        eqpts = conn.execute(text("""
            SELECT DISTINCT tenant_id, eqpt_id FROM eqpt_params
            WHERE ts >= now() - interval '2 hours'
        """)).fetchall()
        written = 0
        for cfg in configs:
            for eq in eqpts:
                if eq.tenant_id != cfg.tenant_id:
                    continue
                t_end = now
                t_start = now - timedelta(minutes=cfg.window_min)
                rows = conn.execute(text("""
                    SELECT value FROM eqpt_params
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                      AND ts >= :t0 AND ts <= :t1
                    ORDER BY ts DESC LIMIT 500
                """), {"t": cfg.tenant_id, "e": eq.eqpt_id, "p": cfg.param_name,
                       "t0": t_start, "t1": t_end}).fetchall()
                if len(rows) < cfg.window_min * 0.5:
                    continue
                vals = [r[0] for r in rows]
                r = _compute_cpk(vals, cfg.usl, cfg.lsl, cfg.target)
                # 同分钟桶去重
                bucket = t_end.replace(second=0, microsecond=0)
                conn.execute(text("""
                    DELETE FROM cpk_results
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                      AND window_end >= :b
                """), {"t": cfg.tenant_id, "e": eq.eqpt_id, "p": cfg.param_name, "b": bucket})
                conn.execute(text("""
                    INSERT INTO cpk_results
                      (tenant_id, eqpt_id, param_name, window_start, window_end,
                       mean, std, sample_n, cp, cpk, cpkm, usl, lsl, target)
                    VALUES (:t, :e, :p, :ws, :we, :m, :s, :n, :cp, :cpk, :cpkm, :usl, :lsl, :tg)
                """), {**{"t": cfg.tenant_id, "e": eq.eqpt_id, "p": cfg.param_name,
                          "ws": t_start, "we": t_end,
                          "m": r["mean"], "s": r["std"], "n": r["n"],
                          "cp": r["cp"], "cpk": r["cpk"], "cpkm": r["cpkm"],
                          "usl": cfg.usl, "lsl": cfg.lsl, "tg": cfg.target}})
                written += 1
        log.info(f"tick done, wrote {written} cpk rows, {len(eqpts)} eqpts x {len(configs)} configs")


def main():
    log.info(f"worker start, interval={INTERVAL}s")
    while True:
        try:
            run_once()
        except Exception as e:
            log.exception(f"err: {e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
