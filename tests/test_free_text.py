"""フォームの文章の答えを読む機能のテスト。AI は偽物。"""
import json

import pytest

import ui_chat
from agent import form_watch, free_text
from scheduler import demo_data, proposal
from scheduler.data_access import Repo, SqliteBackend
from scheduler.llm import LLMClient

M = demo_data.MONTH
T = "t_d03"  # 宇野 結衣。1/10・1/17 は終日、1/24 は不可、1/31 は終日
SLOT = "2027-01-17-PM"


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    return r


def sheet(answer="1/17は午前だけにしてほしい", who=T):
    """相談の列の代わりに「備考」がある回答シート。who だけが文章を書く。"""
    rows = [list(r) for r in demo_data.form_rows()]
    rows[0][-1] = "備考"
    for r in rows[1:]:
        r[-1] = answer if r[0] == demo_data.demo_email(who) else ""
    return rows


def ai(data, sent=None):
    def transport(system, user):
        if sent is not None:
            sent.append(system + user)
        return json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data
    return LLMClient(endpoint="", transport=transport)


def item(day="2027-01-17", periods=("pm",), kind="unavailable"):
    return {"type": kind, "day": day, "periods": list(periods)}


def only_open(repo):
    (p,) = proposal.list_proposals(repo, M, proposal.OPEN)
    return p


def test_text_is_put_into_the_plan_and_applied_on_approval(repo):
    sent = []
    out = form_watch.watch(repo, M, sheet(), ai({"items": [item()], "other": "", "unclear": ""}, sent))
    assert len(sent) == 1 and "宇野" not in sent[0]  # 空の答えは送らない。名前は記号にする
    p = only_open(repo)
    assert p["kind"] == "new_plan" and p["changes"][0] == {"op": "remove_availability", "teacher_id": T, "slot_id": SLOT}
    assert not [a for a in p["changes"][-1]["assignments"] if a["teacher_id"] == T and a["slot_id"] == SLOT]
    assert out["needs_review"] == 0 and "宇野 結衣先生" in p["reason"]
    assert (T, SLOT) in repo.load(M).ctx.availability  # 承認するまで変えない
    assert "対応できないにする" in str(ui_chat.panel(repo, M))
    assert proposal.approve(repo, p["proposal_id"], confirm_findings=True)["result"] == "applied"
    b = repo.load(M)
    assert (T, SLOT) not in b.ctx.availability and b.assignments
    proposal.undo(repo, M)
    assert (T, SLOT) in repo.load(M).ctx.availability


def test_available_adds_a_slot(repo):
    form_watch.watch(repo, M, sheet("1/24も午前なら行けます"), ai({"items": [item("2027-01-24", ["am"], "available")]}))
    p = only_open(repo)
    proposal.approve(repo, p["proposal_id"], confirm_findings=True)
    assert (T, "2027-01-24-AM") in repo.load(M).ctx.availability


def test_reading_is_kept_when_another_answer_arrives(repo):
    """承認の前にほかの先生の回答が届いて案を作り直しても、読み取った変更は消えない。"""
    rows = sheet()
    late = next(r for r in rows if r[0] == demo_data.demo_email("t_d12"))
    client = ai({"items": [item()]})
    form_watch.watch(repo, M, [r for r in rows if r is not late], client)
    form_watch.watch(repo, M, rows, client)
    assert [c["op"] for c in only_open(repo)["changes"]] == ["remove_availability", "replace_plan"]


def test_corrected_answer_drops_the_old_reading(repo):
    form_watch.watch(repo, M, sheet(), ai({"items": [item()]}))
    form_watch.watch(repo, M, sheet(""), ai({"items": []}))
    opens = proposal.list_proposals(repo, M, proposal.OPEN)
    assert all(c["op"] == "replace_plan" for p in opens for c in p["changes"])


def test_confirmed_month_gets_a_small_change(repo):
    form_watch.watch(repo, M, sheet(""))
    proposal.approve(repo, only_open(repo)["proposal_id"], confirm_findings=True)
    repo.set_status(M, "confirmed")
    out = form_watch.watch(repo, M, sheet(), ai({"items": [item()]}))
    assert out["proposal"] is None and len(out["changes"]) == 1
    p = only_open(repo)
    assert p["kind"] == "change" and p["changes"][0]["op"] == "remove_availability"


@pytest.mark.parametrize("client, word", [
    (ai("JSON ではない返事"), "AI が読めなかった"),
    (ai({"items": [], "other": "502教室を使いたい"}), "502教室を使いたい"),
    (ai({"items": [item("2027-01-20", ["pm"], "available")]}), "開催日にありません"),
    (ai({"items": [item("2027-01-17", ["pm"]), item("2027-01-17", ["pm"], "available")]}), "はっきりしません"),
    (ai({"items": [item("2027-13-40")]}), "読めません"),
    (ai({"items": ["x", {"type": "delete_all"}]}), "正しくありません"),
    (None, "午前だけ"),
])
def test_what_ai_cannot_settle_is_shown_to_people(repo, client, word):
    out = form_watch.watch(repo, M, sheet(), client)
    (r,) = repo.read("agent_item", "status = ?", ["needs_review"])
    assert word in r["summary"] and out["needs_review"] == 1
    assert [c["op"] for c in only_open(repo)["changes"]] == ["replace_plan"]


def test_greetings_are_not_shown(repo):
    form_watch.watch(repo, M, sheet("よろしくお願いします"), ai({"items": [], "other": "", "unclear": ""}))
    assert not repo.read("agent_item", "status = ?", ["needs_review"])


def test_ai_cannot_touch_other_teachers(repo):
    ctx = repo.load(M).ctx
    changes, _ = free_text.check({"items": [{**item(kind="available"), "teacher_id": "t_d12"}]}, ctx, M, T)
    assert {c["teacher_id"] for c in changes} == {T}
