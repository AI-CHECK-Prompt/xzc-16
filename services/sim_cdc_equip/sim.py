"""
EAM 设备工艺参数仿真器 (SPC 第二期)

输出: 1Hz 工艺参数 (温度/压力/气体流量/射频功率)
- 3 台设备 × 4 个关键参数, 周期注入 ±5σ 越限以触发 Westgard 告警
- 通过 HTTP POST 推送给 cdc_equip_ingestor
"""
import os
import time
import random
import math
import json
from datetime import datetime, timezone
from urllib import request
from urllib.error import URLError

INGESTOR_URL = os.getenv("INGESTOR_URL", "http://cdc_equip_ingestor:7010/ingest")
TENANT = os.getenv("TENANT", "demo")

# 3 台设备 × 4 个关键参数, baseline + 噪声
EQPTS = [
    ("EQP_ETCH_01",  "ETCH"),
    ("EQP_CMP_01",   "CMP"),
    ("EQP_LITHO_01", "LITHO"),
]
PARAMS_BY_STEP = {
    "ETCH":  [("TEMP_C",  100.0, 0.5), ("PRESS_MT", 60.0, 0.8),
              ("GAS_FLOW", 30.0, 0.3), ("RF_POWER", 200.0, 2.0)],
    "CMP":   [("TEMP_C",  125.0, 0.6), ("PRESS_MT", 50.0, 0.5),
              ("GAS_FLOW", 25.0, 0.2), ("RF_POWER", 150.0, 1.5)],
    "LITHO": [("TEMP_C",   90.0, 0.3), ("PRESS_MT", 40.0, 0.4),
              ("GAS_FLOW",  20.0, 0.2), ("RF_POWER", 200.0, 2.5)],
}


def gen_value(baseline: float, noise: float, t: float) -> float:
    """生成一个工艺参数采样值; 周期注入 5σ 越限."""
    val = baseline + noise * math.sin(t / 30) + random.gauss(0, noise * 0.3)
    # 每 5 分钟 (300s) 注入一次 5σ 越限 (前 3 秒)
    if int(t) % 300 < 3:
        val += noise * 5 * random.choice([-1, 1])
    return round(val, 4)


def post(payload: dict) -> None:
    body = json.dumps(payload).encode()
    req = request.Request(INGESTOR_URL, data=body, method="POST",
                          headers={"Content-Type": "application/json"})
    try:
        with request.urlopen(req, timeout=2) as r:
            if r.status != 200:
                print(f"【SIM-EQP】non-200: {r.status}")
    except URLError as e:
        print(f"【SIM-EQP】ingest err: {e.reason}")


def main():
    print(f"【SIM-EQP】start → {INGESTOR_URL}")
    t0 = time.time()
    while True:
        t = time.time() - t0
        ts = datetime.now(timezone.utc).isoformat()
        for eqpt, step in EQPTS:
            for param, baseline, noise in PARAMS_BY_STEP[step]:
                val = gen_value(baseline, noise, t)
                post({
                    "tenant": TENANT,
                    "eqpt": eqpt,
                    "param": param,
                    "ts": ts,
                    "value": val,
                    "step": step,
                })
        time.sleep(1)


if __name__ == "__main__":
    main()
