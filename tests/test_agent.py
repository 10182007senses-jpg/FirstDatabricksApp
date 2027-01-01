"""エージェント(フォームの見張り)のテスト。回答シートは偽物。"""
import csv
import json
from datetime import date

import pytest

from agent import form_watch, run
from scheduler import demo_data, proposal, sheet_import
from scheduler.data_access import Repo, SqliteBackend

M = demo_data.MONTH


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    return r


def opens(r):
    return proposal.list_proposals(r, M, proposal.OPEN)


def test_new_answers_make_one_proposal(repo):
    out = form_watch.watch(repo, M, demo_data.form_rows())
    assert out["rows"] == 10 and out["proposal"]
    assert not out["notes"], out["notes"]  # 相談の列を日付の列と取り違えない
    assert len(opens(repo)) == 1
    p = opens(repo)[0]
    assert p["kind"] == "new_plan" and p["attachments"]["messages"]
    # 臨時の相談に答えた2人は要確認
    assert out["needs_review"] == 2
    assert len(repo.read("agent_item", "status = ?", ["needs_review"])) == 2


def test_consult_answer_goes_into_availability_when_the_day_is_open(repo):
    """1/20 の午後を開催日に足すと、臨時の相談の答えも対応可能日に入る。1/13 は開催日にないので要確認のまま。"""
    b = repo.load(M)
    slots = [{"slot_id": s.slot_id, "day": s.day, "period": s.period} for s in b.ctx.slots.values()]
    day = date(2027, 1, 20)
    repo.save_slots(M, [(s["day"], s["period"]) for s in slots] + [(day, "PM")])
    out = form_watch.watch(repo, M, demo_data.form_rows())
    avail = repo.load(M).ctx.availability
    assert ("t_d09", "2027-01-20-PM") in avail and ("t_d03", "2027-01-20-PM") not in avail
    assert not out["notes"]
    text = {r["from_addr"]: r["summary"] for r in repo.read("agent_item", "status = ?", ["needs_review"])}
    assert len(text) == 2
    both = next(t for t in text.values() if "1/20" in t)
    assert "1/20 午後を対応可能日に入れました" in both and "1/13 午後は開催日にない" in both


def test_consult_all_open_needs_no_review(repo):
    b = repo.load(M)
    now = [(s.day, s.period) for s in b.ctx.slots.values()]
    repo.save_slots(M, now + [(date(2027, 1, 13), "PM"), (date(2027, 1, 20), "PM")])
    out = form_watch.watch(repo, M, demo_data.form_rows())
    assert out["needs_review"] == 0
    avail = repo.load(M).ctx.availability
    assert {("t_d03", "2027-01-13-PM"), ("t_d09", "2027-01-13-PM"), ("t_d09", "2027-01-20-PM")} <= set(avail)


@pytest.mark.parametrize("header, answer, want", [
    ("【ご相談】9日(水)、14日(月)の 14:10~15:40", "12/9, 12/14", [(date(2026, 12, 9), "PM"), (date(2026, 12, 14), "PM")]),
    ("【ご相談】10:20~11:50", "12/9", [(date(2026, 12, 9), "AM")]),
    ("【ご相談】時間は未定", "12/9", []),
    ("【ご相談】14:10~15:40", "対応可能な日がない", []),
    ("【ご相談】14:10~15:40", "12/32", []),
])
def test_parse_consult(header, answer, want):
    assert sheet_import.parse_consult(header, answer, "2026-12") == want


def test_same_sheet_again_adds_nothing(repo):
    form_watch.watch(repo, M, demo_data.form_rows())
    n_items = len(repo.read("agent_item"))
    out = form_watch.watch(repo, M, demo_data.form_rows())
    assert out["rows"] == 0 and out["proposal"] is None
    assert len(repo.read("agent_item")) == n_items and len(opens(repo)) == 1


