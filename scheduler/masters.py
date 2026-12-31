"""マスターを「授業」「講師」「教室」「系統の優先度」の1つ分にまとめて読み書きする。控えを取り、いつでも前の状態に戻せるようにする。

表は授業・講師・教室・ソフトの組み合わせごとに分かれているが、先生は1枚の画面で直す。
"""
from __future__ import annotations

import json
import re
from datetime import date

from . import solver
from .data_access import MASTER_TABLES, Repo
from .models import BACKUP, MAIN, Context
from .proposal import _dump, now
from .schema import TABLES
from .sheet_import import norm, norm_name, soft_key, stable_id
from .solver import new_id

KEEP_BACKUPS = 10  # 残しておく控えの数(「最初の状態」は別に必ず残す)


class MasterError(ValueError):
    """先生に見せる、入力の直してほしいところ。"""


def today_jst() -> date:
    """日本の今日。Databricks の中は UTC で動くので、朝9時まで前の日になるのを防ぐ。"""
    return date.fromisoformat(now()[:10])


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


# ---------------------------------------------------------------- 共通

def _check_name(rows: list[dict], table: str, own_id: str | None, name: str, what: str, key=norm) -> None:
    if not name:
        raise MasterError(f"{what}を入れてください")
    if any(key(r["name"]) == key(name) and r[f"{table}_id"] != own_id for r in rows):
        raise MasterError(f"「{name}」はすでにあります")


def _new_id(rows: list[dict], table: str, key: str) -> str:
    """名前から作る ID。名前を変えた行が前の名前の ID を持っていたら、別の ID にする。"""
    made = stable_id(table[0], key)
    return f"{table[0]}_{new_id()}" if any(r[f"{table}_id"] == made for r in rows) else made


def _put_row(repo: Repo, table: str, rows: list[dict], row_id: str, values: dict) -> None:
    """1行を直す。なければいちばん下に足す。並び順もここで決まる。"""
    if all(r[f"{table}_id"] != row_id for r in rows):
        rows = [*rows, {f"{table}_id": row_id}]
    repo.replace(table, [{**r, "sort_order": i, **(values if r[f"{table}_id"] == row_id else {})}
                         for i, r in enumerate(rows)])


def _put_teachers(repo: Repo, course_id: str, teachers: list[str]) -> None:
    """授業を担当する講師を、優先する順に入れる。"""
    repo.replace("teacher_course", [{"teacher_id": t, "course_id": course_id} for t in teachers],
                 "course_id = ?", [course_id])
    repo.replace("teacher_priority", [{"course_id": course_id, "teacher_id": t, "rank": i}
                                      for i, t in enumerate(teachers, start=1)], "course_id = ?", [course_id])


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
    keys = repo.read("key_course", "course_id = ?", mine)
    pairs = repo.read("course_conflict", "course_id = ? OR other_course_id = ?", mine * 2)
    return {
        "name": course["name"], "genre_id": course["genre_id"], "capacity": course["capacity"],
        "note": course["note"] or "",
        "teachers": sorted(teachers, key=lambda t: (rank.get(t) is None, rank.get(t) or 0, names[t])),
        "main": [r["room_id"] for r in rooms if r["priority"] != BACKUP],
        "backup": [r["room_id"] for r in rooms if r["priority"] == BACKUP],
        "software": sorted(r["software_id"] for r in repo.read("course_software", "course_id = ?", mine)),
        "conflicts": sorted({r["other_course_id"] if r["course_id"] == course_id else r["course_id"] for r in pairs}),
        "key": bool(keys), "substitute": keys[0]["substitute_course_id"] if keys else None,
    }


EMPTY_COURSE = {"name": "", "genre_id": None, "capacity": None, "note": "", "teachers": [], "main": [],
                "backup": [], "software": [], "conflicts": [], "key": False, "substitute": None}


