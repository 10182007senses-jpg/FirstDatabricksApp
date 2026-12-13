"""割り当て案の作成(F4)と組めない理由(F5)。

AI は使わず、プログラムだけで作ります。広報の先生が手で組むときの順序(優先度の表)をそのまま再現し、
Must(R1〜R4・R9)を満たす候補だけを入れます。同じ入力なら毎回同じ案になります。
Should(R5・R6・R8・R10)は案を作ったあとの注意表示だけに使います(rules.py)。
"""
from __future__ import annotations

import re
import uuid
from collections import defaultdict

from . import rules
from .models import BACKUP, MAIN, Assignment, Context


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def annex_rooms(ctx: Context) -> set[str]:
    """第一校舎以外の教室(例: 第三校舎の 3301A)。代わりの教室(R11)として決められた授業にだけ使う。
    「代わりの教室」に登録された教室と、4けたの番号で始まる教室を第一校舎以外とみなす【仮】。"""
    out = {alt.alt_room_id for alt in ctx.room_alternatives}
    out |= {r for r, name in ctx.rooms.items() if re.match(r"^\d{4}", str(name))}
    return out


def room_ok(ctx: Context, room_id: str, course_id: str, day, annex: set[str]) -> bool:
    """案を作るときに、その授業をその教室へ入れてよいか(ソフトがそろっていて、第一校舎の教室)。
    第三校舎などの第一校舎以外の教室は自動では使わない。第一校舎が新入生オリエンテーションなどで
    埋まったときに、先生が早見表で手で移す(広報の先生の回答)。"""
    if room_id in annex:
        return False
    if ctx.course_rooms.get(course_id) or room_id in ctx.dedicated_rooms:
        # 体験授業一覧に優先・予備の教室が書かれた授業は、その教室だけ(ルール一覧 No.1)。
        # 専用の教室(lab1・502・503 など)は、そこを優先・予備に書いた授業だけ
        if ctx.room_priority(course_id, room_id, day) is None:
            return False
    return not rules.missing_software(ctx, room_id, course_id, day)


def room_key(ctx: Context, course_id: str, room_id: str, day, versatility: dict) -> tuple:
    """教室を選ぶ順。ルール一覧 No.1: 「優先して入れる教室」→「予備教室」→ その他。
    同じ順位なら体験授業一覧に先に書かれた教室、次に使える授業が少ない教室から。"""
    rank = {MAIN: 0, BACKUP: 1}
    return (rank.get(ctx.room_priority(course_id, room_id, day), 2),
            ctx.course_room_order.get((course_id, room_id), 99), versatility.get(room_id, 0), ctx.room_name(room_id))


def slot_capacity(ctx: Context, slot_id: str) -> int:
    """1枠に入れる授業の数の上限。使える教室の数(第一校舎)。空き教室を残す月はその分減らす。"""
    cap = len(set(ctx.rooms) - annex_rooms(ctx))
    if ctx.slots[slot_id].day.month in ctx.settings.reserve_months:
        cap -= ctx.settings.reserve_rooms
    if ctx.settings.per_slot_target:
        cap = min(cap, ctx.settings.per_slot_target)
    return max(cap, 0)


