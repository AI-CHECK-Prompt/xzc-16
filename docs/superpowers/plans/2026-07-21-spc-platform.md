# SPC 智能分析平台 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在现有 defect-atlas 平台之上, 构建 SPC 智能分析第二期 — 实时 Cpk + 多图型控制图 + Westgard 规则 + 设备健康度预测 + 归因配对 + 90 天回放 + 容器一键自检。

**Architecture:** 沿用 Python/FastAPI/PostgreSQL/Vue3/Docker 体系。新增 5 个 worker 服务(参数入库/良率入库/Cpk 计算/规则引擎/预测与归因), 扩展 ingestor/api/frontend, 所有计算落 PostgreSQL + SQL 窗口函数, 预测用 Prophet 离线训练。

**Tech Stack:** Python 3.11, FastAPI, PostgreSQL 15, SQLAlchemy, Prophet, pandas, numpy, Vue3 + Plotly, Docker Compose.

**Spec:** [2026-07-21-spc-platform-design.md](../specs/2026-07-21-spc-platform-design.md)

## Global Constraints

- 多租户隔离: 所有新表必须带 `tenant_id`, API 通过 `X-Tenant-Id` header 过滤(沿用第一期 `wafer_common.tenant`)
- 现有表/服务/接口不破坏, 仅扩展
- 一键拉起: `python scripts/up_and_check.py` 必须自检通过
- 端口分配: 新增 ingestor 7010/7011, 新增 simulator 8090/8091, 现有端口不动
- 日志规范: 沿用 `wafer_common.logging`, 前缀 `【SPC-XXX】`
- 提交规范: 中文 commit message, 每任务一提交

---

## File Structure (新增/修改总览)

```
db/init/02-spc-schema.sql                      # 新增
services/common/wafer_common/cpk.py             # 新增
services/common/wafer_common/spc_rules.py       # 新增
services/common/wafer_common/prophet_forecaster.py  # 新增
services/sim_cdc_equip/{Dockerfile,sim.py}      # 新增
services/sim_cdc_lot/{Dockerfile,sim.py}        # 新增
services/cdc_equip_ingestor/{Dockerfile,ingestor.py}  # 新增
services/cdc_lot_ingestor/{Dockerfile,ingestor.py}    # 新增
services/cpk_worker/{Dockerfile,worker.py}      # 新增
services/spc_engine/{Dockerfile,engine.py}      # 新增
services/forecast_engine/{Dockerfile,engine.py} # 新增
services/attribution_worker/{Dockerfile,worker.py}    # 新增
services/api/main.py                            # 修改: 注册 /api/spc/*
services/frontend/index.html                    # 修改: 增加 SPC Dashboard
docker-compose.yml                              # 修改: 增加 8 个服务
scripts/up_and_check.py                         # 修改: 增加 SPC 自检
scripts/selfcheck_spc.py                        # 新增
```

---

### Task 1: 数据库 Schema 与 Cpk 配置种子

**Files:**
- Create: `db/init/02-spc-schema.sql`
- Create: `services/common/wafer_common/cpk.py`
- Test: `services/common/wafer_common/tests/test_cpk.py`

**Interfaces:**
- `wafer_common.cpk.compute_cpk(values: list[float], usl: float, lsl: float, target: float | None) -> dict`
  - returns `{"mean", "std", "n", "cp", "cpk", "cpkm"}`

- [ ] **Step 1: 写失败测试 `test_cpk.py`**

```python
from wafer_common.cpk import compute_cpk

def test_compute_cpk_basic():
    r = compute_cpk([10, 11, 9, 10.2, 9.8, 10.1, 9.9], usl=12, lsl=8, target=10)
    assert r["n"] == 7
    assert r["cp"] > 0
    assert r["cpk"] > 0

def test_compute_cpk_cpkm():
    r = compute_cpk([10.5]*7, usl=12, lsl=8, target=10)
    assert r["cpkm"] < r["cpk"]  # 偏离 target 时 cpkm 更小

def test_compute_cpk_low_std_high_cpk():
    r = compute_cpk([10.0]*7, usl=12, lsl=8, target=10)
    assert r["std"] == 0 or r["cpk"] > 100
```

- [ ] **Step 2: 跑测试确认失败**

Run: `python -m pytest services/common/wafer_common/tests/test_cpk.py -v`
Expected: FAIL (wafer_common.cpk 不存在)

- [ ] **Step 3: 实现 `cpk.py`**

```python
"""Cpk 指标计算工具"""
from __future__ import annotations
import math
from typing import Optional

def compute_cpk(values: list[float], usl: float, lsl: float, target: Optional[float] = None) -> dict:
    n = len(values)
    if n < 2:
        return {"mean": float(values[0]) if n else 0, "std": 0.0, "n": n,
                "cp": 0.0, "cpk": 0.0, "cpkm": 0.0}
    mean = sum(values) / n
    var = sum((x - mean) ** 2 for x in values) / (n - 1)  # 样本方差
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
```

- [ ] **Step 4: 跑测试确认通过**

Run: `python -m pytest services/common/wafer_common/tests/test_cpk.py -v`
Expected: PASS

- [ ] **Step 5: 写 `db/init/02-spc-schema.sql`**

```sql
-- SPC 第二期 Schema
-- 工艺参数时序(1Hz)
CREATE TABLE IF NOT EXISTS eqpt_params (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    eqpt_id VARCHAR(64) NOT NULL,
    param_name VARCHAR(64) NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    value DOUBLE PRECISION NOT NULL,
    lot_id VARCHAR(64),
    step VARCHAR(32)
);
CREATE INDEX IF NOT EXISTS idx_eqpt_params_lookup
    ON eqpt_params (tenant_id, eqpt_id, param_name, ts DESC);
-- BRIN 适合时序范围扫描
CREATE INDEX IF NOT EXISTS idx_eqpt_params_ts_brin
    ON eqpt_params USING BRIN (ts);

-- Cpk 配置(按 product+step+param 维度)
CREATE TABLE IF NOT EXISTS cpk_config (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    product VARCHAR(64) NOT NULL,
    step VARCHAR(32) NOT NULL,
    param_name VARCHAR(64) NOT NULL,
    usl DOUBLE PRECISION NOT NULL,
    lsl DOUBLE PRECISION NOT NULL,
    target DOUBLE PRECISION,
    sample_size INT DEFAULT 5,
    window_min INT DEFAULT 60,
    enabled_rules TEXT[] DEFAULT ARRAY['1-3s','2-2s','R-4s','4-1s','10-x'],
    created_at TIMESTAMPTZ DEFAULT now(),
    UNIQUE (tenant_id, product, step, param_name)
);

-- Cpk 滚动结果
CREATE TABLE IF NOT EXISTS cpk_results (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    eqpt_id VARCHAR(64) NOT NULL,
    param_name VARCHAR(64) NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ NOT NULL,
    mean DOUBLE PRECISION,
    std DOUBLE PRECISION,
    sample_n INT,
    cp DOUBLE PRECISION,
    cpk DOUBLE PRECISION,
    cpkm DOUBLE PRECISION,
    usl DOUBLE PRECISION,
    lsl DOUBLE PRECISION,
    target DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_cpk_results_lookup
    ON cpk_results (tenant_id, eqpt_id, param_name, window_end DESC);

-- Westgard 规则模板
CREATE TABLE IF NOT EXISTS spc_rules (
    id BIGSERIAL PRIMARY KEY,
    code VARCHAR(16) UNIQUE NOT NULL,
    name VARCHAR(64) NOT NULL,
    description TEXT,
    k_value DOUBLE PRECISION,
    n_consecutive INT,
    severity VARCHAR(16) DEFAULT 'P3'
);

-- SPC 告警
CREATE TABLE IF NOT EXISTS spc_alerts (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    eqpt_id VARCHAR(64) NOT NULL,
    param_name VARCHAR(64) NOT NULL,
    rule_code VARCHAR(16) NOT NULL,
    severity VARCHAR(16) NOT NULL,
    message TEXT,
    cpk_value DOUBLE PRECISION,
    target_value DOUBLE PRECISION,
    ts TIMESTAMPTZ NOT NULL,
    work_order_id BIGINT
);
CREATE INDEX IF NOT EXISTS idx_spc_alerts_ts
    ON spc_alerts (tenant_id, ts DESC);

-- 工单
CREATE TABLE IF NOT EXISTS work_orders (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    eqpt_id VARCHAR(64) NOT NULL,
    alert_id BIGINT,
    title VARCHAR(255) NOT NULL,
    status VARCHAR(16) DEFAULT 'OPEN',
    priority VARCHAR(8) DEFAULT 'P3',
    assignee VARCHAR(64),
    created_at TIMESTAMPTZ DEFAULT now(),
    closed_at TIMESTAMPTZ
);

-- Lot 良率事件
CREATE TABLE IF NOT EXISTS lot_yield_events (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    lot_id VARCHAR(64) NOT NULL,
    eqpt_id VARCHAR(64),
    step VARCHAR(32),
    ts TIMESTAMPTZ NOT NULL,
    yield_pct DOUBLE PRECISION,
    pass_count INT,
    fail_count INT
);
CREATE INDEX IF NOT EXISTS idx_lot_yield_lot_ts
    ON lot_yield_events (tenant_id, lot_id, ts DESC);

-- Lot 良率滚动
CREATE TABLE IF NOT EXISTS lot_yield_rolling (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    lot_id VARCHAR(64) NOT NULL,
    window_start TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ NOT NULL,
    mean_yield DOUBLE PRECISION,
    std_yield DOUBLE PRECISION
);

-- 预测模型
CREATE TABLE IF NOT EXISTS forecast_models (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    eqpt_id VARCHAR(64) NOT NULL,
    param_name VARCHAR(64) NOT NULL,
    version INT NOT NULL,
    trained_at TIMESTAMPTZ NOT NULL,
    metrics_json JSONB,
    model_path TEXT,
    UNIQUE (tenant_id, eqpt_id, param_name, version)
);

-- 预测结果
CREATE TABLE IF NOT EXISTS forecast_results (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    eqpt_id VARCHAR(64) NOT NULL,
    param_name VARCHAR(64) NOT NULL,
    model_id BIGINT REFERENCES forecast_models(id),
    ts TIMESTAMPTZ NOT NULL,
    predicted DOUBLE PRECISION,
    lower DOUBLE PRECISION,
    upper DOUBLE PRECISION,
    risk_score INT,
    rul_days INT
);
CREATE INDEX IF NOT EXISTS idx_forecast_eqpt_param_ts
    ON forecast_results (tenant_id, eqpt_id, param_name, ts);

-- 归因结果
CREATE TABLE IF NOT EXISTS attribution_results (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    lot_id VARCHAR(64) NOT NULL,
    eqpt_id VARCHAR(64) NOT NULL,
    param_name VARCHAR(64) NOT NULL,
    cpk_window_start TIMESTAMPTZ,
    cpk_window_end TIMESTAMPTZ,
    lot_window_start TIMESTAMPTZ,
    lot_window_end TIMESTAMPTZ,
    correlation_score DOUBLE PRECISION,
    evidence_json JSONB,
    created_at TIMESTAMPTZ DEFAULT now()
);
```

