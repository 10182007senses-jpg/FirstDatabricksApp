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

from scheduler import llm, manager, masters, messages, models, quickref, rules, sample_data, sheet_import, solver
from scheduler.data_access import STATUS_LABEL, Repo
from scheduler.models import PERIOD_LABEL, PRIORITY_LABEL, WEEKDAYS, Settings, slot_id_of
from scheduler.solver import new_id
import ui_chat
import ui_masters
from theme import ACCENT, BORDER, MUTED, TABLE_STYLE, THEME
from ui_icons import info_tip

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


def start_month() -> tuple[int, int]:
    """画面を開いたときの対象月。エージェントの対象月(agent_month)が設定されていればその月、なければ2か月先。"""
    try:
        agent_month = repo.agent_settings().get("agent_month", "")
        if agent_month:
            return int(agent_month[:4]), int(agent_month[5:7])
    except Exception:  # 設定が読めなくても画面は開く
        pass
    return default_month()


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
                   dmc.Title(title, order=2, size="h4", fw=600),
                   info_tip(hint) if hint else None], gap="xs", align="center"),
        right,
    ], justify="space-between", align="center")]
    # 説明文は本文に出さず ⓘ に入れる(画面の文字を減らす)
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


# ================================================================ 全体のレイアウト

STEPS = [("prep", "① 準備"), ("plan", "② 割り当て案"), ("msg", "③ 連絡文"), ("master", "マスター"),
         ("settings", "設定")]


def layout():
    ensure_schema()
    y, m = start_month()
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
        dmc.Group([
            dmc.Tooltip(dmc.Text(f"保存先:{repo.db.label}", size="xs", c="dimmed", truncate="end", maw=260),
                        label=f"保存先:{repo.db.label} / 文章生成AI:{'利用可' if llm_client.available else '未設定(定型文で動作)'}"),
            ui_chat.toggle_button(),
        ], gap="sm", wrap="nowrap"),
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
            qr_modal(),
            ui_masters.course_modal(),
            ui_masters.restore_modal(),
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
        ui_chat.aside(ui_chat.poll_minutes(repo)),
    ], id="appshell", header={"height": 60}, aside=ui_chat.ASIDE_OPEN, padding=0))


app.layout = layout
ui_chat.register(app, repo, month_key, llm_client)
ui_masters.register(app, repo, done)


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
        [dmc.StepperStep(label=name) for name, _desc in FLOW],
        active=step, size="sm", iconSize=28, color="accent", allowNextStepsSelect=False,
    )
    return dmc.Paper([
        stepper,
        dmc.Group([dmc.Badge("次", variant="filled", radius="sm"), dmc.Text(todo, size="sm", fw=500)],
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
            dmc.Text("" if r["ok"] else r["todo"], size="sm", c="dimmed", style={"flex": 1}),
            None if r["ok"] or r["must"] else dmc.Badge("任意", variant="outline", color="gray", radius="sm", size="sm"),
        ], gap="sm", wrap="nowrap"))
    return section("案を作る前の確認", dmc.Stack(rows, gap=8),
                   hint="「!」の項目がそろうと「割り当て案を作る」を押せます。「任意」はなくても作れます。")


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
    Input({"type": "master", "name": ALL}, "data_timestamp"),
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


# 「優先する系統」でまとめて選ぶ系統(広報の先生の要望: IT とロボットは同じジャンルとして扱う)
FOCUS_GROUPS = [("IT・ロボット", ("IT", "ロボット"))]


def focus_options(c):
    """優先する系統の選択肢と、保存値 -> 選択肢の値 の変換。
    「全て」(偏りなく)、まとめた系統(IT・ロボット)、ほかの系統の順。"""
    by_name = {g.name: g.genre_id for g in c.genres.values()}
    options = [{"label": "全て", "value": models.ALL_GENRES}]
    grouped: dict[str, str] = {}
    for label, names in FOCUS_GROUPS:
        ids = [by_name[n] for n in names if n in by_name]
        if len(ids) > 1:
            value = ",".join(ids)
            options.append({"label": label, "value": value})
            grouped.update({i: value for i in ids})
    options += [{"label": g.name, "value": g.genre_id}
                for g in sorted(c.genres.values(), key=lambda g: g.name) if g.genre_id not in grouped]

    def value_of(saved):
        if not saved:
            return None
        parts = saved.split(",")
        return grouped.get(parts[0], saved) if all(p in grouped for p in parts) else saved
    return options, value_of


