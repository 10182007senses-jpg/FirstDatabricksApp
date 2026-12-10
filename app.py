"""KUMIT(クミット。体験授業の割り当て) — Databricks Apps(Dash)の画面。

画面は表示と操作だけを担当し、計算は scheduler/manager.py の関数を呼びます。

見た目は Dash Mantine Components(assets/theme.py の THEME)でそろえています。
トーン&マナー:静かで整った業務ツール。白地に濃いグレーの文字、色は落ち着いた青1色だけ。
表は細い罫線で余白を広めに。違反は赤ではなく、注意を示すオレンジのバッジで出します。
"""
from __future__ import annotations

import base64
import calendar
import functools
import logging
import os
import time
from datetime import date

import dash
import dash_mantine_components as dmc
from dash import ALL, MATCH, Input, Output, State, ctx, dash_table, dcc, html
from dash.exceptions import PreventUpdate

from scheduler import llm, manager, messages, quickref, sample_data, sheet_import, solver
from scheduler.data_access import STATUS_LABEL, Repo
from scheduler.models import PERIOD_LABEL, PRIORITY_LABEL, WEEKDAYS, Settings, slot_id_of
from scheduler.solver import new_id
from theme import ACCENT, BORDER, MUTED, TABLE_STYLE, THEME

# Dash 2 系で Mantine(React 18 が必要)を使うための設定
dash._dash_renderer._set_react_version("18.2.0")

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("app")

repo = Repo()
STARTUP_ERROR = "まだ準備していません"


def ensure_schema() -> None:
    """テーブルを用意する。失敗したら原因を覚えておき、次に画面を開いたときにもう一度試す。"""
    global STARTUP_ERROR
    if not STARTUP_ERROR:
        return
    try:
        repo.init_schema()
        STARTUP_ERROR = ""
    except Exception as exc:  # 画面に原因を出せるよう、起動は続ける
        log.exception("テーブルの準備に失敗しました")
        STARTUP_ERROR = str(exc)


ensure_schema()
llm_client = llm.LLMClient()

app = dash.Dash(__name__, suppress_callback_exceptions=True, title="KUMIT｜体験授業の割り当て", update_title=None)
# 読み上げソフトが日本語として読むように、ページの言語を指定する
app.index_string = app.index_string.replace("<html>", '<html lang="ja">')
server = app.server


# ================================================================ 共通の部品

def default_month() -> tuple[int, int]:
    """調整は対象月の約2か月前に行うので(ルール一覧 No.2)、初期表示は2か月先。"""
    today = date.today()
    m = today.month + 2
    return today.year + (m - 1) // 12, (m - 1) % 12 + 1


def month_key(year, month) -> str:
    return f"{int(year)}-{int(month):02d}"


def short_slot(slot) -> str:
    return f"{slot.day.month}/{slot.day.day}({WEEKDAYS[slot.day.weekday()]}) {PERIOD_LABEL[slot.period]}"


ALERT_COLOR = {"success": "teal", "info": "blue", "warning": "orange", "danger": "orange", "secondary": "gray"}


def alert(text, color="success", notes=None, title=None):
    body = [dmc.Text(text, size="sm")]
    if notes:
        # 名前の一覧のような長い注意は、2行まで見せて残りは「すべて表示」で開く
        def item(n):
            text = dmc.Text(n, size="sm")
            return dmc.ListItem(dmc.Spoiler(text, maxHeight=44, showLabel="すべて表示", hideLabel="閉じる")
                                if len(n) > 120 else text)
        body.append(dmc.List([item(n) for n in notes], mt=4, size="sm"))
    return dmc.Alert(body, title=title, color=ALERT_COLOR.get(color, color), variant="light",
                     withCloseButton=True, radius="md", mb="md")


def done(text, color="success", notes=None):
    """操作の結果を知らせて、画面を読み直す。"""
    return alert(text, color, notes), time.time()


def action(func):
    """操作のコールバック共通処理:押されていなければ何もしない。失敗は画面に出す。"""
    @functools.wraps(func)
    def wrapper(*args):
        if not ctx.triggered or not any(t["value"] for t in ctx.triggered):
            raise PreventUpdate
        try:
            return func(*args)
        except PreventUpdate:
            raise
        except Exception as exc:
            log.exception("操作に失敗しました")
            return alert(f"うまくいきませんでした:{exc}", "danger"), dash.no_update
    return wrapper


NOTICE = [Output("notice", "children", allow_duplicate=True), Output("refresh", "data", allow_duplicate=True)]
MONTH_STATE = [State("year", "value"), State("month", "value")]


def section(title, *children, hint=None, step=None, right=None):
    """白いカード1枚=作業のひとまとまり。見出し・説明・中身の順に並べる。"""
    head = [dmc.Group([
        dmc.Group([dmc.Badge(step, variant="outline", color="gray", radius="sm") if step else None,
                   dmc.Title(title, order=2, size="h4", fw=600)], gap="xs"),
        right,
    ], justify="space-between", align="center")]
    if hint:
        head.append(dmc.Text(hint, size="sm", c="dimmed", mt=4))
    return dmc.Paper(head + [html.Div(list(children), style={"marginTop": 16})],
                     withBorder=True, radius="md", p="lg", mb="md")


def button(label, id, primary=False, **kw):
    return dmc.Button(label, id=id, variant="filled" if primary else "default", size="sm", radius="md", **kw)


def decode_upload(contents: str) -> str:
    raw = base64.b64decode(contents.split(",", 1)[1])
    for enc in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    raise ValueError("CSV の文字コードを読み取れません(UTF-8 か Shift_JIS で保存してください)")


def upload_bytes(contents: str) -> bytes:
    return base64.b64decode(contents.split(",", 1)[1])


def upload_button(component_id, label, accept=".csv"):
    return dcc.Upload(dmc.Button(label, variant="default", size="sm", radius="md"),
                      id=component_id, accept=accept, style={"display": "inline-block"})


def stat(label, n, warn=False):
    color = "orange" if warn and n else "dark"
    return dmc.Paper([
        dmc.Text(label, size="xs", c="dimmed"),
        dmc.Text(str(n), fw=600, size="xl", c=color),
    ], withBorder=True, radius="md", px="md", py="sm", style={"minWidth": 150})


# ================================================================ 全体のレイアウト

STEPS = [("prep", "① 準備"), ("plan", "② 割り当て案"), ("msg", "③ 連絡文"), ("master", "マスター"),
         ("settings", "設定")]


def layout():
    ensure_schema()
    y, m = default_month()
    years = [{"label": f"{v}年", "value": str(v)} for v in range(y - 2, y + 2)]
    months = [{"label": f"{v}月", "value": str(v)} for v in range(1, 13)]
    header = dmc.Group([
        dmc.Group([
            dmc.Group([
                dmc.Title("KUMIT", order=1, size="h3", fw=800, style={"whiteSpace": "nowrap", "letterSpacing": "0.04em"}),
                dmc.Text("体験授業の割り当て", size="xs", c="dimmed", style={"whiteSpace": "nowrap"}),
            ], gap=8, align="baseline", wrap="nowrap"),
            dmc.Divider(orientation="vertical"),
            dmc.Text("対象月", size="sm", c="dimmed", style={"whiteSpace": "nowrap"}),
            dmc.Select(id="year", data=years, value=str(y), w=100, size="sm", allowDeselect=False,
                       **{"aria-label": "対象の年"}),
            dmc.Select(id="month", data=months, value=str(m), w=80, size="sm", allowDeselect=False,
                       **{"aria-label": "対象の月"}),
            html.Div(id="status"),
            html.Div(id="dirty-badge"),
        ], gap="sm", wrap="nowrap"),
        dmc.Tooltip(dmc.Text(f"保存先:{repo.db.label}", size="xs", c="dimmed", truncate="end", maw=260),
                    label=f"保存先:{repo.db.label} / 文章生成AI:{'利用可' if llm_client.available else '未設定(定型文で動作)'}"),
    ], justify="space-between", h="100%", px="xl", wrap="nowrap")
    return dmc.MantineProvider(theme=THEME, children=dmc.AppShell([
        dmc.AppShellHeader(header, style={"borderBottom": f"1px solid {BORDER}"}),
        dmc.AppShellMain(dmc.Container([
            dcc.Store(id="refresh", data=0),
            dcc.Store(id="dirty", data=False),  # 画面で直して、まだ保存していない変更があるか
            dcc.Store(id="shown-tab", data="prep"),  # いま表示しているタブ
            dcc.Store(id="pending-tab"),  # 保存していない変更があるときに、移ろうとしたタブ
            html.Div(id="unload-guard", style={"display": "none"}),
            dcc.Download(id="download"),
            dmc.Modal(id="leave-modal", title="保存していない変更があります", centered=True, radius="md", children=[
                dmc.Text("このまま移ると、直した内容は消えます。先に保存ボタンを押してください。", size="sm"),
                dmc.Group([
                    dmc.Button("戻って保存する", id="leave-cancel", variant="filled", size="sm"),
                    dmc.Button("保存せずに移る", id="leave-ok", variant="default", color="gray", size="sm"),
                ], justify="flex-end", mt="lg", gap="xs"),
            ]),
            html.Div(id="progress"),
            alert(f"テーブルの準備に失敗しました:{STARTUP_ERROR}", "danger") if STARTUP_ERROR else None,
            # 中身は下の content に出す。空のパネルは、タブの aria-controls が指す先を用意するためのもの
            dmc.Tabs([dmc.TabsList([dmc.TabsTab(label, value=key) for key, label in STEPS])]
                     + [dmc.TabsPanel(None, value=key) for key, _ in STEPS],
                     id="tabs", value="prep", variant="default", mb="lg"),
            # 操作の処理中・画面の読み込み中は、画面を薄くして「処理中です」を出す(二度押しも防ぐ)
            dcc.Loading(
                html.Div([html.Div(id="notice"), html.Div(id="content")]),
                target_components={"notice": "children", "content": "children"},
                delay_show=300,
                overlay_style={"visibility": "visible", "opacity": 0.45, "filter": "blur(1px)",
                               "pointerEvents": "none"},
                custom_spinner=dmc.Paper(dmc.Group([dmc.Loader(size="sm", color="accent"),
                                                    dmc.Text("処理中です…", size="sm", fw=500)], gap="sm"),
                                         withBorder=True, radius="md", px="lg", py="sm", shadow="sm"),
                parent_style={"minHeight": 200},
            ),
        ], size="xl", py="lg")),
    ], header={"height": 60}, padding=0))


