"""割り当て管理。画面から呼ばれる手順をまとめます。

画面は「案を作る」「修正を保存する」「確定する」「連絡文を作る」を呼ぶだけで、計算はしません。
"""
from __future__ import annotations

import copy
import csv
import re
import io
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime

import json

from . import llm, masters, messages, reasons, rules, sheet_import, solver
from .data_access import Repo, month_range
from .models import LABEL_PERIOD, PERIOD_LABEL, Assignment, Context, slot_id_of


@dataclass
class Review:
    """割り当て案のチェック結果(画面にそのまま出す)。"""

    must: list[rules.Finding]
    should: list[rules.Finding]
    warnings: list[rules.Finding]
    unplaced: list[str]


def review(assignments: list[Assignment], ctx: Context) -> Review:
    return Review(
        rules.check_must(assignments, ctx),
        rules.check_should(assignments, ctx),
        rules.check_warnings(assignments, ctx),
        solver.explain_unplaced(assignments, ctx),
    )


# ---------------------------------------------------------------- F4 / F6: 案を作る

def create_plan(repo: Repo, month: str) -> int:
    bundle = repo.load(month)
    ctx = bundle.ctx
    plan = solver.generate(ctx)
    reasons.fill_reasons(plan, ctx)
    repo.save_assignments(month, plan)
    # 送信済みの連絡文は残す(直したあとで「追加依頼」を作るため)。下書きだけ消す
    repo.save_messages(month, [m for m in bundle.messages if m.status == "sent"])
    repo.set_status(month, "draft")
    return len(plan)


def polish_reasons(repo: Repo, month: str, client: llm.LLMClient) -> bool:
    bundle = repo.load(month)
    plan = [Assignment(**vars(a)) for a in bundle.assignments]
    if not reasons.polish_reasons(plan, bundle.ctx, client):
        return False
    repo.save_assignments(month, plan)
    return True


# ---------------------------------------------------------------- F7: 修正と再チェック

def describe(a: Assignment, ctx: Context) -> str:
    slot = ctx.slots.get(a.slot_id)
    return (f"{slot.label if slot else a.slot_id} {ctx.course_name(a.course_id)} "
            f"{ctx.teacher_name(a.teacher_id)} {ctx.room_name(a.room_id)}教室")


def save_edits(repo: Repo, month: str, edited: list[dict], change_reason: str = "") -> int:
    """先生が直した表を保存する。変わった行は記録し、理由を付け直す。変更件数を返す。

    edited の各行: {"assignment_id", "slot_id", "course_id", "teacher_id", "room_id"}
    """
    bundle = repo.load(month)
    ctx = bundle.ctx
    before = {a.assignment_id: a for a in bundle.assignments}
    after: list[Assignment] = []
    changes: list[tuple[str, str]] = []

    for row in edited:
        old = before.get(row.get("assignment_id") or "")
        new = Assignment(
            old.assignment_id if old else solver.new_id(),
            row["slot_id"], row["course_id"], row["teacher_id"], row["room_id"],
            "draft", old.reason if old else "", old.manual if old else True,
        )
        if old is None:
            changes.append((new.assignment_id, f"追加:{describe(new, ctx)}"))
        elif (old.slot_id, old.course_id, old.teacher_id, old.room_id) != \
                (new.slot_id, new.course_id, new.teacher_id, new.room_id):
            new.manual = True
            changes.append((new.assignment_id, f"変更:{describe(old, ctx)} → {describe(new, ctx)}"))
        after.append(new)

    kept = {a.assignment_id for a in after}
    for aid, old in before.items():
        if aid not in kept:
            changes.append((aid, f"削除:{describe(old, ctx)}"))

    if changes:
        reasons.fill_reasons(after, ctx)
        repo.save_assignments(month, after)
        repo.add_changes(month, changes, change_reason)
        repo.save_messages(month, [])
        repo.set_status(month, "draft")
    return len(changes)


# ---------------------------------------------------------------- F14: 確定

def confirm(repo: Repo, month: str) -> list[rules.Finding]:
    """Must 違反がなければ確定して保存する。違反があればその一覧を返し、確定しない。"""
    bundle = repo.load(month)
    violations = rules.check_must(bundle.assignments, bundle.ctx)
    if violations or not bundle.assignments:
        return violations
    plan = [Assignment(**{**vars(a), "status": "confirmed"}) for a in bundle.assignments]
    repo.save_assignments(month, plan)
    repo.set_status(month, "confirmed")
    return []


