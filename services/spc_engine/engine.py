"""
SPC Westgard 规则引擎 + 自动建工单 (SPC 第二期)

每 INTERVAL 秒:
  1. 拉近 60min eqpt_params, 按 (eqpt, param) 分组
  2. 用前 75% 做 baseline (in-control), 后 25% 末段做规则判定
  3. 触发的告警 → spc_alerts + work_orders (去重: 5min 桶)

2026-07-21 fix: R-4s / 2-2s / 4-1s / 10-x 加采样间隔门控 (max_gap_s),
  避免产线维护/换班/温控器离线等"小时级跨度"被误判为 1Hz 正常采样的
  瞬时极差, 消除 R-4s 在 02:00-03:00 换班窗口的"换班峰".
"""
import os
import time
import math
import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence
from sqlalchemy import create_engine, text

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas",
)
engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)

# 内置 Westgard 实现 (避免依赖 wafer_common 路径)
def _mean_std(xs):
    n = len(xs)
    if n < 2:
        return (xs[0] if n else 0.0, 0.0)
    m = sum(xs) / n
    v = sum((x - m) ** 2 for x in xs) / (n - 1)
    return (m, math.sqrt(v) if v > 0 else 0.0)


def _to_seconds(ts, prev):
    try:
        if isinstance(ts, datetime) and isinstance(prev, datetime):
            return (ts - prev).total_seconds()
        if isinstance(ts, datetime) and not isinstance(prev, datetime):
            return (ts.timestamp() - float(prev))
        if not isinstance(ts, datetime) and isinstance(prev, datetime):
            return (float(ts) - prev.timestamp())
        return float(ts) - float(prev)
    except Exception:
        return None


def _window_gaps_ok(timestamps, n, max_gap_s):
    """末 n 点相邻间隔是否都 ≤ max_gap_s. 时间戳缺失返回 True (兼容)."""
    if timestamps is None or len(timestamps) < 2:
        return True
    if len(timestamps) < n:
        return True
    for i in range(len(timestamps) - n + 1, len(timestamps)):
        g = _to_seconds(timestamps[i], timestamps[i - 1])
        if g is None or g < 0 or g > max_gap_s:
            return False
    return True


_RULE_SEVERITY = {
    "1-3s": "P2", "R-4s": "P2",
    "2-2s": "P3", "4-1s": "P3", "10-x": "P3",
}

# 默认与 wafer_common.spc_rules.DEFAULT_MAX_GAP_S 保持一致; 5min 足以覆盖
# 正常批次停顿, 又能拦下小时级换班/维护 gap. 可用 SPC_MAX_GAP_S 覆盖.
DEFAULT_MAX_GAP_S = 300.0


def _check_rules(series, enabled, baseline_mean, baseline_std,
                 timestamps=None, max_gap_s=DEFAULT_MAX_GAP_S):
    """内嵌 Westgard (与 wafer_common.spc_rules 逻辑一致), 加采样间隔门控."""
    if not series or baseline_std <= 0:
        return []
    mean, std = baseline_mean, baseline_std
    alerts = []
    last = series[-1]
    es = set(enabled or [])
    last_idx = len(series) - 1
    gap_guard = bool(timestamps) and len(timestamps) >= 2

    if "1-3s" in es and abs(last - mean) > 3 * std:
        alerts.append({"rule_code": "1-3s",
                       "message": f"点 {last:.4g} 越 ±3σ (mean={mean:.4g}, std={std:.4g})",
                       "severity": _RULE_SEVERITY["1-3s"], "index": last_idx})
    if "2-2s" in es and len(series) >= 2 and \
            (not gap_guard or _window_gaps_ok(timestamps, 2, max_gap_s)):
        a, b = series[-2], series[-1]
        if (a - mean) > 2 * std and (b - mean) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 +2σ",
                           "severity": _RULE_SEVERITY["2-2s"], "index": last_idx})
        elif (mean - a) > 2 * std and (mean - b) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 -2σ",
                           "severity": _RULE_SEVERITY["2-2s"], "index": last_idx})
    if "4-1s" in es and len(series) >= 4 and \
            (not gap_guard or _window_gaps_ok(timestamps, 4, max_gap_s)):
        w = series[-4:]
        if all((x - mean) > std for x in w):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 +1σ",
                           "severity": _RULE_SEVERITY["4-1s"], "index": last_idx})
        elif all((mean - x) > std for x in w):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 -1σ",
                           "severity": _RULE_SEVERITY["4-1s"], "index": last_idx})
    if "10-x" in es and len(series) >= 10 and \
            (not gap_guard or _window_gaps_ok(timestamps, 10, max_gap_s)):
        w = series[-10:]
        if all(x > mean for x in w):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点在均值上方",
                           "severity": _RULE_SEVERITY["10-x"], "index": last_idx})
        elif all(x < mean for x in w):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点在均值下方",
                           "severity": _RULE_SEVERITY["10-x"], "index": last_idx})
    if "R-4s" in es and len(series) >= 2 and \
            (not gap_guard or _window_gaps_ok(timestamps, 2, max_gap_s)):
        if abs(series[-1] - series[-2]) > 4 * std:
            gap_note = ""
            if gap_guard:
                g = _to_seconds(timestamps[-1], timestamps[-2])
                if g is not None:
                    gap_note = f", gap={g:.0f}s"
            alerts.append({"rule_code": "R-4s",
                           "message": f"相邻 2 点跨度 {abs(series[-1]-series[-2]):.4g} > 4σ{gap_note}",
                           "severity": _RULE_SEVERITY["R-4s"], "index": last_idx})
    return alerts

