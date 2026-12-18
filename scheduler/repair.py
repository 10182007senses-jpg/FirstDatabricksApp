"""1つの枠だけを直す(spec/SPEC-ai-agent.md 4.5)。欠席の代わりの先生、使えなくなった教室の代わりの教室を探す。

その枠以外の割り当ては動かさない。選び方は案を作るときと同じ(講師の優先順位、授業の順位、優先・予備の教室)。
決めた変更でルール違反(check_must)が新しく出る候補は使わない。見つからなければ「外す」にする。
戻り値は proposal の変更(set_assignment)と、人が読む説明。
"""
from __future__ import annotations

from . import proposal, rules
from .models import MAIN, Assignment, Context
from .solver import annex_rooms, room_ok


def _find(assignments: list[Assignment], assignment_id: str) -> Assignment:
    for a in assignments:
        if a.assignment_id == assignment_id:
            return a
    raise proposal.ProposalError(f"割り当て {assignment_id} が見つかりません")


def _no_new_violation(change: dict, assignments: list[Assignment], ctx: Context, base: int) -> bool:
    plan, c2 = proposal.simulate([change], assignments, ctx)
    return len(rules.check_must(plan, c2)) <= base


def substitute_teacher(assignments: list[Assignment], ctx: Context, assignment_id: str, reason: str = "") -> dict:
    """その割り当ての先生が来られないときの代わり。ctx の対応可能日からは、来られない先生をもう外しておく。

    1. 同じ授業を受け持てる、空いている先生(講師の優先順位の順)
    2. いなければ、空いている先生が受け持てる別の授業を同じ教室で。
       同じ系統(ジャンル)の授業を先に探し、その中では授業の順位 → 講師の優先順位
    3. それもなければ外す
    """
    a = _find(assignments, assignment_id)
    day = ctx.slots[a.slot_id].day
    in_slot = [x for x in assignments if x.slot_id == a.slot_id and x is not a]
    busy = {x.teacher_id for x in in_slot} | {a.teacher_id}
    free = [t for t, s in ctx.availability
            if s == a.slot_id and t not in busy and t in ctx.teachers and ctx.teachers[t].active]
    base = len(rules.check_must([x for x in assignments if x is not a], ctx))
    absent = ctx.teacher_name(a.teacher_id)

    same = sorted((t for t in free if a.course_id in ctx.teacher_courses.get(t, set())),
                  key=lambda t: ctx.teacher_order(a.course_id, t))
    for t in same:
        ch = {"op": "set_assignment", "assignment_id": a.assignment_id, "teacher_id": t,
              "reason": f"{absent}先生の代わり。{reason}".strip()}
        if _no_new_violation(ch, assignments, ctx, base):
            return {"changes": [ch], "summary": f"{ctx.course_name(a.course_id)}を{ctx.teacher_name(t)}先生に替える"}

    others = {x.course_id for x in in_slot}
    genres = ctx.course_genres(a.course_id)
    annex = annex_rooms(ctx)
    options = []
    for t in free:
        for c in ctx.teacher_courses.get(t, set()):
            if c in others or ctx.conflicts(c, others) or not room_ok(ctx, a.room_id, c, day, annex):
                continue
            same_genre = 0 if ctx.course_genres(c) & genres else 1
            options.append((same_genre, ctx.course_order(c, ctx.focus_genres(day) or None), ctx.teacher_order(c, t),
                            t, c))
    for *_, t, c in sorted(options):
        ch = {"op": "set_assignment", "assignment_id": a.assignment_id, "teacher_id": t, "course_id": c,
              "reason": f"{absent}先生が来られないため、同じ教室で別の授業にする。{reason}".strip()}
        if _no_new_violation(ch, assignments, ctx, base):
            return {"changes": [ch], "summary": f"{ctx.course_name(a.course_id)}をやめて、"
                                                f"{ctx.teacher_name(t)}先生の{ctx.course_name(c)}にする"}

    return {"changes": [{"op": "set_assignment", "assignment_id": a.assignment_id, "remove": True}],
            "summary": f"代わりの先生がいないので、{ctx.course_name(a.course_id)}を外す"}


