"""マスターを「授業」1つ分にまとめて読み書きする。控えを取り、いつでも前の状態に戻せるようにする。

表は授業・講師・教室・ソフトの組み合わせごとに分かれているが、先生は1枚の画面で直す。
"""
from __future__ import annotations

import json
from datetime import date

from . import solver
from .data_access import MASTER_TABLES, Repo
from .models import BACKUP, MAIN, Context
from .proposal import _dump, now
from .schema import TABLES
from .sheet_import import norm, stable_id
from .solver import new_id

KEEP_BACKUPS = 10  # 残しておく控えの数(「最初の状態」は別に必ず残す)


class MasterError(ValueError):
    """先生に見せる、入力の直してほしいところ。"""


# ---------------------------------------------------------------- 並び順

def ordered(rows: list[dict]) -> list[dict]:
    """決まっている順(取り込んだシートの順、足したものは下)。順番のない行は、その後ろに名前順。"""
    return sorted(rows, key=lambda r: (r.get("sort_order") is None, r.get("sort_order") or 0, str(r["name"] or "")))


# ---------------------------------------------------------------- 控え

def _snapshot(repo: Repo) -> dict[str, list[dict]]:
    return {t: repo.read(t) for t in MASTER_TABLES}


def backup(repo: Repo, label: str, initial: bool = False) -> None:
    """今のマスターの控えを取る。initial は「最初の状態」(1つだけ。シートを入れたときに置き換わる)。"""
    data = _snapshot(repo)
    if not (data["course"] or data["teacher"] or data["room"]):
        return
    have = repo.read("master_backup")
    if not any(b["initial"] for b in have):
        initial = True
    if initial:
        repo.delete("master_backup", "initial = ?", [True])
    repo.insert("master_backup", [{"backup_id": new_id(), "saved_at": now(), "label": label,
                                   "initial": initial, "data_json": _dump(data)}])
    normal = sorted((b for b in have if not b["initial"]), key=lambda b: b["saved_at"], reverse=True)
    for old in normal[KEEP_BACKUPS - (0 if initial else 1):]:
        repo.delete("master_backup", "backup_id = ?", [old["backup_id"]])


def list_backups(repo: Repo) -> list[dict]:
    """「最初の状態」を先頭に、あとは新しい順。"""
    rows = sorted(repo.read("master_backup"), key=lambda b: b["saved_at"], reverse=True)
    return sorted(rows, key=lambda b: not b["initial"])


def restore(repo: Repo, backup_id: str) -> dict:
    """控えの状態に戻す。戻す前の状態も控えに残すので、戻したこと自体もやり直せる。"""
    hit = next((b for b in repo.read("master_backup") if b["backup_id"] == backup_id), None)
    if hit is None:
        raise MasterError("その控えが見つかりません。画面を開き直してください")
    data = json.loads(hit["data_json"])
    backup(repo, "元に戻す前")
    emails = {r["teacher_id"]: r["email"] for r in repo.read("teacher") if r["email"]}
    for table in MASTER_TABLES:
        dates = [c for c, typ in TABLES[table] if typ == "DATE"]
        rows = data.get(table, [])
        for r in rows:
            for c in dates:
                r[c] = date.fromisoformat(r[c]) if r.get(c) else None
            if table == "teacher" and not r.get("email"):  # 控えのあとで覚えたメールアドレスは消さない
                r["email"] = emails.get(r["teacher_id"])
        repo.replace(table, rows)
    return hit


# ---------------------------------------------------------------- 授業

def course_detail(repo: Repo, course_id: str) -> dict:
    """授業1つ分の設定。講師と教室は優先する順。"""
    course = next((c for c in repo.read("course") if c["course_id"] == course_id), None)
    if course is None:
        raise MasterError("その授業が見つかりません。画面を開き直してください")
    mine = [course_id]
    rank = {r["teacher_id"]: r["rank"] for r in repo.read("teacher_priority", "course_id = ?", mine)}
    names = {t["teacher_id"]: t["name"] for t in repo.read("teacher")}
    teachers = {r["teacher_id"] for r in repo.read("teacher_course", "course_id = ?", mine)} & set(names)
    rooms = sorted(repo.read("course_room", "course_id = ?", mine),
                   key=lambda r: (r["sort_order"] is None, r["sort_order"] or 0))
    pairs = repo.read("course_conflict", "course_id = ? OR other_course_id = ?", mine * 2)
    return {
        "name": course["name"], "genre_id": course["genre_id"], "capacity": course["capacity"],
        "note": course["note"] or "",
        "teachers": sorted(teachers, key=lambda t: (rank.get(t) is None, rank.get(t) or 0, names[t])),
        "main": [r["room_id"] for r in rooms if r["priority"] != BACKUP],
        "backup": [r["room_id"] for r in rooms if r["priority"] == BACKUP],
        "software": sorted(r["software_id"] for r in repo.read("course_software", "course_id = ?", mine)),
        "conflicts": sorted({r["other_course_id"] if r["course_id"] == course_id else r["course_id"] for r in pairs}),
    }


