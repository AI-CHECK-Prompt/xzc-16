"""
回归用例: Lot 良率切碎 → 归因漏报根因设备 (2026-07-21 修复)

故障链路 (修复前):
  - 长 Lot (2h) 的良率事件被整点 30min 桶切成 4 段
  - 每段单桶均值都是 ~75%, 单段 yield_drop ≈ 0.17
  - 归因打分 (窗口级): 0.4*overlap + 0.3*cpk_drop + 0.3*yield_drop
  - 根因设备 Cpk 1.0 + 完全重叠 + yield_drop 0.17 → score ≈ 0.36
  - 不达 0.5 高置信度阈值, 根因设备进不了 Top-3

修复后:
  - lot_yield_rolling 按 Lot 事件段 (gap-based) 聚合, 2h 持续 75% 聚为 1 段
  - 新增打分项 process_drop (整 Lot 良率峰谷差), 权重 0.5
  - 根因设备 score = 0.5*0.8 + 0.2*1.0 + 0.2*0.25 + 0.1*0.17 = 0.667 ✓

验证:
  1) 构造 1 个长 Lot: 2h 持续良率 75% (max 95, min 70)
  2) 2 台设备在 Lot 加工期间: 根因设备 Cpk=1.0, 非根因设备 Cpk=1.2
  3) Lot 同时也"用过"非根因设备 (满足 used 检查)
  4) 跑 worker.run_once()
  5) 断言:
     - lot_yield_rolling 中该 Lot 只生成 1~2 段 (修复前会是 4+ 段)
     - attribution_results 中根因设备 score >= 0.5
     - 根因设备排名高于非根因设备
     - 同一 (lot, eqpt, param) 只 1 条 (UPSERT 不覆盖)

退出码 0 = 全部通过
"""
import os
import sys
import time
from datetime import datetime, timedelta, timezone

# 让 worker 可 import
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "attribution_worker"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "services", "common"))

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas",
)
TENANT = "demo"
LOT_ID = f"REGR{os.getpid()}{int(time.time())}"
ROOT_EQPT = "EQP_ETCH_01"      # 根因设备
NONROOT_EQPT = "EQP_CMP_01"   # 非根因设备
NONROOT_EQPT2 = "EQP_LITHO_01"


def step(n, title):
    print(f"\n=== {n}. {title} ===")


def ok(msg):
    print(f"  ✓ {msg}")


def fail(msg):
    print(f"  ✗ {msg}")
    sys.exit(1)


