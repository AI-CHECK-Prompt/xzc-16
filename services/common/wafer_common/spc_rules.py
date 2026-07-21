"""Westgard 规则引擎

支持的规则:
  1-3s: 1 点超出 ±3σ
  2-2s: 连续 2 点同侧超出 ±2σ
  R-4s: 相邻 2 点极差 ≥ 4σ
  4-1s: 连续 4 点同侧超出 ±1σ
  10-x: 连续 10 点落在均值同侧

设计: 使用参考基线 (baseline_mean, baseline_std) 而非当前窗口的统计量,
避免单点越限被自身拉高方差导致漏判(生产实践)。
"""
from __future__ import annotations
import math
from typing import Optional

_RULE_SEVERITY = {
    "1-3s": "P2", "R-4s": "P2",
    "2-2s": "P3", "4-1s": "P3", "10-x": "P3",
}


def _window_mean_std(xs: list[float]) -> tuple[float, float]:
    n = len(xs)
    if n < 2:
        return (xs[0] if n else 0.0, 0.0)
    m = sum(xs) / n
    v = sum((x - m) ** 2 for x in xs) / (n - 1)
    return (m, math.sqrt(v) if v > 0 else 0.0)


def check_rules(series: list[float], enabled: list[str],
                baseline_mean: Optional[float] = None,
                baseline_std: Optional[float] = None) -> list[dict]:
    """对时间序列末尾做 Westgard 规则判定.

    baseline_mean/std: 参考基线(生产中为过去 in-control 窗口); 若未提供,
    则用 series 自身的均值/标准差, 适合无参考的快速判定.
    """
    if not series:
        return []
    if baseline_mean is None or baseline_std is None:
        baseline_mean, baseline_std = _window_mean_std(series)
    if baseline_std is None or baseline_std <= 0:
        return []
    mean, std = baseline_mean, baseline_std
    alerts: list[dict] = []
    last = series[-1]
    enabled_set = set(enabled)
    last_idx = len(series) - 1

    if "1-3s" in enabled_set and abs(last - mean) > 3 * std:
        alerts.append({
            "rule_code": "1-3s",
            "message": f"点 {last:.4g} 越 ±3σ (mean={mean:.4g}, std={std:.4g})",
            "severity": _RULE_SEVERITY["1-3s"],
            "index": last_idx,
        })

    if "2-2s" in enabled_set and len(series) >= 2:
        a, b = series[-2], series[-1]
        if (a - mean) > 2 * std and (b - mean) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 +2σ",
                           "severity": _RULE_SEVERITY["2-2s"], "index": last_idx})
        elif (mean - a) > 2 * std and (mean - b) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 -2σ",
                           "severity": _RULE_SEVERITY["2-2s"], "index": last_idx})

    if "4-1s" in enabled_set and len(series) >= 4:
        window = series[-4:]
        if all((x - mean) > std for x in window):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 +1σ",
                           "severity": _RULE_SEVERITY["4-1s"], "index": last_idx})
        elif all((mean - x) > std for x in window):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 -1σ",
                           "severity": _RULE_SEVERITY["4-1s"], "index": last_idx})

    if "10-x" in enabled_set and len(series) >= 10:
        window = series[-10:]
        if all(x > mean for x in window):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点在均值上方",
                           "severity": _RULE_SEVERITY["10-x"], "index": last_idx})
        elif all(x < mean for x in window):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点在均值下方",
                           "severity": _RULE_SEVERITY["10-x"], "index": last_idx})

    if "R-4s" in enabled_set and len(series) >= 2:
        if abs(series[-1] - series[-2]) > 4 * std:
            alerts.append({
                "rule_code": "R-4s",
                "message": f"相邻 2 点跨度 {abs(series[-1] - series[-2]):.4g} > 4σ",
                "severity": _RULE_SEVERITY["R-4s"],
                "index": last_idx,
            })

    return alerts
