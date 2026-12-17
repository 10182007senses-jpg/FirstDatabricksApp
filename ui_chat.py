"""右側のチャット欄と提案カード(spec/SPEC-ai-agent.md 4.6)。

T4 の段階では AI を使わず、決まった文で話しかける。提案の承認・却下・取り消しは、カードのボタンだけで行う
(AI には反映する手段を渡さない)。ルール違反のある提案は、ボタンを2回押さないと反映しない。

画面の部品を作る関数と、操作の処理(handle_*)はテストから直接呼べるように、Dash に依存しない形で分けてある。
"""
from __future__ import annotations

import dash
import dash_mantine_components as dmc
from dash import ALL, Input, Output, State, ctx, dcc, html
from dash.exceptions import PreventUpdate

from scheduler import chat, proposal, quickref
from scheduler.data_access import Repo
from scheduler.models import PERIOD_LABEL, WEEKDAYS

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
    if op == "add_master_row":
        row = ", ".join(f"{k}={v}" for k, v in ch["row"].items() if v not in (None, ""))
        return [f"{MASTER_LABEL.get(ch['table'], ch['table'])}に1行足す:{row}"]
    return [op]


def greeting(repo: Repo, month: str) -> str:
    open_n = len(proposal.list_proposals(repo, month, proposal.OPEN))
    review = len(repo.read("agent_item", "month = ? AND status = ?", [month, "needs_review"]))
    if not open_n and not review:
        return f"{int(month[5:])}月分で、確認が要るものはありません。"
    parts = []
    if open_n:
        parts.append(f"提案が{open_n}件")
    if review:
        parts.append(f"要確認が{review}件")
    return f"{int(month[5:])}月分で、{'、'.join(parts)}あります。内容を見て、よければ「承認」を押してください。"


# ---------------------------------------------------------------- 部品

def finding_list(findings: list[dict]):
    if not findings:
        return dmc.Badge("ルール違反なし", variant="light", color="teal", radius="sm")
    return dmc.Stack([dmc.Badge(f"{f['rule']}:{f['message']}", variant="light", color="orange", radius="sm",
                                style={"whiteSpace": "normal", "height": "auto", "textAlign": "left"})
                      for f in findings], gap=4)


def proposal_card(p: dict, bundle, confirm_pending: str | None):
    pid = p["proposal_id"]
    lines = [line for ch in p["changes"] for line in describe_change(ch, bundle)]
    shown, rest = lines[:6], lines[6:]
    body = [dmc.Text(t, size="sm") for t in shown]
    if rest:
        body.append(dmc.Text(f"ほか{len(rest)}件", size="xs", c="dimmed"))
    n_msgs = len(p["attachments"].get("messages", []))
    pending = confirm_pending == pid
    buttons = [
        dmc.Button("もう一度押して承認" if pending else "承認", id={"type": "prop-approve", "id": pid},
                   size="xs", color="orange" if pending else "accent"),
        dmc.Button("却下", id={"type": "prop-reject", "id": pid}, size="xs", variant="default"),
    ]
    if p["kind"] == "new_plan":
        buttons.append(dmc.Button("早見表(Excel)", id={"type": "prop-xlsx", "id": pid}, size="xs", variant="subtle"))
    return dmc.Paper([
        dmc.Group([
            dmc.Badge(KIND_LABEL.get(p["kind"], p["kind"]), variant="light", radius="sm"),
            dmc.Badge(SOURCE_LABEL.get(p["source"], p["source"]), variant="outline", color="gray", radius="sm"),
        ], gap=6),
        dmc.Text(p["title"], fw=600, size="sm", mt=6),
        dmc.Text(p["reason"], size="xs", c="dimmed") if p["reason"] else None,
        dmc.Stack(body, gap=2, mt=6),
        dmc.Text(f"依頼メールの見本 {n_msgs}通つき(未確定)", size="xs", c="dimmed", mt=4) if n_msgs else None,
        html.Div(finding_list(p["findings"]), style={"marginTop": 8}),
        dmc.Text("ルール違反があります。それでも反映するなら、もう一度押してください。", size="xs", c="orange", mt=6)
        if pending else None,
        dmc.Group(buttons, gap=6, mt=10),
    ], withBorder=True, radius="md", p="sm", mb="sm", **{"aria-label": f"提案:{p['title']}"})


def bubble(role: str, text: str):
    mine = role == "user"
    body = (dmc.Text(text, size="sm", style={"whiteSpace": "pre-wrap"}) if mine
            else dcc.Markdown(text, className="chat-md", style={"fontSize": 14}))
    return dmc.Paper(body, radius="md", p="sm", mb="sm",
                     bg="#e7f0ff" if mine else "#f4f6fa", ml=40 if mine else 0, mr=0 if mine else 20,
                     **{"aria-label": "あなた" if mine else "AI"})


