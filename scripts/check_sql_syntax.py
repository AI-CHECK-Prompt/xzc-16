"""
SQL 语法静态检查脚本: 验证 db/migrations/*.sql 语法基本正确
(无 PG 服务, 只能做 tokenize / 括号平衡 / 起始关键字检查)
"""
import sqlparse
from pathlib import Path

MIG_DIR = Path(__file__).resolve().parent.parent / "db" / "migrations"


def check_sql(path: Path):
    print(f"=== {path.relative_to(Path.cwd())} ===")
    txt = path.read_text(encoding="utf-8")
    errors = []
    for stmt in sqlparse.split(txt):
        stmt = stmt.strip()
        if not stmt or stmt.startswith("--"):
            continue
        try:
            parsed = sqlparse.parse(stmt)[0]
        except Exception as e:
            errors.append(f"  parse error: {e}: {stmt[:80]}")
            continue
        if not parsed.tokens:
            continue
        first = parsed.token_first(skip_cm=True)
        first_norm = first.normalized.upper() if first else ""
        if first_norm not in (
            "SELECT", "CREATE", "INSERT", "UPDATE", "ALTER", "DROP",
            "GRANT", "REVOKE", "DO", "WITH",
        ):
            errors.append(f"  unexpected start token: {first_norm!r}")
        if stmt.count("(") != stmt.count(")"):
            errors.append(f"  unbalanced parens: (={stmt.count('(')}, )={stmt.count(')')}")
        # 简单看是否以 ; 结尾
        if not stmt.endswith(";"):
            errors.append(f"  missing trailing ';'")
    if errors:
        for e in errors:
            print(e)
        return False
    print("  OK")
    return True


def main():
    paths = sorted(MIG_DIR.glob("*.sql"))
    all_ok = True
    for p in paths:
        ok = check_sql(p)
        all_ok = all_ok and ok
    print()
    if all_ok:
        print("PASS: 所有迁移 SQL 静态检查通过")
        return 0
    else:
        print("FAIL: 存在语法问题")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
