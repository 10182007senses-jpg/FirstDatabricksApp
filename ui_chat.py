"""右側のチャット欄と提案カード(spec/SPEC-ai-agent.md 4.6)。

T4 の段階では AI を使わず、決まった文で話しかける。提案の承認・却下・取り消しは、カードのボタンだけで行う
(AI には反映する手段を渡さない)。ルール違反のある提案は、ボタンを2回押さないと反映しない。

画面の部品を作る関数と、操作の処理(handle_*)はテストから直接呼べるように、Dash に依存しない形で分けてある。
"""
from __future__ import annotations

import re
import logging
import uuid
import threading
import time
from datetime import datetime, timedelta

import dash
import dash_mantine_components as dmc
from dash import ALL, Input, Output, State, ctx, dcc, html
from dash.exceptions import PreventUpdate

from scheduler import agent_job, chat, proposal, quickref
from scheduler.data_access import Repo
from scheduler.models import PERIOD_LABEL, WEEKDAYS
from ui_icons import count_chip, icon

WIDTH = 380  # チャット欄の幅の初期値。境目をドラッグすると変えられる(assets/aside_resize.js)
MIN_WIDTH, MAX_WIDTH = 280, 900
SOURCE_LABEL = {"form": "フォーム", "mail": "メール", "chat": "チャット"}
KIND_LABEL = {"new_plan": "早見表の案", "change": "変更の提案", "user_change": "頼まれた変更", "master": "マスター登録"}
MASTER_LABEL = {"teacher": "講師", "course": "授業", "room": "教室", "teacher_course": "講師の担当"}


# ---------------------------------------------------------------- 文

def slot_label(ctx, slot_id: str) -> str:
    s = ctx.slots.get(slot_id)
    if not s:
        return slot_id
    return f"{s.day.month}/{s.day.day}({WEEKDAYS[s.day.weekday()]}) {PERIOD_LABEL[s.period]}"


def describe_change(ch: dict, bundle) -> list[str]:
    """変更1つを、人が読める行にする。"""
    c = bundle.ctx
    by_id = {a.assignment_id: a for a in bundle.assignments}
    op = ch["op"]
    if op == "replace_plan":
        rows = ch["assignments"]
        days = sorted({r["slot_id"] for r in rows})
        return [f"割り当てを{len(rows)}件にする(今は{len(bundle.assignments)}件)。{len(days)}枠に入る"]
    if op == "set_assignment":
        a = by_id.get(ch.get("assignment_id") or "")
        if a is None and not ch.get("assignment_id"):
            return [f"{slot_label(c, ch['slot_id'])} {c.room_name(ch['room_id'])}:{c.course_name(ch['course_id'])}"
                    f"({c.teacher_name(ch['teacher_id'])})を足す"]
        if a is None:
            return ["(もう見つからない割り当て)"]
        head = f"{slot_label(c, a.slot_id)} {c.room_name(a.room_id)} {c.course_name(a.course_id)}"
        if ch.get("remove"):
            return [f"{head}({c.teacher_name(a.teacher_id)})を外す"]
        parts = []
        if ch.get("teacher_id") and ch["teacher_id"] != a.teacher_id:
            parts.append(f"講師 {c.teacher_name(a.teacher_id)} → {c.teacher_name(ch['teacher_id'])}")
        if ch.get("course_id") and ch["course_id"] != a.course_id:
            parts.append(f"授業 {c.course_name(a.course_id)} → {c.course_name(ch['course_id'])}")
        if ch.get("room_id") and ch["room_id"] != a.room_id:
            parts.append(f"教室 {c.room_name(a.room_id)} → {c.room_name(ch['room_id'])}")
        return [f"{head}:{'、'.join(parts) or '変更なし'}"]
    if op == "add_room_block":
        return [f"{slot_label(c, ch['slot_id'])} {c.room_name(ch['room_id'])} を使えない教室にする"
                + (f"({ch['reason']})" if ch.get("reason") else "")]
    if op == "remove_availability":
        return [f"{c.teacher_name(ch['teacher_id'])}先生の {slot_label(c, ch['slot_id'])} を対応できないにする"]
    if op == "add_availability":
        return [f"{c.teacher_name(ch['teacher_id'])}先生の {slot_label(c, ch['slot_id'])} を対応できるにする"]
    if op == "add_master_row":
        row = ", ".join(f"{k}={v}" for k, v in ch["row"].items() if v not in (None, ""))
        return [f"{MASTER_LABEL.get(ch['table'], ch['table'])}に1行足す:{row}"]
    return [op]


