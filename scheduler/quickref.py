"""割り当てを「体験授業早見表」と同じ形の Excel にする。

早見表(広報と共有している Excel)の1か月分のシートと同じ並びにします。
- 3行目: 見出し(イベント名 / 1日最大2つ 選べる体験授業)
- 1日 = 4行のかたまり。B列 日付、C列 曜日、D列 イベント名・時間帯・集合時間
- E列から: 1列に体験授業を2つ(上下)。各授業は「授業名」の行と「講師名 教室」の行
- 午前か午後の片方だけの授業には「※午前のみ」「※午後のみ」を付ける
- 表の右に「その日に空いている講師」の列(先生が名前を見て差し替えられるように)
- 授業のマスは系統(分野)ごとに色分けし、表の下に色の見方を付ける
"""
from __future__ import annotations

import io
from dataclasses import dataclass

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .models import Assignment, Context
from .solver import free_teacher_ids

WEEKDAY = "月火水木金土日"
FONT = "メイリオ"
EVENT_FILL = PatternFill("solid", fgColor="FFA2ECD5")
COURSE_FILL = PatternFill("solid", fgColor="FFFED582")
# 系統(分野)ごとの色。淡い色にして、黒い文字が読めるようにする。決まった名前以外は順に割り当てる
GENRE_COLORS = {"ゲーム": "DDEBF7", "クリエイター": "FCE4EC", "IT": "E2F0D9", "ロボット": "FFE7CC", "esports": "E9E1F5"}
EXTRA_COLORS = ["FFF2CC", "D9F2F2", "EDEDED"]
NO_GENRE_COLOR = "F2F2F2"


def genre_colors(ctx: Context) -> dict[str | None, str]:
    """系統ID -> 色(6桁の16進)。系統なしは灰色。"""
    out: dict[str | None, str] = {None: NO_GENRE_COLOR}
    extra = iter(EXTRA_COLORS * 5)
    for g in sorted(ctx.genres.values(), key=lambda g: g.name):
        out[g.genre_id] = GENRE_COLORS.get(g.name) or next(extra)
    return out
THIN = Side(style="thin")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
TIME_TEXT = "集合時間　10:05／13:15\n授業時間　10:20～11:50\n授業時間　13:30～15:00"
PER_COLUMN = 2  # 1列に上下2つ
MIN_COLUMNS = 5  # 早見表は E〜I の5列


@dataclass
class Cell:
    """早見表の授業の1マス(上下2行)。同じ日・授業・講師・教室の午前と午後は1マスにまとめる。"""
    name: str  # 授業名(片方の時間帯だけなら「※午前のみ」などを付ける)
    who: str  # 「講師名先生 教室」
    periods: set[str]
    ids: set[str]  # 割り当てID
    genre_id: str | None
    course_id: str
    teacher_id: str
    room_id: str


@dataclass
class DayBlock:
    """早見表の1日分(4行のかたまり)。cells の i 番目は、列 i % width、上から i // width 段目。"""
    day: object
    weekday: str
    event: str
    span: str  # (午前＋午後) など
    cells: list[Cell | None]
    free: list[tuple[str, str]]  # その日に空いている講師 (ID, 表示名)


def day_courses(assignments: list[Assignment], ctx: Context) -> dict:
    """日付 -> [Cell]。午前午後の両方ある授業を先に、そのあと午前のみ・午後のみ。"""
    grouped: dict = {}
    for a in assignments:
        slot = ctx.slots.get(a.slot_id)
        if slot is None:
            continue
        key = (a.course_id, a.teacher_id, a.room_id)
        grouped.setdefault(slot.day, {}).setdefault(key, []).append((slot.period, a.assignment_id))
    out = {}
    for day, items in sorted(grouped.items()):
        rows = []
        for (course_id, teacher_id, room_id), pairs in items.items():
            periods = {p for p, _ in pairs}
            name = ctx.course_name(course_id)
            if periods == {"AM"}:
                name += "\n※午前のみ"
            elif periods == {"PM"}:
                name += "\n※午後のみ"
            who = f"{ctx.teacher_name(teacher_id)}先生 {ctx.room_name(room_id)}"
            rows.append(Cell(name, who, periods, {i for _, i in pairs}, ctx.genre_of(course_id),
                             course_id, teacher_id, room_id))
        rows.sort(key=lambda r: (len(r.periods) != 2, sorted(r.periods) != ["AM"], r.name))
        out[day] = rows
    return out


