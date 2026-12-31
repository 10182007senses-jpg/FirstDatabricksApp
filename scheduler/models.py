"""データの型定義(要件定義書 7章のデータモデルに対応)。

ここにある型は DB にも画面にも依存しません。
ルール判定・割り当て作成を他の環境へ移せるようにするためです。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

PERIODS = ("AM", "PM")
PERIOD_LABEL = {"AM": "午前", "PM": "午後"}
LABEL_PERIOD = {v: k for k, v in PERIOD_LABEL.items()}
WEEKDAYS = "月火水木金土日"


def week_key_of(day: date) -> str:
    """週の区切り。月曜始まりの ISO 週で数える【要確認: R5 の「週」の定義】。"""
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def slot_id_of(day: date, period: str) -> str:
    return f"{day.isoformat()}-{period}"


def format_day(day: date) -> str:
    return f"{day.month}月{day.day}日({WEEKDAYS[day.weekday()]})"


# 優先する系統の「全て」
ALL_GENRES = "*"

@dataclass(frozen=True)
class Teacher:
    teacher_id: str
    name: str
    active: bool = True
    email: str | None = None


@dataclass(frozen=True)
class Genre:
    genre_id: str
    name: str
    r5_target: bool = True


@dataclass(frozen=True)
class Course:
    course_id: str
    name: str
    genre_id: str | None
    capacity: int | None = None
    note: str = ""


UNLISTED = 99  # 優先度の表に載っていない授業の順位(各系統の最下位)【要確認】

MAIN = "main"  # 体験授業一覧の「優先して入れる教室」
BACKUP = "backup"  # 体験授業一覧の「予備教室」
PRIORITY_LABEL = {MAIN: "優先", BACKUP: "予備"}


@dataclass(frozen=True)
class RoomAlternative:
    """期間限定で使える代わりの教室(R11。例:工事中は 402 の授業を第三校舎の教室でも行う)。"""

    room_id: str
    alt_room_id: str
    valid_until: date | None = None
    note: str = ""


@dataclass(frozen=True)
class RoomSoftware:
    room_id: str
    software_id: str
    valid_from: date | None = None
    valid_to: date | None = None
    confirmed_on: date | None = None


@dataclass(frozen=True)
class Slot:
    slot_id: str
    day: date
    period: str  # "AM" / "PM"
    week_key: str

    @property
    def label(self) -> str:
        return f"{format_day(self.day)} {PERIOD_LABEL[self.period]}"


@dataclass
class Assignment:
    assignment_id: str
    slot_id: str
    course_id: str
    teacher_id: str
    room_id: str
    status: str = "draft"  # draft(案) / confirmed(確定)
    reason: str = ""
    manual: bool = False  # 先生が手で直した行


@dataclass(frozen=True)
class PrevAssignment:
    """前月の確定した割り当て(R5 の月またぎ判定に使う)。"""

    day: date
    week_key: str
    genre_id: str
    course_id: str = ""


@dataclass
class Settings:
    """運用パラメータ。値はすべて【要確認】の初期値。"""

    # 1枠に入れる授業の数は決めない。第一校舎の使える教室が埋まるまで入れる(広報の先生の回答)。
    # 0 = 上限なし。画面には出さず保存もしない(評価ツールやテストで上限を付けるときだけ使う)
    per_slot_target: int = 0
    stale_days: int = 180  # ソフト情報の確認日がこれより古ければ警告
    reserve_months: tuple[int, ...] = (3,)  # 空き教室を残す月
    reserve_rooms: int = 1  # 残す教室数
    # 授業の数が多い系統(クリエイター)が偏らないよう、その日に優先する系統でなければ1日に入れる数の上限。0 = 上限なし
    creator_day_max: int = 5

    # 教室のソフトの確認をお願いする月。入れ替えのある3月と8月で固定(画面には出さない)
    check_months: tuple[int, ...] = (3, 8)

    # 依頼メールのひな形(空なら messages.py の標準の文面)。{月} {先生名} {差出人} {日程} を差し込む
    mail_subject: str = ""
    mail_body: str = ""
    unplaced_subject: str = ""  # 割り当てなしの先生あて
    unplaced_body: str = ""
    declined_subject: str = ""  # 対応日なしの先生あて
    declined_body: str = ""

    INT_FIELDS = ("creator_day_max",)  # 画面で変えられるものだけ保存する
    STR_FIELDS = ("mail_subject", "mail_body", "unplaced_subject", "unplaced_body", "declined_subject", "declined_body")


@dataclass
class Context:
    """1か月分の調整に必要なデータをまとめたもの。"""

    target_month: str  # "YYYY-MM"
    teachers: dict[str, Teacher] = field(default_factory=dict)
    genres: dict[str, Genre] = field(default_factory=dict)
    substitutes: dict[str, set[str]] = field(default_factory=dict)  # 系統 -> 代わりにできる系統
    courses: dict[str, Course] = field(default_factory=dict)
    teacher_courses: dict[str, set[str]] = field(default_factory=dict)
    software: dict[str, str] = field(default_factory=dict)  # id -> 名前
    course_software: dict[str, set[str]] = field(default_factory=dict)
    rooms: dict[str, str] = field(default_factory=dict)  # id -> 名前(使える教室だけ)
    dedicated_rooms: set[str] = field(default_factory=set)  # 優先・予備に書かれた授業だけに使う教室
    unused_rooms: dict[str, str] = field(default_factory=dict)  # いつも使わない教室(ID -> 名前)。rooms には入れない
    course_rooms: dict[str, dict[str, str]] = field(default_factory=dict)  # 授業 -> {教室: main/backup}
    course_room_order: dict[tuple[str, str], int] = field(default_factory=dict)  # (授業, 教室) -> 書かれた順
    room_alternatives: list[RoomAlternative] = field(default_factory=list)
    events: dict[date, str] = field(default_factory=dict)  # 開催日 -> イベント名
    # 開催日 -> 優先して入れたい系統。複数の系統はカンマ区切り(例: IT・ロボット)。ALL_GENRES は「全て」(偏りなく)
    day_focus: dict[date, str] = field(default_factory=dict)
    # 優先度の表(調整共有シート「優先度」)。(系統, 授業) -> その系統での順位(1 が最優先)。
    # 1つの授業が複数の系統に載ることがある(例: CG制作類はゲームとクリエイターの両方)
    genre_rank: dict[tuple[str, str], int] = field(default_factory=dict)
    teacher_rank: dict[tuple[str, str], int] = field(default_factory=dict)  # (授業, 講師) -> 優先順位
    # 重点授業(優先度の表の黄色いマス)。2週続けて空けない授業 -> 入れられないときの代わりの授業(なければ None)
    key_courses: dict[str, str | None] = field(default_factory=dict)
    # 同じ時間(同じ枠)に入れない授業の組
    course_conflicts: set[frozenset] = field(default_factory=set)
    # 対象月より前に開いた日(早見表の実績と前月の確定分)。授業 -> 日付
    course_days: dict[str, set] = field(default_factory=dict)
    room_software: list[RoomSoftware] = field(default_factory=list)
    slots: dict[str, Slot] = field(default_factory=dict)
    availability: set[tuple[str, str]] = field(default_factory=set)  # (teacher_id, slot_id)
    respondents: set[str] = field(default_factory=set)  # フォームに回答した講師(対応可の日がなくても)
    room_blocks: dict[tuple[str, str], str] = field(default_factory=dict)  # (room_id, slot_id) -> 理由
    week_targets: dict[tuple[str, str], int] = field(default_factory=dict)  # (week_key, genre_id) -> コマ数
    previous: list[PrevAssignment] = field(default_factory=list)
    # 過去の実績(早見表)。(講師, 授業) -> 回数、講師 -> 回数、授業 -> 回数。対象月より前の分だけ
    history_pairs: dict[tuple[str, str], int] = field(default_factory=dict)
    history_teachers: dict[str, int] = field(default_factory=dict)
    history_courses: dict[str, int] = field(default_factory=dict)
    settings: Settings = field(default_factory=Settings)

    def history_score(self, teacher_id: str, course_id: str) -> float:
        """過去の実績から見た「いつもの組み合わせ」らしさ(0〜1.5)。
        その講師が受け持った授業のうちこの授業の割合 + 0.5 × この授業のよく開かれる度合い。"""
        n = self.history_teachers.get(teacher_id, 0)
        share = self.history_pairs.get((teacher_id, course_id), 0) / n if n else 0.0
        top = max(self.history_courses.values(), default=0)
        return share + (0.5 * self.history_courses.get(course_id, 0) / top if top else 0.0)

    def conflicts(self, course_id: str, other_ids) -> bool:
        """その授業が、other_ids のどれかと同じ時間に入れられない組か。"""
        return any(frozenset((course_id, o)) in self.course_conflicts for o in other_ids)

    def sorted_slots(self) -> list[Slot]:
        return sorted(self.slots.values(), key=lambda s: (s.day, s.period))

    def teacher_name(self, teacher_id: str) -> str:
        t = self.teachers.get(teacher_id)
        return t.name if t else f"(不明:{teacher_id})"

    def course_name(self, course_id: str) -> str:
        c = self.courses.get(course_id)
        return c.name if c else f"(不明:{course_id})"

    def room_name(self, room_id: str) -> str:
        return self.rooms.get(room_id) or self.unused_rooms.get(room_id) or f"(不明:{room_id})"

    def genre_name(self, genre_id: str) -> str:
        g = self.genres.get(genre_id)
        return g.name if g else f"(不明:{genre_id})"

    def room_priority(self, course_id: str, room_id: str, day: date) -> str | None:
        """その授業にとって、その教室が優先・予備のどちらか。どちらでもなければ None。

        R11: 代わりの教室は、期限までは元の教室と同じ扱いにする。
        """
        listed = self.course_rooms.get(course_id, {})
        if room_id in listed:
            return listed[room_id]
        found = None
        for alt in self.room_alternatives:
            if alt.alt_room_id == room_id and (alt.valid_until is None or day <= alt.valid_until) \
                    and alt.room_id in listed:
                if listed[alt.room_id] == MAIN:
                    return MAIN
                found = BACKUP
        return found

    def course_genres(self, course_id: str) -> set[str]:
        """授業が属する系統。体験授業一覧の「分野」と、優先度の表で載っている系統。"""
        out = {g for (g, c) in self.genre_rank if c == course_id}
        own = self.genre_of(course_id)
        if own:
            out.add(own)
        return out

    def rank_in(self, course_id: str, genre_id: str) -> int:
        """その系統での授業の順位。表に載っていなければ最下位(UNLISTED)。"""
        return self.genre_rank.get((genre_id, course_id), UNLISTED)

    def focus_genres(self, day: date) -> set[str]:
        """その日に優先して入れたい系統の集合。「全て」や未設定なら空(どの系統も同じ扱い)。"""
        value = self.day_focus.get(day) or ""
        if value == ALL_GENRES:
            return set()
        return {g for g in value.split(",") if g}

    def course_order(self, course_id: str, genre_id=None) -> tuple:
        """授業の並べ替え用。genre_id(1つまたは集合)を渡せばその系統での順位、なければ載っている系統のうち一番よい順位。
        同じ順位なら、過去によく開いた授業を先に。"""
        if genre_id is None:
            genres = list(self.course_genres(course_id))
        elif isinstance(genre_id, str):
            genres = [genre_id]
        else:
            genres = list(genre_id)
        rank = min((self.rank_in(course_id, g) for g in genres), default=UNLISTED)
        return (rank, -self.history_courses.get(course_id, 0), self.course_name(course_id))

    def teacher_order(self, course_id: str, teacher_id: str) -> tuple:
        """その授業での講師の優先順位の並べ替え用。体験授業一覧で上の行の講師ほど優先。
        順位のない講師は後ろ(過去によく受け持った講師を先に)。"""
        return (self.teacher_rank.get((course_id, teacher_id), 10_000),
                -self.history_pairs.get((teacher_id, course_id), 0), self.teacher_name(teacher_id))

    def event_name(self, day: date) -> str:
        return self.events.get(day, "")

    def genre_of(self, course_id: str) -> str | None:
        c = self.courses.get(course_id)
        return c.genre_id if c else None
