-- 迁移: 2026-07-20 修复同 wafer 多扫描被静默丢弃
-- 用法: docker exec -i defect_atlas_postgres_1 psql -U wafer -d defect_atlas < db/migrations/2026-07-20-wafer-map-dedupe.sql
-- 说明: ADD COLUMN IF NOT EXISTS 幂等, 可重复跑; DO $$ 块是存量数据回填
-- 注意: 主库已有数据会被"最新一张留 primary, 其余标 superseded"修复
-- 同一 wafer 多次扫描的合并缺陷点不会回填到主图 (历史 defect 留在原 wafer_map 里,
-- 追溯接口仍能看到); 后续新扫描会按 dedupe 逻辑合并 defects 到新主图

ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS scan_seq INT NOT NULL DEFAULT 1;
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS is_primary BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS superseded_by UUID REFERENCES wafer_maps(id);
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS merged_defect_count INT NOT NULL DEFAULT 0;
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS merged_from_count INT NOT NULL DEFAULT 0;
ALTER TABLE wafer_maps ADD COLUMN IF NOT EXISTS dedupe_note TEXT;
CREATE INDEX IF NOT EXISTS idx_wafer_maps_primary ON wafer_maps(wafer_id, is_primary);
CREATE INDEX IF NOT EXISTS idx_wafer_maps_wafer_seq ON wafer_maps(wafer_id, scan_seq DESC);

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