def unconfirm(repo: Repo, month: str) -> None:
    bundle = repo.load(month)
    plan = [Assignment(**{**vars(a), "status": "draft"}) for a in bundle.assignments]
    repo.save_assignments(month, plan)
    repo.save_messages(month, [m for m in bundle.messages if m.status == "sent"])
    repo.set_status(month, "draft")


# 「① 準備」で決める内容。確定したあとに変わったら、確定を解除する
_PREP = ("slots", "events", "day_focus", "availability", "respondents", "room_blocks", "unused_rooms")


@contextmanager
def prep_change(repo: Repo, month: str):
    """この中で準備の内容が変わったら、確定(連絡済も)を解除する。同じ内容の保存なら確定のまま。

    解除したら、渡した dict の unconfirmed を True にする。送信済みの連絡文は残る。
    途中で失敗しても、それまでに保存された分があれば解除する。
    """
    bundle = repo.load(month)
    locked = bundle.status in ("confirmed", "contacted")
    before = {k: copy.copy(getattr(bundle.ctx, k)) for k in _PREP}
    result = {"unconfirmed": False}
    try:
        yield result
    finally:
        if locked and any(getattr(repo.load(month).ctx, k) != v for k, v in before.items()):
            unconfirm(repo, month)
            result["unconfirmed"] = True


# ---------------------------------------------------------------- F8: 連絡文

def create_messages(repo: Repo, month: str, sender: str = "", client: llm.LLMClient | None = None) -> list[str]:
    """確定した割り当てから連絡文の下書きを作って保存する。照合で見つかった食い違いを返す。"""
    bundle = repo.load(month)
    if bundle.status not in ("confirmed", "contacted"):
        raise ValueError("連絡文は、割り当てを確定してから作ります")
    drafts = messages.build_messages(bundle.assignments, bundle.ctx, sender, client, sent=bundle.messages)
    problems = messages.verify_messages(drafts, bundle.assignments, bundle.ctx)
    repo.save_messages(month, drafts)
    return problems


def mark_contacted(repo: Repo, month: str) -> None:
    bundle = repo.load(month)
    for m in bundle.messages:
        m.status = "sent"
    repo.save_messages(month, bundle.messages)
    repo.set_status(month, "contacted")


# ---------------------------------------------------------------- F1: 対応可能日の取り込み

# 名前の異体字(フォームとマスターで書き方が違うことが多い)
_KANJI = str.maketrans({"齋": "斎", "齊": "斎", "斉": "斎", "髙": "高", "﨑": "崎", "邊": "辺", "邉": "辺", "濵": "浜",
                        "濱": "浜", "廣": "広", "德": "徳"})
_COMPANY = re.compile(r"(有限会社|株式会社|合同会社|一般社団法人|\(有\)|\(株\)|（有）|（株）)")


def _norm_name(name: str) -> str:
    """名前を照合用にそろえる。空白・「先生」・会社の種類・「_」から後ろのメモを落とし、異体字をそろえる。"""
    text = "".join(str(name or "").split()).split("_")[0].removesuffix("先生")
    return _COMPANY.sub("", text).translate(_KANJI)


def _parse_day(text: str, month: str) -> date | None:
    text = str(text or "").strip().split("(")[0].split("(")[0].strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    try:  # 「12/6」「12月6日」のような年なしの書き方は、対象月の年とみなす
        m, d = text.replace("月", "/").replace("日", "").split("/")[:2]
        return date(int(month[:4]), int(m), int(d))
    except (ValueError, IndexError):
        return None


def _parse_period(text: str) -> list[str]:
    text = str(text or "").strip()
    if text in ("終日", "両方", "午前・午後", "午前午後"):
        return ["AM", "PM"]
    if text in LABEL_PERIOD:
        return [LABEL_PERIOD[text]]
    return [text.upper()] if text.upper() in ("AM", "PM") else []


