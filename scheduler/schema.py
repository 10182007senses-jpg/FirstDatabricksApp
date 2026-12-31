"""テーブル定義。要件定義書 7章の ER 図の16個と、開発中に足した19個。

図と表ごとの説明は docs/architecture/database.md。表を変えたら docs/architecture/make_diagrams.py で図を作り直す。

Databricks(Delta Lake / Unity Catalog)と、ローカル確認用の SQLite の両方で
同じ定義からテーブルを作ります。

調整共有シート(体験授業一覧・教室・ルール一覧)と早見表から分かったことで足したもの:
- teacher.email          : フォーム回答(メールアドレス)と講師を照合するため
- course.capacity, note  : 体験授業一覧の「定員目安」「備考・準備事項」
- room.usable            : 教室シートで「使用しない」と書かれた教室を外すため
- course_room            : 体験授業一覧の「優先して入れる教室」「予備教室」(ルール一覧 No.1)
- room_alternative       : 工事中の代わりの教室(ルール一覧 No.4、R11)
- event                  : 開催日ごとのイベント名(早見表の「イベント名」)
- course_priority, teacher_priority, key_course, course_conflict : 授業と講師の優先順位、重点授業、同時に入れない授業
- day_focus              : 開催日ごとに優先して入れたい系統
- respondent             : 回答した講師(対応日がない講師にもお礼を送るため)
- history                : 過去の早見表の実績
- sheet_raw              : Apps Script が調整共有シートの行をそのまま書き込む場所(今は使わない)

そのほかの追加:
- week_target      : R6「週ごとの系統の目安」を入力するため(day_focus に替えたので、今は使わない)
- app_setting      : 連絡文のひな形を保存するため
- availability_raw : Google フォームの回答を Apps Script がそのまま書き込む場所(今は使わない)
- master_backup    : マスターを前の状態に戻すための控え
- agent_*          : AI アシスタントと見張りエージェント(spec/SPEC-ai-agent.md)
- assignment.manual / message.subject, body / assignment_change.* : 画面で使う項目
"""
from __future__ import annotations