def greeting(repo: Repo, month: str) -> str:
    open_n = len(proposal.list_proposals(repo, month, proposal.OPEN))
    review = len(repo.read("agent_item", "month = ? AND status = ?", [month, "needs_review"]))
    if not open_n and not review:
        return f"{int(month[5:])}月分は、確認が要るものはありません。"
    parts = []
    if open_n:
        parts.append(f"提案{open_n}件")
    if review:
        parts.append(f"要確認{review}件")
    return f"{int(month[5:])}月分:{'・'.join(parts)}。下のカードを見てください。"


# ---------------------------------------------------------------- エージェントの動き(T10・T13)

GREETING_TOKENS = 10000  # qwen3.5 は答える前に長く考える(考えた分も数に入る)
log = logging.getLogger(__name__)
POLL_MINUTES = 30  # 画面が新しい動きを確かめる間隔の初期値(agent_setting の agent_poll_minutes で変える)
GREETING_SYSTEM = """あなたは、体験授業の割り当てを手伝う KUMIT の AI アシスタントです。
画面を開いた担当者に、下の「事実」だけをもとに、日本語で短く話しかけてください(1〜2文、全体で80字以内)。
- 事実にないことは言わない。数は事実のとおりに言う
- 提案や要確認があれば、最後に「次にやること」を短く1つ言う(例:カードを確認してください)
- 0件のものや、起きていないことには触れない
- 何もなければ、そう短く伝える
- 見出しや箇条書き、マークダウンは使わない。敬語で、くだけすぎない
- 「講師A」のような講師の記号は、そのまま書く(「A先生」のように縮めない)"""
NEWS_SYSTEM = GREETING_SYSTEM.replace("画面を開いた担当者に", "画面を見ている担当者に、新しく起きたことを")
_ai_cache: dict[tuple, str] = {}


def poll_minutes(repo: Repo) -> int:
    try:
        return max(0, int(float(repo.agent_settings().get("agent_poll_minutes", POLL_MINUTES))))
    except (TypeError, ValueError):
        return POLL_MINUTES


def _hm(ts: str | None) -> str:
    """記録の時刻(ISO)を「12/17 14:05」にする。"""
    try:
        t = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return "-"
    return f"{t.month}/{t.day} {t.hour:02d}:{t.minute:02d}"


def last_run(repo: Repo) -> dict | None:
    runs = repo.read("agent_run")
    return max(runs, key=lambda r: r["started_at"] or "") if runs else None


def _job_minutes(repo: Repo) -> int:
    try:
        return int(float(repo.agent_settings().get("agent_job_minutes", 0) or 0))
    except ValueError:
        return 0


def next_run(repo: Repo, r: dict | None) -> str | None:
    """次に見張る時刻(ジョブの間隔の設定があるときだけ)。"""
    every = _job_minutes(repo)
    if r is None or not every:
        return None
    try:
        return _hm((datetime.fromisoformat(r["started_at"]) + timedelta(minutes=every)).isoformat())
    except (TypeError, ValueError):
        return None


def status_line(repo: Repo) -> str:
    """最後に確かめた時刻と次の時刻(時刻に重ねると出る説明と、読み上げに使う)。"""
    r = last_run(repo)
    if r is None:
        return "まだ一度も動いていません"
    line = f"最後の確認 {_hm(r['started_at'])}" + ("(失敗)" if r.get("error") else "")
    nxt = next_run(repo, r)
    return f"{line}、次は {nxt} ごろ" if nxt else line


def status_bar(repo: Repo):
    """動いていることの表示(T13)。●の色で状態、時刻、アイコンと数で結果を見せる。数の意味は、重ねると出る。"""
    r = last_run(repo)
    text = status_line(repo)
    if r is None:
        state, color, when = "未実行", "gray", "—"
    elif r.get("error"):
        state, color, when = "失敗", "red", _hm(r["started_at"])
    else:
        state, color, when = "見張り中", "teal", _hm(r["started_at"])
    parts = [dmc.Tooltip(dmc.Group([icon("dot", color=f"var(--mantine-color-{color}-6)", size=10),
                                    dmc.Text(when, size="xs", fw=500, style={"whiteSpace": "nowrap"})], gap=6),
                         label=text, withArrow=True, position="bottom-start")]
    if r is not None:
        parts += [count_chip("form", r["form_rows"] or 0, "フォームの回答"),
                  count_chip("mail", r["mails"] or 0, "読んだメール"),
                  count_chip("check", r["proposals"] or 0, "提案", "accent"),
                  count_chip("alert", r["needs_review"] or 0, "要確認", "orange")]
        if r.get("error"):
            parts.append(dmc.Badge("失敗", color="red", variant="light", radius="sm", size="sm"))
    nxt = next_run(repo, r)
    parts.append(dmc.Text(f"次 {nxt}" if nxt else "次:手動", size="xs", c="dimmed", style={"whiteSpace": "nowrap"}))
    return dmc.Group(parts, gap=6, wrap="wrap", mb="xs", id="agent-status", **{"aria-label": text, "data-state": state})