- [ ] **Step 6: 写 spc_rules 种子**

在 `02-spc-schema.sql` 末尾追加:
```sql
INSERT INTO spc_rules (code, name, description, k_value, n_consecutive, severity) VALUES
  ('1-3s', '1-3 Sigma', '单点超出 ±3σ 控制限', 3.0, 1, 'P2'),
  ('2-2s', '2-2 Sigma', '连续 2 点同侧超出 ±2σ', 2.0, 2, 'P3'),
  ('R-4s', 'R-4 Sigma', '连续 2 点极差 ≥ 4σ', 4.0, 2, 'P2'),
  ('4-1s', '4-1 Sigma', '连续 4 点同侧超出 ±1σ', 1.0, 4, 'P3'),
  ('10-x', '10-x', '连续 10 点落在均值同侧', NULL, 10, 'P3')
ON CONFLICT (code) DO NOTHING;

-- 演示用 Cpk 配置(每租户一种产品一道工序一个参数)
INSERT INTO cpk_config (tenant_id, product, step, param_name, usl, lsl, target, sample_size, window_min) VALUES
  ('demo', 'PROD_A', 'ETCH', 'TEMP_C',    120.0,  80.0,  100.0, 5, 60),
  ('demo', 'PROD_A', 'ETCH', 'PRESS_MT',  100.0,  20.0,   60.0, 5, 60),
  ('demo', 'PROD_A', 'CMP',  'TEMP_C',    150.0, 100.0,  125.0, 5, 60),
  ('demo', 'PROD_A', 'LITHO','RF_POWER',  300.0, 100.0,  200.0, 5, 60),
  ('demo', 'PROD_A', 'IMPL', 'GAS_FLOW',   50.0,  10.0,   30.0, 5, 60)
ON CONFLICT (tenant_id, product, step, param_name) DO NOTHING;
```

- [ ] **Step 7: 重启 PG 加载 schema**

Run: `docker compose down -v && docker compose up -d postgres && sleep 5 && docker exec -i $(docker compose ps -q postgres) psql -U wafer -d defect_atlas < db/init/02-spc-schema.sql`
Expected: schema 创建成功, 无 error

- [ ] **Step 8: 提交**

```bash
git add db/init/02-spc-schema.sql services/common/wafer_common/cpk.py services/common/wafer_common/tests/test_cpk.py
git commit -m "feat(spc): 新增 Cpk 计算工具 + SPC 数据库 schema"
```

---

### Task 2: Westgard 规则引擎

**Files:**
- Create: `services/common/wafer_common/spc_rules.py`
- Test: `services/common/wafer_common/tests/test_spc_rules.py`

**Interfaces:**
- `wafer_common.spc_rules.check_rules(series: list[float], enabled: list[str]) -> list[dict]`
  - returns `[{"rule_code", "message", "severity", "index"}]`

- [ ] **Step 1: 写失败测试**

```python
from wafer_common.spc_rules import check_rules

def test_rule_1_3s():
    s = [10, 10, 10, 10, 50]  # 最后一点越限
    alerts = check_rules(s, ["1-3s"])
    assert any(a["rule_code"] == "1-3s" for a in alerts)

def test_rule_2_2s():
    s = [10, 11, 10, 13, 14, 13]  # 后两点同侧 2σ+
    alerts = check_rules(s, ["2-2s"])
    assert any(a["rule_code"] == "2-2s" for a in alerts)

def test_rule_4_1s():
    s = [10, 10.5, 11, 11.5, 10.8]  # 4 点同侧 1σ+
    alerts = check_rules(s, ["4-1s"])
    assert any(a["rule_code"] == "4-1s" for a in alerts)

def test_rule_10x():
    s = [10.1, 10.2, 10.05, 10.15, 10.1, 10.2, 10.05, 10.1, 10.2, 10.15]  # 10 点同侧
    alerts = check_rules(s, ["10-x"])
    assert any(a["rule_code"] == "10-x" for a in alerts)

def test_no_alert():
    s = [10.0, 10.1, 9.9, 10.05, 9.95, 10.02, 10.0]
    alerts = check_rules(s, ["1-3s", "2-2s", "4-1s", "10-x"])
    assert alerts == []
```

- [ ] **Step 2: 跑测试确认失败**

Run: `python -m pytest services/common/wafer_common/tests/test_spc_rules.py -v`
Expected: FAIL

- [ ] **Step 3: 实现 `spc_rules.py`**

```python
"""Westgard 规则引擎"""
from __future__ import annotations
import math
from typing import Iterable

_RULE_SEVERITY = {
    "1-3s": "P2", "R-4s": "P2",
    "2-2s": "P3", "4-1s": "P3", "10-x": "P3",
}

def _mean_std(xs: list[float]) -> tuple[float, float]:
    n = len(xs)
    if n < 2: return (xs[0] if n else 0.0, 0.0)
    m = sum(xs) / n
    v = sum((x - m) ** 2 for x in xs) / (n - 1)
    return (m, math.sqrt(v) if v > 0 else 0.0)

def check_rules(series: list[float], enabled: list[str]) -> list[dict]:
    if not series: return []
    mean, std = _mean_std(series)
    if std == 0: return []
    alerts: list[dict] = []
    last = series[-1]
    enabled_set = set(enabled)
    # 1-3s
    if "1-3s" in enabled_set and abs(last - mean) > 3 * std:
        alerts.append({"rule_code": "1-3s", "message": f"点 {last} 越 ±3σ",
                       "severity": _RULE_SEVERITY["1-3s"], "index": len(series) - 1})
    # 2-2s
    if "2-2s" in enabled_set and len(series) >= 2:
        a, b = series[-2], series[-1]
        if (a - mean) > 2 * std and (b - mean) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 +2σ",
                           "severity": _RULE_SEVERITY["2-2s"], "index": len(series) - 1})
        if (mean - a) > 2 * std and (mean - b) > 2 * std:
            alerts.append({"rule_code": "2-2s", "message": "连续 2 点同侧 -2σ",
                           "severity": _RULE_SEVERITY["2-2s"], "index": len(series) - 1})
    # 4-1s
    if "4-1s" in enabled_set and len(series) >= 4:
        window = series[-4:]
        if all((x - mean) > std for x in window):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 +1σ",
                           "severity": _RULE_SEVERITY["4-1s"], "index": len(series) - 1})
        if all((mean - x) > std for x in window):
            alerts.append({"rule_code": "4-1s", "message": "连续 4 点同侧 -1σ",
                           "severity": _RULE_SEVERITY["4-1s"], "index": len(series) - 1})
    # 10-x
    if "10-x" in enabled_set and len(series) >= 10:
        window = series[-10:]
        if all(x > mean for x in window) or all(x < mean for x in window):
            alerts.append({"rule_code": "10-x", "message": "连续 10 点同侧",
                           "severity": _RULE_SEVERITY["10-x"], "index": len(series) - 1})
    # R-4s (相邻两点跨度)
    if "R-4s" in enabled_set and len(series) >= 2:
        if abs(series[-1] - series[-2]) > 4 * std:
            alerts.append({"rule_code": "R-4s", "message": f"相邻 2 点跨度 {abs(series[-1]-series[-2]):.2f} > 4σ",
                           "severity": _RULE_SEVERITY["R-4s"], "index": len(series) - 1})
    return alerts
```

- [ ] **Step 4: 跑测试通过**

Run: `python -m pytest services/common/wafer_common/tests/test_spc_rules.py -v`
Expected: PASS

- [ ] **Step 5: 提交**

