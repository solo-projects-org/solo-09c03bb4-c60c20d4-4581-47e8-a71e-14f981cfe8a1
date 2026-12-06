"""初始化样例数据库（可选）：把 samples/ 中样例导入 data/ledger.db。

用法：
  python -m app.seed          # 仅在台账为空时导入
  python -m app.seed --force  # 清空并重建

Docker Compose 启动时不会自动执行本脚本；页面可直接导入 samples/ 文件，
或在容器内执行 `docker compose exec web python -m app.seed`。
"""

from __future__ import annotations

import argparse
import os
import sys

from . import db, importer
from .web import apply_combined


def seed(force: bool = False) -> int:
    path = db.database_path()
    conn = db.connect(path)
    try:
        if force:
            with db.write_transaction(conn):
                conn.execute("DELETE FROM outages")
                conn.execute("DELETE FROM outage_history")
                conn.execute("DELETE FROM imports")
                conn.execute("DELETE FROM tree_nodes")
            print("已清空台账。")
        elif db.has_any_outages(conn) or db.tree_exists(conn):
            print("台账已有数据，跳过。使用 --force 可清空重建。")
            return 0
        base = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        text = open(os.path.join(base, "samples", "combined.csv"), encoding="utf-8").read()
        tree, outages = importer.parse_combined_csv(text, "combined.csv")
        version = apply_combined(conn, tree.nodes, outages.outages, "combined.csv")
        print(f"样例已导入，台账版本 v{version}。")
        return version
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="清空后重建")
    args = parser.parse_args()
    seed(args.force)


if __name__ == "__main__":
    main()
