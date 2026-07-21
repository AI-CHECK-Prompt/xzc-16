"""
回归用例: 同 wafer 多次扫描的像素级邻域去重 (2026-07-21 修复)
- 同一物理缺陷在两次扫描中像素坐标偏差 ±1~2 pixel (不同光源/焦距/次扫描)
- 旧实现: 严格 (x, y, class_code) 等值, 把 (100, 200) 与 (101, 201) 视为两个
  不同缺陷, 导致 merged_defect_count 偏多 10%~20%
- 新实现: Chebyshev 距离 <= 1 (即 max(|dx|, |dy|) <= 1) 且 class_code 相同,
  视为同物理缺陷, 旧点被丢弃 (保留新点)
- 验证:
  1) 同一缺陷 ±1 pixel: 旧点被丢弃, 不进 merged_added
  2) 同一缺陷 ±2 pixel: 旧点保留 (避免误吞独立缺陷)
  3) 不同 class_code 邻域: 旧点保留
  4) dedupe_note 字段写入了 "pixel_tolerance=1:chebyshev"
- 退出码 0 = 全部通过
"""
import os
import random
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

EXPECTED_STRATEGY = "pixel_tolerance=1:chebyshev"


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
        defects = []
    n = len(defects)
    blob = struct.pack(">4sHIII14s", b"WMAP", 1, width, height, n, b"\x00" * 14)
    for (x, y, c, s) in defects:
        blob += struct.pack(">HHBf", x, y, c, s)
    return blob


def send_s14f1(lot_no, wafer_no, defects):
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
        return None, None
    for l in lots:
        wafers = requests.get(f"{API}/api/lots/{l['id']}/wafers", headers=H, timeout=5).json()
        for w in wafers:
            wm = requests.get(f"{API}/api/wafers/{w['id']}/wafer-maps", headers=H, timeout=5).json()
            if wm and len(wm) >= 1:
                return l, w
    return None, None


def wait_for_total_maps(wafer_id, expected, timeout=20):
    t0 = time.time()
    last = []
    while time.time() - t0 < timeout:
        r = requests.get(f"{API}/api/wafers/{wafer_id}/wafer-maps", headers=H, timeout=5).json()
        last = r
        if len(r) >= expected:
            return r
        time.sleep(0.5)
    return last


def find_wafer_with_specific_defects(wafer_id, lot_no, wafer_no, x, y, class_code):
    """
    通过 HSMS 投递一片 wafer, defect 落在指定位置.
    返回 (wafer_id, lot_no, wafer_no). 第一次投递时 wafer 会被创建, 后续投递
    会在同一 wafer 上叠加 (同 lot_no/wafer_no).
    """
    send_s14f1(lot_no, wafer_no, [(x, y, class_code, 1.5)])
    return wafer_id, lot_no, wafer_no