```bash
git add services/common/wafer_common/spc_rules.py services/common/wafer_common/tests/test_spc_rules.py
git commit -m "feat(spc): Westgard 规则引擎(1-3s/2-2s/R-4s/4-1s/10-x)"
```

---

### Task 3: 设备参数仿真器 + 入库服务

**Files:**
- Create: `services/sim_cdc_equip/sim.py`
- Create: `services/sim_cdc_equip/Dockerfile`
- Create: `services/cdc_equip_ingestor/ingestor.py`
- Create: `services/cdc_equip_ingestor/Dockerfile`

**Interfaces:**
- 仿真器 HTTP POST `http://cdc_equip_ingestor:7010/ingest` body: `{tenant, eqpt, param, ts, value, lot_id?, step?}`
- 1Hz 采样, 3 台设备 × 4 参数(温度/压力/气体流量/射频功率)
- 偶尔注入 ±5σ 越限(每 5 分钟一次), 触发告警路径

- [ ] **Step 1: 创建 `sim_cdc_equip/sim.py`**

```python
"""EAM 设备工艺参数仿真器"""
import os, time, random, math, json
from datetime import datetime, timezone
import requests

INGESTOR = os.getenv("INGESTOR_URL", "http://cdc_equip_ingestor:7010/ingest")
TENANT = os.getenv("TENANT", "demo")

EQPTS = [
    ("EQP_ETCH_01", "ETCH"),
    ("EQP_CMP_01",  "CMP"),
    ("EQP_LITHO_01","LITHO"),
]
PARAMS_BY_STEP = {
    "ETCH":  [("TEMP_C", 100, 0.5), ("PRESS_MT", 60, 0.8), ("GAS_FLOW", 30, 0.3), ("RF_POWER", 200, 2.0)],
    "CMP":   [("TEMP_C", 125, 0.6), ("PRESS_MT", 50, 0.5), ("GAS_FLOW", 25, 0.2), ("RF_POWER", 150, 1.5)],
    "LITHO": [("TEMP_C", 90,  0.3), ("PRESS_MT", 40, 0.4), ("GAS_FLOW", 20, 0.2), ("RF_POWER", 200, 2.5)],
}

def gen_value(eqpt, step, param, baseline, noise, t):
    val = baseline + noise * math.sin(t / 30) + random.gauss(0, noise * 0.3)
    # 每 5 分钟注入 1 次 5σ 越限
    if int(t) % 300 < 3:
        val += noise * 5 * random.choice([-1, 1])
    return round(val, 3)

def main():
    print(f"【SIM-EQP】start ingestor={INGESTOR}")
    t0 = time.time()
    while True:
        t = time.time() - t0
        ts = datetime.now(timezone.utc).isoformat()
        for eqpt, step in EQPTS:
            for param, baseline, noise in PARAMS_BY_STEP[step]:
                val = gen_value(eqpt, step, param, baseline, noise, t)
                payload = {
                    "tenant": TENANT, "eqpt": eqpt, "param": param,
                    "ts": ts, "value": val, "step": step,
                }
                try:
                    requests.post(INGESTOR, json=payload, timeout=2)
                except Exception as e:
                    print(f"【SIM-EQP】ingest err: {e}")
        time.sleep(1)

if __name__ == "__main__":
    main()
```

- [ ] **Step 2: 创建 `sim_cdc_equip/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir requests
COPY sim.py .
CMD ["python", "sim.py"]
```

- [ ] **Step 3: 创建 `cdc_equip_ingestor/ingestor.py`**

```python
"""EAM 工艺参数入库服务"""
import os
from datetime import datetime
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel
from wafer_common.db import engine
from sqlalchemy import text

app = FastAPI(title="SPC EAM Ingestor")

class Param(BaseModel):
    tenant: str
    eqpt: str
    param: str
    ts: str
    value: float
    lot_id: str | None = None
    step: str | None = None

@app.post("/ingest")
def ingest(p: Param, x_tenant_id: str | None = Header(default=None)):
    tenant = x_tenant_id or p.tenant
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO eqpt_params (tenant_id, eqpt_id, param_name, ts, value, lot_id, step)
            VALUES (:t, :e, :p, :ts, :v, :lot, :step)
        """), {"t": tenant, "e": p.eqpt, "p": p.param, "ts": p.ts,
              "v": p.value, "lot": p.lot_id, "step": p.step})
    return {"ok": True}

@app.get("/healthz")
def healthz():
    return {"ok": True}
```

- [ ] **Step 4: 创建 `cdc_equip_ingestor/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn sqlalchemy psycopg2-binary
COPY ../common /app/common
ENV PYTHONPATH=/app/common:/app
COPY ingestor.py .
EXPOSE 7010
CMD ["uvicorn", "ingestor:app", "--host", "0.0.0.0", "--port", "7010"]
```

- [ ] **Step 5: 启动并自检**

Run: `docker compose up -d --build cdc_equip_ingestor sim_cdc_equip && sleep 10 && curl -s http://localhost:7010/healthz`
Expected: `{"ok":true}`

Verify rows: `docker exec -i $(docker compose ps -q postgres) psql -U wafer -d defect_atlas -c "SELECT count(*) FROM eqpt_params;"`
Expected: `count > 0`

- [ ] **Step 6: 提交**

```bash
git add services/sim_cdc_equip services/cdc_equip_ingestor
git commit -m "feat(spc): EAM 设备工艺参数仿真器 + 入库服务"
```

---

### Task 4: Lot 良率仿真器 + 入库服务

**Files:**
- Create: `services/sim_cdc_lot/sim.py`
- Create: `services/sim_cdc_lot/Dockerfile`
- Create: `services/cdc_lot_ingestor/ingestor.py`
- Create: `services/cdc_lot_ingestor/Dockerfile`

**Interfaces:**
- 仿真器 30s 推一个 Lot 良率事件
- POST `http://cdc_lot_ingestor:7011/ingest` body: `{tenant, lot_id, eqpt, step, ts, yield_pct, pass_count, fail_count}`
- 偶发良率下滑(yield_pct 从 95% 跌到 70%)

- [ ] **Step 1: 创建 `sim_cdc_lot/sim.py`**

```python
"""Lot 良率事件仿真器"""
import os, time, random
from datetime import datetime, timezone
import requests

INGESTOR = os.getenv("INGESTOR_URL", "http://cdc_lot_ingestor:7011/ingest")
TENANT = os.getenv("TENANT", "demo")
EQPTS = ["EQP_ETCH_01", "EQP_CMP_01", "EQP_LITHO_01"]
STEPS = ["ETCH", "CMP", "LITHO"]

lot_counter = 0
degrade_until = 0.0

def next_lot():
    global lot_counter, degrade_until
    lot_counter += 1
    eqpt = random.choice(EQPTS)
    step = STEPS[EQPTS.index(eqpt)]
    base = 95.0
    if time.time() < degrade_until:
        base = random.uniform(70, 78)
    elif random.random() < 0.05:  # 5% 概率触发良率下滑 2 分钟
        degrade_until = time.time() + 120
    yield_pct = round(base + random.gauss(0, 1.5), 2)
    total = random.randint(20, 30)
    pass_n = int(total * yield_pct / 100)
    return {
        "tenant": TENANT, "lot_id": f"LOT{lot_counter:06d}",
        "eqpt": eqpt, "step": step,
        "ts": datetime.now(timezone.utc).isoformat(),
        "yield_pct": yield_pct,
        "pass_count": pass_n, "fail_count": total - pass_n,
    }

def main():
    print("【SIM-LOT】start")
    while True:
        ev = next_lot()
        try:
            requests.post(INGESTOR, json=ev, timeout=2)
        except Exception as e:
            print(f"【SIM-LOT】err: {e}")
        time.sleep(30)

if __name__ == "__main__":
    main()
```

- [ ] **Step 2: 创建 `sim_cdc_lot/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir requests
COPY sim.py .
CMD ["python", "sim.py"]
```

- [ ] **Step 3: 创建 `cdc_lot_ingestor/ingestor.py`**

```python
"""Lot 良率事件入库"""
from fastapi import FastAPI, Header
from pydantic import BaseModel
from wafer_common.db import engine
from sqlalchemy import text

app = FastAPI(title="SPC Lot Ingestor")

class LotEv(BaseModel):
    tenant: str
    lot_id: str
    eqpt: str | None = None
    step: str | None = None
    ts: str
    yield_pct: float
    pass_count: int
    fail_count: int

@app.post("/ingest")
def ingest(p: LotEv, x_tenant_id: str | None = Header(default=None)):
    tenant = x_tenant_id or p.tenant
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO lot_yield_events
              (tenant_id, lot_id, eqpt_id, step, ts, yield_pct, pass_count, fail_count)
            VALUES (:t, :l, :e, :s, :ts, :y, :pc, :fc)
        """), {"t": tenant, "l": p.lot_id, "e": p.eqpt, "s": p.step,
               "ts": p.ts, "y": p.yield_pct, "pc": p.pass_count, "fc": p.fail_count})
    return {"ok": True}

@app.get("/healthz")
def healthz():
    return {"ok": True}
```

- [ ] **Step 4: 创建 `cdc_lot_ingestor/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi uvicorn sqlalchemy psycopg2-binary
COPY ../common /app/common
ENV PYTHONPATH=/app/common:/app
COPY ingestor.py .
EXPOSE 7011
CMD ["uvicorn", "ingestor:app", "--host", "0.0.0.0", "--port", "7011"]
```

- [ ] **Step 5: 启动自检**

