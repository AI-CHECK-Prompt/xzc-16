"""
Wafer Map 编码/解码:
- 物理扫描设备原始位图为 1bit/pixel(有/无缺陷) + 缺陷区域小图
- 这里用一种紧凑的"运行长度 + 缺陷点列表"格式: header + 压缩点集
- header(32B): magic(4) | version(2) | width(4) | height(4) | defect_count(4) | reserved(14)
- 之后每个缺陷: x(2) | y(2) | class_code(1) | size_um(2) = 7B
- 2-8MB / 片内 容许范围
"""
import struct
from dataclasses import dataclass
from typing import List, Tuple

MAGIC = b"WMAP"
VERSION = 1
HEADER_FMT = ">4sHIII14s"  # 大端, 对齐


@dataclass
class Defect:
    x: int
    y: int
    class_code: int
    size_um: float


@dataclass
class WaferMap:
    width: int
    height: int
    defects: List[Defect]

    def encode(self) -> bytes:
        body = b"".join(
            struct.pack(">HHBf", d.x, d.y, d.class_code, d.size_um) for d in self.defects
        )
        header = struct.pack(HEADER_FMT, MAGIC, VERSION, self.width, self.height, len(self.defects), b"\x00" * 14)
        return header + body

    @staticmethod
    def decode(blob: bytes) -> "WaferMap":
        magic, ver, w, h, n, _ = struct.unpack(HEADER_FMT, blob[:32])
        assert magic == MAGIC, f"bad magic: {magic!r}"
        defects = []
        off = 32
        for _ in range(n):
            x, y, c, s = struct.unpack(">HHBf", blob[off:off + 9])
            defects.append(Defect(x, y, c, s))
            off += 9
        return WaferMap(width=w, height=h, defects=defects)


def decode_wafer_map(blob: bytes) -> WaferMap:
    return WaferMap.decode(blob)
