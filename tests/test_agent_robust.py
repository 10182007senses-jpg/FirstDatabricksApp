"""エージェントが、壊れた入力で例外を出さないことを確かめる(AI の答え・メール・フォームの行)。

どんな入力でも、1通・1行ごとに記録が残り、ほかのメールや行の処理は止まらないこと。
作られた提案は、承認・取り消しまで例外なく通ること。画面(チャット欄)も描けること。
乱数は種を固定しているので、失敗したら同じ入力で再現できる。
"""
import json
import random

import pytest

import ui_chat
from agent import form_watch, mail_watch, run
from scheduler import demo_data, proposal
from scheduler.data_access import Repo, SqliteBackend
from scheduler.llm import LLMClient

M = demo_data.MONTH
OFFICE = "office@example.com"
STATUSES = {"proposed", "needs_review", "done", "ignored"}


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    r.save_agent_settings({"agent_mail_senders": OFFICE})
    form_watch.watch(r, M, demo_data.form_rows())
    proposal.approve(r, proposal.list_proposals(r, M, proposal.OPEN)[0]["proposal_id"], confirm_findings=True)
    return r


# ---------------------------------------------------------------- 壊れた AI の答えを作る

def junk(rnd, depth=0):
    """どんな型でも返す値。"""
    pool = [None, "", " ", "x", "午前", "am", "pm", "AM", "2027-01-10", "2027-13-40", "1/10", 0, -1, 3.5, True,
            "差出人", "講師A", "講師 B", "講師ZZ", "501", "５０１", "501教室", "図書室", "\x00", "{", "}", "a" * 500]
    if depth < 2 and rnd.random() < 0.3:
        return [junk(rnd, depth + 1) for _ in range(rnd.randint(0, 3))]
    if depth < 2 and rnd.random() < 0.15:
        return {str(junk(rnd, 2)): junk(rnd, depth + 1)}
    return rnd.choice(pool)


def ai_item(rnd, ctx):
    """それらしい item を作り、ところどころ壊す。"""
    days = sorted({s.day.isoformat() for s in ctx.slots.values()})
    names = [t.name for t in ctx.teachers.values()]
    it = {"type": rnd.choice(["room_block", "absence", "other", None, "ROOM_BLOCK"]),
          "day": rnd.choice(days + ["2027-02-07", "2026-01-10", "", "あした"]),
          "periods": rnd.choice([["am"], ["pm"], ["am", "pm"], "am", [], ["夜"], None]),
          "room": rnd.choice(list(ctx.rooms.values()) + ["図書室", "", None]),
          "teacher": rnd.choice(names + ["差出人", "", None, "山田 太郎", "講師A"]),
          "reason": rnd.choice(["点検", "", None, "x" * 300])}
    for key in list(it):
        r = rnd.random()
        if r < 0.1:
            del it[key]
        elif r < 0.2:
            it[key] = junk(rnd)
    return it


def ai_answer(rnd, ctx):
    r = rnd.random()
    if r < 0.1:
        return rnd.choice([None, "", "読めません", "{", "[]", "null", "```json\n{}\n```", "{}{}", '{"items": 1}'])
    if r < 0.2:
        return json.dumps(junk(rnd), ensure_ascii=False)
    data = {"items": [ai_item(rnd, ctx) for _ in range(rnd.randint(0, 4))],
            "unclear": rnd.choice(["", "日付が不明", None, ["x"]])}
    if rnd.random() < 0.2:
        data["kind"] = rnd.choice(["room_block", "absence", "other", 5])
    if rnd.random() < 0.1:
        data["items"] = junk(rnd)
    text = json.dumps(data, ensure_ascii=False)
    return rnd.choice([text, f"考えました。\n```json\n{text}\n```\n以上です。", text + " {おまけ}"])


def fake_ai(rnd, repo):
    ctx = repo.load(M).ctx

    def transport(system, user):
        if rnd.random() < 0.05:
            raise RuntimeError("AI が落ちている")
        return ai_answer(rnd, ctx)
    return LLMClient(transport=transport)


def fake_mail(rnd, i, repo):
    teachers = [t.email for t in repo.load(M).ctx.teachers.values() if t.email]
    m = {"id": f"m{i}", "from": rnd.choice([OFFICE, OFFICE.upper(), "stranger@example.com", ""] + teachers),
         "subject": rnd.choice(["教室", "", None, "x" * 300]),
         "body": rnd.choice(["1/24 の午後 501 は使えません", "", None, "> 引用だけ", "相沢です。1/17 休みます\n-- \n署名",
                             "宇野先生がお休み", "a" * 5000]),
         "date": rnd.choice(["Sun, 10 Jan 2027 09:00:00 +0900", "", None])}
    for key in list(m):
        if key != "id" and rnd.random() < 0.05:
            del m[key]
    return m