def test_edited_answer_reimports_only_that_teacher(repo):
    rows = demo_data.form_rows()
    form_watch.watch(repo, M, rows)
    before = repo.load(M).ctx.availability
    edited = [list(r) for r in rows]
    who = edited[1]
    tid = form_watch.find_teacher(repo.load(M).ctx, who[0], who[1])
    for i in range(2, 2 + len(demo_data.event_days())):
        who[i] = "対応不可"
    out = form_watch.watch(repo, M, edited)
    after = repo.load(M).ctx.availability
    assert out["rows"] == 1
    assert {p for p in before if p[0] != tid} == {p for p in after if p[0] != tid}
    assert not {p for p in after if p[0] == tid}
    # 新しい案が前の案に置き換わる(未処理は1件のまま)
    assert out["proposal"] and len(opens(repo)) == 1


def test_no_proposal_for_confirmed_month(repo):
    repo.set_status(M, "confirmed")
    out = form_watch.watch(repo, M, demo_data.form_rows())
    assert out["rows"] == 10 and out["proposal"] is None and not opens(repo)


def test_unknown_teacher_needs_review(repo):
    rows = demo_data.form_rows()
    rows.append(["nobody@example.com", "架空 太郎"] + ["午前午後 対応可"] * len(demo_data.event_days()) + [""])
    form_watch.watch(repo, M, rows)
    assert any("架空 太郎" in i["summary"] for i in repo.read("agent_item", "status = ?", ["needs_review"]))


def test_run_once_records_run(repo, tmp_path):
    rec = run.run_once(repo, lambda sid: demo_data.form_rows())
    assert rec["error"] is None and rec["form_rows"] == 10 and rec["proposals"] == 1
    bad = run.run_once(repo, lambda sid: (_ for _ in ()).throw(RuntimeError("鍵が切れた")))
    assert "鍵が切れた" in bad["error"]
    assert len(repo.read("agent_run")) == 2


def test_cli_with_fake_sheet(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_DB_PATH", "unused")  # main() が書き換える環境変数を、テストのあとで元に戻す
    db = tmp_path / "demo.db"
    r = Repo(SqliteBackend(str(db)))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    sheet = tmp_path / "form.csv"
    sheet.write_text(demo_data.form_csv(), encoding="utf-8")
    assert run.main(["--sqlite", str(db), "--fake-sheet", str(sheet), "--no-mail"]) == 0
    assert len(proposal.list_proposals(Repo(SqliteBackend(str(db))), M, proposal.OPEN)) == 1


def test_cli_refuses_production_schema():
    with pytest.raises(SystemExit):
        run.main(["--warehouse", "x", "--schema", "trial_class_scheduler"])


def test_reads_english_sheet_with_timestamp(repo):
    """フォームの表示が英語だと、見出しが「Timestamp」「Email Address」になる。それでも読める。"""
    rows = demo_data.form_rows()
    rows = [["Timestamp", "Email Address"] + rows[0][1:]] + [["2026/12/17 10:00:00"] + r for r in rows[1:]]
    out = form_watch.watch(repo, M, rows)
    assert out["rows"] == 10 and out["proposal"] and not out["notes"], out["notes"]
    assert out["needs_review"] == 2
    items = repo.read("agent_item", "status != ?", ["needs_review"])
    assert all("@example.com#" in i["item_key"] for i in items)


# ---------------------------------------------------------------- メール(T7)

from agent import google_api, mail_watch  # noqa: E402
from scheduler.llm import LLMClient  # noqa: E402

OFFICE = "office@example.com"


def office_repo(repo):
    """事務のアドレスを登録し、フォームの案を承認して割り当てがある状態にする。"""
    repo.save_agent_settings({"agent_mail_senders": OFFICE})
    form_watch.watch(repo, M, demo_data.form_rows())
    proposal.approve(repo, opens(repo)[0]["proposal_id"], confirm_findings=True)
    return repo


def busy_slot(repo):
    """割り当てがある枠と、その教室(移し先を探す場面を作る)。"""
    a = repo.load(M).assignments[0]
    return a.slot_id, a.room_id, a.assignment_id


def counts(out):
    """watch の戻り値のうち、数だけ(errors は別に確かめる)。"""
    assert out.pop("errors", []) == []
    return out


def ai_says(data, seen=None):
    def transport(system, user):
        if seen is not None:
            seen.append((system, user))
        return data if isinstance(data, str) else "```json\n" + json.dumps(data, ensure_ascii=False) + "\n```"
    return LLMClient(transport=transport)


def mail(mid, sender, body, subject="教室の使用について"):
    return {"id": mid, "from": sender, "subject": subject, "body": body}


@pytest.mark.parametrize("sender", ["office", "teacher"])
@pytest.mark.parametrize("item", [{"type": "room"}, {"type": "room_block", "day": "2027-01-10", "periods": ["am"],
                                                     "room": "501", "reason": "点検"}])
def test_room_mail_is_skipped_quietly(repo, sender, item):
    """教室の連絡は Teams で届くので、メールでは提案にも要確認にもしない。"""
    office_repo(repo)
    addr = OFFICE if sender == "office" else next(t.email for t in repo.load(M).ctx.teachers.values() if t.email)
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("m1", addr, "501 が使えません")]),
                           ai_says({"items": [item], "unclear": ""}))
    assert counts(out) == {"mails": 1, "proposals": 0, "needs_review": 0}
    assert not [p for p in opens(repo) if p["source"] == "mail"] and not repo.load(M).ctx.room_blocks
    assert repo.read("agent_item", "item_key = ?", ["m1"])[0]["status"] == "ignored"


