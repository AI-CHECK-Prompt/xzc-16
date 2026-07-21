-- 迁移: 2026-07-21 修复 Lot 良率滚动窗口切碎 + 归因聚合
-- 原因: 旧 attribution_worker 用 date_trunc('hour') 静态切 30min 桶, 长 Lot
--       (2h 量级) 被切成 4 个独立 30min 桶, 整段持续良率下跌被切碎成多段
--       "轻微下降", 归因打分窗口级粒度下永远凑不出 0.5+ 高置信度, 根因设备
--       漏报到 Top-3 之外. 配套的 DELETE+INSERT 24h 去重逻辑更雪上加霜 —
--       同一 (lot, eqpt, param) 只保留 1 条, 但保留的是"本次 tick 命中的
--       某一对窗口", 真正根因设备的窗口在多轮循环中被覆盖丢失.
-- 改造:
--   1) lot_yield_rolling 改为 Lot 事件段聚合 (gap-based, 默认 30min 切段)
--      同 Lot+同设备, 事件间隔 > 30min 才切段. 2h 持续良率事件聚合为 1 段.
--   2) 新增打分项: lot_process_drop (整 Lot 加工的良率峰谷差, 治本项),
--      取代原来"窗口级 yield_drop"为主的状态. 权重 0.5.
--   3) attribution_results 加唯一约束, worker 改 UPSERT 保留最高分,
--      不再 DELETE+INSERT 覆盖根因设备的窗口.
--   4) 清空旧 lot_yield_rolling (按整点切桶的脏数据), 由新 worker 按
--      事件段重灌.
--
-- 用法: docker exec -i defect_atlas_postgres_1 psql -U wafer -d defect_atlas \
--         < db/migrations/2026-07-21-attribution-segmentation.sql
-- 说明: 全语句幂等, 可重复跑. 同时放进 services/common/wafer_common/migrate.py
--       的 _BUILTIN 让启动时自动应用.

-- 1) lot_yield_rolling 加新字段 (段级事件统计)
ALTER TABLE lot_yield_rolling
    ADD COLUMN IF NOT EXISTS min_yield DOUBLE PRECISION;
ALTER TABLE lot_yield_rolling
    ADD COLUMN IF NOT EXISTS event_n INT;
ALTER TABLE lot_yield_rolling
    ADD COLUMN IF NOT EXISTS span_seconds INT;

-- 2) 清空旧的"整点切桶"数据, 由新 worker 按 Lot 事件段重灌
--    (lot_yield_rolling 是缓存表, 源数据是 lot_yield_events, 无损)
TRUNCATE lot_yield_rolling;

-- 3) 加唯一约束: 同 Lot+设备+段起点 = 唯一
CREATE UNIQUE INDEX IF NOT EXISTS uq_lot_yield_rolling_seg
    ON lot_yield_rolling (tenant_id, lot_id, eqpt_id, window_start);

-- 4) attribution_results 加唯一约束: 同 Lot+设备+参数 = 唯一 (UPSERT 用)
CREATE UNIQUE INDEX IF NOT EXISTS uq_attribution_lot_eqpt_param
    ON attribution_results (tenant_id, lot_id, eqpt_id, param_name);