def save_course(repo: Repo, course_id: str | None, new: dict) -> str:
    """授業1つ分をまとめて保存する。course_id が None なら、一覧のいちばん下に足す。変わった表だけ書く。"""
    new = {**EMPTY_COURSE, **new}
    new["name"] = " ".join(str(new["name"] or "").split())
    new["note"] = str(new["note"] or "").strip()
    new["substitute"] = (new["substitute"] or None) if new["key"] else None
    rows = ordered(repo.read("course"))
    _check_name(rows, "course", course_id, new["name"], "体験授業名")
    both = set(new["main"]) & set(new["backup"])
    if both:
        names = {r["room_id"]: r["name"] for r in repo.read("room")}
        raise MasterError("、".join(sorted(names.get(r, r) for r in both)) + "が「優先」と「予備」の両方に入っています")

    old = course_detail(repo, course_id) if course_id else EMPTY_COURSE
    if course_id and all(new[k] == old[k] if k not in ("software", "conflicts") else set(new[k]) == set(old[k])
                         for k in EMPTY_COURSE):
        return course_id  # 何も変わっていない
    backup(repo, f"「{new['name']}」を{'直す' if course_id else '足す'}前")

    cid = course_id or _new_id(rows, "course", norm(new["name"]))
    base = ("name", "genre_id", "capacity", "note")
    if course_id is None or any(new[k] != old[k] for k in base):
        _put_row(repo, "course", rows, cid, {k: new[k] for k in base})
    if course_id and old["genre_id"] and new["genre_id"] != old["genre_id"]:
        # 前の系統の順位が残ると、前の系統の授業としても扱われ続ける
        repo.delete("course_priority", "course_id = ? AND genre_id = ?", [cid, old["genre_id"]])

    def put(table, made):
        repo.replace(table, made, "course_id = ?", [cid])

    if new["teachers"] != old["teachers"]:
        _put_teachers(repo, cid, new["teachers"])
    if (new["main"], new["backup"]) != (old["main"], old["backup"]):
        listed = [(r, MAIN) for r in new["main"]] + [(r, BACKUP) for r in new["backup"]]
        put("course_room", [{"course_id": cid, "room_id": r, "priority": p, "sort_order": i}
                            for i, (r, p) in enumerate(listed)])
    if set(new["software"]) != set(old["software"]):
        put("course_software", [{"course_id": cid, "software_id": s} for s in new["software"]])
    if set(new["conflicts"]) != set(old["conflicts"]):
        repo.replace("course_conflict", [{"course_id": cid, "other_course_id": o} for o in new["conflicts"] if o != cid],
                     "course_id = ? OR other_course_id = ?", [cid, cid])
    if (new["key"], new["substitute"]) != (old["key"], old["substitute"]):
        put("key_course", [{"course_id": cid, "substitute_course_id": new["substitute"]}] if new["key"] else [])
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


# ---------------------------------------------------------------- 講師

EMPTY_TEACHER = {"name": "", "active": True, "email": "", "courses": []}


def _find(repo: Repo, table: str, row_id: str, what: str) -> dict:
    row = next((r for r in repo.read(table) if r[f"{table}_id"] == row_id), None)
    if row is None:
        raise MasterError(f"その{what}が見つかりません。画面を開き直してください")
    return row


def teacher_detail(repo: Repo, teacher_id: str) -> dict:
    row = _find(repo, "teacher", teacher_id, "講師")
    mine = {r["course_id"] for r in repo.read("teacher_course", "teacher_id = ?", [teacher_id])}
    return {"name": row["name"], "active": row["active"] is not False, "email": row["email"] or "",
            "courses": [c["course_id"] for c in ordered(repo.read("course")) if c["course_id"] in mine]}