def test_same_mail_is_read_once(repo):
    office_repo(repo)
    slot, room, _ = busy_slot(repo)
    data = {"kind": "room_block", "items": [{"day": slot[:10], "periods": ["am", "pm"],
                                             "room": repo.load(M).ctx.room_name(room), "reason": "工事"}]}
    box = run.FakeMailbox([mail("m1", OFFICE, "終日使えません")])
    mail_watch.watch(repo, M, box, ai_says(data))
    assert counts(mail_watch.watch(repo, M, box, ai_says(data))) == {"mails": 0, "proposals": 0, "needs_review": 0}


def test_unknown_sender_is_not_read(repo):
    office_repo(repo)
    seen = []
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("x", "stranger@example.com", "501 使えません")]),
                           ai_says({"kind": "other", "items": []}, seen))
    assert counts(out) == {"mails": 1, "proposals": 0, "needs_review": 0}
    assert not seen  # AI にも渡さない
    assert repo.read("agent_item", "item_key = ?", ["x"])[0]["status"] == "ignored"


@pytest.mark.parametrize("answer", [
    "すみません、読めませんでした",  # JSON でない
    '{"kind": "room_block", "items": [', # 壊れた JSON
    {"kind": "absence", "items": [{"day": "2027-01-10", "periods": ["am"], "teacher": "いない人", "reason": ""}]},
    {"kind": "absence", "items": [{"day": "2027-03-07", "periods": ["am"], "teacher": "差出人", "reason": ""}]},
    {"kind": "room_block", "items": [], "unclear": "日付が書かれていない"},
    {"kind": "other", "items": []},
])
def test_unreadable_mail_needs_review(repo, answer):
    office_repo(repo)
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("m1", OFFICE, "教室の件")]), ai_says(answer))
    assert counts(out) == {"mails": 1, "proposals": 0, "needs_review": 1}
    assert not [p for p in opens(repo) if p["source"] == "mail"]


def absence(slot, reason="体調不良"):
    return {"kind": "absence", "unclear": "",
            "items": [{"day": slot[:10], "periods": [slot[11:].lower()], "reason": reason}]}


def with_substitute(repo):
    """代わりの先生がいる割り当て(同じ授業を持てて、その枠が空いている先生がいる)。"""
    b = repo.load(M)
    busy = {(a.teacher_id, a.slot_id) for a in b.assignments}
    for a in b.assignments:
        if any(t != a.teacher_id and (t, a.slot_id) not in busy and a.course_id in b.ctx.teacher_courses.get(t, set())
               for t, s in b.ctx.availability if s == a.slot_id):
            return a
    raise AssertionError("代わりがいる割り当てがデモのデータにない")


