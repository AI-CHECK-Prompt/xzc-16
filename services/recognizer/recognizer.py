"""
识别服务 (异步 worker):
- 轮询 defect_clusters 表为空 的 wafer_map
- 读出 defects, 用 DBSCAN 聚类 + 规则分类 (Ring/Cluster/Edge/Line/Scratch/Random)
- 提取特征向量, 与 cluster_samples 做 Top-N 相似度比对
- 全部写回主库
- 人工修正回流时, 写新样本到 cluster_samples, 后续比对自动用上
"""
import os
import time
from collections import defaultdict
import numpy as np
from sklearn.cluster import DBSCAN

from wafer_common.db import session_scope
from wafer_common.logging import get_logger
from wafer_common.features import defect_features, similarity

log = get_logger("recognizer.main")

POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "2.0"))
TOP_N = int(os.getenv("TOP_N", "3"))


def _classify_cluster(points, w, h) -> tuple[str, float, dict]:
    """
    规则引擎: 几何特征判定模式
    返回 (pattern, score, bbox)
    """
    n = len(points)
    if n < 3:
        return "Random", 0.5, {"x": 0, "y": 0, "w": 0, "h": 0}
    pts = np.array(points, dtype=float)
    xs, ys = pts[:, 0], pts[:, 1]
    bbox = {
        "x": int(xs.min()), "y": int(ys.min()),
        "w": int(xs.max() - xs.min()), "h": int(ys.max() - ys.min()),
    }
    # 归一到 0..1
    nx, ny = xs / max(1, w), ys / max(1, h)
    # 中心
    cx, cy = nx.mean(), ny.mean()
    # 距中心距离
    r = np.sqrt((nx - cx) ** 2 + (ny - cy) ** 2)
    r_mean = r.mean(); r_std = r.std()
    # 长宽比
    bw, bh = bbox["w"] + 1, bbox["h"] + 1
    aspect = max(bw, bh) / min(bw, bh)
    # 是否贴边(任一方向距边 < 5%)
    on_edge = (nx.min() < 0.05 or nx.max() > 0.95 or ny.min() < 0.05 or ny.max() > 0.95)

    # 判定
    if on_edge and r_mean < 0.25:
        return "Edge", 0.78, bbox
    if aspect > 6 and r_mean < 0.45:
        return "Line", 0.82, bbox
    if aspect > 6:
        return "Scratch", 0.75, bbox
    # 环形: 中心稀疏 + 外围密集
    inner = (r < r_mean * 0.6).sum()
    outer = (r >= r_mean * 0.6).sum()
    if outer > 3 * max(1, inner) and r_mean > 0.2:
        return "Ring", 0.80, bbox
    if r_mean < 0.2 and n >= 10:
        return "Cluster", 0.85, bbox
    if r_mean > 0.4 and n >= 30:
        return "Ring", 0.65, bbox
    return "Random", 0.55, bbox


def _seed_samples():
    """启动时如果样本库为空, 灌几条工程经验样本"""
    with session_scope() as s:
        cnt = s.execute("SELECT COUNT(*) FROM cluster_samples").first()[0]
        if cnt > 0:
            return
        log.info("seeding initial cluster samples")
        # 构造几类典型模式
        import math
        seeds = []
        # Ring
        hist = [0] * 256
        for ang in range(0, 360, 5):
            rad = math.radians(ang)
            gx = int(8 + 5 * math.cos(rad)); gy = int(8 + 5 * math.sin(rad))
            hist[gy * 16 + gx] += 1
        seeds.append(("Ring", hist, "etch chamber ring contamination"))
        # Cluster
        hist = [0] * 256
        for _ in range(50):
            hist[7 * 16 + 7] += 1
        seeds.append(("Cluster", hist, "CMP slurry particle cluster"))
        # Edge
        hist = [0] * 256
        for x in range(0, 16):
            hist[x] += 2; hist[15 * 16 + x] += 2
        seeds.append(("Edge", hist, "edge bead contamination"))
        # Line
        hist = [0] * 256
        for x in range(0, 16):
            hist[8 * 16 + x] += 2
        seeds.append(("Line", hist, "scrubber line scratch"))
        # Scratch
        hist = [0] * 256
        for x in range(0, 16):
            hist[4 * 16 + x] += 1
            hist[10 * 16 + x] += 1
        seeds.append(("Scratch", hist, "handling scratch"))
        # Random
        hist = [1] * 256
        seeds.append(("Random", hist, "background noise"))
        for p, h, lbl in seeds:
            s.execute(
                "INSERT INTO cluster_samples(pattern, feature_vec, label) VALUES (:p, CAST(:fv AS JSONB), :l)",
                {"p": p, "fv": str({"hist": h, "n": sum(h), "cx": 0.5, "cy": 0.5, "var": 0.1, "nn_dist": 5.0}), "l": lbl},
            )
        log.info(f"seeded {len(seeds)} samples")


