"""
API 服务: FastAPI, 多租户上下文
核心接口:
- GET  /api/tenants
- GET  /api/lots
- GET  /api/wafers
- GET  /api/wafers/{wafer_id}/map.png    渲染彩色像素图
- GET  /api/wafers/{wafer_id}/clusters   聚类结果
- GET  /api/wafers/{wafer_id}/top-matches
- POST /api/clusters/{id}/correct        人工修正回流
- GET  /api/trace/{wafer_id}             全链路追溯
- GET  /api/healthz
- GET  /api/stats
"""
import io
import os
import json
from typing import Optional
from uuid import UUID
from datetime import datetime
from PIL import Image, ImageDraw

from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import text

from wafer_common.db import session_scope
from wafer_common.logging import get_logger
from wafer_common.minio_client import ensure_bucket, get_bytes
from wafer_common.tenant import TenantContext
from wafer_common.wafer_map import WaferMap

log = get_logger("api.main")

app = FastAPI(title="Defect Atlas API", version="0.1.0")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)


# ---------- 租户中间件 ----------
@app.middleware("http")
async def tenant_middleware(request, call_next):
    if request.url.path in ("/api/healthz", "/docs", "/openapi.json", "/redoc"):
        return await call_next(request)
    code = request.headers.get("X-Tenant-Id") or "demo"
    with session_scope() as s:
        row = s.execute("SELECT id FROM tenants WHERE code=:c", {"c": code}).first()
        if not row:
            return Response(f"unknown tenant: {code}", status_code=400)
    t1 = TenantContext.set(str(row[0]))
    t2 = TenantContext.set_code(code)
    try:
        return await call_next(request)
    finally:
        TenantContext.reset(t1)
        TenantContext.reset_code(t2)


# ---------- Pydantic 模型 ----------
class CorrectionIn(BaseModel):
    corrected_pattern: str
    corrected_by: str
    note: Optional[str] = None


# ---------- 健康 ----------
@app.get("/api/healthz")
def healthz():
    return {"ok": True, "ts": datetime.utcnow().isoformat()}


@app.get("/api/stats")
def stats():
    with session_scope() as s:
        n_lots = s.execute("SELECT COUNT(*) FROM lots").first()[0]
        n_wafers = s.execute("SELECT COUNT(*) FROM wafers").first()[0]
        n_maps = s.execute("SELECT COUNT(*) FROM wafer_maps").first()[0]
        n_clusters = s.execute("SELECT COUNT(*) FROM defect_clusters").first()[0]
        n_samples = s.execute("SELECT COUNT(*) FROM cluster_samples").first()[0]
        n_corrections = s.execute("SELECT COUNT(*) FROM human_corrections").first()[0]
    return {"lots": n_lots, "wafers": n_wafers, "wafer_maps": n_maps,
            "clusters": n_clusters, "samples": n_samples, "corrections": n_corrections}


# ---------- Lot/Wafer 列表 ----------
@app.get("/api/lots")
def list_lots(limit: int = 20):
    with session_scope() as s:
        rows = s.execute(
            """SELECT id, lot_no, product, started_at, finished_at, yield_pct, status
               FROM lots WHERE tenant_id=:t ORDER BY started_at DESC NULLS LAST LIMIT :n""",
            {"t": TenantContext.get(), "n": limit},
        ).all()
    return [{"id": str(r[0]), "lot_no": r[1], "product": r[2],
             "started_at": r[3].isoformat() if r[3] else None,
             "finished_at": r[4].isoformat() if r[4] else None,
             "yield_pct": float(r[5]) if r[5] is not None else None,
             "status": r[6]} for r in rows]


@app.get("/api/lots/{lot_id}/wafers")
def list_wafers(lot_id: str):
    with session_scope() as s:
        # 先校验 lot 属于当前租户
        owner = s.execute(
            "SELECT 1 FROM lots WHERE id=:l AND tenant_id=:t",
            {"l": lot_id, "t": TenantContext.get()},
        ).first()
        if not owner:
            raise HTTPException(404, "lot not found in tenant")
        rows = s.execute(
            """SELECT id, wafer_no, scanned_at, yield_pct FROM wafers
               WHERE lot_id=:l ORDER BY wafer_no""",
            {"l": lot_id},
        ).all()
    return [{"id": str(r[0]), "wafer_no": r[1],
             "scanned_at": r[2].isoformat() if r[2] else None,
             "yield_pct": float(r[3]) if r[3] is not None else None} for r in rows]


