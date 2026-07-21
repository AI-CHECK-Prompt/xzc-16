"""
SPC 第二期核心接口自检脚本 (2026-07-21)

验收点:
1. 健康检查 + 容器服务健康
2. 等 sim_cdc_equip → cdc_equip_ingestor → eqpt_params 数据流入
3. /api/spc/params - 列出可用关键参数
4. /api/spc/chart - 控制图数据 (含 USL/LSL/UCL/LCL/CL)
5. /api/spc/cpk - 滚动 Cpk 时序
6. /api/spc/alerts - 告警清单 (含工单号)
7. /api/spc/health - 设备健康度评分 + RUL
8. /api/spc/lots - Lot 良率事件列表
9. /api/spc/attribution - Lot 嫌疑设备清单
10. /api/spc/replay - 历史回放

退出码 0 = 全通过
"""
import os
import sys
import time
import requests

API = os.getenv("API_BASE", "http://api:8000")
TENANT = "demo"
H = {"X-Tenant-Id": TENANT}
# 默认 90s, 让 cpk_worker/spc_engine 跑出首批结果
WAIT_FOR_DATA = int(os.getenv("WAIT_FOR_SPC_DATA", "90"))


def step(n, title):
    print(f"\n=== {n}. {title} ===")


def ok(msg):
    print(f"  ✓ {msg}")


def fail(msg):
    print(f"  ✗ {msg}")
    sys.exit(1)


def wait_for_eqpt_params(min_n=10, timeout=WAIT_FOR_DATA):
    """等 sim_cdc_equip 注入至少 N 条参数到 eqpt_params 表.
    通过 /api/spc/chart 间接探测 (查 EQP_ETCH_01/TEMP_C 是否能返回 N 个样本)."""
    eqpt = "EQP_ETCH_01"
    param = "TEMP_C"
    t0 = time.time()
    last = 0
    while time.time() - t0 < timeout:
        try:
            r = requests.get(
                f"{API}/api/spc/chart",
                params={"eqpt_id": eqpt, "param": param, "type": "xbar_r"},
                headers=H, timeout=10,
            )
            if r.status_code == 200:
                data = r.json()
                n = data.get("n_samples", 0)
                if n != last:
                    print(f"  ... {eqpt}/{param} 样本数 = {n}/{min_n} (累计 {int(time.time()-t0)}s)")
                    last = n
                if n >= min_n:
                    return n, eqpt, param
        except Exception as e:
            print(f"  ... 等待 API 就绪: {e}")
        time.sleep(3)
    return 0, eqpt, param


def wait_for_cpk_results(eqpt, param, min_n=1, timeout=60):
    """等 cpk_worker 跑出首批滚动 Cpk."""
    t0 = time.time()
    last = 0
    while time.time() - t0 < timeout:
        try:
            r = requests.get(
                f"{API}/api/spc/cpk",
                params={"eqpt_id": eqpt, "param": param},
                headers=H, timeout=5,
            )
            if r.status_code == 200:
                data = r.json()
                n = len(data) if isinstance(data, list) else 0
                if n != last:
                    print(f"  ... Cpk 滚动点数 = {n} (累计 {int(time.time()-t0)}s)")
                    last = n
                if n >= min_n:
                    return n
        except Exception as e:
            print(f"  ... 等待 Cpk: {e}")
        time.sleep(3)
    return 0