def slot_card(bundle):
    c = bundle.ctx
    year, month = int(bundle.month[:4]), int(bundle.month[5:7])
    picked = set(c.slots)
    genre_options, focus_value = focus_options(c)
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
                dmc.Select(id={"type": "focus", "day": d.isoformat()}, data=genre_options, value=focus_value(c.day_focus.get(d)),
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
            "room_id": {"clearable": False, "options": [{"label": n, "value": r} for r, n in sorted(
                [*c.rooms.items(), *((r, f"{n}(いつも使わない)") for r, n in c.unused_rooms.items())], key=lambda x: x[1])]},
        },
        **TABLE_STYLE,
    )
    off = sorted(c.unused_rooms, key=c.room_name)
    always = dmc.MultiSelect(
        id="rooms-off", value=off, searchable=True, clearable=True, size="sm", maw=560, mb="md",
        placeholder=None if off else "教室を選ぶ", nothingFoundMessage="教室がありません",
        data=[{"label": n, "value": r} for r, n in sorted({**c.rooms, **c.unused_rooms}.items(), key=lambda x: x[1])],
        label=dmc.Group([dmc.Text("いつも使わない教室", size="sm", fw=500),
                         info_tip("ここで選んだ教室は、どの月の割り当てにも使いません。外すとまた使います。")], gap=4))
    return section(
        "使えない教室",
        dcc.Store(id="rooms-off-saved", data=off),
        always,
        dmc.Text("この月だけ使えない日", size="sm", fw=500, mb=4),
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


@app.callback(Output("dirty", "data", allow_duplicate=True), Input("rooms-off", "value"),
              State("rooms-off-saved", "data"), prevent_initial_call=True)
def mark_rooms_off_dirty(value, saved):
    """画面を作り直したときにも呼ばれるので、保存してある内容と違うときだけ「変更あり」にする。"""
    if set(value or []) == set(saved or []):
        raise PreventUpdate
    return True


def save_rooms_off(off: set[str]) -> None:
    """いつも使わない教室を、教室マスターの「使う」に書く。"""
    rows = repo.read("room")
    if rows and all(r["room_id"] in off for r in rows):
        raise ValueError("すべての教室を「いつも使わない」にはできません。使う教室を1つは残してください")
    new = [{**r, "usable": r["room_id"] not in off} for r in rows]
    if any((a["usable"] is not False) != b["usable"] for a, b in zip(rows, new)):
        masters.backup(repo, "いつも使わない教室を変える前")
        repo.replace("room", new)


@app.callback(*NOTICE, Input("blocks-save", "n_clicks"), State("blocks-table", "data"), State("rooms-off", "value"),
              *MONTH_STATE, prevent_initial_call=True)
@action
def save_blocks(_, data, off, year, month):
    mk = month_key(year, month)
    save_rooms_off(set(off or []))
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
    return done(f"保存しました。いつも使わない教室:{len(off or [])}室、この月だけ使えない日:{len(blocks)}枠分", notes=notes)


# ================================================================ ② 割り当て案

def violations_block(findings):
    """必ず守るルールの違反。あるときだけ出す(違反があると確定できないので、その理由を見せる)。"""
    if not findings:
        return None
    return dmc.Paper([
        dmc.Text("必ず守るルールの違反 — 直すまで確定できません", fw=600, size="sm", mb="xs"),
        dmc.Stack([dmc.Group([dmc.Badge(f.rule, color="orange", variant="filled", radius="sm", w=56),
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
    must = rules.check_must(bundle.assignments, c)

    buttons = dmc.Group([
        button("割り当て案を作り直す" if bundle.assignments else "割り当て案を作る", "plan-create", primary=True,
               disabled=locked),
        button("確定を解除", "plan-unconfirm") if locked
        else dmc.Button("この内容で確定する", id="plan-confirm", color="teal", size="sm", radius="md",
                        disabled=bool(must) or not bundle.assignments),
        button("CSVで保存", "plan-export", disabled=not bundle.assignments),
        button("早見表(Excel)で保存", "plan-quickref", disabled=not bundle.assignments),
    ], gap="xs", mb="md")

    rows = [{"assignment_id": a.assignment_id, "slot_id": a.slot_id, "course_id": a.course_id,
             "teacher_id": a.teacher_id, "room_id": a.room_id} for a in bundle.assignments]
    edit_row = None if locked else dmc.Group([
        dmc.TextInput(id="plan-change-reason", placeholder="直した理由(任意。次回以降のルール見直しに使います)",
                      size="sm", style={"flex": 1}),
        button("修正を保存して再チェック", "plan-save", primary=True),
    ], gap="xs", mt="sm")
    views = html.Div([
        dcc.Store(id="plan-rows", data=rows),
        dcc.Store(id="plan-locked", data=locked),
        html.Div(quickref_grid(rows, c, locked), id="qr-grid"),
        edit_row,
    ])

    if not bundle.assignments:  # 案がないうちは、表は出さない
        return html.Div([check, buttons])
    return html.Div([
        check,
        buttons,
        alert("確定済みです。直す場合は「確定を解除」を押してください。", "success") if locked else None,
        None if locked else violations_block(must),
        section("割り当て表(早見表)", views,
                hint="出力する早見表と同じ形です。授業のマスを押すと、授業・講師・教室・時間帯を直したり消したりできます。"
                     "空いているマスや右の講師名を押すと、その日に授業を足せます。"
                     "午前はMyスクール・午後は通常の授業にしたいときは、マスの時間帯を「午前」にして授業を Myスクール に変え、"
                     "午後のマスを足します。直したら「修正を保存して再チェック」を押してください。"
                     "オレンジの枠のマスは、必ず守るルールに違反しています。"
                     "")
        if bundle.assignments else alert("まだ案がありません。「割り当て案を作る」を押してください。", "info"),
    ])


EVENT_BG = "#A2ECD5"
QR_CELL = {"border": "1px solid #999", "padding": "4px 6px", "textAlign": "center", "verticalAlign": "middle",
           "fontSize": 12, "fontWeight": 700, "whiteSpace": "pre-line"}


def rows_to_assignments(rows: list[dict]) -> list:
    from scheduler.models import Assignment
    return [Assignment(r["assignment_id"], r["slot_id"], r["course_id"], r["teacher_id"], r["room_id"])
            for r in rows or []]


def quickref_grid(rows: list[dict], c, locked: bool):
    """割り当てを、出力する早見表(quickref.build_quickref)と同じ並びの表で見せる。授業のマスを押すと直せる。"""
    assignments = rows_to_assignments(rows)
    flagged = {aid for f in rules.check_must(assignments, c) for aid in f.assignment_ids}
    colors = quickref.genre_colors(c)
    width, blocks = quickref.layout(assignments, c)
    clickable = {} if locked else {"cursor": "pointer"}

    def course_td(b, i, cell):
        ident = {"type": "qr-cell", "day": b.day.isoformat(), "i": i}
        if cell is None:
            body = html.Div("＋" if not locked else "", id=ident, n_clicks=0,
                            style={"minHeight": 52, "color": "#bbb", "lineHeight": "52px", **clickable})
            return html.Td(body, rowSpan=2, style={**QR_CELL, "minWidth": 150})
        title, note = quickref.split_name(cell)
        body = html.Div([
            # 授業名は1行にする(列のほうを広げる)。長すぎる名前だけ、切りのいい所(wrap_name)で折り返す。
            # 色は「※午前のみ」「※午後のみ」だけに付ける
            html.Div([html.Div(quickref.wrap_name(title), style={"whiteSpace": "pre"}), html.Div(note, style={
                "color": "#" + quickref.HALF_TEXT_COLOR[quickref.half_period(cell)]}) if note else None],
                style={"paddingBottom": 4, "borderBottom": "1px solid #999"}),
            html.Div(cell.who, style={"paddingTop": 4, "fontSize": 11, "color": "#" + quickref.TEACHER_COLOR}),
        ], id=ident, n_clicks=0, style=clickable)
        bad = cell.ids & flagged
        return html.Td(body, rowSpan=2, style={
            **QR_CELL, "minWidth": 150, "background": "#" + quickref.cell_color(colors, cell),
            "outline": "3px solid #fd7e14" if bad else None, "outlineOffset": -3})

    head = html.Tr([
        html.Th("イベント名", colSpan=3, style=QR_CELL),
        html.Th("1日最大2つ　選べる体験授業", colSpan=width, style=QR_CELL),
        html.Th("その日に空いている講師", style=QR_CELL),
        html.Th("空き教室(lab・第三校舎を除く)", style=QR_CELL),
    ])
    body = [head]
    for b in blocks:
        iso = b.day.isoformat()
        free = html.Div([
            html.Div(label, id={"type": "qr-free", "day": iso, "t": t}, n_clicks=0,
                     style={"color": ACCENT if not locked else None, **clickable})
            for t, label in b.free], style={"fontSize": 12, "fontWeight": 400})
        top = [course_td(b, i, b.cells[i]) for i in range(width)]
        bottom = [course_td(b, i, b.cells[i]) for i in range(width, width * quickref.PER_COLUMN)]
        body += [
            html.Tr([
                html.Td(f"{b.day.month}/{b.day.day}", rowSpan=4, style={**QR_CELL, "fontSize": 16}),
                html.Td(b.weekday, rowSpan=4, style={**QR_CELL, "fontSize": 16}),
                html.Td(b.event, style={**QR_CELL, "background": EVENT_BG, "minWidth": 160}),
                *top,
                html.Td(free, rowSpan=4, style={**QR_CELL, "textAlign": "left", "verticalAlign": "top",
                                                "minWidth": 140}),
                html.Td(b.free_rooms, rowSpan=4, style={**QR_CELL, "textAlign": "left", "verticalAlign": "top",
                                                        "fontSize": 12, "fontWeight": 400, "minWidth": 120}),
            ]),
            html.Tr([html.Td(b.span, style={**QR_CELL, "background": EVENT_BG})]),
            html.Tr([html.Td(quickref.TIME_TEXT.replace("　", " "), rowSpan=2,
                             style={**QR_CELL, "background": EVENT_BG, "fontSize": 11, "fontWeight": 400}),
                     *bottom]),
            html.Tr([]),
        ]
    legend = dmc.Group([dmc.Text("色の見方:", size="xs", c="dimmed")] + [
        dmc.Badge(label, radius="sm", variant="outline", color="gray", style={"background": "#" + color, "color": "#333"})
        for label, color in quickref.legend(c)] + [
        info_tip("薄い色のマスは、午前のみ(※が赤字)か午後のみ(※が紫字)")], gap=6, mt="xs")
    outside = [r for r in rows if r["slot_id"] not in c.slots]
    stale = alert("開催枠から外れた割り当てがあります(早見表には出ません):" + "、".join(
        f"(開催枠なし){r['slot_id'][5:7].lstrip('0')}/{r['slot_id'][8:10].lstrip('0')} "
        f"{PERIOD_LABEL.get(r['slot_id'][11:], r['slot_id'][11:])} {c.course_name(r['course_id'])}"
        for r in outside) + "。保存すると残ります。開催枠を戻すか、案を作り直してください。", "warning") if outside else None
    return html.Div([
        stale,
        html.Div(html.Table(body, style={"borderCollapse": "collapse"}), style={"overflowX": "auto"}),
        legend,
    ])


def qr_modal():
    """早見表のマスを直す小さい画面。"""
    return dmc.Modal(id="qr-modal", title="授業を直す", centered=True, radius="md", children=[
        dcc.Store(id="qr-target"),
        dmc.Stack([
            dmc.Text(id="qr-day", fw=600, size="sm"),
            dmc.SegmentedControl(id="qr-period", data=[], fullWidth=True),
            dmc.Select(id="qr-teacher", label="講師", data=[], searchable=True, size="sm",
                       comboboxProps={"withinPortal": True}),
            dmc.Select(id="qr-course", label="体験授業", data=[], searchable=True, size="sm",
                       comboboxProps={"withinPortal": True}),
            dmc.Select(id="qr-room", label="教室", data=[], searchable=True, size="sm",
                       comboboxProps={"withinPortal": True}),
            dmc.Text(id="qr-error", c="orange", size="sm"),
            dmc.Group([
                dmc.Button("このマスを消す", id="qr-delete", variant="outline", color="red", size="sm"),
                dmc.Button("やめる", id="qr-cancel", variant="default", size="sm"),
                dmc.Button("反映する", id="qr-apply", size="sm"),
            ], justify="flex-end", gap="xs", mt="sm"),
        ], gap="xs"),
    ])


PERIOD_DATA = {"AM": "午前", "PM": "午後", "BOTH": "午前・午後"}


def day_periods(c, day) -> list[str]:
    return [p for p in ("AM", "PM") if slot_id_of(day, p) in c.slots]


def period_data(c, day) -> list[dict]:
    ps = day_periods(c, day)
    keys = ps + (["BOTH"] if len(ps) == 2 else [])
    return [{"label": PERIOD_DATA[k], "value": k} for k in keys]


def teacher_data(c, day, rows, mine=(), current=None) -> list[dict]:
    """その日に対応可能な講師(午前だけ・午後だけなら印を付ける)。空いている講師を先に、
    ほかのマスに入っている講師は「(授業あり)」を付けて後ろに。今のマスの講師も入れる。"""
    ps = day_periods(c, day)
    busy = {r["teacher_id"] for r in rows or [] if r["assignment_id"] not in set(mine)
            and r["slot_id"] in c.slots and c.slots[r["slot_id"]].day == day}
    marks = {}
    for t, sid in c.availability:
        slot = c.slots.get(sid)
        if slot and slot.day == day and t in c.teachers and c.teachers[t].active:
            marks.setdefault(t, set()).add(slot.period)
    out = []
    for t in sorted(set(marks) | ({current} if current else set()), key=lambda t: (t in busy, c.teacher_name(t))):
        got = marks.get(t, set())
        mark = "" if len(got) == len(ps) else "(対応不可)" if not got else f"({PERIOD_LABEL[next(iter(got))]}のみ)"
        out.append({"label": c.teacher_name(t) + mark + ("(授業あり)" if t in busy else ""), "value": t})
    return out


@app.callback(Output("qr-modal", "opened"), Output("qr-target", "data"), Output("qr-day", "children"),
              Output("qr-period", "data"), Output("qr-period", "value"), Output("qr-teacher", "data"),
              Output("qr-teacher", "value"), Output("qr-course", "value"), Output("qr-room", "value"),
              Output("qr-delete", "display"), Output("qr-error", "children"),
              Input({"type": "qr-cell", "day": ALL, "i": ALL}, "n_clicks"),
              Input({"type": "qr-free", "day": ALL, "t": ALL}, "n_clicks"),
              State("plan-rows", "data"), State("plan-locked", "data"), *MONTH_STATE, prevent_initial_call=True)
def open_cell(_cells, _free, rows, locked, year, month):
    trig = ctx.triggered_id
    if not trig or locked or not (ctx.triggered and ctx.triggered[0]["value"]):
        raise PreventUpdate
    c = repo.load(month_key(year, month)).ctx
    day = date.fromisoformat(trig["day"])
    label = f"{day.month}/{day.day}({WEEKDAYS[day.weekday()]}) {c.event_name(day) or ''}"
    periods = period_data(c, day)
    default_period = periods[-1]["value"] if periods else None
    if trig["type"] == "qr-free":
        return (True, {"day": trig["day"], "ids": []}, label, periods, default_period,
                teacher_data(c, day, rows, (), trig["t"]), trig["t"], None, None, "none", "")
    _, blocks = quickref.layout(rows_to_assignments(rows), c)
    block = next((b for b in blocks if b.day == day), None)
    cell = block.cells[trig["i"]] if block and trig["i"] < len(block.cells) else None
    if cell is None:
        return (True, {"day": trig["day"], "ids": []}, label, periods, default_period,
                teacher_data(c, day, rows), None, None, None, "none", "")
    period = "BOTH" if cell.periods == {"AM", "PM"} else next(iter(cell.periods))
    return (True, {"day": trig["day"], "ids": sorted(cell.ids)}, label, periods, period,
            teacher_data(c, day, rows, cell.ids, cell.teacher_id), cell.teacher_id, cell.course_id, cell.room_id, "block", "")


@app.callback(Output("qr-course", "data"), Output("qr-room", "data"),
              Input("qr-teacher", "value"), Input("qr-course", "value"), Input("qr-period", "value"),
              State("qr-target", "data"), State("plan-rows", "data"), *MONTH_STATE, prevent_initial_call=True)
def cell_options(teacher, course, period, target, rows, year, month):
    """講師が担当できる授業、その時間帯に空いていてソフトのそろった教室だけを出す。"""
    if not target:
        raise PreventUpdate
    c = repo.load(month_key(year, month)).ctx
    day = date.fromisoformat(target["day"])
    can = c.teacher_courses.get(teacher, set()) if teacher else set(c.courses)
    courses = sorted({x for x in can if x in c.courses} | ({course} if course else set()), key=c.course_name)
    course_data = [{"label": c.course_name(x).replace("\n", " "), "value": x} for x in courses]
    periods = ["AM", "PM"] if period == "BOTH" else [period] if period else []
    slots = [slot_id_of(day, p) for p in periods if slot_id_of(day, p) in c.slots]
    mine = set(target.get("ids") or [])
    taken = {(r["slot_id"], r["room_id"]) for r in rows or [] if r["assignment_id"] not in mine}
    rank = {"main": 0, "backup": 1}
    options = []
    for r in c.rooms:
        if any((s, r) in taken or (r, s) in c.room_blocks for s in slots):
            continue
        if course and rules.missing_software(c, r, course, day):
            continue
        pr = c.room_priority(course, r, day) if course else None
        options.append(((rank.get(pr, 2), c.room_name(r)),
                        {"label": c.room_name(r) + (f"({PRIORITY_LABEL[pr]})" if pr else ""), "value": r}))
    return course_data, [o for _, o in sorted(options, key=lambda x: x[0])]


@app.callback(Output("plan-rows", "data"), Output("qr-modal", "opened", allow_duplicate=True),
              Output("qr-error", "children", allow_duplicate=True), Output("dirty", "data", allow_duplicate=True),
              Input("qr-apply", "n_clicks"), Input("qr-delete", "n_clicks"), Input("qr-cancel", "n_clicks"),
              State("qr-target", "data"), State("qr-period", "value"), State("qr-teacher", "value"),
              State("qr-course", "value"), State("qr-room", "value"), State("plan-rows", "data"),
              *MONTH_STATE, prevent_initial_call=True)
def apply_cell(_apply, _delete, _cancel, target, period, teacher, course, room, rows, year, month):
    trig = ctx.triggered_id
    if not target or not (ctx.triggered and ctx.triggered[0]["value"]):
        raise PreventUpdate
    if trig == "qr-cancel":
        return dash.no_update, False, "", dash.no_update
    mine = set(target.get("ids") or [])
    kept = [r for r in rows or [] if r["assignment_id"] not in mine]
    if trig == "qr-delete":
        return kept, False, "", True
    if not (period and teacher and course and room):
        return dash.no_update, True, "時間帯・講師・体験授業・教室をすべて選んでください。", dash.no_update
    c = repo.load(month_key(year, month)).ctx
    day = date.fromisoformat(target["day"])
    old = {r["slot_id"]: r["assignment_id"] for r in rows or [] if r["assignment_id"] in mine}
    new_rows = []
    for p in (["AM", "PM"] if period == "BOTH" else [period]):
        sid = slot_id_of(day, p)
        if sid not in c.slots:
            return dash.no_update, True, f"{PERIOD_LABEL[p]}は開催枠ではありません。", dash.no_update
        if any(r["slot_id"] == sid and r["room_id"] == room for r in kept):
            return dash.no_update, True, f"{PERIOD_LABEL[p]}の{c.room_name(room)}教室は、ほかの授業が使っています。", \
                dash.no_update
        if any(r["slot_id"] == sid and r["teacher_id"] == teacher for r in kept):
            return dash.no_update, True, f"{c.teacher_name(teacher)}は{PERIOD_LABEL[p]}にほかの授業があります。", \
                dash.no_update
        new_rows.append({"assignment_id": old.get(sid) or f"new_{new_id()}", "slot_id": sid,
                         "course_id": course, "teacher_id": teacher, "room_id": room})
    return kept + new_rows, False, "", True


@app.callback(Output("qr-grid", "children"), Input("plan-rows", "data"), State("plan-locked", "data"),
              *MONTH_STATE, prevent_initial_call=True)
def redraw_grid(rows, locked, year, month):
    return quickref_grid(rows or [], repo.load(month_key(year, month)).ctx, bool(locked))


@app.callback(*NOTICE, Input("plan-create", "n_clicks"), *MONTH_STATE, prevent_initial_call=True)
@action
def create_plan(_, year, month):
    n = manager.create_plan(repo, month_key(year, month))
    if n == 0:
        return done("割り当てられる組み合わせがありませんでした。対応可能日・教室のソフト・使えない教室を"
                    "確認してください。", "warning")
    return done(f"{n}件の割り当て案を作りました。内容を確認し、必要なら直してから確定してください。")


@app.callback(*NOTICE, Input("plan-save", "n_clicks"), State("plan-rows", "data"),
              State("plan-change-reason", "value"), *MONTH_STATE, prevent_initial_call=True)
@action
def save_plan(_, rows, reason, year, month):
    n = manager.save_edits(repo, month_key(year, month), rows or [], (reason or "").strip())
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
        dmc.TextInput(id="msg-sender", placeholder="差出人の名前(例:竹内)", size="sm", w=220),
        button("連絡文の下書きを作る", "msg-create", primary=True),
        button("送信が済んだら「連絡済」にする", "msg-sent",
               disabled=not bundle.messages or bundle.status == "contacted"),
    ], gap="sm", mb="md")
    if not bundle.messages:
        return html.Div([controls, alert("まだ下書きがありません。", "info")])

    problems = messages.verify_messages(bundle.messages, bundle.assignments, c)
    check = alert("確定した割り当てと連絡文の照合:食い違い 0件", "success") if not problems else \
        alert("確定した割り当てと連絡文に食い違いがあります。下書きを作り直してください。", "danger", problems)
    order = {"notice": 0, "addition": 1, "unplaced": 2, "declined": 3}
    items = []
    for i, m in enumerate(sorted(bundle.messages, key=lambda m: (order.get(m.kind, 9), c.teacher_name(m.teacher_id or "")))):
        to = "HP業者" if m.kind == "hp" else c.teacher_name(m.teacher_id)
        items.append(dmc.AccordionItem([
            dmc.AccordionControl(dmc.Group([
                dmc.Text(f"{to} 宛て", fw=500, size="sm"),
                dmc.Badge(messages.KIND_LABEL.get(m.kind, m.kind), variant="light", color="gray", radius="sm"),
                dmc.Badge("送信済み", variant="light", color="green", radius="sm") if m.status == "sent" else None,
                dmc.Badge("見本(未確定)", variant="light", color="orange", radius="sm") if m.status == "preview" else None,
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
        dmc.Group([dmc.Text("本文をコピーして、ふだんのメールで送る", size="sm", c="dimmed"),
                   info_tip("右上のアイコンで本文をコピーし、ふだんのメールに貼り付けて送ってください。送信は先生が行います。")],
                  gap=4, mb="xs"),
        dmc.Accordion(items, multiple=True, variant="separated", radius="md"),
    ])


@app.callback(*NOTICE, Input("msg-create", "n_clicks"), State("msg-sender", "value"),
              *MONTH_STATE, prevent_initial_call=True)
@action
def create_messages(_, sender, year, month):
    problems = manager.create_messages(repo, month_key(year, month), (sender or "").strip())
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
    ("course_conflict", "同時に入れない授業", "同じ時間(同じ枠)に入れない授業の組(例:デジタルアニメとデジタルイラスト)。"
     "案を作るときに避け、保存のときにも確かめます。",
     [("course_id", "体験授業", "ref:course", True), ("other_course_id", "同時に入れない授業", "ref:course", True)]),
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
    ("room", "教室", "教室シートから取り込みます。「使う」が「いいえ」の教室は割り当てに使いません(いつも使えない教室)。"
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
        if table in ("course", "teacher", "room"):
            data = masters.ordered(data)
        else:
            data.sort(key=lambda r: str(names.get(first_kind[4:], {}).get(r[first_field], r[first_field]) or ""))
        tabs.append(dmc.TabsTab(f"{label}({len(data)})", value=table,
                                rightSection=None if not editable else dmc.Badge("編集", size="xs", variant="light")))
        panels.append(dmc.TabsPanel(html.Div([
            dmc.Group([dmc.Text(label, size="sm", fw=500), info_tip(hint)], gap=4, my="sm"),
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
    old_tables = html.Div([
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
    return html.Div([
        dmc.Group([ui_masters.restore_button()], justify="flex-end"),
        dmc.Tabs([
            dmc.TabsList([dmc.TabsTab("授業", value="course"), dmc.TabsTab("今までの表", value="tables")]),
            dmc.TabsPanel(ui_masters.course_list(repo, bundle), value="course"),
            dmc.TabsPanel(old_tables, value="tables", pt="md"),
        ], id="master-view", value="course", persistence=True, persistence_type="session"),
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


def keep_hidden_columns(table: str, rows: list[dict]) -> list[dict]:
    """画面に出していない列(教室の only_listed など)は、保存しても今の値のままにする。"""
    id_col = ID_COLUMN.get(table)
    if not id_col:
        return rows
    shown = {field for field, *_ in MASTER_SPEC[table]}
    old = {r[id_col]: {k: v for k, v in r.items() if k not in shown} for r in repo.read(table)}
    return [{**old.get(row[id_col], {}), **row} for row in rows]


@app.callback(*NOTICE, Input({"type": "master-save", "name": ALL}, "n_clicks"),
              State({"type": "master", "name": ALL}, "data"), State({"type": "master", "name": ALL}, "id"),
              prevent_initial_call=True)
@action
def save_master(_, all_data, ids):
    table = ctx.triggered_id["name"]
    data = next(d for d, i in zip(all_data, ids) if i["name"] == table)
    rows = keep_hidden_columns(table, parse_master_rows(table, data))
    label = next(lbl for name, lbl, _, _ in MASTERS if name == table)
    masters.backup(repo, f"表「{label}」を直す前")
    repo.replace(table, rows)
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
    masters.backup(repo, "デモデータを入れる前")
    sample_data.seed_masters(repo)
    masters.backup(repo, "デモデータを入れたとき", initial=True)
    sample_data.seed_month(repo, mk)
    repo.save_assignments(mk, [])
    repo.save_messages(mk, [])
    repo.set_status(mk, "preparing")
    return done("デモデータを入れました。「① 準備」→「② 割り当て案」の順に試せます。")


# ================================================================ 設定

SETTING_LABELS = [
    ("creator_day_max", "クリエイターの授業を1日に入れる上限",
     "その日に優先する系統がクリエイターでないときだけ。0 にすると上限なし"),
    ("reserve_rooms", "3月に各枠で残す空き教室の数", ""),
    ("stale_days", "ソフト情報の確認日が古いとみなす日数", "これより古い情報を使うと警告を出します"),
]


def settings_tab(bundle):
    s = bundle.ctx.settings
    default = Settings()

    def label_of(key, label, hint):
        changed = getattr(s, key) != getattr(default, key)
        texts = [dmc.Group([dmc.Text(label, size="sm"), info_tip(hint) if hint else None,
                            dmc.Badge(f"変更済み(初期値 {getattr(default, key)})", color="orange", variant="light",
                                      size="sm") if changed else None], gap="xs")]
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
        dmc.Group([dmc.Text("差し込み:" + " ".join(messages.FIELDS), size="xs", c="dimmed"),
                   info_tip(" / ".join(f"{k} = {v}" for k, v in messages.FIELDS.items())
                            + "。{日程} は必ず1回入れてください(確定した割り当てと照合します)。")], gap=4),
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
        dmc.Text("消す前に「CSVで保存」で控えを取る", size="xs", c="dimmed", mb="sm"),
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
