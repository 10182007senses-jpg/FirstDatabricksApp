"""AI のメール読み取りの精度を確かめる(T9)。本物のモデルを呼ぶので、Databricks の認証が要る。

    DATABRICKS_CONFIG_PROFILE=kumit .venv/bin/python tools/check_mail_extract.py

文面と正解は tests/fixtures/mails/cases.json。from は差出人(office=事務、teacher_a=先生役Aの相沢先生)。
正解は [「room:教室」か「teacher:先生の名前」, 開催枠] の並び。[] は「提案にしない(要確認)」の意味。
読み取った結果が正解と同じなら正しい。9割以上で合格(終了コード 0)。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agent import mail_watch  # noqa: E402
from scheduler import demo_data  # noqa: E402
from scheduler.data_access import Repo, SqliteBackend  # noqa: E402
from scheduler.llm import LLMClient  # noqa: E402

CASES = os.path.join(ROOT, "tests", "fixtures", "mails", "cases.json")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--endpoint", default="databricks-qwen35-122b-a10b")
    ap.add_argument("--pass-rate", type=float, default=0.9)
    a = ap.parse_args(argv)

    repo = Repo(SqliteBackend(":memory:"))
    repo.init_schema()
    demo_data.seed(repo, with_answers=True)
    month = demo_data.MONTH
    ctx = repo.load(month).ctx
    client = LLMClient(endpoint=a.endpoint)
    senders = {"office": None, "teacher_a": demo_data.TEACHER_A}
    with open(CASES, encoding="utf-8") as f:
        cases = json.load(f)

    ok = 0
    for i, case in enumerate(cases, 1):
        tid = senders[case["from"]]
        sender = f"{ctx.teacher_name(tid)}先生(講師本人)" if tid else "事務"
        data, _, _ = mail_watch.read_mail(ctx, month, {"subject": "", "body": case["body"]}, client, sender)
        got = []
        if data:
            found, _ = mail_watch.check_items(data, ctx, month, tid)
            got = [[f"room:{ctx.room_name(f['room'])}" if f["type"] == "room_block"
                    else f"teacher:{ctx.teacher_name(f['teacher'])}", f["slot"]] for f in found]
        want, got = sorted(case["expect"]), sorted(got)
        hit = got == want
        ok += hit
        print(f"{'○' if hit else '×'} {i:2d} [{case['from']}] {case['body'][:40]}")
        if not hit:
            print(f"     正解 {want}\n     読み {got}\n     AI   {json.dumps(data, ensure_ascii=False)}")
    rate = ok / len(cases)
    print(f"\n{ok}/{len(cases)} 通 正しく読めた({rate:.0%})")
    return 0 if rate >= a.pass_rate else 1


if __name__ == "__main__":
    sys.exit(main())
