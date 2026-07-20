"""
坐标归一化 + 缺陷分类码映射 + 特征提取
按工艺工程师口径: 同一种缺陷在不同设备上报的坐标原点/分辨率可能不同, 归一到 (0..1) 后才能聚类
"""
import math
from typing import List, Tuple


# KLA / Hitachi 常见缺陷分类码 → 内部标准名
# 来源: 各厂家公开手册 + 厂内工程师经验, 简化版
CLASS_CODE_MAP = {
    0: ("PARTICLE",  "颗粒污染"),
    1: ("SCRATCH",   "划伤"),
    2: ("CRACK",     "裂纹"),
    3: ("PATTERN",   "图形缺陷"),
    4: ("VIA_OPEN",  "通孔未开"),
    5: ("VIA_SHORT", "通孔短路"),
    6: ("RESIDUE",   "残留物"),
    7: ("CORROSION", "腐蚀"),
    8: ("EDGE",      "边缘缺陷"),
    9: ("OTHER",     "其他"),
}


def class_code_map(code: int) -> str:
    return CLASS_CODE_MAP.get(code, CLASS_CODE_MAP[9])[0]


def normalize_coordinates(x: int, y: int, width: int, height: int) -> Tuple[float, float]:
    """把不同设备原始坐标归一到 [0, 1]"""
    if width <= 0 or height <= 0:
        return 0.0, 0.0
    return x / width, y / height


def defect_features(points: List[Tuple[int, int]], width: int, height: int) -> dict:
    """
    给一张 wafer map 的所有缺陷点提取特征向量, 用于相似度比对
    特征: 16x16 空间直方图(密度分布) + 几何描述(总数/质心/方差/最近邻平均距离)
    """
    n = len(points)
    if n == 0:
        return {"hist": [0] * 256, "n": 0, "cx": 0.5, "cy": 0.5, "var": 0.0, "nn_dist": 0.0}

    # 16x16 网格 → 256 维
    hist = [0] * 256
    sx, sy = 0.0, 0.0
    for x, y in points:
        gx = min(15, max(0, int(x / max(1, width) * 16)))
        gy = min(15, max(0, int(y / max(1, height) * 16)))
        hist[gy * 16 + gx] += 1
        sx += x / max(1, width)
        sy += y / max(1, height)
    cx, cy = sx / n, sy / n

    var = sum(((x / width - cx) ** 2 + (y / height - cy) ** 2) for x, y in points) / n

    # 最近邻平均距离(只算前 200 个避免 O(n^2) 卡死)
    sample = points[:200]
    nn = []
    for i, (x1, y1) in enumerate(sample):
        best = float("inf")
        for j, (x2, y2) in enumerate(sample):
            if i == j:
                continue
            d = math.hypot(x1 - x2, y1 - y2)
            if d < best:
                best = d
        if best != float("inf"):
            nn.append(best)
    nn_avg = sum(nn) / len(nn) if nn else 0.0

    return {
        "hist": hist,
        "n": n,
        "cx": round(cx, 4),
        "cy": round(cy, 4),
        "var": round(var, 6),
        "nn_dist": round(nn_avg, 2),
    }


def similarity(a: dict, b: dict) -> float:
    """直方图余弦相似度"""
    ha, hb = a.get("hist", []), b.get("hist", [])
    if len(ha) != len(hb) or not ha:
        return 0.0
    dot = sum(x * y for x, y in zip(ha, hb))
    na = math.sqrt(sum(x * x for x in ha))
    nb = math.sqrt(sum(x * x for x in hb))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)
