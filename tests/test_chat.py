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


def test_masker_hides_family_names_too():
    from scheduler.llm import NameMasker
    m = NameMasker(["宇野 結衣", "田中 一郎", "田中 二郎", "林 檎"])
    masked = m.mask("宇野先生と宇野 結衣先生、田中先生、林先生")
    assert "宇野" not in masked and masked.count(m.to_alias["宇野 結衣"]) == 2
    assert "田中先生" in masked  # 同じ名字が2人いるときは置き換えない(取り違え防止)
    assert "林先生" in masked  # 1文字の名字は置き換えない
    assert m.unmask(m.to_alias["宇野 結衣"]) == "宇野 結衣"


def test_unmask_accepts_spaced_and_fullwidth_alias():
    from scheduler.llm import NameMasker
    m = NameMasker([f"先生{i:02d} 名前" for i in range(30)])
    a, ab = m.to_alias["先生00 名前"], next(x for x in m.from_alias if len(x) == 4)
    assert m.unmask(a.replace("講師", "講師 ")) == "先生00 名前"
    assert m.unmask("講師Ａ") == m.from_alias["講師A"]
    assert m.unmask(ab) == m.from_alias[ab]  # 2文字の記号を1文字ずつにしない


# ---------------------------------------------------------------- 答えが空のとき(トークンの上限など)

from scheduler import llm as _llm  # noqa: E402


class _Resp:
    def __init__(self, status):
        self.status_code = status


class _HTTPError(Exception):
    def __init__(self, status):
        super().__init__(f"{status}")
        self.response = _Resp(status)


def _chat(replies):
    """replies を順に返す偽の AI。呼ばれた回数も数える。"""
    calls = []

    def transport(msgs, tools):
        calls.append(1)
        r = replies[min(len(calls), len(replies)) - 1]
        if isinstance(r, Exception):
            raise r
        return r
    client = _llm.LLMClient(chat_transport=transport)
    return client.chat("sys", [{"role": "user", "content": "q"}], [], lambda n, a: {}, []), calls


def test_empty_reply_after_token_limit_is_retried_once():
    out, calls = _chat([{"content": "", "_finish_reason": "length"}, {"content": "答えです"}])
    assert out["text"] == "答えです" and len(calls) == 2


def test_empty_reply_says_token_limit_in_words():
    out, calls = _chat([{"content": "", "_finish_reason": "length"}])
    assert "上限" in out["text"] and "トークン" in out["text"] and out["error"] == "length" and len(calls) == 2


def test_empty_reply_without_reason_is_not_blank():
    out, _ = _chat([{"content": [{"type": "reasoning", "summary": []}]}])
    assert out["text"].strip() and out["error"] == "empty"


def test_rate_limit_is_said_in_words():
    out, _ = _chat([_HTTPError(429)])
    assert "利用の上限" in out["text"] and out["error"] == "rate"


def test_other_errors_still_mean_ai_unavailable():
    out, _ = _chat([_HTTPError(500)])
    assert out["text"] is None


# ---------------------------------------------------------------- 教室が使えない・先生が来られない(チャットから)

def _assigned(repo):
    from scheduler import demo_data, proposal as P, solver
    b = repo.load(demo_data.MONTH)
    rows = [{"slot_id": a.slot_id, "course_id": a.course_id, "teacher_id": a.teacher_id, "room_id": a.room_id}
            for a in solver.generate(b.ctx)]
    p = P.create(repo, demo_data.MONTH, "new_plan", "form", "案", [{"op": "replace_plan", "assignments": rows}])
    assert P.approve(repo, p["proposal_id"])["result"] == "applied"
    return repo.load(demo_data.MONTH)


