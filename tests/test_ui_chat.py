"""チャット欄と提案カード(ui_chat.py)のテスト。"""
import pytest

import ui_chat
from scheduler import demo_data, proposal, solver
from scheduler.data_access import Repo, SqliteBackend

M = demo_data.MONTH


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, with_answers=True)
    return r


def plan_proposal(r):
    b = r.load(M)
    rows = [{"slot_id": a.slot_id, "course_id": a.course_id, "teacher_id": a.teacher_id, "room_id": a.room_id}
            for a in solver.generate(b.ctx)]
    return proposal.create(r, M, "new_plan", "form", "早見表の案", [{"op": "replace_plan", "assignments": rows}],
                           attachments={"messages": [{"teacher_id": "t_d03", "kind": "notice", "subject": "s", "body": "b"}]})


def test_panel_shows_greeting_and_cards(repo):
    assert "確認が要るものはありません" in str(ui_chat.panel(repo, M))
    p = plan_proposal(repo)
    html = str(ui_chat.panel(repo, M))
    assert "提案が1件" in html and p["title"] in html and "見本 1通" in html


def test_approve_then_undo_through_handlers(repo):
    p = plan_proposal(repo)
    text, color, pending = ui_chat.handle_approve(repo, p["proposal_id"], None)
    assert color == "teal" and pending is None
    assert repo.load(M).assignments
    assert "取り消す" in str(ui_chat.panel(repo, M))
    ui_chat.handle_undo(repo, M)
    assert not repo.load(M).assignments


def test_violation_needs_two_clicks(repo):
    p = plan_proposal(repo)
    ui_chat.handle_approve(repo, p["proposal_id"], None)
    a, b2 = [x for x in repo.load(M).assignments if x.slot_id == repo.load(M).assignments[0].slot_id][:2]
    bad = proposal.create(repo, M, "user_change", "chat", "教室を変える",
                          [{"op": "set_assignment", "assignment_id": a.assignment_id, "room_id": b2.room_id}])
    _, color, pending = ui_chat.handle_approve(repo, bad["proposal_id"], None)
    assert pending == bad["proposal_id"] and color == "orange"
    assert "もう一度押して承認" in str(ui_chat.panel(repo, M, pending))
    _, color, pending = ui_chat.handle_approve(repo, bad["proposal_id"], pending)
    assert color == "teal" and pending is None


def test_describe_changes_in_words(repo):
    p = plan_proposal(repo)
    ui_chat.handle_approve(repo, p["proposal_id"], None)
    b = repo.load(M)
    a = b.assignments[0]
    other = next(t for t in b.ctx.teachers if t != a.teacher_id)
    lines = ui_chat.describe_change({"op": "set_assignment", "assignment_id": a.assignment_id, "teacher_id": other}, b)
    assert "講師" in lines[0] and "→" in lines[0]
    assert "使えない" in ui_chat.describe_change({"op": "add_room_block", "room_id": "r_501", "slot_id": a.slot_id}, b)[0]


def test_quickref_file_is_excel(repo):
    p = plan_proposal(repo)
    data, name = ui_chat.quickref_file(repo, p["proposal_id"])
    assert data[:2] == b"PK" and name.endswith(".xlsx")


def test_needs_review_items_shown_and_cleared(repo):
    from agent import form_watch
    form_watch.watch(repo, M, demo_data.form_rows())
    html = str(ui_chat.panel(repo, M))
    assert "要確認が2件" in html and "臨時の相談" in html
    for it in repo.read("agent_item", "status = ?", ["needs_review"]):
        ui_chat.mark_reviewed(repo, it["item_key"])
    assert "要確認が" not in str(ui_chat.panel(repo, M))


def test_aside_width_is_clamped():
    assert ui_chat.aside_config(500)["width"] == 500
    assert ui_chat.aside_config(50)["width"] == ui_chat.MIN_WIDTH
    assert ui_chat.aside_config(5000)["width"] == ui_chat.MAX_WIDTH
    assert ui_chat.aside_config("x")["width"] == ui_chat.WIDTH
    assert ui_chat.aside_config(closed=True)["collapsed"]["desktop"] is True
