"""調整共有シートとフォーム回答の取り込み。

先生は Databricks を直接触らず、ふだん使っているスプレッドシートに入力します(要件定義書 10章)。
ここでは、そのスプレッドシートの行を読み取り、マスターのテーブルの形に直します。

読む場所は2通りあり、中身の処理は同じです。
- Apps Script(gas/sheet_to_databricks.gs)が sheet_raw テーブルに書き込んだ行
- 画面からアップロードした Excel ファイル(.xlsx)

読み取る表(調整共有シート):
- 「体験授業一覧」: No. / 体験授業名 / 分野 / 講師名 / 必要な教室環境/ソフト / 優先して入れる教室 / 予備教室 / 定員目安 / 備考・準備事項
                  (列は見出しの名前で探す。「分野」がない古い形も読める)。
                  1行に講師1人。同じ授業なら上の行の講師ほど優先(先生の運用)
- 「優先度」     : 横に系統(分野)、縦に順位。マスに授業名(「/」区切りは同じ順位、「○○類」は授業のまとまり)
- 「教室」       : No. / 教室名 / 必要な教室環境/ソフト(その教室に入っているソフト。「使用しない」なら使わない教室)
"""
from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from difflib import SequenceMatcher

from .models import BACKUP, MAIN

COURSE_SHEET = "体験授業一覧"
ROOM_SHEET = "教室"
FORM_SHEET = "フォームの回答"
PRIORITY_SHEET = "優先度"

# 体験授業一覧の列(見出しの名前 -> 古い形での位置)。見出しに名前がなければ古い位置を使う
COURSE_COLUMNS = {"title": ("体験授業名", 1), "genre": ("分野", None), "teacher": ("講師名", 2),
                  "software": ("必要な教室環境", 3), "main": ("優先して入れる教室", 4), "backup": ("予備教室", 5),
                  "capacity": ("定員", 6), "note": ("備考", 7)}


def course_columns(header: list) -> dict[str, int | None]:
    names = [norm(v) for v in header]
    out = {}
    for key, (label, old) in COURSE_COLUMNS.items():
        out[key] = next((i for i, v in enumerate(names) if label in v), old)
    return out

NONE_WORDS = {"", "なし", "-", "ー", "―", "使用しない"}


def stable_id(prefix: str, text: str) -> str:
    """名前から毎回同じ ID を作る(取り込み直しても、割り当てや系統の設定が外れないように)。"""
    return f"{prefix}_{hashlib.sha1(text.encode('utf-8')).hexdigest()[:10]}"


def norm(text) -> str:
    return re.sub(r"\s+", "", str(text or "")).strip()


def norm_name(text) -> str:
    return norm(text).removesuffix("先生")


def soft_key(name: str) -> str:
    """ソフト名の表記揺れをそろえる(「AfterEffects」と「aftereffect」を同じものにする)。"""
    key = re.sub(r"[^0-9a-zぁ-んァ-ヶ一-龠]", "", name.lower())
    return key.removesuffix("s") if len(key) > 3 else key


def split_list(text) -> list[str]:
    """「Fusion,3Dプリンター」「micro:bit、LED」→ 項目のリスト。"""
    items = [norm(x) for x in re.split(r"[,、，/／\n]", str(text or ""))]
    return [x for x in items if x and x not in NONE_WORDS]


def split_rooms(text, known: list[str]) -> list[str]:
    """「303301501」のように続けて書かれた教室番号を、教室シートの教室名で区切る。"""
    rest = norm(text)
    if rest in NONE_WORDS:
        return []
    names = sorted(known, key=len, reverse=True)
    out: list[str] = []
    while rest:
        rest = rest.lstrip(",、/・")
        hit = next((n for n in names if rest.lower().startswith(n.lower())), None)
        if hit is None:
            if rest:
                out.append(rest)  # 教室シートにない教室。注意点として知らせる
            break
        out.append(hit)
        rest = rest[len(hit):]
    return out