# ---------------------------------------------------------------- メール

@pytest.mark.parametrize("seed", range(40))
def test_mail_watch_never_crashes(repo, seed):
    rnd = random.Random(seed)
    mails = [fake_mail(rnd, i, repo) for i in range(rnd.randint(1, 6))]
    out = mail_watch.watch(repo, M, run.FakeMailbox(mails), fake_ai(rnd, repo))
    items = repo.read("agent_item", "source = ?", ["mail"])
    assert out["mails"] == len(mails) == len(items)  # 1通ごとに必ず記録が残る
    assert {i["status"] for i in items} <= STATUSES
    for i in items:
        json.loads(i["detail_json"])
    # 2回目は何も読まない
    assert mail_watch.watch(repo, M, run.FakeMailbox(mails), fake_ai(rnd, repo))["mails"] == 0
    # できた提案は、承認・取り消し・却下まで通る。画面も描ける
    for p in proposal.list_proposals(repo, M, proposal.OPEN):
        if rnd.random() < 0.5:
            r = proposal.approve(repo, p["proposal_id"], confirm_findings=True)
            if r.get("result") == "applied":
                proposal.undo(repo, M)
        else:
            proposal.reject(repo, p["proposal_id"])
    ui_chat.panel(repo, M, None, [])


def test_one_broken_message_does_not_stop_the_others(repo):
    """1通の取得に失敗しても、ほかのメールは読む。失敗した1通は記録せず、次の回に読み直す。"""
    class Flaky(run.FakeMailbox):
        def get_message(self, message_id):
            if message_id == "bad":
                raise RuntimeError("Gmail が一時的に応答しない")
            return super().get_message(message_id)

    box = Flaky([{"id": "bad", "from": OFFICE, "subject": "", "body": ""},
                 {"id": "ok", "from": "stranger@example.com", "subject": "", "body": ""}])
    out = mail_watch.watch(repo, M, box, None)
    assert out["mails"] == 1 and out["errors"]
    assert [i["item_key"] for i in repo.read("agent_item", "source = ?", ["mail"])] == ["ok"]


def test_unexpected_error_while_reading_is_recorded_once(repo, monkeypatch):
    """読み取りの途中で想定外の例外が出たメールは、要確認として記録する(毎回同じ所で止まらないように)。"""
    def boom(*a, **k):
        raise KeyError("想定外")
    monkeypatch.setattr(mail_watch, "check_items", boom)
    client = LLMClient(transport=lambda s, u: '{"items": []}')
    box = run.FakeMailbox([{"id": "m1", "from": OFFICE, "subject": "件名", "body": "本文"}])
    out = mail_watch.watch(repo, M, box, client)
    item = repo.read("agent_item", "item_key = ?", ["m1"])[0]
    assert item["status"] == "needs_review" and "エラー" in item["summary"]
    assert out["needs_review"] == 1


def test_same_id_twice_in_one_listing_is_read_once(repo):
    class Twice(run.FakeMailbox):
        def list_messages(self, query="", max_results=20):
            return ["m1", "m1"]
    box = Twice([{"id": "m1", "from": "stranger@example.com", "subject": "", "body": ""}])
    assert mail_watch.watch(repo, M, box, None)["mails"] == 1


def test_mail_before_any_plan_or_slots():
    """開催枠も割り当てもない月でも止まらない。"""
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, month="2027-03")
    r.save_agent_settings({"agent_mail_senders": OFFICE})
    client = LLMClient(transport=lambda s, u: json.dumps(
        {"items": [{"type": "room_block", "day": "2027-03-07", "periods": ["am"], "room": "501"}]}))
    box = run.FakeMailbox([{"id": "m1", "from": OFFICE, "subject": "", "body": "3/7 501 不可"}])
    out = mail_watch.watch(r, "2027-03", box, client)
    assert out["mails"] == 1


# ---------------------------------------------------------------- フォーム

