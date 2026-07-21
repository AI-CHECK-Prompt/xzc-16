-- ============================================================
-- SPC 第二期 Schema
-- 范围: 工艺参数时序 + Cpk 配置 + SPC 规则/告警/工单
--      + Lot 良率 + 预测模型/结果 + 归因
-- 多租户: 所有表带 tenant_id
-- ============================================================

-- 设备工艺参数时序(1Hz 采样)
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
CREATE INDEX IF NOT EXISTS idx_spc_alerts_eqpt
    ON spc_alerts (tenant_id, eqpt_id, ts DESC);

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
CREATE INDEX IF NOT EXISTS idx_work_orders_eqpt
    ON work_orders (tenant_id, eqpt_id, created_at DESC);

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

-- Lot 良率滚动均值
CREATE TABLE IF NOT EXISTS lot_yield_rolling (
    id BIGSERIAL PRIMARY KEY,
    tenant_id VARCHAR(32) NOT NULL,
    lot_id VARCHAR(64) NOT NULL,
    eqpt_id VARCHAR(64),
    window_start TIMESTAMPTZ NOT NULL,
    window_end TIMESTAMPTZ NOT NULL,
    mean_yield DOUBLE PRECISION,
    std_yield DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS idx_lot_yield_rolling_eqpt
    ON lot_yield_rolling (tenant_id, eqpt_id, window_end DESC);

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
    ON forecast_results (tenant_id, eqpt_id, param_name, ts DESC);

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
CREATE INDEX IF NOT EXISTS idx_attribution_lot
    ON attribution_results (tenant_id, lot_id, correlation_score DESC);

-- ============================================================
-- 种子数据
-- ============================================================

INSERT INTO spc_rules (code, name, description, k_value, n_consecutive, severity) VALUES
  ('1-3s', '1-3 Sigma',  '单点超出 ±3σ 控制限',  3.0,  1, 'P2'),
  ('2-2s', '2-2 Sigma',  '连续 2 点同侧超出 ±2σ', 2.0,  2, 'P3'),
  ('R-4s', 'R-4 Sigma',  '相邻 2 点极差 ≥ 4σ',    4.0,  2, 'P2'),
  ('4-1s', '4-1 Sigma',  '连续 4 点同侧超出 ±1σ', 1.0,  4, 'P3'),
  ('10-x', '10-x',       '连续 10 点落在均值同侧', NULL, 10, 'P3')
ON CONFLICT (code) DO NOTHING;

-- 演示用 Cpk 配置: 每租户 1 产品 × 4 工序 × 1 关键参数
INSERT INTO cpk_config (tenant_id, product, step, param_name, usl, lsl, target, sample_size, window_min) VALUES
  ('demo', 'PROD_A', 'ETCH',  'TEMP_C',   120.0,  80.0, 100.0, 5, 60),
  ('demo', 'PROD_A', 'ETCH',  'PRESS_MT', 100.0,  20.0,  60.0, 5, 60),
  ('demo', 'PROD_A', 'CMP',   'TEMP_C',   150.0, 100.0, 125.0, 5, 60),
  ('demo', 'PROD_A', 'CMP',   'PRESS_MT',  80.0,  20.0,  50.0, 5, 60),
  ('demo', 'PROD_A', 'LITHO', 'TEMP_C',   110.0,  70.0,  90.0, 5, 60),
  ('demo', 'PROD_A', 'LITHO', 'RF_POWER', 300.0, 100.0, 200.0, 5, 60),
  ('demo', 'PROD_A', 'IMPL',  'GAS_FLOW',  50.0,  10.0,  30.0, 5, 60),
  ('demo', 'PROD_A', 'IMPL',  'RF_POWER', 250.0,  50.0, 150.0, 5, 60)
ON CONFLICT (tenant_id, product, step, param_name) DO NOTHING;