def _match_name(name: str, by_name: dict[str, str], ambiguous: set[str]) -> str | None:
    """フォームの名前(フルネーム)と、マスターの名前(名字だけのことが多い)を照合する。"""
    if name in by_name:
        return by_name[name]
    hits = {tid for key, tid in by_name.items() if key and (name.startswith(key) or key.startswith(name))}
    # 「会社名+担当者名」と書かれていて、会社名のあとが別の講師の名前なら、その講師にする
    for key, tid in by_name.items():
        rest = name[len(key):] if key and name.startswith(key) else ""
        inner = {t for k, t in by_name.items() if k and rest and (rest.startswith(k) or k.startswith(rest))}
        if len(inner) == 1:
            return inner.pop()
    if not hits:  # 「(マスターにない会社名)+担当者名」のように、後ろに講師の名前があるとき
        hits = {tid for key, tid in by_name.items() if len(key) >= 2 and name.endswith(key)}
    if len(hits) == 1:
        return hits.pop()
    if len(hits) > 1:
        ambiguous.add(name)
    return None


def change_slots(repo: Repo, month: str, picks: list[tuple[date, str]]) -> dict[str, int]:
    """開催枠を保存し直す。外した枠の割り当て・対応可能日・教室ブロックも消す(残すと「データ」違反になる)。

    確定済みの案から割り当てが消えたときは、確定を外して下書きに戻す。消した件数を返す。
    """
    before = repo.load(month)
    repo.save_slots(month, picks)
    keep = {slot_id_of(d, p) for d, p in picks}
    removed = {"assignment": 0, "manual": 0, "availability": 0, "room_block": 0}
    if not before.adjustment:
        return removed
    gone = set(before.ctx.slots) - keep
    old = [a for a in before.assignments if a.slot_id not in keep]
    if old:
        removed["assignment"] = len(old)
        removed["manual"] = sum(1 for a in old if a.manual)
        repo.save_assignments(month, [a for a in before.assignments if a.slot_id in keep])
        if before.status in ("confirmed", "contacted"):
            repo.set_status(month, "draft")
    pairs = {p for p in before.ctx.availability if p[1] in keep}
    removed["availability"] = len(before.ctx.availability) - len(pairs)
    if removed["availability"]:
        repo.save_availability(month, pairs)
    blocks = {k: v for k, v in before.ctx.room_blocks.items() if k[1] in keep}
    removed["room_block"] = len(before.ctx.room_blocks) - len(blocks)
    if removed["room_block"] or gone:
        repo.save_room_blocks(month, blocks)
    return removed


def import_teacher_answers(repo: Repo, month: str, records: list[dict]) -> tuple[int, list[str]]:
    """回答した講師の分だけ、対応可能日を入れ直す(ほかの講師の分は残す)。フォームの1行を取り込むときに使う。"""
    return import_availability(repo, month, records, replace=False, per_teacher=True)


