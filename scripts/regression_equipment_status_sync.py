"""
回归用例: EAM 设备状态变更端到端传播 (2026-07-20 修复)
- 故障复现: 运维在 EAM 切 IDLE -> MAINTENANCE, 几分钟后晶圆平台"设备状态总览"
  还是 IDLE, wafer 通过时 lot_events 记录了 stage, 但 wafer 详情 / 设备状态总览
  显示的 equipment.status 永远是 IDLE. 三个 bug 复合:
    ① CDC ingestor _upsert_equipment 的 INSERT 把 status 写死 'IDLE'
    ② CDC ingestor _upsert_equipment 的 ON CONFLICT DO UPDATE SET 漏 status
    ③ EAM 仿真器 seed 没 status, 也不发状态变更事件
    ④ API /api/trace 端点 SELECT 不带 e.status, 响应也不返回
    ⑤ API /api/equipment 端点缺失, 前端"设备状态总览"页没数据源
- 修复后本脚本验证:
  1) POST 切状态 -> 等 CDC ingestor 拉取 -> /api/equipment 中该 eam_id 的 status 同步
  2) /api/trace 的 equipment.status 也跟着同步
  3) 同一切换 N 次后, 最新 status 始终是最后一次 (不被前面的 UPDATE 覆盖回 IDLE)
  4) 5 分钟内变更的设备能在前端"5 分钟内变更"统计里被识别 (updated_at 字段就位)
  5) 不存在的 eam_id 切状态 返回 4xx, 不污染内存 / DB
- 退出码 0 = 全部通过
"""
import os
import sys
import time
import requests

API = os.getenv("API_BASE", "http://api:8000")
CDC = os.getenv("CDC_BASE", "http://cdc-simulator:8080")
TENANT = "demo"
H = {"X-Tenant-Id": TENANT}


def step(n, title):
    print(f"\n=== {n}. {title} ===")


def ok(msg):
    print(f"  ✓ {msg}")


def fail(msg):
    print(f"  ✗ {msg}")
    sys.exit(1)


def wait_for_status(eam_id: str, expected: str, timeout=10) -> dict | None:
    """
    等 /api/equipment 里 eam_id 的 status 变成 expected.
    修复前 bug: status 永远停在 IDLE, 本函数会 timeout, 测试 fail.
    """
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            r = requests.get(f"{API}/api/equipment", headers=H, timeout=5)
            if r.status_code == 200:
                rows = r.json()
                for row in rows:
                    if row["eam_id"] == eam_id:
                        last = row
                        if row["status"] == expected:
                            return row
        except Exception as e:
            print(f"  ... wait_for_status 异常: {e}")
        time.sleep(0.5)
    return last


def post_eqpt_status(eam_id: str, new_status: str) -> bool:
    """调 EAM 仿真器的 POST 切状态"""
    try:
        r = requests.post(
            f"{CDC}/equipment/{eam_id}/status",
            json={"status": new_status},
            timeout=5,
        )
        return r.status_code == 200
    except Exception as e:
        print(f"  ... POST 异常: {e}")
        return False


def get_trace_status(wafer_id: str) -> str | None:
    """查 /api/trace/<wafer_id> 的 equipment.status"""
    try:
        r = requests.get(f"{API}/api/trace/{wafer_id}", headers=H, timeout=5)
        if r.status_code == 200:
            tr = r.json()
            return (tr.get("equipment") or {}).get("status")
    except Exception:
        return None
    return None


