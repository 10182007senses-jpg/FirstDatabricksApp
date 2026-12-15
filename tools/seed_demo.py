"""AI エージェントのデモ用データを入れる(spec/SPEC-ai-agent.md 4.1)。何度実行しても同じ状態になる。

手元(SQLite):
    .venv/bin/python tools/seed_demo.py --sqlite demo.db --with-answers
Databricks(デモ用スキーマ。本番の trial_class_scheduler には入れない):
    DATABRICKS_CONFIG_PROFILE=kumit .venv/bin/python tools/seed_demo.py \\
        --schema kumit_demo --warehouse <ID> --teacher-a <先生役Aのアドレス> --office <事務役のアドレス>
回答シートに貼る CSV:
    .venv/bin/python tools/seed_demo.py --csv answers.csv

本物のアドレスは引数で渡すだけで、リポジトリには書かない。
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scheduler import demo_data  # noqa: E402
from scheduler.data_access import DatabricksBackend, Repo, SqliteBackend  # noqa: E402

PRODUCTION_SCHEMA = "trial_class_scheduler"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sqlite", help="SQLite のファイル")
    p.add_argument("--schema", help="Databricks のスキーマ(例: kumit_demo)")
    p.add_argument("--catalog", default="workspace")
    p.add_argument("--warehouse", help="SQL ウェアハウスの ID")
    p.add_argument("--month", default=demo_data.MONTH)
    p.add_argument("--teacher-a", default="", help="先生役A(欠席メールを送る人)のアドレス")
    p.add_argument("--teacher-b", default="", help="先生役B(フォームに回答するだけ)のアドレス")
    p.add_argument("--office", default="", help="事務役のアドレス(教室の連絡を送る人)")
    p.add_argument("--form-sheet-id", default="", help="デモ用フォームの回答シートの ID")
    p.add_argument("--with-answers", action="store_true", help="10人分の回答を対応可能日として直接入れる(手元で試すとき)")
    p.add_argument("--csv", help="回答シートに貼る CSV を書き出すだけ")
    a = p.parse_args(argv)

    if a.csv:
        with open(a.csv, "w", encoding="utf-8-sig") as f:
            f.write(demo_data.form_csv(a.month))
        print(f"書き出しました: {a.csv}")
        return 0
    if a.schema:
        if a.schema == PRODUCTION_SCHEMA:
            p.error("本番のスキーマには入れません")
        if not a.warehouse:
            p.error("--warehouse が要ります")
        backend = DatabricksBackend(a.warehouse, a.catalog, a.schema)
    elif a.sqlite:
        backend = SqliteBackend(a.sqlite)
    else:
        p.error("--sqlite か --schema を指定してください")
    repo = Repo(backend)
    repo.init_schema()
    demo_data.seed(repo, a.month, a.teacher_a, a.teacher_b, a.office, a.form_sheet_id, a.with_answers)
    print(f"{backend.label} にデモ用データを入れました({a.month})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