log = logging.getLogger("spc.engine")
log.setLevel(logging.INFO)
h = logging.StreamHandler(sys.stdout)
h.setFormatter(logging.Formatter("%(asctime)s 【SPC-ENG】 %(levelname)s %(message)s"))
log.addHandler(h)

INTERVAL = int(os.getenv("SPC_INTERVAL", "30"))
MAX_GAP_S = float(os.getenv("SPC_MAX_GAP_S", str(DEFAULT_MAX_GAP_S)))


def run_once():
    now = datetime.now(timezone.utc)
    since = now - timedelta(minutes=60)
    alerts_written = 0
    suppressed = 0  # 2026-07-21 fix: 因采样间隔门控被抑制的告警计数
    with engine.begin() as conn:
        pairs = conn.execute(text("""
            SELECT DISTINCT tenant_id, eqpt_id, param_name
            FROM eqpt_params WHERE ts >= :s
        """), {"s": since}).fetchall()
        for p in pairs:
            # 2026-07-21 fix: 同步拉 ts, 供 _check_rules 做采样间隔门控
            rows = conn.execute(text("""
                SELECT ts, value FROM eqpt_params
                WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:pn
                  AND ts >= :s ORDER BY ts ASC
            """), {"t": p.tenant_id, "e": p.eqpt_id, "pn": p.param_name,
                   "s": since}).fetchall()
            vals = [r[1] for r in rows]
            ts_list = [r[0] for r in rows]
            if len(vals) < 10:
                continue
            # baseline: 前 75% (in-control), 末段 25% 做判定
            split = max(int(len(vals) * 0.75), 10)
            baseline = vals[:split]
            check_part = vals[split:] if len(vals) > split else vals
            check_ts = ts_list[split:] if len(vals) > split else ts_list
            bmean, bstd = _mean_std(baseline)
            if bstd <= 0:
                continue
            cfg = conn.execute(text("""
                SELECT enabled_rules FROM cpk_config
                WHERE tenant_id=:t AND param_name=:pn LIMIT 1
            """), {"t": p.tenant_id, "pn": p.param_name}).fetchone()
            enabled = cfg[0] if cfg and cfg[0] else ["1-3s", "2-2s", "R-4s", "4-1s", "10-x"]
            alerts = _check_rules(check_part, enabled, bmean, bstd,
                                  timestamps=check_ts, max_gap_s=MAX_GAP_S)
            # 调试统计: 若启用 R-4s 但告警里没有, 怀疑长 gap 抑制时打印一条 INFO
            if "R-4s" in enabled and not any(a["rule_code"] == "R-4s" for a in alerts):
                if check_ts and len(check_ts) >= 2:
                    last_gap = _to_seconds(check_ts[-1], check_ts[-2])
                    if last_gap is not None and last_gap > MAX_GAP_S:
                        suppressed += 1
                        log.info(
                            f"gap-guard R-4s suppressed on {p.eqpt_id}/{p.param_name} "
                            f"(last_gap={last_gap:.0f}s > {MAX_GAP_S:.0f}s)")
            for a in alerts:
                # 5min 桶去重
                bucket = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
                existing = conn.execute(text("""
                    SELECT 1 FROM spc_alerts
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                      AND rule_code=:r AND ts >= :b LIMIT 1
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name,
                       "r": a["rule_code"], "b": bucket}).fetchone()
                if existing:
                    continue
                alert_id = conn.execute(text("""
                    INSERT INTO spc_alerts
                      (tenant_id, eqpt_id, param_name, rule_code, severity, message, ts)
                    VALUES (:t, :e, :p, :r, :sv, :m, :ts) RETURNING id
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name,
                       "r": a["rule_code"], "sv": a["severity"], "m": a["message"],
                       "ts": now}).scalar()
                wo_id = conn.execute(text("""
                    INSERT INTO work_orders (tenant_id, eqpt_id, alert_id, title, priority)
                    VALUES (:t, :e, :a, :ti, :pr) RETURNING id
                """), {"t": p.tenant_id, "e": p.eqpt_id, "a": alert_id,
                       "ti": f"[SPC] {p.eqpt_id} {p.param_name} 违反 {a['rule_code']}",
                       "pr": a["severity"]}).scalar()
                conn.execute(text("UPDATE spc_alerts SET work_order_id=:w WHERE id=:i"),
                             {"w": wo_id, "i": alert_id})
                alerts_written += 1
                log.info(f"alert {p.eqpt_id} {p.param_name} {a['rule_code']} → WO#{wo_id}")
    if alerts_written == 0 and suppressed == 0:
        log.info("tick done, no alerts")
    elif suppressed:
        log.info(f"tick done, alerts={alerts_written}, gap-guard suppressed={suppressed}")


def main():
    log.info(f"start, interval={INTERVAL}s, max_gap_s={MAX_GAP_S}")
    while True:
        try:
            run_once()
        except Exception as e:
            log.exception(f"err: {e}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