class _State:
    def __init__(self, ctx: Context):
        self.ctx = ctx
        self.assignments: list[Assignment] = []
        self.rooms: dict[str, set[str]] = defaultdict(set)
        self.teachers: dict[str, set[str]] = defaultdict(set)
        self.courses: dict[str, list[str]] = defaultdict(list)
        self.teacher_days: dict[str, set] = defaultdict(set)
        # 教室の「つぶしの利きやすさ」: 使える授業が少ない教室から先に使う
        days = sorted({s.day for s in ctx.slots.values()})
        ref = days[0] if days else None
        self.versatility = {
            r: sum(1 for c in ctx.courses if ref and not rules.missing_software(ctx, r, c, ref))
            for r in ctx.rooms
        }
        self.annex = annex_rooms(ctx)

    def can_use(self, room_id: str, course_id: str, slot_ids: list[str], taken_ok=()) -> bool:
        """その教室が、すべての枠で空いていて(taken_ok の授業が使っている分は空きとみなす)、その授業に使えるか。"""
        day = self.ctx.slots[slot_ids[0]].day
        if not room_ok(self.ctx, room_id, course_id, day, self.annex):
            return False
        for s in slot_ids:
            if (room_id, s) in self.ctx.room_blocks:
                return False
            holder = self.holder(s, room_id)
            if holder is not None and id(holder) not in {id(a) for a in taken_ok}:
                return False
        return True

    def holder(self, slot_id: str, room_id: str) -> Assignment | None:
        return next((a for a in self.assignments if a.slot_id == slot_id and a.room_id == room_id), None)

    def unit(self, a: Assignment) -> list[Assignment]:
        """同じ日・同じ講師・同じ授業(午前と午後)。教室は一緒に動かす。"""
        day = self.ctx.slots[a.slot_id].day
        return [b for b in self.assignments if b.teacher_id == a.teacher_id and b.course_id == a.course_id
                and self.ctx.slots[b.slot_id].day == day]

    def move(self, unit: list[Assignment], room_id: str) -> None:
        for a in unit:
            self.rooms[a.slot_id].discard(a.room_id)
        for a in unit:
            a.room_id = room_id
            self.rooms[a.slot_id].add(room_id)

    def make_room(self, slot_ids: list[str], course_id: str) -> str | None:
        """空いた教室がないとき、すでに入れた授業を別の教室へ移して、その授業の教室をあける。
        できるだけ多くの教室を使うため(広報の先生の回答)。あけた教室を返す。"""
        ctx = self.ctx
        day = ctx.slots[slot_ids[0]].day
        for room in sorted(ctx.rooms, key=lambda r: room_key(ctx, course_id, r, day, self.versatility)):
            if not room_ok(ctx, room, course_id, day, self.annex) or \
                    any((room, s) in ctx.room_blocks for s in slot_ids):
                continue
            units, seen = [], set()
            for s in slot_ids:
                h = self.holder(s, room)
                if h is not None and id(h) not in seen:
                    u = self.unit(h)
                    seen |= {id(a) for a in u}
                    units.append(u)
            done: list[tuple[list[Assignment], str]] = []
            for u in units:
                u_slots = [a.slot_id for a in u]
                dest = next((r for r in sorted(ctx.rooms, key=lambda r: room_key(ctx, u[0].course_id, r, day,
                                                                                    self.versatility))
                             if r != room and self.can_use(r, u[0].course_id, u_slots, taken_ok=u)), None)
                if dest is None:
                    break
                done.append((u, u[0].room_id))
                self.move(u, dest)
            else:
                return room
            for u, back in reversed(done):  # 移せなかったので元に戻す
                self.move(u, back)
        return None

    def pick_room(self, slot_id: str, course_id: str, teacher_id: str | None = None) -> str | None:
        slot = self.ctx.slots[slot_id]
        options = [
            r for r in rules.free_rooms(self.ctx, slot_id, self.rooms[slot_id])
            if room_ok(self.ctx, r, course_id, slot.day, self.annex)
        ]
        if not options:
            return None
        return min(options, key=lambda r: room_key(self.ctx, course_id, r, slot.day, self.versatility))

    def add(self, slot_id: str, teacher_id: str, course_id: str, room_id: str) -> None:
        self.assignments.append(Assignment(new_id(), slot_id, course_id, teacher_id, room_id))
        self.rooms[slot_id].add(room_id)
        self.teachers[slot_id].add(teacher_id)
        self.courses[slot_id].append(course_id)
        self.teacher_days[teacher_id].add(self.ctx.slots[slot_id].day)


# 「Myスクール授業」は、早見表で通常の体験授業(1日最大2つ選べる枠)とは別の列に載る別枠の授業。
# 体験授業一覧に一緒に載っているが、割り当て案には入れない
SEPARATE_PREFIXES = ("Myスクール",)


# 1日に入れる数の上限(設定 creator_day_max)を付ける系統。授業の数が多く、案が偏りやすい
CAPPED_GENRES = ("クリエイター",)


def is_regular_course(name: str) -> bool:
    return not "".join(name.split()).startswith(SEPARATE_PREFIXES)


# ---------------------------------------------------------------- 先生の手順で組む

def monthly_only_teachers(ctx: Context) -> set[str]:
    """その月に1日しか空いていない講師。"""
    days: dict[str, set] = defaultdict(set)
    for t, s in ctx.availability:
        if s in ctx.slots and t in ctx.teachers and ctx.teachers[t].active:
            days[t].add(ctx.slots[s].day)
    return {t for t, d in days.items() if len(d) == 1}