EMPTY_COURSE = {"name": "", "genre_id": None, "capacity": None, "note": "", "teachers": [], "main": [],
                "backup": [], "software": [], "conflicts": []}


def save_course(repo: Repo, course_id: str | None, new: dict) -> str:
    """授業1つ分をまとめて保存する。course_id が None なら、一覧のいちばん下に足す。変わった表だけ書く。"""
    new = {**EMPTY_COURSE, **new}
    new["name"] = " ".join(str(new["name"] or "").split())
    new["note"] = str(new["note"] or "").strip()
    rows = ordered(repo.read("course"))
    if not new["name"]:
        raise MasterError("体験授業名を入れてください")
    if any(norm(r["name"]) == norm(new["name"]) and r["course_id"] != course_id for r in rows):
        raise MasterError(f"「{new['name']}」はすでにあります")
    both = set(new["main"]) & set(new["backup"])
    if both:
        names = {r["room_id"]: r["name"] for r in repo.read("room")}
        raise MasterError("、".join(sorted(names.get(r, r) for r in both)) + "が「優先」と「予備」の両方に入っています")

    old = course_detail(repo, course_id) if course_id else EMPTY_COURSE
    if course_id and all(new[k] == old[k] if k not in ("software", "conflicts") else set(new[k]) == set(old[k])
                         for k in EMPTY_COURSE):
        return course_id  # 何も変わっていない
    backup(repo, f"「{new['name']}」を{'直す' if course_id else '足す'}前")

    cid = course_id
    if cid is None:
        cid = stable_id("c", norm(new["name"]))
        if any(r["course_id"] == cid for r in rows):  # 名前を変えた授業が、前の名前の ID を持っている
            cid = f"c_{new_id()}"
        rows.append({"course_id": cid})
    base = ("name", "genre_id", "capacity", "note")
    if course_id is None or any(new[k] != old[k] for k in base):
        for i, r in enumerate(rows):
            r["sort_order"] = i
            if r["course_id"] == cid:
                r.update({k: new[k] for k in base})
        repo.replace("course", rows)
    if course_id and old["genre_id"] and new["genre_id"] != old["genre_id"]:
        # 前の系統の順位が残ると、前の系統の授業としても扱われ続ける
        repo.delete("course_priority", "course_id = ? AND genre_id = ?", [cid, old["genre_id"]])

    def put(table, made):
        repo.replace(table, made, "course_id = ?", [cid])

    if new["teachers"] != old["teachers"]:
        put("teacher_course", [{"teacher_id": t, "course_id": cid} for t in new["teachers"]])
        put("teacher_priority", [{"course_id": cid, "teacher_id": t, "rank": i}
                                 for i, t in enumerate(new["teachers"], start=1)])
    if (new["main"], new["backup"]) != (old["main"], old["backup"]):
        listed = [(r, MAIN) for r in new["main"]] + [(r, BACKUP) for r in new["backup"]]
        put("course_room", [{"course_id": cid, "room_id": r, "priority": p, "sort_order": i}
                            for i, (r, p) in enumerate(listed)])
    if set(new["software"]) != set(old["software"]):
        put("course_software", [{"course_id": cid, "software_id": s} for s in new["software"]])
    if set(new["conflicts"]) != set(old["conflicts"]):
        repo.replace("course_conflict", [{"course_id": cid, "other_course_id": o} for o in new["conflicts"] if o != cid],
                     "course_id = ? OR other_course_id = ?", [cid, cid])
    return cid


def delete_course(repo: Repo, course_id: str) -> str:
    """授業を消す。割り当てに出てくる授業は、前の月の表で名前が出なくなるので消さない。"""
    name = course_detail(repo, course_id)["name"]
    if repo.read("assignment", "course_id = ?", [course_id]):
        raise MasterError("割り当てで使っているので消せません。今後開かないときは、担当の講師を全員外してください")
    backup(repo, f"「{name}」を消す前")
    for table in ("course", "teacher_course", "teacher_priority", "course_priority", "course_room", "course_software"):
        repo.delete(table, "course_id = ?", [course_id])
    repo.delete("course_conflict", "course_id = ? OR other_course_id = ?", [course_id] * 2)
    repo.delete("key_course", "course_id = ?", [course_id])
    if any(r["substitute_course_id"] == course_id for r in repo.read("key_course")):
        repo.replace("key_course", [{**r, "substitute_course_id": None if r["substitute_course_id"] == course_id
                                     else r["substitute_course_id"]} for r in repo.read("key_course")])
    return name


def course_problems(ctx: Context, course_id: str, day: date) -> list[str]:
    """このままでは案に入らない理由。"""
    out = []
    if not any(course_id in cs and t in ctx.teachers and ctx.teachers[t].active
               for t, cs in ctx.teacher_courses.items()):
        out.append("講師がいない")
    annex = solver.annex_rooms(ctx)
    if not any(solver.room_ok(ctx, r, course_id, day, annex) for r in ctx.rooms):
        out.append("使える教室がない")
    return out