def test_teacher_absence_makes_substitute_proposal(repo):
    office_repo(repo)
    a = with_substitute(repo)
    t = repo.load(M).ctx.teachers[a.teacher_id]
    seen = []
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("t1", t.email, f"{t.name}です。行けなくなりました")]),
                           ai_says(absence(a.slot_id), seen))
    assert counts(out) == {"mails": 1, "proposals": 1, "needs_review": 0}
    assert t.name not in seen[0][1]  # 先生の名前は AI に渡さない
    p = [p for p in opens(repo) if p["source"] == "mail"][0]
    assert {"op": "remove_availability", "teacher_id": a.teacher_id, "slot_id": a.slot_id} in p["changes"]
    sub = [c for c in p["changes"] if c["op"] == "set_assignment"][0]
    assert sub["assignment_id"] == a.assignment_id and sub.get("teacher_id") not in (None, a.teacher_id)
    proposal.approve(repo, p["proposal_id"], confirm_findings=True)
    after = repo.load(M)
    assert (a.teacher_id, a.slot_id) not in after.ctx.availability
    assert all(x.teacher_id != a.teacher_id for x in after.assignments if x.slot_id == a.slot_id)


def test_teacher_absence_without_substitute_removes_class(repo):
    office_repo(repo)
    a = repo.load(M).assignments[0]
    # その枠には、ほかに空いている先生がいないことにする
    keep = [r for r in repo.read("availability") if r["slot_id"] != a.slot_id or r["teacher_id"] in
            {x.teacher_id for x in repo.load(M).assignments if x.slot_id == a.slot_id}]
    repo.replace("availability", keep)
    t = repo.load(M).ctx.teachers[a.teacher_id]
    mail_watch.watch(repo, M, run.FakeMailbox([mail("t1", t.email, "行けません")]), ai_says(absence(a.slot_id)))
    p = [p for p in opens(repo) if p["source"] == "mail"][0]
    assert {"op": "set_assignment", "assignment_id": a.assignment_id, "remove": True} in p["changes"]


def test_teacher_mail_that_is_not_absence_needs_review(repo):
    office_repo(repo)
    t = next(t for t in repo.load(M).ctx.teachers.values() if t.email)
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("t1", t.email, "持ち物を教えてください")]),
                           ai_says({"kind": "other", "items": []}))
    assert counts(out) == {"mails": 1, "proposals": 0, "needs_review": 1}


def test_absence_on_day_not_available_makes_no_proposal(repo):
    office_repo(repo)
    b = repo.load(M)
    tid, slot = next((t, s) for t in b.ctx.teachers for s in b.ctx.slots if (t, s) not in b.ctx.availability
                     and b.ctx.teachers[t].email)
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("t1", b.ctx.teachers[tid].email, "行けません")]),
                           ai_says(absence(slot)))
    assert counts(out) == {"mails": 1, "proposals": 0, "needs_review": 0}
    assert repo.read("agent_item", "item_key = ?", ["t1"])[0]["status"] == "done"


def test_strip_quotes():
    text = "1/24 の午後は使えません。\n\n2027年1月10日(日) 12:00 事務 <a@b.jp>:\n> 前の話\n"
    assert mail_watch.strip_quotes(text) == "1/24 の午後は使えません。"
    assert mail_watch.strip_quotes("本文\nOn Sun, Jan 10, 2027 at 9:00 AM X <a@b> wrote:\n> q") == "本文"
    assert mail_watch.strip_quotes("本文\n> 引用\n続き") == "本文\n続き"


def test_parse_gmail_message():
    import base64
    enc = lambda s: base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")  # noqa: E731
    raw = {"id": "abc", "payload": {
        "headers": [{"name": "From", "value": "事務 <Office@Example.com>"}, {"name": "Subject", "value": "件名"},
                    {"name": "Date", "value": "Sun, 10 Jan 2027 09:00:00 +0900"}],
        "mimeType": "multipart/alternative",
        "parts": [{"mimeType": "text/plain", "body": {"data": enc("本文です\r\n2行目")}},
                  {"mimeType": "text/html", "body": {"data": enc("<p>本文です</p>")}}]}}
    m = google_api.parse_message(raw)
    assert m == {"id": "abc", "from": "office@example.com", "subject": "件名",
                 "date": "Sun, 10 Jan 2027 09:00:00 +0900", "body": "本文です\n2行目"}


def test_run_once_counts_mail_and_keeps_going(repo):
    office_repo(repo)

    class Broken:
        def list_messages(self, *a):
            raise RuntimeError("Gmail に届かない")

    rec = run.run_once(repo, lambda _id: demo_data.form_rows(), Broken(), ai_says("{}"))
    assert "メール" in rec["error"]
    assert rec["form_rows"] == 0  # フォームは動いた(新しい行がないだけ)


