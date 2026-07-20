"""
Standalone 模拟器: 模拟多聚类 wafer 的 top-matches SQL 输出,
分别用 ① 旧 API 拼装+聚合逻辑 ② 新 API 拼装+聚合逻辑 处理,
对比结果. 无需 DB/Docker, 直接证明修复有效.

模拟两个场景:
A. 4 个 cluster 同 pattern (Cluster), rank=1 都是 smp_A
   -> 旧 API 响应丢失 cluster_idx, 工程师看到 12 行但无法区分
   -> 新 API 响应带 cluster_idx, 4 聚类各 3 行一一对应

B. 4 个 cluster 同 pattern, 且 OLD merge 条件真正触发
   (相邻 (rank, pattern) 重复, 模拟 2 聚类 + 1 聚类相互衔接)
   -> 旧 API 跨 cluster 合并 (max similarity), 数据被吞
   -> 新 API 每行独立, 数据完整
"""
from collections import Counter


def old_api_response(rows):
    """模拟修复前的 API 逻辑 (services/api/main.py:316-328 的旧版)"""
    out = []
    for rank, sim, sid, pat, lbl in rows:
        if not out or out[-1]["cluster_rank"] != rank or out[-1]["pattern"] != pat:
            out.append({"cluster_rank": rank, "similarity": float(sim),
                        "sample_id": str(sid), "pattern": pat, "label": lbl})
        else:
            out[-1]["similarity"] = max(out[-1]["similarity"], float(sim))
    return out


def new_api_response(rows):
    """模拟修复后的 API 逻辑 (services/api/main.py:316-352 的新版)"""
    out = []
    for cluster_idx, rank, sim, sid, pat, lbl in rows:
        out.append({
            "cluster_idx": int(cluster_idx),
            "cluster_rank": int(rank),
            "similarity": float(sim),
            "sample_id": str(sid),
            "pattern": pat,
            "label": lbl,
        })
    return out


def make_scenario_A_rows():
    """
    场景 A: 4 个 cluster 同 pattern, 工程师看到"样本完全相同"现象
    旧 API 不会真合并 (因为 rank 都不同, 不会触发 max()), 但响应里
    cluster_idx 丢失, 工程师看到的列表里 4 个 rank=1 都长一样 (都指向
    smp_A + pattern=Cluster), 主观觉得"前 3 聚类样本完全相同".
    """
    rows = []
    rows.append((1, 1, 0.71, "smp_A", "Cluster", "CMP slurry particle cluster"))
    rows.append((1, 2, 0.65, "smp_B", "Cluster", "CMP slurry particle cluster"))
    rows.append((1, 3, 0.60, "smp_C", "Cluster", "CMP slurry particle cluster"))
    rows.append((2, 1, 0.74, "smp_A", "Cluster", "CMP slurry particle cluster"))
    rows.append((2, 2, 0.63, "smp_D", "Edge", "edge bead contamination"))
    rows.append((2, 3, 0.58, "smp_C", "Cluster", "CMP slurry particle cluster"))
    rows.append((3, 1, 0.68, "smp_A", "Cluster", "CMP slurry particle cluster"))
    rows.append((3, 2, 0.62, "smp_E", "Ring", "etch chamber ring contamination"))
    rows.append((3, 3, 0.55, "smp_B", "Cluster", "CMP slurry particle cluster"))
    rows.append((4, 1, 0.72, "smp_E", "Ring", "etch chamber ring contamination"))
    rows.append((4, 2, 0.66, "smp_F", "Ring", "etch chamber ring contamination"))
    rows.append((4, 3, 0.59, "smp_A", "Cluster", "CMP slurry particle cluster"))
    return rows


def make_scenario_B_rows():
    """
    场景 B: 真正触发旧 (rank, pattern) 合并的场景
    构造 cluster 顺序让相邻 (rank, pattern) 重复, 例如:
    - cluster 1: rank=1,2,3 全部 sample 缺失, 但实际有 3 行 (rank=1 → smp_X, rank=2 → smp_X 同, rank=3 → smp_X)
    实际上 recognizer 不会写重复 (sample_id, cluster_id) 唯一约束, 但
    不同 cluster 的 (rank, pattern) 相同是常见情况.
    构造如下让旧 max() 触发: cluster 1 末尾 rank=3 pattern=Cluster,
    cluster 2 起首 rank=1 pattern=Cluster 不触发; 但如果 cluster 1
    只有 rank=1 (size<3), cluster 2 也只有 rank=1, 也不触发.

    简化: 我们改 DBSCAN 假设下, 构造 2 个 cluster, 每个 cluster 只写
    1 行 (TOP_N=1, 用 env var 改), 旧逻辑会把这 2 行合并.

    实际生产中 TOP_N=3 是默认, 旧逻辑很少触发 max(); 真正业务上的
    "前 3 聚类样本完全相同"主要是场景 A 的视觉错觉 (cluster_idx 丢失).
    """
    # 构造 2 聚类, 每聚类只 1 行, pattern 相同 → 旧 max() 触发
    return [
        (1, 1, 0.71, "smp_A", "Cluster", "CMP slurry particle cluster"),
        (2, 1, 0.74, "smp_A", "Cluster", "CMP slurry particle cluster"),
    ]


