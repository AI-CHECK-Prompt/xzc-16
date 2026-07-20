"""
回归用例: 同 wafer 多次扫描去重 (2026-07-20 修复)
- 拿一片已存在 wafer, 通过 HSMS 协议再投递一次 S14F1 (同 tenant/lot/wafer_no)
- 验证:
  1) wafer_maps 新增 1 张 (total=2), 旧图 is_primary=FALSE + superseded_by 指向新图
  2) 新图 is_primary=TRUE + merged_from_count=1
  3) defects 去重合并: 新图缺陷数 = 本次 defect + 旧图去重后新增
  4) /api/wafers/{id}/clusters 透出多图元数据, 走主图
  5) /api/wafers/{id}/top-matches 同上
  6) /api/wafers/{id}/wafer-maps 列出 2 张 (主图 + 已替代)
  7) /api/trace/{id} 透出 primary_wafer_map_id + total_wafer_maps + is_superseded_aggregate
  8) /api/wafers/{id}/map.png 响应头 X-Wafer-Map-Aggregate=true, X-Wafer-Map-Merged-From=1
- 退出码 0 = 全部通过
"""
import os
import socket
import struct
import sys
import time
import requests

API = os.getenv("API_BASE", "http://api:8000")
HSMS_HOST = os.getenv("HSMS_HOST", "hsms-ingestor")
HSMS_PORT = int(os.getenv("HSMS_PORT", "7000"))
TENANT = "demo"
H = {"X-Tenant-Id": TENANT}


def step(n, title):
    print(f"\n=== {n}. {title} ===")


def ok(msg):
    print(f"  ✓ {msg}")


def fail(msg):
    print(f"  ✗ {msg}")
    sys.exit(1)


def secs_frame(stream, func, payload, sys_bytes=0):
    header = struct.pack(">BBBBIHH", stream, func, 0, 0, sys_bytes, 1, 2)
    body = header + payload
    return struct.pack(">I", len(body)) + body


def make_wafer_blob(width=300, height=300, defects=None):
    """构造 WaferMap.encode() 字节流"""
    if defects is None:
        # 默认: 20 个随机点 + 一个 ring (8个等距点, 半径 100)
        import random
        defects = []
        for _ in range(20):
            defects.append((
                random.randint(0, width), random.randint(0, height),
                random.randint(0, 9), 1.0,
            ))
        import math
        for ang in range(0, 360, 45):
            r = 100
            rad = math.radians(ang)
            x = int(width / 2 + r * math.cos(rad))
            y = int(height / 2 + r * math.sin(rad))
            defects.append((x, y, 1, 2.0))
    # 32 字节 header + 每个 9 字节 (HHB f)
    n = len(defects)
    blob = struct.pack(">4sHIII14s", b"WMAP", 1, width, height, n, b"\x00" * 14)
    for (x, y, c, s) in defects:
        blob += struct.pack(">HHBf", x, y, c, s)
    return blob


def send_s14f1(lot_no, wafer_no, defects=None):
    """通过 HSMS 协议投递一片 wafer"""
    wm_blob = make_wafer_blob(defects=defects)
    meta = b"demo\x00\x00\x00\x00"
    meta += lot_no.encode().ljust(16, b"\x00")[:16]
    meta += struct.pack(">H", wafer_no)
    meta += struct.pack(">Q", int(time.time()))
    frame = secs_frame(14, 1, meta + wm_blob)
    s = socket.create_connection((HSMS_HOST, HSMS_PORT), timeout=10)
    try:
        s.sendall(frame)
    finally:
        s.close()


def find_target_wafer():
    """从最近 lot 找一片已有 wafer"""
    lots = requests.get(f"{API}/api/lots", headers=H, timeout=5).json()
    if not lots:
        fail("no lots for regression")
    for l in lots:
        wafers = requests.get(f"{API}/api/lots/{l['id']}/wafers", headers=H, timeout=5).json()
        for w in wafers:
            wm = requests.get(f"{API}/api/wafers/{w['id']}/wafer-maps", headers=H, timeout=5).json()
            # 找一片已有至少 1 张 wafer_map 且还有空间再次扫描的
            if wm and len(wm) >= 1:
                return l, w
    return None, None


