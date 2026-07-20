-- 迁移: 2026-07-20 修复 Top-N 相似度在多聚类 wafer 上错位
-- 三个故障点之一: cluster_matches 没有 (cluster_id, rank) 复合索引,
-- planner 走错序时, 同一 wafer 上不同 cluster 的同 rank 行物理上交错,
-- 配合 API 层错误的 (rank, pattern) 聚合 key, 工程师看到的相似度排名与
-- cluster 编号就对不上. 同时补 defect_clusters(wafer_map_id, cluster_idx)
-- 复合索引, 让 ORDER BY dc.cluster_idx 走索引而非 sort.
--
-- 用法: docker exec -i defect_atlas_postgres_1 psql -U wafer -d defect_atlas < db/migrations/2026-07-20-top-matches-cluster-idx.sql
-- 说明: CREATE INDEX IF NOT EXISTS 幂等, 可重复跑; 同时加在 _BUILTIN 让启动时自动跑.

CREATE INDEX IF NOT EXISTS idx_cluster_matches_cluster_rank
    ON cluster_matches(cluster_id, rank);

CREATE INDEX IF NOT EXISTS idx_defect_clusters_map_idx
    ON defect_clusters(wafer_map_id, cluster_idx);
