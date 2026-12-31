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
            "software": [], "conflicts": [ids["course"][0]],
            "key": True, "substitute": ids["course"][1], **kw}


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


# ---------------------------------------------------------------- 講師・教室・優先度

DETAILS = [("teacher", masters.teacher_detail, masters.save_teacher), ("room", masters.room_detail, masters.save_room),
           ("genre", masters.genre_detail, masters.save_genre), ("course", masters.course_detail, masters.save_course)]


@pytest.mark.parametrize("table,detail,save", DETAILS)
def test_every_row_saves_back_unchanged(repo, table, detail, save):
    before = snap(repo)
    for r in repo.read(table):
        save(repo, r[f"{table}_id"], detail(repo, r[f"{table}_id"]))
    assert snap(repo) == before and masters.list_backups(repo) == []


def test_teacher_add_edit_delete(repo):
    cs = [c["course_id"] for c in masters.ordered(repo.read("course"))][:3]
    before = {c: masters.course_detail(repo, c)["teachers"] for c in cs}
    tid = masters.save_teacher(repo, None, {"name": "山本 花先生", "email": "a@example.com", "courses": cs[:2]})
    assert masters.teacher_detail(repo, tid) == {"name": "山本 花", "active": True, "email": "a@example.com", "courses": cs[:2]}
    assert masters.course_detail(repo, cs[0])["teachers"] == before[cs[0]] + [tid]  # 優先順のいちばん下
    assert masters.ordered(repo.read("teacher"))[-1]["teacher_id"] == tid
    masters.save_teacher(repo, tid, {**masters.teacher_detail(repo, tid), "courses": [cs[2]], "active": False})
    assert masters.course_detail(repo, cs[0])["teachers"] == before[cs[0]]
    assert not repo.load(MONTH).ctx.teachers[tid].active
    for bad in ({"name": ""}, {"name": "山本花"}, {"name": "別の人", "email": "A@example.com"}):
        with pytest.raises(masters.MasterError):
            masters.save_teacher(repo, None, bad)
    masters.delete_teacher(repo, tid)
    assert all(tid not in str(repo.read(t)) for t in MASTER_TABLES)


def test_teacher_in_use_is_not_deleted(repo):
    sample_data.seed_month(repo, MONTH)
    with pytest.raises(masters.MasterError):
        masters.delete_teacher(repo, repo.read("availability")[0]["teacher_id"])


def test_room_software_and_alternatives(repo):
    today = date(2026, 12, 31)
    rid = next(r["room_id"] for r in repo.read("room_software"))
    other = next(r["room_id"] for r in repo.read("room") if r["room_id"] != rid)
    repo.replace("room", [{**r, "only_listed": r["room_id"] == rid} for r in repo.read("room")])
    d = masters.room_detail(repo, rid)
    s0 = d["software"][0]
    masters.save_room(repo, rid, {**d, "name": "工作室", "new_software": "Blender、 My Tool",
                                  "alternatives": [other], "alt_until": "2027/3/31", "alt_note": "工事"}, today)
    after = masters.room_detail(repo, rid)
    names = {s["software_id"]: s["name"] for s in repo.read("software")}
    assert {"Blender", "My Tool"} <= {names[s] for s in after["software"]}
    assert after["alt_until"] == "2027-03-31"
    rows = {r["software_id"]: r for r in repo.read("room_software", "room_id = ?", [rid])}
    assert rows[s0]["confirmed_on"] == date(2026, 11, 1)  # 前からあるソフトの確認日は変えない
    assert all(r["confirmed_on"] == today for s, r in rows.items() if s not in d["software"])
    ctx = repo.load(MONTH).ctx
    assert rid in ctx.dedicated_rooms and ctx.room_name(rid) == "工作室"  # 専用の教室の印は消えない
    masters.save_room(repo, rid, {**after, "confirm": True}, today)
    assert {r["confirmed_on"] for r in repo.read("room_software", "room_id = ?", [rid])} == {today}
    for bad in ({"alternatives": [rid]}, {"alt_until": "来月"}, {"alt_until": "2027-02-30"}):
        with pytest.raises(masters.MasterError):
            masters.save_room(repo, rid, {**after, **bad}, today)