def activity(repo: Repo, month: str, since: str | None) -> dict:
    """since より後にエージェントがしたことと、いまの件数。"""
    runs = [r for r in repo.read("agent_run") if not since or (r["started_at"] or "") > since]
    items = [i for i in repo.read("agent_item", "month = ?", [month])
             if i["status"] != "ignored" and (not since or (i["processed_at"] or "") > since)]
    return {"runs": len(runs), "items": [i["summary"] for i in sorted(items, key=lambda i: i["processed_at"] or "")],
            "open": len(proposal.list_proposals(repo, month, proposal.OPEN)),
            "review": len(repo.read("agent_item", "month = ? AND status = ?", [month, "needs_review"]))}


def facts_text(month: str, act: dict, since: str | None) -> str:
    lines = [f"対象月:{int(month[5:])}月"]
    if since:
        lines.append(f"前回この画面を開いたのは {_hm(since)}。それから見張りが{act['runs']}回動いた")
    answers = [s for s in act["items"] if s.endswith(("の回答を取り込みました", "の回答を入れ直しました"))]
    others = [s for s in act["items"] if s not in answers]
    if answers:
        lines.append(f"新しく処理したこと:フォームの回答を{len(answers)}人分取り込んだ")
    lines += [f"新しく処理したこと:{s}" for s in others[:8]]
    if len(others) > 8:
        lines.append(f"ほかに{len(others) - 8}件")
    if not act["items"]:
        lines.append("新しく処理したことはない")
    lines += [f"未処理の提案:{act['open']}件", f"要確認:{act['review']}件"]
    return "\n".join(lines)


def ai_message(repo: Repo, month: str, since: str | None, client, system: str = GREETING_SYSTEM) -> str | None:
    """事実をもとに AI に話しかけの文を書かせる。AI が使えなければ None(決まった文を使う)。
    同じ事実なら同じ文を使い回す(開くたびに AI を呼ばない)。先生の名前は記号にして渡す。"""
    if client is None or not client.available:
        return None
    facts = facts_text(month, activity(repo, month, since), since)
    key = (id(client), system, facts)
    if key not in _ai_cache:
        names = [t.name for t in repo.load(month).ctx.teachers.values()]
        text = client.complete(system, facts, names, max_tokens=GREETING_TOKENS)
        # 記号を「B 先生」「講師C」のまま書いた文は、名前に戻せていないので使わない(決まった文にする)
        if not text or not text.strip() or re.search(r"(?<![A-Za-z])[A-Z]{1,2}\s?先生|講師[ 　]?[A-ZＡ-Ｚ]", text):
            return None
        if len(_ai_cache) > 100:
            _ai_cache.clear()
        _ai_cache[key] = text.strip()
    return _ai_cache[key]


def marker(repo: Repo, month: str) -> str:
    """新しい動きがあったかを見分ける目印(最後の実行・提案・要確認)。"""
    r = last_run(repo)
    opens = sorted(p["proposal_id"] for p in proposal.list_proposals(repo, month, proposal.OPEN))
    n_items = len(repo.read("agent_item", "month = ?", [month]))
    return f"{r['run_id'] if r else ''}|{n_items}|{','.join(opens)}"


def news_text(repo: Repo, month: str, since: str | None, client) -> str:
    """定期確認で新しい動きが見つかったときに、AI アシスタントが話す文。"""
    text = ai_message(repo, month, since, client, NEWS_SYSTEM)
    if text:
        return text
    return "新しい動きがあります。" + greeting(repo, month)


# ---------------------------------------------------------------- 部品

SOURCE_ICON = {"form": "form", "mail": "mail", "chat": "chat"}


def finding_list(findings: list[dict]):
    if not findings:
        return dmc.Badge([icon("check", size=11), " 違反なし"], variant="light", color="teal", radius="sm")
    return dmc.Stack([dmc.Badge([icon("alert", size=11), f" {f['rule']}:{f['message']}"], variant="light",
                                color="orange", radius="sm",
                                style={"whiteSpace": "normal", "height": "auto", "textAlign": "left"})
                      for f in findings], gap=4)