def find_header(rows: list[list], first_cell: str = "No.") -> int:
    for i, row in enumerate(rows):
        if row and norm(row[0]) == first_cell:
            return i
    raise ValueError(f"見出しの行(先頭が「{first_cell}」の行)が見つかりません")


def cell(row: list, i: int):
    return row[i] if i < len(row) else None


@dataclass
class MasterImport:
    """取り込んだ結果。tables はテーブル名 -> 行のリスト。"""

    tables: dict[str, list[dict]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


# 優先・予備に書かれた授業だけに使う教室の初期値(広報の先生のヒアリング: 502・503 は esports 用)。
# 教室シートで「〇〇のみ使用」と書かれた教室(lab1)も同じ扱い。画面には出さない(取り込みで決まる)
DEDICATED_ROOMS = {"502", "503"}


def parse_shared_sheet(course_rows: list[list], room_rows: list[list],
                       existing: dict[str, list[dict]] | None = None) -> MasterImport:
    """調整共有シートの「体験授業一覧」「教室」の行から、マスターの行を作る。

    existing は今のマスター。系統(体験授業一覧に列がない)と講師のメールアドレスは、ここから引き継ぐ。
    """
    existing = existing or {}
    result = MasterImport()
    col = course_columns(course_rows[find_header(course_rows)])
    notes = result.notes

    # ---- 教室とソフト
    rooms, room_software, software = [], [], {}
    turned_off = {r["room_id"] for r in existing.get("room", []) if r["usable"] is False}
    kept_off = []
    h = find_header(room_rows)
    for row in room_rows[h + 1:]:
        name = norm(cell(row, 1))
        if not name:
            continue
        spec = norm(cell(row, 2))
        usable = spec != "使用しない"
        rid = stable_id("r", name)
        if usable and rid in turned_off:  # 画面で「いつも使わない」にした教室は、取り込み直しても使わないまま
            kept_off.append(name)
        rooms.append({"room_id": rid, "name": name, "usable": usable and rid not in turned_off,
                      "only_listed": spec.endswith("のみ使用") or name in DEDICATED_ROOMS})
        if not usable or spec.endswith("のみ使用"):
            continue  # 「機械工作のみ使用」のように、ソフトではなく用途が書かれている
        for soft in split_list(spec):
            sid = stable_id("s", soft_key(soft))
            software.setdefault(sid, soft)
            room_software.append({"room_id": rid, "software_id": sid, "valid_from": None, "valid_to": None,
                                  "confirmed_on": date.today()})
    if kept_off:
        notes.append("「いつも使わない教室」のままにしました:" + "、".join(kept_off)
                     + "。使うときは「マスター」の「教室」で「使う」にしてください")
    room_by_name = {r["name"]: r["room_id"] for r in rooms}
    room_soft_ids = {r["software_id"] for r in room_software}

    # ---- 体験授業と講師
    old_genre = {norm(c["name"]): c.get("genre_id") for c in existing.get("course", [])}
    old_email = {norm_name(t["name"]): t.get("email") for t in existing.get("teacher", [])}
    courses: dict[str, dict] = {}
    teachers: dict[str, dict] = {}
    teacher_course, course_software, course_room = set(), set(), {}
    unchecked: set[str] = set()
    unknown_rooms: set[str] = set()

    h = find_header(course_rows)
    def at(row, key):
        return cell(row, col[key]) if col[key] is not None else None

    genres = {g["genre_id"]: g for g in existing.get("genre", [])}
    teacher_order: dict[str, list[str]] = {}  # 授業 -> 講師(上の行から)
    for row in course_rows[h + 1:]:
        title = str(at(row, "title") or "").strip()
        if not title:
            continue
        key = norm(title)
        cid = stable_id("c", key)
        genre_name = norm(at(row, "genre"))
        genre_id = None
        if genre_name and genre_name not in NONE_WORDS:
            genre_id = stable_id("g", genre_name)
            genres.setdefault(genre_id, {"genre_id": genre_id, "name": genre_name, "r5_target": True})
        if cid not in courses:
            cap = norm(at(row, "capacity"))
            courses[cid] = {"course_id": cid, "name": re.sub(r"\s+", " ", title),
                            "genre_id": genre_id or old_genre.get(key),
                            "capacity": int(cap) if cap.isdigit() else None,
                            "note": str(at(row, "note") or "").strip()}
        for person in split_list(at(row, "teacher")):
            name = norm_name(person)
            tid = stable_id("t", name)
            teachers[tid] = {"teacher_id": tid, "name": name, "active": True, "email": old_email.get(name)}
            teacher_course.add((tid, cid))
            order = teacher_order.setdefault(cid, [])
            if tid not in order:
                order.append(tid)
        for soft in split_list(at(row, "software")):
            sid = stable_id("s", soft_key(soft))
            if sid in room_soft_ids:
                course_software.add((cid, sid))
            else:
                unchecked.add(soft)  # 教室シートに載っていないソフト・機材は、R2 で判定できない
        for field_key, priority in (("main", MAIN), ("backup", BACKUP)):
            for room in split_rooms(at(row, field_key), list(room_by_name)):
                rid = room_by_name.get(room)
                if rid is None:
                    unknown_rooms.add(room)
                elif (cid, rid) not in course_room:
                    course_room[(cid, rid)] = (priority, len([k for k in course_room if k[0] == cid]))

    # 前は登録されていて、今回の一覧にない講師は、消さずに「在籍していない」扱いにする
    for t in existing.get("teacher", []):
        if t["teacher_id"] not in teachers:
            teachers[t["teacher_id"]] = {**t, "active": False}

    for rows in (rooms, courses.values(), teachers.values()):  # 画面にもシートの順で並べる
        for i, r in enumerate(rows):
            r["sort_order"] = i
    result.tables = {
        "room": rooms,
        "software": [{"software_id": k, "name": v} for k, v in sorted(software.items(), key=lambda x: x[1])],
        "room_software": room_software,
        "course": list(courses.values()),
        "teacher": list(teachers.values()),
        "teacher_course": [{"teacher_id": t, "course_id": c} for t, c in sorted(teacher_course)],
        "course_software": [{"course_id": c, "software_id": s} for c, s in sorted(course_software)],
        "course_room": [{"course_id": c, "room_id": r, "priority": p, "sort_order": i}
                        for (c, r), (p, i) in sorted(course_room.items())],
        # 同じ授業なら、体験授業一覧で上の行の講師ほど優先
        "teacher_priority": [{"course_id": c, "teacher_id": t, "rank": i}
                             for c, ts in sorted(teacher_order.items()) for i, t in enumerate(ts, start=1)],
    }
    if col["genre"] is not None:
        result.tables["genre"] = sorted(genres.values(), key=lambda g: g["name"])
    if unchecked:
        notes.append("教室シートに載っていないため、教室の判定(R2)に使えないソフト・機材:"
                     + "、".join(sorted(unchecked)) + "。教室シートに足すと判定に使えます")
    if unknown_rooms:
        notes.append("教室シートにない教室名を読み飛ばしました:" + "、".join(sorted(unknown_rooms)))
    no_genre = sum(1 for c in courses.values() if not c["genre_id"])
    if no_genre:
        notes.append(f"系統が決まっていない体験授業が{no_genre}件あります。「マスター」画面で系統を選んでください(R5に使います)")
    return result


# ---------------------------------------------------------------- フォーム回答

_DAY = re.compile(r"(\d{1,2})\s*/\s*(\d{1,2})")


def is_day_header(header: str) -> bool:
    """開催日の列か。【ご相談】の列は、見出しに日付があっても開催日の列ではない(臨時の相談)。"""
    return bool(_DAY.search(header)) and "相談" not in header


def parse_answer(text) -> list[str]:
    """「午前午後 対応可」「午前/午後 対応可」「午前のみ 対応可」「対応不可」→ ["AM", "PM"] など。"""
    t = norm(text)
    if not t or "不可" in t:
        return []
    if "午前のみ" in t:
        return ["AM"]
    if "午後のみ" in t:
        return ["PM"]
    if "午前" in t or "午後" in t or "可" in t:
        return ["AM", "PM"]
    return []


def is_email_header(header: str) -> bool:
    """メールアドレスの列か。フォームの表示言語によって「メールアドレス」か「Email Address」になる。"""
    return "メール" in header or "email" in header.lower()


_TIME = re.compile(r"(\d{1,2})\s*[::]\s*\d{2}")


def consult_period(header: str) -> str | None:
    """臨時の相談の時間帯。質問文の最初の時刻(例 14:10)が12時より前なら AM、あとなら PM。時刻がなければ None。"""
    m = _TIME.search(header)
    return None if m is None else "AM" if int(m.group(1)) < 12 else "PM"


def parse_consult(header: str, answer, month: str) -> list[tuple[date, str]]:
    """臨時の相談の答え(例「1/13, 1/20」)を (日, 時間帯) にする。読めなければ空。"""
    period = consult_period(header)
    # 日付を並べただけの答えだけを読む。「1/13は難しいです」のような文章を「来られる」と読み違えない
    rest = re.sub(r"[((][月火水木金土日祝・]+[))]|[\s、,，・と]", "", _DAY.sub("", str(answer or "")))
    if period is None or rest:
        return []
    year, target = int(month[:4]), int(month[5:7])
    out = []
    for mon, d in _DAY.findall(str(answer or "")):
        y = year - 1 if (target == 1 and int(mon) == 12) else year + 1 if (target == 12 and int(mon) == 1) else year
        try:
            out.append((date(y, int(mon), int(d)), period))
        except ValueError:  # 2/30 のような、ない日付
            continue
    return out


def parse_form_rows(rows: list[list], month: str) -> tuple[list[dict], list[str]]:
    """フォームの回答の表(1行目が質問、1行1人)を、{name, email, day, period} の行にする。

    日付の列の見出しは「11/8(日) 【午前・午後】 講師朝礼…」の形。年は対象月から決める
    (対象月が1月で、見出しが12月なら前の年)。【ご相談】の列の答えの日も、質問文の時間帯で入れる("consult" の印を付ける)。
    """
    if not rows:
        return [], ["回答がありません"]
    head = [str(c or "") for c in rows[0]]
    year, target = int(month[:4]), int(month[5:7])
    email_col = next((i for i, c in enumerate(head) if is_email_header(c)), None)
    name_col = next((i for i, c in enumerate(head) if "講師名" in c or "名前" in c), None)
    if name_col is None:
        raise ValueError("講師名の列(見出しに「講師名」か「名前」を含む列)が見つかりません")
    consult_cols = [i for i, c in enumerate(head) if "相談" in c and i not in (email_col, name_col)]
    day_cols = []
    for i, c in enumerate(head):
        m = _DAY.search(c)
        if is_day_header(c) and i not in (email_col, name_col):
            mon, d = int(m.group(1)), int(m.group(2))
            y = year - 1 if (target == 1 and mon == 12) else year + 1 if (target == 12 and mon == 1) else year
            day_cols.append((i, date(y, mon, d)))
    if not day_cols:
        raise ValueError("日付の列(見出しに「11/8」のような日付を含む列)が見つかりません")

    out, notes = [], []
    for row in rows[1:]:
        name = norm_name(cell(row, name_col))
        if not name:
            continue
        email = str(cell(row, email_col) or "").strip().lower() if email_col is not None else ""
        out.append({"name": name, "email": email, "day": None, "period": "", "respondent": True})
        for i, day in day_cols:
            for period in parse_answer(cell(row, i)):
                out.append({"name": name, "email": email, "day": day, "period": period})
        for i in consult_cols:
            for day, period in parse_consult(head[i], cell(row, i), month):
                out.append({"name": name, "email": email, "day": day, "period": period, "consult": True})
    months = sorted({f"{d.year}-{d.month:02d}" for _, d in day_cols})
    if month not in months:
        notes.append(f"このフォームの日付は{'・'.join(months)}のものです(表示中の対象月は{month})")
    return out, notes


# ---------------------------------------------------------------- Excel ファイル

def read_workbook(content: bytes) -> dict[str, list[list]]:
    """アップロードされた .xlsx を {シート名: 行のリスト} にする。"""
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(content), data_only=True)
    out = {}
    for ws in wb.worksheets:
        rows = []
        for row in ws.iter_rows():
            values = []
            for c in row:
                v = c.value
                v = v.date() if isinstance(v, datetime) else v
                # 優先度シートの黄色いマスは重点授業(2週続けて空けない)。目印を付けて渡す
                if PRIORITY_SHEET in ws.title and isinstance(v, str) and v.strip() and _is_yellow(c):
                    v = KEY_MARK + v
                values.append(v)
            rows.append(values)
        out[ws.title] = rows
    return out