def seed_data():
    """构造测试场景: 1 个长 Lot + 2 台设备, 跨度 2h."""
    from sqlalchemy import create_engine, text
    eng = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
    now = datetime.now(timezone.utc)
    # 锚点: 当前时刻往前 2 小时开始, 持续 2h
    t0 = now - timedelta(hours=2)

    rows_lot = []
    # 前 30min 良率 95% (Lot 加工初期, 正常)
    for i in range(60):
        ts = t0 + timedelta(seconds=30 * i)
        rows_lot.append((TENANT, LOT_ID, ROOT_EQPT, "ETCH", ts, 95.0, 25, 1))
    # 接下来 90min 良率 75% (Lot 持续下跌段)
    for i in range(60, 240):
        ts = t0 + timedelta(seconds=30 * i)
        rows_lot.append((TENANT, LOT_ID, ROOT_EQPT, "ETCH", ts, 75.0, 22, 8))

    # 非根因设备: 同一 Lot 也"走过", 模拟 Lot 跨多设备
    # 分布在整段 2h 内, 良率正常 (95%) 模拟"被路过但不影响良率"
    for i in range(0, 240, 4):  # 每 2min 一次, 60 条
        ts = t0 + timedelta(seconds=30 * i)
        rows_lot.append((TENANT, LOT_ID, NONROOT_EQPT, "CMP", ts, 95.0, 25, 1))
    for i in range(0, 240, 4):  # LITHO 也路过
        ts = t0 + timedelta(seconds=30 * i)
        rows_lot.append((TENANT, LOT_ID, NONROOT_EQPT2, "LITHO", ts, 95.0, 25, 1))

    # 根因设备 Cpk 窗口: 覆盖整段下跌 [t0+30min, t0+2h]
    cpk_window_start = t0 + timedelta(minutes=30)
    cpk_window_end = t0 + timedelta(hours=2)
    rows_cpk = [
        # 根因设备: Cpk=1.0 (远低于 1.33), 持续 90min
        (TENANT, ROOT_EQPT, "TEMP_C", cpk_window_start, cpk_window_end, 100.0, 5.0, 1.667, 1.0, 0.9, 90),
        # 非根因设备: Cpk=1.2 (也低于 1.33, 但重叠度低/良率未跌)
        (TENANT, NONROOT_EQPT, "PRESSURE_TORR", t0, t0 + timedelta(hours=2), 50.0, 4.0, 2.083, 1.2, 1.1, 120),
    ]

    with eng.begin() as conn:
        # 清理: 先删该 Lot 和 Cpk 测试数据 (避免累积)
        conn.execute(text("DELETE FROM attribution_results WHERE lot_id=:l"), {"l": LOT_ID})
        conn.execute(text("DELETE FROM lot_yield_rolling WHERE lot_id=:l"), {"l": LOT_ID})
        conn.execute(text("DELETE FROM lot_yield_events WHERE lot_id=:l"), {"l": LOT_ID})
        conn.execute(text("""DELETE FROM cpk_results
                             WHERE tenant_id=:t AND eqpt_id IN (:e1, :e2, :e3)
                               AND window_start >= :ws"""),
                     {"t": TENANT, "e1": ROOT_EQPT, "e2": NONROOT_EQPT, "e3": NONROOT_EQPT2,
                      "ws": t0 - timedelta(hours=1)})
        for r in rows_lot:
            conn.execute(text("""INSERT INTO lot_yield_events
                (tenant_id, lot_id, eqpt_id, step, ts, yield_pct, pass_count, fail_count)
                VALUES (:t, :l, :e, :s, :ts, :y, :p, :f)"""),
                {"t": r[0], "l": r[1], "e": r[2], "s": r[3], "ts": r[4],
                 "y": r[5], "p": r[6], "f": r[7]})
        for r in rows_cpk:
            conn.execute(text("""INSERT INTO cpk_results
                (tenant_id, eqpt_id, param_name, window_start, window_end,
                 mean, std, cp, cpk, cpkm, sample_n)
                VALUES (:t, :e, :p, :ws, :we, :m, :sd, :cp, :cpk, :cpkm, :n)"""),
                {"t": r[0], "e": r[1], "p": r[2], "ws": r[3], "we": r[4],
                 "m": r[5], "sd": r[6], "cp": r[7], "cpk": r[8], "cpkm": r[9], "n": r[10]})
    ok(f"种子数据: Lot {LOT_ID} 2h 持续 (95%→75%), "
       f"根因设备 {ROOT_EQPT} Cpk=1.0, 非根因 {NONROOT_EQPT}/{NONROOT_EQPT2} Cpk=1.2")


def run_worker():
    """跑一次 attribution_worker.run_once()."""
    # import 必须在 env DATABASE_URL 设置后
    import importlib
    import worker as wk
    importlib.reload(wk)
    # 切到 since=最近 3h, 覆盖我们种子的 2h
    from datetime import datetime, timedelta, timezone
    wk.ATTRIBUTION_SINCE_HRS = 3  # 不会生效, 我们的 run_once 写死 24h
    # 实际: run_once() 内部固定 24h, 我们种子的 t0 是 now-2h, 在 24h 内
    wk.run_once()
    return wk


def assert_lot_yield_rolling_has_few_segments(wk):
    """回归点 1: 2h 持续良率事件应聚为 1~2 段, 不再被切碎成 4 段."""
    with wk.engine.begin() as conn:
        rows = conn.execute(wk.text("""
            SELECT lot_id, eqpt_id, window_start, window_end,
                   mean_yield, min_yield, event_n, span_seconds
            FROM lot_yield_rolling
            WHERE tenant_id=:t AND lot_id=:l
            ORDER BY window_start
        """), {"t": TENANT, "l": LOT_ID}).all()
    n_segments = len(rows)
    if n_segments == 0:
        fail("lot_yield_rolling 居然为空 — worker 没跑?")
    # 根因设备: 应只 1 段 (整段 2h 持续)
    root_rows = [r for r in rows if r.eqpt_id == ROOT_EQPT]
    n_root = len(root_rows)
    if n_root > 2:
        fail(f"根因设备 {ROOT_EQPT} 被切成 {n_root} 段 (>2 段即触发切碎回归). "
             f"修复前会是 4 段; 修复后应 1 段.")
    # 段内跨度 ≥ 100min (我们的种子是 2h 持续, 间隔 30s, 不会因 30min gap 切段)
    for r in root_rows:
        if r.span_seconds and r.span_seconds < 30 * 60:
            fail(f"根因设备段跨度 {r.span_seconds}s 太短, 说明被 30min gap 错误切碎")
    # 段内均值应在 75~95% 之间
    for r in root_rows:
        if not (70 <= r.mean_yield <= 95):
            fail(f"根因设备段 mean_yield={r.mean_yield} 不在预期 70~95 范围")
    ok(f"lot_yield_rolling: 根因设备 {n_root} 段 (修复前 4 段), "
       f"非根因设备 {len([r for r in rows if r.eqpt_id != ROOT_EQPT])} 段. "
       f"无切碎 ✓")


