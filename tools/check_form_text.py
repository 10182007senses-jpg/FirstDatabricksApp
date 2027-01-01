"""フォームの文章の答えを AI が正しく読むかを確かめる。本物のモデルを呼ぶので、Databricks の認証が要る。

    DATABRICKS_CONFIG_PROFILE=kumit .venv/bin/python tools/check_form_text.py

文面と正解は tests/fixtures/form/cases.json。expect の「-」は来られない、「+」は来られる。note は人に確かめてもらうことがあるか。
答える先生は、開催日すべてに来られると選んだ先生とする(1/20 の午後は開催日だが、まだ来られると答えていない)。
対応可能日の変更と note の両方が正解と同じなら正しい。9割以上で合格(終了コード 0)。
"""
from __future__ import annotations

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agent import free_text  # noqa: E402
from scheduler import demo_data  # noqa: E402
from scheduler.data_access import Repo, SqliteBackend  # noqa: E402
from scheduler.llm import LLMClient  # noqa: E402

MARK = {"remove_availability": "-", "add_availability": "+"}


def main() -> int:
    repo = Repo(SqliteBackend(":memory:"))
    repo.init_schema()
    demo_data.seed(repo)
    m, tid = demo_data.MONTH, demo_data.TEACHER_A
    days = [(s.day, s.period) for s in repo.load(m).ctx.slots.values()]
    repo.save_slots(m, days + [(date(2027, 1, 20), "PM")])
    repo.save_availability(m, {(tid, f"{d.isoformat()}-{p}") for d, p in days})
    ctx = repo.load(m).ctx
    client = LLMClient(endpoint=os.getenv("MAIL_ENDPOINT", "databricks-qwen35-122b-a10b"))
    with open(os.path.join(ROOT, "tests", "fixtures", "form", "cases.json"), encoding="utf-8") as f:
        cases = json.load(f)

    def read(c):
        r = free_text.read(ctx, m, tid, c["q"], c["a"], client)
        if r["ai"] is None:  # 回数の制限(429)に当たったときだけ、少し待って1回だけ読み直す
            time.sleep(8)
            r = free_text.read(ctx, m, tid, c["q"], c["a"], client)
        return r

    with ThreadPoolExecutor(2) as ex:
        results = list(ex.map(read, cases))
    ok = 0
    for i, (c, r) in enumerate(zip(cases, results), 1):
        got = sorted(MARK[x["op"]] + x["slot_id"] for x in r["changes"])
        hit = r["ai"] is not None and got == sorted(c["expect"]) and (r["status"] == "needs_review") == c["note"]
        ok += hit
        print(f"{'○' if hit else '×'} {i:2d} {c['a'][:40]}")
        if not hit:
            print(f"     正解 {c['expect']} 要確認 {c['note']}\n     読み {got} {r['status']}\n     AI   {json.dumps(r['ai'], ensure_ascii=False)}")
    print(f"\n{ok}/{len(cases)} 件 正しく読めた")
    return 0 if ok / len(cases) >= 0.9 else 1


if __name__ == "__main__":
    sys.exit(main())
