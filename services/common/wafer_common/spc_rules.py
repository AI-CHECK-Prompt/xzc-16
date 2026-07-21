"""Westgard 规则引擎

支持的规则:
  1-3s: 1 点超出 ±3σ
  2-2s: 连续 2 点同侧超出 ±2σ
  R-4s: 相邻 2 点极差 ≥ 4σ
  4-1s: 连续 4 点同侧超出 ±1σ
  10-x: 连续 10 点落在均值同侧

设计: 使用参考基线 (baseline_mean, baseline_std) 而非当前窗口的统计量,
避免单点越限被自身拉高方差导致漏判(生产实践)。

连续 N 点类规则 (R-4s / 2-2s / 4-1s / 10-x) 同时要求窗口内相邻采样间隔 ≤ max_gap_s,
避免产线维护 / 换班 / 温控器离线等场景下"小时级跨度"被误判为正常 1Hz 采样的"瞬时
极差", 触发伪报警; 该问题曾导致 R-4s 在 02:00-03:00 换班窗口出现明显"换班峰"
(详见 2026-07-21 SPC 复盘). 1-3s 是单点规则, 不受采样间隔影响.
"""
from __future__ import annotations
import math
from datetime import datetime
from typing import Optional, Sequence, Union

_RULE_SEVERITY = {
    "1-3s": "P2", "R-4s": "P2",
    "2-2s": "P3", "4-1s": "P3", "10-x": "P3",
}

# 默认采样间隔门控: 1Hz 采样下正常 gap ~1s, 5min 足以覆盖正常批次停顿, 又能
# 拦下小时级换班/维护 gap. 仍可通过 check_rules(..., max_gap_s=...) 覆盖.
DEFAULT_MAX_GAP_S = 300.0

_Ts = Union[datetime, float, int]


def _to_seconds(ts: _Ts, prev: _Ts) -> Optional[float]:
    """统一换算相邻时间差为秒; 无法解析返回 None (调用方按"无时间戳"处理)."""
    try:
        if isinstance(ts, datetime) and isinstance(prev, datetime):
            return (ts - prev).total_seconds()
        if isinstance(ts, datetime) and not isinstance(prev, datetime):
            return (ts.timestamp() - float(prev))
        if not isinstance(ts, datetime) and isinstance(prev, datetime):
            return (float(ts) - prev.timestamp())
        return float(ts) - float(prev)
    except Exception:
        return None


def _window_gaps_ok(timestamps: Sequence[_Ts], n: int, max_gap_s: float) -> bool:
    """检查 series 末 n 个点相邻间隔是否都 ≤ max_gap_s. 时间戳缺失返回 True (兼容)."""
    if timestamps is None or len(timestamps) < 2:
        return True
    if len(timestamps) < n:
        # 时间戳序列与 series 等长, 末 n 点对应 timestamps[-n:]
        return True
    for i in range(len(timestamps) - n + 1, len(timestamps)):
        gap = _to_seconds(timestamps[i], timestamps[i - 1])
        if gap is None or gap < 0 or gap > max_gap_s:
            return False
    return True


def _window_mean_std(xs: list[float]) -> tuple[float, float]:
    n = len(xs)
    if n < 2:
        return (xs[0] if n else 0.0, 0.0)
    m = sum(xs) / n
    v = sum((x - m) ** 2 for x in xs) / (n - 1)
    return (m, math.sqrt(v) if v > 0 else 0.0)


def check_rules(series: list[float], enabled: list[str],
                baseline_mean: Optional[float] = None,
                baseline_std: Optional[float] = None,
                timestamps: Optional[Sequence[_Ts]] = None,
                max_gap_s: float = DEFAULT_MAX_GAP_S) -> list[dict]:
    """对时间序列末尾做 Westgard 规则判定.

    baseline_mean/std: 参考基线(生产中为过去 in-control 窗口); 若未提供,
    则用 series 自身的均值/标准差, 适合无参考的快速判定.

    timestamps: 与 series 等长的采样时间戳 (datetime 或 epoch 秒);
        传入后, R-4s / 2-2s / 4-1s / 10-x 会在窗口内任一相邻间隔 > max_gap_s 时
        抑制告警, 避免换班/维护等长 gap 引发的伪报警. 缺省 / 长度不足 2 时不做
        间隔校验, 保持历史行为.

    max_gap_s: 连续点规则允许的最大相邻采样间隔 (秒), 默认 300s.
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
    gap_guard = bool(timestamps) and len(timestamps) >= 2

    if "1-3s" in enabled_set and abs(last - mean) > 3 * std:
        alerts.append({
            "rule_code": "1-3s",
            "message": f"点 {last:.4g} 越 ±3σ (mean={mean:.4g}, std={std:.4g})",
            "severity": _RULE_SEVERITY["1-3s"],
            "index": last_idx,
        })

    if "2-2s" in enabled_set and len(series) >= 2 and \
            (not gap_guard or _window_gaps_ok(timestamps, 2, max_gap_s)):
        a, b = series[-2], series[-1]
        if (a - mean) > 2 * std and (b - mean) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 +2σ",
                           "severity": _RULE_SEVERITY["2-2s"], "index": last_idx})
        elif (mean - a) > 2 * std and (mean - b) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 -2σ",
                           "severity": _RULE_SEVERITY["2-2s"], "index": last_idx})

    if "4-1s" in enabled_set and len(series) >= 4 and \
            (not gap_guard or _window_gaps_ok(timestamps, 4, max_gap_s)):
        window = series[-4:]
        if all((x - mean) > std for x in window):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 +1σ",
                           "severity": _RULE_SEVERITY["4-1s"], "index": last_idx})
        elif all((mean - x) > std for x in window):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 -1σ",
                           "severity": _RULE_SEVERITY["4-1s"], "index": last_idx})

    if "10-x" in enabled_set and len(series) >= 10 and \
            (not gap_guard or _window_gaps_ok(timestamps, 10, max_gap_s)):
        window = series[-10:]
        if all(x > mean for x in window):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点在均值上方",
                           "severity": _RULE_SEVERITY["10-x"], "index": last_idx})
        elif all(x < mean for x in window):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点在均值下方",
                           "severity": _RULE_SEVERITY["10-x"], "index": last_idx})

    if "R-4s" in enabled_set and len(series) >= 2 and \
            (not gap_guard or _window_gaps_ok(timestamps, 2, max_gap_s)):
        if abs(series[-1] - series[-2]) > 4 * std:
            gap_note = ""
            if gap_guard:
                g = _to_seconds(timestamps[-1], timestamps[-2])
                if g is not None:
                    gap_note = f", gap={g:.0f}s"
            alerts.append({
                "rule_code": "R-4s",
                "message": f"相邻 2 点跨度 {abs(series[-1] - series[-2]):.4g} > 4σ{gap_note}",
                "severity": _RULE_SEVERITY["R-4s"],
                "index": last_idx,
            })

    return alerts