def proposal_card(p: dict, bundle, confirm_pending: str | None):
    """提案カード。見出し(どこから・何の提案)→ 変わること(3行まで)→ ボタン。理由などは「詳しく」にしまう。"""
    pid = p["proposal_id"]
    lines = [line for ch in p["changes"] for line in describe_change(ch, bundle)]
    shown, rest = lines[:3], lines[3:]
    body = [dmc.Text(t, size="sm") for t in shown]
    n_msgs = len(p["attachments"].get("messages", []))
    more = ([dmc.Text(t, size="sm") for t in rest[:20]] + ([dmc.Text(f"ほか{len(rest) - 20}件", size="xs", c="dimmed")]
                                                           if len(rest) > 20 else []))
    if p["reason"]:
        more.append(dmc.Text(p["reason"], size="xs", c="dimmed", mt=4))
    if n_msgs:
        more.append(dmc.Text(f"依頼メールの見本 {n_msgs}通つき(未確定)", size="xs", c="dimmed"))
    pending = confirm_pending == pid
    buttons = [
        dmc.Button("もう一度押して承認" if pending else "承認", id={"type": "prop-approve", "id": pid},
                   size="xs", color="orange" if pending else "accent"),
        dmc.Button("却下", id={"type": "prop-reject", "id": pid}, size="xs", variant="default"),
    ]
    if p["kind"] == "new_plan":
        buttons.append(dmc.Button("Excel", id={"type": "prop-xlsx", "id": pid}, size="xs", variant="subtle"))
    src = SOURCE_LABEL.get(p["source"], p["source"])
    return dmc.Paper([
        dmc.Group([
            dmc.Tooltip(html.Span(icon(SOURCE_ICON.get(p["source"], "dot"), color="var(--mantine-color-dimmed)",
                                       label=src)), label=f"{src}から", withArrow=True),
            dmc.Badge(KIND_LABEL.get(p["kind"], p["kind"]), variant="light", radius="sm", size="sm"),
        ], gap=6),
        dmc.Text(p["title"], fw=600, size="sm", mt=6),
        dmc.Stack(body, gap=2, mt=4),
        html.Details([html.Summary(f"詳しく(ほか{len(rest)}件)" if rest else "詳しく"),
                      dmc.Stack(more, gap=2, mt=4)], className="card-more", style={"marginTop": 4}) if more else None,
        html.Div(finding_list(p["findings"]), style={"marginTop": 8}),
        dmc.Text("違反があります。それでも反映するなら、もう一度押す", size="xs", c="orange", mt=6)
        if pending else None,
        dmc.Group(buttons, gap=6, mt=10),
    ], withBorder=True, radius="md", p="sm", mb="sm", **{"aria-label": f"提案:{p['title']}"})


def thinking_bubble(text: str | None = None):
    return dmc.Paper(dmc.Group([dmc.Loader(size="xs", type="dots"), dmc.Text(text or THINKING, size="sm", c="dimmed")], gap=8),
                     radius="md", p="sm", mb="sm", bg="#f4f6fa", mr=20, **{"aria-label": "AI が考え中", "aria-busy": "true"})


def bubble(role: str, text: str):
    mine = role == "user"
    body = (dmc.Text(text, size="sm", style={"whiteSpace": "pre-wrap"}) if mine
            else dcc.Markdown(text, className="chat-md", style={"fontSize": 14}))
    return dmc.Paper(body, radius="md", p="sm", mb="sm",
                     bg="#e7f0ff" if mine else "#f4f6fa", ml=40 if mine else 0, mr=0 if mine else 20,
                     **{"aria-label": "あなた" if mine else "AI"})


def hello_text(repo: Repo, month: str, hello: dict | None) -> str:
    """AI が書いた挨拶があればそれ、なければ決まった文。"""
    return hello["text"] if hello and hello.get("month") == month and hello.get("text") else greeting(repo, month)


def hello_box(repo: Repo, month: str, hello: dict | None):
    return dmc.Paper(dmc.Text(hello_text(repo, month, hello), size="sm", id="chat-hello"), radius="md", p="sm",
                     bg="#f4f6fa", mb="sm", **{"aria-label": "AI の挨拶"})


def panel(repo: Repo, month: str, confirm_pending: str | None = None, history: list[dict] | None = None,
          hello: dict | None = None):
    """チャット欄の中身。動いていることの表示 → 挨拶 → 要確認 → 会話 → 未処理の提案カード → 取り消し の順。

    hello は AI が書いた挨拶 {"month", "text"}。まだなければ(または別の月なら)決まった文を出す。
    """
    b = repo.load(month)
    opens = proposal.list_proposals(repo, month, proposal.OPEN)
    last = proposal.last_approved(repo, month)
    items = [status_bar(repo), hello_box(repo, month, hello)]
    for it in repo.read("agent_item", "month = ? AND status = ?", [month, "needs_review"]):
        items.append(dmc.Paper(dmc.Group([
            icon("alert", color="var(--mantine-color-orange-6)", label="要確認"),
            dmc.Text(it["summary"], size="sm", style={"flex": 1}),
            dmc.Button("確認した", id={"type": "item-done", "key": it["item_key"].encode().hex()}, size="xs", variant="subtle", color="gray"),
        ], align="flex-end", wrap="nowrap", gap=6), withBorder=True, radius="md", p="sm", mb="sm"))
    items += [thinking_bubble(h["content"]) if h.get("pending") else bubble(h["role"], h["content"]) for h in (history or [])]
    items += [proposal_card(p, b, confirm_pending) for p in reversed(opens)]
    if last:
        items.append(dmc.Group([
            dmc.Text(f"最後に承認:{last['title']}", size="xs", c="dimmed", style={"flex": 1}),
            dmc.Button("取り消す", id={"type": "prop-undo", "id": "last"}, size="xs", variant="subtle", color="gray"),
        ], gap=6, wrap="nowrap", mt="xs"))
    return items