def fake_row(rnd, head, ctx):
    names = [t.name for t in ctx.teachers.values()]
    answers = ["午前午後 対応可", "午前のみ 対応可", "午後のみ 対応可", "対応不可", "", None, "午前", "?", "a" * 300]
    row = [rnd.choice(["2026/12/17 10:00:00", "", None]),
           rnd.choice([t.email for t in ctx.teachers.values() if t.email] + ["", None, "x@y", "ＡＢＣ@example.com"]),
           rnd.choice(names + ["", None, "山田 太郎", "えぐち", names[0].replace(" ", "")])]
    row += [rnd.choice(answers) for _ in head[3:-1]]
    row.append(rnd.choice(["対応可能な日がない", "1/13", "1/13, 1/20", "", None]))
    cut = rnd.random()
    if cut < 0.15:
        row = row[:rnd.randint(0, len(row))]  # 後ろの空欄は Sheets が返さない
    elif cut < 0.2:
        row += ["余り"]
    return row


@pytest.mark.parametrize("seed", range(30))
def test_form_watch_never_crashes(repo, seed):
    rnd = random.Random(seed)
    rows = demo_data.form_rows()
    head = ["タイムスタンプ"] + rows[0]
    ctx = repo.load(M).ctx
    sheet = [head] + [fake_row(rnd, head, ctx) for _ in range(rnd.randint(0, 8))]
    out = form_watch.watch(repo, M, sheet)
    assert out["rows"] <= len(sheet) - 1
    form_watch.watch(repo, M, sheet)  # もう一度読んでも止まらない
    for p in proposal.list_proposals(repo, M, proposal.OPEN):
        proposal.approve(repo, p["proposal_id"], confirm_findings=True)
    ui_chat.panel(repo, M, None, [])


@pytest.mark.parametrize("sheet", [
    [],
    [[]],
    [["メールアドレス", "講師名"]],  # 日付の列がない
    [["何か", "別の列"], ["a", "b"]],  # 講師名の列がない
])
def test_form_with_wrong_shape_is_reported_by_run_once(repo, sheet):
    """シートの形が違うときは、例外で止まらず agent_run に失敗として残る(Job の画面で分かる)。"""
    rec = run.run_once(repo, lambda _id: sheet)
    assert rec["finished_at"]
    assert repo.read("agent_run")[-1]["run_id"] == rec["run_id"]


@pytest.mark.parametrize("text, ok", [
    ('{"items": []}', True),
    ('考えました。\n```json\n{"items": []}\n```\n以上です。', True),
    ('{"items": []} {おまけ}', True),  # 後ろに { があっても読む
    ('説明 {壊れ} のあと {"items": []}', True),  # 前に壊れた { があっても、読める方を使う
    ('[1, 2]', False), ("", False), (None, False), ("{", False), (5, False),
])
def test_parse_json(text, ok):
    assert (mail_watch.parse_json(text) is not None) is ok


def valid_answer(rnd, ctx, sender_tid):
    """正しい形の答え(日・教室・先生はばらばら)。提案を作る道を通すため。"""
    slots = sorted(ctx.slots)
    items = []
    for _ in range(rnd.randint(1, 3)):
        slot = rnd.choice(slots)
        day, period = slot[:10], slot[11:].lower()
        periods = rnd.choice([[period], ["am", "pm"]])
        if rnd.random() < 0.5:
            items.append({"type": "room_block", "day": day, "periods": periods,
                          "room": rnd.choice(list(ctx.rooms.values())), "reason": "点検"})
        else:
            who = rnd.choice(["差出人"] + [t.name for t in ctx.teachers.values()])
            items.append({"type": "absence", "day": day, "periods": periods, "teacher": who, "reason": ""})
    return json.dumps({"items": items, "unclear": ""}, ensure_ascii=False)


