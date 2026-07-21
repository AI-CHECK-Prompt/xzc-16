"""
Lot 良率事件入库服务 (SPC 第二期)

接收 HTTP POST /ingest 写入 lot_yield_events 表
"""
import os
from fastapi import FastAPI, Header
from pydantic import BaseModel
from sqlalchemy import create_engine, text

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas",
)
engine = create_engine(DATABASE_URL, pool_pre_ping=True, future=True)
app = FastAPI(title="SPC Lot Ingestor", version="1.0")


class LotEv(BaseModel):
    tenant: str
    lot_id: str
    eqpt: str | None = None
    step: str | None = None
    ts: str
    yield_pct: float
    pass_count: int
    fail_count: int


@app.post("/ingest")
def ingest(p: LotEv, x_tenant_id: str | None = Header(default=None)):
    tenant = x_tenant_id or p.tenant
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO lot_yield_events
                  (tenant_id, lot_id, eqpt_id, step, ts, yield_pct, pass_count, fail_count)
                VALUES (:t, :l, :e, :s, :ts, :y, :pc, :fc)
            """),
            {"t": tenant, "l": p.lot_id, "e": p.eqpt, "s": p.step,
             "ts": p.ts, "y": p.yield_pct, "pc": p.pass_count, "fc": p.fail_count},
        )
    return {"ok": True}


@app.get("/healthz")
def healthz():
    return {"ok": True}
