"""
EAM 设备工艺参数入库服务 (SPC 第二期)

接收 HTTP POST /ingest 写入 eqpt_params 表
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
app = FastAPI(title="SPC EAM Ingestor", version="1.0")


class Param(BaseModel):
    tenant: str
    eqpt: str
    param: str
    ts: str
    value: float
    lot_id: str | None = None
    step: str | None = None


@app.post("/ingest")
def ingest(p: Param, x_tenant_id: str | None = Header(default=None)):
    tenant = x_tenant_id or p.tenant
    with engine.begin() as conn:
        conn.execute(
            text("""
                INSERT INTO eqpt_params
                  (tenant_id, eqpt_id, param_name, ts, value, lot_id, step)
                VALUES (:t, :e, :p, :ts, :v, :lot, :step)
            """),
            {"t": tenant, "e": p.eqpt, "p": p.param, "ts": p.ts,
             "v": p.value, "lot": p.lot_id, "step": p.step},
        )
    return {"ok": True}


@app.get("/healthz")
def healthz():
    return {"ok": True}
