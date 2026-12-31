"""マスターの「授業」の一覧と、1つ分をまとめて直す画面。「前の状態に戻す」もここ。"""
from __future__ import annotations

import logging
from datetime import datetime

import dash
import dash_mantine_components as dmc
from dash import ALL, Input, Output, State, ctx, dcc, html
from dash.exceptions import PreventUpdate

from scheduler import masters
from scheduler.data_access import Repo
from ui_icons import info_tip

log = logging.getLogger("ui_masters")
FIELDS = ["name", "genre_id", "capacity", "teachers", "main", "backup", "software", "conflicts", "note"]
PICKS = {"genre_id": "genre", "teachers": "teacher", "main": "room", "backup": "room", "software": "software",
         "conflicts": "course"}  # 選ぶ欄 -> 選択肢のマスター
PORTAL = {"withinPortal": True}


def _label(text, tip):
    return dmc.Group([text, info_tip(tip)], gap=4)


# ---------------------------------------------------------------- 一覧

def course_list(repo: Repo, bundle):
    c = bundle.ctx
    day = datetime.strptime(bundle.month + "-01", "%Y-%m-%d").date()
    rows = []
    for r in masters.ordered(repo.read("course")):
        cid = r["course_id"]
        people = sorted((t for t, cs in c.teacher_courses.items() if cid in cs and t in c.teachers and c.teachers[t].active),
                        key=lambda t: (c.teacher_rank.get((cid, t), 999), c.teacher_name(t)))
        rooms = sorted(c.course_rooms.get(cid, {}), key=lambda x: c.course_room_order.get((cid, x), 999))
        problems = masters.course_problems(c, cid, day)
        rows.append(dmc.TableTr([
            dmc.TableTd(dmc.Button(r["name"], id={"type": "course-open", "id": cid}, variant="subtle", size="compact-sm",
                               styles={"label": {"whiteSpace": "normal", "textAlign": "left"}},
                               style={"height": "auto"})),
            dmc.TableTd(c.genre_name(r["genre_id"]) if r["genre_id"] in c.genres else "—"),
            dmc.TableTd("、".join(c.teacher_name(t) for t in people) or "—"),
            dmc.TableTd("、".join(c.room_name(x) for x in rooms) or "決めていない"),
            dmc.TableTd(dmc.Group([dmc.Badge(p, color="orange", variant="light", radius="sm") for p in problems], gap=4)),
        ]))
    head = dmc.TableThead(dmc.TableTr([dmc.TableTh(t) for t in ("体験授業", "系統", "講師(優先順)", "教室(優先順)", "")]))
    return html.Div([
        dmc.Group([
            dmc.Text(f"{len(rows)}件。名前を押すと直せます", size="sm", c="dimmed"),
            dmc.Button("授業を追加", id={"type": "course-open", "id": ""}, size="sm", radius="md"),
        ], justify="space-between", my="sm"),
        dmc.Table([head, dmc.TableTbody(rows)], highlightOnHover=True, verticalSpacing="xs"),
    ])


# ---------------------------------------------------------------- 直す画面

def course_modal():
    def multi(field, label, **kw):
        return dmc.MultiSelect(id=f"course-{field}", label=label, data=[], value=[], searchable=True, clearable=True,
                               size="sm", nothingFoundMessage="見つかりません", comboboxProps=PORTAL, **kw)

    return dmc.Modal(id="course-modal", title="体験授業", size="lg", radius="md", closeOnClickOutside=False, children=[
        dcc.Store(id="course-id"),
        dmc.Stack([
            dmc.TextInput(id="course-name", label="体験授業名", size="sm", required=True),
            dmc.Group([
                dmc.Select(id="course-genre_id", label="系統", data=[], searchable=True, clearable=True, size="sm",
                           comboboxProps=PORTAL),
                dmc.NumberInput(id="course-capacity", label="定員目安", min=0, allowDecimal=False, size="sm"),
            ], grow=True),
            multi("teachers", _label("担当の講師", "先に選んだ講師ほど優先します。順番を変えるときは、外して選び直します。")),
            dmc.Group([
                multi("main", _label("優先する教室", "先に選んだ教室から使います。教室を1つでも選ぶと、選んだ教室だけに入ります。"
                                     "どこも選ばなければ、ソフトがそろう教室に入ります。")),
                multi("backup", _label("予備の教室", "優先する教室が空いていないときに使います。")),
            ], grow=True, align="flex-start"),
            multi("software", _label("必要なソフト", "ここで選んだソフトが全部入っている教室にだけ入ります。")),
            multi("conflicts", _label("同時に入れない授業", "同じ時間には、この授業と一緒に開きません。")),
            dmc.Textarea(id="course-note", label="備考・準備事項", autosize=True, minRows=2, size="sm"),
            html.Div(id="course-error", role="alert"),
            dmc.Group([
                html.Div(dcc.ConfirmDialogProvider(
                    dmc.Button("この授業を消す", variant="outline", color="red", size="sm"),
                    id="course-delete", message="この授業を消します。「前の状態に戻す」で戻せます。よろしいですか?"),
                    id="course-delete-box"),
                dmc.Group([dmc.Button("やめる", id="course-cancel", variant="default", size="sm"),
                           dmc.Button("保存", id="course-save", size="sm")], gap="xs"),
            ], justify="space-between"),
        ], gap="sm"),
    ])


