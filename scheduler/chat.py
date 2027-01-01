"""AI チャットのツール(spec/SPEC-ai-agent.md 4.6)。

AI に渡すツールは「読む」か「提案を作る」、デモではそれに「見張りを動かす」だけ。反映する手段は渡さない(反映はカードの承認ボタンで人が行う)。
AI が渡した先生名・授業名・教室名は、ここでマスターと照らし合わせて ID に直す。1つに決まらなければ、
候補を返して AI に聞き返させる。
"""
from __future__ import annotations

import logging
from datetime import date

from . import llm, proposal, repair, rules
from .data_access import Repo
from .manager import _norm_name, _parse_day
from .models import PERIOD_LABEL, WEEKDAYS, slot_id_of
from .solver import new_id

log = logging.getLogger(__name__)

SYSTEM = """あなたは体験授業の割り当てアプリ「KUMIT」のアシスタントです。対象月は {month} です。
- KUMIT のデータ(割り当て・対応可能日・教室・マスター・提案・エージェントの記録)について聞かれたら、必ずツールで実際のデータを見てから答える。推測で答えない。
- 割り当ての変更やマスターの追加を頼まれたら、propose_ で始まるツールで「提案」を作る。提案は、ユーザーがカードの「承認」を押すまで反映されない。だから「変更しました」とは言わず「提案を作りました。カードで承認してください」と言う。
- 「教室が使えない」は propose_room_block、「先生が来られない」は propose_absence を使う。移す先や代わりの先生はツールが自動で探すので、自分で探し回らない。
- まず list_proposals を見て、同じ内容の提案がすでにあれば、新しく作らずそのカードを案内する。
- 同じことを2回調べない。できないと分かったら、そこで調べるのをやめ、できない理由を1〜2文で答える。
- 対象が1つに決まらないとき(同じ時間帯に授業が複数あるなど)は、先に get_plan で調べ、それでも決まらなければユーザーに聞き返す。
- 講師名は「講師A」のような記号で渡されることがある。記号のまま使ってよい。何人も並べるときも「講師A、講師B」のように、毎回「講師」を付ける。
- KUMIT と関係ない質問にも、短く答えてよい。
- 日本語で、短く、やさしく答える。"""

HELP = {
    "全体": "上のタブを左から順に使います。①準備で開催枠・対応可能日・使えない教室を入れ、②割り当て案で案を作って確認・確定し、"
          "③連絡文で先生への依頼文を作ります。マスターでは講師・授業・教室などを直せます。右のチャット欄には AI エージェントの提案が届きます。",
    "準備": "開催する日の午前・午後にチェックを入れて保存します。フォームの回答の Excel を取り込むと対応可能日が入ります。",
    "割り当て案": "「案を作る」で自動で割り当てます。表で直してから「この内容で確定する」を押します。ルール違反はオレンジで出ます。",
    "連絡文": "確定すると、先生ごとの依頼メールの下書きが自動でできます。差出人の名前を変えたら「下書きを作り直す」を押します。送信はしません。コピーして使います。",
    "マスター": "講師・授業・教室・担当などの表です。直したら保存ボタンを押します。",
    "提案": "AI エージェントがフォームやメールを読んで作った提案や、チャットで頼んだ変更が、カードで届きます。"
          "「承認」を押すと反映され、「却下」で捨てます。承認したあとでも、最後に承認した1件はチャット欄の下の「取り消す」で"
          "承認の前の状態に戻せます。ルール違反がある提案は、承認を2回押すと反映されます。",
}

PERIODS = {"am": "AM", "pm": "PM", "午前": "AM", "午後": "PM", "AM": "AM", "PM": "PM"}


def _fn(name, description, props=None, required=()):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": props or {}, "required": list(required)}}}