def aside(poll: int = POLL_MINUTES):
    """poll は新しい動きを確かめる間隔(分)。0 なら確かめない。"""
    return dmc.AppShellAside([
        dcc.Store(id="agent-seen", storage_type="local"),  # 前回この画面を開いた時刻(「前回見てから」に使う)
        dcc.Store(id="agent-hello"),  # AI が書いた挨拶
        dcc.Store(id="agent-marker"),  # 前回確かめたときの目印
        dcc.Store(id="agent-tick"),
        dcc.Interval(id="agent-poll", interval=max(1, poll) * 60_000, disabled=poll <= 0),
        # 左の境目。ドラッグで幅を変え、ダブルクリックで元の幅に戻す
        html.Div(className="aside-resizer", title="ドラッグで幅を変える"),
        dcc.Store(id="aside-width", storage_type="local"),  # 変えた幅をブラウザに覚えておく
        dcc.Store(id="chat-confirm"),  # 2回目の承認を待っている提案
        dcc.Store(id="chat-history", data=[]),  # 会話(画面の中だけ。DB には残さない)
        dcc.Store(id="chat-job"),  # 裏で動いている AI の仕事
        dcc.Interval(id="chat-wait", interval=2000, disabled=True),  # 返事の出来上がりを見にいく
        dmc.Group([
            dmc.Text("AI アシスタント", fw=600),
            dmc.ActionIcon("×", id="chat-close", variant="subtle", color="gray", size="md", style={"fontSize": 22},
                           **{"aria-label": "AI アシスタントを閉じる"}),
        ], justify="space-between", mb="sm"),
        html.Div(id="chat-notice"),
        dmc.ScrollArea(html.Div(id="chat-panel"), style={"flex": 1}, type="auto"),
        dmc.Group([
            dmc.Textarea(id="chat-input", placeholder="例:1/10 の午前を〇〇先生に変えて", autosize=True,
                         minRows=1, maxRows=4, style={"flex": 1}, **{"aria-label": "AI への質問"}),
            dmc.Button("送る", id="chat-send", size="sm"),
        ], gap=6, mt="sm", align="flex-end", wrap="nowrap"),
    ], p="md", style={"display": "flex", "flexDirection": "column", "borderLeft": "1px solid #e9ecef"})


HIDDEN = {"display": "none"}


def toggle_button():
    """ヘッダーに置く「開く」ボタン。チャット欄を閉じているときだけ出す(閉じるのは欄の右上の ×)。"""
    return dmc.Button("AI アシスタントを開く", id="chat-toggle", size="xs", variant="subtle", color="gray", style=HIDDEN)


def aside_config(width=WIDTH, closed: bool = False) -> dict:
    try:
        width = min(MAX_WIDTH, max(MIN_WIDTH, int(width)))
    except (TypeError, ValueError):
        width = WIDTH
    return {"width": width, "breakpoint": "sm", "collapsed": {"desktop": closed, "mobile": True}}


ASIDE_OPEN = aside_config()
ASIDE_CLOSED = aside_config(closed=True)


# ---------------------------------------------------------------- 操作

def handle_approve(repo: Repo, proposal_id: str, confirm_pending: str | None) -> tuple[str, str, str | None]:
    """(知らせる文, 色, 次に2回目の承認を待つ提案) を返す。"""
    out = proposal.approve(repo, proposal_id, confirm_findings=(confirm_pending == proposal_id))
    title = out["proposal"]["title"]
    if out["result"] == "needs_confirm":
        return f"「{title}」にはルール違反があります。もう一度押すと反映します。", "orange", proposal_id
    if out["result"] == proposal.STALE:
        return f"「{title}」は、作ったあとで案が変わったので反映しませんでした。", "orange", None
    return f"「{title}」を反映しました。", "teal", None


def handle_reject(repo: Repo, proposal_id: str) -> tuple[str, str]:
    p = proposal.reject(repo, proposal_id)
    return f"「{p['title']}」を却下しました。", "gray"


def handle_undo(repo: Repo, month: str) -> tuple[str, str]:
    p = proposal.undo(repo, month)
    return f"「{p['title']}」を取り消して、承認の前に戻しました。", "teal"


