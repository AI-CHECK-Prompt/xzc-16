"""
Wafer Map 去重合并 (2026-07-20 修复 + 2026-07-21 像素级邻域去重):
- 同一 wafer 被多次扫描是常态 (连续班次/设备重传/补扫)
- 旧实现: API 用 ORDER BY created_at DESC LIMIT 1 静默丢旧图, 导致
  (1) 旧 defect 点的聚类被丢弃, 良率归因按多事件处理同 wafer
  (2) Top-N 比对也只跑主图, 历史 defect 模式对比缺失
  (3) 工程师在 trace 里看到多张图但聚类/匹配只取一张, 无任何提示
- 新策略:
  1) 每张 wafer 只允许一张 is_primary=TRUE 的 wafer_map 参与聚类/匹配/像素图
  2) 出现新扫描时: 旧 primary 标记 superseded_by=新图, 新图 is_primary=TRUE
  3) 旧图的 defects 去重合并到新 primary (按 像素级邻域 去重, 保留新点)
  4) 旧图的 defect_clusters 仍保留 (审计可追溯) 但 API 不再返回
  5) 追溯接口能看出 "本 wafer 累计 N 次扫描, 合并 N-1 次"

像素级去重 (2026-07-21 修复):
- 不同光源/不同焦距/不同次扫描对同 wafer 重新扫描时, 同一物理缺陷的
  像素坐标常有 ±1~2 pixel 配准误差. 严格 (x, y, class_code) 等值会
  把 (100, 200) 与 (101, 201) 视为两个不同缺陷, 导致:
    (1) merged_defect_count 偏多 10%~20%
    (2) 同一类物理缺陷被拆为多个 cluster
    (3) MRR 良率系统性低于 MES 实际良率
- 新去重: Chebyshev 距离 <= PIXEL_TOLERANCE 且 class_code 相同, 视为同
  物理缺陷. 旧点被丢弃 (保留新扫描的点, 因为新点表示最新一次光学状态).

调用方: HSMS 接入、S14F1 接入 (合并逻辑完全一致)
"""
from __future__ import annotations
from typing import List, Tuple
from uuid import UUID

from .logging import get_logger
from .wafer_map import WaferMap, Defect

log = get_logger("wafer.dedupe")

# 像素级邻域去重容差 (Chebyshev 距离, 即 max(|dx|, |dy|) <= TOL)
# 取 1: 覆盖 ±1 pixel 配准误差; 留 ±2 偏移不被合并 (避免误吞独立缺陷)
PIXEL_TOLERANCE = 1
DEDUPE_STRATEGY = f"pixel_tolerance={PIXEL_TOLERANCE}:chebyshev"


def _next_seq(s, wafer_id) -> int:
    """取该 wafer 当前最大 scan_seq + 1; 若无则 1"""
    row = s.execute(
        "SELECT COALESCE(MAX(scan_seq), 0) FROM wafer_maps WHERE wafer_id=:w",
        {"w": str(wafer_id)},
    ).first()
    return (row[0] or 0) + 1


def _is_neighbor(ax: int, ay: int, bx: int, by: int, tol: int = PIXEL_TOLERANCE) -> bool:
    """Chebyshev 邻域: max(|dx|, |dy|) <= tol 即视为同一物理缺陷位置"""
    return max(abs(ax - bx), abs(ay - by)) <= tol


def _merge_old_defects_into_new(new_defects, old_defects) -> int:
    """
    把旧图的 defects 合并到新 defects:
    - 若旧点与任一未消耗的新点 Chebyshev 距离 <= PIXEL_TOLERANCE 且 class_code
      相同, 视为同物理缺陷, 丢弃旧点 (保留新点)
    - 否则视为新独立缺陷, 计入 merged_added
    返回 merged_added (即真正新增到主图的旧点数)
    """
    consumed = [False] * len(new_defects)
    merged_added = 0
    for ox, oy, oc, _osize in old_defects:
        matched = False
        for i, nd in enumerate(new_defects):
            if consumed[i]:
                continue
            if nd.class_code != oc:
                continue
            if _is_neighbor(nd.x, nd.y, ox, oy):
                consumed[i] = True
                matched = True
                break
        if not matched:
            merged_added += 1
    return merged_added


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
                                 merged_defect_count, merged_from_count,
                                 dedupe_note)
           VALUES (:w, :src, :p, :wd, :h, :n, :seq, TRUE, :mdc, :mfc, :note)
           RETURNING id""",
        {"w": str(wafer_id), "src": source, "p": new_minio_path,
         "wd": new_wm.width, "h": new_wm.height,
         "n": len(new_wm.defects), "seq": new_seq,
         "mdc": len(new_wm.defects), "mfc": 1 if old else 0,
         "note": DEDUPE_STRATEGY},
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

    # 3) 若存在旧 primary, 按像素级邻域合并 defects + 标 superseded
    if old:
        old_id = old[0]
        superseded_old_id = str(old_id)
        # 拉旧 defects (x, y, class_code, size_um)
        old_defs = s.execute(
            "SELECT x, y, class_code, size_um FROM defects WHERE wafer_map_id=:m",
            {"m": str(old_id)},
        ).all()
        # 按 (Chebyshev 距离 <= PIXEL_TOLERANCE) & 同 class_code 配对
        # 配上的旧点被丢弃 (同物理缺陷, 保留新点), 未配上的旧点继续写入主图
        consumed = [False] * len(new_wm.defects)
        for x, y, c, sz in old_defs:
            matched = False
            for i, nd in enumerate(new_wm.defects):
                if consumed[i]:
                    continue
                if nd.class_code != c:
                    continue
                if _is_neighbor(nd.x, nd.y, x, y):
                    consumed[i] = True
                    matched = True
                    break
            if matched:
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
