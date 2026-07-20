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

2026-07-20 修复: EAM 状态变更需要端到端可触发
- 修复前 ① equipment 种子无 status 字段, 模拟器也从不发 status 变更事件,
             工程师切了 EAM 状态, CDC 推过来后数据库的 equipment.status
             永远停在 IDLE, "设备状态总览"页永远是 IDLE
- 修复后 ① 种子带 status='IDLE'
          ② 仿真器后台线程周期切随机设备状态 (IDLE<->MAINTENANCE<->RUNNING)
          ③ 提供 POST /equipment/<eam_id>/status 端点供运维工程师手动切状态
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
    # 2026-07-20 修复: 显式状态变更 (运维/auto_flipper 触发) 走 pending_events,
    # /poll 先返回 pending 再返回随机事件, 避免"刚切完状态, ingestor 拉到一堆无关
    # lot_event/random 事件, 状态变更事件被压到队尾, 要等几秒/几十秒才生效"
    "pending_events": [],
}
lock = threading.Lock()
TENANT = "demo"

# 设备状态枚举, 与 CDC ingestor 兜底 'IDLE' 一致
EQPT_STATUSES = ("IDLE", "RUNNING", "MAINTENANCE", "DOWN")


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
            {"eam_id": f"EAM-SC-{i:02d}", "name": f"Scanner-{i}", "model": "KLA-Tencor-29xx", "stage": "SCAN", "status": "IDLE"}
            for i in range(1, 4)
        ] + [
            {"eam_id": f"EAM-ET-{i:02d}", "name": f"Etcher-{i}", "model": "AMAT-Endura", "stage": "ETCH", "status": "IDLE"}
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


def _make_status_event(eq: dict) -> dict:
    return {
        "source": "EAM",
        "op": "u",
        "table": "equipment",
        "ts": now_iso(),
        "after": {"tenant_code": TENANT, **eq},
    }


def switch_eqpt_status(eam_id: str, new_status: str) -> dict | None:
    """
    运维工程师在 EAM 切状态时调: 更新内存表 + 立即把 EAM 事件压入 pending_events 队首,
    让 CDC ingestor 立刻拉到, 不必等下次 /poll 周期.
    返回改后的 equipment row, 找不到/非法 status 返回 None.
    """
    if new_status not in EQPT_STATUSES:
        return None
    with lock:
        for eq in state["equipment"]:
            if eq["eam_id"] == eam_id:
                eq["status"] = new_status
                state["pending_events"].append(_make_status_event(eq))
                return dict(eq)
    return None


def _auto_flipper():
    """
    后台线程: 每 15s 随机挑一台设备切状态, 让"状态变更"在演示环境里能自然发生.
    不然 EAM 端静默, 工程师在 CDC 端根本看不到问题.
    """
    while True:
        time.sleep(15)
        with lock:
            if not state["equipment"]:
                continue
            eq = random.choice(state["equipment"])
            # 在 4 个状态中选一个 ≠ 当前的
            choices = [s for s in EQPT_STATUSES if s != eq.get("status", "IDLE")]
            new_s = random.choice(choices)
            eq["status"] = new_s
            state["pending_events"].append(_make_status_event(eq))
            log_p(f"[SIM-CDC] auto-flip {eq['eam_id']} -> {new_s}")


class H(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return  # 静默

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        if self.path == "/healthz":
            self.send_response(200); self.end_headers(); self.wfile.write(b"ok"); return
        if self.path == "/poll":
            # 给 CDC ingestor 拉取变更
            # 2026-07-20: 先 drain pending_events (显式状态变更), 再补随机事件
            # 这样运维切完状态后, 下一次 /poll 立刻就能拿到, 不会被随机事件压到队尾
            events = []
            with lock:
                if state["pending_events"]:
                    events.extend(state["pending_events"])
                    state["pending_events"] = []
            for _ in range(random.randint(0, 3)):
                e = emit_change()
                if e:
                    events.append(e)
            body = json.dumps(events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body); return
        if self.path == "/equipment":
            # 给设备状态总览页 / 调试用, 列出当前 EAM 端所有设备及其 status
            with lock:
                rows = [dict(eq) for eq in state["equipment"]]
            body = json.dumps(rows).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body); return
        self.send_response(404); self.end_headers()

    def do_POST(self):
        if self.path == "/seed":
            seed()
            self.send_response(200); self.end_headers(); self.wfile.write(b"seeded"); return
        # POST /equipment/<eam_id>/status  body: {"status": "MAINTENANCE"}
        if self.path.startswith("/equipment/") and self.path.endswith("/status"):
            parts = self.path.split("/")
            # ['', 'equipment', '<eam_id>', 'status']
            if len(parts) != 4:
                self.send_response(400); self.end_headers(); self.wfile.write(b"bad path"); return
            eam_id = parts[2]
            try:
                body = json.loads(self._read_body() or b"{}")
            except Exception:
                self.send_response(400); self.end_headers(); self.wfile.write(b"bad json"); return
            new_status = body.get("status")
            row = switch_eqpt_status(eam_id, new_status)
            if row is None:
                resp = b'{"ok": false, "error": "unknown eam_id or invalid status"}'
                self.send_response(400)
            else:
                resp = json.dumps({"ok": True, "equipment": row}).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers(); self.wfile.write(resp); return
        self.send_response(404); self.end_headers()


if __name__ == "__main__":
    seed()
    port = int(os.getenv("PORT", "8080"))
    # 启动后台状态翻转线程, 演示环境也能自然产生状态变更事件
    t = threading.Thread(target=_auto_flipper, daemon=True)
    t.start()
    log_p(f"[SIM-CDC] listening on 0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