def generate(ctx: Context) -> list[Assignment]:
    """広報の先生が手で組むときの順序をそのまま再現する。

    開催日ごとに(日付順):
    1. 月に1日しか空いていない講師を、その日に先に入れる(その講師の授業のうち優先度の高いもの)
    2. その日に優先して入れたい系統の授業を、授業の優先度順に。各授業は講師の優先順位で一番上の人
    3. ほかの系統の授業も同じように
    2日目以降は 2・3 の前に、前の開催日に入れられなかった授業から系統ごとに1つずつ入れる
    (優先する系統 → ほかの系統)。続けて入れられなかった回数が多い授業ほど先。
    その授業を担当できる講師がいなければ、同じ系統の次の候補を試す。
    重点授業(優先度の表の黄色いマス)は、前に開いた日から1週間たっていれば、その日の最初に入れる。
    担当できる講師がいなければ代わりの授業(例: デジタルイラスト → キャラクターデザイン)を入れる(ルール一覧 No.5)。
    講師は1日1つの授業。午前と午後の両方空いていれば、同じ授業・同じ教室で両方に入れる。
    1枠には第一校舎の使える教室が埋まるまで入れる。空きがなければ、入れた授業の教室を移してあける。
    """
    st = _State(ctx)
    monthly = monthly_only_teachers(ctx)
    cap = {s: slot_capacity(ctx, s) for s in ctx.slots}
    last_day: dict[str, object] = {c: max(ds) for c, ds in ctx.course_days.items() if ds}
    days = sorted({s.day for s in ctx.slots.values()})
    regular = [c for c in ctx.courses if is_regular_course(ctx.course_name(c))]
    teachers_of: dict[str, list[str]] = defaultdict(list)
    for t, cs in ctx.teacher_courses.items():
        if t in ctx.teachers and ctx.teachers[t].active:
            for c in cs:
                if c in ctx.courses:
                    teachers_of[c].append(t)
    missed: dict[str, int] = defaultdict(int)  # 授業 -> 続けて入れられなかった開催日の数
    capped = {g for g, x in ctx.genres.items() if x.name in CAPPED_GENRES}

    for day in days:
        day_slots = [s.slot_id for s in ctx.sorted_slots() if s.day == day]
        focus = ctx.focus_genres(day)
        used_teachers: set[str] = set()
        placed_today: set[str] = set()

        def teacher_slots(t: str) -> list[str]:
            return [s for s in day_slots if (t, s) in ctx.availability]

        def try_place(t: str, c: str) -> bool:
            slots = [s for s in teacher_slots(t) if len(st.rooms[s]) < cap[s] and not ctx.conflicts(c, st.courses[s])]
            if not slots or t in used_teachers or c in placed_today:
                return False
            g = ctx.genre_of(c)
            if g in capped and g not in focus and ctx.settings.creator_day_max and \
                    sum(ctx.genre_of(x) == g for x in placed_today) >= ctx.settings.creator_day_max:
                return False  # 優先する系統でなければ、クリエイターは1日に上限まで
            room = _common_room(st, slots, c)
            if room is None:
                # 両方の枠で同じ教室が取れなければ、片方の枠だけでも入れる
                for s in slots:
                    room = st.pick_room(s, c, t)
                    if room is not None:
                        slots = [s]
                        break
                else:
                    # 空いた教室がなければ、入れた授業の教室を移してあける(両方の枠 → 片方の枠)
                    for cand in [slots] + ([[s] for s in slots] if len(slots) > 1 else []):
                        room = st.make_room(cand, c)
                        if room is not None:
                            slots = cand
                            break
                    else:
                        return False
            for s in slots:
                st.add(s, t, c, room)
            used_teachers.add(t)
            placed_today.add(c)
            return True

        def course_key(c: str) -> tuple:
            # その日に優先する系統の授業を先に(その系統での順位で)。ほかは全系統を通した順位で
            mine = focus & ctx.course_genres(c)
            if mine:
                return (0,) + ctx.course_order(c, mine)
            return (1,) + ctx.course_order(c)

        def place_course(c: str) -> bool:
            if c not in ctx.courses or all(len(st.rooms[s]) >= cap[s] for s in day_slots):
                return False
            return any(try_place(t, c) for t in sorted(teachers_of.get(c, []), key=lambda t: ctx.teacher_order(c, t)))

        # 1. 月に1日しか空いていない講師
        for t in sorted((t for t in monthly if teacher_slots(t)), key=lambda t: ctx.teacher_name(t)):
            mine = [c for c in ctx.teacher_courses.get(t, ()) if c in regular]
            # 同じ順位なら、その講師がいつも受け持つ授業を先に
            for c in sorted(mine, key=lambda c: course_key(c)[:2] + (-ctx.history_score(t, c),) + course_key(c)[2:]):
                if try_place(t, c):
                    break

        # 重点授業: 前に開いた日から1週間たっていれば先に入れる。入れられなければ代わりの授業
        for k in sorted(ctx.key_courses, key=lambda c: ctx.course_order(c)):
            if k in placed_today or (k in last_day and (day - last_day[k]).days < 7):
                continue
            if not place_course(k) and ctx.key_courses[k]:
                sub = ctx.key_courses[k]
                if sub not in placed_today and place_course(sub):
                    last_day[k] = day

        # 繰り越し: 前の開催日に入れられなかった授業から、系統ごとに1つずつ
        carried = [c for c in regular if missed[c] > 0]
        genres: list = []
        for c in sorted(carried, key=course_key):  # 系統の順: 優先する系統 → 順位の高い授業がある系統
            for g in sorted(ctx.course_genres(c), key=lambda g: (g not in focus, ctx.rank_in(c, g))):
                if g not in genres:
                    genres.append(g)
        for g in genres:
            if any(g in ctx.course_genres(c) for c in placed_today):
                continue
            for c in sorted((c for c in carried if g in ctx.course_genres(c)),
                            key=lambda c: (-missed[c],) + ctx.course_order(c, g)):
                if place_course(c):
                    break

        # 2・3. 優先する系統 → ほかの系統。授業の優先度順、講師の優先順位順
        for c in sorted(regular, key=course_key):
            if c not in placed_today:
                place_course(c)
        for c in regular:
            missed[c] = 0 if c in placed_today else missed[c] + 1
        for c in placed_today:
            last_day[c] = day

    result = _improve_rooms(st.assignments, ctx)
    return sorted(result, key=lambda a: (ctx.slots[a.slot_id].day, a.slot_id, ctx.room_name(a.room_id)))