S = {"type": "string"}
TOOLS = [
    _fn("get_plan", "割り当てを読む。日・時間帯・講師・授業で絞れる。講師ごとのコマ数も数えられる。",
        {"day": {**S, "description": "例 1/10 または 2027-01-10。省くと月全体"},
         "period": {"type": "string", "enum": ["am", "pm"]}, "teacher": S, "course": S}),
    _fn("get_availability", "講師の対応可能日と、割り当てに入っていない(空いている)講師を読む。",
        {"day": S, "teacher": S}),
    _fn("get_free_rooms", "その日・時間帯に空いている教室を読む。", {"day": S, "period": {"type": "string", "enum": ["am", "pm"]}},
        ["day", "period"]),
    _fn("get_masters", "マスターを読む。kind は teacher(講師と担当授業)・course(授業)・room(教室)。",
        {"kind": {"type": "string", "enum": ["teacher", "course", "room"]}}, ["kind"]),
    _fn("list_proposals", "まだ承認されていない提案の一覧を読む。"),
    _fn("get_agent_log", "AI エージェントが最近読んだフォームの回答・メールと、その結果を読む。"),
    _fn("explain_screen", "KUMIT の画面の使い方を読む。topic は 全体・準備・割り当て案・連絡文・マスター・提案。",
        {"topic": S}),
    _fn("propose_assignment_change",
        "割り当て1件を変える提案を作る(反映はしない)。対象は day・period と、target_course / target_room / target_teacher で1件に絞る。"
        "変える値は new_teacher / new_course / new_room。外すなら remove を true にする。",
        {"day": S, "period": {"type": "string", "enum": ["am", "pm"]}, "target_course": S, "target_room": S,
         "target_teacher": S, "new_teacher": S, "new_course": S, "new_room": S, "remove": {"type": "boolean"}},
        ["day", "period"]),
    _fn("propose_room_block",
        "教室が使えないとき(工事・説明会など)の提案を作る(反映はしない)。その教室にある授業は、空いている教室へ自動で移す。"
        "空きがなければ自動で外す。代わりの教室を自分で探さなくてよい。period を省くと午前・午後の両方。",
        {"day": S, "period": {"type": "string", "enum": ["am", "pm"]}, "room": S, "reason": S}, ["day", "room"]),
    _fn("propose_absence",
        "先生が来られないときの提案を作る(反映はしない)。その枠の授業は、代わりの先生を自動で探す(同じ授業→同じ系統→ほか)。"
        "いなければ自動で外す。代わりを自分で探さなくてよい。period を省くと午前・午後の両方。",
        {"teacher": S, "day": S, "period": {"type": "string", "enum": ["am", "pm"]}, "reason": S}, ["teacher", "day"]),
    _fn("propose_new_teacher", "講師マスターに先生を1人足す提案を作る(反映はしない)。",
        {"name": S, "courses": {"type": "array", "items": S, "description": "担当する授業名"}, "email": S},
        ["name", "courses"]),
    _fn("propose_new_room", "教室マスターに教室を1つ足す提案を作る(反映はしない)。", {"name": S}, ["name"]),
]

# 見張りの Job につながっているとき(デモ)だけ渡す
RUN_AGENT = _fn("run_agent", "見張りエージェントを今すぐ動かし、フォームの新しい回答と新しいメールを読みに行かせる。"
                             "終わるまで1〜2分かかり、結果はこのチャットに自動で届く。"
                             "ふだんは新しい回答だけを読む。前に読んだ回答も全部読み直して対応可能日を入れ直し、"
                             "早見表の案を作り直すときは reread を true にする。", {"reread": {"type": "boolean"}})
STARTED = "確認を始めました。終わったらお知らせします。"
REREADING = "フォームの回答を、はじめから読み直します。終わったらお知らせします。"
RUN_AGENT_RULE = """
- 「フォームの回答を確認して」「新しいメールを見て」「見張りを動かして」のように、新しく届いたものを読みに行くよう頼まれたら、ほかのツールで調べずに run_agent を1回使う。
- 「もう一度フォームを確認して」「読み直して」「対応可能日を入れ直して・埋め直して」「却下した早見表の案をもう一度出して」のように、読んだことのある回答をやり直すよう頼まれたら、run_agent を reread=true で1回使う。
- 前に読んだものについて聞かれただけなら、run_agent は使わず get_agent_log を見る。"""