def import_availability(repo: Repo, month: str, records: list[dict], replace: bool = True,
                        per_teacher: bool = False) -> tuple[int, list[str]]:
    """対応可能日を取り込む。records の各行: {"name", "day", "period", "email"(任意)}。

    講師はメールアドレスで照合し、なければ名前で照合する(フォームの名前は自由記述で表記が揺れるため)。
    名前で照合できた講師のメールアドレスは覚えておき、次回からはメールアドレスで照合する。
    (取り込み件数, 注意点) を返す。
    """
    bundle = repo.load(month)
    ctx = bundle.ctx
    by_name = {_norm_name(t.name): t.teacher_id for t in ctx.teachers.values()}
    by_email = {t.email.lower(): t.teacher_id for t in ctx.teachers.values() if t.email}
    learned: dict[str, str] = {}
    ambiguous: set[str] = set()
    first, last = month_range(month)
    pairs: set[tuple[str, str]] = set() if replace else set(ctx.availability)
    unknown: set[str] = set()
    no_slot: set[str] = set()
    other_month: set[str] = set()
    bad = 0

    respondents: set[str] = set() if replace else set(ctx.respondents)
    cleared: set[str] = set()  # per_teacher のとき、前の答えを消した講師

    def find_teacher(rec) -> str | None:
        teacher_id = _find_teacher(rec)
        if per_teacher and teacher_id and teacher_id not in cleared:
            cleared.add(teacher_id)
            pairs.difference_update({p for p in pairs if p[0] == teacher_id})
        return teacher_id

    def _find_teacher(rec) -> str | None:
        email = str(rec.get("email") or "").strip().lower()
        teacher_id = by_email.get(email) if email else None
        if teacher_id is None:
            teacher_id = _match_name(_norm_name(rec["name"]), by_name, ambiguous)
            if teacher_id and email and not ctx.teachers[teacher_id].email:
                learned[teacher_id] = email
        if teacher_id is None:
            unknown.add(str(rec["name"]))
        return teacher_id

    for rec in records:
        if rec.get("respondent"):  # フォームに回答した講師(対応可の日がなくても)
            teacher_id = find_teacher(rec)
            if teacher_id:
                respondents.add(teacher_id)
            continue
        day = rec["day"] if isinstance(rec["day"], date) else _parse_day(rec["day"], month)
        periods = _parse_period(rec["period"])
        if day is None or not periods:
            bad += 1
            continue
        if not (first <= day <= last):
            other_month.add(f"{day.year}-{day.month:02d}")
            continue
        teacher_id = find_teacher(rec)
        if teacher_id is None:
            continue
        respondents.add(teacher_id)
        for period in periods:
            slot_id = slot_id_of(day, period)
            if slot_id in ctx.slots:
                pairs.add((teacher_id, slot_id))
            else:
                no_slot.add(f"{day.month}/{day.day} {PERIOD_LABEL[period]}")

    notes = []
    if other_month:
        notes.append(f"対象月({month})以外の日付の回答は読み飛ばしました。回答の日付は {'・'.join(sorted(other_month))} です。"
                     "画面上の対象月を合わせてから取り込んでください")
    if ambiguous:
        notes.append("同じ名字の講師が複数いて決められなかった名前:" + "、".join(sorted(ambiguous))
                     + "。マスターの講師名をフルネームにするか、メールアドレスを登録してください")
    unknown -= ambiguous
    if unknown:
        notes.append("講師マスターにない名前を読み飛ばしました:" + "、".join(sorted(unknown)))
    if no_slot:
        notes.append("開催枠として登録されていない日時を読み飛ばしました:" + "、".join(sorted(no_slot)))
    if bad:
        notes.append(f"日付または時間帯を読み取れない行が{bad}件ありました")
    before = len(ctx.availability) if not replace else 0
    if learned:
        rows = repo.read("teacher")
        for r in rows:
            if r["teacher_id"] in learned:
                r["email"] = learned[r["teacher_id"]]
        repo.replace("teacher", rows)
    repo.save_availability(month, pairs)
    repo.save_respondents(month, respondents)
    return len(pairs) - before, notes


def import_availability_from_book(repo: Repo, month: str, book: dict[str, list[list]]) -> tuple[int, list[str]]:
    """フォームの回答のスプレッドシート(Excel)から取り込む。"""
    rows = sheet_import.pick_sheet(book, sheet_import.FORM_SHEET) or next(iter(book.values()), [])
    records, notes = sheet_import.parse_form_rows(rows, month)
    n, more = import_availability(repo, month, records)
    return n, notes + more


# ---------------------------------------------------------------- F2: 調整共有シートからマスターを取り込む

def apply_genre_guesses(repo: Repo) -> tuple[int, list[str]]:
    """系統が決まっていない授業に、授業名から推定した系統を入れる(決まっている授業は変えない)。

    推定した系統がまだ系統マスターになければ足す。(入れた件数, 推定できなかった授業名) を返す。
    """
    genres = repo.read("genre")
    by_name = {g["name"]: g["genre_id"] for g in genres}
    courses = repo.read("course")
    changed, unknown, new_genres = 0, [], []
    for c in courses:
        if c.get("genre_id"):
            continue
        name = sheet_import.guess_genre(c["name"])
        if name is None:
            unknown.append(c["name"])
            continue
        if name not in by_name:
            by_name[name] = sheet_import.stable_id("g", name)
            new_genres.append({"genre_id": by_name[name], "name": name, "r5_target": True})
        c["genre_id"] = by_name[name]
        changed += 1
    if new_genres:
        repo.insert("genre", new_genres)
    if changed:
        repo.replace("course", courses)
    return changed, unknown


# 同じ時間に入れない授業の組の初期値(広報の先生のヒアリング)。マスター画面で直せる
DEFAULT_CONFLICTS = [("デジタルアニメ制作体験", "デジタルイラスト体験")]


def default_conflicts(courses: list[dict]) -> list[dict]:
    by_name = {"".join(str(r["name"]).split()): r["course_id"] for r in courses}
    return [{"course_id": by_name[a], "other_course_id": by_name[b]}
            for a, b in DEFAULT_CONFLICTS if a in by_name and b in by_name]


