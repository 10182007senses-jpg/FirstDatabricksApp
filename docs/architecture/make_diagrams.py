"""アーキテクチャ図(C4 のコンテナ図・コンポーネント図)と ER 図を SVG で書き出す。

コンテナ図・コンポーネント図は、コードの実際の構成(import と呼び出し関係)に合わせて手で書いてある。
ER 図の表と列は scheduler/schema.py から読む。表を足したら、下の ER_* に置き場所と線を足す
(足し忘れと、作り直し忘れは tests/test_diagrams.py が見つける)。

    python docs/architecture/make_diagrams.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from xml.sax.saxutils import escape

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scheduler.schema import TABLES  # noqa: E402

OUT = Path(__file__).parent
FONT = '"Hiragino Sans","Yu Gothic UI","Meiryo","Noto Sans CJK JP","Noto Sans JP",sans-serif'
PERSON, CONTAINER, COMPONENT, EXTERNAL, LINE = "#08427B", "#438DD5", "#85BBF0", "#999999", "#707070"


class Svg:
    def __init__(self, width: int, height: int):
        self.w, self.h = width, height
        self.items: list[str] = []
        self.labels: list[str] = []  # 線より手前に描く

    def text(self, x, y, s, size=13, color="#000", weight="normal", anchor="middle", into=None):
        (self.items if into is None else into).append(
            f'<text x="{x}" y="{y}" font-size="{size}" fill="{color}" font-weight="{weight}" '
            f'text-anchor="{anchor}">{escape(s)}</text>')

    def _block(self, x, y, w, title, kind, lines, color):
        cx = x + w / 2
        self.text(cx, y, title, 17, color, "bold")
        self.text(cx, y + 17, f"[{kind}]", 11, color)
        for i, line in enumerate(lines):
            self.text(cx, y + 44 + i * 17, line, 12, color)

    def box(self, x, y, w, h, title, kind, lines, fill, dashed=False):
        fg = "#fff" if fill in (PERSON, CONTAINER, EXTERNAL) else "#0b2a4a"
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        self.items.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="6" fill="{fill}" stroke="#2b6cb0" '
            f'stroke-opacity=".5"{dash}/>')
        self._block(x, y + h / 2 - (len(lines) * 17 + 34) / 2 + 14, w, title, kind, lines, fg)

    def person(self, x, y, w, h, title, lines):
        cx = x + w / 2
        self.items.append(f'<circle cx="{cx}" cy="{y + 34}" r="34" fill="{PERSON}"/>')
        self.items.append(f'<rect x="{x}" y="{y + 56}" width="{w}" height="{h - 56}" rx="34" fill="{PERSON}"/>')
        self._block(x, y + 84, w, title, "Person", lines, "#fff")

    def cylinder(self, x, y, w, h, title, kind, lines):
        ry = 14
        self.items.append(
            f'<path d="M{x},{y + ry} a{w / 2},{ry} 0 0 1 {w},0 v{h - 2 * ry} a{w / 2},{ry} 0 0 1 -{w},0 z" '
            f'fill="{CONTAINER}"/>'
            f'<path d="M{x},{y + ry} a{w / 2},{ry} 0 0 0 {w},0" fill="none" stroke="#fff" stroke-opacity=".5"/>')
        self._block(x, y + h / 2 - (len(lines) * 17 + 34) / 2 + 24, w, title, kind, lines, "#fff")

    def boundary(self, x, y, w, h, title, kind):
        self.items.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="none" stroke="#666" stroke-dasharray="8 6"/>')
        self.text(x + 10, y + h - 26, title, 14, "#222", "bold", "start")
        self.text(x + 10, y + h - 10, f"[{kind}]", 11, "#444", anchor="start")

    def arrow(self, points, label=None, tech=None, at=None, both=False, anchor="middle"):
        d = "M" + " L".join(f"{px},{py}" for px, py in points)
        start = ' marker-start="url(#tail)"' if both else ""
        self.items.append(
            f'<path d="{d}" fill="none" stroke="{LINE}" stroke-width="1.4" stroke-dasharray="5 4" '
            f'marker-end="url(#head)"{start}/>')
        if not label:
            return
        lines = label if isinstance(label, list) else [label]
        if at is None:
            (x1, y1), (x2, y2) = points[len(points) // 2 - 1], points[len(points) // 2]
            at = ((x1 + x2) / 2, (y1 + y2) / 2)
        x, y = at
        rows = len(lines) + (1 if tech else 0)
        width = max(len(s) for s in lines + ([tech] if tech else [])) * 12.5 + 8
        left = x - width / 2 if anchor == "middle" else x - 4 if anchor == "start" else x - width + 4
        top = y - rows * 8
        self.labels.append(
            f'<rect x="{left}" y="{top - 4}" width="{width}" height="{rows * 16 + 6}" fill="#fff" fill-opacity=".9"/>')
        for i, s in enumerate(lines):
            self.text(x, top + 10 + i * 16, s, 12, "#222", "bold", anchor, self.labels)
        if tech:
            self.text(x, top + 10 + len(lines) * 16, f"[{tech}]", 10.5, "#444", anchor=anchor, into=self.labels)

    def title(self, s, note=None):
        self.text(4, self.h - (30 if note else 12), s, 16, "#000", "bold", "start")
        if note:
            self.text(4, self.h - 10, note, 11.5, "#444", anchor="start")

    def save(self, name: str, out: Path) -> None:
        marker = ('<marker id="{0}" viewBox="0 0 10 10" refX="{1}" refY="5" markerWidth="8" markerHeight="8" '
                  'orient="{2}"><path d="M0,0 L10,5 L0,10 z" fill="' + LINE + '"/></marker>')
        body = "\n".join(self.items + self.labels)
        (out / name).write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.w} {self.h}" width="{self.w}" '
            f'height="{self.h}" font-family=\'{FONT}\'>\n'
            f'<defs>{marker.format("head", 9, "auto")}{marker.format("tail", 9, "auto-start-reverse")}</defs>\n'
            f'<rect width="{self.w}" height="{self.h}" fill="#fff"/>\n{body}\n</svg>\n', encoding="utf-8")


# ================================================================ コンテナ図

def container_diagram(out: Path = OUT) -> None:
    s = Svg(1200, 1610)
    s.person(60, 10, 240, 170, "広報の先生", ["割り当て案を確認・確定し、", "連絡文を送る"])
    s.box(440, 40, 250, 110, "先生のメール", "外部システム", ["依頼・お礼を送る"], EXTERNAL)
    s.person(860, 10, 240, 170, "講師", ["対応可能日をフォームで回答する"])
    s.box(860, 250, 240, 110, "Googleフォーム", "外部システム", ["講師の対応可能日を集める"], EXTERNAL)

    s.boundary(20, 430, 1160, 440, "KUMIT 本番(アプリ trial-class-scheduler)", "Software System")
    s.box(60, 480, 360, 180, "Webアプリ", "Container: Databricks Apps / Dash(Python)",
          ["準備・割り当て案・連絡文・マスター・設定と、", "AI アシスタント(チャット)",
           "案の作成とルール判定はプログラムが行う"], CONTAINER)
    s.cylinder(760, 480, 340, 180, "テーブル群", "Container: Delta Lake / Unity Catalog",
               ["表は35個(ER 図を参照)", "スキーマ workspace.trial_class_scheduler"])
    s.box(480, 730, 330, 100, "最初の取り込み", "手元で1回だけ: tools/load_masters.py",
          ["調整共有シートの Excel → マスター"], CONTAINER, dashed=True)
    s.box(60, 930, 360, 120, "生成AI", "外部システム: Databricks のモデル",
          ["Gemma 3 12B: 開いたときの話しかけ", "Qwen3.5 122B: チャット・メールの読み取り"], EXTERNAL)

    s.boundary(20, 1120, 1160, 280, "デモ環境(アプリ kumit-demo・データはすべて架空)", "Software System")
    s.box(60, 1170, 300, 130, "デモ用Webアプリ", "Container: Databricks Apps / Dash",
          ["本番と同じコード", "提案カードの承認・却下・取り消し"], CONTAINER)
    s.cylinder(450, 1165, 300, 140, "デモ用テーブル群", "Container: Delta Lake",
               ["本番と同じ形", "スキーマ workspace.kumit_demo"])
    s.box(840, 1160, 300, 150, "見張りエージェント", "Container: Databricks Job — agent/run.py",
          ["フォームの回答とメールを読み、", "提案を作る(反映は人が承認)", "手動で実行。本番では動かない"], CONTAINER)
    s.box(840, 1450, 300, 100, "回答シート・Gmail", "外部システム: テスト用 Google アカウント",
          ["読み取りの権限だけ使う"], EXTERNAL)

    s.arrow([(120, 180), (120, 480)], "操作する", "HTTPS", at=(120, 395))
    s.arrow([(300, 95), (440, 95)], "コピーして送信", "手動", at=(370, 72))
    s.arrow([(690, 95), (860, 95)], "送る", "メール", at=(775, 72))
    s.arrow([(980, 180), (980, 250)], "回答する")
    s.arrow([(860, 305), (240, 305), (240, 180)], "回答を Excel・CSV で保存し、「① 準備」で選ぶ", "手動", at=(550, 305))
    s.arrow([(420, 570), (760, 570)], "読み書き(起動時に表を用意)", "SQL ウェアハウス", at=(590, 570), both=True)
    s.arrow([(810, 780), (930, 780), (930, 660)], "書き込む", at=(930, 730))
    s.arrow([(400, 660), (400, 930)], ["質問と、ツールで読んだデータ", "(講師名は記号に置き換える)"], "HTTPS", at=(290, 745),
            both=True)
    s.arrow([(210, 1170), (210, 1050)], "チャット", at=(210, 1092), both=True)
    s.arrow([(900, 1160), (900, 990), (420, 990)], "メールの文を読ませる(講師名は記号)", "HTTPS", at=(670, 990), both=True)
    s.arrow([(360, 1235), (450, 1235)], both=True)
    s.arrow([(840, 1235), (750, 1235)], both=True)
    s.arrow([(990, 1450), (990, 1310)], "読む", "Sheets API・Gmail API", at=(990, 1424))
    s.title("コンテナ図:KUMIT(コードから作成)",
            "補足:連絡文は下書きまでで、アプリからは送らない。手元で動かすときは、テーブル群の代わりに SQLite を使う。")
    s.save("container.svg", out)


# ================================================================ コンポーネント図

def component_diagram(out: Path = OUT) -> None:
    s = Svg(1200, 1500)
    s.person(480, 10, 240, 170, "広報の先生", ["確認・修正・確定する"])
    s.boundary(12, 230, 1184, 1000, "Webアプリ", "Container: Databricks Apps / Dash")

    s.box(40, 270, 430, 120, "月次調整と設定の画面", "Component: Dash — app.py",
          ["① 準備・② 割り当て案・③ 連絡文・設定", "表示と操作だけ(計算はしない)"], COMPONENT)
    s.box(500, 270, 200, 120, "マスターの画面", "ui_masters.py", ["授業・講師・教室・優先度", "前の状態に戻す"], COMPONENT)
    s.box(730, 270, 430, 120, "AI アシスタントの画面", "Component: Dash — ui_chat.py",
          ["チャットと提案カード", "承認・却下・取り消しは人がボタンで行う"], COMPONENT)

    s.box(40, 470, 430, 120, "割り当て管理", "Component: Python — scheduler/manager.py",
          ["回答の取り込み・案を作る・修正・確定・", "連絡文を作る(F1/F4/F7/F8/F14)"], COMPONENT)
    s.box(500, 470, 200, 120, "マスターの読み書き", "masters.py", ["1件分をまとめて保存(F2)", "控えを取る・戻す"], COMPONENT)
    s.box(730, 470, 200, 120, "提案の受け箱", "proposal.py", ["提案を作る・承認で反映", "最後の1件を取り消す"], COMPONENT)
    s.box(960, 470, 200, 120, "チャットのツール", "chat.py", ["データを読む", "提案を作る(反映しない)"], COMPONENT)

    s.box(40, 690, 200, 120, "割り当て作成", "solver.py", ["案を作る(F4)", "代わりの授業(F9)", "組めない理由(F5)"], COMPONENT)
    s.box(270, 690, 200, 120, "理由説明", "reasons.py", ["事実から理由を", "組み立てる(F6)"], COMPONENT)
    s.box(500, 690, 200, 120, "連絡文作成", "messages.py", ["ひな形に日程を入れる(F8)", "割り当てとの照合"], COMPONENT)
    s.box(730, 690, 200, 120, "早見表", "quickref.py", ["画面と Excel の並び・色"], COMPONENT)
    s.box(960, 690, 200, 120, "1枠だけ直す", "repair.py", ["代わりの講師・教室を探す"], COMPONENT)

    s.box(40, 900, 430, 120, "ルール判定", "Component: Python — scheduler/rules.py",
          ["Must / Should / 警告を判定する", "DB にも画面にも触らない"], COMPONENT)
    s.box(500, 900, 200, 120, "シートの読み取り", "sheet_import.py", ["フォーム回答・調整共有", "シートの Excel を読む"], COMPONENT)
    s.box(730, 900, 430, 120, "AI の呼び出し", "Component: Python — scheduler/llm.py",
          ["講師名を記号に置き換えて送り、", "返ってきた文の名前を戻す"], COMPONENT)
    s.box(40, 1080, 660, 90, "データアクセス", "Component: data_access.py + schema.py",
          ["テーブルの読み書きを一か所に集める(Databricks SQL / 手元は SQLite)"], COMPONENT)

    s.cylinder(200, 1270, 340, 130, "テーブル群", "Container: Delta Lake / Unity Catalog", ["35個(ER 図を参照)"])
    s.box(800, 1280, 300, 110, "生成AI", "外部システム: Databricks のモデル", ["Gemma 3 12B・Qwen3.5 122B"], EXTERNAL)

    s.arrow([(500, 160), (255, 270)], "操作する", "HTTPS", at=(340, 208))
    s.arrow([(600, 180), (600, 270)])
    s.arrow([(700, 160), (945, 270)], "質問・承認", "HTTPS", at=(860, 208))
    s.arrow([(200, 390), (200, 470)], "関数を呼ぶ", at=(200, 432))
    s.arrow([(600, 390), (600, 470)])
    s.arrow([(830, 390), (830, 470)], "承認など", at=(830, 432))
    s.arrow([(1060, 390), (1060, 470)], "質問する", at=(1060, 432))
    s.arrow([(960, 530), (930, 530)])
    s.arrow([(945, 390), (945, 650), (830, 650), (830, 690)], "Excel を作る", at=(860, 650))
    s.arrow([(140, 590), (140, 690)], "呼び出す", at=(140, 645))
    s.arrow([(370, 590), (370, 690)])
    s.arrow([(430, 590), (430, 645), (600, 645), (600, 690)])
    s.arrow([(1060, 590), (1060, 690)])
    s.arrow([(140, 810), (140, 900)], "判定を使う", at=(140, 860))
    s.arrow([(370, 810), (370, 900)])
    s.arrow([(470, 560), (485, 560), (485, 960), (500, 960)])
    s.arrow([(40, 530), (26, 530), (26, 1125), (40, 1125)], "読み書き", at=(32, 1055), anchor="start")
    s.arrow([(700, 545), (712, 545), (712, 1100), (700, 1100)])
    s.arrow([(730, 560), (720, 560), (720, 1120), (700, 1120)])
    s.arrow([(1160, 520), (1174, 520), (1174, 960), (1160, 960)], "依頼", at=(1168, 850), anchor="end")
    s.arrow([(1160, 545), (1186, 545), (1186, 1145), (700, 1145)], "読む", at=(1080, 1145))
    s.arrow([(370, 1170), (370, 1270)], "SQL", at=(370, 1212), both=True)
    s.arrow([(950, 1020), (950, 1280)], "講師名を伏せて依頼・返却", "HTTPS", at=(950, 1082), both=True)
    s.title("コンポーネント図:Webアプリ(コードから作成)",
            "補足:線はおもな呼び出しだけ。画面からデータアクセスを直接呼ぶ線、提案・1枠だけ直すからルール判定への線などは省いた。")
    s.save("component.svg", out)


# ================================================================ ER 図

# 要件定義書(2026-10-22)7章の ER 図にある16個
ORIGINAL = {
    "teacher", "genre", "genre_substitute", "course", "teacher_course", "software", "course_software", "room",
    "room_software", "slot", "adjustment", "availability", "room_block", "assignment", "message", "assignment_change",
}
# 表は残っているが、今は読み書きしていないもの
UNUSED = {"week_target", "availability_raw", "sheet_raw"}
# 要件定義書の表に、最初の版(2026-11-17)のあとで足した列
ADDED_COLUMNS = {("teacher", "email"), ("teacher", "sort_order"), ("course", "capacity"), ("course", "note"),
                 ("course", "sort_order"), ("room", "usable"), ("room", "only_listed"), ("room", "sort_order")}
JP = {
    "teacher": "講師", "genre": "系統", "genre_substitute": "代わりの系統", "course": "体験授業",
    "teacher_course": "担当できる授業", "course_priority": "授業の優先度", "teacher_priority": "講師の優先順位",
    "key_course": "重点授業", "course_conflict": "同時に入れない授業", "software": "ソフト",
    "course_software": "必要なソフト", "room": "教室", "course_room": "優先・予備の教室",
    "room_alternative": "代わりの教室", "room_software": "教室のソフト", "slot": "開催枠", "event": "イベント名",
    "day_focus": "優先する系統", "adjustment": "月ごとの調整", "availability": "対応可能日", "respondent": "回答した講師",
    "room_block": "使えない教室", "assignment": "割り当て", "message": "連絡文", "assignment_change": "修正の記録",
    "week_target": "週の目安", "history": "過去の割り当て", "master_backup": "マスターの控え", "app_setting": "画面の設定",
    "agent_setting": "エージェントの設定", "agent_proposal": "提案", "agent_item": "読んだもの", "agent_run": "実行の記録",
    "availability_raw": "フォーム回答の生データ", "sheet_raw": "共有シートの生データ",
}
# 行を1つに決める列(Databricks には制約として登録していない)
KEYS = {
    "teacher": ["teacher_id"], "genre": ["genre_id"], "course": ["course_id"], "software": ["software_id"],
    "room": ["room_id"], "slot": ["slot_id"], "adjustment": ["adjustment_id"], "assignment": ["assignment_id"],
    "message": ["message_id"], "assignment_change": ["change_id"], "master_backup": ["backup_id"],
    "app_setting": ["setting_key"], "agent_setting": ["setting_key"], "agent_proposal": ["proposal_id"],
    "agent_run": ["run_id"], "event": ["day"], "day_focus": ["day"],
}
# 図ごとの置き場所(左の列から。"*" は、ほかの図にある表を参照用に小さく出す)と、線(子の表.列 → 親の表.列)
ER_MASTER = [
    ["genre_substitute", "key_course", "course_conflict", "course_software", "software"],
    ["genre", "course", "room_software"],
    ["course_priority", "teacher_course", "teacher_priority", "course_room", "room"],
    ["teacher", "room_alternative"],
]
LINKS_MASTER = [
    ("genre_substitute", "genre_id", "genre"), ("genre_substitute", "substitute_genre_id", "genre"),
    ("key_course", "course_id", "course"), ("key_course", "substitute_course_id", "course"),
    ("course_conflict", "course_id", "course"), ("course_conflict", "other_course_id", "course"),
    ("course_software", "course_id", "course"), ("course_software", "software_id", "software"),
    ("course", "genre_id", "genre"), ("room_software", "software_id", "software"), ("room_software", "room_id", "room"),
    ("course_priority", "genre_id", "genre"), ("course_priority", "course_id", "course"),
    ("teacher_course", "course_id", "course"), ("teacher_course", "teacher_id", "teacher"),
    ("teacher_priority", "course_id", "course"), ("teacher_priority", "teacher_id", "teacher"),
    ("course_room", "course_id", "course"), ("course_room", "room_id", "room"),
    ("room_alternative", "room_id", "room"), ("room_alternative", "alt_room_id", "room"),
]
ER_MONTHLY = [
    ["*teacher", "*course", "*room"],
    ["respondent", "message", "availability", "assignment", "room_block", "history"],
    ["adjustment", "assignment_change", "slot"],
    ["week_target", "*genre", "day_focus", "event"],
]
LINKS_MONTHLY = [
    ("respondent", "adjustment_id", "adjustment"), ("respondent", "teacher_id", "teacher"),
    ("message", "adjustment_id", "adjustment"), ("message", "teacher_id", "teacher"),
    ("availability", "adjustment_id", "adjustment"), ("availability", "teacher_id", "teacher"),
    ("availability", "slot_id", "slot"),
    ("assignment", "adjustment_id", "adjustment"), ("assignment", "slot_id", "slot"),
    ("assignment", "course_id", "course"), ("assignment", "teacher_id", "teacher"), ("assignment", "room_id", "room"),
    ("room_block", "room_id", "room"), ("room_block", "slot_id", "slot"),
    ("history", "course_id", "course"), ("history", "teacher_id", "teacher"), ("history", "room_id", "room"),
    ("assignment_change", "adjustment_id", "adjustment"), ("assignment_change", "assignment_id", "assignment"),
    ("week_target", "adjustment_id", "adjustment"), ("week_target", "genre_id", "genre"),
    ("day_focus", "genre_id", "genre"), ("day_focus", "day", "slot"), ("event", "day", "slot"),
]
ER_SYSTEM = [
    ["agent_run", "agent_setting"], ["agent_item"], ["agent_proposal"],
    ["app_setting", "master_backup", "availability_raw", "sheet_raw"],
]
LINKS_SYSTEM = [("agent_item", "proposal_id", "agent_proposal")]
ER = {
    "er-master.svg": ("ER 図 1/3:マスター(15個)", ER_MASTER, LINKS_MASTER),
    "er-monthly.svg": ("ER 図 2/3:開催日と毎月のデータ(12個)", ER_MONTHLY, LINKS_MONTHLY),
    "er-system.svg": ("ER 図 3/3:AI アシスタント・設定・控え・取り込み(8個)", ER_SYSTEM, LINKS_SYSTEM),
}
COL_W, GUTTER, ROW, HEAD, GAP, LEFT, TOP = 250, 74, 18, 44, 26, 20, 20
BLUE, GREEN, GRAY = "#1F5FA8", "#2E7D4F", "#8A8A8A"
LANES = ["#1F5FA8", "#C05621", "#6B46C1", "#2E7D4F", "#B83280"]


def er_diagram(name: str, out: Path = OUT) -> None:
    title, columns, links = ER[name]
    box: dict[str, tuple[int, int, int, list[str]]] = {}  # 表 -> (列の番号, x, y, 出す列名)
    bottom = 0
    for i, tables in enumerate(columns):
        y = TOP
        for t in tables:
            t, stub = t.lstrip("*"), t.startswith("*")
            cols = KEYS[t] if stub else [c for c, _ in TABLES[t]]
            box[t] = (i, LEFT + i * (COL_W + GUTTER), y, cols)
            y += HEAD + ROW * len(cols) + 8 + GAP
        bottom = max(bottom, y)
    s = Svg(LEFT + len(columns) * (COL_W + GUTTER), bottom + 84)
    stubs = {t[1:] for tables in columns for t in tables if t.startswith("*")}
    fk = {(a, c) for a, c, _ in links}

    # 線は列のあいだを通す。行き先の表ごとに、通り道と色を分ける
    lanes: dict[int, list[str]] = {}
    paths = []
    for child, col, parent in links:
        ci, cx, cy, ccols = box[child]
        pi, px, py, pcols = box[parent]
        gutter = min(ci, pi) if ci != pi else ci
        lane = lanes.setdefault(gutter, [])
        if parent not in lane:
            lane.append(parent)
        paths.append((child, col, parent, gutter))
    for child, col, parent, gutter in paths:
        ci, cx, cy, ccols = box[child]
        pi, px, py, pcols = box[parent]
        k = lanes[gutter].index(parent)
        lx = LEFT + gutter * (COL_W + GUTTER) + COL_W + 18 + k * 12
        color = LANES[k % len(LANES)]
        to = "day" if col == "day" else KEYS[parent][0]
        y1 = cy + HEAD + ROW * ccols.index(col) + 9
        y2 = py + HEAD + ROW * pcols.index(to) + 9
        x1 = cx + COL_W if ci <= gutter else cx
        x2 = px + COL_W if pi <= gutter else px
        d1 = 1 if ci <= gutter else -1
        d2 = 1 if pi <= gutter else -1
        s.items.append(f'<path d="M{x1},{y1} H{lx} V{y2} H{x2}" fill="none" stroke="{color}" stroke-width="1.3"/>')
        # 子の側は「多」(三つまた)、親の側は「1」(縦線)
        s.items.append(f'<path d="M{x1 + 9 * d1},{y1} L{x1},{y1 - 5} M{x1 + 9 * d1},{y1} L{x1},{y1 + 5} '
                       f'M{x2 + 7 * d2},{y2 - 5} V{y2 + 5}" fill="none" stroke="{color}" stroke-width="1.3"/>')

    for t, (_, x, y, cols) in box.items():
        color = GRAY if t in stubs or t in UNUSED else BLUE if t in ORIGINAL else GREEN
        dash = ' stroke-dasharray="6 4"' if t in stubs or t in UNUSED else ""
        h = HEAD + ROW * len(cols) + 8
        s.items.append(f'<rect x="{x}" y="{y}" width="{COL_W}" height="{h}" rx="4" fill="#fff" stroke="{color}"{dash}/>')
        s.items.append(f'<rect x="{x}" y="{y}" width="{COL_W}" height="36" rx="4" fill="{color}"/>')
        s.text(x + 10, y + 15, t, 13, "#fff", "bold", "start")
        note = "(マスターの図を参照)" if t in stubs else "(今は使っていない)" if t in UNUSED else ""
        s.text(x + 10, y + 30, JP[t] + note, 11, "#fff", anchor="start")
        types = dict(TABLES[t])
        for i, c in enumerate(cols):
            cy = y + HEAD + ROW * i + 13
            mark = "PK" if c in KEYS.get(t, []) else "FK" if (t, c) in fk else ""
            s.text(x + 10, cy, mark, 9.5, "#666", "bold", "start")
            s.text(x + 34, cy, c, 12, GREEN if (t, c) in ADDED_COLUMNS else "#222",
                   "bold" if mark == "PK" or (t, c) in ADDED_COLUMNS else "normal", "start")
            s.text(x + COL_W - 10, cy, types[c], 9.5, "#777", anchor="end")

    ly = bottom + 8
    for i, (color, label) in enumerate([(BLUE, "要件定義書の ER 図にある表"), (GREEN, "開発中に足した表・列(緑の太字)"),
                                        (GRAY, "今は使っていない表・ほかの図の表")]):
        s.items.append(f'<rect x="{LEFT + i * 290}" y="{ly}" width="14" height="14" rx="3" fill="{color}"/>')
        s.text(LEFT + 22 + i * 290, ly + 12, label, 12, "#222", anchor="start")
    s.title(title, "表と列は scheduler/schema.py から作成。PK・FK は意味の上でのつながりで、Databricks に制約としては登録していない。")
    s.save(name, out)


def make_all(out: Path = OUT) -> list[str]:
    container_diagram(out)
    component_diagram(out)
    for name in ER:
        er_diagram(name, out)
    return ["container.svg", "component.svg", *ER]


if __name__ == "__main__":
    print("書き出しました:", ", ".join(make_all()))
