"""1つの枠だけ直す(scheduler/repair.py)のテスト。"""
import dataclasses

import pytest

from scheduler import demo_data, manager, proposal, repair, rules
from scheduler.data_access import Repo, SqliteBackend

M = demo_data.MONTH


@pytest.fixture
def bundle():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, with_answers=True)
    ids = [s["slot_id"] for s in r.read("slot")]
    pairs = set(r.load(M).ctx.availability) | {(t, s) for t in (demo_data.TEACHER_A, demo_data.TEACHER_B) for s in ids}
    r.save_availability(M, pairs)
    manager.create_plan(r, M)
    return r.load(M)


def absent(ctx, a):
    return dataclasses.replace(ctx, availability=ctx.availability - {(a.teacher_id, a.slot_id)})


def test_substitute_prefers_same_course_by_teacher_priority(bundle):
    plan, ctx = bundle.assignments, bundle.ctx
    found = 0
    for a in plan:
        c2 = absent(ctx, a)
        out = repair.substitute_teacher(plan, c2, a.assignment_id)
        ch = out["changes"][0]
        new_plan, c3 = proposal.simulate(out["changes"], plan, c2)
        assert not rules.check_must(new_plan, c3), out["summary"]
        assert ch.get("teacher_id") != a.teacher_id
        if ch.get("teacher_id") and not ch.get("course_id"):
            found += 1
            busy = {x.teacher_id for x in plan if x.slot_id == a.slot_id}
            better = [t for t, s in c2.availability if s == a.slot_id and t not in busy
                      and a.course_id in ctx.teacher_courses.get(t, set())
                      and ctx.teacher_order(a.course_id, t) < ctx.teacher_order(a.course_id, ch["teacher_id"])]
            assert not better
    assert found, "同じ授業の代わりが1件も見つからない"


def test_substitute_removes_when_nobody_is_free(bundle):
    plan, ctx = bundle.assignments, bundle.ctx
    a = plan[0]
    busy = {x.teacher_id for x in plan if x.slot_id == a.slot_id}
    only_busy = {(t, s) for t, s in ctx.availability if not (s == a.slot_id and t not in busy)}
    c2 = dataclasses.replace(ctx, availability=only_busy - {(a.teacher_id, a.slot_id)})
    out = repair.substitute_teacher(plan, c2, a.assignment_id)
    assert out["changes"] == [{"op": "set_assignment", "assignment_id": a.assignment_id, "remove": True}]


def test_relocate_room_never_creates_violations(bundle):
    plan, ctx = bundle.assignments, bundle.ctx
    for a in plan:
        c2 = dataclasses.replace(ctx, room_blocks={**ctx.room_blocks, (a.room_id, a.slot_id): "説明会"})
        out = repair.relocate_room(plan, c2, a.assignment_id)
        new_plan, c3 = proposal.simulate(out["changes"], plan, c2)
        assert not rules.check_must(new_plan, c3), out["summary"]
        assert out["changes"][0].get("room_id") != a.room_id  # 同じ教室には戻さない(移せなければ外す)


def test_relocate_room_moves_when_a_room_is_free(bundle):
    plan, ctx = bundle.assignments, bundle.ctx
    a = plan[0]
    gone = [x for x in plan if x.slot_id == a.slot_id and x is not a][0]  # 同じ枠の授業を1つ外して教室をあける
    smaller = [x for x in plan if x is not gone]
    c2 = dataclasses.replace(ctx, room_blocks={**ctx.room_blocks, (a.room_id, a.slot_id): "説明会"})
    out = repair.relocate_room(smaller, c2, a.assignment_id)
    if out["changes"][0].get("remove"):
        pytest.skip("この授業はあいた教室に入れられない")
    assert out["changes"][0]["room_id"] != a.room_id


def test_substitute_other_course_prefers_same_genre(bundle):
    """同じ授業の代わりがいないときは、同じ系統(ジャンル)の授業を先に探す。"""
    plan, ctx = bundle.assignments, bundle.ctx
    checked = 0
    for a in plan:
        # 同じ授業を持てる先生は、その枠にいないことにする(別の授業を探す場面を作る)
        avail = {(t, s) for t, s in ctx.availability
                 if s != a.slot_id or t == a.teacher_id or a.course_id not in ctx.teacher_courses.get(t, set())
                 or t in {x.teacher_id for x in plan if x.slot_id == a.slot_id}}
        c2 = dataclasses.replace(ctx, availability=avail - {(a.teacher_id, a.slot_id)})
        ch = repair.substitute_teacher(plan, c2, a.assignment_id)["changes"][0]
        if not ch.get("course_id"):
            continue
        checked += 1
        if ctx.course_genres(ch["course_id"]) & ctx.course_genres(a.course_id):
            continue
        # 別の系統になったなら、同じ系統で入れられる授業はなかったはず
        busy = {x.teacher_id for x in plan if x.slot_id == a.slot_id}
        others = {x.course_id for x in plan if x.slot_id == a.slot_id and x is not a}
        base = len(rules.check_must([x for x in plan if x is not a], c2))
        for t, s in c2.availability:
            if s != a.slot_id or t in busy:
                continue
            for c in c2.teacher_courses.get(t, set()):
                if c in others or not (ctx.course_genres(c) & ctx.course_genres(a.course_id)):
                    continue
                cand = {"op": "set_assignment", "assignment_id": a.assignment_id, "teacher_id": t, "course_id": c}
                if c2.conflicts(c, others):
                    continue
                from scheduler.solver import annex_rooms, room_ok
                if room_ok(c2, a.room_id, c, c2.slots[a.slot_id].day, annex_rooms(c2)):
                    assert not repair._no_new_violation(cand, plan, c2, base), (a, cand, ch)
    assert checked, "別の授業に替える場面が1件もない"