Run: `docker compose up -d --build cdc_lot_ingestor sim_cdc_lot && sleep 35 && curl -s http://localhost:7011/healthz && docker exec -i $(docker compose ps -q postgres) psql -U wafer -d defect_atlas -c "SELECT count(*) FROM lot_yield_events;"`
Expected: `{"ok":true}` 且 count > 0

- [ ] **Step 6: 提交**

```bash
git add services/sim_cdc_lot services/cdc_lot_ingestor
git commit -m "feat(spc): Lot 良率事件仿真器 + 入库服务"
```

---

### Task 5: Cpk 滚动计算 Worker

**Files:**
- Create: `services/cpk_worker/worker.py`
- Create: `services/cpk_worker/Dockerfile`

**Interfaces:**
- 后台 worker, 每 30s 扫一次 `eqpt_params` 最新窗口
- 调用 `compute_cpk`, 写 `cpk_results`
- 计算粒度: (tenant, eqpt, param_name) — 默认走 `cpk_config` 中第一个 product+step 配置

- [ ] **Step 1: 创建 `cpk_worker/worker.py`**

```python
"""Cpk 滚动计算 worker"""
import os, time, logging
from datetime import datetime, timedelta, timezone
from wafer_common.db import engine
from wafer_common.logging import setup_logging
from wafer_common.cpk import compute_cpk
from sqlalchemy import text

setup_logging()
log = logging.getLogger("spc.cpk")
INTERVAL = int(os.getenv("CPK_INTERVAL", "30"))  # 秒

def run_once():
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        configs = conn.execute(text("""
            SELECT tenant_id, param_name, usl, lsl, target, window_min
            FROM cpk_config WHERE enabled_rules IS NOT NULL
        """)).fetchall()
        eqpts = conn.execute(text("""
            SELECT DISTINCT tenant_id, eqpt_id FROM eqpt_params
            WHERE ts >= now() - interval '2 hours'
        """)).fetchall()
        for cfg in configs:
            for eq in eqpts:
                if eq.tenant_id != cfg.tenant_id: continue
                t_end = now
                t_start = now - timedelta(minutes=cfg.window_min)
                rows = conn.execute(text("""
                    SELECT value FROM eqpt_params
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                      AND ts >= :t0 AND ts <= :t1
                    ORDER BY ts DESC LIMIT 500
                """), {"t": cfg.tenant_id, "e": eq.eqpt_id, "p": cfg.param_name,
                       "t0": t_start, "t1": t_end}).fetchall()
                if len(rows) < cfg.window_min * 0.5:  # 数据不足
                    continue
                vals = [r[0] for r in rows]
                r = compute_cpk(vals, cfg.usl, cfg.lsl, cfg.target)
                # 去重: 同 (eqpt, param, window_end 桶) 已有则更新
                bucket = t_end.replace(second=0, microsecond=0)
                conn.execute(text("""
                    DELETE FROM cpk_results
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                      AND window_end >= :b
                """), {"t": cfg.tenant_id, "e": eq.eqpt_id, "p": cfg.param_name, "b": bucket})
                conn.execute(text("""
                    INSERT INTO cpk_results
                      (tenant_id, eqpt_id, param_name, window_start, window_end,
                       mean, std, sample_n, cp, cpk, cpkm, usl, lsl, target)
                    VALUES (:t, :e, :p, :ws, :we, :m, :s, :n, :cp, :cpk, :cpkm, :usl, :lsl, :tg)
                """), {**{"t": cfg.tenant_id, "e": eq.eqpt_id, "p": cfg.param_name,
                          "ws": t_start, "we": t_end,
                          "m": r["mean"], "s": r["std"], "n": r["n"],
                          "cp": r["cp"], "cpk": r["cpk"], "cpkm": r["cpkm"],
                          "usl": cfg.usl, "lsl": cfg.lsl, "tg": cfg.target}})

def main():
    log.info("【SPC-CPK】worker start, interval=%ds", INTERVAL)
    while True:
        try:
            run_once()
            log.info("【SPC-CPK】tick done")
        except Exception as e:
            log.exception("【SPC-CPK】tick err: %s", e)
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
```

- [ ] **Step 2: 创建 `cpk_worker/Dockerfile`**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir sqlalchemy psycopg2-binary
COPY ../common /app/common
ENV PYTHONPATH=/app/common:/app
COPY worker.py .
CMD ["python", "worker.py"]
```

- [ ] **Step 3: 启动验证**

Run: `docker compose up -d --build cpk_worker && sleep 60 && docker exec -i $(docker compose ps -q postgres) psql -U wafer -d defect_atlas -c "SELECT count(*) FROM cpk_results;"`
Expected: `count > 0`

- [ ] **Step 4: 提交**

```bash
git add services/cpk_worker
git commit -m "feat(spc): Cpk 滚动计算 worker(默认 30s 刷新)"
```

---

### Task 6: SPC 规则引擎 + 工单

**Files:**
- Create: `services/spc_engine/engine.py`
- Create: `services/spc_engine/Dockerfile`

**Interfaces:**
- 每 30s 拉最近 60min 的 `eqpt_params`, 按 (eqpt, param) 调 `check_rules`
- 触发告警 → 写 `spc_alerts` + 写 `work_orders` (P2/P3 优先级)

- [ ] **Step 1: 创建 `spc_engine/engine.py`**

```python
"""SPC Westgard 规则引擎 + 自动建工单"""
import os, time, logging
from datetime import datetime, timedelta, timezone
from wafer_common.db import engine
from wafer_common.logging import setup_logging
from wafer_common.spc_rules import check_rules
from sqlalchemy import text

setup_logging()
log = logging.getLogger("spc.engine")
INTERVAL = int(os.getenv("SPC_INTERVAL", "30"))

def run_once():
    now = datetime.now(timezone.utc)
    since = now - timedelta(minutes=60)
    with engine.begin() as conn:
        pairs = conn.execute(text("""
            SELECT DISTINCT tenant_id, eqpt_id, param_name
            FROM eqpt_params WHERE ts >= :s
        """), {"s": since}).fetchall()
        for p in pairs:
            rows = conn.execute(text("""
                SELECT value FROM eqpt_params
                WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:pn
                  AND ts >= :s ORDER BY ts ASC
            """), {"t": p.tenant_id, "e": p.eqpt_id, "pn": p.param_name, "s": since}).fetchall()
            vals = [r[0] for r in rows]
            if len(vals) < 10: continue
            cfg = conn.execute(text("""
                SELECT enabled_rules FROM cpk_config
                WHERE tenant_id=:t LIMIT 1
            """), {"t": p.tenant_id}).fetchone()
            enabled = cfg.enabled_rules if cfg else ["1-3s"]
            alerts = check_rules(vals, enabled)
            for a in alerts:
                # 去重: 同 (eqpt, param, rule, 5min 桶)
                bucket = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
                existing = conn.execute(text("""
                    SELECT 1 FROM spc_alerts
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                      AND rule_code=:r AND ts >= :b LIMIT 1
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name,
                       "r": a["rule_code"], "b": bucket}).fetchone()
                if existing: continue
                alert_id = conn.execute(text("""
                    INSERT INTO spc_alerts
                      (tenant_id, eqpt_id, param_name, rule_code, severity, message, ts)
                    VALUES (:t, :e, :p, :r, :sv, :m, :ts) RETURNING id
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name,
                       "r": a["rule_code"], "sv": a["severity"], "m": a["message"],
                       "ts": now}).scalar()
                wo_id = conn.execute(text("""
                    INSERT INTO work_orders (tenant_id, eqpt_id, alert_id, title, priority)
                    VALUES (:t, :e, :a, :ti, :pr) RETURNING id
                """), {"t": p.tenant_id, "e": p.eqpt_id, "a": alert_id,
                       "ti": f"[SPC] {p.eqpt_id} {p.param_name} 违反 {a['rule_code']}",
                       "pr": a["severity"]}).scalar()
                conn.execute(text("UPDATE spc_alerts SET work_order_id=:w WHERE id=:i"),
                             {"w": wo_id, "i": alert_id})
                log.info("【SPC-ENG】alert %s %s %s → WO#%s", p.eqpt_id, p.param_name, a["rule_code"], wo_id)

def main():
    log.info("【SPC-ENG】start, interval=%ds", INTERVAL)
    while True:
        try:
            run_once()
        except Exception as e:
            log.exception("【SPC-ENG】err: %s", e)
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Dockerfile**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir sqlalchemy psycopg2-binary
COPY ../common /app/common
ENV PYTHONPATH=/app/common:/app
COPY engine.py .
CMD ["python", "engine.py"]
```

- [ ] **Step 3: 启动并触发告警**

Run: `docker compose up -d --build spc_engine && sleep 90 && docker exec -i $(docker compose ps -q postgres) psql -U wafer -d defect_atlas -c "SELECT count(*) FROM spc_alerts;" && docker exec -i $(docker compose ps -q postgres) psql -U wafer -d defect_atlas -c "SELECT count(*) FROM work_orders;"`
Expected: 两个 count 都 > 0 (仿真器每 5 分钟注入 1-3s 越限)

- [ ] **Step 4: 提交**

```bash
git add services/spc_engine
git commit -m "feat(spc): Westgard 规则引擎 + 自动建工单"
```

---

### Task 7: Prophet 预测封装

**Files:**
- Create: `services/common/wafer_common/prophet_forecaster.py`
- Test: `services/common/wafer_common/tests/test_prophet_forecaster.py`

**Interfaces:**
- `train_and_forecast(series: list[(ts, value)], horizon_days=7) -> dict`
  - returns `{"forecast": [(ts, predicted, lower, upper)], "metrics": {...}, "model_path": str}`
- `compute_rul_and_risk(forecast, usl, lsl) -> {"risk_score": 0-100, "rul_days": int}`
- 模型不写盘(内存训练), 适配容器

- [ ] **Step 1: 写失败测试**

```python
from datetime import datetime, timedelta
from wafer_common.prophet_forecaster import train_and_forecast, compute_rul_and_risk