def save_teacher(repo: Repo, teacher_id: str | None, new: dict) -> str:
    """講師1人分をまとめて保存する。新しく担当する授業では、優先順のいちばん下に入る。"""
    new = {**EMPTY_TEACHER, **new}
    new["name"] = " ".join(str(new["name"] or "").split()).removesuffix("先生").strip()
    new["email"] = str(new["email"] or "").strip()
    rows = ordered(repo.read("teacher"))
    _check_name(rows, "teacher", teacher_id, new["name"], "名前", norm_name)
    if new["email"] and any((r["email"] or "").lower() == new["email"].lower() and r["teacher_id"] != teacher_id
                            for r in rows):
        raise MasterError("そのメールアドレスは、ほかの講師に登録されています")
    old = teacher_detail(repo, teacher_id) if teacher_id else EMPTY_TEACHER
    if teacher_id and {**new, "courses": set(new["courses"])} == {**old, "courses": set(old["courses"])}:
        return teacher_id
    backup(repo, f"「{new['name']}」を{'直す' if teacher_id else '足す'}前")
    tid = teacher_id or _new_id(rows, "teacher", norm_name(new["name"]))
    if teacher_id is None or any(new[k] != old[k] for k in ("name", "active", "email")):
        _put_row(repo, "teacher", rows, tid,
                 {"name": new["name"], "active": bool(new["active"]), "email": new["email"] or None})
    for cid in sorted(set(new["courses"]) ^ set(old["courses"])):
        have = [t for t in course_detail(repo, cid)["teachers"] if t != tid]
        _put_teachers(repo, cid, have + [tid] if cid in new["courses"] else have)
    return tid


def delete_teacher(repo: Repo, teacher_id: str) -> str:
    name = _find(repo, "teacher", teacher_id, "講師")["name"]
    if any(repo.read(t, "teacher_id = ?", [teacher_id]) for t in ("assignment", "availability", "respondent")):
        raise MasterError("割り当てかフォームの回答に出てくるので消せません。代わりに「在籍中」を外してください")
    backup(repo, f"「{name}」を消す前")
    for table in ("teacher", "teacher_course", "teacher_priority"):
        repo.delete(table, "teacher_id = ?", [teacher_id])
    return name


# ---------------------------------------------------------------- 教室

EMPTY_ROOM = {"name": "", "usable": True, "software": [], "new_software": "", "confirm": False,
              "confirmed": "", "alternatives": [], "alt_until": "", "alt_note": ""}


def _iso(d) -> str:
    return d.isoformat() if d else ""


def _date(text) -> date | None:
    """「2027-02-28」「2027/2/28」を日付にする。空なら None。"""
    text = str(text or "").strip()
    if not text:
        return None
    try:
        return date(*(int(x) for x in re.split(r"[-/]", text)))
    except (TypeError, ValueError):
        raise MasterError(f"日付は 2027-02-28 の形で入れてください(入力:{text})")


def room_detail(repo: Repo, room_id: str) -> dict:
    """教室1つ分の設定。"""
    row = _find(repo, "room", room_id, "教室")
    names = {s["software_id"]: s["name"] for s in repo.read("software")}
    soft = sorted(repo.read("room_software", "room_id = ?", [room_id]),
                  key=lambda r: names.get(r["software_id"], ""))
    alts = repo.read("room_alternative", "room_id = ?", [room_id])
    checked = [r["confirmed_on"] for r in soft]
    return {
        "name": row["name"], "usable": row["usable"] is not False,
        "software": list(dict.fromkeys(r["software_id"] for r in soft)),
        "new_software": "", "confirm": False,
        "confirmed": "" if not checked else "まだ確認していないソフトがあります" if None in checked
                     else f"最後に確認した日:{min(checked).isoformat()}",
        "alternatives": [r["alt_room_id"] for r in alts],
        "alt_until": _iso(alts[0]["valid_until"]) if alts else "", "alt_note": (alts[0]["note"] or "") if alts else "",
    }


