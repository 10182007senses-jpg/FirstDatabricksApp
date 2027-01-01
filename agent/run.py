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
import json
import logging
import os
import sys

log = logging.getLogger("agent")
PRODUCTION_SCHEMA = "trial_class_scheduler"


def run_once(repo, read_sheet, mailbox=None, client=None) -> dict:
    """read_sheet(sheet_id) → 行のリスト。mailbox はメールを読むもの(なければメールは見ない)、
    client はメールとフォームの文章を読む AI。戻り値は agent_run に書いた1行。

    フォームとメールは別々に動かす(片方が失敗しても、もう片方は進める)。失敗は error にまとめて残す。
    """
    from agent import form_watch, mail_watch
    from scheduler import proposal
    from scheduler.solver import new_id

    settings = repo.agent_settings()
    month = settings.get("agent_month", "")
    sheet_id = settings.get("agent_form_sheet_id", "")
    rec = {"run_id": new_id(), "started_at": proposal.now(), "finished_at": None, "form_rows": 0, "mails": 0,
           "proposals": 0, "needs_review": 0, "error": None}
    errors = []
    if not month:
        errors.append("対象月(agent_month)が設定されていません")
    if month and sheet_id:
        try:
            result = form_watch.watch(repo, month, read_sheet(sheet_id), client)
            rec["form_rows"] = result["rows"]
            rec["needs_review"] += result["needs_review"]
            rec["proposals"] += (1 if result["proposal"] else 0) + len(result["changes"])
            for n in result["notes"]:
                log.info("フォーム: %s", n)
        except Exception as exc:  # 記録を残してから、Job を失敗にする
            log.exception("フォームの見張りに失敗しました")
            errors.append(f"フォーム: {exc}")
    if month and mailbox is not None:
        try:
            result = mail_watch.watch(repo, month, mailbox, client)
            errors += [f"メール: {e}" for e in result.get("errors", [])[:3]]
            rec["mails"] = result["mails"]
            rec["needs_review"] += result["needs_review"]
            rec["proposals"] += result["proposals"]
        except Exception as exc:
            log.exception("メールの見張りに失敗しました")
            errors.append(f"メール: {exc}")
    rec["error"] = " / ".join(errors)[:1000] or None
    rec["finished_at"] = proposal.now()
    repo.insert("agent_run", [rec])
    return rec


class FakeMailbox:
    """受信箱の代わり(テストと手元で試すとき)。mails は {id, from, subject, body} の並び(新しい順)。"""

    def __init__(self, mails: list[dict]):
        self.mails = {m["id"]: m for m in mails}

    @classmethod
    def from_file(cls, path: str) -> "FakeMailbox":
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    def list_messages(self, query: str = "", max_results: int = 20) -> list[str]:
        return list(self.mails)[:max_results]

    def get_message(self, message_id: str) -> dict:
        return dict(self.mails[message_id])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="KUMIT エージェントを1回動かす")
    ap.add_argument("--sqlite", help="手元の SQLite のパス(指定すると Databricks を使わない)")
    ap.add_argument("--warehouse", help="SQL ウェアハウスの ID")
    ap.add_argument("--catalog", default="workspace")
    ap.add_argument("--schema", default="kumit_demo")
    ap.add_argument("--root", help="リポジトリの一番上のフォルダ(Job がこのファイルを直接動かすとき。"
                                    "サーバーレスでは __file__ がないので引数で渡す)")
    ap.add_argument("--fake-mail", help="受信箱の代わりに読む JSON(メールの一覧。手元で試すとき)")
    ap.add_argument("--no-mail", action="store_true", help="メールは見ない")
    ap.add_argument("--mail-endpoint", default=os.getenv("MAIL_ENDPOINT", "databricks-qwen35-122b-a10b"),
                    help="メールとフォームの文章を読む AI のエンドポイント")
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
    google = None
    if not (args.fake_sheet and (args.fake_mail or args.no_mail)):
        from agent.google_api import GoogleClient

        google = GoogleClient.from_secrets()
    if args.fake_sheet:
        def read_sheet(_sheet_id):
            with open(args.fake_sheet, encoding="utf-8") as f:
                return list(csv.reader(f))
    else:
        read_sheet = google.sheet_values
    mailbox = None if args.no_mail else (FakeMailbox.from_file(args.fake_mail) if args.fake_mail else google)
    from scheduler.llm import LLMClient

    rec = run_once(repo, read_sheet, mailbox, LLMClient(endpoint=args.mail_endpoint))
    print(f"回答 {rec['form_rows']}行・メール {rec['mails']}通・提案 {rec['proposals']}件・要確認 {rec['needs_review']}件"
          + (f"・失敗: {rec['error']}" if rec["error"] else ""))
    return 1 if rec["error"] else 0


if __name__ == "__main__":
    # 成功のときは sys.exit を呼ばない(サーバーレスのジョブは SystemExit(0) も失敗として扱う)
    code = main()
    if code:
        sys.exit(code)
