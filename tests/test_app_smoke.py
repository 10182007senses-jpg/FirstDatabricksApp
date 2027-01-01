"""画面の組み立てテスト。すべてのタブを、空の状態・デモデータ・確定後で作ってみて、例外が出ないことを確かめる。"""
from datetime import date

import pytest


@pytest.fixture
def app_module(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DB_PATH", str(tmp_path / "ui.db"))
    monkeypatch.delenv("DATABRICKS_WAREHOUSE_ID", raising=False)
    import importlib
    import sys

    sys.modules.pop("app", None)
    mod = importlib.import_module("app")
    return mod


def render_all(mod, month):
    for tab in ("prep", "plan", "msg", "master", "settings"):
        body = mod.render(tab, month[:4], str(int(month[5:])), 0)[0]
        assert body is not None
        # 失敗したときは「データを読み込めませんでした」の Alert が返るので、それではないことを見る
        assert "読み込めませんでした" not in str(body), tab


def test_layout_and_tabs_render(app_module):
    mod = app_module
    mod.layout()
    month = "2026-12"
    render_all(mod, month)  # 空の状態
    from scheduler import manager, sample_data

    assert mod.next_action(mod.repo.load(month))[0] == 0

    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    sample_data.seed_month(mod.repo, month)
    mod.repo.save_events(month, {date(2026, 12, 6): "ゲームお仕事体験"})
    render_all(mod, month)
    assert mod.next_action(mod.repo.load(month))[0] == 1
    manager.create_plan(mod.repo, month)
    render_all(mod, month)
    assert mod.next_action(mod.repo.load(month))[0] == 2
    assert not manager.confirm(mod.repo, month)
    assert mod.next_action(mod.repo.load(month))[0] == 3
    manager.create_messages(mod.repo, month, "鈴木")
    render_all(mod, month)
    manager.mark_contacted(mod.repo, month)
    assert mod.next_action(mod.repo.load(month))[0] == 4


def test_master_tab_has_no_sheet_import_or_old_tables(app_module):
    """マスターは画面だけで直す。デモデータのボタンは、マスターが空のときだけ出す。"""
    from scheduler import sample_data

    mod = app_module
    assert "デモデータを入れる" in str(mod.render("master", "2026", "12", 0)[0])
    sample_data.seed_masters(mod.repo)
    body = str(mod.render("master", "2026", "12", 0)[0])
    assert all(w in body for w in ("授業を追加", "講師を追加", "教室を追加", "系統を追加", "前の状態に戻す"))
    assert not any(w in body for w in ("調整共有シート", "今までの表", "デモデータを入れる", "DataTable"))


def test_quickref_export_matches_sheet_layout(app_module):
    from io import BytesIO

    from openpyxl import load_workbook

    from scheduler import manager, quickref, sample_data

    mod = app_module
    month = "2026-12"
    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    sample_data.seed_month(mod.repo, month)
    mod.repo.save_events(month, {date(2026, 12, 6): "ゲームお仕事体験"})
    manager.create_plan(mod.repo, month)
    b = mod.repo.load(month)
    ws = load_workbook(BytesIO(quickref.build_quickref(b.assignments, b.ctx)))["202612"]
    assert ws["B3"].value == "イベント名" and "選べる体験授業" in ws["E3"].value
    days = [ws.cell(row=r, column=2).value for r in range(4, ws.max_row + 1, 4)]
    days = [d for d in days if d is not None and d != "色の見方"]
    assert [d.date() for d in days] == sorted({s.day for s in b.ctx.slots.values()})
    assert ws["D4"].value == "ゲームお仕事体験"
    assert "先生" in ws["E5"].value  # 授業名の下の行は「講師 教室」
    # 授業のマスは系統ごとの色、表の下に色の見方
    colors = quickref.genre_colors(b.ctx)
    first = next(a for a in b.assignments if b.ctx.slots[a.slot_id].day == date(2026, 12, 6))
    fills = {ws.cell(row=r, column=col).fill.fgColor.rgb for r in (4, 6) for col in range(5, 10)}
    assert "FF" + colors[b.ctx.genre_of(first.course_id)] in fills
    cells = [c.value for r in ws.iter_rows() for c in r]
    assert "色の見方" in cells and all(g.name in cells for g in b.ctx.genres.values())


def test_plan_tab_names_rows_without_slot(app_module):
    """開催枠から外れた枠の行(古いデータ)は、ID ではなく「(開催枠なし)」と出す。"""
    from scheduler import manager, sample_data

    mod = app_module
    month = "2026-12"
    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    sample_data.seed_month(mod.repo, month)
    manager.create_plan(mod.repo, month)
    b = mod.repo.load(month)
    last = b.ctx.sorted_slots()[-1]
    mod.repo.save_slots(month, [(s.day, s.period) for s in b.ctx.sorted_slots() if s is not last])  # 古い作り方
    body = str(mod.render("plan", "2026", "12", 0)[0])
    assert "(開催枠なし)" in body


def test_settings_store_only_changes(app_module):
    from scheduler.models import Settings

    repo = app_module.repo
    repo.save_settings(Settings(mail_subject="お願い"))
    assert [r["setting_key"] for r in repo.read("app_setting")] == ["mail_subject"]  # 変えた項目だけ
    body = str(app_module.render("settings", "2026", "12", 0)[0])
    assert "お願い" in body and "2026年12月のデータを消す" in body and "割り当ての作り方" not in body


def test_availability_upload_callback_is_wired(app_module):
    import base64

    mod = app_module
    text = "講師名,日付,時間帯\n青木,2026-12-06,午前\n"
    contents = "data:text/csv;base64," + base64.b64encode(text.encode()).decode()
    assert mod.import_upload.__wrapped__(contents, "a.csv", "2026", "12")[0] is not None


def test_no_duplicate_callback_outputs(app_module):
    """同じ出力・同じ入力のコールバックが2つあると、ブラウザで画面が真っ白になる。"""
    from collections import Counter

    outs = Counter(cb["output"] for cb in app_module.app._callback_list)
    assert [o for o, n in outs.items() if n > 1] == []


def test_plan_grid_matches_quickref_layout(app_module):
    """割り当て案の画面は、出力する早見表と同じ並び(同じ layout)で、マスを押して直せる。"""
    from scheduler import manager, quickref, sample_data

    mod = app_module
    month = "2026-12"
    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    sample_data.seed_month(mod.repo, month)
    manager.create_plan(mod.repo, month)
    b = mod.repo.load(month)
    body = str(mod.render("plan", "2026", "12", 0)[0])
    width, blocks = quickref.layout(b.assignments, b.ctx)
    for blk in blocks:
        for i, cell in enumerate(blk.cells):
            assert f"'day': '{blk.day.isoformat()}', 'i': {i}" in body or f'"i": {i}' in body
            if cell is not None:
                assert cell.who in body
    rows = [{"assignment_id": a.assignment_id, "slot_id": a.slot_id, "course_id": a.course_id,
             "teacher_id": a.teacher_id, "room_id": a.room_id} for a in b.assignments]
    day = blocks[0].day
    busy = {r["teacher_id"] for r in rows if b.ctx.slots[r["slot_id"]].day == day}
    labels = mod.teacher_data(b.ctx, day, rows)
    flags = ["(授業あり)" in x["label"] for x in labels]
    assert flags == sorted(flags)  # 空いている講師が先
    assert all(("(授業あり)" in x["label"]) == (x["value"] in busy) for x in labels)


def test_every_button_has_callback():
    import app
    deps = str(app.app.callback_map)
    for bid in ("plan-create", "plan-save", "plan-confirm", "plan-unconfirm", "msg-create"):
        assert f"'{bid}'" in deps or f'"{bid}"' in deps or bid in deps, bid


def test_plan_tab_shows_only_what_is_needed(app_module):
    """② 割り当て案は、件数・満たせていないルール・組めなかった理由を出さない。違反があるときだけ理由を出す。"""
    from dataclasses import replace

    from scheduler import manager, rules, sample_data

    mod, month = app_module, "2026-12"
    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    sample_data.seed_month(mod.repo, month)
    manager.create_plan(mod.repo, month)
    removed = ("なるべく守るルール", "確認してほしいこと", "組めなかった理由", "先生の手修正")

    def body():
        return str(mod.render("plan", "2026", "12", 0)[0])

    b = mod.repo.load(month)
    left_out = b.assignments[0].teacher_id  # 1人を割り当てから外し、前なら理由の一覧が出ていた状態にする
    mod.repo.save_assignments(month, [x for x in b.assignments if x.teacher_id != left_out])
    b = mod.repo.load(month)
    rv = manager.review(b.assignments, b.ctx)
    assert rv.unplaced and rv.should and not rv.must
    assert not [w for w in removed + ("必ず守るルールの違反", "確定済みです") if w in body()]

    mod.repo.set_status(month, "confirmed")
    assert "確定済みです" in body() and not [w for w in removed if w in body()]

    mod.repo.set_status(month, "draft")
    a = b.assignments[0]
    other = next(x for x in b.assignments if x.slot_id == a.slot_id and x.room_id != a.room_id)
    broken = [replace(x, room_id=a.room_id) if x is other else x for x in b.assignments]  # 同じ教室に2つ
    mod.repo.save_assignments(month, broken)
    found = rules.check_must(broken, b.ctx)
    assert found and "必ず守るルールの違反" in body() and found[0].message in body()


def test_rooms_always_off(app_module):
    """「いつも使わない教室」は案に使われず、今の案で使っていれば違反になり、外すと戻る。"""
    from dash.exceptions import PreventUpdate

    from scheduler import manager, rules, sample_data

    mod, month = app_module, "2026-12"
    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    sample_data.seed_month(mod.repo, month)
    manager.create_plan(mod.repo, month)
    room = mod.repo.load(month).assignments[0].room_id
    name = mod.repo.load(month).ctx.room_name(room)

    mod.save_rooms_off({room})
    b = mod.repo.load(month)
    assert room not in b.ctx.rooms and b.ctx.room_name(room) == name  # 前の案や過去の月でも名前は出る
    found = [f for f in rules.check_must(b.assignments, b.ctx) if "いつも使わない教室" in f.message]
    assert found and name in found[0].message
    body = str(mod.render("prep", "2026", "12", 0)[0])
    assert "いつも使わない教室" in body and room in body

    manager.create_plan(mod.repo, month)
    b = mod.repo.load(month)
    assert b.assignments and room not in {a.room_id for a in b.assignments}
    assert not rules.check_must(b.assignments, b.ctx)

    with pytest.raises(PreventUpdate):  # 画面を作り直しただけでは「変更あり」にならない
        mod.mark_rooms_off_dirty([room], [room])
    assert mod.mark_rooms_off_dirty([], [room]) is True
    with pytest.raises(ValueError):
        mod.save_rooms_off({r["room_id"] for r in mod.repo.read("room")})

    mod.save_rooms_off(set())
    assert room in mod.repo.load(month).ctx.rooms


def test_reset_all_keeps_a_way_back_for_masters(app_module):
    from scheduler import masters, sample_data

    mod = app_module
    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    n = len(mod.repo.read("course"))
    masters.backup(mod.repo, "消す前")
    mod.repo.reset_all()
    assert mod.repo.read("course") == []
    masters.restore(mod.repo, masters.list_backups(mod.repo)[0]["backup_id"])
    assert len(mod.repo.read("course")) == n


def test_mail_templates_for_every_kind(app_module):
    """依頼・割り当てなし・対応日なしの文面を設定画面で直すと、次の下書きに使われる。"""
    from scheduler import messages, sample_data, solver

    mod, kinds = app_module, ["notice", "unplaced", "declined"]
    sample_data.seed_masters(mod.repo)
    sample_data.seed_month(mod.repo, "2026-12")
    std = [messages.default_template(k) for k in kinds]
    ids = [{"type": "mail-body", "kind": k} for k in kinds]

    def save(bodies):
        return str(mod.save_mail.__wrapped__(1, [t[0] for t in std], bodies, ids)[0])

    assert "依頼" in save(["日程なし", std[1][1], std[2][1]])
    assert "割り当てなし" in save([std[0][1], "{日程}", std[2][1]])
    assert not mod.repo.read("app_setting")  # だめなときは何も保存しない
    save([std[0][1], "{先生名}先生 {月}は組めませんでした {差出人}", "{先生名}先生 来月お願いします"])
    assert {r["setting_key"] for r in mod.repo.read("app_setting")} == {"unplaced_body", "declined_body"}
    assert "来月お願いします" in str(mod.render("settings", "2026", "12", 0)[0])

    c = mod.repo.load("2026-12").ctx
    plan = solver.generate(c)
    out_id, no_id = sorted(c.teachers)[:2]
    plan = [a for a in plan if a.teacher_id not in (out_id, no_id)]
    slot = next(iter(c.slots))
    c.availability = {(t, s) for t, s in c.availability if t not in (out_id, no_id)} | {(out_id, slot)}
    c.respondents = set(c.respondents) | {out_id, no_id}
    body = {m.teacher_id: m.body for m in messages.build_messages(plan, c, "竹内")}
    assert body[out_id].endswith("先生 12月は組めませんでした 竹内") and body[no_id].endswith("先生 来月お願いします")


def test_changing_prep_unconfirms(app_module):
    """確定・連絡済のあとに準備の内容を変えて保存すると、確定が解除される。同じ内容の保存なら確定のまま。"""
    from scheduler import manager, sample_data

    mod, repo, m = app_module, app_module.repo, "2026-12"
    sample_data.seed_masters(repo)
    sample_data.seed_month(repo, m)
    manager.create_plan(repo, m)
    c = repo.load(m).ctx
    days = sorted({s.day for s in c.slots.values()})
    day_ids = [{"type": "event", "day": d.isoformat()} for d in days]
    table = [{"day": s[:10], "period": "午前" if s[11:] == "AM" else "午後", "room_id": r, "reason": why}
             for (r, s), why in c.room_blocks.items()]
    av = sorted((t, s) for t in c.teachers for s in c.slots)

    def slots(names=None, drop=None):
        keys = sorted(c.slots)
        return mod.save_slots.__wrapped__(
            1, [k != drop for k in keys], [{"type": "slot", "key": k} for k in keys],
            names or [c.event_name(d) if d in c.events else "" for d in days], day_ids,
            [c.day_focus.get(d) for d in days], day_ids, "2026", "12")

    def avail(flip=None):
        return mod.save_availability.__wrapped__(
            1, [((t, s) in c.availability) != ((t, s) == flip) for t, s in av],
            [{"type": "av", "t": t, "s": s} for t, s in av], "2026", "12")

    def blocks(rows=table, off=()):
        return mod.save_blocks.__wrapped__(1, rows, list(off), "2026", "12")

    def after(save, *args, contacted=False, **kw):
        """確定(連絡済)にしてから保存し、(状態, 知らせに解除と書いてあるか) を返す。"""
        assert manager.confirm(repo, m) == [] and repo.load(m).status == "confirmed"
        if contacted:
            manager.create_messages(repo, m, "竹内")
            manager.mark_contacted(repo, m)
        out = str(save(*args, **kw)[0])
        status = repo.load(m).status
        assert all(a.status == ("draft" if status == "draft" else "confirmed") for a in repo.load(m).assignments)
        return status, "確定を解除しました" in out

    same, undone = ("confirmed", False), ("draft", True)
    assert [after(slots), after(avail), after(blocks)] == [same] * 3
    assert "確定が解除されます" in str(mod.render("prep", "2026", "12", 0)[0])
    assert after(slots, names=["新しいイベント"] * len(days)) == undone
    assert "確定が解除されます" not in str(mod.render("prep", "2026", "12", 0)[0])
    slots()  # 名前を戻す

    # 使っていない先生・教室を変えて、割り当て自体は違反にならないようにする
    used = {(a.teacher_id, a.slot_id) for a in repo.load(m).assignments}
    free = next(p for p in av if p not in used)
    assert after(avail, flip=free) == undone
    avail()
    rooms = {a.room_id for a in repo.load(m).assignments}
    spare = next((r for r in c.rooms if r not in rooms), None)
    busy = {(a.room_id, a.slot_id) for a in repo.load(m).assignments}
    r, s = next((r, s) for r in c.rooms for s in sorted(c.slots) if (r, s) not in busy | set(c.room_blocks))
    row = {"day": s[:10], "period": "午前" if s[11:] == "AM" else "午後", "room_id": r, "reason": "点検"}
    assert after(blocks, table + [row]) == undone
    blocks()
    if spare:
        assert after(blocks, off=[spare]) == undone
        blocks()
    assert after(blocks, table + [row], contacted=True) == undone
    assert repo.load(m).messages and all(x.status == "sent" for x in repo.load(m).messages)  # 送った連絡文は残る
    blocks()
    dropped = sorted(c.slots)[-1]
    assert after(slots, drop=dropped) == undone


def test_confirm_also_makes_drafts(app_module, monkeypatch):
    """確定すると、連絡文の下書きも続けてできる。下書きで失敗しても、確定は残る。"""
    from scheduler import manager, sample_data

    mod, month = app_module, "2026-12"
    confirm = mod.confirm_plan.__wrapped__
    sample_data.seed_masters(mod.repo, confirmed_on=date(2026, 11, 1))
    sample_data.seed_month(mod.repo, month)
    assert "割り当てがない" in str(confirm(1, None, "2026", "12")[0])
    manager.create_plan(mod.repo, month)
    assert "下書きを作りました" in str(confirm(1, "鈴木", "2026", "12")[0])
    b = mod.repo.load(month)
    assert b.status == "confirmed" and b.messages
    assert all(m.status not in ("preview", "sent") and "鈴木です" in m.body for m in b.messages)
    assert "下書きを作り直す" in str(mod.render("msg", "2026", "12", 0)[0])

    manager.unconfirm(mod.repo, month)
    confirm(1, None, "2026", "12")  # 名前をまだ入れていないとき
    assert "広報です" in mod.repo.load(month).messages[0].body

    manager.unconfirm(mod.repo, month)

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(mod.manager, "create_messages", boom)
    assert "下書きは作れませんでした" in str(confirm(1, None, "2026", "12")[0])
    assert mod.repo.load(month).status == "confirmed"
