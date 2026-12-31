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
import math
import unicodedata
from dataclasses import dataclass

from openpyxl import Workbook
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.utils import get_column_letter
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

from .models import Assignment, Context
from .solver import free_teacher_ids

WEEKDAY = "月火水木金土日"
FONT = "メイリオ"
EVENT_FILL = PatternFill("solid", fgColor="FFA2ECD5")
COURSE_FILL = PatternFill("solid", fgColor="FFFED582")
# 系統(分野)ごとの色(広報の先生の指定: IT・ロボットは青、ゲームはオレンジ、esports は緑、クリエイターはピンク)。
# 黒い文字が読める淡い色。午前のみ・午後のみの授業は、さらに薄い色にして見分ける。決まった名前以外は順に割り当てる
GENRE_COLORS = {"IT": "BDD7EE", "ロボット": "BDD7EE", "ゲーム": "F8CBAD", "esports": "C6EFCE", "クリエイター": "F8C8DC"}
HALF_COLORS = {"BDD7EE": "E3EEF9", "F8CBAD": "FCE7DA", "C6EFCE": "E6F7E9", "F8C8DC": "FCE6EF"}
# 凡例でまとめて見せる系統
LEGEND_GROUPS = {"IT": "IT・ロボット", "ロボット": "IT・ロボット"}
EXTRA_COLORS = ["FFF2CC", "D9F2F2", "EDEDED"]
NO_GENRE_COLOR = "F2F2F2"
TEACHER_COLOR = "1E6B3A"  # 講師名・教室の行(濃い緑)
HALF_TEXT_COLOR = {"AM": "C00000", "PM": "7030A0"}  # 「※午前のみ」「※午後のみ」の文字色(授業名は黒のまま)
EXCLUDED_FREE = ("lab",)  # 空き教室に出さない教室(名前の頭)。第三校舎も出さない


def genre_colors(ctx: Context) -> dict[str | None, str]:
    """系統ID -> 色(6桁の16進)。系統なしは灰色。"""
    out: dict[str | None, str] = {None: NO_GENRE_COLOR}
    extra = iter(EXTRA_COLORS * 5)
    for g in sorted(ctx.genres.values(), key=lambda g: g.name):
        out[g.genre_id] = GENRE_COLORS.get(g.name) or next(extra)
    return out


def cell_color(colors: dict, cell: "Cell") -> str:
    """授業のマスの色。午前のみ・午後のみは薄い色。"""
    base = colors.get(cell.genre_id, NO_GENRE_COLOR)
    return base if len(cell.periods) == 2 else HALF_COLORS.get(base, base)


def half_period(cell: "Cell") -> str | None:
    return next(iter(cell.periods)) if len(cell.periods) == 1 else None


def split_name(cell: "Cell") -> tuple[str, str]:
    """(授業名, 「※午前のみ」などの注記。両方の時間帯なら空)。"""
    if half_period(cell) is None:
        return cell.name, ""
    title, _, note = cell.name.rpartition("\n")
    return title, note


def legend(ctx: Context) -> list[tuple[str, str]]:
    """色の見方: (表示名, 色)。IT とロボットは1つにまとめる。"""
    colors = genre_colors(ctx)
    out: dict[str, str] = {}
    for g in sorted(ctx.genres.values(), key=lambda g: g.name):
        out.setdefault(LEGEND_GROUPS.get(g.name, g.name), colors[g.genre_id])
    return list(out.items())


def month_title(ctx: Context) -> str:
    y, m = int(ctx.target_month[:4]), int(ctx.target_month[5:7])
    return f"{y}年{m}月 体験授業早見表"


def free_rooms_text(day, assignments: list[Assignment], ctx: Context) -> str:
    """その日の時間帯ごとの空き教室(lab1・lab2・第三校舎を除く)。例: 「午前: 201、303\n午後: 402」。"""
    from .models import PERIOD_LABEL
    from .solver import annex_rooms

    annex = annex_rooms(ctx)
    lines = []
    for s in sorted((s for s in ctx.slots.values() if s.day == day), key=lambda s: s.period):
        used = {a.room_id for a in assignments if a.slot_id == s.slot_id}
        free = [ctx.room_name(r) for r in ctx.rooms
                if r not in used and r not in annex and (r, s.slot_id) not in ctx.room_blocks
                and not str(ctx.room_name(r)).lower().startswith(EXCLUDED_FREE)]
        lines.append(f"{PERIOD_LABEL[s.period]}: " + ("、".join(sorted(free, key=str)) or "なし"))
    return "\n".join(lines)
