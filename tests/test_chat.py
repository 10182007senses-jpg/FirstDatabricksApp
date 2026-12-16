"""AI チャットのツール(scheduler/chat.py)と会話のくり返し(llm.LLMClient.chat)のテスト。AI は偽物。"""
import json

import pytest

import ui_chat
from scheduler import chat, demo_data, llm, proposal, solver
from scheduler.data_access import Repo, SqliteBackend

M = demo_data.MONTH


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, with_answers=True)
    b = r.load(M)
    rows = [{"slot_id": a.slot_id, "course_id": a.course_id, "teacher_id": a.teacher_id, "room_id": a.room_id}
            for a in solver.generate(b.ctx)]
    p = proposal.create(r, M, "new_plan", "form", "案", [{"op": "replace_plan", "assignments": rows}])
    proposal.approve(r, p["proposal_id"])
    return r


def scripted(*replies):
    """順に返事を返す偽物の AI。送られたメッセージも記録する。"""
    sent = []
    it = iter(replies)

    def transport(msgs, tools):
        sent.append(json.loads(json.dumps(msgs)))
        return next(it)
    return transport, sent


def call(name, **args):
    return {"tool_calls": [{"id": "1", "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


def state(r):
    b = r.load(M)
    return proposal.plan_hash(b.assignments), len(r.read("teacher"))


def test_tools_cannot_change_data(repo):
    """AI に渡すツールは、どれを呼んでも割り当て・マスターを変えない(提案を作るだけ)。"""
    before = state(repo)
    t = chat.Tools(repo, M)
    a = repo.load(M).assignments[0]
    c = repo.load(M).ctx
    d = c.slots[a.slot_id].day
    per = "am" if c.slots[a.slot_id].period == "AM" else "pm"
    for name, args in [("get_plan", {}), ("get_availability", {}), ("get_free_rooms", {"day": d.isoformat(), "period": per}),
                       ("get_masters", {"kind": "teacher"}), ("list_proposals", {}), ("get_agent_log", {}),
                       ("explain_screen", {"topic": "提案"}),
                       ("propose_assignment_change", {"day": d.isoformat(), "period": per,
                                                      "target_room": c.room_name(a.room_id), "remove": True}),
                       ("propose_new_teacher", {"name": "山田さん", "courses": ["デジタルイラスト"]}),
                       ("propose_new_room", {"name": "507"})]:
        out = t.run(name, args)
        assert "error" not in out, (name, out)
    assert state(repo) == before
    assert len(proposal.list_proposals(repo, M, proposal.OPEN)) == 3
    assert not any(td["function"]["name"].startswith(("approve", "apply")) for td in chat.TOOLS)


def test_ambiguous_target_returns_candidates(repo):
    a = repo.load(M).assignments[0]
    c = repo.load(M).ctx
    d = c.slots[a.slot_id].day
    out = chat.Tools(repo, M).run("propose_assignment_change",
                                  {"day": f"{d.month}/{d.day}", "period": "am" if c.slots[a.slot_id].period == "AM" else "pm",
                                   "new_teacher": "相沢"})
    assert "error" in out and len(out["候補"]) > 1


def test_teacher_count_question(repo):
    c = repo.load(M).ctx
    tid = repo.load(M).assignments[0].teacher_id
    n = sum(1 for a in repo.load(M).assignments if a.teacher_id == tid)
    out = chat.Tools(repo, M).run("get_plan", {"teacher": c.teacher_name(tid)})
    assert out["件数"] == n


def test_chat_loop_masks_names_and_creates_proposal(repo):
    a = repo.load(M).assignments[0]
    c = repo.load(M).ctx
    d = c.slots[a.slot_id].day
    per = "am" if c.slots[a.slot_id].period == "AM" else "pm"
    other = next(t for t in c.teacher_courses if a.course_id in c.teacher_courses[t] and t != a.teacher_id)
    transport, sent = scripted(
        call("get_plan", day=d.isoformat(), period=per),
        call("propose_assignment_change", day=d.isoformat(), period=per, target_room=c.room_name(a.room_id),
             new_teacher="講師" + "?"),  # 下で差し替える
        {"content": "提案を作りました。カードで承認してください。"},
    )
    # 2回目の呼び出しでは、1回目に送られた記号(講師X)を使う
    client = llm.LLMClient(endpoint="", chat_transport=None)
    masker = llm.NameMasker([t.name for t in c.teachers.values()])
    replies = [call("get_plan", day=d.isoformat(), period=per),
               call("propose_assignment_change", day=d.isoformat(), period=per, target_room=c.room_name(a.room_id),
                    new_teacher=masker.mask(c.teacher_name(other))),
               {"content": "提案を作りました。カードで承認してください。"}]
    transport, sent = scripted(*replies)
    client = llm.LLMClient(endpoint="", chat_transport=transport)
    history, created = ui_chat.handle_send(repo, M, f"{d.month}/{d.day}の授業を{c.teacher_name(other)}先生に", [], client)
    assert created == 1
    assert history[-1]["content"].startswith("提案を作りました")
    # AI に送った文には、本物の講師名が入っていない
    blob = json.dumps(sent, ensure_ascii=False)
    assert not any(t.name in blob for t in c.teachers.values())
    p = proposal.list_proposals(repo, M, proposal.OPEN)[0]
    assert p["changes"][0]["teacher_id"] == other


def test_chat_failure_is_reported_softly(repo):
    def broken(msgs, tools):
        raise RuntimeError("down")
    client = llm.LLMClient(endpoint="", chat_transport=broken)
    history, created = ui_chat.handle_send(repo, M, "こんにちは", [], client)
    assert created == 0 and "つながりませんでした" in history[-1]["content"]