app.layout = layout


@app.callback(
    Output("content", "children"), Output("status", "children"), Output("progress", "children"),
    Output("dirty", "data"),
    Input("shown-tab", "data"), Input("year", "value"), Input("month", "value"), Input("refresh", "data"),
)
def render(tab, year, month, _):
    try:
        bundle = repo.load(month_key(year, month))
        body = {"prep": prep_tab, "plan": plan_tab, "msg": msg_tab,
                "master": master_tab, "settings": settings_tab}[tab](bundle)
    except Exception as exc:
        log.exception("画面の表示に失敗しました")
        return alert(f"データを読み込めませんでした:{exc}", "danger"), "", None, False
    color = {"preparing": "gray", "draft": "orange", "confirmed": "teal", "contacted": "blue"}
    badge = dmc.Badge(STATUS_LABEL[bundle.status], color=color[bundle.status], variant="light", radius="sm")
    return body, badge, progress_bar(bundle), False


# ================================================================ 進み具合と、案を作る前の確認

FLOW = [("準備", "開催枠・対応可能日・使えない教室"), ("割り当て案", "案を作って確認する"),
        ("確定", "違反がなければ確定する"), ("連絡", "連絡文を作って送る")]


def readiness(bundle) -> list[dict]:
    """割り当て案を作る前に、そろっているか確かめる項目。must=True がそろわないと案を作れない。"""
    c = bundle.ctx
    active = [t for t in c.teachers.values() if t.active]
    no_genre = [x for x in c.courses.values() if not x.genre_id]
    offered = {t for (t, s) in c.availability if s in c.slots}
    return [
        {"label": "講師・体験授業・教室のマスター", "ok": bool(active and c.courses and c.rooms), "must": True,
         "todo": "「マスター」で調整共有シートを取り込む", "tab": "master"},
        {"label": f"開催枠({len(c.slots)}枠)", "ok": bool(c.slots), "must": True,
         "todo": "「① 準備」で開催日の午前・午後を選んで保存する", "tab": "prep"},
        {"label": f"講師の対応可能日({len(offered)}人・{len(c.availability)}件)", "ok": bool(c.availability),
         "must": True, "todo": "「① 準備」で回答の Excel / CSV を取り込む", "tab": "prep"},
        {"label": "体験授業の系統" + (f"(未設定 {len(no_genre)}件)" if no_genre else ""), "ok": not no_genre,
         "must": False, "todo": "「マスター」の体験授業で系統を選ぶ(系統ごとの優先度に使います)", "tab": "master"},
        {"label": f"使えない教室・日時({len(c.room_blocks)}件)", "ok": bool(c.room_blocks), "must": False,
         "todo": "教務側の行事がないか確かめ、あれば「① 準備」で登録する", "tab": "prep"},
    ]


def next_action(bundle) -> tuple[int, str]:
    """(いまの段階, 次にやること)。段階は FLOW の番号。4 はすべて完了。"""
    missing = [r for r in readiness(bundle) if r["must"] and not r["ok"]]
    if missing:
        return 0, missing[0]["todo"]
    if bundle.status == "contacted":
        return 4, "この月の調整は完了しています"
    if bundle.status == "confirmed":
        return 3, "「③ 連絡文」で下書きを作り、講師とHP業者に送る。送ったら「連絡済」にする"
    if not bundle.assignments:
        return 1, "「② 割り当て案」で「割り当て案を作る」を押す"
    must = manager.review(bundle.assignments, bundle.ctx).must
    if must:
        return 2, f"必ず守るルールの違反が{len(must)}件あります。「② 割り当て案」で直してから確定する"
    return 2, "「② 割り当て案」で内容を確認し、「この内容で確定する」を押す"


def progress_bar(bundle):
    step, todo = next_action(bundle)
    stepper = dmc.Stepper(
        [dmc.StepperStep(label=name, description=desc) for name, desc in FLOW],
        active=step, size="sm", iconSize=28, color="accent", allowNextStepsSelect=False,
    )
    return dmc.Paper([
        stepper,
        dmc.Group([dmc.Badge("次にやること", variant="light", radius="sm"), dmc.Text(todo, size="sm")],
                  gap="sm", mt="md"),
    ], withBorder=True, radius="md", p="md", mb="md")


def readiness_card(bundle):
    rows = []
    for r in readiness(bundle):
        if r["ok"]:
            icon, color = "✓", "teal"
        else:
            icon, color = ("!" if r["must"] else "・"), ("orange" if r["must"] else "gray")
        rows.append(dmc.Group([
            dmc.ThemeIcon(icon, color=color, variant="light", radius="xl", size="sm"),
            dmc.Text(r["label"], size="sm", fw=500, w=260),
            dmc.Text("" if r["ok"] else r["todo"] + ("" if r["must"] else "(なくても案は作れます)"),
                     size="sm", c="dimmed", style={"flex": 1}),
        ], gap="sm", wrap="nowrap"))
    return section("案を作る前の確認", dmc.Stack(rows, gap=8),
                   hint="オレンジの項目がそろうと「割り当て案を作る」を押せます。")


# ================================================================ 保存していない変更

def _mark_dirty(*_):
    # 画面を作り直したときは、表示した部品がまとめて(または値なしで)届くので数えない。
    # 先生が1か所を直したときは、その1つだけが届く
    trig = ctx.triggered or []
    if len(trig) != 1 or trig[0]["prop_id"] == "." or trig[0]["value"] is None:
        raise PreventUpdate
    return True


# 先生が直せる入力が変わったら「保存していない変更あり」にする(画面を作り直したときは変わらない)
for _input in [
    Input({"type": "slot", "key": ALL}, "checked"), Input({"type": "event", "day": ALL}, "value"),
    Input({"type": "focus", "day": ALL}, "value"),
    Input({"type": "av", "t": ALL, "s": ALL}, "checked"),
    # 表は、先生が編集・行の削除をしたときだけ変わる data_timestamp を見る
    Input("blocks-table", "data_timestamp"),
    Input("plan-table", "data_timestamp"), Input({"type": "master", "name": ALL}, "data_timestamp"),
    Input({"type": "setting", "key": ALL}, "value"),
    # マスターの「行を追加」(使えない教室・割り当て表の行の追加は、それぞれのコールバックで変更ありにしている)
    Input({"type": "master-add", "name": ALL}, "n_clicks"),
]:
    app.callback(Output("dirty", "data", allow_duplicate=True), _input, prevent_initial_call=True)(_mark_dirty)


@app.callback(Output("dirty-badge", "children"), Output("year", "disabled"), Output("month", "disabled"),
              Input("dirty", "data"))
def show_dirty(dirty):
    badge = dmc.Badge("保存していない変更があります", color="orange", variant="light", radius="sm") if dirty else None
    # 対象月を変えると直した内容が消えるので、保存するまで変えられないようにする
    return badge, bool(dirty), bool(dirty)


