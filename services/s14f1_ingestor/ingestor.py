"""
S14F1 文件接入:
- 轮询 /share 目录新文件
- 解析 meta(30) + WaferMap.encode()
- 入库 (同 HSMS)
"""
import os
import time
import struct
import glob
from datetime import datetime

from wafer_common.db import session_scope
from wafer_common.logging import get_logger
from wafer_common.minio_client import ensure_bucket, put_bytes
from wafer_common.wafer_map import WaferMap

log = get_logger("ingestor.s14f1")

WATCH_DIR = os.getenv("S14F1_DIR", "/share")
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "0.5"))


def process_file(path: str):
    with open(path, "rb") as f:
        data = f.read()
    if len(data) < 30 + 32:
        log.warning(f"file too small, skip: {path}"); return
    tenant = data[:8].rstrip(b"\x00").decode(errors="ignore")
    lot_no = data[8:24].rstrip(b"\x00").decode(errors="ignore")
    wafer_no, width, height = struct.unpack(">HII", data[24:34])
    wm_blob = data[34:]
    try:
        wm = WaferMap.decode(wm_blob)
    except Exception as e:
        log.error(f"decode failed {path}: {e}"); return
    with session_scope() as s:
        tid = s.execute("SELECT id FROM tenants WHERE code=:c", {"c": tenant}).first()
        if not tid:
            log.warning(f"unknown tenant {tenant}, skip"); return
        tenant_id = tid[0]
        lid = s.execute(
            "SELECT id FROM lots WHERE tenant_id=:t AND lot_no=:n",
            {"t": str(tenant_id), "n": lot_no},
        ).first()
        if not lid:
            lid = s.execute(
                """INSERT INTO lots(tenant_id, lot_no, product, started_at, status)
                   VALUES (:t, :n, 'M3_CMOS_28', now(), 'RUNNING') RETURNING id""",
                {"t": str(tenant_id), "n": lot_no},
            ).first()[0]
            log.info(f"created lot {lot_no}")
        lot_id = lid[0]
        wid = s.execute(
            "SELECT id FROM wafers WHERE lot_id=:l AND wafer_no=:n",
            {"l": str(lot_id), "n": wafer_no},
        ).first()
        if not wid:
            wid = s.execute(
                """INSERT INTO wafers(tenant_id, lot_id, wafer_no, scanned_at)
                   VALUES (:t, :l, :n, now()) RETURNING id""",
                {"t": str(tenant_id), "l": str(lot_id), "n": wafer_no},
            ).first()[0]
        wafer_id = wid[0]
        key = f"tenant-{tenant_id}/wafer-{wafer_id}.wmap"
        put_bytes(key, wm_blob)
        mid = s.execute(
            """INSERT INTO wafer_maps(wafer_id, source, minio_path, width, height, defect_count)
               VALUES (:w, 'S14F1', :p, :wd, :h, :n) RETURNING id""",
            {"w": str(wafer_id), "p": key, "wd": wm.width, "h": wm.height, "n": len(wm.defects)},
        ).first()[0]
        for d in wm.defects:
            s.execute(
                "INSERT INTO defects(wafer_map_id, x, y, class_code, size_um) VALUES (:m, :x, :y, :c, :s)",
                {"m": str(mid), "x": d.x, "y": d.y, "c": d.class_code, "s": d.size_um},
            )
        log.info(f"S14F1 ingested {os.path.basename(path)} -> wafer_map={mid} defects={len(wm.defects)}")
    os.remove(path)


def main():
    ensure_bucket()
    os.makedirs(WATCH_DIR, exist_ok=True)
    log.info(f"S14F1 ingestor watching {WATCH_DIR}")
    seen = set()
    while True:
        for path in sorted(glob.glob(os.path.join(WATCH_DIR, "*.s14f1"))):
            if path in seen:
                continue
            seen.add(path)
            try:
                process_file(path)
            except Exception as e:
                log.error(f"process {path} failed: {e}")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
