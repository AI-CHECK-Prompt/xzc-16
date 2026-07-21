-- 一键验证 2026-07-21-attribution-segmentation migration 已应用
-- 跑法: docker exec -i defect_atlas_postgres_1 psql -U wafer -d defect_atlas < scripts/_verify_attribution_migration.sql

\echo === 1. migration 已记录? ===
SELECT id, applied_at FROM schema_migrations
 WHERE id = '2026-07-21-attribution-segmentation';

\echo
\echo === 2. lot_yield_rolling 新字段存在? ===
SELECT column_name, data_type
  FROM information_schema.columns
 WHERE table_name = 'lot_yield_rolling'
   AND column_name IN ('min_yield', 'event_n', 'span_seconds')
 ORDER BY column_name;

\echo
\echo === 3. lot_yield_rolling 唯一约束? ===
SELECT indexname, indexdef
  FROM pg_indexes
 WHERE tablename = 'lot_yield_rolling'
   AND indexname = 'uq_lot_yield_rolling_seg';

\echo
\echo === 4. attribution_results 唯一约束? ===
SELECT indexname, indexdef
  FROM pg_indexes
 WHERE tablename = 'attribution_results'
   AND indexname = 'uq_attribution_lot_eqpt_param';

\echo
\echo === 5. 当前 lot_yield_rolling 数据 (修复后应无脏"整点切桶"残留) ===
SELECT tenant_id, lot_id, eqpt_id,
       window_start, window_end,
       ROUND(mean_yield::numeric, 2) AS mean_y,
       ROUND(min_yield::numeric, 2) AS min_y,
       event_n, span_seconds
  FROM lot_yield_rolling
 ORDER BY window_end DESC LIMIT 20;