def panel(repo: Repo, month: str, confirm_pending: str | None = None, history: list[dict] | None = None):
    """チャット欄の中身。挨拶 → 会話 → 未処理の提案カード → 取り消し の順。"""
    b = repo.load(month)
    opens = proposal.list_proposals(repo, month, proposal.OPEN)
    last = proposal.last_approved(repo, month)
    items = [
        dmc.Paper(dmc.Text(greeting(repo, month), size="sm"), radius="md", p="sm", bg="#f4f6fa", mb="sm"),
    ]
    for it in repo.read("agent_item", "month = ? AND status = ?", [month, "needs_review"]):
        items.append(dmc.Paper(dmc.Group([
            dmc.Stack([dmc.Badge("要確認", variant="light", color="orange", radius="sm"),
                       dmc.Text(it["summary"], size="sm")], gap=4, style={"flex": 1}),
            dmc.Button("確認した", id={"type": "item-done", "key": it["item_key"].encode().hex()}, size="xs", variant="default"),
        ], align="flex-end", wrap="nowrap", gap=6), withBorder=True, radius="md", p="sm", mb="sm"))
    items += [bubble(h["role"], h["content"]) for h in (history or [])]
    items += [proposal_card(p, b, confirm_pending) for p in reversed(opens)]
    if last:
        items.append(dmc.Group([
            dmc.Text(f"最後に承認:{last['title']}", size="xs", c="dimmed", style={"flex": 1}),
            dmc.Button("取り消す", id={"type": "prop-undo", "id": "last"}, size="xs", variant="subtle", color="gray"),
        ], gap=6, wrap="nowrap", mt="xs"))
    return items


def aside():
    return dmc.AppShellAside([
        # 左の境目。ドラッグで幅を変え、ダブルクリックで元の幅に戻す
        html.Div(className="aside-resizer", title="ドラッグで幅を変える(ダブルクリックで元に戻す)"),
        dcc.Store(id="aside-width", storage_type="local"),  # 変えた幅をブラウザに覚えておく
        dcc.Store(id="chat-confirm"),  # 2回目の承認を待っている提案
        dcc.Store(id="chat-history", data=[]),  # 会話(画面の中だけ。DB には残さない)
        dmc.Text("AI アシスタント", fw=600, mb="sm"),
        html.Div(id="chat-notice"),
        dmc.ScrollArea(html.Div(id="chat-panel"), style={"flex": 1}, type="auto"),
        dmc.Group([
            dmc.Textarea(id="chat-input", placeholder="例:1/10 の午前を〇〇先生に変えて", autosize=True,
                         minRows=1, maxRows=4, style={"flex": 1}, **{"aria-label": "AI への質問"}),
            dmc.Button("送る", id="chat-send", size="sm"),
        ], gap=6, mt="sm", align="flex-end", wrap="nowrap"),
    ], p="md", style={"display": "flex", "flexDirection": "column", "borderLeft": "1px solid #e9ecef"})


def toggle_button():
    """ヘッダーに置く開け閉めのボタン(チャット欄をたたむとボタンも隠れるので、ヘッダーに置く)。"""
    return dmc.Button("AI アシスタントをたたむ", id="chat-toggle", size="xs", variant="subtle", color="gray")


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


def note(text: str, color: str):
    return dmc.Alert(text, color=color, variant="light", radius="md", mb="sm", withCloseButton=True)


def register(app: dash.Dash, repo: Repo, month_key, client) -> None:
    """コールバックを登録する。month_key(year, month) → "YYYY-MM"。client は llm.LLMClient。"""

    @app.callback(Output("chat-panel", "children"),
                  Input("year", "value"), Input("month", "value"), Input("refresh", "data"),
                  Input("chat-confirm", "data"), Input("chat-history", "data"))
    def _render(year, month, _r, pending, history):
        try:
            return panel(repo, month_key(year, month), pending, history)
        except Exception as exc:  # 画面全体を止めない
            return note(f"提案を読み込めませんでした:{exc}", "orange")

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
                  Output("refresh", "data", allow_duplicate=True),
                  Input("chat-send", "n_clicks"), State("chat-input", "value"), State("chat-history", "data"),
                  State("year", "value"), State("month", "value"), prevent_initial_call=True,
                  running=[(Output("chat-send", "loading"), True, False)])
    def _send(_n, text, history, year, month):
        if not (text or "").strip():
            raise PreventUpdate
        import time
        history, created = handle_send(repo, month_key(year, month), text, history, client)
        return history, "", time.time() if created else dash.no_update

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

    @app.callback(Output("appshell", "aside"), Output("chat-toggle", "children"),
                  Input("chat-toggle", "n_clicks"), Input("aside-width", "data"), State("appshell", "aside"))
    def _toggle(_n, width, current):
        closed = bool((current or {}).get("collapsed", {}).get("desktop"))
        if ctx.triggered_id == "chat-toggle":
            closed = not closed
        label = "AI アシスタントを開く" if closed else "AI アシスタントをたたむ"
        return aside_config(width or WIDTH, closed), label