def _common_room(st: "_State", slots: list[str], course_id: str) -> str | None:
    """すべての枠で空いていて使える教室のうち、優先順位の一番高いもの。"""
    ctx = st.ctx
    day = ctx.slots[slots[0]].day
    options = [r for r in ctx.rooms
               if room_ok(ctx, r, course_id, day, st.annex)
               and all(r not in st.rooms[s] and (r, s) not in ctx.room_blocks for s in slots)]
    if not options:
        return None
    return min(options, key=lambda r: room_key(ctx, course_id, r, day, st.versatility))


def free_teacher_ids(day, assignments: list[Assignment], ctx: Context) -> list[tuple[str, str]]:
    """その日に対応可能なのに、まだどの授業にも入っていない講師の (ID, 表示名)(名前順)。
    午前だけ・午後だけ空いている講師には「(午前)」「(午後)」を付ける。"""
    from .models import PERIOD_LABEL

    day_slots = {s.slot_id: s.period for s in ctx.slots.values() if s.day == day}
    busy = {a.teacher_id for a in assignments if a.slot_id in day_slots}
    periods: dict[str, set[str]] = defaultdict(set)
    for t, sid in ctx.availability:
        if sid in day_slots and t in ctx.teachers and ctx.teachers[t].active and t not in busy:
            periods[t].add(day_slots[sid])
    out = []
    for t in sorted(periods, key=ctx.teacher_name):
        mark = "" if len(periods[t]) == len(set(day_slots.values())) else \
            f"({PERIOD_LABEL[next(iter(periods[t]))]})"
        out.append((t, ctx.teacher_name(t) + mark))
    return out


def free_teachers(day, assignments: list[Assignment], ctx: Context) -> list[str]:
    """その日に空いている講師の表示名。表の右に書いて、先生が差し替えに使う。"""
    return [label for _, label in free_teacher_ids(day, assignments, ctx)]