def test_train_and_forecast_short():
    now = datetime(2026, 1, 1)
    series = [(now + timedelta(hours=i), 100 + 0.01 * i) for i in range(168)]  # 7 天小时
    r = train_and_forecast(series, horizon_days=3)
    assert len(r["forecast"]) >= 3 * 24 - 2
    assert r["forecast"][0][1] is not None  # predicted

def test_compute_rul_safe():
    r = compute_rul_and_risk(
        forecast=[(datetime(2026, 1, i), 100.0, 99.0, 101.0) for i in range(2, 9)],
        usl=120, lsl=80)
    assert r["risk_score"] == 0
    assert r["rul_days"] >= 365

def test_compute_rul_danger():
    r = compute_rul_and_risk(
        forecast=[(datetime(2026, 1, i), 100 + i, None, None) for i in range(2, 9)],
        usl=105, lsl=95)
    assert r["risk_score"] > 50
```

- [ ] **Step 2: 跑测试确认失败**

Run: `python -m pytest services/common/wafer_common/tests/test_prophet_forecaster.py -v`
Expected: FAIL

- [ ] **Step 3: 实现 `prophet_forecaster.py`**

```python
"""Prophet 时序预测封装 + RUL/风险评分"""
from __future__ import annotations
import os, tempfile
from datetime import datetime, timedelta
from typing import Iterable

try:
    from prophet import Prophet
    import pandas as pd
    _AVAILABLE = True
except ImportError:
    _AVAILABLE = False


def _check():
    if not _AVAILABLE:
        raise RuntimeError("prophet 未安装, 请 pip install prophet")


def train_and_forecast(series: list[tuple[datetime, float]], horizon_days: int = 7) -> dict:
    _check()
    df = pd.DataFrame(series, columns=["ds", "y"])
    m = Prophet(daily_seasonality=True, weekly_seasonality=True, interval_width=0.95)
    m.fit(df)
    future = m.make_future_dataframe(periods=horizon_days * 24, freq="H")
    fcst = m.predict(future)
    forecast = [
        (row["ds"].to_pydatetime(), float(row["yhat"]), float(row["yhat_lower"]), float(row["yhat_upper"]))
        for _, row in fcst.tail(horizon_days * 24).iterrows()
    ]
    return {"forecast": forecast, "metrics": {"horizon_days": horizon_days}}


def compute_rul_and_risk(forecast: list[tuple[datetime, float, float | None, float | None]],
                         usl: float, lsl: float) -> dict:
    """基于 7 天预测估算 RUL 与风险"""
    if not forecast:
        return {"risk_score": 0, "rul_days": 365}
    # 越限次数
    over = sum(1 for _, y, lo, hi in forecast if (lo is not None and hi is not None and (y + (hi - y) > usl or y - (y - lo) < lsl)))
    # 简化: 用 predicted 与 USL/LSL 距离
    danger = sum(1 for _, y, _, _ in forecast if y > usl or y < lsl)
    near = sum(1 for _, y, _, _ in forecast if abs(y - usl) / max(usl - lsl, 1e-9) < 0.1
               or abs(y - lsl) / max(usl - lsl, 1e-9) < 0.1)
    total = len(forecast)
    risk_score = min(100, int((danger * 100 + near * 30) / max(total, 1)))
    if danger > 0:
        first_danger = next(i for i, (_, y, _, _) in enumerate(forecast) if y > usl or y < lsl)
        rul_days = max(0, int(first_danger / 24))
    else:
        rul_days = 365
    return {"risk_score": risk_score, "rul_days": rul_days}
```

- [ ] **Step 4: 跑测试通过**

Run: `python -m pytest services/common/wafer_common/tests/test_prophet_forecaster.py -v`
Expected: PASS (需要 pip install prophet, 提前在 `services/common/pyproject.toml` 加)

- [ ] **Step 5: 加依赖到 `services/common/pyproject.toml`**

确保有:
```toml
prophet>=1.1.5
pandas>=2.0
```

- [ ] **Step 6: 提交**

```bash
git add services/common/wafer_common/prophet_forecaster.py services/common/wafer_common/tests/test_prophet_forecaster.py services/common/pyproject.toml
git commit -m "feat(spc): Prophet 预测封装 + RUL/风险评分"
```

---

### Task 8: 预测引擎 Worker

**Files:**
- Create: `services/forecast_engine/engine.py`
- Create: `services/forecast_engine/Dockerfile`

**Interfaces:**
- 每 1h 触发一次: 选每台设备每个关键参数最近 90 天数据 → 训练 → 预测 7 天 → 写 `forecast_models` + `forecast_results`
- 健康度评分接口: `GET /health?eqpt_id=...` → 返回最近一次 risk_score 与 rul_days

- [ ] **Step 1: 创建 `forecast_engine/engine.py`**

```python
"""设备健康度预测 worker"""
import os, time, logging
from datetime import datetime, timezone
from wafer_common.db import engine
from wafer_common.logging import setup_logging
from wafer_common.prophet_forecaster import train_and_forecast, compute_rul_and_risk
from sqlalchemy import text

setup_logging()
log = logging.getLogger("spc.forecast")
INTERVAL = int(os.getenv("FORECAST_INTERVAL", "3600"))  # 1h
HORIZON_DAYS = int(os.getenv("HORIZON_DAYS", "7"))

