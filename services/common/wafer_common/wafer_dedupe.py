"""
Wafer Map 去重合并 (2026-07-20 修复):
- 同一 wafer 被多次扫描是常态 (连续班次/设备重传/补扫)
- 旧实现: API 用 ORDER BY created_at DESC LIMIT 1 静默丢旧图, 导致
  (1) 旧 defect 点的聚类被丢弃, 良率归因按多事件处理同 wafer
  (2) Top-N 比对也只跑主图, 历史 defect 模式对比缺失
  (3) 工程师在 trace 里看到多张图但聚类/匹配只取一张, 无任何提示
- 新策略:
  1) 每张 wafer 只允许一张 is_primary=TRUE 的 wafer_map 参与聚类/匹配/像素图
  2) 出现新扫描时: 旧 primary 标记 superseded_by=新图, 新图 is_primary=TRUE
  3) 旧图的 defects 去重合并到新 primary (按 (x,y,class_code) 去重, 保留旧点)
  4) 旧图的 defect_clusters 仍保留 (审计可追溯) 但 API 不再返回
  5) 追溯接口能看出 "本 wafer 累计 N 次扫描, 合并 N-1 次"

调用方: HSMS 接入、S14F1 接入 (合并逻辑完全一致)
"""
from typing import List, Tuple
from uuid import UUID

from .logging import get_logger
from .wafer_map import WaferMap, Defect

log = get_logger("wafer.dedupe")


def _next_seq(s, wafer_id) -> int:
    """取该 wafer 当前最大 scan_seq + 1; 若无则 1"""
    row = s.execute(
        "SELECT COALESCE(MAX(scan_seq), 0) FROM wafer_maps WHERE wafer_id=:w",
        {"w": str(wafer_id)},
    ).first()
    return (row[0] or 0) + 1


def _current_primary(s, wafer_id):
    """返回当前 primary wafer_map 完整行, 无则 None"""
    return s.execute(
        """SELECT id, scan_seq, defect_count, minio_path, source
           FROM wafer_maps
           WHERE wafer_id=:w AND is_primary=TRUE
           ORDER BY scan_seq DESC LIMIT 1""",
        {"w": str(wafer_id)},
    ).first()