KEY_MARK = "【重点】"


def _is_yellow(c) -> bool:
    fill = c.fill
    if fill is None or fill.fill_type != "solid" or fill.fgColor is None or fill.fgColor.type != "rgb":
        return False
    rgb = str(fill.fgColor.rgb or "")[-6:].upper()
    return rgb in ("FFFF00", "FFFF99", "FFF2CC", "FFE699", "FFD966")


def pick_sheet(book: dict[str, list[list]], name: str) -> list[list] | None:
    return next((rows for title, rows in book.items() if name in title), None)


# ---------------------------------------------------------------- 体験授業早見表(過去の実際の割り当て)

def course_key(name) -> str:
    """授業名の表記揺れをそろえる。副題(～…～)・かっこ書き・記号・「体験」「授業」を落とす。"""
    t = unicodedata.normalize("NFKC", str(name or "")).lower()
    t = re.sub(r"[〜~～].*?[〜~～]|[(（<＜].*?[)）>＞]", "", t)
    return re.sub(r"[^0-9a-zぁ-んァ-ヶ一-龠]", "", t).replace("体験", "").replace("授業", "")


PAREN = re.compile(r"[(（<＜](.*?)[)）>＞]")
TIME_NOTE = re.compile(r"午前|午後|のみ|開催")