def restore_modal():
    return dmc.Modal(id="restore-modal", title="マスターを前の状態に戻す", centered=True, radius="md", children=[
        dmc.Stack([
            dmc.Text("授業・講師・教室の設定だけを戻します。割り当てと、作った案は変わりません。", size="sm"),
            dmc.RadioGroup(id="restore-pick", children=[], size="sm"),
            html.Div(id="restore-error", role="alert"),
            dmc.Group([dmc.Button("やめる", id="restore-cancel", variant="default", size="sm"),
                       dmc.Button("この状態に戻す", id="restore-ok", size="sm")], justify="flex-end", gap="xs"),
        ], gap="md"),
    ])


def restore_button():
    return dmc.Button("前の状態に戻す", id={"type": "restore-open", "i": 0}, variant="default", size="sm", radius="md")


def backup_label(b: dict) -> str:
    at = datetime.fromisoformat(b["saved_at"])
    when = f"{at.month}/{at.day} {at:%H:%M}"
    return f"最初の状態({when})" if b["initial"] else f"{when} {b['label']}"


def options(repo: Repo, field: str, skip: str | None = None) -> list[dict]:
    table = PICKS[field]
    rows = repo.read(table)
    rows = masters.ordered(rows) if table in ("course", "teacher", "room") else sorted(rows, key=lambda r: r["name"])
    off = {"teacher": lambda r: r["active"] is False, "room": lambda r: r["usable"] is False}.get(table)
    mark = {"teacher": "(在籍していない)", "room": "(いつも使わない)"}.get(table, "")
    return [{"label": r["name"] + (mark if off and off(r) else ""), "value": r[f"{table}_id"]}
            for r in rows if r[f"{table}_id"] != skip]


# ---------------------------------------------------------------- コールバック

def register(app: dash.Dash, repo: Repo, done) -> None:
    def clicked() -> bool:
        return bool(ctx.triggered and ctx.triggered[0]["value"])

    def problem(exc: Exception):
        if not isinstance(exc, masters.MasterError):
            log.exception("マスターの操作に失敗しました")
        return dmc.Text(str(exc) if isinstance(exc, masters.MasterError) else f"うまくいきませんでした:{exc}",
                        c="red", size="sm")

    @app.callback(
        Output("course-modal", "opened"), Output("course-id", "data"), Output("course-error", "children"),
        Output("course-delete-box", "style"),
        *[Output(f"course-{f}", "value") for f in FIELDS], *[Output(f"course-{f}", "data") for f in PICKS],
        Input({"type": "course-open", "id": ALL}, "n_clicks"), prevent_initial_call=True)
    def open_course(_):
        if not clicked():  # 一覧を描き直したときにも呼ばれる
            raise PreventUpdate
        cid = ctx.triggered_id["id"] or None
        d = masters.course_detail(repo, cid) if cid else masters.EMPTY_COURSE
        values = ["" if f == "capacity" and d[f] is None else d[f] for f in FIELDS]
        return (True, cid, None, {} if cid else {"visibility": "hidden"}, *values,
                *[options(repo, f, cid) for f in PICKS])

    @app.callback(
        Output("course-modal", "opened", allow_duplicate=True), Output("course-error", "children", allow_duplicate=True),
        Output("notice", "children", allow_duplicate=True), Output("refresh", "data", allow_duplicate=True),
        Input("course-save", "n_clicks"), Input("course-cancel", "n_clicks"),
        Input("course-delete", "submit_n_clicks"),
        State("course-id", "data"), *[State(f"course-{f}", "value") for f in FIELDS], prevent_initial_call=True)
    def close_course(_save, _cancel, _delete, cid, *values):
        if not clicked():
            raise PreventUpdate
        if ctx.triggered_id == "course-cancel":
            return False, None, dash.no_update, dash.no_update
        try:
            if ctx.triggered_id == "course-delete":
                return False, None, *done(f"「{masters.delete_course(repo, cid)}」を消しました。")
            new = dict(zip(FIELDS, values))
            for f in ("teachers", "main", "backup", "software", "conflicts"):
                new[f] = new[f] or []
            new["capacity"] = int(new["capacity"]) if new["capacity"] not in (None, "") else None
            new["genre_id"] = new["genre_id"] or None
            masters.save_course(repo, cid, new)
            return False, None, *done(f"「{new['name'].strip()}」を保存しました。次に案を作るときから使います。")
        except Exception as exc:  # 入力した内容が消えないよう、画面は閉じない
            return True, problem(exc), dash.no_update, dash.no_update

    @app.callback(
        Output("restore-modal", "opened"), Output("restore-pick", "children"), Output("restore-pick", "value"),
        Output("restore-error", "children"), Output("restore-ok", "disabled"),
        Input({"type": "restore-open", "i": ALL}, "n_clicks"), prevent_initial_call=True)
    def open_restore(_):
        if not clicked():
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
        if not clicked():
            raise PreventUpdate
        if ctx.triggered_id == "restore-cancel":
            return False, None, dash.no_update, dash.no_update
        try:
            if not pick:
                raise masters.MasterError("戻したい状態を選んでください")
            hit = masters.restore(repo, pick)
            return False, None, *done(f"マスターを「{backup_label(hit)}」に戻しました。")
        except Exception as exc:
            return True, problem(exc), dash.no_update, dash.no_update
