"""
S14F1 文件投递仿真器:
- 把 WaferMap 编码 + 元数据头 写到 /share/<lot>_<wafer>.s14f1
- 文件名约定: <lot_no>_<wafer_no>_<timestamp>.s14f1
- ingestor 端 inotify/轮询 + 文件名解析即可
"""
import os
import time
import struct
import random
from datetime import datetime

from wafer_common.wafer_map import WaferMap, Defect
from wafer_common.logging import get_logger

log = get_logger("sim.s14f1")

OUT_DIR = os.getenv("S14F1_OUT", "/share")


def gen_random_wafer(idx: int) -> WaferMap:
    w, h = 300, 300
    n = random.randint(15, 60)
    return WaferMap(
        width=w, height=h,
        defects=[Defect(random.randint(0, w), random.randint(0, h),
                         random.randint(0, 9), random.uniform(0.1, 1.5))
                  for _ in range(n)],
    )


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    log.info(f"S14F1 simulator writing to {OUT_DIR}")
    lot_no = f"LOT{datetime.now():%Y%m%d%H%M%S}"
    while True:
        for w in range(1, 4):
            wm = gen_random_wafer(w)
            fn = f"{lot_no}_{w:02d}_{int(time.time())}.s14f1"
            path = os.path.join(OUT_DIR, fn)
            # 元数据: tenant(8) + lot(16) + wafer_no(2) + w(4) + h(4)
            meta = b"demo\x00\x00\x00\x00"
            meta += lot_no.encode().ljust(16, b"\x00")[:16]
            meta += struct.pack(">HII", w, wm.width, wm.height)
            with open(path, "wb") as f:
                f.write(meta)
                f.write(wm.encode())
            log.info(f"wrote {path} defects={len(wm.defects)}")
            time.sleep(0.6)
        lot_no = f"LOT{datetime.now():%Y%m%d%H%M%S}"
        time.sleep(10)


if __name__ == "__main__":
    main()