def relocate_room(assignments: list[Assignment], ctx: Context, assignment_id: str, reason: str = "") -> dict:
    """その割り当ての教室が使えなくなったときの代わりの教室。ctx の使えない教室には、もう足しておく。"""
    a = _find(assignments, assignment_id)
    day = ctx.slots[a.slot_id].day
    used = {x.room_id for x in assignments if x.slot_id == a.slot_id and x is not a}
    annex = annex_rooms(ctx)
    base = len(rules.check_must([x for x in assignments if x is not a], ctx))

    def order(r):
        pri = ctx.room_priority(a.course_id, r, day)
        return (0 if pri == MAIN else 1 if pri else 2, ctx.room_name(r))

    rooms = sorted((r for r in ctx.rooms if r != a.room_id and r not in used and (r, a.slot_id) not in ctx.room_blocks
                    and room_ok(ctx, r, a.course_id, day, annex)), key=order)
    for r in rooms:
        ch = {"op": "set_assignment", "assignment_id": a.assignment_id, "room_id": r,
              "reason": f"{ctx.room_name(a.room_id)}が使えないため移す。{reason}".strip()}
        if _no_new_violation(ch, assignments, ctx, base):
            return {"changes": [ch], "summary": f"{ctx.course_name(a.course_id)}を"
                                                f"{ctx.room_name(a.room_id)}から{ctx.room_name(r)}へ移す"}
    return {"changes": [{"op": "set_assignment", "assignment_id": a.assignment_id, "remove": True}],
            "summary": f"移せる教室がないので、{ctx.course_name(a.course_id)}を外す"}


# ---------------------------------------------------------------- メールの見張りとチャットで共通に使う変更

def room_block_changes(repo, month: str, blocks: list[tuple[str, str, str]]) -> tuple[list[dict], list[str]]:
    """使えない教室を足し、そこにある割り当てを別の教室へ移す(なければ外す)変更。"""
    b = repo.load(month)
    changes, lines = [], []
    for room, slot, reason in blocks:
        if (room, slot) in b.ctx.room_blocks or any(c["op"] == "add_room_block" and c["room_id"] == room
                                                    and c["slot_id"] == slot for c in changes):
            continue
        changes.append({"op": "add_room_block", "room_id": room, "slot_id": slot, "reason": reason})
    for ch in [c for c in changes if c["op"] == "add_room_block"]:
        plan, ctx = proposal.simulate(changes, b.assignments, b.ctx)
        for a in [a for a in plan if a.room_id == ch["room_id"] and a.slot_id == ch["slot_id"]]:
            fix = relocate_room(plan, ctx, a.assignment_id, ch.get("reason", ""))
            changes += fix["changes"]
            lines.append(fix["summary"])
            plan, ctx = proposal.simulate(changes, b.assignments, b.ctx)
    return changes, lines


def absence_changes(repo, month: str, teacher_id: str,
                    slots: list[str], reason: str) -> tuple[list[dict], list[str]]:
    """先生の対応可能日を消し、その枠の割り当てごとに代わりの先生を探す(なければ外す)変更。"""
    b = repo.load(month)
    changes, lines = [], []
    for slot in dict.fromkeys(slots):
        if (teacher_id, slot) in b.ctx.availability:
            changes.append({"op": "remove_availability", "teacher_id": teacher_id, "slot_id": slot})
    for slot in dict.fromkeys(slots):
        plan, ctx = proposal.simulate(changes, b.assignments, b.ctx)
        for a in [a for a in plan if a.teacher_id == teacher_id and a.slot_id == slot]:
            fix = substitute_teacher(plan, ctx, a.assignment_id, reason)
            changes += fix["changes"]
            lines.append(f"{ctx.slots[slot].label}:{fix['summary']}")
            plan, ctx = proposal.simulate(changes, b.assignments, b.ctx)
    return changes, lines
