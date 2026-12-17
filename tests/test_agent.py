"""エージェント(フォームの見張り)のテスト。回答シートは偽物。"""
import csv

import pytest

from agent import form_watch, run
from scheduler import demo_data, proposal
from scheduler.data_access import Repo, SqliteBackend

M = demo_data.MONTH


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    return r


def opens(r):
    return proposal.list_proposals(r, M, proposal.OPEN)


def test_new_answers_make_one_proposal(repo):
    out = form_watch.watch(repo, M, demo_data.form_rows())
    assert out["rows"] == 10 and out["proposal"]
    assert not out["notes"], out["notes"]  # 相談の列を日付の列と取り違えない
    assert len(opens(repo)) == 1
    p = opens(repo)[0]
    assert p["kind"] == "new_plan" and p["attachments"]["messages"]
    # 臨時の相談に答えた2人は要確認
    assert out["needs_review"] == 2
    assert len(repo.read("agent_item", "status = ?", ["needs_review"])) == 2


def test_same_sheet_again_adds_nothing(repo):
    form_watch.watch(repo, M, demo_data.form_rows())
    n_items = len(repo.read("agent_item"))
    out = form_watch.watch(repo, M, demo_data.form_rows())
    assert out["rows"] == 0 and out["proposal"] is None
    assert len(repo.read("agent_item")) == n_items and len(opens(repo)) == 1


def test_edited_answer_reimports_only_that_teacher(repo):
    rows = demo_data.form_rows()
    form_watch.watch(repo, M, rows)
    before = repo.load(M).ctx.availability
    edited = [list(r) for r in rows]
    who = edited[1]
    tid = form_watch.find_teacher(repo.load(M).ctx, who[0], who[1])
    for i in range(2, 2 + len(demo_data.event_days())):
        who[i] = "対応不可"
    out = form_watch.watch(repo, M, edited)
    after = repo.load(M).ctx.availability
    assert out["rows"] == 1
    assert {p for p in before if p[0] != tid} == {p for p in after if p[0] != tid}
    assert not {p for p in after if p[0] == tid}
    # 新しい案が前の案に置き換わる(未処理は1件のまま)
    assert out["proposal"] and len(opens(repo)) == 1


def test_no_proposal_for_confirmed_month(repo):
    repo.set_status(M, "confirmed")
    out = form_watch.watch(repo, M, demo_data.form_rows())
    assert out["rows"] == 10 and out["proposal"] is None and not opens(repo)


def test_unknown_teacher_needs_review(repo):
    rows = demo_data.form_rows()
    rows.append(["nobody@example.com", "架空 太郎"] + ["午前午後 対応可"] * len(demo_data.event_days()) + [""])
    form_watch.watch(repo, M, rows)
    assert any("架空 太郎" in i["summary"] for i in repo.read("agent_item", "status = ?", ["needs_review"]))


def test_run_once_records_run(repo, tmp_path):
    rec = run.run_once(repo, lambda sid: demo_data.form_rows())
    assert rec["error"] is None and rec["form_rows"] == 10 and rec["proposals"] == 1
    bad = run.run_once(repo, lambda sid: (_ for _ in ()).throw(RuntimeError("鍵が切れた")))
    assert "鍵が切れた" in bad["error"]
    assert len(repo.read("agent_run")) == 2


def test_cli_with_fake_sheet(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DB_PATH", "unused")  # main() が書き換える環境変数を、テストのあとで元に戻す
    db = tmp_path / "demo.db"
    r = Repo(SqliteBackend(str(db)))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    sheet = tmp_path / "form.csv"
    sheet.write_text(demo_data.form_csv(), encoding="utf-8")
    assert run.main(["--sqlite", str(db), "--fake-sheet", str(sheet)]) == 0
    assert len(proposal.list_proposals(Repo(SqliteBackend(str(db))), M, proposal.OPEN)) == 1


def test_cli_refuses_production_schema():
    with pytest.raises(SystemExit):
        run.main(["--warehouse", "x", "--schema", "trial_class_scheduler"])


def test_reads_english_sheet_with_timestamp(repo):
    """フォームの表示が英語だと、見出しが「Timestamp」「Email Address」になる。それでも読める。"""
    rows = demo_data.form_rows()
    rows = [["Timestamp", "Email Address"] + rows[0][1:]] + [["2026/12/17 10:00:00"] + r for r in rows[1:]]
    out = form_watch.watch(repo, M, rows)
    assert out["rows"] == 10 and out["proposal"] and not out["notes"], out["notes"]
    assert out["needs_review"] == 2
    items = repo.read("agent_item", "status != ?", ["needs_review"])
    assert all("@example.com#" in i["item_key"] for i in items)
