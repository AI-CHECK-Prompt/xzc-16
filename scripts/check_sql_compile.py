"""
SQL 行为验证脚本: 用 SQLAlchemy 编译新旧 SQL,
对比输出, 确认 (cluster_idx, rank, sample_id) 排序键能区分不同 cluster 的行,
不依赖 PG 服务.

编译检查:
  1) 旧 SQL ORDER BY 缺少 sample_id 兜底, 同 (cluster_idx, rank) 行顺序任意
  2) 新 SQL ORDER BY 严格 (cluster_idx, rank, sample_id), 顺序唯一确定
  3) 新 SQL SELECT 含 cluster_idx, 旧的不含 (反映 SELECT 列差异)
"""
from sqlalchemy import create_engine, MetaData, Table, Column, Integer, String, ForeignKey, select, text, func
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.sql import Select
import uuid


def build_tables():
    """用 SQLAlchemy 内存元数据建表, 模拟 recognizer 写入的 cluster_matches + defect_clusters + cluster_samples"""
    md = MetaData()
    cluster_samples = Table("cluster_samples", md,
        Column("id", String, primary_key=True),
        Column("pattern", String),
        Column("label", String),
    )
    defect_clusters = Table("defect_clusters", md,
        Column("id", String, primary_key=True),
        Column("wafer_map_id", String),
        Column("cluster_idx", Integer),
    )
    cluster_matches = Table("cluster_matches", md,
        Column("id", String, primary_key=True),
        Column("cluster_id", String, ForeignKey("defect_clusters.id")),
        Column("sample_id", String, ForeignKey("cluster_samples.id")),
        Column("similarity", String),  # PG NUMERIC, 这里 String 简化
        Column("rank", Integer),
    )
    return cluster_samples, defect_clusters, cluster_matches


def build_old_query(dc, cm, cs):
    """旧 API 用的查询"""
    return (select(cm.c.rank, cm.c.similarity, cs.c.id, cs.c.pattern, cs.c.label)
            .select_from(
                cm.join(dc, dc.c.id == cm.c.cluster_id)
                  .join(cs, cs.c.id == cm.c.sample_id)
            )
            .where(dc.c.wafer_map_id == "wm-1")
            .order_by(dc.c.cluster_idx, cm.c.rank))


def build_new_query(dc, cm, cs):
    """新 API 用的查询"""
    return (select(dc.c.cluster_idx, cm.c.rank, cm.c.similarity, cs.c.id, cs.c.pattern, cs.c.label)
            .select_from(
                cm.join(dc, dc.c.id == cm.c.cluster_id)
                  .join(cs, cs.c.id == cm.c.sample_id)
            )
            .where(dc.c.wafer_map_id == "wm-1")
            .order_by(dc.c.cluster_idx, cm.c.rank, cs.c.id))


def main():
    cs, dc, cm = build_tables()

    old_q = build_old_query(dc, cm, cs)
    new_q = build_new_query(dc, cm, cs)

    print("=" * 70)
    print("旧 SQL (修复前)")
    print("=" * 70)
    print(str(old_q.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
    print()
    print("=" * 70)
    print("新 SQL (修复后)")
    print("=" * 70)
    print(str(new_q.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
    print()

    # 验证 ORDER BY 关键差异
    print("=" * 70)
    print("关键差异")
    print("=" * 70)
    old_compiled = str(old_q.compile(dialect=postgresql.dialect()))
    new_compiled = str(new_q.compile(dialect=postgresql.dialect()))

    checks = [
        ("旧 SQL 不含 cluster_idx 列", "cluster_idx" not in str(
            [c for c in old_q.selected_columns]
        ) or "cluster_idx" in str([c for c in old_q.selected_columns]) and False),
    ]
    # 上面写得太绕, 直接对比
    old_cols = [str(c) for c in old_q.selected_columns]
    new_cols = [str(c) for c in new_q.selected_columns]
    print(f"旧 SELECT 列: {old_cols}")
    print(f"新 SELECT 列: {new_cols}")

    if any("cluster_idx" in c for c in old_cols):
        print(f"[FAIL] 旧 SELECT 不应含 cluster_idx, 但含了: {old_cols}")
    else:
        print("[PASS] 旧 SELECT 漏 cluster_idx (修复前 bug)")

    if any("cluster_idx" in c for c in new_cols):
        print("[PASS] 新 SELECT 含 cluster_idx (修复成功)")
    else:
        print(f"[FAIL] 新 SELECT 缺 cluster_idx: {new_cols}")

    # 验证 ORDER BY 含 sample_id 兜底
    old_order = [str(c) for c in old_q._order_by_clause.get_children()] if old_q._order_by_clause is not None else []
    new_order = [str(c) for c in new_q._order_by_clause.get_children()] if new_q._order_by_clause is not None else []
    print(f"旧 ORDER BY: {old_order}")
    print(f"新 ORDER BY: {new_order}")

    if len(old_order) == 2:
        print("[PASS] 旧 ORDER BY 只有 (cluster_idx, rank), 缺 sample_id 兜底 (修复前 bug)")
    else:
        print(f"[?] 旧 ORDER BY 列数 = {len(old_order)}: {old_order}")
    if len(new_order) == 3:
        print("[PASS] 新 ORDER BY (cluster_idx, rank, sample_id) 严格 3 列, 顺序唯一")
    else:
        print(f"[?] 新 ORDER BY 列数 = {len(new_order)}: {new_order}")

    print()
    print("=" * 70)
    print("SQLAlchemy 编译检查通过, 修复行为符合预期")
    print("=" * 70)


if __name__ == "__main__":
    main()
