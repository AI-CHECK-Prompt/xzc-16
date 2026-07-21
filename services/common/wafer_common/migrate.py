"""
启动时幂等迁移: 在已有 DB 上应用 schema 增量, 不依赖 docker-entrypoint-initdb.d
- 列出所有 sql 块, 每块以 -- @migration 开头分隔
- 用 schema_migrations 表记录已应用的 migration_id
- 同一 migration 不会跑两次
"""
import os
from pathlib import Path

from sqlalchemy import text

from .db import get_engine
from .logging import get_logger

log = get_logger("migrate")

_MIGRATIONS_DIR = Path(__file__).resolve().parent.parent.parent / "db" / "migrations"

# 内置迁移 (按顺序, 早 -> 晚). 任何与本文件同仓库的迁移 SQL 都可以放进来
_BUILTIN = [
    (
        "2026-07-20-wafer-map-dedupe",
        """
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
        """,
    ),
    (
        "2026-07-20-top-matches-cluster-idx",
        """
        CREATE INDEX IF NOT EXISTS idx_cluster_matches_cluster_rank
            ON cluster_matches(cluster_id, rank);
        CREATE INDEX IF NOT EXISTS idx_defect_clusters_map_idx
            ON defect_clusters(wafer_map_id, cluster_idx);
        """,
    ),
    (
        "2026-07-21-attribution-segmentation",
        """
        -- Lot 良率切碎 + 归因聚合 (SPC 第二期归因修复)
        ALTER TABLE lot_yield_rolling
            ADD COLUMN IF NOT EXISTS min_yield DOUBLE PRECISION;
        ALTER TABLE lot_yield_rolling
            ADD COLUMN IF NOT EXISTS event_n INT;
        ALTER TABLE lot_yield_rolling
            ADD COLUMN IF NOT EXISTS span_seconds INT;
        TRUNCATE lot_yield_rolling;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_lot_yield_rolling_seg
            ON lot_yield_rolling (tenant_id, lot_id, eqpt_id, window_start);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_attribution_lot_eqpt_param
            ON attribution_results (tenant_id, lot_id, eqpt_id, param_name);
        """,
    ),
]


def _load_filesystem_migrations():
    """从 db/migrations/ 目录读 .sql 文件, 文件名 (去除 .sql) 作为 migration_id"""
    out = []
    if not _MIGRATIONS_DIR.exists():
        return out
    for p in sorted(_MIGRATIONS_DIR.glob("*.sql")):
        out.append((p.stem, p.read_text(encoding="utf-8")))
    return out


def apply_pending():
    """应用所有未跑过的迁移. 已应用的会被跳过."""
    engine = get_engine()
    all_migrations = _BUILTIN + [
        m for m in _load_filesystem_migrations()
        if m[0] not in {b[0] for b in _BUILTIN}
    ]
    with engine.begin() as conn:
        # 建迁移表
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "  id VARCHAR(128) PRIMARY KEY,"
            "  applied_at TIMESTAMPTZ NOT NULL DEFAULT now()"
            ")"
        ))
        rows = conn.execute(text("SELECT id FROM schema_migrations")).all()
        applied = {r[0] for r in rows}
        for mid, sql in all_migrations:
            if mid in applied:
                continue
            log.info(f"applying migration: {mid}")
            conn.execute(text(sql))
            conn.execute(
                text("INSERT INTO schema_migrations(id) VALUES (:i)"),
                {"i": mid},
            )
            log.info(f"migration applied: {mid}")
    log.info(f"migrations ok, {len(all_migrations)} total, {len(applied)} already applied")
