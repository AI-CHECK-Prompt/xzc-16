"""
一键拉起 + 等待就绪 + 跑自检
- 等待所有容器 healthy
- 等待数据流入(wafer_map >= 1)
- 跑 selfcheck.py
- 跑 SPC 自检 (第二期)
"""
import os
import sys
import time
import subprocess
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(cmd, **kw):
    print(f"$ {cmd}")
    return subprocess.run(cmd, shell=True, check=True, **kw)


def main():
    print("=== 1. docker compose up -d --build ===")
    run("docker compose up -d --build")

    print("\n=== 2. 等服务 healthy ===")
    for i in range(60):
        out = subprocess.run("docker compose ps", shell=True, capture_output=True, text=True).stdout
        if "(healthy)" in out and "unhealthy" not in out:
            print(out)
            break
        print(f"  ... waiting ({i+1})")
        time.sleep(3)
    else:
        print("WARN: not all healthy, trying anyway")

    print("\n=== 3. 等 wafer_map 流入 ===")
    api = "http://localhost:8000"
    t0 = time.time()
    while time.time() - t0 < 120:
        try:
            r = requests.get(f"{api}/api/stats", headers={"X-Tenant-Id": "demo"}, timeout=5).json()
            n = r.get("wafer_maps", 0)
            print(f"  ... wafer_maps={n} lots={r.get('lots')} clusters={r.get('clusters')}")
            if n >= 2:
                break
        except Exception as e:
            print(f"  ... api not ready: {e}")
        time.sleep(3)

    print("\n=== 4. 跑核心接口自检 ===")
    r = subprocess.run(
        f'API_BASE={api} python {os.path.join(ROOT, "scripts", "selfcheck.py")}',
        shell=True,
    )
    if r.returncode != 0:
        print("!!! selfcheck 失败, 跳过回归")
        sys.exit(r.returncode)

    print("\n=== 5. 跑同 wafer 多扫描去重回归 (2026-07-20 修复) ===")
    r = subprocess.run(
        f'API_BASE={api} HSMS_HOST=hsms-ingestor HSMS_PORT=7000 '
        f'python {os.path.join(ROOT, "scripts", "regression_wafer_dedupe.py")}',
        shell=True,
    )
    if r.returncode != 0:
        print("!!! wafer_dedupe 回归失败, 跳过后续回归")
        sys.exit(r.returncode)

    print("\n=== 6. 跑多聚类 wafer Top-N 错位回归 (2026-07-20 修复) ===")
    r = subprocess.run(
        f'API_BASE={api} HSMS_HOST=hsms-ingestor HSMS_PORT=7000 '
        f'python {os.path.join(ROOT, "scripts", "regression_top_matches_per_cluster.py")}',
        shell=True,
    )
    if r.returncode != 0:
        print("!!! top_matches_per_cluster 回归失败, 跳过 SPC 自检")
        sys.exit(r.returncode)

    print("\n=== 7. 跑 SPC 第二期核心接口自检 (2026-07-21) ===")
    r = subprocess.run(
        f'API_BASE={api} python {os.path.join(ROOT, "scripts", "selfcheck_spc.py")}',
        shell=True,
    )
    if r.returncode != 0:
        print("!!! SPC 自检失败")
        sys.exit(r.returncode)

    print("\n=== ALL CHECKS PASSED ===")


if __name__ == "__main__":
    main()