# ブラウザを閉じる・再読み込みするときも確認を出す
app.clientside_callback(
    """function(dirty) {
        window.onbeforeunload = dirty ? function(e) { e.preventDefault(); e.returnValue = ''; return ''; } : null;
        return '';
    }""",
    Output("unload-guard", "children"), Input("dirty", "data"),
)


@app.callback(Output("shown-tab", "data"), Output("tabs", "value"), Output("leave-modal", "opened"),
              Output("pending-tab", "data"),
              Input("tabs", "value"), State("shown-tab", "data"), State("dirty", "data"),
              prevent_initial_call=True)
def switch_tab(tab, shown, dirty):
    """保存していない変更があるときは、タブを移る前に確かめる。"""
    if tab == shown:
        raise PreventUpdate
    if dirty:
        return dash.no_update, shown, True, tab
    return tab, dash.no_update, False, None


@app.callback(Output("shown-tab", "data", allow_duplicate=True), Output("tabs", "value", allow_duplicate=True),
              Output("leave-modal", "opened", allow_duplicate=True), Output("dirty", "data", allow_duplicate=True),
              Input("leave-ok", "n_clicks"), Input("leave-cancel", "n_clicks"), State("pending-tab", "data"),
              prevent_initial_call=True)
def answer_leave(_ok, _cancel, pending):
    if ctx.triggered_id == "leave-ok" and pending:
        return pending, pending, False, False
    return dash.no_update, dash.no_update, False, dash.no_update


@app.callback(Output("notice", "children"), Input("shown-tab", "data"), Input("year", "value"),
              Input("month", "value"), prevent_initial_call=True)
def clear_notice(*_):
    return None


# ================================================================ ① 準備

def prep_tab(bundle):
    c = bundle.ctx
    if not c.teachers or not c.rooms or not c.courses:
        return alert("先に「マスター」で調整共有シート(体験授業一覧・教室)を取り込んでください。"
                     "動きを試すだけなら、マスターの「デモデータを入れる」が使えます。", "info")
    return html.Div([slot_card(bundle), availability_card(bundle), block_card(bundle)])


def slot_card(bundle):
    c = bundle.ctx
    year, month = int(bundle.month[:4]), int(bundle.month[5:7])
    picked = set(c.slots)
    genre_options = [{"label": g.name, "value": g.genre_id} for g in sorted(c.genres.values(), key=lambda g: g.name)]
    head = dmc.TableThead(dmc.TableTr([dmc.TableTh(w, style={"textAlign": "center"}) for w in WEEKDAYS]))
    rows = []
    for week in calendar.Calendar(firstweekday=0).monthdatescalendar(year, month):
        cells = []
        for d in week:
            if d.month != month:
                cells.append(dmc.TableTd(style={"background": "#fafafa"}))
                continue
            weekend = d.weekday() >= 5
            cells.append(dmc.TableTd(dmc.Stack([
                dmc.Group([
                    dmc.Text(str(d.day), fw=600, size="sm", c=ACCENT if weekend else "dark"),
                    dmc.Button("午前午後", id={"type": "slot-both", "day": d.isoformat()}, size="compact-xs",
                               variant="light", radius="sm",
                               **{"aria-label": f"{d.month}/{d.day}の午前と午後をまとめて選ぶ・外す"}),
                ], justify="space-between", gap=4, wrap="nowrap"),
                dmc.Checkbox(id={"type": "slot", "key": slot_id_of(d, "AM")}, label="午前", size="xs",
                             checked=slot_id_of(d, "AM") in picked),
                dmc.Checkbox(id={"type": "slot", "key": slot_id_of(d, "PM")}, label="午後", size="xs",
                             checked=slot_id_of(d, "PM") in picked),
                dmc.TextInput(id={"type": "event", "day": d.isoformat()}, value=c.event_name(d),
                              placeholder="イベント名", size="xs", **{"aria-label": f"{d.month}/{d.day}のイベント名"}),
                dmc.Select(id={"type": "focus", "day": d.isoformat()}, data=genre_options, value=c.day_focus.get(d),
                           placeholder="優先する系統", size="xs", clearable=True,
                           **{"aria-label": f"{d.month}/{d.day}に優先して入れたい系統"}),
            ], gap=4), style={"verticalAlign": "top"}))
        rows.append(dmc.TableTr(cells))
    table = dmc.Table([head, dmc.TableTbody(rows)], withTableBorder=True, withColumnBorders=True,
                      style={"tableLayout": "fixed"}, mb="sm")
    return section(
        "開催日と時間枠",
        table,
        dmc.Group([
            button("土日をまとめて選ぶ", "slots-weekend"),
            button("すべて外す", "slots-clear"),
            button("開催枠を保存", "slots-save", primary=True),
        ], gap="xs"),
        step="1",
        hint="開催する日の午前・午後にチェックを入れ(「午前午後」ボタンで両方まとめて)、早見表のイベント名(例:ゲームお仕事体験W)と、"
             "その日に優先して入れたい系統を選びます。"
             "授業は 10:20〜11:50/13:30〜15:00。3・7・8月は平日も選べます。",
    )


@app.callback(Output({"type": "slot", "key": ALL}, "checked"), Output("dirty", "data", allow_duplicate=True),
              Input("slots-weekend", "n_clicks"), Input("slots-clear", "n_clicks"),
              State({"type": "slot", "key": ALL}, "id"), prevent_initial_call=True)
def pick_slots(_w, _c, ids):
    if not ctx.triggered or not ctx.triggered[0]["value"]:
        raise PreventUpdate
    if ctx.triggered_id == "slots-clear":
        return [False] * len(ids), True
    return [date.fromisoformat(i["key"][:10]).weekday() >= 5 for i in ids], True


@app.callback(Output({"type": "slot", "key": ALL}, "checked", allow_duplicate=True),
              Output("dirty", "data", allow_duplicate=True),
              Input({"type": "slot-both", "day": ALL}, "n_clicks"),
              State({"type": "slot", "key": ALL}, "checked"), State({"type": "slot", "key": ALL}, "id"),
              prevent_initial_call=True)
def pick_both_periods(_, checked, ids):
    """日ごとの「午前午後」ボタン。両方入っていれば両方外し、そうでなければ両方入れる。"""
    if not ctx.triggered or not ctx.triggered[0]["value"]:
        raise PreventUpdate
    day = ctx.triggered_id["day"]
    mine = [i for i, x in enumerate(ids) if x["key"][:10] == day]
    on = not all(checked[i] for i in mine)
    return [on if i in mine else v for i, v in enumerate(checked)], True


@app.callback(*NOTICE, Input("slots-save", "n_clicks"),
              State({"type": "slot", "key": ALL}, "checked"), State({"type": "slot", "key": ALL}, "id"),
              State({"type": "event", "day": ALL}, "value"), State({"type": "event", "day": ALL}, "id"),
              State({"type": "focus", "day": ALL}, "value"), State({"type": "focus", "day": ALL}, "id"),
              *MONTH_STATE, prevent_initial_call=True)
@action
def save_slots(_, values, ids, names, name_ids, focus, focus_ids, year, month):
    mk = month_key(year, month)
    picks = [(date.fromisoformat(i["key"][:10]), i["key"][11:]) for v, i in zip(values, ids) if v]
    days = {d for d, _ in picks}
    events = {date.fromisoformat(i["day"]): (n or "") for n, i in zip(names, name_ids)
              if date.fromisoformat(i["day"]) in days}
    removed = manager.change_slots(repo, mk, picks)
    repo.save_events(mk, events)
    repo.save_day_focus(mk, {date.fromisoformat(i["day"]): g for g, i in zip(focus, focus_ids)
                             if date.fromisoformat(i["day"]) in days})
    notes = []
    if removed["assignment"]:
        manual = f"(うち手で直した行{removed['manual']}件)" if removed["manual"] else ""
        notes.append(f"外した枠の割り当てを{removed['assignment']}件{manual}消しました。"
                     "確定済みだった案は下書きに戻しました。「② 割り当て案」で確認してください")
    if removed["availability"]:
        notes.append(f"外した枠の対応可能日を{removed['availability']}件消しました")
    return done(f"開催枠を{len(picks)}件保存しました。", "warning" if removed["assignment"] else "success", notes)


