"""マスターの画面。「授業」「講師」「教室」「優先度」の一覧と、1つ分をまとめて直す画面。「前の状態に戻す」もここ。

4つとも作りは同じ:一覧の名前を押す → 1枚の画面が開く → 保存。違うところだけを EDITORS に書く。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

import dash
import dash_mantine_components as dmc
from dash import ALL, Input, Output, State, ctx, dcc, html
from dash.exceptions import PreventUpdate

from scheduler import masters
from scheduler.data_access import Repo
from ui_icons import info_tip

log = logging.getLogger("ui_masters")
PORTAL = {"withinPortal": True}
# 値を value 以外の名前で持つ欄
PROPS = {"key": "checked", "active": "checked", "usable": "checked", "confirm": "checked",
         "dates": "data", "items": "data", "confirmed": "children"}


@dataclass
class Editor:
    word: str  # 画面に出す呼び名
    fields: list[str]
    empty: dict
    detail: Callable
    save: Callable
    delete: Callable
    picks: dict[str, str] = field(default_factory=dict)  # 選ぶ欄 -> 選択肢のマスター
    delete_note: str = ""


EDITORS = {
    "course": Editor("授業", ["name", "genre_id", "capacity", "teachers", "main", "backup", "software", "conflicts",
                            "key", "substitute", "note"],
                     masters.EMPTY_COURSE, masters.course_detail, masters.save_course, masters.delete_course,
                     {"genre_id": "genre", "teachers": "teacher", "main": "room", "backup": "room",
                      "software": "software", "conflicts": "course", "substitute": "course"}),
    "teacher": Editor("講師", ["name", "active", "email", "courses"],
                      masters.EMPTY_TEACHER, masters.teacher_detail, masters.save_teacher, masters.delete_teacher,
                      {"courses": "course"}),
    "room": Editor("教室", ["name", "usable", "software", "new_software", "dates", "confirm", "confirmed",
                          "alternatives", "alt_until", "alt_note"],
                   masters.EMPTY_ROOM, masters.room_detail, masters.save_room, masters.delete_room,
                   {"software": "software", "alternatives": "room"},
                   "この教室を「優先」「予備」にしている授業からも外れます。"),
    "genre": Editor("系統", ["name", "items"],
                    masters.EMPTY_GENRE, masters.genre_detail, masters.save_genre, masters.delete_genre),
}


def _label(text, tip):
    return dmc.Group([text, info_tip(tip)], gap=4)


# ---------------------------------------------------------------- 一覧

def _list(kind: str, heads: tuple[str, ...], rows: list[list], tip: str | None = None):
    """rows の1つ目は (ID, 名前)。最後は印(文字の一覧)。"""
    word = EDITORS[kind].word
    body = [dmc.TableTr([
        dmc.TableTd(dmc.Button(name, id={"type": f"{kind}-open", "id": rid}, variant="subtle", size="compact-sm",
                               styles={"label": {"whiteSpace": "normal", "textAlign": "left"}},
                               style={"height": "auto"})),
        *[dmc.TableTd(x) for x in cells],
        dmc.TableTd(dmc.Group([dmc.Badge(m, color="orange", variant="light", radius="sm") for m in marks], gap=4)),
    ]) for (rid, name), *cells, marks in rows]
    return html.Div([
        dmc.Group([
            dmc.Group([dmc.Text(f"{len(rows)}件。名前を押すと直せます", size="sm", c="dimmed"),
                       info_tip(tip) if tip else None], gap=4),
            dmc.Button(f"{word}を追加", id={"type": f"{kind}-open", "id": ""}, size="sm", radius="md"),
        ], justify="space-between", my="sm"),
        dmc.Table([dmc.TableThead(dmc.TableTr([dmc.TableTh(t) for t in (*heads, "")])), dmc.TableTbody(body)],
                  highlightOnHover=True, verticalSpacing="xs"),
    ])


def course_list(repo: Repo, bundle):
    c = bundle.ctx
    day = datetime.strptime(bundle.month + "-01", "%Y-%m-%d").date()
    rows = []
    for r in masters.ordered(repo.read("course")):
        cid = r["course_id"]
        people = sorted((t for t, cs in c.teacher_courses.items() if cid in cs and t in c.teachers and c.teachers[t].active),
                        key=lambda t: (c.teacher_rank.get((cid, t), 999), c.teacher_name(t)))
        rooms = sorted(c.course_rooms.get(cid, {}), key=lambda x: c.course_room_order.get((cid, x), 999))
        rows.append([(cid, r["name"]), c.genre_name(r["genre_id"]) if r["genre_id"] in c.genres else "—",
                     "、".join(c.teacher_name(t) for t in people) or "—",
                     "、".join(c.room_name(x) for x in rooms) or "決めていない", masters.course_problems(c, cid, day)])
    return _list("course", ("体験授業", "系統", "講師(優先順)", "教室(優先順)"), rows)


def teacher_list(repo: Repo, bundle):
    c = bundle.ctx
    names = [(r["course_id"], r["name"]) for r in masters.ordered(repo.read("course"))]
    rows = []
    for r in masters.ordered(repo.read("teacher")):
        mine = c.teacher_courses.get(r["teacher_id"], set())
        active = r["active"] is not False
        marks = ["在籍していない"] if not active else [] if mine else ["担当の授業がない"]
        rows.append([(r["teacher_id"], r["name"]), "、".join(n for i, n in names if i in mine) or "—",
                     "登録済み" if r["email"] else "—", marks])
    return _list("teacher", ("講師", "担当の授業", "メールアドレス"), rows)


def room_list(repo: Repo, bundle):
    c = bundle.ctx
    soft: dict[str, set[str]] = {}
    for rs in c.room_software:
        soft.setdefault(rs.room_id, set()).add(c.software.get(rs.software_id, rs.software_id))
    alts: dict[str, list[str]] = {}
    for a in c.room_alternatives:
        until = f"({a.valid_until.month}/{a.valid_until.day}まで)" if a.valid_until else ""
        alts.setdefault(a.room_id, []).append(c.room_name(a.alt_room_id) + until)
    rows = [[(r["room_id"], r["name"]), "、".join(sorted(soft.get(r["room_id"], ()))) or "—",
             "、".join(alts.get(r["room_id"], ())) or "—", ["いつも使わない"] if r["usable"] is False else []]
            for r in masters.ordered(repo.read("room"))]
    return _list("room", ("教室", "入っているソフト", "代わりの教室"), rows)


def genre_list(repo: Repo, bundle):
    c = bundle.ctx
    rows = []
    for g in sorted(repo.read("genre"), key=lambda r: r["name"]):
        gid = g["genre_id"]
        items = masters.genre_detail(repo, gid)["items"]
        line = ""
        for i, x in enumerate(items):
            line += ("" if i == 0 else "=" if x["tie"] else " → ") + c.course_name(x["id"]) \
                + ("★" if x["id"] in c.key_courses else "")
        left = [i for i in c.courses if c.genre_of(i) == gid and i not in {x["id"] for x in items}]
        rows.append([(gid, g["name"]), line or "—", [f"順位なし {len(left)}件"] if left else []])
    return _list("genre", ("系統", "授業(優先する順)"), rows,
                 "左の授業ほど先に入れます。「=」は同じ順位、★は重点授業(「授業」の画面で決めます)。"
                 "順位のない授業は、その系統の最後になります。")


def tabs(repo: Repo, bundle):
    lists = [("course", "授業", course_list), ("teacher", "講師", teacher_list), ("room", "教室", room_list),
             ("genre", "優先度", genre_list)]
    return dmc.Tabs([dmc.TabsList([dmc.TabsTab(label, value=k) for k, label, _ in lists])]
                    + [dmc.TabsPanel(make(repo, bundle), value=k) for k, _, make in lists],
                    # 保存して画面を読み直しても、開いていたタブに戻る
                    id="master-view", value="course", persistence=True, persistence_type="session")


# ---------------------------------------------------------------- 直す画面

def _modal(kind: str, *children):
    e = EDITORS[kind]
    return dmc.Modal(id=f"{kind}-modal", title=e.word, size="lg", radius="md", closeOnClickOutside=False, children=[
        dcc.Store(id=f"{kind}-id"),
        dmc.Stack([
            *children,
            html.Div(id=f"{kind}-error", role="alert"),
            dmc.Group([
                html.Div(dcc.ConfirmDialogProvider(
                    dmc.Button(f"この{e.word}を消す", variant="outline", color="red", size="sm"), id=f"{kind}-delete",
                    message=f"この{e.word}を消します。{e.delete_note}「前の状態に戻す」で戻せます。よろしいですか?"),
                    id=f"{kind}-delete-box"),
                dmc.Group([dmc.Button("やめる", id=f"{kind}-cancel", variant="default", size="sm"),
                           dmc.Button("保存", id=f"{kind}-save", size="sm")], gap="xs"),
            ], justify="space-between"),
        ], gap="sm"),
    ])


def _text(kind, name, label, **kw):
    return dmc.TextInput(id=f"{kind}-{name}", label=label, size="sm", **kw)


def _multi(kind, name, label, tip):
    return dmc.MultiSelect(id=f"{kind}-{name}", label=_label(label, tip), data=[], value=[], searchable=True,
                           clearable=True, size="sm", nothingFoundMessage="見つかりません", comboboxProps=PORTAL)


def _select(id_, label, **kw):
    return dmc.Select(id=id_, label=label, data=[], searchable=True, clearable=True, size="sm", comboboxProps=PORTAL,
                      nothingFoundMessage="見つかりません", **kw)


def _date(id_, label, value="", **kw):
    return dmc.TextInput(id=id_, label=label, value=value, placeholder="2027-02-28", size="sm", **kw)


def course_modal():
    return _modal(
        "course",
        _text("course", "name", "体験授業名", required=True),
        dmc.Group([_select("course-genre_id", "系統"),
                   dmc.NumberInput(id="course-capacity", label="定員目安", min=0, allowDecimal=False, size="sm")], grow=True),
        _multi("course", "teachers", "担当の講師", "先に選んだ講師ほど優先します。順番を変えるときは、外して選び直します。"),
        dmc.Group([
            _multi("course", "main", "優先する教室", "先に選んだ教室から使います。教室を1つでも選ぶと、選んだ教室だけに入ります。"
                                               "どこも選ばなければ、ソフトがそろう教室に入ります。"),
            _multi("course", "backup", "予備の教室", "優先する教室が空いていないときに使います。"),
        ], grow=True, align="flex-start"),
        _multi("course", "software", "必要なソフト", "ここで選んだソフトが全部入っている教室にだけ入ります。"),
        _multi("course", "conflicts", "同時に入れない授業", "同じ時間には、この授業と一緒に開きません。"),
        dmc.Group([
            dmc.Switch(id="course-key", size="sm", mt=24, label=_label(
                "重点授業", "2週続けて空けないように、前に開いてから1週間たつと先に入れます。")),
            _select("course-substitute", _label("入れられないときの代わりの授業", "重点授業のときだけ使います。")),
        ], grow=True, align="flex-start"),
        dmc.Textarea(id="course-note", label="備考・準備事項", autosize=True, minRows=2, size="sm"),
    )


def teacher_modal():
    return _modal(
        "teacher",
        _text("teacher", "name", "名前", required=True),
        _text("teacher", "email", _label("メールアドレス", "フォームの回答がどの講師のものかを見分けるのに使います。")),
        _multi("teacher", "courses", "担当できる授業", "新しく選んだ授業では、優先順のいちばん下に入ります。"
                                                 "順番は「授業」の画面で変えられます。"),
        dmc.Switch(id="teacher-active", size="sm",
                   label=_label("在籍中", "外すと、どの月の割り当てにも入りません。")),
    )


def room_modal():
    return _modal(
        "room",
        _text("room", "name", "教室名", required=True),
        dmc.Switch(id="room-usable", size="sm",
                   label=_label("使う", "外すと、どの月の割り当てにも使いません(「① 準備」の「いつも使わない教室」と同じです)。")),
        _multi("room", "software", "入っているソフト", "授業に必要なソフトが全部入っている教室にだけ、その授業が入ります。"),
        _text("room", "new_software", "一覧にないソフトを足す", placeholder="例:Blender、Unity"),
        dcc.Store(id="room-dates"),
        dmc.Accordion(dmc.AccordionItem([
            dmc.AccordionControl("ソフトの使える期間(入れ替えの予定があるときだけ)"),
            dmc.AccordionPanel(html.Div(id="room-periods")),
        ], value="periods"), variant="contained", radius="md"),
        dmc.Group([dmc.Checkbox(id="room-confirm", label="入っているソフトを今日確認した", size="sm"),
                   dmc.Text(id="room-confirmed", size="xs", c="dimmed")], gap="md"),
        dmc.Divider(),
        _multi("room", "alternatives", "代わりの教室", "工事などで使えないとき、この教室の授業を入れてよい教室です。"
                                                  "ここに選んだ教室は、代わりとしてだけ使います。"),
        dmc.Group([_date("room-alt_until", "代わりに使う期限"), _text("room", "alt_note", "メモ")], grow=True),
    )


def genre_modal():
    return _modal(
        "genre",
        _text("genre", "name", _label("系統名", "「クリエイター」は1日に入れる数の上限に、名前を使っています。"
                                             "名前を変えると、上限と早見表の色が変わります。")),
        dmc.Text("授業(上ほど先に入れます)", size="sm", fw=500),
        dcc.Store(id="genre-items"),
        html.Div(id="genre-rows"),
        _select("genre-add", "授業を足す", placeholder="選ぶと、いちばん下に入ります"),
    )


def restore_modal():
    return dmc.Modal(id="restore-modal", title="マスターを前の状態に戻す", centered=True, radius="md", children=[
        dmc.Stack([
            dmc.Text("授業・講師・教室・優先度の設定だけを戻します。割り当てと、作った案は変わりません。", size="sm"),
            dmc.RadioGroup(id="restore-pick", children=[], size="sm"),
            html.Div(id="restore-error", role="alert"),
            dmc.Group([dmc.Button("やめる", id="restore-cancel", variant="default", size="sm"),
                       dmc.Button("この状態に戻す", id="restore-ok", size="sm")], justify="flex-end", gap="xs"),
        ], gap="md"),
    ])


def modals():
    return [course_modal(), teacher_modal(), room_modal(), genre_modal(), restore_modal()]


def restore_button():
    return dmc.Button("前の状態に戻す", id={"type": "restore-open", "i": 0}, variant="default", size="sm", radius="md")


def backup_label(b: dict) -> str:
    at = datetime.fromisoformat(b["saved_at"])
    when = f"{at.month}/{at.day} {at:%H:%M}"
    return f"最初の状態({when})" if b["initial"] else f"{when} {b['label']}"


def options(repo: Repo, table: str, skip: str | None = None) -> list[dict]:
    rows = repo.read(table)
    rows = masters.ordered(rows) if table in ("course", "teacher", "room") else sorted(rows, key=lambda r: r["name"])
    off = {"teacher": lambda r: r["active"] is False, "room": lambda r: r["usable"] is False}.get(table)
    mark = {"teacher": "(在籍していない)", "room": "(いつも使わない)"}.get(table, "")
    return [{"label": r["name"] + (mark if off and off(r) else ""), "value": r[f"{table}_id"]}
            for r in rows if r[f"{table}_id"] != skip]


def period_rows(software: list[str], dates: dict, names: dict[str, str]):
    if not software:
        return dmc.Text("先に、入っているソフトを選んでください。", size="sm", c="dimmed")
    return dmc.Stack([dmc.Group([
        dmc.Text(names.get(s, s), size="sm", w=140),
        *[_date({"type": "room-date", "s": s, "k": k}, label, (dates.get(s) or {}).get(k) or "", w=150)
          for k, label in (("from", "使い始める日"), ("to", "使い終わる日"))],
    ], align="flex-end", gap="sm") for s in software], gap="xs")


def rank_rows(items: list[dict], names: dict[str, str]):
    """優先順の1行ずつ。▲▼ で動かし、× で外す。"""
    if not items:
        return dmc.Text("まだ授業がありません。", size="sm", c="dimmed")
    rows, rank = [], 0
    for i, x in enumerate(items):
        name = names.get(x["id"], "(消えた授業)")
        rank += 0 if x["tie"] else 1

        def move(text, step, label, off=False):
            return dmc.ActionIcon(text, id={"type": "genre-move", "i": i, "d": step}, variant="default", size="md",
                                  disabled=off, **{"aria-label": f"{name}を{label}"})
        rows.append(dmc.Group([
            dmc.Group([dmc.Text(str(rank), size="sm", w=24, ta="right", c="dimmed"), dmc.Text(name, size="sm")], gap="sm"),
            dmc.Group([
                dmc.Checkbox(id={"type": "genre-tie", "i": i}, checked=x["tie"], label="上と同じ順位", size="xs",
                             style={"visibility": "hidden"} if i == 0 else {}),
                move("▲", -1, "上へ", i == 0), move("▼", 1, "下へ", i == len(items) - 1), move("×", 0, "外す"),
            ], gap=6, wrap="nowrap"),
        ], justify="space-between", wrap="nowrap"))
    return dmc.Stack(rows, gap=6)


# ---------------------------------------------------------------- コールバック

def register(app: dash.Dash, repo: Repo, done) -> None:
    for kind in EDITORS:
        _register_editor(app, repo, done, kind)
    _register_room(app)
    _register_genre(app, repo)
    _register_restore(app, repo, done)


def _clicked() -> bool:
    return bool(ctx.triggered and ctx.triggered[0]["value"])


def _problem(exc: Exception):
    if not isinstance(exc, masters.MasterError):
        log.exception("マスターの操作に失敗しました")
    return dmc.Text(str(exc) if isinstance(exc, masters.MasterError) else f"うまくいきませんでした:{exc}",
                    c="red", size="sm")


def _to_screen(name: str, value):
    return "" if name == "capacity" and value is None else value


def _from_screen(values: dict, empty: dict) -> dict:
    """空の欄は None や "" で届くので、決まった形にそろえる。"""
    out = {}
    for k, v in values.items():
        if k == "capacity":
            out[k] = int(v) if v not in (None, "") else None
        else:
            out[k] = v or (None if empty[k] is None else type(empty[k])())
    return out


def _register_editor(app, repo, done, kind) -> None:
    e = EDITORS[kind]
    ids = [(f"{kind}-{f}", PROPS.get(f, "value")) for f in e.fields]

    @app.callback(
        Output(f"{kind}-modal", "opened"), Output(f"{kind}-id", "data"), Output(f"{kind}-error", "children"),
        Output(f"{kind}-delete-box", "style"),
        *[Output(i, p) for i, p in ids], *[Output(f"{kind}-{f}", "data") for f in e.picks],
        *([Output("genre-add", "data")] if kind == "genre" else []),
        Input({"type": f"{kind}-open", "id": ALL}, "n_clicks"), prevent_initial_call=True)
    def open_editor(_):
        if not _clicked():  # 一覧を描き直したときにも呼ばれる
            raise PreventUpdate
        rid = ctx.triggered_id["id"] or None
        d = e.detail(repo, rid) if rid else e.empty
        lists = {t: options(repo, t, rid) for t in {*e.picks.values(), *(["course"] if kind == "genre" else [])}}
        return (True, rid, None, {} if rid else {"visibility": "hidden"}, *[_to_screen(f, d[f]) for f in e.fields],
                *[lists[t] for t in e.picks.values()], *([lists["course"]] if kind == "genre" else []))

    @app.callback(
        Output(f"{kind}-modal", "opened", allow_duplicate=True),
        Output(f"{kind}-error", "children", allow_duplicate=True),
        Output("notice", "children", allow_duplicate=True), Output("refresh", "data", allow_duplicate=True),
        Input(f"{kind}-save", "n_clicks"), Input(f"{kind}-cancel", "n_clicks"), Input(f"{kind}-delete", "submit_n_clicks"),
        State(f"{kind}-id", "data"), *[State(i, p) for i, p in ids], prevent_initial_call=True)
    def close_editor(_save, _cancel, _delete, rid, *values):
        if not _clicked():
            raise PreventUpdate
        if ctx.triggered_id == f"{kind}-cancel":
            return False, None, dash.no_update, dash.no_update
        try:
            if ctx.triggered_id == f"{kind}-delete":
                return False, None, *done(f"「{e.delete(repo, rid)}」を消しました。")
            new = _from_screen(dict(zip(e.fields, values)), e.empty)
            e.save(repo, rid, new)
            return False, None, *done(f"「{new['name'].strip()}」を保存しました。次に案を作るときから使います。")
        except Exception as exc:  # 入力した内容が消えないよう、画面は閉じない
            return True, _problem(exc), dash.no_update, dash.no_update


def _register_room(app) -> None:
    @app.callback(Output("room-periods", "children"), Input("room-software", "value"),
                  State("room-dates", "data"), State("room-software", "data"), prevent_initial_call=True)
    def show_periods(software, dates, choices):
        return period_rows(software or [], dates or {}, {o["value"]: o["label"] for o in choices or []})

    @app.callback(Output("room-dates", "data", allow_duplicate=True),
                  Input({"type": "room-date", "s": ALL, "k": ALL}, "value"),
                  State({"type": "room-date", "s": ALL, "k": ALL}, "id"), State("room-dates", "data"),
                  prevent_initial_call=True)
    def keep_periods(values, ids, dates):
        new = {s: dict(d) for s, d in (dates or {}).items()}
        for v, i in zip(values, ids):
            new.setdefault(i["s"], {"from": "", "to": ""})[i["k"]] = v or ""
        if new == (dates or {}):  # 欄を描き直しただけ
            raise PreventUpdate
        return new


def _register_genre(app, repo) -> None:
    @app.callback(Output("genre-rows", "children"), Input("genre-items", "data"), State("genre-add", "data"),
                  prevent_initial_call=True)
    def show_rows(items, choices):
        return rank_rows(items or [], {o["value"]: o["label"] for o in choices or []})

    @app.callback(Output("genre-items", "data", allow_duplicate=True), Output("genre-add", "value"),
                  Input({"type": "genre-move", "i": ALL, "d": ALL}, "n_clicks"),
                  Input({"type": "genre-tie", "i": ALL}, "checked"), Input("genre-add", "value"),
                  State("genre-items", "data"), prevent_initial_call=True)
    def edit_rows(_moves, ties, add, items):
        items, trig = items or [], ctx.triggered_id
        if trig == "genre-add":
            if not add:
                raise PreventUpdate
            if add in {x["id"] for x in items}:
                return dash.no_update, None
            return [*items, {"id": add, "tie": False}], None
        if isinstance(trig, dict) and trig["type"] == "genre-move" and _clicked():
            return masters.move_item(items, trig["i"], trig["d"]), dash.no_update
        if isinstance(trig, dict) and trig["type"] == "genre-tie" and len(ties) == len(items):
            new = [{**x, "tie": bool(t) and i > 0} for i, (x, t) in enumerate(zip(items, ties))]
            if new != items:
                return new, dash.no_update
        raise PreventUpdate  # 行を描き直しただけ


def _register_restore(app, repo, done) -> None:
    @app.callback(
        Output("restore-modal", "opened"), Output("restore-pick", "children"), Output("restore-pick", "value"),
        Output("restore-error", "children"), Output("restore-ok", "disabled"),
        Input({"type": "restore-open", "i": ALL}, "n_clicks"), prevent_initial_call=True)
    def open_restore(_):
        if not _clicked():
            raise PreventUpdate
        rows = masters.list_backups(repo)
        if not rows:
            return True, dmc.Text("まだ戻せる状態がありません。マスターを直すと、直す前の状態がここに残ります。",
                                  size="sm", c="dimmed"), None, None, True
        radios = dmc.Stack([dmc.Radio(label=backup_label(b), value=b["backup_id"]) for b in rows], gap="xs")
        return True, radios, None, None, False

    @app.callback(
        Output("restore-modal", "opened", allow_duplicate=True), Output("restore-error", "children", allow_duplicate=True),
        Output("notice", "children", allow_duplicate=True), Output("refresh", "data", allow_duplicate=True),
        Input("restore-ok", "n_clicks"), Input("restore-cancel", "n_clicks"), State("restore-pick", "value"),
        prevent_initial_call=True)
    def close_restore(_ok, _cancel, pick):
        if not _clicked():
            raise PreventUpdate
        if ctx.triggered_id == "restore-cancel":
            return False, None, dash.no_update, dash.no_update
        try:
            if not pick:
                raise masters.MasterError("戻したい状態を選んでください")
            hit = masters.restore(repo, pick)
            return False, None, *done(f"マスターを「{backup_label(hit)}」に戻しました。")
        except Exception as exc:
            return True, _problem(exc), dash.no_update, dash.no_update