def course_tag(name) -> str:
    """かっこ書きの中身(Maya / Zbrush / VFX など)。「午前のみ」のような時間の注記は除く。"""
    t = unicodedata.normalize("NFKC", str(name or "")).lower()
    tags = [course_key(x) or re.sub(r"\s+", "", x) for x in PAREN.findall(t) if not TIME_NOTE.search(x)]
    return "".join(tags)


def match_course(name, courses: dict[str, str], cutoff: float = 0.8, prefer: set[str] | None = None) -> str | None:
    """早見表の授業名を、マスターの授業(ID -> 名前)に照合する。

    - かっこ書き(Maya / Zbrush など)が両方にあって違えば、別の授業とみなす
    - いちばん似ている候補が複数あって決められなければ、prefer(講師の担当授業)の中から選ぶ。それでも決まらなければ None
    - 似ている度合いが cutoff 未満なら None
    """
    key, tag = course_key(name), course_tag(name)
    if not key or not courses:
        return None
    scored = []
    for cid, n in courses.items():
        ctag = course_tag(n)
        if tag and ctag and SequenceMatcher(None, tag, ctag).ratio() < 0.7:
            continue  # かっこ書きが違う(Maya と Zbrush など)。「VALORANT」「VAROLANT」程度の書き違いは同じとみなす
        score = SequenceMatcher(None, course_key(n), key).ratio()
        if score >= cutoff:
            scored.append((score + (0.01 if tag and tag == ctag else 0), cid))
    if not scored:
        return None
    best = max(s for s, _ in scored)
    top = [cid for s, cid in scored if s >= best - 0.005]
    if len(top) > 1 and prefer:
        top = [cid for cid in top if cid in prefer] or top
    return top[0] if len(top) == 1 else None