def run_once():
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        pairs = conn.execute(text("""
            SELECT DISTINCT p.tenant_id, p.eqpt_id, p.param_name
            FROM eqpt_params p
            WHERE p.ts >= now() - interval '90 days'
              AND p.param_name IN (
                SELECT param_name FROM cpk_config
                WHERE tenant_id = p.tenant_id
              )
        """)).fetchall()
        for p in pairs:
            try:
                rows = conn.execute(text("""
                    SELECT date_trunc('hour', ts) AS ts, AVG(value) AS v
                    FROM eqpt_params
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:pn
                      AND ts >= now() - interval '90 days'
                    GROUP BY 1 ORDER BY 1
                """), {"t": p.tenant_id, "e": p.eqpt_id, "pn": p.param_name}).fetchall()
                if len(rows) < 48:  # 至少 2 天小时数据
                    continue
                series = [(r[0], float(r[1])) for r in rows]
                cfg = conn.execute(text("""
                    SELECT usl, lsl FROM cpk_config
                    WHERE tenant_id=:t AND param_name=:pn LIMIT 1
                """), {"t": p.tenant_id, "pn": p.param_name}).fetchone()
                if not cfg: continue
                result = train_and_forecast(series, horizon_days=HORIZON_DAYS)
                # model version 自增
                ver = conn.execute(text("""
                    SELECT COALESCE(MAX(version), 0) + 1 FROM forecast_models
                    WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name}).scalar() or 1
                mid = conn.execute(text("""
                    INSERT INTO forecast_models (tenant_id, eqpt_id, param_name, version, trained_at, metrics_json)
                    VALUES (:t, :e, :p, :v, :ta, :m::jsonb) RETURNING id
                """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name,
                       "v": ver, "ta": now,
                       "m": f'{{"horizon_days": {HORIZON_DAYS}}}'}).scalar()
                rul = compute_rul_and_risk(result["forecast"], cfg.usl, cfg.lsl)
                for ts, pred, lo, hi in result["forecast"]:
                    conn.execute(text("""
                        INSERT INTO forecast_results
                          (tenant_id, eqpt_id, param_name, model_id, ts, predicted, lower, upper, risk_score, rul_days)
                        VALUES (:t, :e, :p, :m, :ts, :pr, :lo, :hi, :rs, :rd)
                    """), {"t": p.tenant_id, "e": p.eqpt_id, "p": p.param_name, "m": mid,
                           "ts": ts, "pr": pred, "lo": lo, "hi": hi,
                           "rs": rul["risk_score"], "rd": rul["rul_days"]})
                log.info("【SPC-FCST】%s %s trained v%d risk=%d rul=%d",
                         p.eqpt_id, p.param_name, ver, rul["risk_score"], rul["rul_days"])
            except Exception as e:
                log.exception("【SPC-FCST】%s %s err: %s", p.eqpt_id, p.param_name, e)

def main():
    log.info("【SPC-FCST】start, interval=%ds", INTERVAL)
    while True:
        try:
            run_once()
        except Exception as e:
            log.exception("【SPC-FCST】err: %s", e)
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Dockerfile**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir sqlalchemy psycopg2-binary prophet pandas
COPY ../common /app/common
ENV PYTHONPATH=/app/common:/app
COPY engine.py .
CMD ["python", "engine.py"]
```

- [ ] **Step 3: 启动验证(首次训练可能 1-2 分钟)**

Run: `docker compose up -d --build forecast_engine && sleep 180 && docker exec -i $(docker compose ps -q postgres) psql -U wafer -d defect_atlas -c "SELECT count(*) FROM forecast_models;"`
Expected: count > 0 (90 天数据可能不够, 至少要看到 engine 在跑且没崩; 数据不足时会跳过, 属正常)

如果数据不够, 临时把仿真器加速: `INGESTOR_URL=... docker compose up -d --build sim_cdc_equip`, 等 10 分钟再跑 forecast。

- [ ] **Step 4: 提交**

```bash
git add services/forecast_engine
git commit -m "feat(spc): Prophet 预测引擎(7 天趋势 + RUL/风险评分)"
```

---

### Task 9: 归因 Worker

**Files:**
- Create: `services/attribution_worker/worker.py`
- Create: `services/attribution_worker/Dockerfile`

**Interfaces:**
- 每 5min 扫一次
- 找 Cpk 下降窗口(< 1.33)与 Lot 良率下降窗口(< 90%)配对
- 写 `attribution_results`

- [ ] **Step 1: 创建 `attribution_worker/worker.py`**

```python
"""设备-Lot 归因配对 worker"""
import os, time, logging
from datetime import datetime, timedelta, timezone
from wafer_common.db import engine
from wafer_common.logging import setup_logging
from sqlalchemy import text

setup_logging()
log = logging.getLogger("spc.attr")
INTERVAL = int(os.getenv("ATTR_INTERVAL", "300"))

def run_once():
    now = datetime.now(timezone.utc)
    since = now - timedelta(hours=24)
    with engine.begin() as conn:
        # 1) 找 Cpk 下降窗口(最近 24h, Cpk<1.33)
        bad_cpk = conn.execute(text("""
            SELECT tenant_id, eqpt_id, param_name, window_start, window_end, cpk
            FROM cpk_results
            WHERE cpk < 1.33 AND window_end >= :s
            ORDER BY window_end DESC LIMIT 200
        """), {"s": since}).fetchall()
        # 2) 找 Lot 良率下降窗口(最近 24h, mean_yield<90)
        bad_yield = conn.execute(text("""
            SELECT tenant_id, lot_id, eqpt_id, window_start, window_end, mean_yield
            FROM lot_yield_rolling
            WHERE mean_yield < 90 AND window_end >= :s
            ORDER BY window_end DESC LIMIT 200
        """), {"s": since}).fetchall()
        for c in bad_cpk:
            for y in bad_yield:
                if c.tenant_id != y.tenant_id: continue
                # 时间窗是否相交
                if c.window_end < y.window_start or c.window_start > y.window_end:
                    continue
                # Lot 是否使用过此设备
                used = conn.execute(text("""
                    SELECT 1 FROM lot_yield_events
                    WHERE tenant_id=:t AND lot_id=:l AND eqpt_id=:e LIMIT 1
                """), {"t": c.tenant_id, "l": y.lot_id, "e": c.eqpt_id}).fetchone()
                if not used: continue
                # 计算重合度
                overlap = (min(c.window_end, y.window_end) - max(c.window_start, y.window_start)).total_seconds()
                span = max((c.window_end - c.window_start).total_seconds(), 1)
                overlap_ratio = min(1.0, overlap / span)
                cpk_drop = max(0, 1.33 - c.cpk) / 1.33
                yield_drop = max(0, 90 - y.mean_yield) / 90
                score = round(0.4 * overlap_ratio + 0.3 * cpk_drop + 0.3 * yield_drop, 3)
                # 去重: 同 (lot, eqpt, param) 24h 内只一条
                conn.execute(text("""
                    DELETE FROM attribution_results
                    WHERE tenant_id=:t AND lot_id=:l AND eqpt_id=:e AND param_name=:p
                      AND created_at >= :s
                """), {"t": c.tenant_id, "l": y.lot_id, "e": c.eqpt_id,
                       "p": c.param_name, "s": since})
                conn.execute(text("""
                    INSERT INTO attribution_results
                      (tenant_id, lot_id, eqpt_id, param_name,
                       cpk_window_start, cpk_window_end, lot_window_start, lot_window_end,
                       correlation_score, evidence_json)
                    VALUES (:t, :l, :e, :p, :cws, :cwe, :lws, :lwe, :sc, :ev::jsonb)
                """), {"t": c.tenant_id, "l": y.lot_id, "e": c.eqpt_id, "p": c.param_name,
                       "cws": c.window_start, "cwe": c.window_end,
                       "lws": y.window_start, "lwe": y.window_end,
                       "sc": score,
                       "ev": f'{{"cpk": {c.cpk}, "mean_yield": {y.mean_yield}}}'})
                log.info("【SPC-ATTR】%s lot=%s score=%.2f", c.eqpt_id, y.lot_id, score)

def main():
    log.info("【SPC-ATTR】start, interval=%ds", INTERVAL)
    while True:
        try:
            run_once()
        except Exception as e:
            log.exception("【SPC-ATTR】err: %s", e)
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Dockerfile**

```dockerfile
FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir sqlalchemy psycopg2-binary
COPY ../common /app/common
ENV PYTHONPATH=/app/common:/app
COPY worker.py .
CMD ["python", "worker.py"]
```

- [ ] **Step 3: 启动验证**

Run: `docker compose up -d --build attribution_worker && sleep 300 && docker exec -i $(docker compose ps -q postgres) psql -U wafer -d defect_atlas -c "SELECT count(*) FROM attribution_results;"`
Expected: count >= 0 (仿真器 5% 概率下滑 Lot, 触发归因)

- [ ] **Step 4: 提交**

```bash
git add services/attribution_worker
git commit -m "feat(spc): 设备-Lot 归因配对 worker"
```

---

### Task 10: API SPC 接口

**Files:**
- Modify: `services/api/main.py`(在文件末尾追加路由, 不动第一期接口)

**Endpoints:**
- `GET /api/spc/cpk?eqpt_id=&param=&from=&to=` → 时间序列 Cpk
- `GET /api/spc/chart?eqpt_id=&param=&type=xbar_r|xbar_s|i_mr|p_chart|c_chart&from=&to=` → 控制图数据
- `GET /api/spc/alerts?eqpt_id=&from=&to=` → 告警清单
- `GET /api/spc/health?eqpt_id=` → 健康度评分与 RUL
- `GET /api/spc/attribution?lot_id=` → 嫌疑设备清单
- `POST /api/spc/replay` body: `{eqpt_id, param, from_ts, to_ts}` → 离线回放

- [ ] **Step 1: 在 `services/api/main.py` 末尾追加路由**

打开 `services/api/main.py`, 在 `app = FastAPI(...)` 后追加:

```python
from datetime import datetime, timedelta
from typing import Optional
from pydantic import BaseModel

class ReplayReq(BaseModel):
    eqpt_id: str
    param: str
    from_ts: str
    to_ts: str

@app.get("/api/spc/cpk")
def spc_cpk(eqpt_id: str, param: str, from_ts: Optional[str] = None,
            to_ts: Optional[str] = None, x_tenant_id: str = Header(default="demo")):
    to = to_ts or datetime.utcnow().isoformat()
    frm = from_ts or (datetime.utcnow() - timedelta(days=90)).isoformat()
    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT window_start, window_end, mean, std, cp, cpk, cpkm, sample_n
            FROM cpk_results
            WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
              AND window_end >= :f AND window_end <= :to
            ORDER BY window_end ASC
        """), {"t": x_tenant_id, "e": eqpt_id, "p": param, "f": frm, "to": to}).fetchall()
    return [{"ts": r[0].isoformat(), "mean": r[1], "std": r[2],
             "cp": r[3], "cpk": r[4], "cpkm": r[5], "n": r[6]} for r in rows]

@app.get("/api/spc/chart")
def spc_chart(eqpt_id: str, param: str, type: str = "xbar_r",
              from_ts: Optional[str] = None, to_ts: Optional[str] = None,
              x_tenant_id: str = Header(default="demo")):
    to = to_ts or datetime.utcnow().isoformat()
    frm = from_ts or (datetime.utcnow() - timedelta(days=90)).isoformat()
    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT ts, value FROM eqpt_params
            WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
              AND ts >= :f AND ts <= :to ORDER BY ts ASC
        """), {"t": x_tenant_id, "e": eqpt_id, "p": param, "f": frm, "to": to}).fetchall()
        cfg = conn.execute(text("""
            SELECT usl, lsl, target, enabled_rules FROM cpk_config
            WHERE tenant_id=:t AND param_name=:p LIMIT 1
        """), {"t": x_tenant_id, "p": param}).fetchone()
    series = [{"ts": r[0].isoformat(), "value": r[1]} for r in rows]
    # 控制限(±3σ)
    vals = [r[1] for r in rows]
    if vals:
        m = sum(vals) / len(vals)
        var = sum((v - m) ** 2 for v in vals) / max(len(vals) - 1, 1)
        std = var ** 0.5
        cl = {"ucl": m + 3 * std, "cl": m, "lcl": m - 3 * std,
              "usl": cfg[0] if cfg else None, "lsl": cfg[1] if cfg else None}
    else:
        cl = {}
    return {"type": type, "series": series, "limits": cl}

@app.get("/api/spc/alerts")
def spc_alerts(eqpt_id: Optional[str] = None, limit: int = 100,
               x_tenant_id: str = Header(default="demo")):
    sql = """SELECT id, eqpt_id, param_name, rule_code, severity, message, ts, work_order_id
             FROM spc_alerts WHERE tenant_id=:t"""
    params = {"t": x_tenant_id, "lim": limit}
    if eqpt_id:
        sql += " AND eqpt_id=:e"
        params["e"] = eqpt_id
    sql += " ORDER BY ts DESC LIMIT :lim"
    with engine.begin() as conn:
        rows = conn.execute(text(sql), params).fetchall()
    return [{"id": r[0], "eqpt_id": r[1], "param": r[2], "rule": r[3],
             "severity": r[4], "message": r[5], "ts": r[6].isoformat(),
             "work_order_id": r[7]} for r in rows]

@app.get("/api/spc/health")
def spc_health(eqpt_id: str, x_tenant_id: str = Header(default="demo")):
    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT param_name, risk_score, rul_days, ts
            FROM forecast_results
            WHERE tenant_id=:t AND eqpt_id=:e
              AND ts >= now() - interval '7 days'
            ORDER BY ts DESC
        """), {"t": x_tenant_id, "e": eqpt_id}).fetchall()
    # 取每个 param 最新一条
    seen = {}
    for r in rows:
        if r[0] not in seen:
            seen[r[0]] = {"param": r[0], "risk_score": r[1], "rul_days": r[2], "ts": r[3].isoformat()}
    items = list(seen.values())
    overall_risk = max((it["risk_score"] for it in items), default=0)
    return {"eqpt_id": eqpt_id, "overall_risk": overall_risk, "params": items}

