"""
HSMS 仿真器 (SEMI E37 + E5 简化实现)

- 监听 TCP, 接受 Equipment → Host 的连接
- 按 SECS-II 报文帧发送:
  * Stream=14 Function=1 (Send Object) - 模拟 S14F1, 携带 Wafer Map
  * Stream=6  Function=11 (Event Report Send) - 上报 Lot 流转事件
- 内容里直接塞 WaferMap.encode() 字节, ingestor 端按相同规则解析
- 实际生产中, 设备厂家一般把 Wafer Map 走 S14F1 大对象通道, 这里按真实实践建模
"""
import os
import struct
import socket
import time
import threading
import random
from datetime import datetime, timezone

from wafer_common.wafer_map import WaferMap, Defect, MAGIC
from wafer_common.logging import get_logger

log = get_logger("sim.hsms")

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = int(os.getenv("HSMS_LISTEN_PORT", "5000"))
TARGET_HOST = os.getenv("HSMS_TARGET_HOST", "hsms-ingestor")
TARGET_PORT = int(os.getenv("HSMS_TARGET_PORT", "7000"))


# ---- SECS-II 报文帧: length(4) + stream(1) + func(1) + sysbytes(4) + srcid(2) + dstid(2) + payload ----
def secs_frame(stream: int, func: int, payload: bytes, sys_bytes: int = 0) -> bytes:
    header = struct.pack(">BBBBIHH", stream, func, 0, 0, sys_bytes, 1, 2)
    body = header + payload
    return struct.pack(">I", len(body)) + body


def gen_wafer_map(wafer_idx: int) -> WaferMap:
    """合成带特征的 wafer map: 随机点 + 一类人工模式"""
    width, height = 300, 300
    pattern = random.choice(["ring", "cluster", "edge", "line", "random"])
    defects = []

    if pattern == "ring":
        # 中心环(画圆)
        import math
        for ang in range(0, 360, 3):
            r = random.gauss(100, 4)
            rad = math.radians(ang)
            x = int(width / 2 + r * math.cos(rad))
            y = int(height / 2 + r * math.sin(rad))
            defects.append(Defect(x, y, random.choice([0, 1, 6]), random.uniform(0.1, 2.0)))
    elif pattern == "cluster":
        cx, cy = random.randint(60, width - 60), random.randint(60, height - 60)
        for _ in range(random.randint(40, 100)):
            x = int(cx + random.gauss(0, 12))
            y = int(cy + random.gauss(0, 12))
            defects.append(Defect(x, y, random.choice([0, 3, 6]), random.uniform(0.1, 1.5)))
    elif pattern == "edge":
        for _ in range(random.randint(30, 80)):
            side = random.choice(["top", "bot", "left", "right"])
            if side == "top":
                x, y = random.randint(0, width), random.randint(0, 5)
            elif side == "bot":
                x, y = random.randint(0, width), random.randint(height - 5, height)
            elif side == "left":
                x, y = random.randint(0, 5), random.randint(0, height)
            else:
                x, y = random.randint(width - 5, width), random.randint(0, height)
            defects.append(Defect(x, y, 8, random.uniform(0.1, 1.0)))
    elif pattern == "line":
        x0, y0 = random.randint(20, 80), random.randint(20, height - 20)
        x1, y1 = random.randint(width - 80, width - 20), random.randint(20, height - 20)
        for t in range(0, 200, 2):
            x = int(x0 + (x1 - x0) * t / 200 + random.gauss(0, 1.5))
            y = int(y0 + (y1 - y0) * t / 200 + random.gauss(0, 1.5))
            defects.append(Defect(x, y, 1, random.uniform(0.5, 3.0)))
    else:  # random
        for _ in range(random.randint(20, 80)):
            defects.append(Defect(
                random.randint(0, width), random.randint(0, height),
                random.randint(0, 9), random.uniform(0.1, 1.5)
            ))

    return WaferMap(width=width, height=height, defects=defects)


def send_one_wafer(sock: socket.socket, lot_no: str, wafer_no: int):
    wm = gen_wafer_map(wafer_no)
    body = wm.encode()
    # 元数据顺序与 hsms_ingestor 对齐: tenant(8) | lot(16) | wafer_no(2) | ts(8) = 34B
    meta = b"demo\x00\x00\x00\x00"  # tenant_code padding 到 8B
    meta += lot_no.encode().ljust(16, b"\x00")[:16]
    meta += struct.pack(">H", wafer_no)
    meta += struct.pack(">Q", int(time.time()))
    frame = secs_frame(14, 1, meta + body)
    sock.sendall(frame)
    log.info(f"S14F1 sent: lot={lot_no} wafer={wafer_no} defects={len(wm.defects)} bytes={len(frame)}")


def main():
    log.info(f"HSMS simulator starting, target={TARGET_HOST}:{TARGET_PORT}")
    # 实际生产是设备端发起到 Host 的连接; 仿真器主动连
    while True:
        try:
            sock = socket.create_connection((TARGET_HOST, TARGET_PORT), timeout=10)
            log.info(f"connected to {TARGET_HOST}:{TARGET_PORT}")
            lot_no = f"LOT{datetime.now():%Y%m%d%H%M%S}"
            for w in range(1, 6):
                send_one_wafer(sock, lot_no, w)
                time.sleep(0.4)
            sock.close()
            log.info("one lot sent, sleep 8s then next lot")
            time.sleep(8)
        except (ConnectionRefusedError, socket.timeout) as e:
            log.warning(f"connect failed: {e}, retry in 3s")
            time.sleep(3)


if __name__ == "__main__":
    main()