def layout(assignments: list[Assignment], ctx: Context) -> tuple[int, list[DayBlock]]:
    """早見表の並び。出力する Excel(build_quickref)と画面(割り当て案)の両方がこれを使う。
    (授業の列の数, 日ごとのかたまり) を返す。枠だけあって割り当てのない日も出す。"""
    by_day = day_courses(assignments, ctx)
    for s in ctx.slots.values():
        by_day.setdefault(s.day, [])
    width = max([MIN_COLUMNS] + [-(-len(v) // PER_COLUMN) for v in by_day.values()])
    blocks = []
    for day, courses in sorted(by_day.items()):
        periods = {s.period for s in ctx.slots.values() if s.day == day}
        span = "（午前＋午後)" if periods == {"AM", "PM"} else "（午前のみ)" if periods == {"AM"} else "（午後のみ)"
        cells: list[Cell | None] = list(courses) + [None] * (width * PER_COLUMN - len(courses))
        blocks.append(DayBlock(day, WEEKDAY[day.weekday()], ctx.event_name(day) or "", span, cells,
                               free_teacher_ids(day, assignments, ctx)))
    return width, blocks


def build_quickref(assignments: list[Assignment], ctx: Context) -> bytes:
    width, blocks = layout(assignments, ctx)
    colors = genre_colors(ctx)
    first, last = 5, 5 + width - 1  # E 列 = 5
    wb = Workbook()
    ws = wb.active
    ws.title = ctx.target_month.replace("-", "")

    def put(row, col, value, size=18, fill=None, border=BOX, fmt=None):
        c = ws.cell(row=row, column=col, value=value)
        c.font = Font(name=FONT, size=size, bold=True)
        c.alignment = CENTER
        if fill:
            c.fill = fill
        if border:
            c.border = border
        if fmt:
            c.number_format = fmt
        return c

    put(3, 2, "イベント名", size=22)
    ws.merge_cells(start_row=3, start_column=2, end_row=3, end_column=4)
    put(3, first, "1日最大2つ　選べる体験授業", size=26)
    ws.merge_cells(start_row=3, start_column=first, end_row=3, end_column=last)
    extra = last + 1  # その日に空いている講師の列
    put(3, extra, "その日に空いている講師", size=18)
    ws.row_dimensions[3].height = 69

    row = 4
    for b in blocks:
        put(row, 2, b.day, size=22, fmt="m/d;@")
        ws.merge_cells(start_row=row, start_column=2, end_row=row + 3, end_column=2)
        put(row, 3, b.weekday, size=22)
        ws.merge_cells(start_row=row, start_column=3, end_row=row + 3, end_column=3)
        put(row, 4, b.event, fill=EVENT_FILL)
        put(row + 1, 4, b.span, fill=EVENT_FILL)
        put(row + 2, 4, TIME_TEXT, size=14, fill=EVENT_FILL)
        ws.merge_cells(start_row=row + 2, start_column=4, end_row=row + 3, end_column=4)
        for i, cell in enumerate(b.cells):
            col = first + i % width
            top = row + (i // width) * 2
            if cell is not None:
                fill = PatternFill("solid", fgColor="FF" + colors.get(cell.genre_id, NO_GENRE_COLOR))
                put(top, col, cell.name, fill=fill)
                put(top + 1, col, cell.who, fill=fill)
            else:
                put(top, col, None)
                put(top + 1, col, None)
        cand = put(row, extra, "\n".join(label for _, label in b.free) or None, size=12)
        cand.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        cand.font = Font(name=FONT, size=12)
        ws.merge_cells(start_row=row, start_column=extra, end_row=row + 3, end_column=extra)
        for r, h in zip(range(row, row + 4), (87.75, 36, 87.75, 36)):
            ws.row_dimensions[r].height = h
        row += 4

    ws.column_dimensions["A"].width = 3
    ws.column_dimensions["B"].width = 19.6
    ws.column_dimensions["C"].width = 12.4
    ws.column_dimensions["D"].width = 52.9
    for col in range(first, last + 1):
        ws.column_dimensions[ws.cell(row=1, column=col).column_letter].width = 55
    ws.column_dimensions[ws.cell(row=1, column=extra).column_letter].width = 60
    # 色の凡例(表の下)
    put(row + 1, 2, "色の見方", size=14, border=None)
    used = [g for g in sorted(ctx.genres.values(), key=lambda g: g.name)]
    for k, g in enumerate(used):
        put(row + 1, first + k, g.name, size=14,
            fill=PatternFill("solid", fgColor="FF" + colors[g.genre_id]))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