def assert_root_equipment_top_ranked(wk):
    """回归点 2: 根因设备 score >= 0.5 且排名高于非根因设备."""
    with wk.engine.begin() as conn:
        rows = conn.execute(wk.text("""
            SELECT eqpt_id, param_name, correlation_score, evidence_json
            FROM attribution_results
            WHERE tenant_id=:t AND lot_id=:l
            ORDER BY correlation_score DESC
        """), {"t": TENANT, "l": LOT_ID}).all()
    if not rows:
        fail("attribution_results 为空 — worker 没写出归因")
    # 根因设备应排第 1
    if rows[0].eqpt_id != ROOT_EQPT:
        fail(f"根因设备 {ROOT_EQPT} 没排第 1! 实际 Top-1: {rows[0].eqpt_id} "
             f"score={rows[0].correlation_score}")
    # 根因设备 score >= 0.5 (高置信度)
    root_score = rows[0].correlation_score
    if root_score < 0.5:
        fail(f"根因设备 score={root_score} < 0.5, 没达到高置信度阈值 (用户期望)")
    # 非根因设备 score 应明显低于根因
    nonroot_scores = [r.correlation_score for r in rows if r.eqpt_id != ROOT_EQPT]
    for ns in nonroot_scores:
        if ns >= root_score:
            fail(f"非根因设备 score={ns} 不应 ≥ 根因 {root_score} (排名错位)")
    # 同一 (lot, eqpt, param) 只 1 条 (UPSERT 不覆盖)
    keys = [(r.eqpt_id, r.param_name) for r in rows]
    if len(keys) != len(set(keys)):
        from collections import Counter
        cnt = Counter(keys)
        dup = {k: v for k, v in cnt.items() if v > 1}
        fail(f"同 (eqpt, param) 出现多次, UPSERT 没生效: {dup}")
    # 打印详细
    print(f"  --- 归因结果 ({len(rows)} 条) ---")
    for r in rows:
        ev = r.evidence_json if isinstance(r.evidence_json, dict) else {}
        print(f"    {r.eqpt_id:14s} {r.param_name:15s} score={r.correlation_score:.3f}  "
              f"cpk={ev.get('cpk'):.2f}  y={ev.get('mean_yield'):.1f}  "
              f"pdrop={ev.get('process_drop', 0):.2f}")
    ok(f"根因设备 {ROOT_EQPT} score={root_score:.3f} ≥ 0.5 排 Top-1 ✓")
    ok(f"UPSERT 生效: 同一 (eqpt, param) 各 1 条, 共 {len(rows)} 条不重复 ✓")


def main():
    print(f"=== Lot 良率切碎 → 归因漏报根因设备 回归 ===  LOT={LOT_ID}")

    step(0, "健康检查 (DB 可达)")
    from sqlalchemy import create_engine, text as _text
    eng = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
    with eng.begin() as c:
        v = c.execute(_text("SELECT 1")).scalar()
    if v != 1:
        fail(f"DB 不可达: SELECT 1 = {v}")
    ok("DB ok")

    step(1, "种子数据: 2h 长 Lot + 2 台 Cpk 异常设备")
    seed_data()

    step(2, "跑 worker.run_once() (实际跑新打分校验)")
    run_worker()

    step(3, "回归点 1: lot_yield_rolling 不再切碎长 Lot")
    # worker 已在 run_once 内部 rebuild, 直接断言
    import worker as wk
    assert_lot_yield_rolling_has_few_segments(wk)

    step(4, "回归点 2: 根因设备 score ≥ 0.5 排 Top-1")
    assert_root_equipment_top_ranked(wk)

    print("\n=== Lot 良率切碎 → 归因漏报 回归通过 ✓ ===")


if __name__ == "__main__":
    main()
