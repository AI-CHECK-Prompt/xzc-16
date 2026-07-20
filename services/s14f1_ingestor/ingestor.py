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
        # 落 MinIO 用独立 key (含时间戳) ——
        key = f"tenant-{tenant_id}/wafer-{wafer_id}/s14f1-{int(time.time()*1000)}-{os.getpid()}.wmap"
        put_bytes(key, wm_blob)
        map_id, meta = supersede_and_merge(
            s, wafer_id, wm_blob, wm, key, "S14F1",
        )
        log.info(
            f"S14F1 ingested {os.path.basename(path)} -> wafer_map={map_id} "
            f"scan_seq={meta['scan_seq']} defects={len(wm.defects)} "
            f"merged_added={meta['merged_added']} total_maps={meta['total_wafer_maps']}"
        )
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