def import_masters(repo: Repo, course_rows: list[list], room_rows: list[list],
                   priority_rows: list[list] | None = None) -> tuple[dict[str, int], list[str]]:
    existing = {t: repo.read(t) for t in ("course", "teacher", "genre", "room")}
    result = sheet_import.parse_shared_sheet(course_rows, room_rows, existing)
    for table, rows in result.tables.items():
        repo.replace(table, rows)
    counts, notes = {t: len(r) for t, r in result.tables.items()}, result.notes
    if not repo.read("course_conflict"):
        rows = default_conflicts(result.tables.get("course", []))
        if rows:
            repo.insert("course_conflict", rows)
            counts["course_conflict"] = len(rows)
    if priority_rows is not None:
        courses = {r["course_id"]: r["name"] for r in result.tables["course"]
                   if solver.is_regular_course(r["name"])}
        genres = {r["genre_id"]: r["name"] for r in repo.read("genre")}
        rows, more = sheet_import.parse_priority_sheet(priority_rows, courses, genres)
        repo.replace("course_priority", rows)
        counts["course_priority"] = len(rows)
        notes = notes + more
        # 重点授業(黄色いマス)。画面で直した代わりの授業は、取り込み直しても残す
        keys = sheet_import.parse_key_courses(priority_rows, courses, rows)
        if keys:
            before = {r["course_id"]: r.get("substitute_course_id") for r in repo.read("key_course")}
            key_rows = [{"course_id": k, "substitute_course_id": before.get(k) or sub} for k, sub in keys.items()]
            repo.replace("key_course", key_rows)
            counts["key_course"] = len(key_rows)
            notes.append("重点授業(黄色いマス。2週続けて空けない):" + "、".join(
                courses[r["course_id"]] + (f"(入れられないときは{courses.get(r['substitute_course_id'], '?')})"
                                           if r["substitute_course_id"] else "") for r in key_rows))
        listed = {r["course_id"] for r in rows}
        missing = sorted(n for c, n in courses.items() if c not in listed)
        if missing:
            notes.append("優先度の表に載っていない授業(各系統の最下位として扱います【仮】):" + "、".join(missing))
    return counts, notes


def import_masters_from_book(repo: Repo, book: dict[str, list[list]]) -> tuple[dict[str, int], list[str]]:
    course_rows = sheet_import.pick_sheet(book, sheet_import.COURSE_SHEET)
    room_rows = sheet_import.pick_sheet(book, sheet_import.ROOM_SHEET)
    if course_rows is None or room_rows is None:
        raise ValueError("「体験授業一覧」と「教室」のシートが見つかりません。調整共有シートを選んでください")
    masters.backup(repo, "シートを取り込む前")
    out = import_masters(repo, course_rows, room_rows, sheet_import.pick_sheet(book, sheet_import.PRIORITY_SHEET))
    masters.backup(repo, "シートを取り込んだとき", initial=True)
    return out


def import_masters_from_sheet_raw(repo: Repo) -> tuple[dict[str, int], list[str]]:
    """Apps Script が sheet_raw に書き込んだ調整共有シートの行から取り込む。"""
    book: dict[str, list] = {}
    for r in sorted(repo.read("sheet_raw"), key=lambda r: (r["sheet_name"], r["row_no"] or 0)):
        book.setdefault(r["sheet_name"], []).append(json.loads(r["cells_json"] or "[]"))
    if not book:
        raise ValueError("調整共有シートの内容がまだ届いていません(Apps Script の設定を確認してください)")
    return import_masters_from_book(repo, book)


def parse_availability_csv(text: str) -> list[dict]:
    """CSV(講師名, 日付, 時間帯)を読む。1行目が見出しなら読み飛ばす。"""
    out = []
    for i, row in enumerate(csv.reader(io.StringIO(text.lstrip("﻿")))):
        if len(row) < 3 or (i == 0 and _parse_day(row[1], "2000-01") is None):
            continue
        out.append({"name": row[0], "day": row[1], "period": row[2]})
    return out


# ---------------------------------------------------------------- 過去の早見表(実績)の取り込み