def is_quickref_sheet(title: str) -> bool:
    """早見表のシート名は「202611」のような年月。"""
    return bool(re.fullmatch(r"\d{6}", title.strip()))


def parse_quickref(rows: list[list], sheet_title: str) -> list[dict]:
    """早見表の1か月分のシートから、通常の体験授業(E〜I列)の割り当てを読む。

    1日は4行のかたまり(B列 日付)。各列に授業が上下2つ:「授業名」の行と「講師名 教室」の行。
    「※午前のみ」「※午後のみ」がなければ午前と午後の両方。
    前の月から写したまま残っている日(シートの年月と違う日付)は読まない。
    返す行: {day, period, course, teacher, room}
    """
    ym = sheet_title.strip()
    out = []
    for i, row in enumerate(rows):
        day = cell(row, 1)
        if isinstance(day, datetime):
            day = day.date()
        if not isinstance(day, date) or day.strftime("%Y%m") != ym:
            continue
        for col in range(4, 9):  # E〜I
            for top in (i, i + 2):
                name = cell(rows[top], col) if top < len(rows) else None
                who = cell(rows[top + 1], col) if top + 1 < len(rows) else None
                if not name or not who:
                    continue
                text = str(name)
                periods = ["AM"] if "午前のみ" in text else ["PM"] if "午後のみ" in text else ["AM", "PM"]
                words = re.split(r"[\s\u3000]+", str(who).strip())
                teacher, room = ("".join(words[:-1]), words[-1]) if len(words) > 1 else (words[0], "")
                for p in periods:
                    out.append({"day": day, "period": p, "course": text.split("※")[0].strip(),
                                "teacher": teacher, "room": room})
    return out


