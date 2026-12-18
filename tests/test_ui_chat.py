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
    assert "提案1件" in html and p["title"] in html and "見本 1通" in html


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
    assert "要確認2件" in html and "臨時の相談" in html
    for it in repo.read("agent_item", "status = ?", ["needs_review"]):
        ui_chat.mark_reviewed(repo, it["item_key"])
    assert "要確認が" not in str(ui_chat.panel(repo, M))


def test_aside_width_is_clamped():
    assert ui_chat.aside_config(500)["width"] == 500
    assert ui_chat.aside_config(50)["width"] == ui_chat.MIN_WIDTH
    assert ui_chat.aside_config(5000)["width"] == ui_chat.MAX_WIDTH
    assert ui_chat.aside_config("x")["width"] == ui_chat.WIDTH
    assert ui_chat.aside_config(closed=True)["collapsed"]["desktop"] is True


# ---------------------------------------------------------------- 動いていることの表示・話しかけ(T10・T13)

from agent import form_watch, run  # noqa: E402
from scheduler.llm import LLMClient  # noqa: E402

M = demo_data.MONTH


@pytest.fixture
def agent_repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    return r


def texts(component):
    """Dash の部品から文字だけを集める。"""
    out = []
    def walk(c):
        if isinstance(c, str):
            out.append(c)
        elif isinstance(c, (list, tuple)):
            for x in c:
                walk(x)
        elif hasattr(c, "children"):
            walk(c.children)
    walk(component)
    return " ".join(out)


def test_status_bar_before_and_after_a_run(agent_repo):
    assert "まだ一度も動いていません" in ui_chat.status_line(agent_repo)
    run.run_once(agent_repo, lambda _id: demo_data.form_rows())
    t = ui_chat.status_line(agent_repo)
    assert "最後に見張った" in t and "回答10行" in t and "定期実行なし" in t
    bar = ui_chat.status_bar(agent_repo)
    assert bar.label == t and "次:手動" in texts(bar)  # 画面には短く、全文は重ねると出る
    agent_repo.save_agent_settings({"agent_job_minutes": "30"})
    assert "30分ごと" in ui_chat.status_line(agent_repo)
    assert "次 " in texts(ui_chat.status_bar(agent_repo))


def test_status_bar_shows_failure(agent_repo):
    def broken(_id):
        raise RuntimeError("シートが読めない")
    run.run_once(agent_repo, broken)
    assert "失敗" in ui_chat.status_line(agent_repo)
    assert "失敗" in texts(ui_chat.status_bar(agent_repo))


def test_ai_greeting_uses_only_masked_facts(agent_repo):
    run.run_once(agent_repo, lambda _id: demo_data.form_rows())
    seen = []
    client = LLMClient(transport=lambda s, u: seen.append(u) or "提案が1件あります。確認してください。")
    text = ui_chat.ai_message(agent_repo, M, None, client)
    assert text == "提案が1件あります。確認してください。"
    assert "未処理の提案:1件" in seen[0] and "要確認:2件" in seen[0]
    names = [t.name for t in agent_repo.load(M).ctx.teachers.values()]
    assert not any(n in seen[0] for n in names)  # 先生の名前は記号にして渡す
    ui_chat.ai_message(agent_repo, M, None, client)
    assert len(seen) == 1  # 同じ事実なら AI を呼び直さない


def test_greeting_falls_back_when_ai_is_unavailable(agent_repo):
    assert ui_chat.ai_message(agent_repo, M, None, LLMClient(endpoint="")) is None
    assert ui_chat.ai_message(agent_repo, M, None, LLMClient(transport=lambda s, u: "")) is None
    failing = LLMClient(transport=lambda s, u: (_ for _ in ()).throw(RuntimeError("落ちた")))
    assert ui_chat.ai_message(agent_repo, M, None, failing) is None
    # 画面には決まった文が出る
    assert ui_chat.greeting(agent_repo, M) in texts(ui_chat.panel(agent_repo, M, None, [], None))
    hello = {"month": M, "text": "AI の挨拶です"}
    assert "AI の挨拶です" in texts(ui_chat.panel(agent_repo, M, None, [], hello))
    assert "AI の挨拶です" not in texts(ui_chat.panel(agent_repo, M, None, [], {"month": "2027-02", "text": "AI の挨拶です"}))


def test_marker_changes_when_agent_does_something(agent_repo):
    m0 = ui_chat.marker(agent_repo, M)
    assert ui_chat.marker(agent_repo, M) == m0  # 何もなければ変わらない
    since = proposal.now()
    run.run_once(agent_repo, lambda _id: demo_data.form_rows())
    assert ui_chat.marker(agent_repo, M) != m0
    text = ui_chat.news_text(agent_repo, M, since, None)  # AI なしでも話せる
    assert text.startswith("新しい動きがあります") and "提案1件" in text