def mark_reviewed(repo: Repo, item_key: str) -> None:
    rows = repo.read("agent_item", "item_key = ?", [item_key])
    for r in rows:
        r["status"] = "reviewed"
        r["processed_at"] = proposal.now()
    repo.replace("agent_item", rows, "item_key = ?", [item_key])


def quickref_file(repo: Repo, proposal_id: str) -> tuple[bytes, str]:
    p = proposal.get(repo, proposal_id)
    b = repo.load(p["month"])
    plan, c2 = proposal.simulate(p["changes"], b.assignments, b.ctx)
    return quickref.build_quickref(plan, c2), f"早見表の案_{p['month']}.xlsx"


HISTORY_LIMIT = 12  # AI に送る会話の数(古いものから落とす)


def handle_send(repo: Repo, month: str, text: str, history: list[dict], client) -> tuple[list[dict], int]:
    """(新しい会話, 作った提案の数) を返す。"""
    text = (text or "").strip()
    if not text:
        return history, 0
    history = list(history or []) + [{"role": "user", "content": text}]
    out = chat.ask(repo, month, history[-HISTORY_LIMIT:], client)
    return history + [{"role": "assistant", "content": out["text"]}], len(out["created"])


# ---------------------------------------------------------------- 返事を待たない送信
# AI の返事には30秒〜1分以上かかる。画面がその間ずっと待つと、途中の中継(プロキシ)で時間切れになり、
# 返事が届かない。そこで、送ったらすぐ「考え中」を出し、AI は裏で動かし、画面は2秒ごとに出来上がりを見にくる。

WAIT_LIMIT = 240  # 秒。これを過ぎたら待つのをやめる
THINKING = "考え中…"
WATCH_LIMIT = 900  # 秒。見張りの終わりを待つ長さ
WATCH_EVERY = 5  # 秒。見張りが終わったかを確かめる間隔
WATCHING = "フォームとメールを確認しています…"
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def _start_work(work, limit: int | None = None) -> str:
    """work() を裏で動かし、仕事の ID を返す。work は {"text", "created"} を返す。"""
    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[job_id] = {"done": False, "started": time.time(), "limit": limit}

    def body():
        try:
            result = work()
        except Exception as exc:  # 裏で落ちても、画面には理由を出す
            log.warning("チャットの処理に失敗しました: %s", exc)
            result = {"text": f"⚠ 処理に失敗しました:{exc}", "created": 0}
        with _jobs_lock:
            if job_id in _jobs:  # 待つのをやめたあとに終わった仕事は捨てる
                _jobs[job_id].update(result, done=True)

    threading.Thread(target=body, daemon=True).start()
    return job_id


def watch_run(repo: Repo, month: str, job, run_id: int, since: str, client) -> dict:
    """見張りが終わるのを待ち、結果を話す文にする。"""
    end = time.time() + WATCH_LIMIT
    while (ok := job.result(run_id)) is None and time.time() < end:
        time.sleep(WATCH_EVERY)
    if ok is None:
        return {"text": "⚠ 見張りに時間がかかっています。少し待ってから、画面を開き直してください。", "created": 0}
    repo.forget()  # 見張りは別の場所で書くので、覚えている月のデータを読み直す
    r = last_run(repo)
    if r and r["started_at"]:  # 頼む前から動いていた見張りなら、その始まりからの分を話す
        since = min(since, r["started_at"])
    found = bool(activity(repo, month, since)["items"])
    if found:
        text = news_text(repo, month, since, client)
    else:
        text = "確認が終わりました。新しい回答やメールはありませんでした。" if ok else ""
    if not ok:
        text = f"{text}\n\n{agent_job.FAILED}".strip()
    # いま伝えた動きを、定期の確認でもう一度話さないための目印
    return {"text": text, "created": 1, "marker": {"month": month, "key": marker(repo, month), "at": proposal.now()}}


def start_send(repo: Repo, month: str, text: str, history: list[dict], client, job=None) -> tuple[list[dict], str | None]:
    """送った文と「考え中」の吹き出しを足した会話と、裏で動く仕事の ID を返す。"""
    text = (text or "").strip()
    if not text:
        return history, None
    base = [h for h in (history or []) if not h.get("pending")] + [{"role": "user", "content": text}]

    def work():
        since = proposal.now()
        out = chat.ask(repo, month, base[-HISTORY_LIMIT:], client, job)
        result = {"text": out["text"], "created": len(out["created"])}
        if out["run_id"] is not None:  # 見張りを動かした。返事を出したあと、終わるのを続けて待つ
            result["next"] = _start_work(lambda: watch_run(repo, month, job, out["run_id"], since, client), WATCH_LIMIT)
        return result

    job_id = _start_work(work)
    shown = list(history or []) + [{"role": "user", "content": text},
                                   {"role": "assistant", "content": THINKING, "pending": job_id}]
    return shown, job_id