def save_room(repo: Repo, room_id: str | None, new: dict, today: date | None = None) -> str:
    """教室1つ分をまとめて保存する。new_software は一覧にないソフトの名前(「、」区切り)。"""
    now_day = today or today_jst()
    new = {**EMPTY_ROOM, **new}
    new["name"] = " ".join(str(new["name"] or "").split())
    new["alt_note"] = str(new["alt_note"] or "").strip()
    rows = ordered(repo.read("room"))
    _check_name(rows, "room", room_id, new["name"], "教室名")
    if not new["usable"] and not any(r["usable"] is not False and r["room_id"] != room_id for r in rows):
        raise MasterError("使う教室を1つは残してください")
    if room_id in new["alternatives"]:
        raise MasterError("代わりの教室に、この教室自身は選べません")
    known = {soft_key(s["name"]): s["software_id"] for s in repo.read("software")}
    added = []
    software = list(new["software"])
    for name in filter(None, (x.strip() for x in re.split(r"[,、，\n]", str(new["new_software"] or "")))):
        sid = known.get(soft_key(name))
        if sid is None:
            sid = known[soft_key(name)] = stable_id("s", soft_key(name))
            added.append({"software_id": sid, "name": name})
        if sid not in software:
            software.append(sid)
    new["alt_until"] = _iso(_date(new["alt_until"]))

    old = room_detail(repo, room_id) if room_id else EMPTY_ROOM
    base_changed = room_id is None or (new["name"], new["usable"]) != (old["name"], old["usable"])
    soft_changed = bool(added) or new["confirm"] or set(software) != set(old["software"])
    alt_keys = ("alternatives", "alt_until", "alt_note")
    alt_changed = any((new[k] or type(old[k])()) != old[k] for k in alt_keys)
    if not (base_changed or soft_changed or alt_changed):
        return room_id
    backup(repo, f"教室「{new['name']}」を{'直す' if room_id else '足す'}前")
    rid = room_id or _new_id(rows, "room", norm(new["name"]))
    if base_changed:
        _put_row(repo, "room", rows, rid, {"name": new["name"], "usable": bool(new["usable"])})
    if soft_changed:
        repo.insert("software", added)
        before = {r["software_id"]: r["confirmed_on"] for r in repo.read("room_software", "room_id = ?", [rid])}
        repo.replace("room_software", [
            {"room_id": rid, "software_id": s, "valid_from": None, "valid_to": None,
             "confirmed_on": now_day if new["confirm"] or s not in before else before[s]}
            for s in software], "room_id = ?", [rid])
    if alt_changed:
        kept = {r["alt_room_id"]: r for r in repo.read("room_alternative", "room_id = ?", [rid])}
        same = (new["alt_until"] or "", new["alt_note"]) == (old["alt_until"], old["alt_note"])
        repo.replace("room_alternative", [
            kept[a] if same and a in kept else
            {"room_id": rid, "alt_room_id": a, "valid_until": _date(new["alt_until"]), "note": new["alt_note"]}
            for a in new["alternatives"]], "room_id = ?", [rid])
    return rid


def rooms_to_check(ctx: Context, today: date) -> list[str]:
    """ソフトの確認をお願いする月に、今月まだ確認していない教室。ほかの月は空。使わない教室とソフトのない教室は数えない。"""
    if str(today.month) not in ctx.settings.check_months.split(","):
        return []
    first = today.replace(day=1)
    late = {rs.room_id for rs in ctx.room_software if rs.confirmed_on is None or rs.confirmed_on < first}
    return sorted(late & set(ctx.rooms), key=ctx.room_name)


def delete_room(repo: Repo, room_id: str) -> str:
    name = _find(repo, "room", room_id, "教室")["name"]
    if any(repo.read(t, "room_id = ?", [room_id]) for t in ("assignment", "room_block")):
        raise MasterError("割り当てか「使えない日」に出てくるので消せません。代わりに「使う」を外してください")
    if not any(r["usable"] is not False and r["room_id"] != room_id for r in repo.read("room")):
        raise MasterError("使う教室を1つは残してください")
    backup(repo, f"教室「{name}」を消す前")
    for table in ("room", "room_software", "course_room"):
        repo.delete(table, "room_id = ?", [room_id])
    repo.delete("room_alternative", "room_id = ? OR alt_room_id = ?", [room_id] * 2)
    return name