@pytest.mark.parametrize("seed", range(40))
def test_valid_mails_make_proposals_that_apply_cleanly(repo, seed):
    """正しい形の答えなら提案ができ、承認しても割り当ての中身が壊れない(先生の重なり・使えない教室)。"""
    rnd = random.Random(1000 + seed)
    ctx = repo.load(M).ctx
    teachers = [t.email for t in ctx.teachers.values() if t.email]
    mails = [{"id": f"v{i}", "from": rnd.choice([OFFICE] + teachers), "subject": "連絡", "body": "本文"}
             for i in range(rnd.randint(1, 4))]
    client = LLMClient(transport=lambda s, u: valid_answer(rnd, ctx, None))
    mail_watch.watch(repo, M, run.FakeMailbox(mails), client)
    for p in proposal.list_proposals(repo, M, proposal.OPEN):
        before = repo.load(M)
        before_state = (proposal.plan_hash(before.assignments), sorted(before.ctx.room_blocks),
                        sorted(before.ctx.availability))
        res = proposal.approve(repo, p["proposal_id"], confirm_findings=True)
        b = repo.load(M)
        seen = set()
        for a in b.assignments:
            assert (a.teacher_id, a.slot_id) not in seen  # 同じ先生が同じ枠に2つ入らない
            seen.add((a.teacher_id, a.slot_id))
        if res.get("result") == "applied":
            for c in p["changes"]:
                if c["op"] == "add_room_block":  # 使えなくした教室・枠には、もう割り当てがない
                    assert not [a for a in b.assignments if (a.room_id, a.slot_id) == (c["room_id"], c["slot_id"])]
                if c["op"] == "remove_availability":  # 休む先生は、その枠に入っていない
                    assert not [a for a in b.assignments if (a.teacher_id, a.slot_id) == (c["teacher_id"], c["slot_id"])]
        if res.get("result") == "applied" and rnd.random() < 0.3:
            proposal.undo(repo, M)
            after = repo.load(M)  # 取り消すと、承認する前とまったく同じに戻る
            assert (proposal.plan_hash(after.assignments), sorted(after.ctx.room_blocks),
                    sorted(after.ctx.availability)) == before_state
    ui_chat.panel(repo, M, None, [])


# ---------------------------------------------------------------- Gmail のメールの形

def _b64(text):
    import base64
    return base64.urlsafe_b64encode(text.encode("utf-8") if isinstance(text, str) else text).decode().rstrip("=")


@pytest.mark.parametrize("raw, body", [
    ({}, ""),
    ({"id": "x"}, ""),
    ({"payload": {}}, ""),
    ({"payload": {"headers": None, "parts": None}}, ""),
    ({"payload": {"mimeType": "text/plain", "body": {}}}, ""),
    ({"payload": {"mimeType": "text/plain", "body": {"data": _b64("直接の本文")}}}, "直接の本文"),
    ({"payload": {"mimeType": "text/html", "body": {"data": _b64("<div>1行目<br>2行目</div>&amp;")}}}, "1行目\n2行目\n&"),
    ({"payload": {"mimeType": "text/plain", "body": {"data": _b64(b"\xff\xfe broken")}}}, "�� broken"),
    ({"payload": {"mimeType": "text/plain", "body": {"data": "@@not base64@@"}}}, ""),
    ({"payload": {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "multipart/alternative", "parts": [
            {"mimeType": "text/plain", "body": {"data": _b64("深い本文")}}]},
        {"mimeType": "application/pdf", "filename": "a.pdf", "body": {"attachmentId": "z"}}]}}, "深い本文"),
])
def test_parse_odd_gmail_messages(raw, body):
    from agent import google_api
    m = google_api.parse_message(raw)
    assert set(m) == {"id", "from", "subject", "date", "body"}
    assert m["body"].strip() == body


def test_parse_headers_odd_from():
    from agent import google_api
    for value, addr in [("", ""), ("壊れた差出人", ""), ("<A@B.JP>", "a@b.jp"), ('"山田, 事務" <x@y.jp>', "x@y.jp")]:
        raw = {"payload": {"headers": [{"name": "From", "value": value}, {"name": "x"}]}}
        assert google_api.parse_message(raw)["from"] == addr


def test_cli_with_fake_sheet_and_fake_mail(tmp_path, monkeypatch, capsys):
    """コマンドとして通しで動く。AI は使えない(エンドポイントなし)ので、メールは要確認になり、止まらない。"""
    monkeypatch.setenv("LOCAL_DB_PATH", "unused")
    db = tmp_path / "demo.db"
    r = Repo(SqliteBackend(str(db)))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    r.save_agent_settings({"agent_mail_senders": OFFICE})
    sheet = tmp_path / "form.csv"
    sheet.write_text(demo_data.form_csv(), encoding="utf-8")
    box = tmp_path / "mail.json"
    box.write_text(json.dumps([{"id": "m1", "from": OFFICE, "subject": "教室", "body": "1/24 501 不可"},
                               {"id": "m2", "from": "x@example.com", "subject": "", "body": ""}]), encoding="utf-8")
    assert run.main(["--sqlite", str(db), "--fake-sheet", str(sheet), "--fake-mail", str(box),
                     "--mail-endpoint", ""]) == 0
    assert "メール 2通" in capsys.readouterr().out
    items = {i["item_key"]: i["status"] for i in Repo(SqliteBackend(str(db))).read("agent_item", "source = ?", ["mail"])}
    assert items == {"m1": "needs_review", "m2": "ignored"}