def availability_card(bundle):
    c = bundle.ctx
    slots = c.sorted_slots()
    if not slots:
        body = [dmc.Text("開催枠を保存すると、ここに講師×枠の表が出ます。", size="sm", c="dimmed")]
    else:
        head = dmc.TableThead(dmc.TableTr([dmc.TableTh("講師")] + [
            dmc.TableTh(short_slot(s), style={"textAlign": "center", "fontWeight": 500, "fontSize": 12})
            for s in slots]))
        rows = []
        for t in sorted(c.teachers.values(), key=lambda t: t.name):
            if not t.active:
                continue
            rows.append(dmc.TableTr([dmc.TableTd(t.name, style={"whiteSpace": "nowrap"})] + [
                dmc.TableTd(dmc.Center(dmc.Checkbox(id={"type": "av", "t": t.teacher_id, "s": s.slot_id},
                                                    checked=(t.teacher_id, s.slot_id) in c.availability,
                                                    size="xs", **{"aria-label": f"{t.name} {short_slot(s)}"})))
                for s in slots
            ]))
        # 横に送れる表は、キーボードでも送れるようにフォーカスできる領域にする
        body = [html.Div(dmc.Table([head, dmc.TableTbody(rows)], withTableBorder=True,
                                   highlightOnHover=True, striped=False),
                         tabIndex=0, role="region", **{"aria-label": "講師の対応可能日の表"},
                         style={"overflowX": "auto", "marginBottom": "12px"})]
    return section(
        "講師の対応可能日",
        dmc.Group([
            upload_button("av-upload", "回答の Excel / CSV を選ぶ", accept=".xlsx,.csv"),
        ], gap="xs", mb="sm"),
        *body,
        button("対応可能日を保存", "av-save", primary=True) if slots else None,
        step="2",
        hint=f"Googleフォームの回答をスプレッドシートから Excel か CSV で書き出して選びます"
             f"(開催日ごとに午前午後/午前のみ/午後のみ/対応不可)。フォームからの自動取り込みはしません。"
             f"講師はメールアドレス、なければ名前で照合します。現在 {len(c.availability)} 件。",
    )


def availability_result(n: int) -> str:
    if not n:
        return "対応可能日は1件も入りませんでした。下の理由を確かめてください。"
    return (f"対応可能日を{n}件(講師×開催枠)入れました。前の対応可能日は置き換えています。"
            "下の「講師の対応可能日」の表で確かめられます。")


@app.callback(*NOTICE, Input("av-upload", "contents"), State("av-upload", "filename"), *MONTH_STATE,
              prevent_initial_call=True)
@action
def import_upload(contents, filename, year, month):
    mk = month_key(year, month)
    if str(filename or "").lower().endswith(".xlsx"):
        n, notes = manager.import_availability_from_book(repo, mk, sheet_import.read_workbook(upload_bytes(contents)))
    else:
        records = manager.parse_availability_csv(decode_upload(contents))
        n, notes = manager.import_availability(repo, mk, records)
    return done(availability_result(n), "success" if n else "warning", notes)


@app.callback(*NOTICE, Input("av-save", "n_clicks"),
              State({"type": "av", "t": ALL, "s": ALL}, "checked"), State({"type": "av", "t": ALL, "s": ALL}, "id"),
              *MONTH_STATE, prevent_initial_call=True)
@action
def save_availability(_, values, ids, year, month):
    pairs = {(i["t"], i["s"]) for v, i in zip(values, ids) if v}
    repo.save_availability(month_key(year, month), pairs)
    return done(f"対応可能日を{len(pairs)}件保存しました。")


def block_card(bundle):
    c = bundle.ctx
    days = sorted({s.day for s in c.slots.values()})
    grouped: dict = {}
    for (room_id, slot_id), why in c.room_blocks.items():
        s = c.slots[slot_id]
        grouped.setdefault((s.day, room_id, why), set()).add(s.period)
    data = [
        {"day": d.isoformat(), "period": "終日" if len(ps) == 2 else PERIOD_LABEL[next(iter(ps))],
         "room_id": r, "reason": why}
        for (d, r, why), ps in sorted(grouped.items())
    ]
    table = dash_table.DataTable(
        id="blocks-table", data=data, editable=True, row_deletable=True,
        columns=[
            {"name": "日付", "id": "day", "presentation": "dropdown"},
            {"name": "時間帯", "id": "period", "presentation": "dropdown"},
            {"name": "教室", "id": "room_id", "presentation": "dropdown"},
            {"name": "理由(行事名など)", "id": "reason"},
        ],
        dropdown={
            "day": {"clearable": False, "options": [{"label": f"{d.month}/{d.day}({WEEKDAYS[d.weekday()]})", "value": d.isoformat()}
                                for d in days]},
            "period": {"clearable": False, "options": [{"label": v, "value": v} for v in ("午前", "午後", "終日")]},
            "room_id": {"clearable": False, "options": [{"label": n, "value": r} for r, n in sorted(c.rooms.items(), key=lambda x: x[1])]},
        },
        **TABLE_STYLE,
    )
    return section(
        "使えない教室・日時",
        table,
        dmc.Group([button("行を追加", "blocks-add"), button("使えない教室を保存", "blocks-save", primary=True)],
                  gap="xs", mt="sm"),
        step="3",
        hint="教務側の行事(オリエンテーション、保護者会、esports大会など)で使えない教室を登録します。"
             "登録漏れがあると、割り当て案が行事と重なります。",
    )


@app.callback(Output("blocks-table", "data"), Output("dirty", "data", allow_duplicate=True),
              Input("blocks-add", "n_clicks"), State("blocks-table", "data"), prevent_initial_call=True)
def add_block_row(n, data):
    if not n:
        raise PreventUpdate
    return (data or []) + [{"day": None, "period": "終日", "room_id": None, "reason": ""}], True


@app.callback(*NOTICE, Input("blocks-save", "n_clicks"), State("blocks-table", "data"), *MONTH_STATE,
              prevent_initial_call=True)
@action
def save_blocks(_, data, year, month):
    mk = month_key(year, month)
    slots = repo.load(mk).ctx.slots
    blocks, skipped = {}, 0
    for row in data or []:
        if not row.get("day") or not row.get("room_id"):
            skipped += 1
            continue
        periods = ("AM", "PM") if row.get("period") == "終日" else \
            ("AM",) if row.get("period") == "午前" else ("PM",)
        for p in periods:
            sid = slot_id_of(date.fromisoformat(row["day"]), p)
            if sid in slots:
                blocks[(row["room_id"], sid)] = (row.get("reason") or "").strip()
    repo.save_room_blocks(mk, blocks)
    notes = [f"日付か教室が空の行を{skipped}件読み飛ばしました"] if skipped else None
    return done(f"使えない教室を{len(blocks)}枠分保存しました。", notes=notes)


# ================================================================ ② 割り当て案

FINDING_STYLE = {"must": ("orange", "filled"), "should": ("yellow", "light"), "warning": ("gray", "light")}


def findings_block(title, findings, kind):
    if not findings:
        return None
    color, variant = FINDING_STYLE[kind]
    return dmc.Paper([
        dmc.Text(title, fw=600, size="sm", mb="xs"),
        dmc.Stack([dmc.Group([dmc.Badge(f.rule, color=color, variant=variant, radius="sm", w=56),
                              dmc.Text(f.message, size="sm", style={"flex": 1})], gap="sm", wrap="nowrap",
                             align="flex-start")
                   for f in findings], gap=6),
    ], withBorder=True, radius="md", p="md", mb="sm")