def wait_for_total_maps(wafer_id, expected, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = requests.get(f"{API}/api/wafers/{wafer_id}/wafer-maps", headers=H, timeout=5).json()
        if len(r) >= expected:
            return r
        time.sleep(0.5)
    return r


def wait_for_clusters(wafer_id, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = requests.get(f"{API}/api/wafers/{wafer_id}/clusters", headers=H, timeout=5).json()
        if r.get("wafer_map_id") and r.get("clusters"):
            return r
        time.sleep(0.5)
    return r


def main():
    print(f"=== 同 wafer 多扫描去重回归 ===  API={API}  HSMS={HSMS_HOST}:{HSMS_PORT}")

    step(0, "健康检查")
    r = requests.get(f"{API}/api/healthz", timeout=5).json()
    assert r.get("ok") is True
    ok(f"healthz ok")

    step(1, "选一片已有 wafer (从最近 lot)")
    lot, wafer = find_target_wafer()
    if not wafer:
        fail("no wafer with wafer_maps for regression; run selfcheck first")
    wafer_id = wafer["id"]
    lot_no = lot["lot_no"]
    wafer_no = wafer["wafer_no"]
    ok(f"target wafer id={wafer_id[:8]}... lot={lot_no} wafer_no={wafer_no}")

    step(2, "记录当前 wafer_map 数量")
    before = requests.get(f"{API}/api/wafers/{wafer_id}/wafer-maps", headers=H, timeout=5).json()
    n_before = len(before)
    before_primary = next((m for m in before if m["is_primary"]), None)
    ok(f"before: {n_before} maps, primary scan_seq={before_primary['scan_seq'] if before_primary else None}")

    step(3, "通过 HSMS 协议再次扫描同一片 wafer (同 lot_no/wafer_no)")
    # 故意带一些与旧图不同位置的新 defect, 验证合并
    import random
    random.seed(int(time.time()))
    new_defects = []
    for _ in range(15):
        new_defects.append((
            random.randint(50, 250), random.randint(50, 250),
            random.randint(0, 9), 0.8,
        ))
    # 加一个明显的 cluster (与旧图错开位置, 验证合并)
    cx, cy = 100, 100
    for _ in range(8):
        new_defects.append((
            int(cx + random.gauss(0, 5)),
            int(cy + random.gauss(0, 5)),
            3, 1.5,
        ))
    send_s14f1(lot_no, wafer_no, defects=new_defects)
    ok(f"sent S14F1 rescan, {len(new_defects)} new defects")

    step(4, "等 wafer_map 数 +1 且有聚类")
    after = wait_for_total_maps(wafer_id, n_before + 1, timeout=20)
    n_after = len(after)
    if n_after != n_before + 1:
        fail(f"expected {n_before + 1} maps, got {n_after}")
    ok(f"after: {n_after} maps (新增 1 张)")

    new_primary = next((m for m in after if m["is_primary"]), None)
    if not new_primary:
        fail("no primary map after rescan")
    if new_primary["scan_seq"] != (before_primary["scan_seq"] if before_primary else 0) + 1:
        fail(f"primary scan_seq should increment; got {new_primary['scan_seq']}")
    if new_primary["merged_from_count"] < 1:
        fail(f"merged_from_count should be >= 1; got {new_primary['merged_from_count']}")
    if new_primary["merged_defect_count"] < len(new_defects):
        fail(f"merged_defect_count < 本次新增; got {new_primary['merged_defect_count']}")
    ok(f"new primary: scan_seq={new_primary['scan_seq']} merged_from={new_primary['merged_from_count']} merged_defect={new_primary['merged_defect_count']}")

    step(5, "旧图被 superseded, superseded_by 指向新图")
    old_superseded = [m for m in after if not m["is_primary"]]
    if not old_superseded:
        fail("expected superseded maps")
    for m in old_superseded:
        if m["superseded_by"] != new_primary["id"]:
            fail(f"old map {m['id'][:8]} superseded_by should be {new_primary['id'][:8]}, got {m['superseded_by']}")
    ok(f"{len(old_superseded)} 张旧图全部 superseded, superseded_by 正确指向新主图")

    step(6, "/api/wafers/{id}/clusters 透出多图元数据并走主图")
    cl = wait_for_clusters(wafer_id, timeout=20)
    if cl.get("wafer_map_id") != new_primary["id"]:
        fail(f"clusters wafer_map_id should be {new_primary['id'][:8]}, got {cl.get('wafer_map_id')}")
    if not cl.get("is_superseded_aggregate"):
        fail("is_superseded_aggregate should be true after rescan")
    if cl.get("total_wafer_maps") != n_after:
        fail(f"total_wafer_maps mismatch: {cl.get('total_wafer_maps')} vs {n_after}")
    if not cl.get("clusters"):
        fail("no clusters returned")
    ok(f"clusters: wafer_map_id={cl['wafer_map_id'][:8]}... total={cl['total_wafer_maps']} merged_from={cl['merged_from_count']} clusters={len(cl['clusters'])}")

    step(7, "/api/wafers/{id}/top-matches 同样走主图")
    tm = requests.get(f"{API}/api/wafers/{wafer_id}/top-matches", headers=H, timeout=5).json()
    if tm.get("wafer_map_id") != new_primary["id"]:
        fail(f"top-matches wafer_map_id should be primary")
    if not tm.get("is_superseded_aggregate"):
        fail("top-matches is_superseded_aggregate should be true")
    ok(f"top-matches: wafer_map_id={tm['wafer_map_id'][:8]}... matches={len(tm['matches'])}")

    step(8, "/api/wafers/{id}/wafer-maps 列出所有图 (主 + 替代)")
    wm = requests.get(f"{API}/api/wafers/{wafer_id}/wafer-maps", headers=H, timeout=5).json()
    n_primary = sum(1 for m in wm if m["is_primary"])
    n_superseded = sum(1 for m in wm if not m["is_primary"])
    if n_primary != 1:
        fail(f"expected 1 primary, got {n_primary}")
    if n_superseded < 1:
        fail(f"expected at least 1 superseded, got {n_superseded}")
    ok(f"wafer-maps: total={len(wm)} primary=1 superseded={n_superseded}")

    step(9, "/api/trace/{id} 透出 primary_wafer_map_id + total_wafer_maps + is_superseded_aggregate")
    tr = requests.get(f"{API}/api/trace/{wafer_id}", headers=H, timeout=10).json()
    if tr.get("primary_wafer_map_id") != new_primary["id"]:
        fail(f"trace primary_wafer_map_id mismatch")
    if tr.get("total_wafer_maps") != n_after:
        fail(f"trace total_wafer_maps mismatch: {tr.get('total_wafer_maps')} vs {n_after}")
    if not tr.get("is_superseded_aggregate"):
        fail("trace is_superseded_aggregate should be true")
    # 检查 wafer_maps 列表里 is_primary 字段分布
    pri_count = sum(1 for m in tr["wafer_maps"] if m.get("is_primary"))
    if pri_count != 1:
        fail(f"trace wafer_maps should have 1 primary, got {pri_count}")
    ok(f"trace: primary={tr['primary_wafer_map_id'][:8]}... total={tr['total_wafer_maps']} is_superseded_aggregate={tr['is_superseded_aggregate']}")

    step(10, "/api/wafers/{id}/map.png 响应头 X-Wafer-Map-Aggregate=true")
    r = requests.get(f"{API}/api/wafers/{wafer_id}/map.png", headers=H, timeout=10)
    if r.status_code != 200:
        fail(f"map.png status={r.status_code}")
    agg = r.headers.get("X-Wafer-Map-Aggregate", "")
    if agg.lower() != "true":
        fail(f"X-Wafer-Map-Aggregate should be 'true', got {agg!r}")
    mfc = r.headers.get("X-Wafer-Map-Merged-From", "")
    if mfc != "1":
        fail(f"X-Wafer-Map-Merged-From should be 1, got {mfc!r}")
    total_h = r.headers.get("X-Wafer-Map-Total", "")
    if total_h != str(n_after):
        fail(f"X-Wafer-Map-Total should be {n_after}, got {total_h!r}")
    ok(f"map.png headers: Aggregate={agg} Merged-From={mfc} Total={total_h} id={r.headers.get('X-Wafer-Map-Id','')[:8]}...")

    print("\n=== 多扫描去重回归通过 ✓ ===")


if __name__ == "__main__":
    main()
