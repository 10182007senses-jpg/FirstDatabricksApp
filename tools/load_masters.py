"""最初の1回だけ、調整共有シートの Excel からマスターを入れる。ふだんは「マスター」の画面で直す。

今のマスターは、シートの内容で置き換わる(置き換える前の状態は「前の状態に戻す」で戻せる)。

手元(SQLite):
    .venv/bin/python tools/load_masters.py 調整共有シート.xlsx --sqlite local.db
Databricks:
    DATABRICKS_CONFIG_PROFILE=<プロファイル> .venv/bin/python tools/load_masters.py 調整共有シート.xlsx \\
        --schema <スキーマ> --warehouse <ID>
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scheduler import manager, sheet_import  # noqa: E402
from scheduler.data_access import DatabricksBackend, Repo, SqliteBackend  # noqa: E402


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("book", help="調整共有シートの Excel(.xlsx)")
    p.add_argument("--sqlite", help="SQLite のファイル")
    p.add_argument("--schema", help="Databricks のスキーマ")
    p.add_argument("--catalog", default="workspace")
    p.add_argument("--warehouse", help="SQL ウェアハウスの ID")
    a = p.parse_args(argv)
    if a.schema:
        if not a.warehouse:
            p.error("--warehouse が要ります")
        backend = DatabricksBackend(a.warehouse, a.catalog, a.schema)
    elif a.sqlite:
        backend = SqliteBackend(a.sqlite)
    else:
        p.error("--sqlite か --schema を指定してください")
    repo = Repo(backend)
    repo.init_schema()
    counts, notes = manager.import_masters_from_book(repo, sheet_import.read_workbook(Path(a.book).read_bytes()))
    print(f"{backend.label} に入れました:授業{counts['course']}・講師{counts['teacher']}・教室{counts['room']}")
    print("\n".join(f"- {n}" for n in notes))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