def plan_tab(bundle):
    c = bundle.ctx
    locked = bundle.status in ("confirmed", "contacted")
    not_ready = any(r["must"] and not r["ok"] for r in readiness(bundle))
    if not_ready or not bundle.assignments:
        check = readiness_card(bundle)
        if not_ready:
            return check
    else:
        check = None
    rv = manager.review(bundle.assignments, c)
    flagged = {aid for f in rv.must for aid in f.assignment_ids}

    buttons = dmc.Group([
        button("割り当て案を作り直す" if bundle.assignments else "割り当て案を作る", "plan-create", primary=True,
               disabled=locked),
        button("確定を解除", "plan-unconfirm") if locked
        else dmc.Button("この内容で確定する", id="plan-confirm", color="teal", size="sm", radius="md",
                        disabled=bool(rv.must) or not bundle.assignments),
        button("CSVで保存", "plan-export", disabled=not bundle.assignments),
        button("早見表(Excel)で保存", "plan-quickref", disabled=not bundle.assignments),
    ], gap="xs", mb="md")

    data = [
        {"assignment_id": a.assignment_id, "slot_id": a.slot_id, "course_id": a.course_id,
         "teacher_id": a.teacher_id, "room_id": a.room_id, "reason": a.reason,
         "event": c.event_name(c.slots[a.slot_id].day) if a.slot_id in c.slots else "",
         "others": "、".join(solver.free_teachers(c.slots[a.slot_id].day, bundle.assignments, c))
         if a.slot_id in c.slots else ""}
        for a in bundle.assignments
    ]
    table = dash_table.DataTable(
        id="plan-table", data=data, editable=not locked, row_deletable=not locked,
        columns=[
            {"name": "日付・時間帯", "id": "slot_id", "presentation": "dropdown"},
            {"name": "イベント", "id": "event", "editable": False},
            {"name": "体験授業", "id": "course_id", "presentation": "dropdown"},
            {"name": "講師", "id": "teacher_id", "presentation": "dropdown"},
            {"name": "教室", "id": "room_id", "presentation": "dropdown"},
            # 先生が講師を差し替えるときに見る(名前を見れば分かる)
            {"name": "その日に空いている講師", "id": "others", "editable": False},
        ],
        dropdown={
            # 開催枠から外れた枠の行(古いデータ)も、ID のままではなく分かる名前で出す
            "slot_id": {"clearable": False, "options": [{"label": short_slot(s), "value": s.slot_id} for s in c.sorted_slots()]
                        + [{"label": f"(開催枠なし){sid[5:7].lstrip('0')}/{sid[8:10].lstrip('0')} "
                                     f"{PERIOD_LABEL.get(sid[11:], sid[11:])}", "value": sid}
                           for sid in sorted({a.slot_id for a in bundle.assignments} - set(c.slots))]},
            "course_id": {"clearable": False, "options": [{"label": x.name, "value": x.course_id}
                                      for x in sorted(c.courses.values(), key=lambda x: x.name)]},
            "teacher_id": {"clearable": False, "options": [{"label": t.name, "value": t.teacher_id}
                                       for t in sorted(c.teachers.values(), key=lambda t: t.name) if t.active]},
            "room_id": {"clearable": False,
                        "options": [{"label": n, "value": r} for r, n in sorted(c.rooms.items(), key=lambda x: x[1])]},
        },
        style_data_conditional=[
            {"if": {"row_index": i}, "backgroundColor": "#fff4e6", "borderLeft": "3px solid #fd7e14"}
            for i, row in enumerate(data) if row["assignment_id"] in flagged
        ] + [{"if": {"column_id": ["event", "others"]}, "color": MUTED}],
        style_cell_conditional=[
            {"if": {"column_id": "slot_id"}, "minWidth": "150px"},
            {"if": {"column_id": "event"}, "minWidth": "130px"},
            {"if": {"column_id": "course_id"}, "minWidth": "250px"},
            {"if": {"column_id": "teacher_id"}, "minWidth": "120px"},
            {"if": {"column_id": "room_id"}, "minWidth": "90px"},
            {"if": {"column_id": "others"}, "minWidth": "200px"},
        ],
        **TABLE_STYLE,
    )
    edit_row = None if locked else dmc.Group([
        button("行を追加", "plan-add"),
        dmc.TextInput(id="plan-change-reason", placeholder="直した理由(任意。次回以降のルール見直しに使います)",
                      size="sm", style={"flex": 1}),
        button("修正を保存して再チェック", "plan-save", primary=True),
    ], gap="xs", mt="sm")

    views = dmc.Tabs([
        dmc.TabsList([dmc.TabsTab("表で直す", value="table"), dmc.TabsTab("早見表の形で見る", value="quickref")]),
        dmc.TabsPanel(html.Div([table, edit_row]), value="table", pt="sm"),
        dmc.TabsPanel(quickref_view(bundle, flagged), value="quickref", pt="sm"),
    ], value="table", id="plan-view", persistence=True, persistence_type="session")

    if not bundle.assignments:  # 案がないうちは、件数や未充足の一覧は出さない
        return html.Div([check, buttons])
    return html.Div([
        check,
        buttons,
        dmc.Group([
            stat("割り当て", len(bundle.assignments)),
            stat("必ず守るルールの違反", len(rv.must), warn=True),
            stat("なるべく守るルールの未充足", len(rv.should), warn=True),
            stat("確認してほしいこと", len(rv.warnings), warn=True),
            stat("先生の手修正(累計)", repo.count_changes(bundle.month)),
        ], gap="sm", mb="md"),
        alert("確定済みです。直す場合は「確定を解除」を押してください。", "success") if locked else None,
        findings_block("必ず守るルール(Must)の違反 — 解消するまで確定できません", rv.must, "must"),
        findings_block("なるべく守るルール(Should)で満たせていないもの", rv.should, "should"),
        findings_block("確認してほしいこと", rv.warnings, "warning"),
        dmc.Paper([dmc.Text("組めなかった理由", fw=600, size="sm", mb="xs"),
                   dmc.List([dmc.ListItem(dmc.Text(n, size="sm")) for n in rv.unplaced], size="sm")],
                  withBorder=True, radius="md", p="md", mb="sm") if rv.unplaced and bundle.assignments else None,
        section("割り当て表", views,
                hint="セルを選ぶと直せます。直したら「修正を保存して再チェック」を押してください(修正はこの画面だけで完結します)。"
                     "午前はMyスクール・午後は通常の授業にしたいときは、その講師の午前の行の「体験授業」を Myスクール の授業に変えます。"
                     "左にオレンジの線がある行は、必ず守るルールに違反しています。"
                     "「早見表の形で見る」では、広報と共有する早見表と同じ並び(1日ごと、午前午後まとめ)で確かめられます。")
        if bundle.assignments else alert("まだ案がありません。「割り当て案を作る」を押してください。", "info"),
    ])


def quickref_view(bundle, flagged: set[str]):
    """案を、早見表と同じ並び(1日ごと、授業名と「講師 教室」、※午前のみ・午後のみ)で見せる。読むだけ。"""
    c = bundle.ctx
    colors = quickref.genre_colors(c)
    legend = dmc.Group([dmc.Text("色の見方:", size="xs", c="dimmed")] + [
        dmc.Badge(g.name, radius="sm", variant="outline", color="gray",
                  style={"background": "#" + colors[g.genre_id], "color": "#333"})
        for g in sorted(c.genres.values(), key=lambda g: g.name)], gap=6, mb="xs")
    rows = [legend]
    for day, courses in quickref.day_courses(bundle.assignments, c).items():
        cards = [
            dmc.Paper([
                dmc.Text(name.replace("\n", " "), size="sm", fw=600),
                dmc.Text(f"{c.genre_name(g) if g else '系統なし'} / {who}", size="xs", c="dimmed"),
            ], withBorder=True, radius="sm", p="xs",
                style={"background": "#" + colors.get(g, quickref.NO_GENRE_COLOR),
                       "borderLeft": "4px solid #fd7e14" if ids & flagged else None, "minWidth": 180})
            for name, who, _, ids, g in courses
        ]
        rows.append(dmc.Group([
            dmc.Stack([dmc.Text(f"{day.month}/{day.day}({WEEKDAYS[day.weekday()]})", fw=700),
                       dmc.Text(c.event_name(day) or "", size="xs", c="dimmed")], gap=0, w=150),
            dmc.Group(cards, gap="xs", style={"flex": 1}),
        ], align="flex-start", wrap="nowrap", py="sm", style={"borderBottom": f"1px solid {BORDER}"}))
    return dmc.Stack(rows, gap=0) if len(rows) > 1 else dmc.Text("割り当てがありません。", size="sm", c="dimmed")


@app.callback(*NOTICE, Input("plan-create", "n_clicks"), *MONTH_STATE, prevent_initial_call=True)
@action
def create_plan(_, year, month):
    n = manager.create_plan(repo, month_key(year, month))
    if n == 0:
        return done("割り当てられる組み合わせがありませんでした。対応可能日・教室のソフト・使えない教室を"
                    "確認してください。", "warning")
    return done(f"{n}件の割り当て案を作りました。内容を確認し、必要なら直してから確定してください。")


@app.callback(Output("plan-table", "data"), Output("dirty", "data", allow_duplicate=True),
              Input("plan-add", "n_clicks"), State("plan-table", "data"), prevent_initial_call=True)
def add_plan_row(n, data):
    if not n:
        raise PreventUpdate
    return (data or []) + [{"assignment_id": "", "slot_id": None, "course_id": None, "teacher_id": None,
                            "room_id": None, "event": "", "reason": ""}], True


@app.callback(*NOTICE, Input("plan-save", "n_clicks"), State("plan-table", "data"),
              State("plan-change-reason", "value"), *MONTH_STATE, prevent_initial_call=True)
@action
def save_plan(_, data, reason, year, month):
    rows = data or []
    if any(not row.get(k) for row in rows for k in ("slot_id", "course_id", "teacher_id", "room_id")):
        return alert("日付・授業・講師・教室が空の行があります。埋めるか、行を削除してから保存してください。",
                     "danger"), dash.no_update
    n = manager.save_edits(repo, month_key(year, month), rows, (reason or "").strip())
    return done(f"{n}件の修正を保存し、ルールを再チェックしました。" if n else "変更はありませんでした。")