THIN = Side(style="thin")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
TIME_TEXT = "集合時間　10:05／13:15\n授業時間　10:20～11:50\n授業時間　13:30～15:00"
PER_COLUMN = 2  # 1列に上下2つ
MIN_COLUMNS = 5  # 早見表は E〜I の5列
COURSE_WIDTH = 55  # Excel の授業の列の幅(長い授業名があれば、その列だけ広げる)
NAME_MAX_CHARS = 20  # 授業名は全角でこの文字数まで1行。これより長い名前は折り返す(画面と Excel)


def em_width(text: str) -> float:
    """文字の幅(全角1文字を1、半角を0.7とみなす)。"""
    return sum(1 if unicodedata.east_asian_width(ch) in "WFA" else 0.7 for ch in text)


def text_width(text: str, size: int) -> float:
    """太字で書いた1行が収まる Excel の列の幅。列の幅1は約7ピクセル、全角1文字は文字の大きさの4/3ピクセル。"""
    return em_width(text) * size * 4 / 3 / 7 + 3  # 3 は左右の余白


NO_LINE_START = "ーぁぃぅぇぉっゃゅょァィゥェォッャュョ々、。,.!?！？」』）)】〉》〜～・／/&＆＋+"
NO_LINE_END = "「『（(【〈《"
BAD_BREAK = 8.0  # 言葉の途中とみなす切れ目の点


def _kind(ch: str) -> str:
    name = unicodedata.name(ch, "")
    for kind in ("HIRAGANA", "KATAKANA", "CJK"):
        if name.startswith(kind):
            return kind
    return "WORD" if ch.isalnum() else "MARK"


def _break_cost(text: str, i: int) -> float | None:
    """text[:i] と text[i:] の間で折り返す点(小さいほど切りがいい)。折り返してはいけない所は None。"""
    a, b = text[i - 1], text[i]
    if b in NO_LINE_START or a in NO_LINE_END or b == " ":
        return None
    if a in " 　・／/、。！？!?&＆＋+」』）)】〉》〜～" or b in NO_LINE_END:
        return 0.0
    ka, kb = _kind(a), _kind(b)
    if ka == "HIRAGANA":
        if a in "おご" and kb != "HIRAGANA" and (i < 2 or _kind(text[i - 2]) != "HIRAGANA"):
            return BAD_BREAK  # 「お仕事」「ご案内」
        if a in "をで" or text[i - 2:i] == "して":
            return 0.5
        return 1.0 if kb != "HIRAGANA" else BAD_BREAK + 2
    if kb == "HIRAGANA":
        return BAD_BREAK  # 「ページ|を」「作|る」
    return 3.0 if ka != kb else BAD_BREAK * 2  # 「ゲーム|制作」は切ってもよい。同じ種類の文字の途中は最後の手段