@pytest.mark.parametrize("written, expect", [
    ("江口 大翼", "t_d04"),   # 1字違い
    ("江口大翔先生", "t_d04"),  # 空白なし・「先生」付き(もとから読める)
    ("えぐち ひろと", None),  # ひらがなは似ていないので当てない
    ("山田 太郎", None),     # 知らない名前
])
def test_misspelled_name_is_matched_to_similar_teacher(repo, written, expect):
    rows = demo_data.form_rows()
    head, row = rows[0], list(rows[2])  # 江口 大翔(t_d04)の行。臨時の相談には答えていない
    row[0] = "unknown@example.com"  # メールアドレスでは見つからないようにする
    row[1] = written
    out = form_watch.watch(repo, M, [head, row])
    item = repo.read("agent_item", "source = ?", ["form"])[0]
    detail = json.loads(item["detail_json"])
    if expect:
        assert item["status"] == "imported" and detail["teacher_id"] == expect, item["summary"]
        assert detail["after"]
    else:
        assert item["status"] == "needs_review" and out["needs_review"] == 1


def test_guess_teacher_refuses_when_two_are_close():
    from scheduler.models import Context, Teacher
    ctx = Context(target_month=M)
    ctx.teachers = {"a": Teacher("a", "田中 一郎"), "b": Teacher("b", "田中 二郎")}
    assert form_watch.guess_teacher(ctx, "田中 三郎") is None
    assert form_watch.guess_teacher(ctx, "田中 一朗") == "a"


# ---------------------------------------------------------------- 何の連絡かを AI が決める

def alias_of(repo, name):
    """AI から見た先生の記号(送る前に名前が置き換わる)。"""
    from scheduler.llm import NameMasker
    return NameMasker([t.name for t in repo.load(M).ctx.teachers.values()]).mask(name)


def test_office_can_report_teacher_absence(repo):
    office_repo(repo)
    a = with_substitute(repo)
    name = repo.load(M).ctx.teacher_name(a.teacher_id)
    seen = []
    data = {"items": [{"type": "absence", "day": a.slot_id[:10], "periods": [a.slot_id[11:].lower()],
                       "teacher": alias_of(repo, name), "reason": "体調不良"}]}
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("o1", OFFICE, f"{name}先生がお休みです")]),
                           ai_says(data, seen))
    assert out["proposals"] == 1
    assert name not in seen[0][0] and name not in seen[0][1]  # 一覧にも本文にも名前を出さない
    p = [p for p in opens(repo) if p["source"] == "mail"][0]
    assert {"op": "remove_availability", "teacher_id": a.teacher_id, "slot_id": a.slot_id} in p["changes"]
    assert p["title"].startswith(name)


def test_office_absence_without_teacher_needs_review(repo):
    office_repo(repo)
    slot = busy_slot(repo)[0]
    data = {"items": [{"type": "absence", "day": slot[:10], "periods": ["am"], "teacher": "差出人"}]}
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("o1", OFFICE, "お休みの連絡です")]), ai_says(data))
    assert counts(out) == {"mails": 1, "proposals": 0, "needs_review": 1}


def test_one_mail_with_room_and_absence_proposes_only_absence(repo):
    office_repo(repo)
    a = with_substitute(repo)
    b = repo.load(M)
    other = next(s for s in b.ctx.slots if s != a.slot_id)
    data = {"items": [
        {"type": "absence", "day": a.slot_id[:10], "periods": [a.slot_id[11:].lower()], "teacher": "差出人"},
        {"type": "room_block", "day": other[:10], "periods": [other[11:].lower()], "room": "506", "reason": "点検"}]}
    t = b.ctx.teachers[a.teacher_id]
    out = mail_watch.watch(repo, M, run.FakeMailbox([mail("t1", t.email, "休みます。あと506は点検です")]),
                           ai_says(data))
    assert counts(out) == {"mails": 1, "proposals": 1, "needs_review": 0}
    p = [p for p in opens(repo) if p["source"] == "mail"][0]
    assert not any(c["op"] == "add_room_block" for c in p["changes"])