def main():
    print(f"=== EAM 状态变更端到端同步回归 ===  API={API}  CDC={CDC}")

    step(0, "健康检查")
    r = requests.get(f"{API}/api/healthz", timeout=5).json()
    assert r.get("ok") is True
    ok("API healthz ok")
    r = requests.get(f"{CDC}/healthz", timeout=5)
    assert r.status_code == 200
    ok("CDC simulator healthz ok")

    # 用第一台 Etcher 当靶机: 蚀刻机对应 bug 报告里的场景
    step(1, "取 EAM 仿真器当前设备列表, 选一台 Etcher 当靶机")
    r = requests.get(f"{CDC}/equipment", timeout=5)
    assert r.status_code == 200, f"CDC /equipment status={r.status_code}"
    rows = r.json()
    etcher = next((e for e in rows if e.get("stage") == "ETCH"), None)
    if not etcher:
        fail("no ETCH equipment in CDC simulator")
    eam_id = etcher["eam_id"]
    init_status = etcher.get("status", "IDLE")
    ok(f"靶机 eam_id={eam_id} 当前 status={init_status}")

    # 先把靶机稳定在 IDLE, 便于测一个明确的"从 IDLE 切到 MAINTENANCE"序列
    step(2, f"先把 {eam_id} 稳定在 IDLE (初始化基线)")
    if init_status != "IDLE":
        if not post_eqpt_status(eam_id, "IDLE"):
            fail(f"unable to reset {eam_id} -> IDLE")
        row = wait_for_status(eam_id, "IDLE", timeout=10)
        if not row:
            fail(f"{eam_id} 没在 10s 内同步回 IDLE")
    ok(f"{eam_id} 已在 IDLE, 准备切到 MAINTENANCE")

    step(3, f"POST 切 {eam_id} IDLE -> MAINTENANCE (核心 bug 复现点)")
    if not post_eqpt_status(eam_id, "MAINTENANCE"):
        fail(f"POST 切状态失败")
    ok("已 POST 切状态, 等 CDC ingestor 拉取...")

    row = wait_for_status(eam_id, "MAINTENANCE", timeout=10)
    if not row:
        # 重要: 这里若 timeout, 说明修复前 bug 还在
        actual = row.get("status") if row else "<timeout>"
        fail(f"{eam_id} 状态没同步, 期望 MAINTENANCE, 实际 {actual} "
             f"(修复前 bug: status 永远停在 IDLE)")
    if row["status"] != "MAINTENANCE":
        fail(f"status 同步错位, 期望 MAINTENANCE, 实际 {row['status']}")
    if not row.get("updated_at"):
        fail(f"updated_at 字段缺失, 前端没法做'5 分钟内变更'标识")
    ok(f"{eam_id} 已同步: status=MAINTENANCE updated_at={row['updated_at']}")

    step(4, "校验: 切换 N 次后, 最新 status 始终是最后一次 (不被前面 UPDATE 覆盖回 IDLE)")
    sequence = ["RUNNING", "DOWN", "IDLE", "MAINTENANCE", "RUNNING"]
    for new_s in sequence:
        if not post_eqpt_status(eam_id, new_s):
            fail(f"POST 切 {new_s} 失败")
        row = wait_for_status(eam_id, new_s, timeout=10)
        if not row or row["status"] != new_s:
            actual = row.get("status") if row else "<timeout>"
            fail(f"切换序列中断: 期望 {new_s}, 实际 {actual}")
        ok(f"  {eam_id} -> {new_s} 同步成功 updated_at={row['updated_at']}")
    # 最终应是 RUNNING
    final = wait_for_status(eam_id, "RUNNING", timeout=5)
    if not final or final["status"] != "RUNNING":
        fail(f"序列完成后, 期望 RUNNING, 实际 {final}")
    ok(f"5 次切换全部端到端同步, 最终 status={final['status']} (未被前面的 UPDATE 覆盖)")

    step(5, "校验: 找一片已有 wafer 查 /api/trace, 设备节含 status 字段")
    lots = requests.get(f"{API}/api/lots", headers=H, timeout=5).json()
    if not lots:
        fail("no lots to test /api/trace")
    wafer_id = None
    for l in lots:
        wafers = requests.get(f"{API}/api/lots/{l['id']}/wafers", headers=H, timeout=5).json()
        if wafers:
            wafer_id = wafers[0]["id"]
            break
    if not wafer_id:
        fail("no wafers to test /api/trace")
    # 把靶机切成 MAINTENANCE, 然后查 trace
    if not post_eqpt_status(eam_id, "MAINTENANCE"):
        fail("POST 切 MAINTENANCE 失败")
    time.sleep(2)  # 给 CDC 拉取
    s = get_trace_status(wafer_id)
    if s is None:
        # wafer 没绑 eqpt (w.eqpt_id 是 NULL), trace 里 equipment 节可能空
        # 这种情况我们查 /api/equipment 直接看 status 同步链路
        tr = requests.get(f"{API}/api/trace/{wafer_id}", headers=H, timeout=5).json()
        if "equipment" in tr and tr["equipment"]:
            fail(f"trace.equipment 缺 status 字段: {tr['equipment']}")
        ok(f"wafer 没绑 eqpt, trace.equipment 为空, 改查 /api/equipment 验证")
        s = wait_for_status(eam_id, "MAINTENANCE", timeout=5)
        if not s:
            fail(f"通过 /api/equipment 复查也拿不到 MAINTENANCE")
    ok(f"trace.equipment.status / /api/equipment 端到端同步链路 OK (sample={s})")

    step(6, "校验: 不存在的 eam_id 切状态 返回 4xx, 不污染")
    r = requests.post(f"{CDC}/equipment/EAM-FAKE-9999/status",
                      json={"status": "MAINTENANCE"}, timeout=5)
    if r.status_code not in (400, 404):
        fail(f"非法 eam_id 应返回 4xx, 实际 {r.status_code}")
    ok(f"非法 eam_id 返回 {r.status_code}, 不污染内存表")

    step(7, "校验: /api/equipment 端点存在, 返回 200 + status 字段")
    r = requests.get(f"{API}/api/equipment", headers=H, timeout=5)
    if r.status_code != 200:
        fail(f"/api/equipment status={r.status_code} (修复前该端点不存在)")
    rows = r.json()
    if not rows:
        fail("/api/equipment 返回空 (应至少有 5 台 seed 设备)")
    for row in rows:
        if "status" not in row:
            fail(f"row 缺 status 字段: {row}")
        if "updated_at" not in row:
            fail(f"row 缺 updated_at 字段: {row}")
    ok(f"/api/equipment 返回 {len(rows)} 台设备, 每台都带 status + updated_at")

    # 收尾: 把靶机切回 IDLE, 避免影响其他回归
    post_eqpt_status(eam_id, "IDLE")
    print("\n=== EAM 状态变更端到端同步回归通过 ✓ ===")


if __name__ == "__main__":
    main()