# ---------- 像素图渲染 ----------
PALETTE = [
    (255, 255, 255),   # 0 背景
    (231,  76,  60),   # 1 Ring
    ( 46, 204, 113),   # 2 Cluster
    (241, 196,  15),   # 3 Edge
    ( 52, 152, 219),   # 4 Line
    (155,  89, 182),   # 5 Scratch
    (149, 165, 166),   # 6 Random
]
PATTERN_TO_COLOR = {
    "Ring": 1, "Cluster": 2, "Edge": 3, "Line": 4, "Scratch": 5, "Random": 6,
}


@app.get("/api/wafers/{wafer_id}/map.png")
def get_wafer_map_png(wafer_id: str):
    with session_scope() as s:
        meta = s.execute(
            """SELECT wm.id, wm.minio_path, wm.width, wm.height, wm.source
               FROM wafer_maps wm JOIN wafers w ON wm.wafer_id=w.id
               WHERE w.id=:w ORDER BY wm.created_at DESC LIMIT 1""",
            {"w": wafer_id},
        ).first()
        if not meta:
            raise HTTPException(404, "no wafer map")
        map_id, key, w, h, src = meta
        # 取聚类(用于着色)
        cls = s.execute(
            """SELECT cluster_idx, pattern, bbox_x, bbox_y, bbox_w, bbox_h
               FROM defect_clusters WHERE wafer_map_id=:m""",
            {"m": str(map_id)},
        ).all()
        # 取原始 defect 点(用于精度更高的着色)
        defs = s.execute(
            "SELECT x, y, class_code FROM defects WHERE wafer_map_id=:m",
            {"m": str(map_id)},
        ).all()

    blob = get_bytes(key)
    wm = WaferMap.decode(blob)
    # 把 w/h 标准化成当前记录
    img = Image.new("RGB", (w, h), PALETTE[0])
    d = ImageDraw.Draw(img)
    # 画晶圆圆盘
    d.ellipse([(1, 1), (w - 1, h - 1)], outline=(80, 80, 80), width=1)
    # 先画一个纯类别色 (按 class_code -> 颜色 hash)
    for x, y, _c in defs:
        col = PALETTE[1 + (_c % 6)]
        d.ellipse([(x - 2, y - 2), (x + 2, y + 2)], fill=col)
    # 叠加聚类 bbox
    for idx, pattern, bx, by, bw, bh in cls:
        color = PALETTE[PATTERN_TO_COLOR.get(pattern, 6)]
        d.rectangle([(bx, by), (bx + bw, by + bh)], outline=color, width=1)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png")


# ---------- 聚类 + 相似度 ----------
@app.get("/api/wafers/{wafer_id}/clusters")
def get_clusters(wafer_id: str):
    with session_scope() as s:
        meta = s.execute(
            """SELECT id FROM wafer_maps WHERE wafer_id=:w
               ORDER BY created_at DESC LIMIT 1""",
            {"w": wafer_id},
        ).first()
        if not meta:
            return []
        map_id = meta[0]
        rows = s.execute(
            """SELECT id, cluster_idx, pattern, score, defect_count,
                      bbox_x, bbox_y, bbox_w, bbox_h, corrected
               FROM defect_clusters WHERE wafer_map_id=:m ORDER BY cluster_idx""",
            {"m": str(map_id)},
        ).all()
    return [{
        "id": str(r[0]), "cluster_idx": r[1], "pattern": r[2],
        "score": float(r[3]), "defect_count": r[4],
        "bbox": {"x": r[5], "y": r[6], "w": r[7], "h": r[8]},
        "corrected": r[9],
    } for r in rows]