def test_room_block_tool_moves_or_removes_the_class(tmp_path):
    from scheduler import chat as C, demo_data, proposal as P
    from scheduler.data_access import Repo, SqliteBackend
    repo = Repo(SqliteBackend(":memory:")); repo.init_schema(); demo_data.seed(repo, with_answers=True)
    b = _assigned(repo)
    a = b.assignments[0]
    s = b.ctx.slots[a.slot_id]
    t = C.Tools(repo, demo_data.MONTH)
    out = t.run("propose_room_block", {"day": f"{s.day.month}/{s.day.day}", "period": s.period.lower(),
                                       "room": b.ctx.room_name(a.room_id)})
    assert "提案を作りました" in out["結果"] and len(t.created) == 1
    assert P.approve(repo, t.created[0]["proposal_id"])["result"] == "applied"
    after = repo.load(demo_data.MONTH)
    assert not [x for x in after.assignments if x.room_id == a.room_id and x.slot_id == a.slot_id]
    # 同じことを頼んでも、二重には作らない(もう使えない設定になっている)
    again = t.run("propose_room_block", {"day": f"{s.day.month}/{s.day.day}", "period": s.period.lower(),
                                         "room": b.ctx.room_name(a.room_id)})
    assert "変えることはありません" in again["結果"]


def test_room_block_tool_points_to_existing_card():
    from scheduler import chat as C, demo_data
    from scheduler.data_access import Repo, SqliteBackend
    repo = Repo(SqliteBackend(":memory:")); repo.init_schema(); demo_data.seed(repo, with_answers=True)
    b = _assigned(repo)
    a = b.assignments[0]
    s = b.ctx.slots[a.slot_id]
    args = {"day": f"{s.day.month}/{s.day.day}", "period": s.period.lower(), "room": b.ctx.room_name(a.room_id)}
    t = C.Tools(repo, demo_data.MONTH)
    t.run("propose_room_block", args)
    out = t.run("propose_room_block", args)
    assert "すでにあります" in out["結果"] and len(t.created) == 1


def test_absence_tool_finds_substitute_or_removes():
    from scheduler import chat as C, demo_data, proposal as P
    from scheduler.data_access import Repo, SqliteBackend
    repo = Repo(SqliteBackend(":memory:")); repo.init_schema(); demo_data.seed(repo, with_answers=True)
    b = _assigned(repo)
    a = b.assignments[0]
    s = b.ctx.slots[a.slot_id]
    t = C.Tools(repo, demo_data.MONTH)
    out = t.run("propose_absence", {"teacher": b.ctx.teacher_name(a.teacher_id), "day": f"{s.day.month}/{s.day.day}"})
    assert "提案を作りました" in out["結果"]
    assert P.approve(repo, t.created[0]["proposal_id"])["result"] == "applied"
    after = repo.load(demo_data.MONTH)
    assert not [x for x in after.assignments if x.teacher_id == a.teacher_id and x.slot_id == a.slot_id]


def test_bad_inputs_are_errors_not_crashes():
    from scheduler import chat as C, demo_data
    from scheduler.data_access import Repo, SqliteBackend
    repo = Repo(SqliteBackend(":memory:")); repo.init_schema(); demo_data.seed(repo, with_answers=True)
    t = C.Tools(repo, demo_data.MONTH)
    assert "error" in t.run("propose_room_block", {"day": "あした", "room": "501"})
    assert "error" in t.run("propose_room_block", {"day": "1/2", "room": "501"})  # 開催枠でない日
    assert "error" in t.run("propose_absence", {"teacher": "だれか", "day": "1/17"})
    assert t.created == []


def test_repeated_tool_call_is_not_run_twice():
    runs = []
    replies = [{"tool_calls": [{"id": "1", "function": {"name": "get_plan", "arguments": '{"day": "1/24"}'}}]},
               {"tool_calls": [{"id": "2", "function": {"name": "get_plan", "arguments": '{"day": "1/24"}'}}]},
               {"content": "答え"}]
    it = iter(replies)
    client = _llm.LLMClient(chat_transport=lambda m, t: next(it))
    out = client.chat("s", [{"role": "user", "content": "q"}], [], lambda n, a: runs.append(n) or {"ok": 1}, [])
    assert out["text"] == "答え" and runs == ["get_plan"]