def test_last_usable_room_cannot_be_turned_off(repo):
    rooms = [r["room_id"] for r in repo.read("room")]
    for r in rooms[1:]:
        masters.save_room(repo, r, {**masters.room_detail(repo, r), "usable": False})
    with pytest.raises(masters.MasterError):
        masters.save_room(repo, rooms[0], {**masters.room_detail(repo, rooms[0]), "usable": False})
    with pytest.raises(masters.MasterError):
        masters.delete_room(repo, rooms[0])
    masters.delete_room(repo, rooms[1])
    assert all(rooms[1] not in str(repo.read(t)) for t in MASTER_TABLES)


def test_genre_order_with_ties(repo):
    cs = [c["course_id"] for c in repo.read("course")][:4]
    gid = masters.save_genre(repo, None, {"name": "新しい系統", "items": [
        {"id": cs[0], "tie": False}, {"id": cs[1], "tie": True}, {"id": cs[2], "tie": False}]})
    ctx = repo.load(MONTH).ctx
    assert [ctx.genre_rank[(gid, c)] for c in cs[:3]] == [1, 1, 2]
    items = masters.genre_detail(repo, gid)["items"]
    assert items == [{"id": cs[0], "tie": False}, {"id": cs[1], "tie": True}, {"id": cs[2], "tie": False}]
    # 先頭を外すと、同じ順位だった授業が先頭になり、次の授業の順位の区切りは残る
    assert masters.move_item(items, 0, 0) == [{"id": cs[1], "tie": False}, {"id": cs[2], "tie": False}]
    assert [x["id"] for x in masters.move_item(items, 2, -1)] == [cs[0], cs[2], cs[1]]
    assert masters.move_item(items, 0, -1) == items
    masters.delete_genre(repo, gid)
    with pytest.raises(masters.MasterError):
        masters.delete_genre(repo, next(c["genre_id"] for c in repo.read("course")))


def test_load_masters_tool(tmp_path, monkeypatch):
    """最初の1回の取り込み。シートの順に並び、入れた状態が「最初の状態」になる。"""
    from openpyxl import Workbook

    from tests.test_sheet_import import COURSE_ROWS, ROOM_ROWS
    from tools import load_masters

    wb = Workbook()
    wb.remove(wb.active)
    for name, rows in (("体験授業一覧", COURSE_ROWS), ("教室", ROOM_ROWS)):
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    wb.save(tmp_path / "s.xlsx")
    db = str(tmp_path / "l.db")
    assert load_masters.main([str(tmp_path / "s.xlsx"), "--sqlite", db]) == 0
    r = Repo(SqliteBackend(db))
    assert [c["name"] for c in masters.ordered(r.read("course"))] == ["ゲーム制作体験", "手描きイラスト体験", "ロボット体験"]
    assert [b["initial"] for b in masters.list_backups(r)] == [True]


def test_software_check_alert(tmp_path, monkeypatch):
    """3月と8月だけ出て、教室を確認するたびに減り、全部済むと消える。月は設定で変えられる。"""
    monkeypatch.setenv("LOCAL_DB_PATH", str(tmp_path / "ui.db"))
    monkeypatch.delenv("DATABRICKS_WAREHOUSE_ID", raising=False)
    sys.modules.pop("app", None)
    mod = importlib.import_module("app")
    repo = mod.repo
    sample_data.seed_masters(repo, confirmed_on=date(2027, 2, 28))

    def shown(day):
        monkeypatch.setattr(masters, "today_jst", lambda: day)
        return "教室のソフトを確認する月" in str(mod.render("plan", "2027", "5", 0)[2])

    march = date(2027, 3, 1)
    assert [shown(date(2027, m, 1)) for m in range(1, 13)] == [m in (3, 8) for m in range(1, 13)]
    assert "ソフト未確認" in str(mod.ui_masters.room_list(repo, repo.load(MONTH)) if shown(march) else "")
    rooms = masters.rooms_to_check(repo.load(MONTH).ctx, march)
    masters.save_room(repo, rooms[0], {**masters.room_detail(repo, rooms[0]), "usable": False})  # 使わない教室は数えない
    for r in rooms[1:]:
        assert shown(march)
        masters.save_room(repo, r, {**masters.room_detail(repo, r), "confirm": True})
    assert not shown(date(2027, 3, 31)) and shown(date(2027, 8, 1))  # 8月にはもう一度お願いする

    s = repo.load_settings()
    assert s.check_months == "3,8"
    s.check_months = "4"
    repo.save_settings(s)
    assert shown(date(2027, 4, 1)) and not shown(date(2027, 8, 1))
    s.check_months = ""
    repo.save_settings(s)
    assert repo.load_settings().check_months == "" and not any(shown(date(2027, m, 1)) for m in range(1, 13))