@app.callback(*NOTICE, Input("plan-confirm", "n_clicks"), *MONTH_STATE, prevent_initial_call=True)
@action
def confirm_plan(_, year, month):
    violations = manager.confirm(repo, month_key(year, month))
    if violations:
        return done("必ず守るルールの違反があるため、確定できません。", "danger")
    return done("割り当てを確定しました。「③ 連絡文」で下書きを作れます。")


@app.callback(*NOTICE, Input("plan-unconfirm", "n_clicks"), *MONTH_STATE, prevent_initial_call=True)
@action
def unconfirm_plan(_, year, month):
    manager.unconfirm(repo, month_key(year, month))
    return done("確定を解除しました。連絡文の下書きは作り直しになります。", "warning")


@app.callback(Output("download", "data"), Input("plan-export", "n_clicks"), *MONTH_STATE,
              prevent_initial_call=True)
def export_plan(n, year, month):
    if not n:
        raise PreventUpdate
    bundle = repo.load(month_key(year, month))
    return dict(content=manager.export_csv(bundle.assignments, bundle.ctx),
                filename=f"taiken_wariate_{bundle.month}.csv", type="text/csv")


@app.callback(Output("download", "data", allow_duplicate=True), Input("plan-quickref", "n_clicks"), *MONTH_STATE,
              prevent_initial_call=True)
def export_quickref(n, year, month):
    """広報と共有している「体験授業早見表」と同じ形の Excel を作る。"""
    if not n:
        raise PreventUpdate
    bundle = repo.load(month_key(year, month))
    return dcc.send_bytes(quickref.build_quickref(bundle.assignments, bundle.ctx),
                          f"体験授業早見表_{bundle.month.replace('-', '')}.xlsx")


# ================================================================ ③ 連絡文

def msg_tab(bundle):
    c = bundle.ctx
    if bundle.status not in ("confirmed", "contacted"):
        return alert("連絡文は、「② 割り当て案」で割り当てを確定してから作ります。", "info")
    controls = dmc.Group([
        dmc.TextInput(id="msg-sender", placeholder="差出人の名前(例:鈴木)", size="sm", w=220),
        dmc.Checkbox(id="msg-ai", label="あいさつ文をAIで整える", checked=False, disabled=not llm_client.available),
        button("連絡文の下書きを作る", "msg-create", primary=True),
        button("送信が済んだら「連絡済」にする", "msg-sent",
               disabled=not bundle.messages or bundle.status == "contacted"),
    ], gap="sm", mb="md")
    if not bundle.messages:
        return html.Div([controls, alert("まだ下書きがありません。", "info")])

    problems = messages.verify_messages(bundle.messages, bundle.assignments, c)
    check = alert("確定した割り当てと連絡文の照合:食い違い 0件", "success") if not problems else \
        alert("確定した割り当てと連絡文に食い違いがあります。下書きを作り直してください。", "danger", problems)
    order = {"notice": 0, "thanks": 1, "hp": 2}
    items = []
    for i, m in enumerate(sorted(bundle.messages, key=lambda m: (order[m.kind], c.teacher_name(m.teacher_id or "")))):
        to = "HP業者" if m.kind == "hp" else c.teacher_name(m.teacher_id)
        items.append(dmc.AccordionItem([
            dmc.AccordionControl(dmc.Group([
                dmc.Text(f"{to} 宛て", fw=500, size="sm"),
                dmc.Badge(messages.KIND_LABEL[m.kind], variant="light", color="gray", radius="sm"),
            ], gap="sm")),
            dmc.AccordionPanel([
                dmc.Group([dmc.Text("件名", size="xs", c="dimmed"), dmc.Text(m.subject, id=f"msg-subject-{i}", size="sm"),
                           dcc.Clipboard(target_id=f"msg-subject-{i}", title="件名をコピー",
                                         style={"color": ACCENT, "cursor": "pointer"})], gap="xs", mb="xs"),
                dmc.Paper([
                    dcc.Clipboard(target_id=f"msg-body-{i}", title="本文をコピー",
                                  style={"float": "right", "color": ACCENT, "fontSize": 18, "cursor": "pointer"}),
                    html.Pre(m.body, id=f"msg-body-{i}",
                             style={"whiteSpace": "pre-wrap", "fontFamily": "inherit", "fontSize": 14, "margin": 0}),
                ], withBorder=True, radius="md", p="md", bg="#fafafa"),
            ]),
        ], value=str(i)))
    return html.Div([
        controls, check,
        dmc.Text("右上のアイコンで本文をコピーし、ふだんのメールに貼り付けて送ってください。送信は先生が行います。",
                 size="sm", c="dimmed", mb="xs"),
        dmc.Accordion(items, multiple=True, variant="separated", radius="md"),
    ])


@app.callback(*NOTICE, Input("msg-create", "n_clicks"), State("msg-sender", "value"), State("msg-ai", "checked"),
              *MONTH_STATE, prevent_initial_call=True)
@action
def create_messages(_, sender, use_ai, year, month):
    problems = manager.create_messages(repo, month_key(year, month), (sender or "").strip(),
                                       llm_client if use_ai else None)
    if problems:
        return done("下書きを作りましたが、割り当てとの食い違いがあります。", "danger", problems)
    return done("連絡文の下書きを作りました。日付・授業・教室は確定した割り当てから差し込んでいます。")


@app.callback(*NOTICE, Input("msg-sent", "n_clicks"), *MONTH_STATE, prevent_initial_call=True)
@action
def mark_sent(_, year, month):
    manager.mark_contacted(repo, month_key(year, month))
    return done("この月を「連絡済」にしました。")


# ================================================================ マスター

# マスターの多くは調整共有シートから取り込みます(先生はスプレッドシートを直す)。
# シートに列がない「系統」「代わりの系統」「代わりの教室(R11)」と、体験授業の系統だけをこの画面で直します。
# (テーブル, タブ名, 説明, [(列, 見出し, 種類, この画面で直せるか)])  種類: text / bool / date / int / ref:参照先 / priority
MASTERS = [
    ("course", "体験授業", "体験授業一覧から取り込んだ授業。この画面でも直せます(調整共有シートを取り込み直すと、シートの内容で上書きされます)。",
     [("name", "体験授業名", "text", True), ("genre_id", "系統", "ref:genre", True),
      ("capacity", "定員目安", "int", True), ("note", "備考・準備事項", "text", True)]),
    ("course_priority", "授業の優先度", "系統ごとの授業の順位(1 がいちばん優先)。調整共有シート「優先度」から取り込みます。"
     "1つの授業が複数の系統に載ることがあります。表にない授業は、どれも同じ順位で各系統の最後になります。",
     [("genre_id", "系統", "ref:genre", True), ("course_id", "体験授業", "ref:course", True),
      ("rank", "順位", "int", True)]),
    ("key_course", "重点授業", "優先度の表の黄色いマスの授業。2週続けて空けないように、前に開いてから1週間たつと先に入れます"
     "(ルール一覧 No.5)。入れられないときは「代わりの授業」を入れます(例:デジタルイラスト → キャラクターデザイン)。",
     [("course_id", "重点授業", "ref:course", True), ("substitute_course_id", "代わりの授業", "optref:course", True)]),
    ("teacher_priority", "講師の優先順位", "同じ授業なら上の行の講師ほど優先(1 がいちばん)。体験授業一覧の行の順から取り込みます。",
     [("course_id", "体験授業", "ref:course", True), ("teacher_id", "講師", "ref:teacher", True),
      ("rank", "優先順位", "int", True)]),
    ("teacher", "講師", "体験授業一覧の講師名から取り込みます。メールアドレスはフォーム回答の照合で覚えます。",
     [("name", "名前", "text", True), ("active", "在籍中", "bool", True), ("email", "メールアドレス", "text", True)]),
    ("teacher_course", "講師×授業", "どの講師がどの体験授業を担当できるか(1つの授業を複数の講師が担当します)。",
     [("teacher_id", "講師", "ref:teacher", True), ("course_id", "体験授業", "ref:course", True)]),
    ("course_room", "授業×教室", "体験授業一覧の「優先して入れる教室」「予備教室」。優先→予備の順、同じ区分なら順番の小さい教室から使います。",
     [("course_id", "体験授業", "ref:course", True), ("room_id", "教室", "ref:room", True),
      ("priority", "区分", "priority", True), ("sort_order", "順番", "int", True)]),
    ("room", "教室", "教室シートから取り込みます。「使う」が「いいえ」の教室は割り当てに使いません。"
     "第一校舎の使える教室が埋まるまで授業を入れます。",
     [("name", "教室名", "text", True), ("usable", "使う", "bool", True)]),
    ("room_alternative", "代わりの教室", "工事中などに、元の教室の授業を入れてよい教室と期限(R11。ルール一覧 No.4)。"
     "ここに書いた教室(第三校舎など)は、代わりとしてだけ使います。日付は 2027-02-28 の形で入れます。",
     [("room_id", "元の教室", "ref:room", True), ("alt_room_id", "代わりの教室", "ref:room", True),
      ("valid_until", "期限", "date", True), ("note", "メモ", "text", True)]),
    ("course_software", "授業×ソフト", "授業に必要なソフト。ここにあるソフトが入った教室にだけ割り当てます(R2)。",
     [("course_id", "体験授業", "ref:course", True), ("software_id", "ソフト", "ref:software", True)]),
    ("room_software", "教室×ソフト", "教室シートの「必要な教室環境/ソフト」。確認日が古いと警告が出ます(R10)。",
     [("room_id", "教室", "ref:room", True), ("software_id", "ソフト", "ref:software", True),
      ("valid_from", "使える開始日", "date", True), ("valid_to", "使える終了日", "date", True),
      ("confirmed_on", "確認日", "date", True)]),
    ("software", "ソフト", "教室シートに出てくるソフト。", [("name", "ソフト名", "text", True)]),
    ("genre", "系統", "体験授業一覧の「分野」。", [("name", "系統名", "text", True)]),
]
MASTER_SPEC = {name: cols for name, _, _, cols in MASTERS}
ID_COLUMN = {"teacher": "teacher_id", "course": "course_id", "genre": "genre_id",
             "room": "room_id", "software": "software_id"}