@app.get("/api/wafers/{wafer_id}/top-matches")
def top_matches(wafer_id: str):
    with session_scope() as s:
        meta = s.execute(
            """SELECT wm.id FROM wafer_maps wm JOIN wafers w ON wm.wafer_id=w.id
               WHERE w.id=:w AND w.tenant_id=:t
               ORDER BY wm.created_at DESC LIMIT 1""",
            {"w": wafer_id, "t": TenantContext.get()}).first()
        if not meta:
            return []
        map_id = meta[0]
        rows = s.execute(
            """SELECT cm.rank, cm.similarity, cs.id, cs.pattern, cs.label
               FROM cluster_matches cm
               JOIN defect_clusters dc ON dc.id = cm.cluster_id
               JOIN cluster_samples cs ON cs.id = cm.sample_id
               WHERE dc.wafer_map_id=:m
               ORDER BY dc.cluster_idx, cm.rank""", {"m": str(map_id)}).all()
    out = []
    cur = None
    for rank, sim, sid, pat, lbl in rows:
        if not out or out[-1]["rank"] != rank or out[-1]["pattern"] != pat:
            out.append({"cluster_rank": rank, "similarity": float(sim),
                        "sample_id": str(sid), "pattern": pat, "label": lbl})
        else:
            out[-1]["similarity"] = max(out[-1]["similarity"], float(sim))
    return out


# ---------- 人工修正回流 ----------
@app.post("/api/clusters/{cluster_id}/correct")
def correct_cluster(cluster_id: str, body: CorrectionIn):
    with session_scope() as s:
        row = s.execute(
            """SELECT dc.wafer_map_id, dc.pattern
               FROM defect_clusters dc
               JOIN wafer_maps wm ON wm.id = dc.wafer_map_id
               JOIN wafers w ON w.id = wm.wafer_id
               WHERE dc.id=:c AND w.tenant_id=:t""",
            {"c": cluster_id, "t": TenantContext.get()},
        ).first()
        if not row:
            raise HTTPException(404, "cluster not found in tenant")
        map_id, original = row[0], row[1]
        # 写修正记录(用 TenantContext.get() 注入租户)
        s.execute(
            """INSERT INTO human_corrections(tenant_id, cluster_id, original_pattern,
                                            corrected_pattern, corrected_by, note)
               VALUES (:t, :c, :o, :n, :by, :nt)""",
            {"t": TenantContext.get(), "c": cluster_id, "o": original,
             "n": body.corrected_pattern, "by": body.corrected_by, "nt": body.note},
        )
        # 更新 cluster
        s.execute(
            "UPDATE defect_clusters SET pattern=:p, corrected=TRUE WHERE id=:c",
            {"p": body.corrected_pattern, "c": cluster_id},
        )
        # 把这个 cluster 的所有 defects 当作新样本特征入样本库
        defs = s.execute(
            "SELECT x, y FROM defects WHERE wafer_map_id=:m", {"m": str(map_id)}
        ).all()
        meta = s.execute(
            "SELECT width, height FROM wafer_maps WHERE id=:m", {"m": str(map_id)}
        ).first()
        if defs and meta:
            from wafer_common.features import defect_features
            fv = defect_features([(d[0], d[1]) for d in defs], meta[0], meta[1])
            label = body.note or f"corrected: {original} -> {body.corrected_pattern}"
            s.execute(
                "INSERT INTO cluster_samples(pattern, feature_vec, label) VALUES (:p, CAST(:fv AS JSONB), :l)",
                {"p": body.corrected_pattern, "fv": str(fv), "l": label},
            )
        return {"ok": True, "cluster_id": cluster_id, "corrected_pattern": body.corrected_pattern}


