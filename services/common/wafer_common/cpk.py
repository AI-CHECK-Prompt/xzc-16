"""Cpk 指标计算工具"""
from __future__ import annotations
import math
from typing import Optional


def compute_cpk(values: list[float], usl: float, lsl: float, target: Optional[float] = None) -> dict:
    """计算 Cp / Cpk / Cpkm

    - Cp  = (USL - LSL) / (6 * std)
    - Cpk = min(USL-mean, mean-LSL) / (3 * std)
    - Cpkm = Cpk * (1 - |mean - Target| / ((USL - LSL) / 2))
    """
    n = len(values)
    if n < 2:
        return {"mean": float(values[0]) if n else 0.0, "std": 0.0, "n": n,
                "cp": 0.0, "cpk": 0.0, "cpkm": 0.0}
    mean = sum(values) / n
    var = sum((x - mean) ** 2 for x in values) / (n - 1)
    std = math.sqrt(var) if var > 0 else 0.0
    if std == 0:
        cp = cpk = cpkm = 999.0 if (lsl <= mean <= usl) else 0.0
        return {"mean": mean, "std": 0.0, "n": n, "cp": cp, "cpk": cpk, "cpkm": cpkm}
    cp = (usl - lsl) / (6 * std)
    cpu = (usl - mean) / (3 * std)
    cpl = (mean - lsl) / (3 * std)
    cpk = min(cpu, cpl)
    if target is not None:
        cpkm = cpk * (1 - abs(mean - target) / ((usl - lsl) / 2))
    else:
        cpkm = cpk
    return {"mean": mean, "std": std, "n": n, "cp": cp, "cpk": cpk, "cpkm": cpkm}
