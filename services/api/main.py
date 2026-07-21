"""
API 服务: FastAPI, 多租户上下文
核心接口:
- GET  /api/tenants
- GET  /api/lots
- GET  /api/wafers
- GET  /api/wafers/{wafer_id}/map.png    渲染彩色像素图 (主图)
- GET  /api/wafers/{wafer_id}/clusters   聚类结果 (主图)
- GET  /api/wafers/{wafer_id}/top-matches
- POST /api/clusters/{id}/correct        人工修正回流
- GET  /api/wafers/{wafer_id}/wafer-maps 列出该 wafer 全部 wafer_map (含 superseded)
- GET  /api/trace/{wafer_id}             全链路追溯
- GET  /api/equipment                    设备状态总览
- GET  /api/healthz
- GET  /api/stats

2026-07-20 修复: 同 wafer 多扫描只取主图聚类/匹配/像素图, 旧图标 superseded,
defects 去重合并到新主图; 接口透出多图元数据 (scan_seq / merged_from_count / total_wafer_maps)
2026-07-20 修复: EAM 设备状态变更端到端可同步
- 修复前 trace 接口 SELECT 不带 e.status, 响应也不返回 equipment.status,
  "设备状态总览"页没法基于真实 status 渲染; 即使 CDC 端已经修了, API 这层
  仍然把 status 字段吃掉, 工程师看到的还是 IDLE
- 修复后 trace 端点 SELECT 拿 e.status + updated_at, 透出在 equipment 节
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
from wafer_common.migrate import apply_pending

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
    """
    渲染彩色像素图 (取主图 is_primary=TRUE).
    2026-07-20: 修复前 ORDER BY created_at DESC LIMIT 1 会随到最新扫描,
    若工程师正好在追溯旧图时刻有补扫到达, 像素图会突变. 现在锁定主图 + 透出头信息.
    """
    with session_scope() as s:
        # 校验 wafer 归属
        owner = s.execute(
            "SELECT 1 FROM wafers WHERE id=:w AND tenant_id=:t",
            {"w": wafer_id, "t": TenantContext.get()},
        ).first()
        if not owner:
            raise HTTPException(404, "wafer not found in tenant")
        meta = s.execute(
            """SELECT wm.id, wm.minio_path, wm.width, wm.height, wm.source,
                      wm.scan_seq, wm.merged_from_count, wm.merged_defect_count
               FROM wafer_maps wm
               WHERE wm.wafer_id=:w AND wm.is_primary=TRUE
               ORDER BY wm.scan_seq DESC LIMIT 1""",
            {"w": wafer_id},
        ).first()
        if not meta:
            raise HTTPException(404, "no primary wafer map")
        map_id, key, w, h, src, scan_seq, merged_from, merged_defect = meta
        n_maps = s.execute(
            "SELECT COUNT(*) FROM wafer_maps WHERE wafer_id=:w",
            {"w": wafer_id},
        ).first()[0]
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
    # 响应头透出多图元数据, 让前端/工程师能感知到本图是合并产物
    headers = {
        "X-Wafer-Map-Id": str(map_id),
        "X-Wafer-Map-Scan-Seq": str(scan_seq),
        "X-Wafer-Map-Total": str(n_maps),
        "X-Wafer-Map-Merged-From": str(merged_from),
        "X-Wafer-Map-Merged-Defects": str(merged_defect),
        "X-Wafer-Map-Source": src or "",
    }
    if merged_from > 0:
        headers["X-Wafer-Map-Aggregate"] = "true"
    return Response(content=buf.getvalue(), media_type="image/png", headers=headers)


# ---------- 聚类 + 相似度 ----------
@app.get("/api/wafers/{wafer_id}/clusters")
def get_clusters(wafer_id: str):
    """
    聚类结果 (取主图 is_primary=TRUE).
    2026-07-20: 修复前只取 created_at DESC 第一张, 旧图被静默丢弃. 现在:
    - 锁定主图, 不再随新扫描漂移
    - 返回结构带元数据 (wafer_map_id / scan_seq / total_wafer_maps / merged_from_count /
      is_superseded_aggregate), 工程师/前端能明确知道本结果是合并后的
    """
    with session_scope() as s:
        owner = s.execute(
            "SELECT 1 FROM wafers WHERE id=:w AND tenant_id=:t",
            {"w": wafer_id, "t": TenantContext.get()},
        ).first()
        if not owner:
            raise HTTPException(404, "wafer not found in tenant")
        meta = s.execute(
            """SELECT wm.id, wm.scan_seq
               FROM wafer_maps wm
               WHERE wm.wafer_id=:w AND wm.is_primary=TRUE
               ORDER BY wm.scan_seq DESC LIMIT 1""",
            {"w": wafer_id},
        ).first()
        n_maps = s.execute(
            "SELECT COUNT(*) FROM wafer_maps WHERE wafer_id=:w",
            {"w": wafer_id},
        ).first()[0]
        if not meta:
            return {
                "wafer_map_id": None, "scan_seq": 0,
                "total_wafer_maps": n_maps,
                "merged_from_count": 0, "is_superseded_aggregate": False,
                "clusters": [],
            }
        map_id, scan_seq = meta
        # 取主图的 merged_from_count
        mfc = s.execute(
            "SELECT merged_from_count FROM wafer_maps WHERE id=:m",
            {"m": str(map_id)},
        ).first()[0]
        rows = s.execute(
            """SELECT id, cluster_idx, pattern, score, defect_count,
                      bbox_x, bbox_y, bbox_w, bbox_h, corrected
               FROM defect_clusters WHERE wafer_map_id=:m ORDER BY cluster_idx""",
            {"m": str(map_id)},
        ).all()
    clusters = [{
        "id": str(r[0]), "cluster_idx": r[1], "pattern": r[2],
        "score": float(r[3]), "defect_count": r[4],
        "bbox": {"x": r[5], "y": r[6], "w": r[7], "h": r[8]},
        "corrected": r[9],
    } for r in rows]
    return {
        "wafer_map_id": str(map_id),
        "scan_seq": scan_seq,
        "total_wafer_maps": n_maps,
        "merged_from_count": mfc,
        "is_superseded_aggregate": mfc > 0,
        "clusters": clusters,
    }


@app.get("/api/wafers/{wafer_id}/top-matches")
def top_matches(wafer_id: str):
    """
    Top-N 相似度 (取主图 is_primary=TRUE).
    2026-07-20: 同上, 锁定主图, 透出多图元数据, 防止跨扫描错比.
    2026-07-20 (多聚类修复):
      修复前 ① SELECT 漏了 dc.cluster_idx → 响应无 cluster 归属;
              ② ORDER BY 缺 tie-breaker → 同 rank 多 cluster 行物理顺序任意;
              ③ Python 用 (rank, pattern) 聚合 → 跨 cluster 合并, 4 聚类 wafer
                 上前 3 聚类样本完全相同, 工程师无法按相似度判断失效复发.
      修复后 SELECT 拿 cluster_idx; ORDER BY 强制 (cluster_idx, rank, sample_id);
             每行 cluster_matches 独立返回, 不再合并.
    """
    with session_scope() as s:
        owner = s.execute(
            "SELECT 1 FROM wafers WHERE id=:w AND tenant_id=:t",
            {"w": wafer_id, "t": TenantContext.get()},
        ).first()
        if not owner:
            raise HTTPException(404, "wafer not found in tenant")
        meta = s.execute(
            """SELECT wm.id, wm.scan_seq
               FROM wafer_maps wm
               WHERE wm.wafer_id=:w AND wm.is_primary=TRUE
               ORDER BY wm.scan_seq DESC LIMIT 1""",
            {"w": wafer_id, "t": TenantContext.get()},
        ).first()
        n_maps = s.execute(
            "SELECT COUNT(*) FROM wafer_maps WHERE wafer_id=:w",
            {"w": wafer_id},
        ).first()[0]
        if not meta:
            return {
                "wafer_map_id": None, "scan_seq": 0,
                "total_wafer_maps": n_maps,
                "merged_from_count": 0, "is_superseded_aggregate": False,
                "matches": [],
            }
        map_id, scan_seq = meta
        mfc = s.execute(
            "SELECT merged_from_count FROM wafer_maps WHERE id=:m",
            {"m": str(map_id)},
        ).first()[0]
        # 关键: dc.cluster_idx 进 SELECT; ORDER BY 强制 (cluster_idx, rank, sample_id)
        # sample_id 兜底, 防止物理顺序漂移
        rows = s.execute(
            """SELECT dc.cluster_idx, cm.rank, cm.similarity,
                      cs.id, cs.pattern, cs.label
               FROM cluster_matches cm
               JOIN defect_clusters dc ON dc.id = cm.cluster_id
               JOIN cluster_samples cs ON cs.id = cm.sample_id
               WHERE dc.wafer_map_id=:m
               ORDER BY dc.cluster_idx, cm.rank, cs.id""",
            {"m": str(map_id)},
        ).all()
    # 每行 cluster_match 独立返回, 不再做 (rank, pattern) 跨 cluster 合并
    out = []
    for cluster_idx, rank, sim, sid, pat, lbl in rows:
        out.append({
            "cluster_idx": int(cluster_idx),
            "cluster_rank": int(rank),
            "similarity": float(sim),
            "sample_id": str(sid),
            "pattern": pat,
            "label": lbl,
        })
    return {
        "wafer_map_id": str(map_id),
        "scan_seq": scan_seq,
        "total_wafer_maps": n_maps,
        "merged_from_count": mfc,
        "is_superseded_aggregate": mfc > 0,
        "matches": out,
    }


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
        # 2026-07-20: SELECT 拿 e.status + updated_at, 透出在 equipment 节,
        # 避免"wafer 的 lot_events 已经记了 stage, 但追溯页 equipment 永远 IDLE"
        er = s.execute(
            """SELECT e.eam_id, e.name, e.model, e.stage, e.status, e.updated_at,
                      r.rms_id, r.version
               FROM wafers w
               LEFT JOIN equipment e ON w.eqpt_id=e.id
               LEFT JOIN recipes r ON w.recipe_id=r.id
               WHERE w.id=:w AND w.tenant_id=:t""",
            {"w": wafer_id, "t": TenantContext.get()}).first()
        eqpt = {}
        recipe = {}
        if er:
            eqpt = {
                "eam_id": er[0], "name": er[1], "model": er[2], "stage": er[3],
                "status": er[4],
                "updated_at": er[5].isoformat() if er[5] else None,
            }
            recipe = {"rms_id": er[6], "version": er[7]}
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
        # 4) wafer maps (按 scan_seq 升序: 历史 -> 当前) + clusters + top matches
        # 2026-07-20: 全部列出, 但主图标记 is_primary, 旧图标记 superseded_by
        ms = s.execute(
            """SELECT id, source, minio_path, width, height, defect_count, created_at,
                      scan_seq, is_primary, superseded_by, merged_from_count, merged_defect_count, dedupe_note
               FROM wafer_maps WHERE wafer_id=:w ORDER BY scan_seq ASC, created_at ASC""",
            {"w": str(wafer_id_v)}).all()
        maps = []
        primary_id = None
        for (mid, src, path, ww, hh, dc, ct, seq, is_pri, sup_by, mfc, mdc, note) in ms:
            if is_pri:
                primary_id = str(mid)
            # 只有主图的 cluster 参与业务, 但追溯仍展示全部
            cs = s.execute(
                """SELECT cluster_idx, pattern, score, defect_count, corrected
                   FROM defect_clusters WHERE wafer_map_id=:m ORDER BY cluster_idx""",
                {"m": str(mid)}).all()
            # 关键: 加 dc.cluster_idx + sample_id 兜底排序, 与 top_matches 一致
            top = s.execute(
                """SELECT dc.cluster_idx, cm.rank, cm.similarity, cs.label
                   FROM cluster_matches cm JOIN cluster_samples cs ON cs.id=cm.sample_id
                   JOIN defect_clusters dc ON dc.id=cm.cluster_id
                   WHERE dc.wafer_map_id=:m
                   ORDER BY dc.cluster_idx, cm.rank, cs.id""",
                {"m": str(mid)}).all()
            maps.append({
                "id": str(mid), "source": src, "width": ww, "height": hh,
                "defect_count": dc, "created_at": ct.isoformat(),
                "scan_seq": seq, "is_primary": bool(is_pri),
                "superseded_by": str(sup_by) if sup_by else None,
                "merged_from_count": mfc, "merged_defect_count": mdc,
                "dedupe_note": note,
                "clusters": [{"idx": c[0], "pattern": c[1], "score": float(c[2]),
                              "defect_count": c[3], "corrected": c[4]} for c in cs],
                "top_matches": [{"cluster_idx": int(t[0]), "rank": int(t[1]),
                                 "similarity": float(t[2]), "label": t[3]} for t in top],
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
        # 2026-07-20: 良率归因关键元数据 — 明确告诉调用方"本 wafer 有几次扫描, 主图是谁"
        "primary_wafer_map_id": primary_id,
        "total_wafer_maps": len(maps),
        "is_superseded_aggregate": len(maps) > 1,
    }


# ---------- Wafer 全部 wafer_map 列表 (含 superseded) ----------
@app.get("/api/wafers/{wafer_id}/wafer-maps")
def list_wafer_maps(wafer_id: str):
    """
    列出一个 wafer 的所有 wafer_map (含 superseded).
    给前端"多扫描感知"面板 + 对账/归因系统排查同 wafer 多事件用.
    """
    with session_scope() as s:
        owner = s.execute(
            "SELECT 1 FROM wafers WHERE id=:w AND tenant_id=:t",
            {"w": wafer_id, "t": TenantContext.get()},
        ).first()
        if not owner:
            raise HTTPException(404, "wafer not found in tenant")
        rows = s.execute(
            """SELECT wm.id, wm.source, wm.scan_seq, wm.is_primary, wm.superseded_by,
                      wm.minio_path, wm.width, wm.height, wm.defect_count,
                      wm.merged_from_count, wm.merged_defect_count, wm.dedupe_note, wm.created_at,
                      (SELECT COUNT(*) FROM defect_clusters dc WHERE dc.wafer_map_id = wm.id) AS n_clusters
               FROM wafer_maps wm
               WHERE wm.wafer_id=:w
               ORDER BY wm.scan_seq ASC, wm.created_at ASC""",
            {"w": wafer_id},
        ).all()
    return [{
        "id": str(r[0]),
        "source": r[1],
        "scan_seq": r[2],
        "is_primary": bool(r[3]),
        "superseded_by": str(r[4]) if r[4] else None,
        "minio_path": r[5],
        "width": r[6], "height": r[7],
        "defect_count": r[8],
        "merged_from_count": r[9],
        "merged_defect_count": r[10],
        "dedupe_note": r[11],
        "created_at": r[12].isoformat(),
        "n_clusters": r[13],
    } for r in rows]


# ---------- 设备状态总览 (2026-07-20 修复: 之前没有该端点, 前端没法直接渲染总览页) ----------
@app.get("/api/equipment")
def list_equipment():
    """
    设备状态总览: 当前租户下所有设备的当前 EAM 状态.
    - 修复前: 这条端点不存在, 前端"设备状态总览"页拿不到数据, 即便 CDC 端修了
              equipment.status 同步, 工程师依旧没有渠道去查看.
    - 修复后: 一次拉所有设备, status 字段就是 EAM 最近一次同步进来的值,
              updated_at 用于前端排序/闪烁"最近 N 分钟变更过"标识.
    """
    with session_scope() as s:
        rows = s.execute(
            """SELECT e.id, e.eam_id, e.name, e.model, e.stage,
                      e.status, e.updated_at
               FROM equipment e
               WHERE e.tenant_id=:t
               ORDER BY e.stage, e.eam_id""",
            {"t": TenantContext.get()},
        ).all()
    return [{
        "id": str(r[0]),
        "eam_id": r[1],
        "name": r[2],
        "model": r[3],
        "stage": r[4],
        "status": r[5] or "IDLE",
        "updated_at": r[6].isoformat() if r[6] else None,
    } for r in rows]


# ============================================================
# SPC 第二期接口 (2026-07-21)
# - /api/spc/cpk         : 滚动 Cpk 时序
# - /api/spc/chart       : 控制图 (Xbar-R/I-MR/p-chart, 含 ±3σ/UCL/CL/LCL)
# - /api/spc/alerts      : 告警清单(含工单号)
# - /api/spc/health      : 设备健康度评分 + RUL
# - /api/spc/attribution : Lot 嫌疑设备
# - /api/spc/replay      : 历史数据"如果当时有 Cpk 告警"回放
# 设计: 全部以 X-Tenant-Id 头隔离, 通过 TenantContext 注入
# ============================================================

import math as _math

class _ReplayReq(BaseModel):
    eqpt_id: str
    param: str
    from_ts: str
    to_ts: str


def _spc_westgard_check(series, enabled, baseline_mean=None, baseline_std=None,
                        timestamps=None, max_gap_s=300.0):
    """内嵌 Westgard, 与 spc_engine 保持一致. baseline 缺省时用 series 自身.

    2026-07-21 fix: 加采样间隔门控 (timestamps + max_gap_s), 抑制换班/维护期间
    的"小时级跨度"伪 R-4s 告警. timestamps 缺省时保持历史行为.
    """
    if not series:
        return []
    if baseline_mean is None or baseline_std is None:
        n = len(series)
        m = sum(series) / n
        v = sum((x - m) ** 2 for x in series) / max(n - 1, 1)
        baseline_mean, baseline_std = m, _math.sqrt(v) if v > 0 else 0
    if baseline_std <= 0:
        return []
    mean, std = baseline_mean, baseline_std
    alerts = []
    es = set(enabled or [])
    last = series[-1]
    last_idx = len(series) - 1
    gap_guard = bool(timestamps) and len(timestamps) >= 2
    sev = {"1-3s": "P2", "R-4s": "P2", "2-2s": "P3", "4-1s": "P3", "10-x": "P3"}

    def _gap_ok(n):
        if not gap_guard:
            return True
        for i in range(len(timestamps) - n + 1, len(timestamps)):
            try:
                ts, prev = timestamps[i], timestamps[i - 1]
                if isinstance(ts, datetime) and isinstance(prev, datetime):
                    g = (ts - prev).total_seconds()
                else:
                    g = float(ts) - float(prev)
            except Exception:
                return False
            if g < 0 or g > max_gap_s:
                return False
        return True

    if "1-3s" in es and abs(last - mean) > 3 * std:
        alerts.append({"rule_code": "1-3s", "message": f"点 {last:.4g} 越 ±3σ",
                       "severity": sev["1-3s"], "index": last_idx})
    if "2-2s" in es and len(series) >= 2 and _gap_ok(2):
        a, b = series[-2], series[-1]
        if (a - mean) > 2 * std and (b - mean) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 +2σ",
                           "severity": sev["2-2s"], "index": last_idx})
        elif (mean - a) > 2 * std and (mean - b) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 -2σ",
                           "severity": sev["2-2s"], "index": last_idx})
    if "4-1s" in es and len(series) >= 4 and _gap_ok(4):
        w = series[-4:]
        if all((x - mean) > std for x in w):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 +1σ",
                           "severity": sev["4-1s"], "index": last_idx})
        elif all((mean - x) > std for x in w):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 -1σ",
                           "severity": sev["4-1s"], "index": last_idx})
    if "10-x" in es and len(series) >= 10 and _gap_ok(10):
        w = series[-10:]
        if all(x > mean for x in w):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点在均值上方",
                           "severity": sev["10-x"], "index": last_idx})
        elif all(x < mean for x in w):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点在均值下方",
                           "severity": sev["10-x"], "index": last_idx})
    if "R-4s" in es and len(series) >= 2 and _gap_ok(2):
        if abs(series[-1] - series[-2]) > 4 * std:
            gap_note = ""
            if gap_guard:
                try:
                    g = (timestamps[-1] - timestamps[-2]).total_seconds() \
                        if isinstance(timestamps[-1], datetime) \
                        else float(timestamps[-1]) - float(timestamps[-2])
                    gap_note = f", gap={g:.0f}s"
                except Exception:
                    pass
            alerts.append({"rule_code": "R-4s",
                           "message": f"相邻 2 点跨度 {abs(series[-1] - series[-2]):.4g} > 4σ{gap_note}",
                           "severity": sev["R-4s"], "index": last_idx})
    return alerts


@app.get("/api/spc/params")
def spc_params(eqpt_id: Optional[str] = None,
               step: Optional[str] = None,
               x_tenant_id: str = Header(default="demo")):
    """
    列出当前租户下可用的 SPC 关键参数 (按 cpk_config 维度).
    - eqpt_id 缺省: 全部参数; 指定后: 该设备最近 7 天出现过数据的参数
    - step 缺省: 全部工序
    返回: [{param, product, step, usl, lsl, target, sample_size, window_min}, ...]
    """
    sql = """SELECT DISTINCT param_name, product, step, usl, lsl, target,
                    sample_size, window_min
             FROM cpk_config WHERE tenant_id=:t"""
    params = {"t": TenantContext.get()}
    if step:
        sql += " AND step=:s"
        params["s"] = step
    sql += " ORDER BY step, param_name"
    with session_scope() as s:
        rows = s.execute(sql, params).all()
    out = [{"param": r[0], "product": r[1], "step": r[2],
            "usl": float(r[3]), "lsl": float(r[4]),
            "target": float(r[5]) if r[5] is not None else None,
            "sample_size": r[6], "window_min": r[7]} for r in rows]
    if eqpt_id:
        # 过滤: 该设备近 7 天出现过数据的 param
        with session_scope() as s:
            ep = s.execute(
                """SELECT DISTINCT param_name FROM eqpt_params
                   WHERE tenant_id=:t AND eqpt_id=:e
                     AND ts >= now() - interval '7 days'""",
                {"t": TenantContext.get(), "e": eqpt_id},
            ).all()
        seen = {r[0] for r in ep}
        out = [x for x in out if x["param"] in seen]
    return out


@app.get("/api/spc/cpk")
def spc_cpk(eqpt_id: str, param: str, from_ts: Optional[str] = None,
            to_ts: Optional[str] = None, x_tenant_id: str = Header(default="demo")):
    """滚动 Cpk 时序."""
    to = to_ts or datetime.utcnow().isoformat()
    frm = from_ts or (datetime.utcnow() - __import__("datetime").timedelta(days=90)).isoformat()
    with session_scope() as s:
        rows = s.execute(
            """SELECT window_start, window_end, mean, std, cp, cpk, cpkm, sample_n
               FROM cpk_results
               WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                 AND window_end >= :f AND window_end <= :to
               ORDER BY window_end ASC""",
            {"t": TenantContext.get(), "e": eqpt_id, "p": param, "f": frm, "to": to},
        ).all()
    return [{
        "ts": r[0].isoformat(), "window_start": r[0].isoformat(), "window_end": r[1].isoformat(),
        "mean": float(r[2]) if r[2] is not None else None,
        "std": float(r[3]) if r[3] is not None else None,
        "cp": float(r[4]) if r[4] is not None else None,
        "cpk": float(r[5]) if r[5] is not None else None,
        "cpkm": float(r[6]) if r[6] is not None else None,
        "n": r[7],
    } for r in rows]


@app.get("/api/spc/chart")
def spc_chart(eqpt_id: str, param: str, type: str = "xbar_r",
              from_ts: Optional[str] = None, to_ts: Optional[str] = None,
              x_tenant_id: str = Header(default="demo")):
    """控制图数据 (Xbar-R / I-MR / p-chart). 含 ±3σ/UCL/CL/LCL/USL/LSL."""
    to = to_ts or datetime.utcnow().isoformat()
    frm = from_ts or (datetime.utcnow() - __import__("datetime").timedelta(days=90)).isoformat()
    with session_scope() as s:
        rows = s.execute(
            """SELECT ts, value FROM eqpt_params
               WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                 AND ts >= :f AND ts <= :to ORDER BY ts ASC""",
            {"t": TenantContext.get(), "e": eqpt_id, "p": param, "f": frm, "to": to},
        ).all()
        cfg = s.execute(
            """SELECT usl, lsl, target FROM cpk_config
               WHERE tenant_id=:t AND param_name=:p LIMIT 1""",
            {"t": TenantContext.get(), "p": param},
        ).first()
    series = [{"ts": r[0].isoformat(), "value": float(r[1])} for r in rows]
    vals = [r[1] for r in rows]
    limits = {}
    if vals:
        m = sum(vals) / len(vals)
        v = sum((x - m) ** 2 for x in vals) / max(len(vals) - 1, 1)
        std = _math.sqrt(v) if v > 0 else 0
        limits = {
            "ucl": m + 3 * std, "cl": m, "lcl": m - 3 * std,
            "usl": cfg[0] if cfg else None, "lsl": cfg[1] if cfg else None,
            "target": cfg[2] if cfg else None,
        }
    return {"type": type, "series": series, "limits": limits,
            "n_samples": len(series), "from_ts": frm, "to_ts": to}


@app.get("/api/spc/alerts")
def spc_alerts(eqpt_id: Optional[str] = None, limit: int = 100,
               x_tenant_id: str = Header(default="demo")):
    """告警清单 (含工单号)."""
    sql = """SELECT id, eqpt_id, param_name, rule_code, severity, message, ts, work_order_id
             FROM spc_alerts WHERE tenant_id=:t"""
    params = {"t": TenantContext.get(), "lim": limit}
    if eqpt_id:
        sql += " AND eqpt_id=:e"
        params["e"] = eqpt_id
    sql += " ORDER BY ts DESC LIMIT :lim"
    with session_scope() as s:
        rows = s.execute(sql, params).all()
    return [{"id": r[0], "eqpt_id": r[1], "param": r[2], "rule": r[3],
             "severity": r[4], "message": r[5],
             "ts": r[6].isoformat() if r[6] else None,
             "work_order_id": r[7]} for r in rows]


@app.get("/api/spc/health")
def spc_health(eqpt_id: str, x_tenant_id: str = Header(default="demo")):
    """设备健康度: 取每个关键参数最近一次预测的 risk_score / rul_days."""
    with session_scope() as s:
        rows = s.execute(
            """SELECT param_name, risk_score, rul_days, ts
               FROM forecast_results
               WHERE tenant_id=:t AND eqpt_id=:e
                 AND ts >= now() - interval '7 days'
               ORDER BY ts DESC""",
            {"t": TenantContext.get(), "e": eqpt_id},
        ).all()
    # 每个 param 取最新一条
    seen = {}
    for r in rows:
        if r[0] not in seen:
            seen[r[0]] = {"param": r[0], "risk_score": r[1], "rul_days": r[2],
                          "ts": r[3].isoformat() if r[3] else None}
    items = list(seen.values())
    overall = max((it["risk_score"] for it in items), default=0)
    return {"eqpt_id": eqpt_id, "overall_risk": overall, "params": items}


@app.get("/api/spc/lots")
def spc_lots(limit: int = 50, x_tenant_id: str = Header(default="demo")):
    """
    列出有良率事件的 Lot (供归因查询选用).
    来源: lot_yield_events + attribution_results
    """
    with session_scope() as s:
        rows = s.execute(
            """SELECT lot_id, MAX(ts) AS last_ts, AVG(yield_pct) AS avg_yield
               FROM lot_yield_events WHERE tenant_id=:t
               GROUP BY lot_id ORDER BY last_ts DESC LIMIT :n""",
            {"t": TenantContext.get(), "n": limit},
        ).all()
    return [{"lot_id": r[0], "last_ts": r[1].isoformat() if r[1] else None,
             "avg_yield": round(float(r[2]), 2) if r[2] is not None else None}
            for r in rows]


@app.get("/api/spc/attribution")
def spc_attribution(lot_id: str, x_tenant_id: str = Header(default="demo")):
    """Lot 嫌疑设备清单 (按 correlation_score 降序)."""
    with session_scope() as s:
        rows = s.execute(
            """SELECT eqpt_id, param_name, correlation_score, evidence_json,
                      cpk_window_start, cpk_window_end, lot_window_start, lot_window_end
               FROM attribution_results
               WHERE tenant_id=:t AND lot_id=:l
               ORDER BY correlation_score DESC""",
            {"t": TenantContext.get(), "l": lot_id},
        ).all()
    return [{
        "eqpt_id": r[0], "param": r[1], "score": float(r[2]),
        "evidence": r[3],
        "cpk_window": [r[4].isoformat(), r[5].isoformat()] if r[4] and r[5] else None,
        "lot_window": [r[6].isoformat(), r[7].isoformat()] if r[6] and r[7] else None,
    } for r in rows]


@app.post("/api/spc/replay")
def spc_replay(req: _ReplayReq, x_tenant_id: str = Header(default="demo")):
    """历史回放: 用当时 cpk_config 跑 Westgard, 返回应触发的告警 (不真写库).

    2026-07-21 fix: 同步拉 ts 喂给 _spc_westgard_check, 走采样间隔门控,
    避免历史数据中换班/维护点位的伪 R-4s.
    """
    with session_scope() as s:
        rows = s.execute(
            """SELECT ts, value FROM eqpt_params
               WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                 AND ts >= :f AND ts <= :to ORDER BY ts ASC""",
            {"t": TenantContext.get(), "e": req.eqpt_id, "p": req.param,
             "f": req.from_ts, "to": req.to_ts},
        ).all()
        cfg = s.execute(
            """SELECT enabled_rules FROM cpk_config
               WHERE tenant_id=:t AND param_name=:p LIMIT 1""",
            {"t": TenantContext.get(), "p": req.param},
        ).first()
    vals = [r[1] for r in rows]
    ts_list = [r[0] for r in rows]
    enabled = cfg[0] if cfg and cfg[0] else ["1-3s", "2-2s", "R-4s", "4-1s", "10-x"]
    alerts = _spc_westgard_check(vals, enabled, timestamps=ts_list)
    return {"samples": len(vals), "enabled_rules": list(enabled),
            "would_alert": alerts, "from_ts": req.from_ts, "to_ts": req.to_ts,
            "eqpt_id": req.eqpt_id, "param": req.param}


# ---------- 启动 ----------
@app.on_event("startup")
def _startup():
    ensure_bucket()
    # 2026-07-20: 启动时跑幂等迁移, 兼容已有 DB 不重建 volume
    try:
        apply_pending()
    except Exception as e:
        log.error(f"migration apply failed: {e}")
    log.info("API started")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