# ---------------------------------------------------------------- 系統の推定

# 早見表の分野説明会と同じ6分野。上から順に、授業名にキーワードが入っているかを見る(最初に当たった分野にする)
GENRE_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("esports", ("esports", "eスポーツ", "ゲーマー", "valorant", "varolant", "youtube")),
    ("ロボット", ("ロボット", "機械工作", "3dプリンター", "電子工作")),
    ("ゲーム", ("ゲーム", "unreal", "unity", "プランナー")),
    ("CG・映像", ("cg", "maya", "zbrush", "3dsmax", "vfx", "動画", "映像", "モーショングラフィック", "エフェクト",
                 "blender")),
    ("イラスト・アニメ", ("イラスト", "キャラクター", "アニメ", "live2d", "デッサン", "手描き", "手書き", "ミニキャラ",
                    "グラフィックデザイン", "漫画", "マンガ")),
    ("IT・AI", ("プログラミング", "python", "ai", "web", "ハッカー", "セキュリティ", "iot", "エンジニア", "アプリ")),
]


def guess_genre(course_name: str) -> str | None:
    """授業名から系統(分野)を推定する。当たらなければ None。推定なので、画面で確かめてから使う。"""
    text = unicodedata.normalize("NFKC", str(course_name or "")).lower().replace(" ", "")
    for genre, words in GENRE_RULES:
        if any(w in text for w in words):
            return genre
    return None


# ---------------------------------------------------------------- 優先度(系統ごとの授業の順位)

def _group_members(label: str, courses: dict[str, str], listed: set[str]) -> list[str]:
    """「CG制作類」「動画編集体験類」のような、授業のまとまりに入る授業。

    【仮】名前の「類」「制作」「体験」の前の言葉(CG・動画編集)を含む授業。
    ただし、表のほかのマスに授業名で載っている授業(esports動画編集体験 など)は除く。
    """
    word = re.split(r"制作|体験|類", unicodedata.normalize("NFKC", label))[0].strip().lower()
    if not word:
        return []
    return [cid for cid, n in courses.items()
            if word in unicodedata.normalize("NFKC", n).lower() and cid not in listed]