def check_send(job_id: str | None, history: list[dict]) -> tuple[list[dict] | None, int]:
    """仕事が終わっていれば、「考え中」を返事に置き換えた会話と、作った提案の数を返す。まだなら (None, 0)。"""
    if not job_id:
        return None, 0
    with _jobs_lock:
        job = dict(_jobs.get(job_id) or {})
    if not job:  # アプリが再起動して仕事が消えた
        job = {"done": True, "text": "⚠ 返事を受け取れませんでした(アプリが再起動しました)。もう一度送ってください。", "created": 0}
    elif not job["done"]:
        if time.time() - job["started"] < (job.get("limit") or WAIT_LIMIT):
            return None, 0
        job = {"done": True, "text": "⚠ AI の返事に時間がかかりすぎました。聞くことを1つにしぼって、もう一度送ってください。",
               "created": 0}
    with _jobs_lock:
        _jobs.pop(job_id, None)
    answer = {"role": "assistant", "content": job["text"], **({"marker": job["marker"]} if job.get("marker") else {})}
    out = [(answer if h.get("pending") == job_id else h) for h in history or []]
    if job.get("next"):
        out.append({"role": "assistant", "content": WATCHING, "pending": job["next"]})
    return out[-HISTORY_LIMIT * 2:], job.get("created", 0)


def note(text: str, color: str):
    return dmc.Alert(text, color=color, variant="light", radius="md", mb="sm", withCloseButton=True)