def _improve_rooms(assignments: list[Assignment], ctx: Context) -> list[Assignment]:
    """先に入れた授業が後の授業の「優先教室」をふさいでいることがあるので、教室を入れ替えて直す。

    1日の同じ講師・同じ授業(午前と午後)は、同じ教室のまま動かす。
    教室の順位(優先 → 予備 → その他)の合計が下がるときだけ、移すか2つの授業で教室を交換する。
    """
    rank = {MAIN: 0, BACKUP: 1}
    annex = annex_rooms(ctx)
    units: dict[tuple, list[Assignment]] = defaultdict(list)
    for a in assignments:
        units[(ctx.slots[a.slot_id].day, a.teacher_id, a.course_id)].append(a)
    used: dict[tuple[str, str], tuple] = {}  # (枠, 教室) -> 授業のまとまり
    for key, items in units.items():
        for a in items:
            used[(a.slot_id, a.room_id)] = key

    def cost(key, room):
        return rank.get(ctx.room_priority(key[2], room, key[0]), 2)

    def fits(key, room, ignore=()):
        """その教室が、まとまりのすべての枠で使えるか(ignore のまとまりが使っている分は空いているとみなす)。"""
        for a in units[key]:
            if (room, a.slot_id) in ctx.room_blocks or not room_ok(ctx, room, key[2], key[0], annex):
                return False
            other = used.get((a.slot_id, room))
            if other is not None and other != key and other not in ignore:
                return False
        return True

    def move(key, room):
        for a in units[key]:
            if used.get((a.slot_id, a.room_id)) == key:
                del used[(a.slot_id, a.room_id)]
        for a in units[key]:
            a.room_id = room
            used[(a.slot_id, room)] = key

    for _ in range(3):
        changed = False
        for key in sorted(units, key=lambda k: (k[0], ctx.teacher_name(k[1]), ctx.course_name(k[2]))):
            here = units[key][0].room_id
            if len({a.room_id for a in units[key]}) != 1 or cost(key, here) == 0:
                continue
            for room in sorted(ctx.rooms, key=lambda r: (cost(key, r), ctx.room_name(r))):
                if cost(key, room) >= cost(key, here):
                    break
                holders = {used[(a.slot_id, room)] for a in units[key] if (a.slot_id, room) in used} - {key}
                if not holders and fits(key, room):
                    move(key, room)
                    changed = True
                    break
                if len(holders) == 1:
                    other = holders.pop()
                    if len({a.room_id for a in units[other]}) != 1:
                        continue
                    if fits(key, room, ignore=(other,)) and fits(other, here, ignore=(key,)) \
                            and cost(key, room) + cost(other, here) < cost(key, here) + cost(other, room):
                        move(other, here)
                        move(key, room)
                        changed = True
                        break
        if not changed:
            break
    return assignments


# ---------------------------------------------------------------- F5: 組めない理由

def explain_unplaced(assignments: list[Assignment], ctx: Context) -> list[str]:
    """入れられなかった講師・空のままの枠について、どのルールが原因かを返す。"""
    notes: list[str] = []
    used_rooms: dict[str, set[str]] = defaultdict(set)
    used_teachers: dict[str, set[str]] = defaultdict(set)
    for a in assignments:
        used_rooms[a.slot_id].add(a.room_id)
        used_teachers[a.slot_id].add(a.teacher_id)

    def blockers(teacher_id: str, slot_id: str) -> set[str]:
        slot = ctx.slots[slot_id]
        courses = [c for c in ctx.teacher_courses.get(teacher_id, ()) if c in ctx.courses]
        if not courses:
            return {"担当できる授業が登録されていない"}
        found: set[str] = set()
        for course_id in courses:
            ok_soft = [r for r in ctx.rooms if not rules.missing_software(ctx, r, course_id, slot.day)]
            if not ok_soft:
                found.add(f"「{ctx.course_name(course_id)}」に必要なソフトが入った教室がない(R2)")
                continue
            ok_block = [r for r in ok_soft if (r, slot_id) not in ctx.room_blocks]
            if not ok_block:
                found.add("使える教室が教務側の行事でふさがっている(R9)")
                continue
            if all(r in used_rooms[slot_id] for r in ok_block):
                found.add("使える教室が他の授業で埋まっている(R3)")
            elif len(used_rooms[slot_id]) >= slot_capacity(ctx, slot_id):
                found.add("使える教室がすべて埋まっている")
            else:
                found.add("他の講師・系統とのバランスを優先した")
        return found

    for teacher_id in rules.unassigned_teachers(assignments, ctx):
        slots = sorted(s for (t, s) in ctx.availability if t == teacher_id and s in ctx.slots)
        reasons: set[str] = set()
        for slot_id in slots:
            reasons |= blockers(teacher_id, slot_id)
        notes.append(
            f"{ctx.teacher_name(teacher_id)}を入れられませんでした"
            f"(対応可能{len(slots)}枠):{' / '.join(sorted(reasons))}")

    for slot in ctx.sorted_slots():
        if used_rooms[slot.slot_id]:
            continue
        offered = sorted(t for (t, s) in ctx.availability if s == slot.slot_id and t in ctx.teachers)
        if not offered:
            notes.append(f"{slot.label}は授業を入れられませんでした:対応可能な講師がいない(R1)")
            continue
        reasons = set()
        for teacher_id in offered:
            reasons |= blockers(teacher_id, slot.slot_id)
        notes.append(f"{slot.label}は授業を入れられませんでした:{' / '.join(sorted(reasons))}")
    return notes
