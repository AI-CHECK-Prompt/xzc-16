"""
核心接口自检脚本
- 启动后等待 30s 让仿真器 + 接入 + 识别跑一波
- 然后按验收点逐条验证
- 退出码 0 = 全通过
"""
import os
import sys
import time
import requests

API = os.getenv("API_BASE", "http://api:8000")
TENANT = "demo"
H = {"X-Tenant-Id": TENANT}
WAIT_FOR_DATA = int(os.getenv("WAIT_FOR_DATA", "30"))


def step(n, title):
    print(f"\n=== {n}. {title} ===")


def ok(msg):
    print(f"  ✓ {msg}")


def fail(msg):
    print(f"  ✗ {msg}")
    sys.exit(1)


def wait_for_wafer_maps(min_n=2, timeout=60):
    t0 = time.time()
    last = 0
    while time.time() - t0 < timeout:
        try:
            r = requests.get(f"{API}/api/stats", headers=H, timeout=5).json()
            n = r.get("wafer_maps", 0)
            if n != last:
                print(f"  ... wafer_maps={n}, clusters={r.get('clusters')}")
                last = n
            if n >= min_n:
                return n
        except Exception:
            pass
        time.sleep(2)
    return 0


def main():
    print(f"=== 核心接口自检 ===  API={API}  tenant={TENANT}")
    step("0", "健康检查")
    r = requests.get(f"{API}/api/healthz", timeout=5).json()
    assert r.get("ok") is True
    ok(f"healthz ok: {r}")

    step("1", "等仿真器+接入+识别累积 wafer_map")
    n_maps = wait_for_wafer_maps(min_n=2, timeout=WAIT_FOR_DATA + 30)
    if n_maps < 1:
        fail("no wafer_map ingested within timeout")
    ok(f"已累积 {n_maps} 张 wafer_map")

    step("2", "查询 Lot 列表")
    lots = requests.get(f"{API}/api/lots", headers=H, timeout=5).json()
    if not lots:
        fail("no lots")
    ok(f"lots={len(lots)}  first={lots[0]['lot_no']}")
    lot_id = lots[0]["id"]

    step("3", "查询 Lot 下的 Wafers")
    wafers = requests.get(f"{API}/api/lots/{lot_id}/wafers", headers=H, timeout=5).json()
    if not wafers:
        fail("no wafers")
    ok(f"wafers={len(wafers)}  first=#{wafers[0]['wafer_no']}")
    wafer_id = wafers[0]["id"]

    step("4", "渲染彩色像素图")
    r = requests.get(f"{API}/api/wafers/{wafer_id}/map.png", headers=H, timeout=10)
    if r.status_code != 200 or len(r.content) < 100:
        fail(f"map.png status={r.status_code} len={len(r.content)}")
    head = r.content[:8]
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        fail(f"not a valid PNG, head={head!r}")
    ok(f"map.png OK, {len(r.content)} bytes")

    step("5", "聚类结果")
    cls = requests.get(f"{API}/api/wafers/{wafer_id}/clusters", headers=H, timeout=5).json()
    if not cls:
        fail("no clusters")
    patterns = set(c["pattern"] for c in cls)
    ok(f"clusters={len(cls)}  patterns={patterns}")
    if "Ring" not in patterns and "Cluster" not in patterns and len(cls) < 1:
        fail("no meaningful pattern found")

    step("6", "Top-N 相似度")
    matches = requests.get(f"{API}/api/wafers/{wafer_id}/top-matches", headers=H, timeout=5).json()
    if not matches:
        fail("no top matches")
    top = matches[0]
    # 2026-07-20 (多聚类修复后): 每行带 cluster_idx, 校验至少存在
    if "cluster_idx" not in top:
        fail(f"top-match missing cluster_idx (修复前 bug): {top}")
    ok(f"top match: cluster=#{top['cluster_idx']} rank={top['cluster_rank']} "
       f"pattern={top['pattern']} sim={top['similarity']:.3f} label={top['label']}")
    if top["similarity"] <= 0:
        fail("similarity must > 0")
    # 校验: matches 数量 = clusters 数量 * TOP_N(默认 3)
    n_top = len(matches.get("matches", []))
    n_clusters = len(cls)
    if n_top != n_clusters * 3:
        fail(f"top-matches count mismatch: matches={n_top} clusters={n_clusters}*3 (TOP_N)")
    ok(f"top-matches per-cluster 独立: {n_clusters} 聚类 * 3 = {n_top} 行 (无跨聚类合并)")

    step("7", "人工修正回流")
    target = cls[0]
    body = {
        "corrected_pattern": "Ring" if target["pattern"] != "Ring" else "Cluster",
        "corrected_by": "OP0001",
        "note": "selfcheck correction",
    }
    r = requests.post(f"{API}/api/clusters/{target['id']}/correct", headers=H, json=body, timeout=5).json()
    if not r.get("ok"):
        fail(f"correct failed: {r}")
    ok(f"correct ok: {r}")
    # 校验: 再次查 cluster 应显示 corrected=true
    cls2 = requests.get(f"{API}/api/wafers/{wafer_id}/clusters", headers=H, timeout=5).json()
    fixed = next((c for c in cls2 if c["id"] == target["id"]), None)
    if not fixed or not fixed["corrected"]:
        fail("correction not persisted")
    ok("correction persisted & visible in API")

    step("8", "批次全链路追溯")
    trace = requests.get(f"{API}/api/trace/{wafer_id}", headers=H, timeout=10).json()
    if not trace.get("wafer") or not trace.get("lot"):
        fail("trace missing wafer/lot")
    n_events = len(trace.get("events", []))
    n_maps = len(trace.get("wafer_maps", []))
    n_corr = len(trace.get("corrections", []))
    ok(f"trace: wafer=#{trace['wafer']['wafer_no']} lot={trace['lot']['lot_no']} "
       f"events={n_events} maps={n_maps} corrections={n_corr}")
    if n_corr < 1:
        fail("corrections not in trace")

    step("9", "总体统计")
    stats = requests.get(f"{API}/api/stats", headers=H, timeout=5).json()
    ok(f"stats: {stats}")
    if stats["corrections"] < 1:
        fail("stats.corrections not incremented")
    if stats["samples"] < 7:  # 6 seed + at least 1 new from correction
        fail(f"sample count not propagated: {stats['samples']}")

    print("\n=== 全部自检通过 ✓ ===")


if __name__ == "__main__":
    main()
