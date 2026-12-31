"""マスターの「授業」をまとめて直す画面と、前の状態に戻す仕組みのテスト。名前はすべて架空です。"""
import importlib
import sys
from datetime import date

import pytest

from scheduler import manager, masters, rules, sample_data
from scheduler.data_access import MASTER_TABLES, Repo, SqliteBackend

MONTH = "2026-12"


@pytest.fixture
def repo(tmp_path):
    r = Repo(SqliteBackend(str(tmp_path / "m.db")))
    r.init_schema()
    sample_data.seed_masters(r, confirmed_on=date(2026, 11, 1))
    return r


def snap(repo):
    return {t: sorted(map(str, repo.read(t))) for t in MASTER_TABLES}


def new_course(repo, **kw):
    ids = {t: [r[f"{t}_id"] for r in repo.read(t)] for t in ("genre", "teacher", "room", "course")}
    return {"name": "新しい授業", "genre_id": ids["genre"][0], "capacity": 8, "note": "PC",
            "teachers": [ids["teacher"][2], ids["teacher"][0]], "main": [ids["room"][1]], "backup": [ids["room"][0]],
            "software": [], "conflicts": [ids["course"][0]], **kw}


def test_add_course_goes_last_and_reads_back(repo):
    before = [r["course_id"] for r in masters.ordered(repo.read("course"))]
    new = new_course(repo)
    cid = masters.save_course(repo, None, new)
    assert masters.course_detail(repo, cid) == new  # 講師と教室は選んだ順のまま
    assert [r["course_id"] for r in masters.ordered(repo.read("course"))] == before + [cid]
    ctx = repo.load(MONTH).ctx
    assert ctx.teacher_rank[(cid, new["teachers"][0])] == 1
    assert frozenset((cid, new["conflicts"][0])) in ctx.course_conflicts


def test_edit_course_touches_only_that_course(repo):
    cid = repo.read("course")[0]["course_id"]
    others = {t: sorted(str(r) for r in repo.read(t) if r["course_id"] != cid)
              for t in ("teacher_course", "teacher_priority", "course_room", "course_software", "course_priority")}
    d = masters.course_detail(repo, cid)
    genre = next(g["genre_id"] for g in repo.read("genre") if g["genre_id"] != d["genre_id"])
    masters.save_course(repo, cid, {**d, "teachers": d["teachers"][::-1], "main": [], "backup": [], "genre_id": genre})
    after = masters.course_detail(repo, cid)
    assert after["teachers"] == d["teachers"][::-1] and after["main"] == [] and after["genre_id"] == genre
    assert not repo.read("course_priority", "course_id = ? AND genre_id = ?", [cid, d["genre_id"]])
    for t, rows in others.items():
        assert sorted(str(r) for r in repo.read(t) if r["course_id"] != cid) == rows, t


def test_saving_without_change_writes_nothing(repo):
    cid = repo.read("course")[0]["course_id"]
    before = snap(repo)
    masters.save_course(repo, cid, masters.course_detail(repo, cid))
    assert snap(repo) == before and masters.list_backups(repo) == []


@pytest.mark.parametrize("bad", ["", "  ", "dup", "both"])
def test_bad_input_is_refused_and_nothing_changes(repo, bad):
    before = snap(repo)
    new = new_course(repo)
    if bad == "both":
        new["backup"] = new["main"]
    else:
        new["name"] = f" {repo.read('course')[0]['name']} " if bad == "dup" else bad
    with pytest.raises(masters.MasterError):
        masters.save_course(repo, None, new)
    assert snap(repo) == before


def test_delete_course(repo):
    cid = masters.save_course(repo, None, new_course(repo))
    masters.delete_course(repo, cid)
    for t in MASTER_TABLES:
        assert cid not in str(repo.read(t)), t
    sample_data.seed_month(repo, MONTH)
    manager.create_plan(repo, MONTH)
    used = repo.load(MONTH).assignments[0].course_id
    with pytest.raises(masters.MasterError):
        masters.delete_course(repo, used)
    assert any(r["course_id"] == used for r in repo.read("course"))


def test_restore_makes_planning_work_again(repo):
    """マスターを壊して割り当てができなくなっても、最初の状態に戻せば組める。戻したことも取り消せる。"""
    sample_data.seed_month(repo, MONTH)
    good = snap(repo)
    for c in repo.read("course"):
        masters.save_course(repo, c["course_id"], {**masters.course_detail(repo, c["course_id"]), "teachers": []})
    broken = snap(repo)
    ctx = repo.load(MONTH).ctx
    assert all("講師がいない" in masters.course_problems(ctx, c, date(2026, 12, 1)) for c in ctx.courses)

    first = masters.list_backups(repo)[0]
    assert first["initial"]
    masters.restore(repo, first["backup_id"])
    assert snap(repo) == good
    manager.create_plan(repo, MONTH)
    b = repo.load(MONTH)
    assert b.assignments and not rules.check_must(b.assignments, b.ctx)

    undo = next(x for x in masters.list_backups(repo) if x["label"] == "元に戻す前")
    masters.restore(repo, undo["backup_id"])
    assert snap(repo) == broken


def test_backups_are_limited_but_first_state_stays(repo):
    good = snap(repo)
    cid = repo.read("course")[0]["course_id"]
    for i in range(masters.KEEP_BACKUPS + 5):
        masters.save_course(repo, cid, {**masters.course_detail(repo, cid), "note": f"メモ{i}"})
    rows = masters.list_backups(repo)
    assert len(rows) == masters.KEEP_BACKUPS + 1 and [b["initial"] for b in rows].count(True) == 1
    masters.restore(repo, rows[0]["backup_id"])
    assert snap(repo) == good


def test_restore_keeps_emails_learned_later(repo):
    masters.backup(repo, "控え")
    rows = repo.read("teacher")
    rows[0]["email"] = "teacher@example.com"
    repo.replace("teacher", rows)
    masters.restore(repo, masters.list_backups(repo)[0]["backup_id"])
    assert next(t for t in repo.read("teacher") if t["teacher_id"] == rows[0]["teacher_id"])["email"] == "teacher@example.com"


def test_screen_lists_courses_in_order(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DB_PATH", str(tmp_path / "ui.db"))
    monkeypatch.delenv("DATABRICKS_WAREHOUSE_ID", raising=False)
    sys.modules.pop("app", None)
    mod = importlib.import_module("app")
    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    masters.save_course(mod.repo, None, {"name": "あああ最後に足した授業"})
    body = str(mod.ui_masters.course_list(mod.repo, mod.repo.load(MONTH)))
    names = [r["name"] for r in masters.ordered(mod.repo.read("course"))]
    assert names[-1] == "あああ最後に足した授業"  # 名前順なら先頭になる
    spots = [body.index(f"children='{n}'") for n in names]
    assert spots == sorted(spots) and "講師がいない" in body
