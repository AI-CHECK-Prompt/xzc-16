"""绕过 wafer_common/__init__.py (含 3.10+ 语法), 用 importlib 模拟包上下文
以兼容 wafer_dedupe 内的相对 import (from .logging, from .wafer_map).
"""
import importlib.util
import sys
import types
import pathlib

_pkg_dir = pathlib.Path(__file__).resolve().parent.parent
_pkg_name = "wafer_common_test_pkg"

# 1) 注入一个伪包: 把 _pkg_dir 下的子模块当作 _pkg_name.* 加载
if _pkg_name not in sys.modules:
    fake_pkg = types.ModuleType(_pkg_name)
    fake_pkg.__path__ = [str(_pkg_dir)]
    sys.modules[_pkg_name] = fake_pkg

# 2) 加载 wafer_map (Defect dataclass) + wafer_dedupe 作为子模块
for mod_name, file_name in [("wafer_map", "wafer_map.py"), ("wafer_dedupe", "wafer_dedupe.py")]:
    spec = importlib.util.spec_from_file_location(
        f"{_pkg_name}.{mod_name}", _pkg_dir / file_name,
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{_pkg_name}.{mod_name}"] = mod
    spec.loader.exec_module(mod)

_dedupe = sys.modules[f"{_pkg_name}.wafer_dedupe"]
_wmap = sys.modules[f"{_pkg_name}.wafer_map"]

_is_neighbor = _dedupe._is_neighbor
_merge_old_defects_into_new = _dedupe._merge_old_defects_into_new
PIXEL_TOLERANCE = _dedupe.PIXEL_TOLERANCE
DEDUPE_STRATEGY = _dedupe.DEDUPE_STRATEGY
Defect = _wmap.Defect


# === 邻域判定 (Chebyshev 距离) ===

def test_is_neighbor_same_point():
    assert _is_neighbor(100, 200, 100, 200) is True


def test_is_neighbor_one_pixel():
    """±1 pixel 配准误差, 视为同物理缺陷"""
    assert _is_neighbor(100, 200, 101, 200) is True
    assert _is_neighbor(100, 200, 100, 201) is True
    assert _is_neighbor(100, 200, 101, 201) is True
    assert _is_neighbor(100, 200, 99, 200) is True
    assert _is_neighbor(100, 200, 99, 199) is True


def test_is_neighbor_two_pixel_outside():
    """±2 pixel 已超出 PIXEL_TOLERANCE=1 的 3x3 邻域, 不再合并
    (避免误吞相邻 2 pixel 的独立缺陷)"""
    assert _is_neighbor(100, 200, 102, 200) is False
    assert _is_neighbor(100, 200, 100, 202) is False
    assert _is_neighbor(100, 200, 102, 202) is False


def test_is_neighbor_custom_tol():
    """容差可调 (tolerance=2 时覆盖 ±2 pixel)"""
    assert _is_neighbor(100, 200, 102, 200, tol=2) is True
    assert _is_neighbor(100, 200, 103, 200, tol=2) is False


# === 旧→新合并 (核心逻辑) ===

def test_merge_no_overlap():
    """新图与旧图无位置重叠 -> 旧图全部并入 (merged_added = len(old))"""
    new = [Defect(10, 10, 1, 1.0), Defect(20, 20, 1, 1.0)]
    old = [(100, 100, 1, 1.0), (200, 200, 1, 1.0)]
    assert _merge_old_defects_into_new(new, old) == 2


def test_merge_within_one_pixel_dedup():
    """旧点 (100, 100) 与新点 (101, 101) 视为同物理缺陷 -> 旧点被丢弃"""
    new = [Defect(101, 101, 5, 1.0)]
    old = [(100, 100, 5, 1.0)]
    assert _merge_old_defects_into_new(new, old) == 0


def test_merge_different_class_code_kept():
    """即使坐标接近, class_code 不同视为独立缺陷 (旧点保留)"""
    new = [Defect(101, 101, 5, 1.0)]
    old = [(100, 100, 6, 1.0)]
    assert _merge_old_defects_into_new(new, old) == 1


def test_merge_two_pixel_kept():
    """±2 pixel 偏移不合并, 旧点保留 (避免误吞独立缺陷)"""
    new = [Defect(100, 100, 5, 1.0)]
    old = [(102, 100, 5, 1.0)]
    assert _merge_old_defects_into_new(new, old) == 1


def test_merge_one_to_one_consumed():
    """多个新点只能各消耗一个旧点 (一对一消费)"""
    new = [
        Defect(100, 100, 5, 1.0),
        Defect(200, 200, 5, 1.0),
    ]
    old = [
        (100, 100, 5, 1.0),  # 匹配 new[0]
        (101, 101, 5, 1.0),  # 也在 new[0] 的邻域内, 但 new[0] 已被消耗 -> 旧点保留
        (200, 200, 5, 1.0),  # 匹配 new[1]
    ]
    assert _merge_old_defects_into_new(new, old) == 1


def test_merge_high_frequency_wafer_scenario():
    """模拟用户场景: 100 个缺陷, 全部 +1 pixel 偏移 -> 全部视为同物理缺陷"""
    new = [Defect(x, x, 1, 1.0) for x in range(0, 100)]
    old = [(d.x + 1, d.y + 1, 1, 1.0) for d in new]
    assert _merge_old_defects_into_new(new, old) == 0


# === 策略常量 ===

def test_dedupe_strategy_recorded():
    """dedupe_note 写到 DB 时使用的策略字符串, 工程师可在 wafer_maps 看到"""
    assert PIXEL_TOLERANCE == 1
    assert DEDUPE_STRATEGY == "pixel_tolerance=1:chebyshev"