def main():
    print(f"=== 同 wafer 多扫描像素级邻域去重回归 ===  API={API}  HSMS={HSMS_HOST}:{HSMS_PORT}")

    step(0, "健康检查")
    r = requests.get(f"{API}/api/healthz", timeout=5).json()
    assert r.get("ok") is True
    ok("healthz ok")

    # 选一片已有 wafer 作为靶点; 若没有则跳过 (E2E 需要自检后的环境)
    step(1, "选一片已有 wafer")
    lot, wafer = find_target_wafer()
    if not wafer:
        fail("no wafer with wafer_maps for regression; run selfcheck first")
    wafer_id = wafer["id"]
    lot_no = lot["lot_no"]
    wafer_no = wafer["wafer_no"]
    ok(f"target wafer id={wafer_id[:8]}... lot={lot_no} wafer_no={wafer_no}")

    step(2, "记录当前 wafer_map 数 + 旧主图合并状态")
    before = requests.get(f"{API}/api/wafers/{wafer_id}/wafer-maps", headers=H, timeout=5).json()
    n_before = len(before)
    before_primary = next((m for m in before if m["is_primary"]), None)
    if not before_primary:
        fail("expected an existing primary wafer_map")
    ok(f"before: {n_before} maps, primary scan_seq={before_primary['scan_seq']} "
       f"merged_defect_count={before_primary['merged_defect_count']}")

    # === 场景 A: 同一物理缺陷 ±1 pixel -> 旧点被丢弃 ===
    step(3, "场景 A: 同一缺陷 (200, 150) class=7; 旧点 (200, 150), 新点 (201, 150) [dx=1]")
    # 这里"旧点"指上一次扫描的 primary 之前的内容; 我们的策略是:
    # 第一次投递: (200, 150, 7)  -> 创建 wafer_map #1
    # 第二次投递: (201, 150, 7)  -> 创建 wafer_map #2 (primary), 合并 #1
    # 期望: #2 仍然只有 1 个 defect (200, 150) 被丢弃)
    find_wafer_with_specific_defects(wafer_id, lot_no, wafer_no, 200, 150, 7)
    after_first = wait_for_total_maps(wafer_id, n_before + 1, timeout=20)
    if len(after_first) != n_before + 1:
        fail(f"first send: expected {n_before + 1} maps, got {len(after_first)}")
    new_primary_after_first = next((m for m in after_first if m["is_primary"]), None)
    if new_primary_after_first["merged_defect_count"] != 1:
        fail(f"first scan: merged_defect_count should be 1 (only (201,150,7)), "
             f"got {new_primary_after_first['merged_defect_count']}")
    ok(f"first scan: merged_defect_count=1, dedupe_note={new_primary_after_first['dedupe_note']!r}")

    # 第二次投递: (201, 150, 7) — 旧点 (200, 150) 应在 (201, 150) 的 1-pixel 邻域内
    n_after_first = len(after_first)
    send_s14f1(lot_no, wafer_no, [(201, 150, 7, 1.5)])
    after_second = wait_for_total_maps(wafer_id, n_after_first + 1, timeout=20)
    if len(after_second) != n_after_first + 1:
        fail(f"second send: expected {n_after_first + 1} maps, got {len(after_second)}")
    new_primary = next((m for m in after_second if m["is_primary"]), None)
    # 期望: 旧点 (200, 150) 与新点 (201, 150) Chebyshev 距离 = 1, 同 class=7, 视为同物理缺陷
    #       旧点被丢弃, merged_added=0
    #       merged_defect_count = 1 (新点)
    expected_merged = 1
    if new_primary["merged_defect_count"] != expected_merged:
        fail(f"±1 pixel 像素级去重: merged_defect_count should be {expected_merged}, "
             f"got {new_primary['merged_defect_count']}")
    if new_primary.get("dedupe_note") != EXPECTED_STRATEGY:
        fail(f"dedupe_note should be {EXPECTED_STRATEGY!r}, got {new_primary.get('dedupe_note')!r}")
    ok(f"±1 pixel 像素级去重: merged_defect_count={new_primary['merged_defect_count']} ✓")

    # === 场景 B: 同一物理缺陷 ±2 pixel -> 旧点保留 (避免误吞独立缺陷) ===
    step(4, "场景 B: 旧点 (100, 100) class=9, 新点 (102, 100) [dx=2] -> 旧点保留")
    n_before_b = len(after_second)
    send_s14f1(lot_no, wafer_no, [(100, 100, 9, 1.5)])
    after_b1 = wait_for_total_maps(wafer_id, n_before_b + 1, timeout=20)
    if len(after_b1) != n_before_b + 1:
        fail(f"scenario B first send: expected {n_before_b + 1} maps, got {len(after_b1)}")
    n_after_b1 = len(after_b1)
    send_s14f1(lot_no, wafer_no, [(102, 100, 9, 1.5)])
    after_b2 = wait_for_total_maps(wafer_id, n_after_b1 + 1, timeout=20)
    new_primary_b = next((m for m in after_b2 if m["is_primary"]), None)
    # 期望: 旧点 (100, 100) 与新点 (102, 100) Chebyshev 距离 = 2, 超出 tolerance, 视为独立缺陷
    #       旧点保留, merged_added=1
    #       merged_defect_count = 1 (新点) + 1 (旧点) = 2
    if new_primary_b["merged_defect_count"] != 2:
        fail(f"±2 pixel: 旧点应保留, merged_defect_count should be 2, "
             f"got {new_primary_b['merged_defect_count']}")
    ok(f"±2 pixel 旧点保留: merged_defect_count={new_primary_b['merged_defect_count']} ✓")

    # === 场景 C: 邻域但 class_code 不同 -> 旧点保留 ===
    step(5, "场景 C: 旧点 (50, 50) class=1, 新点 (50, 50) class=2 -> 旧点保留")
    n_before_c = len(after_b2)
    send_s14f1(lot_no, wafer_no, [(50, 50, 1, 1.5)])
    after_c1 = wait_for_total_maps(wafer_id, n_before_c + 1, timeout=20)
    n_after_c1 = len(after_c1)
    send_s14f1(lot_no, wafer_no, [(50, 50, 2, 1.5)])
    after_c2 = wait_for_total_maps(wafer_id, n_after_c1 + 1, timeout=20)
    new_primary_c = next((m for m in after_c2 if m["is_primary"]), None)
    # 期望: 坐标完全相同但 class_code 不同, 视为不同缺陷, 旧点保留
    #       merged_defect_count = 1 (新点) + 1 (旧点) = 2
    if new_primary_c["merged_defect_count"] != 2:
        fail(f"不同 class_code: 旧点应保留, merged_defect_count should be 2, "
             f"got {new_primary_c['merged_defect_count']}")
    ok(f"不同 class_code 旧点保留: merged_defect_count={new_primary_c['merged_defect_count']} ✓")

    # === 场景 D: 高频 wafer 大量 ±1 pixel 偏移, 验证偏差量收敛 ===
    step(6, "场景 D: 高频 wafer, 旧 50 个点全部 +1 pixel 偏移 -> 全部视为同物理缺陷")
    n_before_d = len(after_c2)
    # 旧: 50 个点
    old_pts = [(x, x, 4, 1.0) for x in range(50, 100)]
    send_s14f1(lot_no, wafer_no, old_pts)
    after_d1 = wait_for_total_maps(wafer_id, n_before_d + 1, timeout=20)
    n_after_d1 = len(after_d1)
    new_primary_d1 = next((m for m in after_d1 if m["is_primary"]), None)
    if new_primary_d1["merged_defect_count"] != 50:
        fail(f"D1: 新主图应有 50 个 defect, got {new_primary_d1['merged_defect_count']}")
    # 新: 50 个点, 每个 +1 pixel 偏移
    new_pts = [(x + 1, x + 1, 4, 1.0) for (x, _x, _c, _s) in old_pts]
    send_s14f1(lot_no, wafer_no, new_pts)
    after_d2 = wait_for_total_maps(wafer_id, n_after_d1 + 1, timeout=20)
    new_primary_d2 = next((m for m in after_d2 if m["is_primary"]), None)
    # 期望: 旧 50 个全部被 ±1 pixel 邻域吸收, merged_added=0
    #       merged_defect_count = 50 (新点, 旧点被丢弃)
    if new_primary_d2["merged_defect_count"] != 50:
        fail(f"D2: 50 个 ±1 pixel 偏移应被全部吸收, merged_defect_count should be 50, "
             f"got {new_primary_d2['merged_defect_count']}")
    ok(f"50 个 ±1 pixel 全部吸收: merged_defect_count={new_primary_d2['merged_defect_count']} ✓")

    print("\n=== 像素级邻域去重回归通过 ✓ ===")


if __name__ == "__main__":
    main()