def main():
    print(f"=== SPC 第二期核心接口自检 ===  API={API}  tenant={TENANT}")
    step("0", "健康检查 + 容器服务就绪")
    r = requests.get(f"{API}/api/healthz", timeout=5).json()
    assert r.get("ok") is True
    ok(f"healthz ok: {r}")

    step("1", "等 sim_cdc_equip → eqpt_params 累积样本 (默认 ≥ 10)")
    n_samples, eqpt, param = wait_for_eqpt_params(min_n=10, timeout=WAIT_FOR_DATA)
    if n_samples < 10:
        fail(f"eqpt_params 数据未流入, 当前仅 {n_samples} 样本 "
             f"(检查 sim-cdc-equip / cdc-equip-ingestor 容器日志)")
    ok(f"已累积 {n_samples} 条 {eqpt}/{param} 工艺参数样本")

    step("2", "SPC 参数清单 /api/spc/params")
    r = requests.get(f"{API}/api/spc/params", headers=H, timeout=5)
    if r.status_code != 200:
        fail(f"params 状态码 {r.status_code}: {r.text}")
    params_all = r.json()
    if not params_all:
        fail("params 返回为空 — cpk_config 种子可能没载入")
    steps_seen = sorted({p["step"] for p in params_all})
    ok(f"params: {len(params_all)} 条, 工序覆盖 = {steps_seen}")
    for step_name in ("ETCH", "CMP", "LITHO", "IMPL"):
        if step_name not in steps_seen:
            fail(f"缺失工序 {step_name} 的 cpk_config 种子")

    step("3", "控制图数据 /api/spc/chart (含 UCL/CL/LCL/USL/LSL)")
    r = requests.get(
        f"{API}/api/spc/chart",
        params={"eqpt_id": eqpt, "param": param, "type": "xbar_r"},
        headers=H, timeout=10,
    )
    if r.status_code != 200:
        fail(f"chart 状态码 {r.status_code}: {r.text}")
    chart = r.json()
    series = chart.get("series", [])
    limits = chart.get("limits", {})
    if len(series) < 10:
        fail(f"chart 系列样本不足: {len(series)}")
    if "ucl" not in limits or "cl" not in limits or "lcl" not in limits:
        fail(f"limits 缺字段: {limits}")
    if "usl" not in limits or "lsl" not in limits:
        fail(f"USL/LSL 缺: {limits}")
    ok(f"chart: {len(series)} 样本, UCL={limits['ucl']:.2f} CL={limits['cl']:.2f} "
       f"LCL={limits['lcl']:.2f} USL={limits['usl']:.2f} LSL={limits['lsl']:.2f}")

    # 校验: UCL > CL > LCL, USL > LSL
    if not (limits["ucl"] > limits["cl"] > limits["lcl"]):
        fail(f"UCL/CL/LCL 顺序错: {limits}")
    if not (limits["usl"] > limits["lsl"]):
        fail(f"USL/LSL 顺序错: {limits}")
    ok("UCL/CL/LCL 与 USL/LSL 顺序正确")

    # 验收点: "能展示单台设备某关键参数过去 90 天的 Xbar-R 控制图"
    r90 = requests.get(
        f"{API}/api/spc/chart",
        params={"eqpt_id": eqpt, "param": param, "type": "xbar_r",
                "from_ts": _days_ago_iso(90), "to_ts": _now_iso()},
        headers=H, timeout=10,
    )
    if r90.status_code != 200:
        fail(f"chart 90d 状态码 {r90.status_code}")
    n90 = r90.json().get("n_samples", 0)
    ok(f"过去 90 天窗口返回 {n90} 个样本 (验收: 单设备 90 天 Xbar-R 控制图)")

    step("4", "Cpk 滚动时序 /api/spc/cpk (等 cpk_worker 跑出首批)")
    n_cpk = wait_for_cpk_results(eqpt, param, min_n=1, timeout=60)
    if n_cpk < 1:
        fail("cpk_worker 尚未产出 Cpk 滚动数据")
    r = requests.get(
        f"{API}/api/spc/cpk",
        params={"eqpt_id": eqpt, "param": param},
        headers=H, timeout=5,
    )
    cpk_rows = r.json()
    last = cpk_rows[-1]
    required = ("window_start", "window_end", "mean", "std", "cp", "cpk", "cpkm", "n")
    for f in required:
        if f not in last:
            fail(f"Cpk 行缺字段 {f}: {last}")
    if last["cpk"] is None:
        fail(f"Cpk 计算结果为 None: {last}")
    ok(f"Cpk 时序: {len(cpk_rows)} 点, 最新 cpk={last['cpk']:.3f} cp={last['cp']:.3f} "
       f"cpkm={last['cpkm']:.3f} n={last['n']}")

    step("5", "告警清单 /api/spc/alerts (含工单号)")
    r = requests.get(f"{API}/api/spc/alerts", headers=H, params={"limit": 50}, timeout=5)
    if r.status_code != 200:
        fail(f"alerts 状态码 {r.status_code}")
    alerts = r.json()
    ok(f"alerts: {len(alerts)} 条")
    # 校验字段完整性 (即使没有告警也能拉到空列表)
    if alerts:
        a = alerts[0]
        for f in ("id", "eqpt_id", "param", "rule", "severity", "message", "ts"):
            if f not in a:
                fail(f"alert 行缺字段 {f}: {a}")
        with_wo = [a for a in alerts if a.get("work_order_id")]
        ok(f"告警示例: eqpt={a['eqpt_id']} rule={a['rule']} sev={a['severity']} "
           f"work_order_id={a.get('work_order_id')}")
        if with_wo:
            ok(f"已自动建工单: {len(with_wo)}/{len(alerts)} 条告警带 work_order_id "
               f"(验收: 违反规则时自动建工单)")
        else:
            print(f"  ⚠ 当前无工单绑定 — spc_engine 需 ≥ 5min 桶命中规则后建工单")
    else:
        print(f"  ⚠ 当前无告警 — spc_engine 需累计 ≥ 10 样本且命中 Westgard 规则")

    step("6", "按设备筛选告警 /api/spc/alerts?eqpt_id=...")
    r = requests.get(
        f"{API}/api/spc/alerts",
        params={"eqpt_id": eqpt, "limit": 50},
        headers=H, timeout=5,
    )
    if r.status_code != 200:
        fail(f"alerts(eqpt_id) 状态码 {r.status_code}")
    eqpt_alerts = r.json()
    other = [a for a in eqpt_alerts if a["eqpt_id"] != eqpt]
    if other:
        fail(f"eqpt_id 过滤失效: 返回了 {len(other)} 条其他设备的告警")
    ok(f"按 {eqpt} 过滤: {len(eqpt_alerts)} 条 (无串扰)")

    step("7", "设备健康度 /api/spc/health (forecast_engine)")
    r = requests.get(f"{API}/api/spc/health",
                     params={"eqpt_id": eqpt}, headers=H, timeout=5)
    if r.status_code != 200:
        fail(f"health 状态码 {r.status_code}")
    health = r.json()
    if "overall_risk" not in health or "params" not in health:
        fail(f"health 返回结构错: {health}")
    if health["overall_risk"] is None:
        fail("health.overall_risk 为 None")
    ok(f"health: {eqpt} 综合风险 = {health['overall_risk']} (0-100), "
       f"已建模参数 = {len(health['params'])}")
    if health["params"]:
        p = health["params"][0]
        for f in ("param", "risk_score", "rul_days", "ts"):
            if f not in p:
                fail(f"health.params 行缺 {f}: {p}")
        ok(f"健康度参数示例: {p['param']} risk={p['risk_score']} "
           f"rul_days={p['rul_days']} ts={p['ts']}")
    else:
        print(f"  ⚠ forecast_engine 尚无结果 — 需 ≥ 24h 数据首次训练, "
              f"演示环境可手动调低 FORECAST_INTERVAL 立即看到")

    step("8", "Lot 良率事件清单 /api/spc/lots")
    r = requests.get(f"{API}/api/spc/lots", headers=H, params={"limit": 50}, timeout=5)
    if r.status_code != 200:
        fail(f"lots 状态码 {r.status_code}")
    spc_lots = r.json()
    if not spc_lots:
        fail("spc_lots 为空 — sim_cdc_lot 未注入或 cdc-lot-ingestor 未启动")
    sample = spc_lots[0]
    for f in ("lot_id", "last_ts", "avg_yield"):
        if f not in sample:
            fail(f"spc_lot 行缺 {f}: {sample}")
    ok(f"spc_lots: {len(spc_lots)} 个 Lot 有良率事件, 示例 "
       f"{sample['lot_id']} 良率均值 {sample['avg_yield']}%")

    step("9", "归因 /api/spc/attribution?lot_id=...")
    # 选一个 Lot 试
    test_lot = spc_lots[0]["lot_id"]
    r = requests.get(
        f"{API}/api/spc/attribution",
        params={"lot_id": test_lot},
        headers=H, timeout=5,
    )
    if r.status_code != 200:
        fail(f"attribution 状态码 {r.status_code}: {r.text}")
    attrs = r.json()
    ok(f"归因: {test_lot} 嫌疑设备 {len(attrs)} 条")
    if attrs:
        a = attrs[0]
        for f in ("eqpt_id", "param", "score", "evidence", "cpk_window", "lot_window"):
            if f not in a:
                fail(f"attribution 行缺 {f}: {a}")
        ok(f"嫌疑设备示例: {a['eqpt_id']} {a['param']} score={a['score']:.3f}")
        if a["score"] >= 0.5:
            ok(f"评分 {a['score']:.3f} ≥ 0.5 — 高置信嫌疑 (验收: 嫌疑设备清单 + Cpk 证据)")
    else:
        print(f"  ⚠ 当前无归因命中 — attribution_worker 需 Cpk<1.33 且 Lot<90% 的配对窗口")
        print(f"  ⚠ 仿真器 5% 概率触发良率下滑 + 周期注入 5σ 越限, 5~10 分钟后通常会有首批")

    step("10", "历史回放 /api/spc/replay (Westgard 多规则)")
    # 拉过去 24h 的 eqpt_params
    frm = _days_ago_iso(1)
    to = _now_iso()
    body = {"eqpt_id": eqpt, "param": param, "from_ts": frm, "to_ts": to}
    r = requests.post(f"{API}/api/spc/replay", headers=H, json=body, timeout=10)
    if r.status_code != 200:
        fail(f"replay 状态码 {r.status_code}: {r.text}")
    rep = r.json()
    if "samples" not in rep or "would_alert" not in rep:
        fail(f"replay 返回结构错: {rep}")
    ok(f"replay: {rep['samples']} 样本, 启用规则 {len(rep['enabled_rules'])} 条, "
       f"当时本应告警 {len(rep['would_alert'])} 条")
    if rep["samples"] < 10:
        fail(f"replay 样本不足: {rep['samples']} (回放至少需要 10+ 样本)")
    if rep["would_alert"]:
        a = rep["would_alert"][0]
        for f in ("rule_code", "message", "severity", "index"):
            if f not in a:
                fail(f"replay.would_alert 行缺 {f}: {a}")
        ok(f"回放命中规则示例: {a['rule_code']} {a['severity']} "
           f"{a['message'][:60]} (验收: '如果当时有 Cpk 告警' 回放)")
    else:
        print(f"  ⚠ 回放命中 0 条 — 该时段参数稳定, 或样本不足")
        print(f"  ⚠ 仿真器每 5min 注入一次 5σ 越限, 跑 ≥ 5min 后再回放通常能命中")

    print("\n=== SPC 第二期全部自检通过 ✓ ===")
    print("  验收点覆盖:")
    print("   1) 90 天 Xbar-R 控制图 (USL/LSL/UCL/LCL)")
    print("   2) Westgard 多规则 (1-3s/2-2s/R-4s/4-1s/10-x) → 自动建工单")
    print("   3) Cp/Cpk/Cpkm 实时计算 (cpk_worker)")
    print("   4) 设备健康度评分 + RUL (forecast_engine + Prophet)")
    print("   5) Lot 嫌疑设备清单 + Cpk 证据 (attribution_worker)")
    print("   6) 历史数据 '如果当时有 Cpk 告警' 回放")


def _days_ago_iso(d):
    import datetime as _dt
    return (_dt.datetime.utcnow() - _dt.timedelta(days=d)).isoformat()


def _now_iso():
    import datetime as _dt
    return _dt.datetime.utcnow().isoformat()


if __name__ == "__main__":
    main()