YES_NO = [{"label": "はい", "value": "はい"}, {"label": "いいえ", "value": "いいえ"}]


def master_tab(bundle):
    names = {t: {r[ID_COLUMN[t]]: r["name"] for r in repo.read(t)} for t in ID_COLUMN}
    tabs, panels = [], []
    for table, label, hint, cols in MASTERS:
        rows = repo.read(table)
        editable = any(e for *_, e in cols)
        data, columns, dropdown = [], [], {}
        for field, title, kind, can_edit in cols:
            col = {"name": title, "id": field, "editable": can_edit}
            if kind == "bool" and can_edit:
                col["presentation"] = "dropdown"
                dropdown[field] = {"clearable": False, "options": YES_NO}
            elif (kind.startswith("ref:") or kind.startswith("optref:")) and can_edit:
                col["presentation"] = "dropdown"
                dropdown[field] = {"clearable": kind.startswith("optref:"),
                                   "options": [{"label": n, "value": i} for i, n in
                                               sorted(names[kind.split(":")[1]].items(), key=lambda x: x[1])]}
            elif kind == "priority" and can_edit:
                col["presentation"] = "dropdown"
                dropdown[field] = {"clearable": False, "options": [{"label": v, "value": v}
                                                                   for v in PRIORITY_LABEL.values()]}
            columns.append(col)
        for r in rows:
            row = dict(r)
            for field, _, kind, can_edit in cols:
                value = r.get(field)
                if kind == "bool":
                    row[field] = "いいえ" if value is False else "はい"
                elif kind == "date":
                    row[field] = value.isoformat() if value else ""
                elif kind == "priority":
                    row[field] = PRIORITY_LABEL.get(value, value)
                elif kind.startswith("ref:") and not can_edit:
                    row[field] = names[kind[4:]].get(value, value)
            data.append(row)
        first_field, _, first_kind, _ = cols[0]
        data.sort(key=lambda r: str(names.get(first_kind[4:], {}).get(r[first_field], r[first_field]) or ""))
        tabs.append(dmc.TabsTab(f"{label}({len(data)})", value=table,
                                rightSection=None if not editable else dmc.Badge("編集", size="xs", variant="light")))
        panels.append(dmc.TabsPanel(html.Div([
            dmc.Text(hint, size="sm", c="dimmed", my="sm"),
            dash_table.DataTable(id={"type": "master", "name": table}, data=data, columns=columns,
                                 dropdown=dropdown, editable=editable,
                                 row_deletable=editable,
                                 page_size=50, **TABLE_STYLE),
            dmc.Group([
                button("行を追加", {"type": "master-add", "name": table}),
                button(f"「{label}」を保存", {"type": "master-save", "name": table}, primary=True),
            ], gap="xs", mt="sm") if editable else None,
        ]), value=table))
    demo = dcc.ConfirmDialogProvider(
        dmc.Button("デモデータを入れる", variant="subtle", color="gray", size="sm"), id="demo-seed",
        message="マスターをすべて架空のデモデータに置き換え、表示中の月に開催枠と対応可能日を入れます。よろしいですか?")
    return html.Div([
        section(
            "調整共有シートから取り込む",
            dmc.Group([
                upload_button("master-upload", "調整共有シートの Excel を選ぶ", accept=".xlsx"),
                # 過去の早見表の取り込みは今は使わないので隠す(仕組みは残す。戻すときは display を外す)
                html.Div(upload_button("history-upload", "過去の早見表の Excel を選ぶ", accept=".xlsx"),
                         style={"display": "none"}),
                demo,
            ], gap="xs"),
            hint="「体験授業一覧」(授業・講師・必要なソフト・優先教室・予備教室・定員)と「教室」(教室ごとのソフト)を読み込みます。"
                 "取り込んだあとは、下の表でこの画面の中だけで直せます(取り込み直すと、シートの内容で上書きされます。重点授業の代わりの授業は残ります)。"
                 "「優先度」シート(系統ごとの授業の順位)と、体験授業一覧の講師の行の順(優先する講師が上)も一緒に読み、"
                 "案はこの順に組みます。",
        ),
        # 保存して画面を読み直しても、開いていたタブに戻る
        dmc.Tabs([dmc.TabsList(tabs)] + panels, id="master-tabs", value="course", persistence=True,
                 persistence_type="session"),
    ])


@app.callback(Output({"type": "master", "name": MATCH}, "data"),
              Input({"type": "master-add", "name": MATCH}, "n_clicks"),
              State({"type": "master", "name": MATCH}, "data"), State({"type": "master", "name": MATCH}, "id"),
              prevent_initial_call=True)
def add_master_row(n, data, table_id):
    if not n:
        raise PreventUpdate
    blank = {field: ("はい" if kind == "bool" else None if "ref:" in kind else "")
             for field, _, kind, _ in MASTER_SPEC[table_id["name"]]}
    return (data or []) + [blank]


def parse_master_rows(table: str, data: list[dict]) -> list[dict]:
    """画面で直した表を、テーブルの行に戻す。"""
    spec = MASTER_SPEC[table]
    id_col = ID_COLUMN.get(table)
    rows, seen = [], set()
    for n, raw in enumerate(data or [], start=1):
        row = {}
        for field, title, kind, _ in spec:
            value = raw.get(field)
            if kind == "bool":
                row[field] = value != "いいえ"
            elif kind == "date":
                text = str(value or "").strip().replace("/", "-")
                try:
                    row[field] = date.fromisoformat(text) if text else None
                except ValueError:
                    raise ValueError(f"{n}行目の「{title}」は 2027-02-28 の形で入れてください(入力:{value})")
            elif kind == "priority":
                back = {v: k for k, v in PRIORITY_LABEL.items()}
                row[field] = back.get(value, value) if value else None
            elif kind == "int":
                text = str(value if value is not None else "").strip()
                try:
                    row[field] = int(float(text)) if text else None
                except ValueError:
                    raise ValueError(f"{n}行目の「{title}」は数字で入れてください(入力:{value})")
            else:
                row[field] = str(value).strip() if value not in (None, "") else None
        required = [f for f, _, k, _ in spec if k.startswith("ref:") or k == "priority" or (k == "text" and f == "name")]
        if any(row[f] is None for f in required):
            if all(row[f] is None for f in required):
                continue  # 空行は捨てる
            raise ValueError(f"{n}行目に空欄があります。埋めるか、行を削除してください")
        key = row["name"] if id_col else tuple(row[f] for f in required)
        if key in seen:
            raise ValueError(f"{n}行目が他の行と重複しています")
        seen.add(key)
        if id_col:
            row[id_col] = raw.get(id_col) or f"{table[0]}_{new_id()}"
        rows.append(row)
    return rows


@app.callback(*NOTICE, Input({"type": "master-save", "name": ALL}, "n_clicks"),
              State({"type": "master", "name": ALL}, "data"), State({"type": "master", "name": ALL}, "id"),
              prevent_initial_call=True)
@action
def save_master(_, all_data, ids):
    table = ctx.triggered_id["name"]
    data = next(d for d, i in zip(all_data, ids) if i["name"] == table)
    rows = parse_master_rows(table, data)
    repo.replace(table, rows)
    label = next(lbl for name, lbl, _, _ in MASTERS if name == table)
    return done(f"「{label}」を{len(rows)}件保存しました。")


