"""
HSMS 接入服务:
- 监听 TCP (default 7000), 接 HSMS 仿真器
- 解析 SECS-II 报文帧 (length(4) + stream(1) + func(1) + sysbytes(4) + srcid(2) + dstid(2) + payload)
- S14F1 (stream=14, func=1) 负载:
    meta(8+16+2+8=34B): tenant(8) | lot(16) | wafer_no(2) | ts(8)
    + WaferMap.encode()
- 自动建 lot/wafer/wafer_map/defects 入库, 原始 blob 落 MinIO
- 落库后向 recognizer 发信号: 在 defects 表里的行数变化, recognizer 轮询即可
"""
import os
import socket
import struct
import threading
import time
from datetime import datetime
from uuid import UUID

from wafer_common.db import session_scope
from wafer_common.logging import get_logger
from wafer_common.minio_client import ensure_bucket, put_bytes
from wafer_common.wafer_map import WaferMap
from wafer_common.wafer_dedupe import supersede_and_merge
from wafer_common.models import (
    Lot, Wafer, WaferMap as WaferMapRow, Defect, Equipment, Recipe,
)

log = get_logger("ingestor.hsms")

LISTEN_PORT = int(os.getenv("LISTEN_PORT", "7000"))


def _tenant_id_by_code(s, code: str) -> UUID:
    row = s.execute("SELECT id FROM tenants WHERE code=:c", {"c": code}).first()
    if not row:
        raise RuntimeError(f"tenant not found: {code}")
    return row[0]


def _get_or_create_lot(s, tenant_id, lot_no, product="M3_CMOS_28"):
    row = s.execute(
        "SELECT id FROM lots WHERE tenant_id=:t AND lot_no=:n",
        {"t": str(tenant_id), "n": lot_no},
    ).first()
    if row:
        return row[0]
    new_id = s.execute(
        """INSERT INTO lots(tenant_id, lot_no, product, started_at, status)
           VALUES (:t, :n, :p, now(), 'RUNNING') RETURNING id""",
        {"t": str(tenant_id), "n": lot_no, "p": product},
    ).first()[0]
    log.info(f"created lot {lot_no} id={new_id}")
    return new_id


def _get_or_create_wafer(s, tenant_id, lot_id, wafer_no, eqpt_id=None, recipe_id=None):
    row = s.execute(
        "SELECT id FROM wafers WHERE lot_id=:l AND wafer_no=:n",
        {"l": str(lot_id), "n": wafer_no},
    ).first()
    if row:
        return row[0]
    new_id = s.execute(
        """INSERT INTO wafers(tenant_id, lot_id, wafer_no, eqpt_id, recipe_id, scanned_at)
           VALUES (:t, :l, :n, :e, :r, now()) RETURNING id""",
        {"t": str(tenant_id), "l": str(lot_id), "n": wafer_no, "e": eqpt_id, "r": recipe_id},
    ).first()[0]
    log.info(f"created wafer no={wafer_no} id={new_id}")
    return new_id


def _store_map(s, tenant_id, wafer_id, blob: bytes, wm: WaferMap, source: str):
    """
    落 MinIO + 走去重合并:
    - MinIO key 改为 tenant-{tid}/wafer-{wid}/scan-{seq}.wmap 避免多次扫描互相覆盖
    - 调 supersede_and_merge 同一 wafer 多扫描只留一张主图, defects 合并
    """
    # 先占位取一个 scan_seq (用临时 key 写 MinIO, 然后再写库) ——
    # 但 minio_path 已经在 wafer_maps 里, 需先确定 seq. 简化: 用时间戳先写, seq 由
    # 库内 MAX(scan_seq)+1 决定, 再做一次 "重命名" 不现实. 改用 wafer_id 子目录 + 时间戳.
    key = f"tenant-{tenant_id}/wafer-{wafer_id}/{source.lower()}-{int(time.time()*1000)}-{os.getpid()}.wmap"
    put_bytes(key, blob)
    map_id, meta = supersede_and_merge(
        s, wafer_id, blob, wm, key, source,
    )
    log.info(
        f"stored wafer_map id={map_id} scan_seq={meta['scan_seq']} "
        f"defects={len(wm.defects)} merged_added={meta['merged_added']} -> {key}"
    )
    return map_id


def _handle_frame(payload: bytes):
    # 解析 SECS-II 帧
    if len(payload) < 14:
        log.warning("frame too short, skip")
        return
    stream, func, _, _, _sysb, src, dst = struct.unpack(">BBBBIHH", payload[:12])
    body = payload[12:]
    log.info(f"received SECS-II S{stream}F{func} src={src} dst={dst} len={len(body)}")

    if stream == 14 and func == 1:
        # S14F1: meta(34) + WaferMap.encode()
        if len(body) < 34:
            log.warning("S14F1 body too short"); return
        tenant_code = body[:8].rstrip(b"\x00").decode(errors="ignore")
        lot_no = body[8:24].rstrip(b"\x00").decode(errors="ignore")
        wafer_no = struct.unpack(">H", body[24:26])[0]
        # ts = struct.unpack(">Q", body[26:34])[0]
        wm_blob = body[34:]
        try:
            wm = WaferMap.decode(wm_blob)
        except Exception as e:
            log.error(f"WaferMap decode failed: {e}"); return
        with session_scope() as s:
            tenant_id = _tenant_id_by_code(s, tenant_code)
            lot_id = _get_or_create_lot(s, tenant_id, lot_no)
            wafer_id = _get_or_create_wafer(s, tenant_id, lot_id, wafer_no)
            _store_map(s, tenant_id, wafer_id, wm_blob, wm, "HSMS")
    else:
        log.info(f"unhandled S{stream}F{func}, ignore")


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _handle_client(sock, addr):
    log.info(f"client connected: {addr}")
    try:
        while True:
            head = _recv_exact(sock, 4)
            if not head:
                break
            (length,) = struct.unpack(">I", head)
            if length > 16 * 1024 * 1024:
                log.error(f"frame too large: {length}, drop"); break
            body = _recv_exact(sock, length - 4)
            if not body:
                break
            _handle_frame(head + body)
    except Exception as e:
        log.error(f"client error: {e}")
    finally:
        sock.close()
        log.info(f"client closed: {addr}")


def main():
    ensure_bucket()
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", LISTEN_PORT))
    s.listen(8)
    log.info(f"HSMS ingestor listening on :{LISTEN_PORT}")
    while True:
        client, addr = s.accept()
        threading.Thread(target=_handle_client, args=(client, addr), daemon=True).start()


if __name__ == "__main__":
    main()
