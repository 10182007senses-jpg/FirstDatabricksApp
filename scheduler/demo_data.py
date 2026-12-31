"""AI エージェントのデモ用データ(spec/SPEC-ai-agent.md 4.1)。講師・授業・教室はすべて架空です。

本番のスキーマからは何も読みません。名前は本番に近いもの(501 教室、デジタルイラスト体験など)にしてあります。
先生役2人と事務役のアドレスは、実行するときに引数で渡します(リポジトリに本物のアドレスを書かないため)。

- どの開催枠にも、割り当てに入らない「空いている先生」が残るようにしてある。欠席の代わりを探す場面を見せるため
- 先生役の2人(t_d01・t_d02)の対応可能日は入れない。録画のときにフォームで回答する
"""
from __future__ import annotations

import calendar
import csv
import io
from datetime import date

from . import schema
from .data_access import MASTER_TABLES, Repo, month_range

MONTH = "2027-01"
SKIP_DAYS = {date(2027, 1, 3)}  # 正月

GENRES = [("g_it", "IT"), ("g_robot", "ロボット"), ("g_game", "ゲーム"), ("g_es", "esports"),
          ("g_cr", "クリエイター")]
SOFTWARE = [("s_vscode", "VS Code"), ("s_unity", "Unity"), ("s_clip", "CLIP STUDIO")]
# (教室ID, 名前, ソフト, そこに書かれた授業だけに使うか)
ROOMS = [
    ("r_501", "501", ["s_vscode", "s_unity"], False),
    ("r_502", "502", ["s_vscode", "s_unity"], False),
    ("r_503", "503", [], True),  # esports 専用
    ("r_504", "504", ["s_clip"], False),
    ("r_505", "505", ["s_clip", "s_vscode"], False),
    ("r_506", "506", ["s_vscode"], False),
]
# (授業ID, 名前, 系統, ソフト, 優先教室, 予備教室)
COURSES = [
    ("c_ai", "AIプログラミング体験", "g_it", ["s_vscode"], [], []),
    ("c_web", "Webアプリ開発体験", "g_it", ["s_vscode"], [], []),
    ("c_robot", "ロボットプログラミング体験", "g_robot", [], ["r_506"], ["r_505"]),
    ("c_game", "ゲームプログラミング体験", "g_game", ["s_unity"], ["r_501"], ["r_502"]),
    ("c_plan", "ゲームプランナー体験", "g_game", [], [], []),
    ("c_es", "esports体験", "g_es", [], ["r_503"], []),
    ("c_illust", "デジタルイラスト体験", "g_cr", ["s_clip"], ["r_504"], ["r_505"]),
    ("c_anime", "デジタルアニメ制作体験", "g_cr", ["s_clip"], ["r_505"], ["r_504"]),
    ("c_video", "動画編集体験", "g_cr", [], [], []),
    ("c_cg", "3DCG制作体験", "g_cr", [], [], []),
]
CONFLICTS = [("c_anime", "c_illust")]
TEACHER_A, TEACHER_B = "t_d01", "t_d02"
# (講師ID, 名前, 担当の授業)。上から2人が先生役
TEACHERS = [
    (TEACHER_A, "相沢 陽菜", ["c_illust", "c_anime"]),
    (TEACHER_B, "伊東 蒼", ["c_game", "c_plan"]),
    ("t_d03", "宇野 結衣", ["c_ai", "c_web"]),
    ("t_d04", "江口 大翔", ["c_ai"]),
    ("t_d05", "大塚 芽依", ["c_robot", "c_ai"]),
    ("t_d06", "金子 湊", ["c_game"]),
    ("t_d07", "菊地 紬", ["c_es"]),
    ("t_d08", "久保 蓮", ["c_es", "c_plan"]),
    ("t_d09", "小島 さくら", ["c_illust", "c_video"]),
    ("t_d10", "斎藤 律", ["c_video", "c_cg"]),
    ("t_d11", "佐野 葵", ["c_cg", "c_anime"]),
    ("t_d12", "清水 悠真", ["c_web", "c_robot"]),
]
# 先生役以外の10人の回答。開催日の順に、各日の答え
ANSWERS = {
    "t_d03": ["午前午後 対応可", "午前午後 対応可", "対応不可", "午前午後 対応可"],
    "t_d04": ["午前のみ 対応可", "午前午後 対応可", "午前午後 対応可", "対応不可"],
    "t_d05": ["午前午後 対応可", "対応不可", "午前午後 対応可", "午後のみ 対応可"],
    "t_d06": ["対応不可", "午前午後 対応可", "午前午後 対応可", "午前午後 対応可"],
    "t_d07": ["午前午後 対応可", "午前午後 対応可", "午前午後 対応可", "対応不可"],
    "t_d08": ["午後のみ 対応可", "対応不可", "午前午後 対応可", "午前午後 対応可"],
    "t_d09": ["午前午後 対応可", "午前午後 対応可", "午前のみ 対応可", "午前午後 対応可"],
    "t_d10": ["午前午後 対応可", "午後のみ 対応可", "対応不可", "午前午後 対応可"],
    "t_d11": ["対応不可", "午前午後 対応可", "午前午後 対応可", "午前午後 対応可"],
    "t_d12": ["午前午後 対応可", "午前午後 対応可", "午前午後 対応可", "午前のみ 対応可"],
}
CONSULT_HEADER = ("【ご相談】\n近隣の高校より、1/13(水)・1/20(水)の 14:10〜15:40 に体験授業を受けられないか"
                  "相談がありました。対応可能な日があればお選びください。")