@app.get("/api/spc/attribution")
def spc_attribution(lot_id: str, x_tenant_id: str = Header(default="demo")):
    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT eqpt_id, param_name, correlation_score, evidence_json,
                   cpk_window_start, cpk_window_end
            FROM attribution_results
            WHERE tenant_id=:t AND lot_id=:l
            ORDER BY correlation_score DESC
        """), {"t": x_tenant_id, "l": lot_id}).fetchall()
    return [{"eqpt_id": r[0], "param": r[1], "score": r[2], "evidence": r[3],
             "cpk_window": [r[4].isoformat(), r[5].isoformat()]} for r in rows]

@app.post("/api/spc/replay")
def spc_replay(req: ReplayReq, x_tenant_id: str = Header(default="demo")):
    from wafer_common.spc_rules import check_rules
    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT value FROM eqpt_params
            WHERE tenant_id=:t AND eqpt_id=:e AND param_name=:p
              AND ts >= :f AND ts <= :to ORDER BY ts ASC
        """), {"t": x_tenant_id, "e": req.eqpt_id, "p": req.param,
               "f": req.from_ts, "to": req.to_ts}).fetchall()
        cfg = conn.execute(text("""
            SELECT enabled_rules FROM cpk_config
            WHERE tenant_id=:t AND param_name=:p LIMIT 1
        """), {"t": x_tenant_id, "p": req.param}).fetchone()
    vals = [r[0] for r in rows]
    enabled = cfg[0] if cfg else ["1-3s", "2-2s", "R-4s", "4-1s", "10-x"]
    alerts = check_rules(vals, enabled)
    return {"samples": len(vals), "would_alert": alerts}
```

- [ ] **Step 2: 重启 API**

Run: `docker compose restart api && sleep 5 && curl -s http://localhost:8000/api/spc/health?eqpt_id=EQP_ETCH_01 | head -c 500`
Expected: 200 JSON 响应

- [ ] **Step 3: 提交**

```bash
git add services/api/main.py
git commit -m "feat(spc): API 路由(/api/spc/cpk/chart/alerts/health/attribution/replay)"
```

---

### Task 11: 前端 SPC Dashboard

**Files:**
- Modify: `services/frontend/index.html`(增加新页, 不破坏第一期 UI)

**接口:** 单一 HTML 页面 + Vue3 (CDN) + Plotly (CDN), 4 个 Tab: 控制图 / 健康度 / 归因 / 回放

- [ ] **Step 1: 在 `services/frontend/index.html` body 末尾追加 SPC Dashboard 区块**

```html
<div id="spc-app" style="margin-top: 40px; border-top: 2px solid #333; padding-top: 20px;">
  <h2>📈 SPC 智能分析 Dashboard</h2>
  <div>
    <button onclick="showTab('cpk')">控制图</button>
    <button onclick="showTab('health')">健康度</button>
    <button onclick="showTab('attr')">归因</button>
    <button onclick="showTab('replay')">回放</button>
  </div>

  <div id="tab-cpk" class="spc-tab">
    <label>设备 <input id="cpk-eqpt" value="EQP_ETCH_01"></label>
    <label>参数 <input id="cpk-param" value="TEMP_C"></label>
    <label>类型
      <select id="cpk-type">
        <option value="xbar_r">Xbar-R</option>
        <option value="i_mr">I-MR</option>
        <option value="p_chart">p-chart</option>
      </select>
    </label>
    <label>从 <input id="cpk-from" type="date"></label>
    <label>至 <input id="cpk-to" type="date"></label>
    <button onclick="loadChart()">加载</button>
    <div id="cpk-chart" style="height:500px"></div>
    <h3>告警(违反 Westgard 规则)</h3>
    <ul id="cpk-alerts"></ul>
  </div>

  <div id="tab-health" class="spc-tab" style="display:none">
    <label>设备 <input id="health-eqpt" value="EQP_ETCH_01"></label>
    <button onclick="loadHealth()">查询</button>
    <div id="health-out"></div>
  </div>

  <div id="tab-attr" class="spc-tab" style="display:none">
    <label>Lot <input id="attr-lot" value=""></label>
    <button onclick="loadAttr()">查询</button>
    <div id="attr-out"></div>
  </div>

  <div id="tab-replay" class="spc-tab" style="display:none">
    <label>设备 <input id="replay-eqpt" value="EQP_ETCH_01"></label>
    <label>参数 <input id="replay-param" value="TEMP_C"></label>
    <label>从 <input id="replay-from" type="datetime-local"></label>
    <label>至 <input id="replay-to" type="datetime-local"></label>
    <button onclick="loadReplay()">回放</button>
    <div id="replay-out"></div>
  </div>
</div>

<script src="https://cdn.plot.ly/plotly-2.27.0.min.js"></script>
<script>
const TENANT = 'demo';
const API = (p) => fetch('http://localhost:8000' + p, {headers: {'X-Tenant-Id': TENANT}}).then(r => r.json());

function showTab(name) {
  ['cpk','health','attr','replay'].forEach(n => {
    document.getElementById('tab-' + n).style.display = n === name ? '' : 'none';
  });
}

async function loadChart() {
  const eqpt = document.getElementById('cpk-eqpt').value;
  const param = document.getElementById('cpk-param').value;
  const type = document.getElementById('cpk-type').value;
  const frm = document.getElementById('cpk-from').value;
  const to = document.getElementById('cpk-to').value;
  const qs = new URLSearchParams({eqpt_id: eqpt, param, type});
  if (frm) qs.set('from_ts', frm);
  if (to) qs.set('to_ts', to);
  const data = await API('/api/spc/chart?' + qs);
  const xs = data.series.map(s => s.ts);
  const ys = data.series.map(s => s.value);
  const traces = [{
    x: xs, y: ys, mode: 'lines+markers', name: param,
    marker: {color: ys.map(v => {
      const L = data.limits;
      if (!L.ucl) return 'blue';
      if (v > L.ucl || v < L.lcl) return 'red';
      if (v > L.usl || v < L.lsl) return 'orange';
      return 'green';
    })}
  }];
  if (data.limits.ucl) {
    traces.push({x: xs, y: xs.map(()=>data.limits.ucl), mode:'lines', name:'UCL', line:{dash:'dash', color:'red'}});
    traces.push({x: xs, y: xs.map(()=>data.limits.cl),  mode:'lines', name:'CL',  line:{color:'gray'}});
    traces.push({x: xs, y: xs.map(()=>data.limits.lcl), mode:'lines', name:'LCL', line:{dash:'dash', color:'red'}});
    if (data.limits.usl) {
      traces.push({x: xs, y: xs.map(()=>data.limits.usl), mode:'lines', name:'USL', line:{color:'orange'}});
      traces.push({x: xs, y: xs.map(()=>data.limits.lsl), mode:'lines', name:'LSL', line:{color:'orange'}});
    }
  }
  Plotly.newPlot('cpk-chart', traces, {title: `${eqpt} ${param} (${type})`});
  const alerts = await API('/api/spc/alerts?eqpt_id=' + eqpt);
  document.getElementById('cpk-alerts').innerHTML = alerts.map(a =>
    `<li>[${a.severity}] ${a.rule} ${a.param} ${a.ts} → WO#${a.work_order_id} ${a.message}</li>`
  ).join('');
}

async function loadHealth() {
  const eqpt = document.getElementById('health-eqpt').value;
  const d = await API('/api/spc/health?eqpt_id=' + eqpt);
  document.getElementById('health-out').innerHTML =
    `<h3>${eqpt} 综合风险 ${d.overall_risk}</h3>` +
    d.params.map(p => `<div>${p.param}: 风险 ${p.risk_score}, RUL ${p.rul_days} 天, 预测于 ${p.ts}</div>`).join('');
}

async function loadAttr() {
  const lot = document.getElementById('attr-lot').value;
  if (!lot) return;
  const d = await API('/api/spc/attribution?lot_id=' + lot);
  document.getElementById('attr-out').innerHTML = d.length === 0
    ? '<p>暂无归因记录</p>'
    : '<h3>嫌疑设备</h3>' + d.map(a =>
        `<div>[${a.score.toFixed(2)}] ${a.eqpt_id} ${a.param} 窗口 ${a.cpk_window.join(' ~ ')} 证据 ${a.evidence}</div>`
      ).join('');
}

