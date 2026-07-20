-- 晶圆缺陷图谱平台 - 第一期主库 schema
-- 多租户隔离: 几乎所有业务表带 tenant_id, API 层用 SQLAlchemy event 自动注入过滤

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS tenants (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code            VARCHAR(64) UNIQUE NOT NULL,    -- 租户短码, 用于 header 路由
    name            VARCHAR(128) NOT NULL,
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS recipes (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    rms_id          VARCHAR(64) NOT NULL,           -- RMS 主键
    product         VARCHAR(64) NOT NULL,
    version         VARCHAR(32) NOT NULL,
    params          JSONB,
    created_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, rms_id, version)
);

CREATE TABLE IF NOT EXISTS equipment (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    eam_id          VARCHAR(64) NOT NULL,
    name            VARCHAR(128) NOT NULL,
    model           VARCHAR(64),
    stage           VARCHAR(32),                    -- 工序
    status          VARCHAR(16) DEFAULT 'IDLE',
    updated_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, eam_id)
);

CREATE TABLE IF NOT EXISTS operators (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    badge_no        VARCHAR(32) NOT NULL,
    name            VARCHAR(64) NOT NULL,
    shift           VARCHAR(16),                    -- A/B/C 班
    UNIQUE(tenant_id, badge_no)
);

CREATE TABLE IF NOT EXISTS lots (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    lot_no          VARCHAR(64) NOT NULL,
    product         VARCHAR(64) NOT NULL,
    started_at      TIMESTAMPTZ,
    finished_at     TIMESTAMPTZ,
    yield_pct       NUMERIC(5,2),                   -- 0~100
    status          VARCHAR(16) DEFAULT 'RUNNING',
    UNIQUE(tenant_id, lot_no)
);

CREATE TABLE IF NOT EXISTS wafers (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    lot_id          UUID NOT NULL REFERENCES lots(id),
    wafer_no        INT NOT NULL,                   -- 在 Lot 中的片号
    eqpt_id         UUID REFERENCES equipment(id),
    recipe_id       UUID REFERENCES recipes(id),
    yield_pct       NUMERIC(5,2),
    scanned_at      TIMESTAMPTZ,
    UNIQUE(lot_id, wafer_no)
);

CREATE TABLE IF NOT EXISTS wafer_maps (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    wafer_id        UUID NOT NULL REFERENCES wafers(id),
    source          VARCHAR(16) NOT NULL,           -- HSMS / S14F1
    minio_path      VARCHAR(256) NOT NULL,          -- 对象存储 key
    width           INT NOT NULL,
    height          INT NOT NULL,
    defect_count    INT NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ DEFAULT now(),
    -- 多扫描去重字段 (2026-07-20 修复: 同 wafer 多次扫描只保留一张主图聚类)
    scan_seq        INT NOT NULL DEFAULT 1,         -- 同一 wafer 的扫描序号, 1-based
    is_primary      BOOLEAN NOT NULL DEFAULT TRUE,  -- 是否当前主图 (聚类/匹配/像素图都走它)
    superseded_by   UUID REFERENCES wafer_maps(id),-- 若被替代, 指向替代它的 wafer_map
    merged_defect_count INT NOT NULL DEFAULT 0,     -- 合并后主图的有效 defect 总数
    merged_from_count   INT NOT NULL DEFAULT 0,     -- 本主图合并自多少张 superseded 图
    dedupe_note     TEXT                            -- 合并原因/扫描班次等
);

CREATE INDEX IF NOT EXISTS idx_wafer_maps_primary ON wafer_maps(wafer_id, is_primary);
CREATE INDEX IF NOT EXISTS idx_wafer_maps_wafer_seq ON wafer_maps(wafer_id, scan_seq DESC);

-- 幂等迁移: 兼容已有 DB (postgres 9.6+ 支持 ADD COLUMN IF NOT EXISTS)
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS scan_seq INT NOT NULL DEFAULT 1;
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS is_primary BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS superseded_by UUID REFERENCES wafer_maps(id);
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS merged_defect_count INT NOT NULL DEFAULT 0;
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS merged_from_count INT NOT NULL DEFAULT 0;
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS dedupe_note TEXT;
CREATE INDEX IF NOT EXISTS idx_wafer_maps_primary ON wafer_maps(wafer_id, is_primary);
CREATE INDEX IF NOT EXISTS idx_wafer_maps_wafer_seq ON wafer_maps(wafer_id, scan_seq DESC);

