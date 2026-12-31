"""デモ用データ(scheduler/demo_data.py)のテスト。"""
import os
import subprocess
import sys

from scheduler import demo_data, manager, rules, sheet_import, solver
from scheduler.data_access import Repo, SqliteBackend

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_repo(**kw):
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, **kw)
    return r


def counts(r):
    return {t: len(r.read(t)) for t in ("teacher", "course", "room", "slot", "availability", "agent_setting")}


def test_seed_is_idempotent():
    r = make_repo(with_answers=True)
    first = counts(r)
    demo_data.seed(r, with_answers=True)
    assert counts(r) == first
    assert first["teacher"] == 12 and first["slot"] == 8


def test_month_has_four_sundays_without_new_year():
    days = demo_data.event_days()
    assert [d.day for d in days] == [10, 17, 24, 31]


def test_role_emails_come_from_arguments_only():
    r = make_repo(teacher_a_email="a@test.invalid", office_email="office@test.invalid")
    emails = {t["teacher_id"]: t["email"] for t in r.read("teacher")}
    assert emails[demo_data.TEACHER_A] == "a@test.invalid"
    assert emails[demo_data.TEACHER_B].endswith("@example.com")
    assert r.agent_settings()["agent_mail_senders"] == "office@test.invalid"
    assert r.agent_settings()["agent_month"] == demo_data.MONTH


def test_form_rows_match_production_form_shape():
    rows = demo_data.form_rows()
    head = rows[0]
    assert head[0] == "メールアドレス" and "講師名" in head[1]
    records, notes = sheet_import.parse_form_rows(rows, demo_data.MONTH)
    assert not notes
    names = {rec["name"] for rec in records}
    assert len(names) == 10  # 先生役の2人は入れない


def test_plan_leaves_a_free_teacher_in_every_slot():
    """欠席の代わりを探す場面のため、どの枠にも空いている先生が残る。先生役2人がフォームで答えたあとを想定する。"""
    r = make_repo(with_answers=True)
    ids = [s["slot_id"] for s in r.read("slot")]
    pairs = set(r.load(demo_data.MONTH).ctx.availability)
    pairs |= {(t, s) for t in (demo_data.TEACHER_A, demo_data.TEACHER_B) for s in ids}
    r.save_availability(demo_data.MONTH, pairs)
    manager.create_plan(r, demo_data.MONTH)
    b = r.load(demo_data.MONTH)
    assert b.assignments
    assert not rules.check_must(b.assignments, b.ctx)
    for sid in ids:
        busy = {a.teacher_id for a in b.assignments if a.slot_id == sid}
        free = {t for t, s in b.ctx.availability if s == sid and t not in busy}
        assert free, f"{sid} に空いている先生がいない"


def test_seed_refuses_production_schema():
    out = subprocess.run([sys.executable, os.path.join(ROOT, "tools", "seed_demo.py"),
                          "--schema", "trial_class_scheduler", "--warehouse", "x"], capture_output=True, text=True)
    assert out.returncode != 0 and "本番" in out.stderr
