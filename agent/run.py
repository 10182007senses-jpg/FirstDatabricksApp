"""エージェントの1回分(Databricks の Job の入口。手元でも動く)。

    # 手元:SQLite と、偽物の回答シート(CSV)で動かす
    .venv/bin/python -m agent.run --sqlite /path/demo.db --fake-sheet /path/form.csv

    # Databricks:デモ用スキーマ(kumit_demo)と、本物の回答シート(鍵は Secrets の kumit-gmail)
    python -m agent.run --warehouse <ID> --schema kumit_demo

対象月と回答シートの ID は agent_setting(agent_month・agent_form_sheet_id)から読む。
1回ごとに agent_run に記録する(失敗しても記録は残す)。
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import sys

log = logging.getLogger("agent")
PRODUCTION_SCHEMA = "trial_class_scheduler"


def run_once(repo, read_sheet) -> dict:
    """read_sheet(sheet_id) → 行のリスト。戻り値は agent_run に書いた1行。"""
    from agent import form_watch
    from scheduler import proposal
    from scheduler.solver import new_id

    settings = repo.agent_settings()
    month = settings.get("agent_month", "")
    sheet_id = settings.get("agent_form_sheet_id", "")
    rec = {"run_id": new_id(), "started_at": proposal.now(), "finished_at": None, "form_rows": 0, "mails": 0,
           "proposals": 0, "needs_review": 0, "error": None}
    try:
        if not month:
            raise RuntimeError("対象月(agent_month)が設定されていません")
        if sheet_id:
            result = form_watch.watch(repo, month, read_sheet(sheet_id))
            rec["form_rows"] = result["rows"]
            rec["needs_review"] += result["needs_review"]
            rec["proposals"] += 1 if result["proposal"] else 0
            for n in result["notes"]:
                log.info("フォーム: %s", n)
    except Exception as exc:  # 記録を残してから、Job を失敗にする
        log.exception("エージェントの実行に失敗しました")
        rec["error"] = str(exc)[:1000]
    rec["finished_at"] = proposal.now()
    repo.insert("agent_run", [rec])
    return rec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="KUMIT エージェントを1回動かす")
    ap.add_argument("--sqlite", help="手元の SQLite のパス(指定すると Databricks を使わない)")
    ap.add_argument("--warehouse", help="SQL ウェアハウスの ID")
    ap.add_argument("--catalog", default="workspace")
    ap.add_argument("--schema", default="kumit_demo")
    ap.add_argument("--root", help="リポジトリの一番上のフォルダ(Job がこのファイルを直接動かすとき。"
                                    "サーバーレスでは __file__ がないので引数で渡す)")
    ap.add_argument("--fake-sheet", help="回答シートの代わりに読む CSV(手元で試すとき)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if args.root:
        sys.path.insert(0, args.root)

    if args.sqlite:
        os.environ["LOCAL_DB_PATH"] = args.sqlite
        os.environ.pop("DATABRICKS_WAREHOUSE_ID", None)
    else:
        if args.schema == PRODUCTION_SCHEMA:
            ap.error("本番のスキーマでは動かしません(デモ用の kumit_demo を指定してください)")
        if not args.warehouse:
            ap.error("--warehouse か --sqlite を指定してください")
        os.environ.update({"DATABRICKS_WAREHOUSE_ID": args.warehouse, "APP_CATALOG": args.catalog,
                           "APP_SCHEMA": args.schema})

    from scheduler.data_access import Repo

    repo = Repo()
    repo.init_schema()
    if args.fake_sheet:
        def read_sheet(_sheet_id):
            with open(args.fake_sheet, encoding="utf-8") as f:
                return list(csv.reader(f))
    else:
        from agent.google_api import GoogleClient

        google = GoogleClient.from_secrets()
        read_sheet = google.sheet_values
    rec = run_once(repo, read_sheet)
    print(f"回答 {rec['form_rows']}行・提案 {rec['proposals']}件・要確認 {rec['needs_review']}件"
          + (f"・失敗: {rec['error']}" if rec["error"] else ""))
    return 1 if rec["error"] else 0


if __name__ == "__main__":
    # 成功のときは sys.exit を呼ばない(サーバーレスのジョブは SystemExit(0) も失敗として扱う)
    code = main()
    if code:
        sys.exit(code)