-- 存量数据修复: 每个 wafer 只保留 created_at 最新一张为 primary, 其余标 superseded
DO $$
DECLARE
    w RECORD;
    keep_id UUID;
    seq INT;
    sup RECORD;
BEGIN
    FOR w IN SELECT DISTINCT wafer_id FROM wafer_maps LOOP
        SELECT id INTO keep_id
        FROM wafer_maps
        WHERE wafer_id = w.wafer_id
        ORDER BY created_at DESC, id DESC
        LIMIT 1;
        -- 重新计算 scan_seq
        seq := 0;
        FOR sup IN
            SELECT id FROM wafer_maps
            WHERE wafer_id = w.wafer_id
            ORDER BY created_at ASC, id ASC
        LOOP
            seq := seq + 1;
            IF sup.id = keep_id THEN
                UPDATE wafer_maps
                SET scan_seq = seq,
                    is_primary = TRUE,
                    superseded_by = NULL,
                    merged_from_count = (
                        SELECT COUNT(*) FROM wafer_maps wm2
                        WHERE wm2.wafer_id = w.wafer_id AND wm2.id <> keep_id
                    )
                WHERE id = sup.id;
            ELSE
                UPDATE wafer_maps
                SET scan_seq = seq,
                    is_primary = FALSE,
                    superseded_by = keep_id
                WHERE id = sup.id;
            END IF;
        END LOOP;
    END LOOP;
END $$;

CREATE TABLE IF NOT EXISTS defects (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    wafer_map_id    UUID NOT NULL REFERENCES wafer_maps(id),
    x               INT NOT NULL,
    y               INT NOT NULL,
    class_code      INT NOT NULL,                   -- 缺陷分类码
    size_um         NUMERIC(8,2),
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_defects_map ON defects(wafer_map_id);

CREATE TABLE IF NOT EXISTS defect_clusters (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    wafer_map_id    UUID NOT NULL REFERENCES wafer_maps(id),
    cluster_idx     INT NOT NULL,                   -- 同一张 wafer 内的序号
    pattern         VARCHAR(16) NOT NULL,           -- Ring / Cluster / Edge / Line / Scratch / Random
    score           NUMERIC(5,2) NOT NULL,         -- 置信度
    defect_count    INT NOT NULL,
    bbox_x          INT, bbox_y                    INT, bbox_w INT, bbox_h INT,
    corrected       BOOLEAN DEFAULT FALSE,          -- 是否被人工修正过
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_clusters_map ON defect_clusters(wafer_map_id);

-- 聚类样本特征库(用于 Top-N 相似度比对)
CREATE TABLE IF NOT EXISTS cluster_samples (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    pattern         VARCHAR(16) NOT NULL,           -- 主类
    feature_vec     JSONB NOT NULL,                 -- 直方图 + 几何特征
    label           VARCHAR(64),                    -- 工程师标注意外失效描述
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cluster_matches (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    cluster_id      UUID NOT NULL REFERENCES defect_clusters(id),
    sample_id       UUID NOT NULL REFERENCES cluster_samples(id),
    similarity      NUMERIC(5,3) NOT NULL,          -- 0~1
    rank            INT NOT NULL,
    UNIQUE(cluster_id, sample_id)
);

-- 批次流转事件(MES/EAM/RMS CDC 合并写入)
CREATE TABLE IF NOT EXISTS lot_events (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    lot_id          UUID NOT NULL REFERENCES lots(id),
    wafer_id        UUID REFERENCES wafers(id),
    eqpt_id         UUID REFERENCES equipment(id),
    recipe_id       UUID REFERENCES recipes(id),
    op_id           UUID REFERENCES operators(id),
    stage           VARCHAR(32) NOT NULL,
    event_ts        TIMESTAMPTZ NOT NULL,
    payload         JSONB
);

CREATE INDEX IF NOT EXISTS idx_lot_events_lot ON lot_events(lot_id, event_ts);
CREATE INDEX IF NOT EXISTS idx_lot_events_wafer ON lot_events(wafer_id, event_ts);

-- 人工修正回流记录
CREATE TABLE IF NOT EXISTS human_corrections (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    cluster_id      UUID NOT NULL REFERENCES defect_clusters(id),
    original_pattern VARCHAR(16) NOT NULL,
    corrected_pattern VARCHAR(16) NOT NULL,
    corrected_by    VARCHAR(64) NOT NULL,           -- 操作员工号
    note            TEXT,
    created_at      TIMESTAMPTZ DEFAULT now()
);

-- 默认租户(用于自检)
INSERT INTO tenants(code, name) VALUES ('demo', 'Demo Fab') ON CONFLICT (code) DO NOTHING;