def imported(counts, notes):
    text = "取り込みました:" + "、".join(
        f"{lbl}{counts[t]}件" for t, lbl in (("course", "体験授業"), ("teacher", "講師"), ("room", "教室"),
                                            ("course_room", "授業×教室"), ("course_priority", "授業の優先度"))
        if t in counts)
    return done(text, "warning" if notes else "success", notes)


@app.callback(*NOTICE, Input("master-upload", "contents"), prevent_initial_call=True)
@action
def import_sheet_upload(contents):
    return imported(*manager.import_masters_from_book(repo, sheet_import.read_workbook(upload_bytes(contents))))


@app.callback(*NOTICE, Input("history-upload", "contents"), prevent_initial_call=True)
@action
def import_history_upload(contents):
    """体験授業早見表の各月のシートを実績として取り込む。案を作るとき、いつもの組み合わせを優先する。"""
    n, notes = manager.import_history_from_book(repo, sheet_import.read_workbook(upload_bytes(contents)))
    return done(f"過去の割り当てを{n}件取り込みました。次に案を作るときから使います。", "success" if n else "warning", notes)


@app.callback(*NOTICE, Input("demo-seed", "submit_n_clicks"), *MONTH_STATE, prevent_initial_call=True)
@action
def seed_demo(_, year, month):
    mk = month_key(year, month)
    sample_data.seed_masters(repo)
    sample_data.seed_month(repo, mk)
    repo.save_assignments(mk, [])
    repo.save_messages(mk, [])
    repo.set_status(mk, "preparing")
    return done("デモデータを入れました。「① 準備」→「② 割り当て案」の順に試せます。")


# ================================================================ 設定

SETTING_LABELS = [
    ("reserve_rooms", "3月に各枠で残す空き教室の数", ""),
    ("stale_days", "ソフト情報の確認日が古いとみなす日数", "これより古い情報を使うと警告を出します"),
]


def settings_tab(bundle):
    s = bundle.ctx.settings
    default = Settings()

    def label_of(key, label, hint):
        changed = getattr(s, key) != getattr(default, key)
        texts = [dmc.Group([dmc.Text(label, size="sm"),
                            dmc.Badge(f"変更済み(初期値 {getattr(default, key)})", color="orange", variant="light",
                                      size="sm") if changed else None], gap="xs")]
        if hint:
            texts.append(dmc.Text(hint, size="xs", c="dimmed"))
        return dmc.Stack(texts, gap=0, style={"flex": 1})

    rows = [
        dmc.Group([
            label_of(key, label, hint),
            dmc.NumberInput(id={"type": "setting", "key": key}, min=0, step=1, value=getattr(s, key),
                            size="sm", w=120, allowDecimal=False),
        ], justify="space-between", py=6, style={"borderBottom": f"1px solid {BORDER}"})
        for key, label, hint in SETTING_LABELS
    ]
    reset = dcc.ConfirmDialogProvider(
        dmc.Button("すべて初期値に戻す", variant="default", size="sm", radius="md"), id="settings-reset",
        message="設定(メールのひな形も)をすべて初期値に戻します。保存していた値は消えます。よろしいですか?")
    subject, body = messages.default_notice()
    mail = dmc.Stack([
        dmc.TextInput(id="mail-subject", label="件名", value=s.mail_subject or subject, size="sm"),
        dmc.Textarea(id="mail-body", label="本文", value=s.mail_body or body, autosize=True, minRows=12, size="sm"),
        dmc.Text("差し込み:" + " / ".join(f"{k} = {v}" for k, v in messages.FIELDS.items())
                 + "。{日程} は必ず1回入れてください(確定した割り当てと照合します)。", size="xs", c="dimmed"),
        dmc.Group([button("メールのひな形を保存", "mail-save", primary=True),
                   button("標準の文面に戻す", "mail-default")], gap="xs"),
    ], gap="xs", maw=760)
    return html.Div([
        section(
            "割り当ての作り方の設定",
            dmc.Stack(rows, gap=0, maw=640),
            dmc.Group([button("設定を保存", "settings-save", primary=True), reset], gap="xs", mt="md"),
            hint="1枠には、第一校舎の使える教室が埋まるまで授業を入れます(授業の数は決めません)。",
        ),
        section("依頼メールのひな形", mail,
                hint="「③ 連絡文」で作る依頼メール(【確認後ご返信願い】)の文面です。ここで直すと次に下書きを作るときから使います。"),
        danger_zone(bundle),
    ])


@app.callback(*NOTICE, Input("mail-save", "n_clicks"), State("mail-subject", "value"), State("mail-body", "value"),
              prevent_initial_call=True)
@action
def save_mail(_, subject, body):
    if "{日程}" not in (body or "") or (body or "").count("{日程}") != 1:
        return alert("本文に {日程} を1回だけ入れてください。日付と時間はここに差し込みます。", "danger"), dash.no_update
    s = repo.load_settings()
    default_subject, default_body = messages.default_notice()
    s.mail_subject = "" if (subject or "").strip() == default_subject else (subject or "").strip()
    s.mail_body = "" if (body or "").strip() == default_body.strip() else (body or "").strip()
    repo.save_settings(s)
    return done("依頼メールのひな形を保存しました。次に下書きを作るときから使います。")


@app.callback(*NOTICE, Input("mail-default", "n_clicks"), prevent_initial_call=True)
@action
def default_mail(_):
    s = repo.load_settings()
    s.mail_subject = s.mail_body = ""
    repo.save_settings(s)
    return done("依頼メールを標準の文面に戻しました。")


@app.callback(*NOTICE, Input("settings-save", "n_clicks"),
              State({"type": "setting", "key": ALL}, "value"), State({"type": "setting", "key": ALL}, "id"),
              prevent_initial_call=True)
@action
def save_settings(_, values, ids):
    s = repo.load_settings()
    for value, i in zip(values, ids):
        if value in (None, "") or int(value) < 0:
            return alert("空欄または負の値があります。0以上の整数を入れてください。", "danger"), dash.no_update
        setattr(s, i["key"], int(value))
    repo.save_settings(s)
    return done("設定を保存しました。次に案を作るときから反映されます。")


def danger_zone(bundle):
    """入れたデータを消す。押すと確認が出て、「OK」を押すまで何も消えない。"""
    label = f"{int(bundle.month[:4])}年{int(bundle.month[5:])}月"
    month_btn = dcc.ConfirmDialogProvider(
        dmc.Button(f"{label}のデータを消す", variant="outline", color="red", size="sm", radius="md"),
        id="reset-month",
        message=f"{label}の開催枠・イベント・対応可能日・教室の使用不可・割り当て・連絡文を消します。"
                "マスター・設定・ほかの月は残ります。消したデータは元に戻せません。よろしいですか?")
    all_btn = dcc.ConfirmDialogProvider(
        dmc.Button("すべてのデータを消す", variant="filled", color="red", size="sm", radius="md"),
        id="reset-all",
        message="マスター・設定・すべての月の開催枠・割り当て・連絡文・取り込んだ実績を、すべて消します。"
                "消したデータは元に戻せません。よろしいですか?")
    return dmc.Paper([
        dmc.Text("データを消す", fw=600, size="sm", c="red"),
        dmc.Text("取り込み直してやり直したいときに使います。消す前に「CSVで保存」などで控えを取ってください。",
                 size="xs", c="dimmed", mb="sm"),
        dmc.Group([month_btn, all_btn], gap="xs"),
    ], withBorder=True, radius="md", p="md", mt="xl", maw=640, style={"borderColor": "var(--mantine-color-red-3)"})


@app.callback(*NOTICE, Input("reset-month", "submit_n_clicks"), *MONTH_STATE, prevent_initial_call=True)
@action
def reset_month(_, year, month):
    counts = repo.reset_month(month_key(year, month))
    n = sum(counts.values())
    return done(f"{int(year)}年{int(month)}月のデータを消しました(開催枠{counts.get('slot', 0)}件・"
                f"割り当て{counts.get('assignment', 0)}件ほか、合計{n}件)。")


@app.callback(*NOTICE, Input("reset-all", "submit_n_clicks"), prevent_initial_call=True)
@action
def reset_all(_):
    repo.reset_all()
    return done("すべてのデータを消しました。「マスター」で調整共有シートを取り込むところから始めてください。")


@app.callback(*NOTICE, Input("settings-reset", "submit_n_clicks"), prevent_initial_call=True)
@action
def reset_settings(_):
    repo.reset_settings()
    return done("設定をすべて初期値に戻しました。次に案を作るときから反映されます。")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("DATABRICKS_APP_PORT", "8000")), debug=False)
