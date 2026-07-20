"""
CDC 接入: 拉取 CDC simulator 的变更事件, 写入主库
支持 source=MES/RMS/EAM 三大类, table=lots/recipes/equipment/operators/lot_events
"""
import os
import time
import json
import requests
from datetime import datetime

from wafer_common.db import session_scope
from wafer_common.logging import get_logger

log = get_logger("ingestor.cdc")

CDC_SOURCE = os.getenv("CDC_SOURCE", "http://cdc-simulator:8080")
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "1.0"))


def _tenant(s, code):
    row = s.execute("SELECT id FROM tenants WHERE code=:c", {"c": code}).first()
    if not row:
        raise RuntimeError(f"tenant {code} not found")
    return row[0]


def _upsert_equipment(s, tenant_id, after):
    # 2026-07-20 修复: EAM 状态变更被原样同步
    # 修复前 ① status 字段在 INSERT 时硬编码 'IDLE', 直接吞掉 EAM 推过来的状态
    #          ② ON CONFLICT DO UPDATE 的 SET 子句完全没列 status,
    #             所以 EAM 把 IDLE -> MAINTENANCE 的事件来了, 走的是 UPDATE 分支,
    #             但 status 列根本没被 SET, 数据库里就一直停在 IDLE
    #          结果: 工程师在 EAM 切状态, 几分钟后设备状态总览/全链路追溯里
    #                这台机还显示 IDLE; lot_events 已经记了新事件, 反向追溯直接矛盾.
    # 修复后 status 走 EXCLUDED.status (EAM 给啥就存啥), 缺省回退 'IDLE' 兜底.
    s.execute(
        """INSERT INTO equipment(tenant_id, eam_id, name, model, stage, status, updated_at)
           VALUES (:t, :e, :n, :m, :st, :stt, now())
           ON CONFLICT (tenant_id, eam_id) DO UPDATE
           SET name=EXCLUDED.name, model=EXCLUDED.model, stage=EXCLUDED.stage,
               status=EXCLUDED.status, updated_at=now()""",
        {"t": str(tenant_id), "e": after["eam_id"], "n": after["name"],
         "m": after.get("model"), "st": after.get("stage"),
         "stt": after.get("status", "IDLE")},
    )


def _upsert_recipe(s, tenant_id, after):
    s.execute(
        """INSERT INTO recipes(tenant_id, rms_id, product, version, params)
           VALUES (:t, :r, :p, :v, CAST(:params AS JSONB))
           ON CONFLICT (tenant_id, rms_id, version) DO UPDATE
           SET params=EXCLUDED.params""",
        {"t": str(tenant_id), "r": after["rms_id"], "p": after["product"],
         "v": after["version"], "params": json.dumps(after.get("params", {}))},
    )


def _upsert_operator(s, tenant_id, after):
    s.execute(
        """INSERT INTO operators(tenant_id, badge_no, name, shift)
           VALUES (:t, :b, :n, :s)
           ON CONFLICT (tenant_id, badge_no) DO UPDATE
           SET name=EXCLUDED.name, shift=EXCLUDED.shift""",
        {"t": str(tenant_id), "b": after["badge_no"], "n": after["name"], "s": after.get("shift")},
    )


def _upsert_lot(s, tenant_id, after):
    s.execute(
        """INSERT INTO lots(tenant_id, lot_no, product, started_at, finished_at, yield_pct, status)
           VALUES (:t, :n, :p, :st, :fn, :y, :stt)
           ON CONFLICT (tenant_id, lot_no) DO UPDATE
           SET finished_at=EXCLUDED.finished_at, yield_pct=EXCLUDED.yield_pct, status=EXCLUDED.status""",
        {"t": str(tenant_id), "n": after["lot_no"], "p": after.get("product", "M3_CMOS_28"),
         "st": after.get("started_at"), "fn": after.get("finished_at"),
         "y": after.get("yield_pct"), "stt": after.get("status", "RUNNING")},
    )


def _insert_lot_event(s, tenant_id, after):
    # 解析 lot_no -> lot_id
    lot = s.execute(
        "SELECT id FROM lots WHERE tenant_id=:t AND lot_no=:n",
        {"t": str(tenant_id), "n": after["lot_no"]},
    ).first()
    if not lot:
        return
    lot_id = lot[0]
    eq = s.execute(
        "SELECT id FROM equipment WHERE tenant_id=:t AND eam_id=:e",
        {"t": str(tenant_id), "e": after["eam_id"]},
    ).first()
    eq_id = str(eq[0]) if eq else None
    wafer_no = after.get("wafer_no")
    wid = s.execute(
        "SELECT id FROM wafers WHERE lot_id=:l AND wafer_no=:n",
        {"l": str(lot_id), "n": wafer_no},
    ).first() if wafer_no else None
    wafer_id = str(wid[0]) if wid else None
    s.execute(
        """INSERT INTO lot_events(tenant_id, lot_id, wafer_id, eqpt_id, stage, event_ts)
           VALUES (:t, :l, :w, :e, :st, :ts)""",
        {"t": str(tenant_id), "l": str(lot_id), "w": wafer_id, "e": eq_id,
         "st": after.get("stage", "UNKNOWN"), "ts": after["event_ts"]},
    )


HANDLERS = {
    "equipment": _upsert_equipment,
    "recipes": _upsert_recipe,
    "operators": _upsert_operator,
    "lots": _upsert_lot,
    "lot_events": _insert_lot_event,
}


def poll_once():
    try:
        r = requests.get(f"{CDC_SOURCE}/poll", timeout=5)
        events = r.json()
    except Exception as e:
        log.warning(f"CDC poll failed: {e}")
        return 0
    if not events:
        return 0
    n = 0
    for ev in events:
        after = ev.get("after") or {}
        code = after.get("tenant_code")
        table = ev.get("table")
        if not code or table not in HANDLERS:
            continue
        try:
            with session_scope() as s:
                tid = _tenant(s, code)
                HANDLERS[table](s, tid, after)
            n += 1
        except Exception as e:
            log.error(f"cdc event failed table={table}: {e}")
    if n:
        log.info(f"CDC applied {n} events")
    return n


def main():
    log.info(f"CDC ingestor polling {CDC_SOURCE}")
    while True:
        poll_once()
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