class Tools:
    def __init__(self, repo: Repo, month: str, job=None):
        """job は agent_job.AgentJob(なければ見張りは動かせない)。"""
        self.repo, self.month, self.job = repo, month, job
        self.created: list[dict] = []
        self.run_id: int | None = None  # このやりとりで動かした見張り
        self.run_text = STARTED

    @property
    def bundle(self):
        return self.repo.load(self.month)

    # ------------------------------------------------------------ 照らし合わせ

    def _day(self, text) -> date | None:
        if not text:
            return None
        try:
            return date.fromisoformat(str(text)[:10])
        except ValueError:
            return _parse_day(str(text), self.month)

    def _match(self, text, items: dict[str, str], norm=_norm_name) -> list[str]:
        """名前 → ID の候補。同じ名前があればそれだけ、なければ部分一致。"""
        key = norm(text or "")
        if not key:
            return []
        exact = [i for i, n in items.items() if norm(n) == key]
        return exact or [i for i, n in items.items() if key in norm(n) or norm(n) in key]

    def _teachers(self, text):
        return self._match(text, {t: x.name for t, x in self.bundle.ctx.teachers.items()})

    def _courses(self, text):
        return self._match(text, {c: x.name for c, x in self.bundle.ctx.courses.items()},
                           norm=lambda s: "".join(str(s).split()).removesuffix("体験"))

    def _rooms(self, text):
        return self._match(text, dict(self.bundle.ctx.rooms), norm=lambda s: "".join(str(s).split()).removesuffix("教室"))

    def _slot_label(self, slot_id):
        s = self.bundle.ctx.slots[slot_id]
        return f"{s.day.month}/{s.day.day}({WEEKDAYS[s.day.weekday()]}) {PERIOD_LABEL[s.period]}"

    def _row(self, a, c):
        return {"枠": self._slot_label(a.slot_id), "教室": c.room_name(a.room_id), "授業": c.course_name(a.course_id),
                "講師": c.teacher_name(a.teacher_id), "理由": a.reason}

    # ------------------------------------------------------------ 実行

    def run(self, name: str, args: dict):
        fn = getattr(self, "t_" + name, None)
        if fn is None:
            return {"error": f"{name} というツールはありません"}
        try:
            return fn(**{k: v for k, v in (args or {}).items() if v not in (None, "")})
        except TypeError as exc:
            return {"error": f"引数が正しくありません: {exc}"}
        except proposal.ProposalError as exc:
            return {"error": str(exc)}

    def t_get_plan(self, day=None, period=None, teacher=None, course=None):
        b = self.bundle
        c = b.ctx
        rows = b.assignments
        d = self._day(day)
        if day and not d:
            return {"error": f"{day} を日付として読めません"}
        if d:
            rows = [a for a in rows if c.slots[a.slot_id].day == d]
        if period:
            rows = [a for a in rows if c.slots[a.slot_id].period == PERIODS.get(period, period)]
        if teacher:
            ids = self._teachers(teacher)
            if not ids:
                return {"error": f"講師「{teacher}」が見つかりません"}
            rows = [a for a in rows if a.teacher_id in ids]
        if course:
            ids = self._courses(course)
            rows = [a for a in rows if a.course_id in ids]
        rows = sorted(rows, key=lambda a: (a.slot_id, c.room_name(a.room_id)))
        return {"件数": len(rows), "割り当て": [self._row(a, c) for a in rows[:60]],
                "状態": b.status, "省略": max(0, len(rows) - 60)}

    def t_get_availability(self, day=None, teacher=None):
        b = self.bundle
        c = b.ctx
        d = self._day(day)
        tids = self._teachers(teacher) if teacher else list(c.teachers)
        busy = {(a.teacher_id, a.slot_id) for a in b.assignments}
        out = []
        for t, s in sorted(c.availability):
            if t not in tids or (d and c.slots[s].day != d):
                continue
            out.append({"講師": c.teacher_name(t), "枠": self._slot_label(s), "割り当て済み": (t, s) in busy})
        return {"件数": len(out), "対応可能": out[:80]}

    def t_get_free_rooms(self, day, period):
        b = self.bundle
        d = self._day(day)
        if not d:
            return {"error": f"{day} を日付として読めません"}
        sid = slot_id_of(d, PERIODS.get(period, period))
        if sid not in b.ctx.slots:
            return {"error": "その日・時間帯は開催枠ではありません"}
        used = {a.room_id for a in b.assignments if a.slot_id == sid}
        return {"空き教室": [b.ctx.room_name(r) for r in rules.free_rooms(b.ctx, sid, used)]}

    def t_get_masters(self, kind):
        c = self.bundle.ctx
        if kind == "teacher":
            return {"講師": [{"名前": t.name, "担当": [c.course_name(x) for x in sorted(c.teacher_courses.get(i, ()))]}
                           for i, t in c.teachers.items()]}
        if kind == "course":
            return {"授業": [{"名前": x.name, "系統": c.genre_name(x.genre_id) if x.genre_id else ""}
                           for x in c.courses.values()]}
        return {"教室": list(c.rooms.values())}

    def t_list_proposals(self):
        out = []
        for p in proposal.list_proposals(self.repo, self.month, proposal.OPEN):
            out.append({"題名": p["title"], "種類": p["kind"], "理由": p["reason"],
                        "ルール違反": [f["message"] for f in p["findings"]]})
        return {"件数": len(out), "提案": out}

    def t_get_agent_log(self):
        rows = sorted(self.repo.read("agent_item", "month = ?", [self.month]),
                      key=lambda r: r["processed_at"] or "", reverse=True)[:10]
        return {"記録": [{"種類": r["source"], "結果": r["status"], "内容": r["summary"]} for r in rows]}

    def t_run_agent(self, reread=False):
        if self.job is None:
            return {"error": "このアプリからは見張りを動かせません"}
        month = self.repo.agent_settings().get("agent_month", "")
        again = reread is True or str(reread).lower() == "true"
        if again and month and self.repo.load(month).status in ("confirmed", "contacted"):
            return {"error": "確定した月の回答は読み直せません。先に「② 割り当て案」で確定を解除してください"}

        def forget_answers():  # 読んだ記録を消すと、見張りが全員分を読み直す
            self.repo.delete("agent_item", "source = ? AND month = ?", ["form", month])
        try:
            self.run_id, started = self.job.start(forget_answers if again else None)
            self.run_text = REREADING if again and started else STARTED
        except Exception as exc:  # 権限や通信の失敗。細かい理由は記録だけに残す
            log.warning("見張りを動かせませんでした: %s", exc)
            return {"error": "見張りを動かせませんでした。少し待ってから、もう一度頼んでください"}
        return {"結果": "見張りを始めました。まだ終わっていません" if started else "見張りはもう動いています。終わるのを待ちます",
                "対象月": month, "かかる時間": "1〜2分。結果は自動で届く"}

    def t_explain_screen(self, topic="全体"):
        return {"説明": HELP.get(topic) or HELP["全体"], "ほかの項目": list(HELP)}

    def t_propose_assignment_change(self, day, period, target_course=None, target_room=None, target_teacher=None,
                                    new_teacher=None, new_course=None, new_room=None, remove=False):
        b = self.bundle
        c = b.ctx
        d = self._day(day)
        if not d:
            return {"error": f"{day} を日付として読めません"}
        sid = slot_id_of(d, PERIODS.get(period, period))
        rows = [a for a in b.assignments if a.slot_id == sid]
        if target_course:
            rows = [a for a in rows if a.course_id in self._courses(target_course)]
        if target_room:
            rows = [a for a in rows if a.room_id in self._rooms(target_room)]
        if target_teacher:
            rows = [a for a in rows if a.teacher_id in self._teachers(target_teacher)]
        if len(rows) != 1:
            return {"error": "対象の割り当てを1件に決められません。どれか聞き返してください",
                    "候補": [self._row(a, c) for a in rows[:20]]}
        a = rows[0]
        ch = {"op": "set_assignment", "assignment_id": a.assignment_id, "reason": "チャットで頼まれた変更"}
        if remove:
            ch["remove"] = True
        for key, text, finder, label in (("teacher_id", new_teacher, self._teachers, "講師"),
                                         ("course_id", new_course, self._courses, "授業"),
                                         ("room_id", new_room, self._rooms, "教室")):
            if not text:
                continue
            ids = finder(text)
            if len(ids) != 1:
                names = {"teacher_id": c.teacher_name, "course_id": c.course_name, "room_id": c.room_name}[key]
                return {"error": f"{label}「{text}」を1つに決められません", "候補": [names(i) for i in ids[:20]]}
            ch[key] = ids[0]
        if len(ch) == 3 and not remove:
            return {"error": "何に変えるか(new_teacher / new_course / new_room / remove)がありません"}
        title = f"{self._slot_label(sid)} {c.room_name(a.room_id)} {c.course_name(a.course_id)}の変更"
        p = proposal.create(self.repo, self.month, "user_change", "chat", title, [ch], reason="チャットで頼まれた変更")
        self.created.append(p)
        return {"結果": "提案を作りました(まだ反映していません)", "題名": title,
                "ルール違反": [f["message"] for f in p["findings"]]}

    def _slots_of(self, day, period=None) -> list[str] | dict:
        d = self._day(day)
        if not d:
            return {"error": f"{day} を日付として読めません"}
        periods = [PERIODS.get(period, period)] if period else ["AM", "PM"]
        sids = [slot_id_of(d, p) for p in periods if slot_id_of(d, p) in self.bundle.ctx.slots]
        return sids or {"error": f"{d.month}/{d.day} は開催枠ではありません"}

    def _open_with(self, op: str, key: str, value: str, sids: list[str]):
        """同じ内容の、まだ承認されていない提案(二重に作らない)。"""
        for p in proposal.list_proposals(self.repo, self.month, proposal.OPEN):
            if any(ch["op"] == op and ch.get(key) == value and ch.get("slot_id") in sids for ch in p["changes"]):
                return p
        return None

    def _made(self, p, lines):
        self.created.append(p)
        return {"結果": "提案を作りました(まだ反映していません)。カードで承認してください", "題名": p["title"],
                "中身": lines[:10], "ルール違反": [f["message"] for f in p["findings"]]}

    def t_propose_room_block(self, day, room, period=None, reason="チャットで頼まれた"):
        sids = self._slots_of(day, period)
        if isinstance(sids, dict):
            return sids
        ids = self._rooms(room)
        if len(ids) != 1:
            return {"error": f"教室「{room}」を1つに決められません", "候補": [self.bundle.ctx.room_name(i) for i in ids[:20]]}
        rid = ids[0]
        same = self._open_with("add_room_block", "room_id", rid, sids)
        if same:
            return {"結果": "同じ内容の提案がすでにあります。新しくは作りません。そのカードを承認してください", "題名": same["title"]}
        changes, lines = repair.room_block_changes(self.repo, self.month, [(rid, sid, reason) for sid in sids])
        if not changes:
            return {"結果": "その教室は、その枠ではもう使えない設定になっています。変えることはありません"}
        c = self.bundle.ctx
        title = f"{'・'.join(self._slot_label(x) for x in sids)} {c.room_name(rid)}が使えない"
        p = proposal.create(self.repo, self.month, "change", "chat", title, changes, reason=reason)
        return self._made(p, lines)

    def t_propose_absence(self, teacher, day, period=None, reason="チャットで頼まれた"):
        sids = self._slots_of(day, period)
        if isinstance(sids, dict):
            return sids
        ids = self._teachers(teacher)
        if len(ids) != 1:
            return {"error": f"講師「{teacher}」を1つに決められません", "候補": [self.bundle.ctx.teacher_name(i) for i in ids[:20]]}
        tid = ids[0]
        same = self._open_with("remove_availability", "teacher_id", tid, sids)
        if same:
            return {"結果": "同じ内容の提案がすでにあります。新しくは作りません。そのカードを承認してください", "題名": same["title"]}
        changes, lines = repair.absence_changes(self.repo, self.month, tid, sids, reason)
        if not changes:
            return {"結果": "その先生は、その枠にもともと入れない設定です。変えることはありません"}
        c = self.bundle.ctx
        title = f"{c.teacher_name(tid)}先生が {'・'.join(self._slot_label(x) for x in sids)} に来られない"
        p = proposal.create(self.repo, self.month, "change", "chat", title, changes, reason=reason)
        return self._made(p, lines)

    def t_propose_new_teacher(self, name, courses, email=None):
        c = self.bundle.ctx
        cids = []
        for text in courses or []:
            ids = self._courses(text)
            if len(ids) != 1:
                return {"error": f"授業「{text}」を1つに決められません", "候補": [c.course_name(i) for i in ids[:20]]}
            cids.append(ids[0])
        tid = "t_" + new_id()
        name = str(name).removesuffix("さん").removesuffix("先生").strip()
        changes = [{"op": "add_master_row", "table": "teacher",
                    "row": {"teacher_id": tid, "name": name, "active": True, "email": email or None}}]
        changes += [{"op": "add_master_row", "table": "teacher_course", "row": {"teacher_id": tid, "course_id": cid}}
                    for cid in cids]
        p = proposal.create(self.repo, self.month, "master", "chat", f"講師「{name}」を追加", changes,
                            reason="担当:" + "、".join(c.course_name(i) for i in cids))
        self.created.append(p)
        return {"結果": "提案を作りました(まだ反映していません)", "注意": [f["message"] for f in p["findings"]]}

    def t_propose_new_room(self, name):
        rid = "r_" + new_id()
        p = proposal.create(self.repo, self.month, "master", "chat", f"教室「{name}」を追加",
                            [{"op": "add_master_row", "table": "room",
                              "row": {"room_id": rid, "name": str(name), "usable": True, "only_listed": False}}])
        self.created.append(p)
        return {"結果": "提案を作りました(まだ反映していません)", "注意": [f["message"] for f in p["findings"]]}


def ask(repo: Repo, month: str, history: list[dict], client, job=None) -> dict:
    """会話の続きを AI に聞く。戻り値: {"text", "created": 作った提案, "run_id": 動かした見張り, "tool_calls"}。"""
    tools = Tools(repo, month, job)
    names = [t.name for t in tools.bundle.ctx.teachers.values()]
    out = client.chat(SYSTEM.format(month=month) + (RUN_AGENT_RULE if job else ""), history,
                      TOOLS + ([RUN_AGENT] if job else []), tools.run, names)
    text = out.get("text")
    if tools.run_id is not None:  # まだ結果は出ていないので、AI の文は使わず、始めたことだけを伝える
        text = tools.run_text
    elif text is None:
        text = "⚠ AI につながりませんでした。少し待ってから、もう一度送ってください。"
    elif not str(text).strip():  # 空の吹き出しは出さない
        text = llm.EMPTY_REPLY["empty"]
    return {"text": text, "created": tools.created, "run_id": tools.run_id,
            "tool_calls": out.get("tool_calls", [])}