def parse_priority_sheet(rows: list[list], courses: dict[str, str], genres: dict[str, str]
                         ) -> tuple[list[dict], list[str]]:
    """調整共有シート「優先度」を読む。

    横に系統の名前(ゲーム / クリエイター / IT …)、その下の行に順位(1, 2, 3 …)とマスごとの授業名。
    - 1つのマスに「A/B」と書いてあれば、AとBは同じ順位
    - 「CG制作類」のように「類」で終わるマスは、授業のまとまり(_group_members)
    - 同じ授業が同じ系統に2回載っていれば、よいほうの順位を使う
    - 1つの授業が別の系統にも載っていれば、両方の系統で使う
    - 黄色いマス(read_workbook が「【重点】」の目印を付ける。シートに直接「【重点】」と書いてもよい)は
      重点授業。2週続けて空けない(ルール一覧 No.5)。parse_key_courses で取り出す
    courses は 授業ID -> 名前、genres は 系統ID -> 名前。(course_priority の行, 注意点) を返す。
    """
    head = None
    for i, row in enumerate(rows):
        hits = [j for j, v in enumerate(row) if norm(v) and norm(v) in {norm(n) for n in genres.values()}]
        if len(hits) >= 2:
            head = i
            break
    if head is None:
        raise ValueError("「優先度」シートに系統の名前(体験授業一覧の「分野」)が並んだ行が見つかりません")
    by_name = {norm(n): g for g, n in genres.items()}
    genre_cols = {j: by_name[norm(v)] for j, v in enumerate(rows[head]) if norm(v) in by_name}
    notes: list[str] = []
    cells: list[tuple[str, int, str]] = []  # (系統, 順位, マスの1項目)
    for row in rows[head + 1:]:
        rank = next((v for v in row[:min(genre_cols)] if isinstance(v, (int, float))
                     or (isinstance(v, str) and v.strip().isdigit())), None)
        if rank is None:
            continue
        for j, g in genre_cols.items():
            for item in re.split(r"[/／]", str(cell(row, j) or "").replace(KEY_MARK, "")):
                if norm(item):
                    cells.append((g, int(rank), item.strip()))

    best: dict[tuple[str, str], int] = {}
    listed: set[str] = set()
    groups = []
    for g, rank, item in cells:
        if norm(item).endswith("類"):
            groups.append((g, rank, item))
            continue
        cid = match_course(item, courses)
        if cid is None:
            notes.append(f"優先度「{item.splitlines()[0]}」({genres[g]} {rank}位)は体験授業一覧にない授業のため読み飛ばしました")
            continue
        listed.add(cid)
        if (g, cid) in best and best[(g, cid)] != rank:
            notes.append(f"「{courses[cid]}」は{genres[g]}の{best[(g, cid)]}位と{rank}位の両方にあります。"
                         f"{min(rank, best[(g, cid)])}位として扱います【先生に確認】")
        best[(g, cid)] = min(rank, best.get((g, cid), rank))
    for g, rank, item in groups:
        members = _group_members(item, courses, listed)
        if not members:
            notes.append(f"優先度「{item}」に当てはまる授業が見つかりません")
            continue
        notes.append(f"「{item}」({genres[g]} {rank}位)は次の授業として扱います【仮】:"
                     + "、".join(sorted(courses[c] for c in members)))
        for cid in members:
            best[(g, cid)] = min(rank, best.get((g, cid), rank))
    rows_out = [{"genre_id": g, "course_id": c, "rank": r} for (g, c), r in sorted(best.items())]
    return rows_out, notes


def parse_key_courses(rows: list[list], courses: dict[str, str], priority: list[dict]) -> dict[str, str | None]:
    """優先度シートの黄色いマス(重点授業)と、入れられないときの代わりの授業。

    代わりの授業は、同じ系統で次の順位の授業【仮。マスター「重点授業」で直せる】。
    """
    keys: list[str] = []
    for row in rows:
        for v in row:
            if isinstance(v, str) and v.startswith(KEY_MARK):
                for item in re.split(r"[/／]", v[len(KEY_MARK):]):
                    cid = match_course(item, courses) if norm(item) else None
                    if cid and cid not in keys:
                        keys.append(cid)
    out: dict[str, str | None] = {}
    for k in keys:
        mine = sorted((r for r in priority if r["course_id"] == k), key=lambda r: r["rank"])
        sub = None
        if mine:
            g, rank = mine[0]["genre_id"], mine[0]["rank"]
            nxt = sorted((r for r in priority if r["genre_id"] == g and r["rank"] > rank
                          and r["course_id"] not in keys), key=lambda r: r["rank"])
            sub = nxt[0]["course_id"] if nxt else None
        out[k] = sub
    return out