# ---------- 全链路追溯 ----------
@app.get("/api/trace/{wafer_id}")
def trace(wafer_id: str):
    with session_scope() as s:
        # 1) wafer
        w = s.execute(
            """SELECT w.id, w.wafer_no, w.yield_pct, w.scanned_at,
                      l.id, l.lot_no, l.product, l.started_at, l.finished_at, l.status
               FROM wafers w JOIN lots l ON w.lot_id=l.id
               WHERE w.id=:w AND w.tenant_id=:t""",
            {"w": wafer_id, "t": TenantContext.get()},
        ).first()
        if not w:
            raise HTTPException(404, "wafer not found in tenant")
        wafer_id_v, wafer_no, yp, scanned_at, lot_id, lot_no, product, started, finished, status = w
        # 2) equipment / recipe
        er = s.execute(
            """SELECT e.eam_id, e.name, e.model, e.stage, r.rms_id, r.version
               FROM wafers w
               LEFT JOIN equipment e ON w.eqpt_id=e.id
               LEFT JOIN recipes r ON w.recipe_id=r.id
               WHERE w.id=:w AND w.tenant_id=:t""",
            {"w": wafer_id, "t": TenantContext.get()}).first()
        eqpt = {"eam_id": er[0], "name": er[1], "model": er[2], "stage": er[3]} if er else {}
        recipe = {"rms_id": er[4], "version": er[5]} if er else {}
        # 3) lot events
        ev_rows = s.execute(
            """SELECT le.event_ts, le.stage, e.eam_id, e.name, r.rms_id, r.version, o.badge_no
               FROM lot_events le
               LEFT JOIN equipment e ON le.eqpt_id=e.id
               LEFT JOIN recipes r ON le.recipe_id=r.id
               LEFT JOIN operators o ON le.op_id=o.id
               WHERE le.lot_id=:l ORDER BY le.event_ts""", {"l": str(lot_id)}).all()
        events = [{"ts": r[0].isoformat(), "stage": r[1], "equipment": r[2],
                   "eqpt_name": r[3], "recipe": r[4], "version": r[5],
                   "operator": r[6]} for r in ev_rows]
        # 4) wafer maps + clusters + top matches
        ms = s.execute(
            "SELECT id, source, minio_path, width, height, defect_count, created_at FROM wafer_maps WHERE wafer_id=:w ORDER BY created_at",
            {"w": str(wafer_id_v)}).all()
        maps = []
        for (mid, src, path, ww, hh, dc, ct) in ms:
            cs = s.execute(
                "SELECT cluster_idx, pattern, score, defect_count, corrected FROM defect_clusters WHERE wafer_map_id=:m ORDER BY cluster_idx",
                {"m": str(mid)}).all()
            top = s.execute(
                """SELECT cm.rank, cm.similarity, cs.label
                   FROM cluster_matches cm JOIN cluster_samples cs ON cs.id=cm.sample_id
                   JOIN defect_clusters dc ON dc.id=cm.cluster_id
                   WHERE dc.wafer_map_id=:m ORDER BY dc.cluster_idx, cm.rank""", {"m": str(mid)}).all()
            maps.append({
                "id": str(mid), "source": src, "width": ww, "height": hh,
                "defect_count": dc, "created_at": ct.isoformat(),
                "clusters": [{"idx": c[0], "pattern": c[1], "score": float(c[2]),
                              "defect_count": c[3], "corrected": c[4]} for c in cs],
                "top_matches": [{"rank": t[0], "similarity": float(t[1]),
                                 "label": t[2]} for t in top],
            })
        # 5) corrections
        crs = s.execute(
            """SELECT hc.original_pattern, hc.corrected_pattern, hc.corrected_by, hc.note, hc.created_at
               FROM human_corrections hc
               JOIN defect_clusters dc ON dc.id=hc.cluster_id
               JOIN wafer_maps wm ON wm.id=dc.wafer_map_id
               JOIN wafers w ON w.id=wm.wafer_id
               WHERE w.id=:w AND hc.tenant_id=:t
               ORDER BY hc.created_at""", {"w": str(wafer_id_v), "t": TenantContext.get()}).all()
        corrections = [{"original": c[0], "corrected": c[1], "by": c[2],
                        "note": c[3], "at": c[4].isoformat()} for c in crs]
    return {
        "wafer": {"id": str(wafer_id_v), "wafer_no": wafer_no,
                  "yield_pct": float(yp) if yp is not None else None,
                  "scanned_at": scanned_at.isoformat() if scanned_at else None},
        "lot": {"id": str(lot_id), "lot_no": lot_no, "product": product,
                "started_at": started.isoformat() if started else None,
                "finished_at": finished.isoformat() if finished else None,
                "status": status},
        "equipment": eqpt, "recipe": recipe,
        "events": events, "wafer_maps": maps, "corrections": corrections,
    }


# ---------- 启动 ----------
@app.on_event("startup")
def _startup():
    ensure_bucket()
    log.info("API started")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