CONSULT = {"t_d03": "1/13", "t_d09": "1/13, 1/20"}
WEEKDAY = "月火水木金土日"


def demo_email(teacher_id: str) -> str:
    return f"{teacher_id.replace('_', '')}@example.com"


def event_days(month: str = MONTH) -> list[date]:
    first, last = month_range(month)
    return [date(first.year, first.month, d) for d in range(1, last.day + 1)
            if calendar.weekday(first.year, first.month, d) == 6 and date(first.year, first.month, d) not in SKIP_DAYS]


def seed_masters(repo: Repo, teacher_a_email: str = "", teacher_b_email: str = "") -> None:
    emails = {TEACHER_A: teacher_a_email or demo_email(TEACHER_A), TEACHER_B: teacher_b_email or demo_email(TEACHER_B)}
    course_rooms = []
    for c, _, _, _, mains, backups in COURSES:
        for i, r in enumerate(mains + backups):
            course_rooms.append({"course_id": c, "room_id": r, "priority": "main" if r in mains else "backup",
                                 "sort_order": i})
    data = {
        "genre": [{"genre_id": g, "name": n, "r5_target": False} for g, n in GENRES],
        "software": [{"software_id": s, "name": n} for s, n in SOFTWARE],
        "room": [{"room_id": r, "name": n, "usable": True, "only_listed": only} for r, n, _, only in ROOMS],
        "room_software": [{"room_id": r, "software_id": s, "valid_from": None, "valid_to": None,
                           "confirmed_on": date(2026, 12, 1)} for r, _, softs, _ in ROOMS for s in softs],
        "course": [{"course_id": c, "name": n, "genre_id": g, "capacity": None, "note": ""}
                   for c, n, g, *_ in COURSES],
        "course_software": [{"course_id": c, "software_id": s} for c, _, _, softs, *_ in COURSES for s in softs],
        "course_room": course_rooms,
        "course_conflict": [{"course_id": a, "other_course_id": b} for a, b in CONFLICTS],
        "teacher": [{"teacher_id": t, "name": n, "active": True, "email": emails.get(t) or demo_email(t)}
                    for t, n, _ in TEACHERS],
        "teacher_course": [{"teacher_id": t, "course_id": c} for t, _, cs in TEACHERS for c in cs],
        "course_priority": [{"genre_id": g, "course_id": c, "rank": i}
                            for g, _ in GENRES
                            for i, c in enumerate([c for c, _, cg, *_ in COURSES if cg == g], start=1)],
        "teacher_priority": [{"course_id": c, "teacher_id": t, "rank": i}
                             for c, *_ in COURSES
                             for i, t in enumerate([t for t, _, cs in TEACHERS if c in cs], start=1)],
    }
    for table in ("course", "teacher", "room"):
        for i, r in enumerate(data[table]):
            r["sort_order"] = i
    for table in MASTER_TABLES:
        repo.replace(table, data.get(table, []))


def day_header(d: date) -> str:
    return (f"{d.month}/{d.day}({WEEKDAY[d.weekday()]})\n【午前・午後】\n講師朝礼:10:10/13:10\n"
            "授業時間:10:20～11:50／13:30～15:00")


def form_rows(month: str = MONTH) -> list[list[str]]:
    """本番のフォームと同じ並びの回答シート(1行目が見出し)。先生役以外の10人分。"""
    days = event_days(month)
    head = ["メールアドレス", "講師名をフルネームで記載ください"] + [day_header(d) for d in days] + [CONSULT_HEADER]
    names = {t: n for t, n, _ in TEACHERS}
    rows = [head]
    for t, answers in ANSWERS.items():
        rows.append([demo_email(t), names[t]] + answers[:len(days)] + [CONSULT.get(t, "対応可能な日がない")])
    return rows


def form_csv(month: str = MONTH) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(form_rows(month))
    return buf.getvalue()


def reset(repo: Repo, month: str = MONTH) -> None:
    """その月のデータと、エージェントの記録・提案を消す。マスターとエージェントの設定は残す。"""
    repo.reset_month(month)
    for table in ("agent_proposal", "agent_item"):
        if table in schema.TABLES:  # T2 で足すテーブル
            repo.delete(table, "month = ?", [month])
    if "agent_run" in schema.TABLES:
        repo.delete("agent_run")


def seed(repo: Repo, month: str = MONTH, teacher_a_email: str = "", teacher_b_email: str = "",
         office_email: str = "", form_sheet_id: str = "", with_answers: bool = False) -> None:
    """デモの初期状態を作る。何度実行しても同じ状態になる。

    with_answers=True なら、先生役以外10人の回答を対応可能日として直接入れる(手元で試すとき用。
    録画のときは回答シートに form_csv() を貼り、エージェントに取り込ませる)。
    """
    reset(repo, month)
    seed_masters(repo, teacher_a_email, teacher_b_email)
    days = event_days(month)
    repo.save_slots(month, [(d, p) for d in days for p in ("AM", "PM")])
    settings = {"agent_month": month}
    if office_email:
        settings["agent_mail_senders"] = office_email
    if form_sheet_id:
        settings["agent_form_sheet_id"] = form_sheet_id
    repo.save_agent_settings(settings)
    if with_answers:
        from . import manager, sheet_import
        records, _ = sheet_import.parse_form_rows(form_rows(month), month)
        manager.import_availability(repo, month, records)