def wrap_name(title: str) -> str:
    """長すぎる授業名(NAME_MAX_CHARS 超え)に、切りのいい所で改行を入れる。短い名前は1行のまま返す。

    言葉の切れ目(助詞のあと、文字の種類が変わる所、記号のあと)を選び、行の長さもなるべくそろえる。
    画面と Excel の両方がこれを使うので、同じ場所で折り返す。
    """
    text = " ".join(title.split())
    total = em_width(text)
    if total <= NAME_MAX_CHARS:
        return text
    costs = {i: c for i in range(1, len(text)) if (c := _break_cost(text, i)) is not None}
    fewest = math.ceil(total / NAME_MAX_CHARS)
    found = []
    for lines in (fewest, fewest + 1):  # 言葉の途中でしか切れないなら、1行増やしてもよい
        ideal = total / lines
        best: dict[int, tuple[float, tuple[int, ...]]] = {0: (0.0, ())}  # 終わりの位置 -> (点, 切った位置)
        for n in range(1, lines + 1):
            nxt: dict[int, tuple[float, tuple[int, ...]]] = {}
            for end in ([len(text)] if n == lines else costs):
                for start, (cost, cuts) in best.items():
                    width = em_width(text[start:end].strip())
                    if start < end and width <= NAME_MAX_CHARS:
                        c = cost + abs(width - ideal) * 0.05 + costs.get(end, 0.0)
                        if end not in nxt or c < nxt[end][0]:
                            nxt[end] = (c, cuts + (end,))
            best = nxt
        if len(text) in best:
            cost, cuts = best[len(text)]
            found.append((cost + (lines - fewest) * 5, cuts))
    if not found:
        return text
    cuts = min(found)[1]
    return "\n".join(text[a:b].strip() for a, b in zip((0,) + cuts, cuts))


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
    free_rooms: str = ""  # 時間帯ごとの空き教室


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
                               free_teacher_ids(day, assignments, ctx), free_rooms_text(day, assignments, ctx)))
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

    title = put(1, 2, month_title(ctx), size=28, border=None)
    title.alignment = Alignment(horizontal="left", vertical="center")
    ws.merge_cells(start_row=1, start_column=2, end_row=1, end_column=last)
    ws.row_dimensions[1].height = 48
    put(3, 2, "イベント名", size=22)
    ws.merge_cells(start_row=3, start_column=2, end_row=3, end_column=4)
    put(3, first, "1日最大2つ　選べる体験授業", size=26)
    ws.merge_cells(start_row=3, start_column=first, end_row=3, end_column=last)
    extra = last + 1  # その日に空いている講師の列
    put(3, extra, "その日に空いている講師", size=18)
    rooms_col = extra + 1  # 空き教室の列
    put(3, rooms_col, "空き教室\n(lab・第三校舎を除く)", size=16)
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
                fill = PatternFill("solid", fgColor="FF" + cell_color(colors, cell))
                title, note = split_name(cell)
                title = wrap_name(title)
                name = put(top, col, title, fill=fill)
                if note:  # 「※午前のみ」「※午後のみ」の文字だけ色を変える
                    base = {"rFont": FONT, "sz": 18, "b": True}
                    name.value = CellRichText(
                        TextBlock(InlineFont(**base), title + "\n"),
                        TextBlock(InlineFont(**base, color="FF" + HALF_TEXT_COLOR[half_period(cell)]), note))
                who = put(top + 1, col, cell.who, fill=fill)
                who.font = Font(name=FONT, size=13, bold=True, color="FF" + TEACHER_COLOR)
            else:
                put(top, col, None)
                put(top + 1, col, None)
        cand = put(row, extra, "\n".join(label for _, label in b.free) or None, size=12)
        cand.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        cand.font = Font(name=FONT, size=12)
        ws.merge_cells(start_row=row, start_column=extra, end_row=row + 3, end_column=extra)
        fr = put(row, rooms_col, b.free_rooms or None, size=12)
        fr.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
        fr.font = Font(name=FONT, size=12)
        ws.merge_cells(start_row=row, start_column=rooms_col, end_row=row + 3, end_column=rooms_col)
        for k, h in enumerate((87.75, 36, 87.75, 36)):
            if k % 2 == 0:  # 折り返した授業名と「※午前のみ」が切れない高さにする(1行 約31)
                lines = [len(wrap_name(title).split("\n")) + bool(note)
                         for title, note in (split_name(c) for c in b.cells[k // 2 * width:(k // 2 + 1) * width] if c)]
                h = max([h] + [31 * n for n in lines])
            ws.row_dimensions[row + k].height = h
        row += 4

    ws.column_dimensions["A"].width = 3
    ws.column_dimensions["B"].width = 19.6
    ws.column_dimensions["C"].width = 12.4
    ws.column_dimensions["D"].width = 52.9
    for col in range(first, last + 1):
        cells = [b.cells[i] for b in blocks for i in range(col - first, len(b.cells), width) if b.cells[i]]
        ws.column_dimensions[get_column_letter(col)].width = max(
            [COURSE_WIDTH] + [text_width(line, 18) for c in cells for line in wrap_name(split_name(c)[0]).split("\n")]
            + [text_width(c.who, 13) for c in cells])
    ws.column_dimensions[get_column_letter(extra)].width = 60
    ws.column_dimensions[get_column_letter(rooms_col)].width = 40
    # 色の凡例(表の下)
    put(row + 1, 2, "色の見方", size=14, border=None)
    for k, (label, color) in enumerate(legend(ctx)):
        put(row + 1, first + k, label, size=14, fill=PatternFill("solid", fgColor="FF" + color))
    note = put(row + 2, first, "薄い色のマスは、午前のみ(※が赤字)か午後のみ(※が紫字)", size=12, border=None)
    note.font = Font(name=FONT, size=12)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
