"""
CDC 仿真器: 模拟 MES / RMS / EAM 三个上游系统通过 HTTP 暴露变更事件
事件格式 (基于 debezium 风格简化):
  {
    "source": "MES" | "RMS" | "EAM",
    "op": "c" | "u" | "d",
    "table": "lots" | "recipes" | "equipment" | "operators" | "lot_events",
    "ts": "2026-07-20T10:00:00Z",
    "after": { ... 业务字段, 必带 tenant_code ... }
  }
CDC ingestor 会按 source 走不同表
"""
import os
import json
import time
import random
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log_p = print  # 简化日志

# 内存表
state = {
    "lots": [],
    "recipes": [],
    "equipment": [],
    "operators": [],
    "lot_events": [],
}
lock = threading.Lock()
TENANT = "demo"


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def seed():
    with lock:
        state["recipes"] = [
            {"rms_id": f"RMS-{i:03d}", "product": "M3_CMOS_28", "version": f"v{random.randint(1, 5)}.{random.randint(0, 9)}",
             "params": {"temp": random.randint(280, 320), "pressure": random.uniform(2.0, 4.0)}}
            for i in range(1, 4)
        ]
        state["equipment"] = [
            {"eam_id": f"EAM-SC-{i:02d}", "name": f"Scanner-{i}", "model": "KLA-Tencor-29xx", "stage": "SCAN"}
            for i in range(1, 4)
        ] + [
            {"eam_id": f"EAM-ET-{i:02d}", "name": f"Etcher-{i}", "model": "AMAT-Endura", "stage": "ETCH"}
            for i in range(1, 3)
        ]
        state["operators"] = [
            {"badge_no": f"OP{i:04d}", "name": f"工程师{i}", "shift": random.choice(["A", "B", "C"])}
            for i in range(1, 4)
        ]
        for lot_idx in range(1, 4):
            lot_no = f"LOT{datetime.now():%Y%m%d}{lot_idx:03d}"
            state["lots"].append({
                "lot_no": lot_no, "product": "M3_CMOS_28",
                "started_at": now_iso(), "finished_at": None,
                "yield_pct": None, "status": "RUNNING",
            })


def emit_change():
    """随机产生一个变更事件"""
    source_table = random.choice(["lots", "recipes", "equipment", "operators", "lot_events"])
    rec = {
        "source": {"lots": "MES", "recipes": "RMS", "equipment": "EAM",
                   "operators": "MES", "lot_events": "MES"}[source_table],
        "op": random.choice(["c", "u"]),
        "table": source_table,
        "ts": now_iso(),
        "after": None,
    }
    with lock:
        if source_table == "lot_events":
            if not state["lots"]:
                return None
            lot = random.choice(state["lots"])
            eq = random.choice(state["equipment"])
            rec["after"] = {
                "tenant_code": TENANT,
                "lot_no": lot["lot_no"],
                "wafer_no": random.randint(1, 25),
                "eam_id": eq["eam_id"],
                "stage": eq["stage"],
                "event_ts": now_iso(),
            }
        elif source_table == "lots":
            lot = random.choice(state["lots"]) if state["lots"] else {
                "lot_no": f"LOT{datetime.now():%Y%m%d%H%M%S}", "product": "M3_CMOS_28",
                "started_at": now_iso(), "finished_at": None, "yield_pct": None, "status": "RUNNING",
            }
            lot["yield_pct"] = random.uniform(85.0, 99.5)
            rec["after"] = {"tenant_code": TENANT, **lot}
        else:
            row = random.choice(state[source_table]) if state[source_table] else None
            if not row:
                return None
            rec["after"] = {"tenant_code": TENANT, **row}
    return rec


class H(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return  # 静默

    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if self.path == "/poll":
            # 给 CDC ingestor 拉取变更
            events = []
            for _ in range(random.randint(0, 3)):
                e = emit_change()
                if e:
                    events.append(e)
            body = json.dumps(events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body); return
        self.send_response(404); self.end_headers()

    def do_POST(self):
        if self.path == "/seed":
            seed()
            self.send_response(200); self.end_headers(); self.wfile.write(b"seeded"); return
        self.send_response(404); self.end_headers()


if __name__ == "__main__":
    seed()
    port = int(os.getenv("PORT", "8080"))
    log_p(f"[SIM-CDC] listening on 0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