def import_history_from_book(repo: Repo, book: dict[str, list[list]]) -> tuple[int, list[str]]:
    """体験授業早見表の Excel の各月のシートから、実際の割り当てを取り込む(取り込んだ月は置き換える)。

    案を作るとき「その講師がいつも受け持つ授業」「よく開く授業」を優先するのに使う。
    """
    teachers = repo.read("teacher")
    by_name = {_norm_name(t["name"]): t["teacher_id"] for t in teachers}
    courses = {c["course_id"]: c["name"] for c in repo.read("course")}
    taught: dict = {}
    for r in repo.read("teacher_course"):
        taught.setdefault(r["teacher_id"], set()).add(r["course_id"])
    rooms = {sheet_import.norm(r["name"]).lower(): r["room_id"] for r in repo.read("room")}
    titles = [t for t in book if sheet_import.is_quickref_sheet(t)]
    if not titles:
        raise ValueError("「202611」のような年月の名前のシートが見つかりません。体験授業早見表を選んでください")
    total, unknown_t, unknown_c = 0, set(), set()
    for title in sorted(titles):
        rows = []
        for rec in sheet_import.parse_quickref(book[title], title):
            tid = _match_name(_norm_name(rec["teacher"]), by_name, set())
            cid = sheet_import.match_course(rec["course"], courses, prefer=taught.get(tid))
            if tid is None:
                unknown_t.add(rec["teacher"])
            if cid is None:
                unknown_c.add(rec["course"])
            if tid and cid:
                rows.append({"day": rec["day"], "period": rec["period"], "course_id": cid, "teacher_id": tid,
                             "room_id": rooms.get(sheet_import.norm(rec["room"]).lower())})
        ym = title.strip()
        first, last = month_range(f"{ym[:4]}-{ym[4:]}")
        repo.replace("history", rows, "day >= ? AND day <= ?", [first, last])
        total += len(rows)
    notes = []
    if unknown_t:
        notes.append(f"講師マスターと照合できない講師名が{len(unknown_t)}件あり、その行は読み飛ばしました")
    if unknown_c:
        notes.append("体験授業マスターと照合できない授業名を読み飛ばしました:" + "、".join(sorted(unknown_c)))
    return total, notes


# ---------------------------------------------------------------- 過去の割り当ての取り込み(検証用)

def import_assignments_csv(repo: Repo, month: str, text: str) -> tuple[int, list[str]]:
    """過去の実際の割り当て(日付, 時間帯, 体験授業, 講師, 教室)を取り込み、ルールをかけられるようにする。"""
    ctx = repo.load(month).ctx
    teachers = {_norm_name(t.name): t.teacher_id for t in ctx.teachers.values()}
    courses = {c.name.strip(): c.course_id for c in ctx.courses.values()}
    rooms = {name.strip().removesuffix("教室"): rid for rid, name in ctx.rooms.items()}
    plan: list[Assignment] = []
    notes: list[str] = []

    for i, row in enumerate(csv.reader(io.StringIO(text.lstrip("﻿"))), start=1):
        if len(row) < 5:
            continue
        day, periods = _parse_day(row[0], month), _parse_period(row[1])
        if day is None or len(periods) != 1:
            if i > 1:
                notes.append(f"{i}行目:日付または時間帯を読み取れません")
            continue
        slot_id = slot_id_of(day, periods[0])
        teacher_id = teachers.get(_norm_name(row[3]))
        course_id = courses.get(row[2].strip())
        room_id = rooms.get(row[4].strip().removesuffix("教室"))
        missing = [label for label, v in (("開催枠", slot_id in ctx.slots), ("体験授業", course_id),
                                          ("講師", teacher_id), ("教室", room_id)) if not v]
        if missing:
            notes.append(f"{i}行目:{'・'.join(missing)}が登録されていないため読み飛ばしました")
            continue
        plan.append(Assignment(solver.new_id(), slot_id, course_id, teacher_id, room_id, manual=True))

    if plan:
        reasons.fill_reasons(plan, ctx)
        repo.save_assignments(month, plan)
        repo.save_messages(month, [])
        repo.set_status(month, "draft")
    return len(plan), notes


def export_csv(assignments: list[Assignment], ctx: Context) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["日付", "時間帯", "体験授業", "講師", "教室"])
    for a in assignments:
        slot = ctx.slots.get(a.slot_id)
        if slot:
            w.writerow([slot.day.isoformat(), PERIOD_LABEL[slot.period], ctx.course_name(a.course_id),
                        ctx.teacher_name(a.teacher_id), ctx.room_name(a.room_id)])
    return "﻿" + buf.getvalue()