def register(app: dash.Dash, repo: Repo, month_key, client, job=None) -> None:
    """コールバックを登録する。month_key(year, month) → "YYYY-MM"。client は llm.LLMClient。
    job は agent_job.AgentJob(なければ、チャットから見張りは動かせない)。"""

    @app.callback(Output("chat-panel", "children"),
                  Input("year", "value"), Input("month", "value"), Input("refresh", "data"),
                  Input("chat-confirm", "data"), Input("chat-history", "data"), State("agent-hello", "data"))
    def _render(year, month, _r, pending, history, hello):
        # 挨拶は State で受ける(AI の挨拶は時間がかかるので、待たずにすぐ描き、あとで挨拶だけ置き換える)
        try:
            return panel(repo, month_key(year, month), pending, history, hello)
        except Exception as exc:  # 画面全体を止めない
            return note(f"提案を読み込めませんでした:{exc}", "orange")

    @app.callback(Output("agent-hello", "data"), Output("agent-seen", "data"),
                  Input("year", "value"), Input("month", "value"), State("agent-seen", "data"))
    def _hello(year, month, seen):
        """開いたときの挨拶を AI に書かせる(画面はすぐ出し、決まった文をあとで置き換える)。"""
        mk = month_key(year, month)
        try:
            text = ai_message(repo, mk, seen, client)
        except Exception:  # AI が使えなくても画面は動く
            text = None
        return {"month": mk, "text": text}, proposal.now()

    @app.callback(Output("chat-hello", "children"), Input("agent-hello", "data"),
                  State("year", "value"), State("month", "value"), prevent_initial_call=True)
    def _show_hello(hello, year, month):
        mk = month_key(year, month)
        if not hello or hello.get("month") != mk or not hello.get("text"):
            raise PreventUpdate
        return hello["text"]

    # タブが裏にあるときは確かめない(ウェアハウスを起こさない)
    app.clientside_callback(
        "function(n) { return document.hidden ? window.dash_clientside.no_update : Date.now(); }",
        Output("agent-tick", "data"), Input("agent-poll", "n_intervals"), prevent_initial_call=True)

    @app.callback(Output("agent-marker", "data"), Output("chat-history", "data", allow_duplicate=True),
                  Output("refresh", "data", allow_duplicate=True),
                  Input("agent-tick", "data"), Input("year", "value"), Input("month", "value"),
                  State("agent-marker", "data"), State("chat-history", "data"), State("chat-job", "data"),
                  prevent_initial_call="initial_duplicate")
    def _poll(tick, year, month, before, history, busy):
        """新しい動き(見張りの実行・提案・要確認)があれば、AI アシスタントが話しかける。"""
        if busy and ctx.triggered_id == "agent-tick":  # 返事や見張りを待っているあいだは、割り込まない
            raise PreventUpdate
        import time
        mk = month_key(year, month)
        now_marker = {"month": mk, "key": marker(repo, mk), "at": proposal.now()}
        if ctx.triggered_id != "agent-tick" or not before or before.get("month") != mk:
            return now_marker, dash.no_update, dash.no_update  # 開いたときや月を替えたときは目印を覚えるだけ
        if before.get("key") == now_marker["key"]:
            return dash.no_update, dash.no_update, dash.no_update
        try:
            text = news_text(repo, mk, before.get("at"), client)
        except Exception:
            text = "新しい動きがあります。" + greeting(repo, mk)
        history = (history or []) + [{"role": "assistant", "content": text}]
        return now_marker, history[-HISTORY_LIMIT:], time.time()

    @app.callback(Output("chat-notice", "children"), Output("chat-confirm", "data"),
                  Output("refresh", "data", allow_duplicate=True),
                  Input({"type": "prop-approve", "id": ALL}, "n_clicks"),
                  Input({"type": "prop-reject", "id": ALL}, "n_clicks"),
                  Input({"type": "prop-undo", "id": ALL}, "n_clicks"),  # ボタンがないときもあるので ALL
                  State("chat-confirm", "data"), State("year", "value"), State("month", "value"),
                  prevent_initial_call=True)
    def _act(_a, _r, _u, pending, year, month):
        trig = ctx.triggered_id
        if trig is None or not any(t["value"] for t in ctx.triggered):
            raise PreventUpdate
        import time
        try:
            if trig["type"] == "prop-undo":
                text, color = handle_undo(repo, month_key(year, month))
                pending = None
            elif trig["type"] == "prop-approve":
                text, color, pending = handle_approve(repo, trig["id"], pending)
            else:
                text, color = handle_reject(repo, trig["id"])
                pending = None
        except proposal.ProposalError as exc:
            return note(str(exc), "orange"), None, time.time()
        return note(text, color), pending, time.time()

    @app.callback(Output("chat-history", "data"), Output("chat-input", "value"),
                  Output("chat-job", "data"), Output("chat-wait", "disabled"),
                  Input("chat-send", "n_clicks"), State("chat-input", "value"), State("chat-history", "data"),
                  State("chat-job", "data"), State("year", "value"), State("month", "value"), prevent_initial_call=True)
    def _send(_n, text, history, busy, year, month):
        if not (text or "").strip() or busy:  # 考え中のあいだは次を送らない
            raise PreventUpdate
        history, job_id = start_send(repo, month_key(year, month), text, history, client, job)
        return history, "", job_id, False

    @app.callback(Output("chat-history", "data", allow_duplicate=True), Output("chat-job", "data", allow_duplicate=True),
                  Output("chat-wait", "disabled", allow_duplicate=True), Output("refresh", "data", allow_duplicate=True),
                  Output("agent-marker", "data", allow_duplicate=True),
                  Input("chat-wait", "n_intervals"), State("chat-job", "data"), State("chat-history", "data"),
                  prevent_initial_call=True)
    def _wait(_n, job_id, history):
        if not job_id:
            return dash.no_update, None, True, dash.no_update, dash.no_update
        done, created = check_send(job_id, history)
        if done is None:
            raise PreventUpdate
        following = next((h["pending"] for h in done if h.get("pending")), None)  # 続けて見張りの終わりを待つ
        seen = [h.pop("marker") for h in done if "marker" in h]
        return (done, following, not following, time.time() if created else dash.no_update,
                seen[-1] if seen else dash.no_update)

    # 考え中は「送る」を押せないようにする
    app.clientside_callback("function(job) { return !!job; }", Output("chat-send", "disabled"), Input("chat-job", "data"))

    @app.callback(Output("refresh", "data", allow_duplicate=True),
                  Input({"type": "item-done", "key": ALL}, "n_clicks"), prevent_initial_call=True)
    def _item_done(_n):
        trig = ctx.triggered_id
        if trig is None or not any(t["value"] for t in ctx.triggered):
            raise PreventUpdate
        import time
        mark_reviewed(repo, bytes.fromhex(trig["key"]).decode())  # ID に「.」を入れられないので16進で渡す
        return time.time()

    @app.callback(Output("download", "data", allow_duplicate=True),
                  Input({"type": "prop-xlsx", "id": ALL}, "n_clicks"), prevent_initial_call=True)
    def _xlsx(_n):
        trig = ctx.triggered_id
        if trig is None or not any(t["value"] for t in ctx.triggered):
            raise PreventUpdate
        data, name = quickref_file(repo, trig["id"])
        return dcc.send_bytes(data, name)

    @app.callback(Output("appshell", "aside"), Output("chat-toggle", "style"),
                  Input("chat-toggle", "n_clicks"), Input("chat-close", "n_clicks"), Input("aside-width", "data"), State("appshell", "aside"))
    def _toggle(_open, _close, width, current):
        closed = bool((current or {}).get("collapsed", {}).get("desktop"))
        if ctx.triggered_id in ("chat-toggle", "chat-close"):
            closed = ctx.triggered_id == "chat-close"
        return aside_config(width or WIDTH, closed), {} if closed else HIDDEN