def _process_one(map_id: str):
    with session_scope() as s:
        # 已有 cluster? 跳过
        exist = s.execute(
            "SELECT COUNT(*) FROM defect_clusters WHERE wafer_map_id=:m", {"m": map_id}
        ).first()[0]
        if exist:
            return False
        rows = s.execute(
            "SELECT x, y, class_code, size_um FROM defects WHERE wafer_map_id=:m ORDER BY id",
            {"m": map_id},
        ).all()
        meta = s.execute(
            "SELECT wafer_id, width, height FROM wafer_maps WHERE id=:m", {"m": map_id}
        ).first()
        if not meta or not rows:
            return False
        wafer_id, w, h = meta[0], meta[1], meta[2]
        points = [(r[0], r[1]) for r in rows]
        if not points:
            return False

        # DBSCAN 聚类
        pts = np.array(points, dtype=float)
        # 邻域半径: 图像宽度的 2%
        eps = max(3.0, w * 0.02)
        labels = DBSCAN(eps=eps, min_samples=3).fit_predict(pts)
        clusters = defaultdict(list)
        for i, lab in enumerate(labels):
            clusters[int(lab)].append(points[i])

        # 写库
        idx = 0
        for lab, ps in clusters.items():
            if lab < 0:
                # 噪声点也作为 Random 聚类
                if len(ps) < 2:
                    continue
            pattern, score, bbox = _classify_cluster(ps, w, h)
            idx += 1
            cid = s.execute(
                """INSERT INTO defect_clusters(wafer_map_id, cluster_idx, pattern, score, defect_count,
                                              bbox_x, bbox_y, bbox_w, bbox_h)
                   VALUES (:m, :i, :p, :sc, :n, :bx, :by, :bw, :bh) RETURNING id""",
                {"m": map_id, "i": idx, "p": pattern, "sc": score, "n": len(ps),
                 "bx": bbox["x"], "by": bbox["y"], "bw": bbox["w"], "bh": bbox["h"]},
            ).first()[0]
            # 特征 + Top-N
            fv = defect_features(ps, w, h)
            samples = s.execute("SELECT id, feature_vec, label FROM cluster_samples").all()
            scored = []
            for sid, fv_json, lbl in samples:
                sim = similarity(fv, fv_json)
                scored.append((sim, sid, lbl))
            scored.sort(reverse=True)
            for rank, (sim, sid, lbl) in enumerate(scored[:TOP_N], 1):
                s.execute(
                    "INSERT INTO cluster_matches(cluster_id, sample_id, similarity, rank) VALUES (:c, :s, :sim, :r)",
                    {"c": str(cid), "s": str(sid), "sim": round(float(sim), 3), "r": rank},
                )
        log.info(f"recognizer processed wafer_map={map_id} -> {idx} clusters")
        return True


def main():
    _seed_samples()
    log.info("recognizer started")
    while True:
        try:
            with session_scope() as s:
                # 2026-07-20: 只处理主图 (is_primary=TRUE). 已被 superseded 的 wafer_map
                # 的 defects 已经被合并到新主图, 不需要再单独聚类, 节省资源.
                rows = s.execute(
                    """SELECT wm.id FROM wafer_maps wm
                       LEFT JOIN defect_clusters c ON c.wafer_map_id = wm.id
                       WHERE c.id IS NULL AND wm.is_primary=TRUE
                       ORDER BY wm.created_at DESC LIMIT 5"""
                ).all()
            for (mid,) in rows:
                _process_one(str(mid))
        except Exception as e:
            log.error(f"recognizer loop error: {e}")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