# ---------------------------------------------------------------- 系統ごとの授業の優先度

EMPTY_GENRE = {"name": "", "items": []}


def genre_detail(repo: Repo, genre_id: str) -> dict:
    """系統1つ分。items は優先する順の授業で、tie は「上の授業と同じ順位」。"""
    row = _find(repo, "genre", genre_id, "系統")
    courses = {c["course_id"] for c in repo.read("course")}
    ranks: dict[str, int] = {}
    for r in repo.read("course_priority", "genre_id = ?", [genre_id]):
        if r["rank"] is not None and r["course_id"] in courses:
            ranks[r["course_id"]] = min(int(r["rank"]), ranks.get(r["course_id"], int(r["rank"])))
    line = sorted(ranks, key=lambda c: ranks[c])  # 同じ順位の中は、書かれていた順
    return {"name": row["name"], "items": [{"id": c, "tie": i > 0 and ranks[c] == ranks[line[i - 1]]}
                                           for i, c in enumerate(line)]}


def save_genre(repo: Repo, genre_id: str | None, new: dict) -> str:
    new = {**EMPTY_GENRE, **new}
    new["name"] = " ".join(str(new["name"] or "").split())
    items = [{"id": x["id"], "tie": bool(x["tie"]) and i > 0} for i, x in enumerate(new["items"] or [])]
    rows = repo.read("genre")
    _check_name(rows, "genre", genre_id, new["name"], "系統名")
    old = genre_detail(repo, genre_id) if genre_id else EMPTY_GENRE
    if genre_id and (new["name"], items) == (old["name"], old["items"]):
        return genre_id
    backup(repo, f"系統「{new['name']}」を{'直す' if genre_id else '足す'}前")
    gid = genre_id or _new_id(rows, "genre", norm(new["name"]))
    if genre_id is None:
        repo.insert("genre", [{"genre_id": gid, "name": new["name"], "r5_target": True}])
    elif new["name"] != old["name"]:
        repo.replace("genre", [{**r, "name": new["name"]} if r["genre_id"] == gid else r for r in rows])
    if items != old["items"]:
        rank, out = 0, []
        for x in items:
            rank += 0 if x["tie"] else 1
            out.append({"genre_id": gid, "course_id": x["id"], "rank": rank})
        repo.replace("course_priority", out, "genre_id = ?", [gid])
    return gid


def delete_genre(repo: Repo, genre_id: str) -> str:
    name = _find(repo, "genre", genre_id, "系統")["name"]
    if repo.read("course", "genre_id = ?", [genre_id]):
        raise MasterError("この系統の授業があるので消せません。先に「授業」で別の系統に変えてください")
    if any(genre_id in str(r["genre_id"] or "").split(",") for r in repo.read("day_focus")):
        raise MasterError("「優先して入れたい系統」に選んだ日があるので消せません")
    backup(repo, f"系統「{name}」を消す前")
    for table in ("genre", "course_priority"):
        repo.delete(table, "genre_id = ?", [genre_id])
    repo.delete("genre_substitute", "genre_id = ? OR substitute_genre_id = ?", [genre_id] * 2)
    return name


def move_item(items: list[dict], i: int, step: int) -> list[dict]:
    """優先順の i 番目を上(-1)か下(1)へ動かす。0 なら外す。「上と同じ順位」の印は場所に付いたまま。"""
    ids, ties = [x["id"] for x in items], [x["tie"] for x in items]
    if step == 0:
        ids.pop(i)
        ties.pop(i + 1 if i + 1 < len(ties) else i)
    elif 0 <= i + step < len(ids):
        ids[i], ids[i + step] = ids[i + step], ids[i]
    return [{"id": c, "tie": t and k > 0} for k, (c, t) in enumerate(zip(ids, ties))]
