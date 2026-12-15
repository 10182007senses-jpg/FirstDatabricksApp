"""提案の受け箱(scheduler/proposal.py)のテスト。"""
import pytest

from scheduler import demo_data, manager, proposal, solver
from scheduler.data_access import Repo, SqliteBackend

M = demo_data.MONTH


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, with_answers=True)
    return r


def state(r):
    b = r.load(M)
    return (proposal.plan_hash(b.assignments), sorted(b.ctx.room_blocks.items()), sorted(b.ctx.availability),
            len(r.read("teacher")), b.status)


def new_plan_changes(r):
    b = r.load(M)
    plan = solver.generate(b.ctx)
    return [{"op": "replace_plan", "assignments": [
        {"slot_id": a.slot_id, "course_id": a.course_id, "teacher_id": a.teacher_id, "room_id": a.room_id}
        for a in plan]}]


def test_nothing_changes_until_approved(repo):
    before = state(repo)
    p = proposal.create(repo, M, "new_plan", "form", "早見表の案", new_plan_changes(repo),
                        attachments={"messages": [{"teacher_id": "t_d03", "kind": "notice", "subject": "s", "body": "b"}]})
    assert state(repo) == before
    assert proposal.list_proposals(repo, M, proposal.OPEN)[0]["proposal_id"] == p["proposal_id"]
    out = proposal.approve(repo, p["proposal_id"])
    assert out["result"] == "applied"
    b = repo.load(M)
    assert b.assignments and b.status == "draft"
    assert [m.status for m in b.messages] == ["preview"]


def test_undo_restores_previous_state(repo):
    p = proposal.create(repo, M, "new_plan", "form", "案", new_plan_changes(repo))
    proposal.approve(repo, p["proposal_id"])
    after_plan = state(repo)
    a = repo.load(M).assignments[0]
    changes = [{"op": "add_room_block", "room_id": a.room_id, "slot_id": a.slot_id, "reason": "説明会"},
               {"op": "set_assignment", "assignment_id": a.assignment_id, "remove": True}]
    p2 = proposal.create(repo, M, "change", "mail", "教室が使えない", changes)
    assert proposal.approve(repo, p2["proposal_id"])["result"] == "applied"
    assert state(repo) != after_plan
    undone = proposal.undo(repo, M)
    assert undone["status"] == proposal.UNDONE
    assert state(repo) == after_plan


def test_stale_proposal_is_not_applied(repo):
    p1 = proposal.create(repo, M, "new_plan", "form", "案", new_plan_changes(repo))
    proposal.approve(repo, p1["proposal_id"])
    a = repo.load(M).assignments[0]
    p2 = proposal.create(repo, M, "change", "chat", "外す",
                         [{"op": "set_assignment", "assignment_id": a.assignment_id, "remove": True}])
    manager.create_plan(repo, M)  # 人が案を作り直した
    before = state(repo)
    out = proposal.approve(repo, p2["proposal_id"])
    assert out["result"] == proposal.STALE
    assert state(repo) == before


def test_rule_violation_needs_second_confirmation(repo):
    p1 = proposal.create(repo, M, "new_plan", "form", "案", new_plan_changes(repo))
    proposal.approve(repo, p1["proposal_id"])
    a, b2 = [x for x in repo.load(M).assignments if x.slot_id == repo.load(M).assignments[0].slot_id][:2]
    # 同じ枠の別の授業と同じ教室にする → 教室の重なり
    p = proposal.create(repo, M, "user_change", "chat", "教室を変える",
                        [{"op": "set_assignment", "assignment_id": a.assignment_id, "room_id": b2.room_id}])
    assert p["findings"]
    before = state(repo)
    assert proposal.approve(repo, p["proposal_id"])["result"] == "needs_confirm"
    assert state(repo) == before
    assert proposal.approve(repo, p["proposal_id"], confirm_findings=True)["result"] == "applied"


def test_master_row_with_duplicate_name_warns(repo):
    p = proposal.create(repo, M, "master", "chat", "先生を追加",
                        [{"op": "add_master_row", "table": "teacher",
                          "row": {"teacher_id": "t_new", "name": "相沢 陽菜", "active": True, "email": None}}])
    assert any(f["rule"] == "重複" for f in p["findings"])
    n = len(repo.read("teacher"))
    assert proposal.approve(repo, p["proposal_id"])["result"] == "needs_confirm"
    proposal.approve(repo, p["proposal_id"], confirm_findings=True)
    assert len(repo.read("teacher")) == n + 1
    proposal.undo(repo, M)
    assert len(repo.read("teacher")) == n


def test_newer_plan_supersedes_open_plan(repo):
    p1 = proposal.create(repo, M, "new_plan", "form", "案1", new_plan_changes(repo))
    p2 = proposal.create(repo, M, "new_plan", "form", "案2", new_plan_changes(repo))
    assert proposal.get(repo, p1["proposal_id"])["status"] == proposal.SUPERSEDED
    assert [p["proposal_id"] for p in proposal.list_proposals(repo, M, proposal.OPEN)] == [p2["proposal_id"]]


def test_reject_and_processed_guard(repo):
    p = proposal.create(repo, M, "new_plan", "form", "案", new_plan_changes(repo))
    proposal.reject(repo, p["proposal_id"])
    with pytest.raises(proposal.ProposalError):
        proposal.approve(repo, p["proposal_id"])


def test_undo_refused_after_manual_edit(repo):
    p = proposal.create(repo, M, "new_plan", "form", "案", new_plan_changes(repo))
    proposal.approve(repo, p["proposal_id"])
    manager.create_plan(repo, M)
    b = repo.load(M)
    if proposal.plan_hash(b.assignments) == proposal.get(repo, p["proposal_id"])["snapshot"]["after_hash"]:
        pytest.skip("作り直しても同じ案になった")
    with pytest.raises(proposal.ProposalError):
        proposal.undo(repo, M)