def supersede_and_merge(
    s,
    wafer_id: UUID,
    new_blob: bytes,
    new_wm: WaferMap,
    new_minio_path: str,
    source: str,
) -> Tuple[str, dict]:
    """
    把新扫描的 wafer map 入库, 并按"同 wafer 多扫描"语义合并到主图.

    返回 (new_map_id, meta) 其中 meta 含:
        - scan_seq: 本次扫描序号
        - superseded_old_id: 被替代的旧 primary id (无则为 None)
        - merged_added: 从旧图合并新增的 defect 数
        - is_primary: 本张是否成为主图 (永远为 True)
        - total_wafer_maps: 本 wafer 累计 wafer_map 数 (含本次)
    """
    new_seq = _next_seq(s, wafer_id)
    old = _current_primary(s, wafer_id)

    # 1) 写新 wafer_map (is_primary=TRUE, scan_seq=new_seq)
    new_map_id = s.execute(
        """INSERT INTO wafer_maps(wafer_id, source, minio_path, width, height,
                                 defect_count, scan_seq, is_primary,
                                 merged_defect_count, merged_from_count)
           VALUES (:w, :src, :p, :wd, :h, :n, :seq, TRUE, :mdc, :mfc)
           RETURNING id""",
        {"w": str(wafer_id), "src": source, "p": new_minio_path,
         "wd": new_wm.width, "h": new_wm.height,
         "n": len(new_wm.defects), "seq": new_seq,
         "mdc": len(new_wm.defects), "mfc": 1 if old else 0},
    ).first()[0]

    # 2) 写本次扫描的 defect
    for d in new_wm.defects:
        s.execute(
            """INSERT INTO defects(wafer_map_id, x, y, class_code, size_um)
               VALUES (:m, :x, :y, :c, :s)""",
            {"m": str(new_map_id), "x": d.x, "y": d.y,
             "c": d.class_code, "s": d.size_um},
        )

    superseded_old_id = None
    merged_added = 0

    # 3) 若存在旧 primary, 合并 defects (去重 by (x,y,class_code)) + 标 superseded
    if old:
        old_id = old[0]
        superseded_old_id = str(old_id)
        # 收集新 defect 的 (x,y,class_code) 集合
        new_keys = {(d.x, d.y, d.class_code) for d in new_wm.defects}
        # 拉旧 defects
        old_defs = s.execute(
            "SELECT x, y, class_code, size_um FROM defects WHERE wafer_map_id=:m",
            {"m": str(old_id)},
        ).all()
        for x, y, c, sz in old_defs:
            if (x, y, c) in new_keys:
                continue
            s.execute(
                """INSERT INTO defects(wafer_map_id, x, y, class_code, size_um)
                   VALUES (:m, :x, :y, :c, :s)""",
                {"m": str(new_map_id), "x": x, "y": y, "c": c, "s": sz},
            )
            merged_added += 1
        # 更新主图 merged_defect_count
        s.execute(
            "UPDATE wafer_maps SET merged_defect_count = merged_defect_count + :a WHERE id=:m",
            {"a": merged_added, "m": str(new_map_id)},
        )
        # 旧图标 superseded_by
        s.execute(
            """UPDATE wafer_maps
               SET is_primary=FALSE, superseded_by=:n
               WHERE id=:o""",
            {"n": str(new_map_id), "o": str(old_id)},
        )
        # 旧图的 defect_clusters 保留 (审计可追溯) 但 API 不再消费

    # 4) 累计本 wafer 总 wafer_map 数
    n_total = s.execute(
        "SELECT COUNT(*) FROM wafer_maps WHERE wafer_id=:w",
        {"w": str(wafer_id)},
    ).first()[0]

    meta = {
        "wafer_map_id": str(new_map_id),
        "scan_seq": new_seq,
        "superseded_old_id": superseded_old_id,
        "merged_added": merged_added,
        "is_primary": True,
        "total_wafer_maps": n_total,
        "defect_count": len(new_wm.defects),
    }
    log.info(
        f"wafer={wafer_id} scan_seq={new_seq} primary={new_map_id} "
        f"superseded_old={superseded_old_id} merged_added={merged_added} "
        f"total_maps={n_total}"
    )
    return str(new_map_id), meta


def get_primary_meta(s, wafer_id) -> dict | None:
    """
    取当前 primary wafer_map 的元数据 + 本 wafer 累计 wafer_map 数
    给 API 层 (map.png / clusters / top-matches) 共用
    """
    row = s.execute(
        """SELECT wm.id, wm.scan_seq, wm.merged_from_count, wm.merged_defect_count,
                  wm.superseded_by, wm.minio_path, wm.width, wm.height, wm.source
           FROM wafer_maps wm
           WHERE wm.wafer_id=:w AND wm.is_primary=TRUE
           ORDER BY wm.scan_seq DESC LIMIT 1""",
        {"w": str(wafer_id)},
    ).first()
    if not row:
        return None
    n_total = s.execute(
        "SELECT COUNT(*) FROM wafer_maps WHERE wafer_id=:w",
        {"w": str(wafer_id)},
    ).first()[0]
    return {
        "wafer_map_id": str(row[0]),
        "scan_seq": row[1],
        "merged_from_count": row[2],
        "merged_defect_count": row[3],
        "superseded_by": str(row[4]) if row[4] else None,
        "minio_path": row[5],
        "width": row[6],
        "height": row[7],
        "source": row[8],
        "total_wafer_maps": n_total,
        "is_superseded_aggregate": row[2] > 0,  # 工程师可见: 本图是合并产物
    }