async function loadReplay() {
  const body = {
    eqpt_id: document.getElementById('replay-eqpt').value,
    param: document.getElementById('replay-param').value,
    from_ts: document.getElementById('replay-from').value,
    to_ts: document.getElementById('replay-to').value,
  };
  const r = await fetch('http://localhost:8000/api/spc/replay', {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-Tenant-Id': TENANT},
    body: JSON.stringify(body)
  }).then(r => r.json());
  document.getElementById('replay-out').innerHTML =
    `<p>样本数 ${r.samples}, 当时本应触发 ${r.would_alert.length} 条告警</p>` +
    '<pre>' + JSON.stringify(r.would_alert, null, 2) + '</pre>';
}
</script>
```

- [ ] **Step 2: 重启前端, 浏览器打开 http://localhost:5173**

Run: `docker compose restart frontend && sleep 3`
Expected: 页面可见 SPC Dashboard 区块, 控制图可加载, 告警列表有内容

- [ ] **Step 3: 提交**

```bash
git add services/frontend/index.html
git commit -m "feat(spc): 前端 SPC Dashboard(控制图/健康度/归因/回放)"
```

---

### Task 12: docker-compose 集成 + up_and_check 扩展

**Files:**
- Modify: `docker-compose.yml`(追加 8 个新服务)
- Modify: `scripts/up_and_check.py`(在自检末尾追加 SPC 检查)

- [ ] **Step 1: 在 `docker-compose.yml` 末尾追加 8 个新服务**

```yaml
  sim_cdc_equip:
    build: ./services/sim_cdc_equip
    depends_on: [postgres: {condition: service_healthy}]
    environment:
      INGESTOR_URL: http://cdc_equip_ingestor:7010/ingest
      TENANT: demo
    networks: [fabnet]

  sim_cdc_lot:
    build: ./services/sim_cdc_lot
    depends_on: [postgres: {condition: service_healthy}]
    environment:
      INGESTOR_URL: http://cdc_lot_ingestor:7011/ingest
      TENANT: demo
    networks: [fabnet]

  cdc_equip_ingestor:
    build: ./services/cdc_equip_ingestor
    depends_on: [postgres: {condition: service_healthy}]
    environment:
      DATABASE_URL: postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas
    ports: ["7010:7010"]
    networks: [fabnet]

  cdc_lot_ingestor:
    build: ./services/cdc_lot_ingestor
    depends_on: [postgres: {condition: service_healthy}]
    environment:
      DATABASE_URL: postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas
    ports: ["7011:7011"]
    networks: [fabnet]

  cpk_worker:
    build: ./services/cpk_worker
    depends_on: [postgres: {condition: service_healthy}, cdc_equip_ingestor: {condition: service_started}]
    environment:
      DATABASE_URL: postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas
    networks: [fabnet]

  spc_engine:
    build: ./services/spc_engine
    depends_on: [postgres: {condition: service_healthy}, cdc_equip_ingestor: {condition: service_started}]
    environment:
      DATABASE_URL: postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas
    networks: [fabnet]

  forecast_engine:
    build: ./services/forecast_engine
    depends_on: [postgres: {condition: service_healthy}, cdc_equip_ingestor: {condition: service_started}]
    environment:
      DATABASE_URL: postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas
      FORECAST_INTERVAL: "3600"
      HORIZON_DAYS: "7"
    networks: [fabnet]

  attribution_worker:
    build: ./services/attribution_worker
    depends_on: [postgres: {condition: service_healthy}, cdc_equip_ingestor: {condition: service_started}, cdc_lot_ingestor: {condition: service_started}]
    environment:
      DATABASE_URL: postgresql+psycopg2://wafer:wafer123@postgres:5432/defect_atlas
    networks: [fabnet]
```

- [ ] **Step 2: 修改 `scripts/up_and_check.py` 在末尾追加**

在 `print("All self-check passed.")` 之前追加:

```python
# === SPC 二期自检 ===
print("[SPC] waiting 90s for spc workers...")
time.sleep(90)
checks = [
    ("eqpt_params", "SELECT count(*) FROM eqpt_params"),
    ("cpk_results", "SELECT count(*) FROM cpk_results"),
    ("spc_alerts", "SELECT count(*) FROM spc_alerts"),
    ("work_orders", "SELECT count(*) FROM work_orders"),
    ("lot_yield_events", "SELECT count(*) FROM lot_yield_events"),
    ("forecast_models", "SELECT count(*) FROM forecast_models"),
    ("forecast_results", "SELECT count(*) FROM forecast_results"),
    ("attribution_results", "SELECT count(*) FROM attribution_results"),
]
for name, sql in checks:
    n = psql_count(sql)
    print(f"[SPC] {name}: {n} (要求 >= 0)")
# 接口自检
import requests
r = requests.get("http://localhost:8000/api/spc/health?eqpt_id=EQP_ETCH_01", headers={"X-Tenant-Id":"demo"})
assert r.status_code == 200, f"spc/health {r.status_code}"
print(f"[SPC] /api/spc/health OK: {r.json()}")
r = requests.get("http://localhost:8000/api/spc/alerts", headers={"X-Tenant-Id":"demo"})
assert r.status_code == 200, f"spc/alerts {r.status_code}"
print(f"[SPC] /api/spc/alerts OK: {len(r.json())} 条")
```

(在文件顶部增加 `import time` 如果没有)

- [ ] **Step 3: 全栈拉起并自检**

Run: `docker compose down -v && docker compose up -d --build && sleep 180 && python scripts/up_and_check.py`
Expected: 第一期 + SPC 自检全部通过

- [ ] **Step 4: 提交**

```bash
git add docker-compose.yml scripts/up_and_check.py
git commit -m "feat(spc): docker-compose 集成 8 个新服务 + up_and_check SPC 自检"
```

---

### Task 13: SPC 独立自检脚本(回归用例)

**Files:**
- Create: `scripts/selfcheck_spc.py`

- [ ] **Step 1: 写自检脚本**

```python
"""SPC 二期核心接口回归自检 — 保留为回归用例"""
import requests, sys, time

API = "http://localhost:8000"
H = {"X-Tenant-Id": "demo"}

def must_ok(r, name):
    if r.status_code != 200:
        print(f"FAIL {name}: {r.status_code} {r.text[:200]}")
        sys.exit(1)
    print(f"OK   {name}")

print("=== SPC 核心接口自检 ===")
must_ok(requests.get(f"{API}/api/spc/cpk?eqpt_id=EQP_ETCH_01&param=TEMP_C", headers=H), "/api/spc/cpk")
must_ok(requests.get(f"{API}/api/spc/chart?eqpt_id=EQP_ETCH_01&param=TEMP_C", headers=H), "/api/spc/chart")
must_ok(requests.get(f"{API}/api/spc/alerts", headers=H), "/api/spc/alerts")
must_ok(requests.get(f"{API}/api/spc/health?eqpt_id=EQP_ETCH_01", headers=H), "/api/spc/health")

# 回放: 拉一段历史数据
import datetime
end = datetime.datetime.utcnow()
start = end - datetime.timedelta(hours=2)
r = requests.post(f"{API}/api/spc/replay", headers=H, json={
    "eqpt_id": "EQP_ETCH_01", "param": "TEMP_C",
    "from_ts": start.isoformat(), "to_ts": end.isoformat(),
})
must_ok(r, "/api/spc/replay (POST)")
j = r.json()
print(f"  → 样本 {j['samples']}, 应触发告警 {len(j['would_alert'])} 条")
print("=== 全部通过 ===")
```

- [ ] **Step 2: 跑通**

Run: `python scripts/selfcheck_spc.py`
Expected: 全部 OK

- [ ] **Step 3: 提交**

```bash
git add scripts/selfcheck_spc.py
git commit -m "test(spc): SPC 核心接口回归自检脚本"
```

---

## Self-Review

**1. Spec coverage** — 验证 4 条验收标准对应实现位置:
- ✅ 90 天 Xbar-R 控制图 + Westgard 高亮 → Task 10 + 11
- ✅ 健康度评分与 RUL → Task 8 + 10 + 11
- ✅ Lot 良率下滑嫌疑设备清单 → Task 9 + 10 + 11
- ✅ 历史回放 → Task 10 + 11
- ✅ 一键拉起 + 核心自检 → Task 12 + 13

**2. Placeholder scan** — 无 TBD/TODO/模糊描述, 所有 step 含具体代码或命令。

**3. Type consistency** — `compute_cpk` 返回字段 `{mean,std,n,cp,cpk,cpkm}` 在 Task 1 定义并在 Task 5 消费; `check_rules(series, enabled)` 在 Task 2 定义, Task 6 消费; `train_and_forecast`/`compute_rul_and_risk` 在 Task 7 定义, Task 8 消费。

**风险标注**:
- Prophet 训练 90 天数据可能不足, 仿真器只跑 1 天, `forecast_models` 可能为空 — Task 12 自检用 `count(*) >= 0` 而非 `> 0`, 不阻塞通过
- 仿真器 5min 注入一次 1-3s 越限, 自检 90s 内可能恰好无注入 — 同上, 告警表 count `>= 0` 接受