def test_activity_counts_only_since(agent_repo):
    run.run_once(agent_repo, lambda _id: demo_data.form_rows())
    later = proposal.now()
    act = ui_chat.activity(agent_repo, M, later)
    assert act["runs"] == 0 and act["items"] == [] and act["open"] == 1


def test_poll_minutes_setting(agent_repo):
    assert ui_chat.poll_minutes(agent_repo) == 30
    agent_repo.save_agent_settings({"agent_poll_minutes": "0"})
    assert ui_chat.poll_minutes(agent_repo) == 0
    agent_repo.save_agent_settings({"agent_poll_minutes": "abc"})
    assert ui_chat.poll_minutes(agent_repo) == 30


def test_news_and_greeting_are_written_separately(agent_repo):
    calls = []
    client = LLMClient(transport=lambda s, u: calls.append(s) or f"文{len(calls)}")
    run.run_once(agent_repo, lambda _id: demo_data.form_rows())
    assert ui_chat.ai_message(agent_repo, M, None, client) == "文1"
    assert ui_chat.news_text(agent_repo, M, None, client) == "文2"  # 同じ事実でも、話す場面が違えば別に書く


@pytest.mark.parametrize("answer", ["B 先生とC先生の回答を取り込みました", "講師Zの回答があります"])
def test_ai_text_with_leftover_codes_is_not_shown(agent_repo, answer):
    assert ui_chat.ai_message(agent_repo, M, None, LLMClient(transport=lambda s, u: answer)) is None


# ---------------------------------------------------------------- 返事を待たない送信

def _wait_done(job_id, history, limit=5.0):
    import time as _t
    end = _t.time() + limit
    while _t.time() < end:
        out, created = ui_chat.check_send(job_id, history)
        if out is not None:
            return out, created
        _t.sleep(0.02)
    raise AssertionError("終わらない")


def test_send_shows_thinking_then_answer(agent_repo):
    import threading as _th
    gate = _th.Event()

    def slow(msgs, tools):
        gate.wait(2)
        return {"content": "答えです"}
    client = LLMClient(chat_transport=slow)
    shown, job = ui_chat.start_send(agent_repo, M, "こんにちは", [], client)
    assert [h["content"] for h in shown] == ["こんにちは", ui_chat.THINKING] and shown[-1]["pending"] == job
    assert ui_chat.check_send(job, shown) == (None, 0)  # まだ考え中
    assert "考え中" in texts(ui_chat.panel(agent_repo, M, None, shown, None))
    gate.set()
    out, created = _wait_done(job, shown)
    assert [h["content"] for h in out] == ["こんにちは", "答えです"] and created == 0
    assert not any(h.get("pending") for h in out)


def test_send_failure_is_shown_in_words(agent_repo, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("こわれた")
    monkeypatch.setattr(ui_chat.chat, "ask", boom)
    shown, job = ui_chat.start_send(agent_repo, M, "q", [], LLMClient(chat_transport=lambda m, t: {"content": "x"}))
    out, _ = _wait_done(job, shown)
    assert "失敗" in out[-1]["content"] and "こわれた" in out[-1]["content"]


def test_send_gives_up_after_wait_limit(agent_repo, monkeypatch):
    import threading as _th
    gate = _th.Event()
    client = LLMClient(chat_transport=lambda m, t: gate.wait(5) and {"content": "遅い"})
    shown, job = ui_chat.start_send(agent_repo, M, "q", [], client)
    monkeypatch.setattr(ui_chat, "WAIT_LIMIT", 0)
    out, _ = ui_chat.check_send(job, shown)
    assert "時間がかかりすぎ" in out[-1]["content"]
    gate.set()


def test_unknown_job_after_restart(agent_repo):
    history = [{"role": "user", "content": "q"}, {"role": "assistant", "content": ui_chat.THINKING, "pending": "gone"}]
    out, _ = ui_chat.check_send("gone", history)
    assert "再起動" in out[-1]["content"]


def test_send_counts_created_proposals(agent_repo):
    calls = iter([{"tool_calls": [{"id": "1", "function": {"name": "propose_new_room", "arguments": '{"name": "701"}'}}]},
                  {"content": "作りました"}])
    shown, job = ui_chat.start_send(agent_repo, M, "701を足して", [], LLMClient(chat_transport=lambda m, t: next(calls)))
    out, created = _wait_done(job, shown)
    assert out[-1]["content"] == "作りました" and created == 1