TABLES: dict[str, list[tuple[str, str]]] = {
    # ---- マスター(あまり変わらないデータ)。sort_order は画面に並べる順
    "teacher": [("teacher_id", "STRING"), ("name", "STRING"), ("active", "BOOLEAN"), ("email", "STRING"),
                ("sort_order", "INT")],
    "genre": [("genre_id", "STRING"), ("name", "STRING"), ("r5_target", "BOOLEAN")],
    "genre_substitute": [("genre_id", "STRING"), ("substitute_genre_id", "STRING")],
    "course": [
        ("course_id", "STRING"), ("name", "STRING"), ("genre_id", "STRING"),
        ("capacity", "INT"), ("note", "STRING"), ("sort_order", "INT"),
    ],
    "teacher_course": [("teacher_id", "STRING"), ("course_id", "STRING")],
    # 優先度。rank は 1 がいちばん優先
    # course_priority: 調整共有シート「優先度」の、系統ごとの授業の順位(1つの授業が複数の系統に載ることがある)
    # teacher_priority: 体験授業一覧の行の順(同じ授業なら上の行の講師ほど優先)
    "course_priority": [("genre_id", "STRING"), ("course_id", "STRING"), ("rank", "INT")],
    "teacher_priority": [("course_id", "STRING"), ("teacher_id", "STRING"), ("rank", "INT")],
    # 重点授業: 優先度の表の黄色いマス。2週続けて空けない(ルール一覧 No.5)。入れられないときは代わりの授業
    "key_course": [("course_id", "STRING"), ("substitute_course_id", "STRING")],
    # 同じ時間に入れない授業の組(例: デジタルアニメとデジタルイラストは同じ教室・同じ層の生徒を取り合う)
    "course_conflict": [("course_id", "STRING"), ("other_course_id", "STRING")],
    "software": [("software_id", "STRING"), ("name", "STRING")],
    "course_software": [("course_id", "STRING"), ("software_id", "STRING")],
    # only_listed: 体験授業一覧で優先・予備に書かれた授業だけに使う教室(lab1 は機械工作だけ、502・503 は esports など)
    "room": [("room_id", "STRING"), ("name", "STRING"), ("usable", "BOOLEAN"), ("only_listed", "BOOLEAN"),
             ("sort_order", "INT")],
    # priority: main / backup。sort_order: 体験授業一覧に書かれた順(優先教室が複数あるとき、先に書かれた教室から使う)
    "course_room": [("course_id", "STRING"), ("room_id", "STRING"), ("priority", "STRING"), ("sort_order", "INT")],
    "room_alternative": [
        ("room_id", "STRING"), ("alt_room_id", "STRING"), ("valid_until", "DATE"), ("note", "STRING"),
    ],
    "room_software": [
        ("room_id", "STRING"), ("software_id", "STRING"),
        ("valid_from", "DATE"), ("valid_to", "DATE"), ("confirmed_on", "DATE"),
    ],
    "slot": [("slot_id", "STRING"), ("day", "DATE"), ("period", "STRING"), ("week_key", "STRING")],
    "event": [("day", "DATE"), ("event_name", "STRING")],
    # その日に優先して入れたい系統(ジャンル)
    "day_focus": [("day", "DATE"), ("genre_id", "STRING")],
    # ---- 毎月発生するデータ
    "adjustment": [("adjustment_id", "STRING"), ("target_month", "STRING"), ("status", "STRING")],
    "availability": [("adjustment_id", "STRING"), ("teacher_id", "STRING"), ("slot_id", "STRING")],
    # フォームに回答した講師(対応可の日がない講師にもお礼の連絡をするため)
    "respondent": [("adjustment_id", "STRING"), ("teacher_id", "STRING")],
    "room_block": [("room_id", "STRING"), ("slot_id", "STRING"), ("reason", "STRING")],
    "assignment": [
        ("assignment_id", "STRING"), ("adjustment_id", "STRING"), ("slot_id", "STRING"),
        ("course_id", "STRING"), ("teacher_id", "STRING"), ("room_id", "STRING"),
        ("status", "STRING"), ("reason", "STRING"), ("manual", "BOOLEAN"),
    ],
    "message": [
        ("message_id", "STRING"), ("adjustment_id", "STRING"), ("teacher_id", "STRING"),
        ("kind", "STRING"), ("subject", "STRING"), ("body", "STRING"), ("status", "STRING"),
    ],
    "assignment_change": [
        ("change_id", "STRING"), ("adjustment_id", "STRING"), ("assignment_id", "STRING"),
        ("changed_at", "STRING"), ("summary", "STRING"), ("reason", "STRING"),
    ],
    # ---- そのほかの追加
    "week_target": [
        ("adjustment_id", "STRING"), ("week_key", "STRING"), ("genre_id", "STRING"), ("target_count", "INT"),
    ],
    # マスターの控え(前の状態に戻すため)。initial は「最初の状態」の1件
    "master_backup": [("backup_id", "STRING"), ("saved_at", "STRING"), ("label", "STRING"),
                      ("initial", "BOOLEAN"), ("data_json", "STRING")],
    "app_setting": [("setting_key", "STRING"), ("setting_value", "STRING")],
    "availability_raw": [
        ("received_at", "STRING"), ("teacher_name", "STRING"), ("day", "DATE"), ("period", "STRING"),
        ("teacher_email", "STRING"),
    ],
    # 過去の実際の割り当て(体験授業早見表から取り込む)。案を作るとき「いつもの組み合わせ」を優先するのに使う
    "history": [("day", "DATE"), ("period", "STRING"), ("course_id", "STRING"), ("teacher_id", "STRING"),
                ("room_id", "STRING")],
    # ---- AI エージェント(spec/SPEC-ai-agent.md)
    # エージェントの設定(対象月・回答シートの ID・事務の差出人など)。app_setting は画面の設定の保存で丸ごと入れ替わるので分ける
    "agent_setting": [("setting_key", "STRING"), ("setting_value", "STRING")],
    # 提案の受け箱。割り当て・マスターを変えるものは、人が承認したときだけ反映する
    "agent_proposal": [
        ("proposal_id", "STRING"), ("month", "STRING"), ("kind", "STRING"), ("source", "STRING"),
        ("title", "STRING"), ("reason", "STRING"), ("changes_json", "STRING"), ("findings_json", "STRING"),
        ("attachments_json", "STRING"), ("base_hash", "STRING"), ("status", "STRING"),
        ("created_at", "STRING"), ("decided_at", "STRING"), ("snapshot_json", "STRING"),
    ],
    # エージェントが読んだもの(フォームの行・メール)。同じものを二度処理しないための目印
    "agent_item": [
        ("source", "STRING"), ("item_key", "STRING"), ("received_at", "STRING"), ("from_addr", "STRING"),
        ("month", "STRING"), ("status", "STRING"), ("summary", "STRING"), ("detail_json", "STRING"),
        ("proposal_id", "STRING"), ("processed_at", "STRING"),
    ],
    "agent_run": [
        ("run_id", "STRING"), ("started_at", "STRING"), ("finished_at", "STRING"), ("form_rows", "INT"),
        ("mails", "INT"), ("proposals", "INT"), ("needs_review", "INT"), ("error", "STRING"),
    ],
    "sheet_raw": [("sheet_name", "STRING"), ("row_no", "INT"), ("cells_json", "STRING"), ("received_at", "STRING")],
}

SQLITE_TYPES = {"STRING": "TEXT", "DATE": "TEXT", "BOOLEAN": "INTEGER", "INT": "INTEGER"}


def ddl(table: str, qualified_name: str, dialect: str) -> str:
    cols = ", ".join(
        f"{name} {SQLITE_TYPES[typ] if dialect == 'sqlite' else typ}" for name, typ in TABLES[table]
    )
    return f"CREATE TABLE IF NOT EXISTS {qualified_name} ({cols})"