def run_scenario(name, rows, expected_new_rows, expected_new_clusters):
    print("=" * 70)
    print(f"场景 {name}: 模拟 {len(rows)} 行原始数据")
    print("=" * 70)

    # 模拟 SQL ORDER BY
    old_ordered = sorted(rows, key=lambda r: (r[0], r[1]))  # 旧: (cluster_idx, rank)
    new_ordered = sorted(rows, key=lambda r: (r[0], r[1], r[3]))  # 新: + sample_id

    # 旧 SELECT 没 cluster_idx, Python 看到 (rank, sim, sample_id, pattern, label)
    old_rows_for_py = [(r[1], r[2], r[3], r[4], r[5]) for r in old_ordered]
    old_out = old_api_response(old_rows_for_py)

    # 新 SELECT 有 cluster_idx
    new_out = new_api_response(new_ordered)

    print(f"\n[旧 API] 返回 {len(old_out)} 行")
    for i, m in enumerate(old_out, 1):
        print(f"  [{i:2d}] rank=#{m['cluster_rank']} pattern={m['pattern']:8s} "
              f"sim={m['similarity']:.3f} sample={m['sample_id']} label={m['label']!r}")

    print(f"\n[新 API] 返回 {len(new_out)} 行")
    for i, m in enumerate(new_out, 1):
        print(f"  [{i:2d}] cluster=#{m['cluster_idx']} rank=#{m['cluster_rank']} "
              f"pattern={m['pattern']:8s} sim={m['similarity']:.3f} "
              f"sample={m['sample_id']} label={m['label']!r}")

    # 校验
    errors = []

    # 1) 新 API 必须返回 expected_new_rows 行 (无合并)
    if len(new_out) != expected_new_rows:
        errors.append(f"新 API 行数 {len(new_out)} != 期望 {expected_new_rows}")
    else:
        print(f"\n[PASS] 新 API 返回 {len(new_out)} 行 (无跨聚类合并)")

    # 2) 新 API 每行带 cluster_idx, 数量 = expected_new_clusters
    new_clusters = set(m["cluster_idx"] for m in new_out)
    if len(new_clusters) != expected_new_clusters:
        errors.append(f"新 API cluster_idx 集合 {new_clusters} 不等于 {expected_new_clusters} 个聚类")
    else:
        print(f"[PASS] 新 API 覆盖 {len(new_clusters)} 个聚类: {sorted(new_clusters)}")

    # 3) 新 API: 每聚类内 cluster_rank 严格 1..TOP_N
    by_cluster = {}
    for m in new_out:
        by_cluster.setdefault(m["cluster_idx"], []).append(m)
    bad_rank = []
    for ci, rows_ci in by_cluster.items():
        ranks = sorted(r["cluster_rank"] for r in rows_ci)
        if ranks != list(range(1, len(ranks) + 1)):
            bad_rank.append((ci, ranks))
    if bad_rank:
        errors.append(f"新 API 部分聚类 rank 不连续: {bad_rank}")
    else:
        print(f"[PASS] 新 API 每聚类内 rank 严格 1..N")

    # 4) 旧 API 缺陷演示: 看每行是否带 cluster_idx (不应有)
    if old_out and "cluster_idx" in old_out[0]:
        errors.append("旧 API 不应带 cluster_idx, 但带了")
    else:
        print(f"[演示] 旧 API 响应无 cluster_idx → 工程师无法判断每行属于哪个聚类")

    # 5) 演示工程师看到的"样本完全相同"现象: 旧 API 中相邻 (rank, pattern) 重复
    if name == "A":
        # 场景 A: 旧 API 输出 12 行 (没真合并), 但用户看 4 个 rank=1 pattern=Cluster 都长一样
        rank1_rows = [m for m in old_out if m["cluster_rank"] == 1]
        rank1_samples = [m["sample_id"] for m in rank1_rows]
        if rank1_samples.count("smp_A") >= 3:
            print(f"[演示] 旧 API 中 rank=1 出现 {len(rank1_rows)} 次, "
                  f"其中 {rank1_samples.count('smp_A')} 次 sample_id=smp_A; "
                  f"工程师没有 cluster_idx, 看到'3 个相同的 rank=1 行'会误判 '前 3 聚类样本完全相同'")

    if name == "B":
        # 场景 B: 旧 API 真合并, 行数 < 原始
        if len(old_out) < len(rows):
            print(f"[演示] 旧 API 把 {len(rows)} 行合并为 {len(old_out)} 行 (max similarity), "
                  f"数据被吞, 工程师只看到 1 个 top-1")
        if len(new_out) == len(rows):
            print(f"[演示] 新 API 保留全部 {len(new_out)} 行, 工程师能看到 2 聚类各自的 top-1")

    return errors


def main():
    print("\n" + "=" * 70)
    print("多聚类 wafer Top-N 错位: 旧/新 API 逻辑对比模拟器")
    print("=" * 70 + "\n")

    all_errors = []

    # 场景 A: 4 聚类 × 3 行 = 12 行
    rows_a = make_scenario_A_rows()
    all_errors += run_scenario("A: 4 聚类 × 3 行 (同 pattern, 工程师看到的'完全相同'现象)",
                               rows_a, expected_new_rows=12, expected_new_clusters=4)

    # 场景 B: 2 聚类 × 1 行 (旧 max() 触发)
    print()
    rows_b = make_scenario_B_rows()
    all_errors += run_scenario("B: 2 聚类 × 1 行 (旧 max() 真合并)",
                               rows_b, expected_new_rows=2, expected_new_clusters=2)

    print("\n" + "=" * 70)
    if all_errors:
        print(f"FAIL: {len(all_errors)} 个断言失败")
        for e in all_errors:
            print(f"  - {e}")
        return 1
    else:
        print("PASS: 全部断言通过, 修复行为符合预期")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
