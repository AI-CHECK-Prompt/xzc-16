"""
Lot 良率事件仿真器 (SPC 第二期)

每 30s 推送一个 Lot 良率事件到 cdc_lot_ingestor
- 正常 yield ~95%
- 5% 概率触发 2 分钟良率下滑(70~78%)，便于演示归因配对
"""
import os
import time
import random
import json
from datetime import datetime, timezone
from urllib import request
from urllib.error import URLError

INGESTOR_URL = os.getenv("INGESTOR_URL", "http://cdc_lot_ingestor:7011/ingest")
TENANT = os.getenv("TENANT", "demo")

EQPT_STEP = [
    ("EQP_ETCH_01",  "ETCH"),
    ("EQP_CMP_01",   "CMP"),
    ("EQP_LITHO_01", "LITHO"),
]

_lot_counter = 0
_degrade_until = 0.0


def next_lot() -> dict:
    """生成一个 Lot 良率事件."""
    global _lot_counter, _degrade_until
    _lot_counter += 1
    eqpt, step = random.choice(EQPT_STEP)
    base = 95.0
    if time.time() < _degrade_until:
        base = random.uniform(70.0, 78.0)
    elif random.random() < 0.05:  # 5% 概率进入 2 分钟良率下滑
        _degrade_until = time.time() + 120
        base = random.uniform(70.0, 78.0)
    yield_pct = round(base + random.gauss(0, 1.5), 2)
    total = random.randint(20, 30)
    pass_n = int(total * yield_pct / 100)
    return {
        "tenant": TENANT,
        "lot_id": f"LOT{_lot_counter:06d}",
        "eqpt": eqpt,
        "step": step,
        "ts": datetime.now(timezone.utc).isoformat(),
        "yield_pct": yield_pct,
        "pass_count": pass_n,
        "fail_count": total - pass_n,
    }


def post(payload: dict) -> None:
    body = json.dumps(payload).encode()
    req = request.Request(INGESTOR_URL, data=body, method="POST",
                          headers={"Content-Type": "application/json"})
    try:
        with request.urlopen(req, timeout=2) as r:
            if r.status != 200:
                print(f"【SIM-LOT】non-200: {r.status}")
    except URLError as e:
        print(f"【SIM-LOT】ingest err: {e.reason}")


def main():
    print(f"【SIM-LOT】start → {INGESTOR_URL}")
    while True:
        ev = next_lot()
        post(ev)
        time.sleep(30)


if __name__ == "__main__":
    main()
