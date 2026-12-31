"""ルール判定・割り当て作成・連絡文・データアクセスのテスト(SQLite で実行)。"""
from datetime import date

import pytest

from scheduler import llm, manager, messages, reasons, rules, sample_data, solver
from scheduler.data_access import Repo, SqliteBackend
from scheduler.models import Assignment, RoomSoftware, Settings, slot_id_of

MONTH = "2026-12"  # 日曜は 6, 13, 20, 27 日
D1, D2, D3, D4 = date(2026, 12, 6), date(2026, 12, 13), date(2026, 12, 20), date(2026, 12, 27)


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    sample_data.seed_masters(r, confirmed_on=date(2026, 11, 1))
    sample_data.seed_month(r, MONTH)
    return r


def rule_ids(findings):
    return sorted({f.rule for f in findings})


# ------------------------------------------------------------ ルール判定

def test_must_rules_detect_each_violation(repo):
    ctx = repo.load(MONTH).ctx
    am, pm = slot_id_of(D1, "AM"), slot_id_of(D1, "PM")
    ok = Assignment("a1", am, "c_illust", "t_01", "r_404")
    assert rules.check_must([ok], ctx) == []

    # R1: 井上は 12/6 午前に対応可能日を出していない
    assert rule_ids(rules.check_must([Assignment("a", am, "c_illust", "t_02", "r_404")], ctx)) == ["R1"]
    # R2: 401 に CLIP STUDIO は入っていない
    assert rule_ids(rules.check_must([Assignment("a", am, "c_illust", "t_01", "r_401")], ctx)) == ["R2"]
    # R3: 同じ枠で同じ教室
    two = [ok, Assignment("a2", am, "c_anime", "t_03", "r_404")]
    assert "R3" in rule_ids(rules.check_must(two, ctx))
    # R4: 同じ枠で同じ講師
    two = [Assignment("a1", pm, "c_illust", "t_01", "r_404"), Assignment("a2", pm, "c_anime", "t_01", "r_403")]
    assert "R4" in rule_ids(rules.check_must(two, ctx))
    # R9: 12/13 午前の 404 は保護者会
    blocked = Assignment("a", slot_id_of(D2, "AM"), "c_illust", "t_01", "r_404")
    assert "R9" in rule_ids(rules.check_must([blocked], ctx))
    # 担当できない授業
    assert "担当" in rule_ids(rules.check_must([Assignment("a", am, "c_cg", "t_01", "r_402")], ctx))


def test_r2_uses_software_installed_on_that_date(repo):
    repo.replace("room_software", [
        {"room_id": "r_404", "software_id": "s_clip", "valid_from": date(2026, 12, 10), "valid_to": None,
         "confirmed_on": date(2026, 11, 1)}])
    ctx = repo.load(MONTH).ctx
    assert rules.missing_software(ctx, "r_404", "c_illust", D1) == ["s_clip"]  # 導入前
    assert rules.missing_software(ctx, "r_404", "c_illust", D3) == []  # 導入後


def test_r5_gap_and_substitute(repo):
    ctx = repo.load(MONTH).ctx
    cg = [Assignment("a", slot_id_of(D1, "AM"), "c_cg", "t_07", "r_402")]
    gaps = {(g, ctx.slots[slot_id_of(D2, "AM")].week_key) for g, w1, _ in
            rules.r5_gaps(rules.genre_coverage(cg, ctx), ctx) if g == "g_cg" for w1 in [w1]}
    assert gaps  # CG は 2 週目以降のどこかで 2 週続けて空く

    # VFX(CG の代わりにできる系統)が 3 週目に入れば、CG は「入っている」とみなす
    with_vfx = cg + [Assignment("b", slot_id_of(D3, "AM"), "c_vfx", "t_08", "r_402")]
    assert not [g for g, _, _ in rules.r5_gaps(rules.genre_coverage(with_vfx, ctx), ctx) if g == "g_cg"]


def test_r10_warns_on_stale_software_info(repo):
    repo.replace("room_software", [
        {"room_id": "r_404", "software_id": "s_clip", "valid_from": None, "valid_to": None,
         "confirmed_on": date(2025, 4, 1)}])
    ctx = repo.load(MONTH).ctx
    a = Assignment("a", slot_id_of(D1, "AM"), "c_illust", "t_01", "r_404")
    assert rule_ids(rules.check_warnings([a], ctx)) == ["R10"]


# ------------------------------------------------------------ 割り当て作成

def test_generated_plan_has_no_must_violation_and_places_everyone(repo):
    ctx = repo.load(MONTH).ctx
    plan = solver.generate(ctx)
    assert plan
    assert rules.check_must(plan, ctx) == []
    assert rules.unassigned_teachers(plan, ctx) == []  # R8
    assert not rules.r5_gaps(rules.genre_coverage(plan, ctx), ctx)  # R5(CG は VFX で代わり)
    per_slot = {}
    for a in plan:
        per_slot[a.slot_id] = per_slot.get(a.slot_id, 0) + 1
    assert max(per_slot.values()) <= len(ctx.rooms)


def test_generate_is_deterministic(repo):
    ctx = repo.load(MONTH).ctx
    key = lambda plan: [(a.slot_id, a.course_id, a.teacher_id, a.room_id) for a in plan]
    assert key(solver.generate(ctx)) == key(solver.generate(ctx))


def test_cg_weeks_are_covered_by_substitute_with_reason(repo):
    ctx = repo.load(MONTH).ctx
    plan = solver.generate(ctx)
    reasons.fill_reasons(plan, ctx)
    late_weeks = {ctx.slots[slot_id_of(d, "AM")].week_key for d in (D3, D4)}
    vfx_late = [a for a in plan if ctx.genre_of(a.course_id) == "g_vfx"
                and ctx.slots[a.slot_id].week_key in late_weeks]
    assert vfx_late  # 木村(CG)が来られない後半は VFX 系で代わり
    assert any("F9" in a.reason for a in plan)
    assert all(a.reason for a in plan)


def test_explain_unplaced_names_the_rule(repo):
    # 加藤の唯一の対応可能枠で、Unity が使える教室を両方ふさぐ
    only = slot_id_of(D2, "PM")
    repo.save_room_blocks(MONTH, {("r_401", only): "esports大会", ("r_403", only): "esports大会"})
    ctx = repo.load(MONTH).ctx
    plan = solver.generate(ctx)
    assert "t_06" in rules.unassigned_teachers(plan, ctx)
    notes = [n for n in solver.explain_unplaced(plan, ctx) if "加藤" in n]
    assert notes and "R9" in notes[0]


# ------------------------------------------------------------ 手順(割り当て管理)

def test_full_flow_create_edit_confirm_messages(repo):
    assert manager.create_plan(repo, MONTH) > 0
    bundle = repo.load(MONTH)
    assert bundle.status == "draft"

    # 先生が 1 行を、ソフトの入っていない教室に直す → 再チェックで R2、確定できない
    rows = [vars(a).copy() for a in bundle.assignments]
    target = next(r for r in rows if r["course_id"] == "c_illust")
    target["room_id"] = "r_402"
    assert manager.save_edits(repo, MONTH, rows, "テスト") == 1
    assert "R2" in rule_ids(manager.confirm(repo, MONTH))
    assert repo.load(MONTH).status == "draft"
    assert repo.count_changes(MONTH) == 1

    # 元に戻して確定
    target["room_id"] = "r_404"
    manager.save_edits(repo, MONTH, rows, "")
    assert manager.confirm(repo, MONTH) == []
    bundle = repo.load(MONTH)
    assert bundle.status == "confirmed"
    assert all(a.status == "confirmed" for a in bundle.assignments)

    # 連絡文: 割り当てとの食い違いは 0 件
    assert manager.create_messages(repo, MONTH, "鈴木") == []
    bundle = repo.load(MONTH)
    kinds = {m.kind for m in bundle.messages}
    assert "notice" in kinds and "hp" not in kinds
    aoki = next(m for m in bundle.messages if m.teacher_id == "t_01")
    assert aoki.body.startswith("青木先生")
    for line in messages.teacher_schedule("t_01", bundle.assignments, bundle.ctx):
        assert line in aoki.body


def test_messages_cannot_be_created_before_confirm(repo):
    manager.create_plan(repo, MONTH)
    with pytest.raises(ValueError):
        manager.create_messages(repo, MONTH)


def test_unplaced_teacher_gets_thanks_message(repo):
    only = slot_id_of(D2, "PM")
    repo.save_room_blocks(MONTH, {("r_401", only): "esports大会", ("r_403", only): "esports大会"})
    # 対応可の日がなかった講師(フォームには回答した)
    repo.save_respondents(MONTH, {"t_06", "t_02"} | {t for t, _ in repo.load(MONTH).ctx.availability})
    ctx = repo.load(MONTH).ctx
    repo.save_availability(MONTH, {(t, s) for t, s in ctx.availability if t != "t_02"})
    manager.create_plan(repo, MONTH)
    assert manager.confirm(repo, MONTH) == []
    manager.create_messages(repo, MONTH, "竹内")
    msgs = {m.teacher_id: m for m in repo.load(MONTH).messages}
    assert msgs["t_06"].kind == "unplaced" and "教室の兼ね合い" in msgs["t_06"].body
    assert msgs["t_02"].kind == "declined" and "ご調整が難しい" in msgs["t_02"].body
    assert "竹内です。" in msgs["t_02"].body and "12月" in msgs["t_02"].body


def test_addition_message_after_edit(repo):
    """送信済みのあとで日程を増やしたら、増えた分だけ追加依頼を作る。送った分は残す。"""
    manager.create_plan(repo, MONTH)
    plan = repo.load(MONTH).assignments
    extra = plan[-1]
    repo.save_assignments(MONTH, plan[:-1])  # 1件を外して確定・送信
    assert manager.confirm(repo, MONTH) == []
    manager.create_messages(repo, MONTH)
    manager.mark_contacted(repo, MONTH)
    sent = repo.load(MONTH).messages
    manager.unconfirm(repo, MONTH)
    bundle = repo.load(MONTH)
    assert {m.message_id for m in bundle.messages} == {m.message_id for m in sent}
    repo.save_assignments(MONTH, bundle.assignments + [extra])  # あとで足す
    assert manager.confirm(repo, MONTH) == []
    assert manager.create_messages(repo, MONTH) == []
    msgs = repo.load(MONTH).messages
    add = [m for m in msgs if m.kind == "addition"]
    assert [m.teacher_id for m in add] == [extra.teacher_id] and "追加" in add[0].subject
    assert sum(m.status == "sent" for m in msgs) == len(sent)


def test_previous_month_confirmed_assignments_feed_r5(repo):
    manager.create_plan(repo, MONTH)
    manager.confirm(repo, MONTH)
    sample_data.seed_month(repo, "2027-01")
    ctx = repo.load("2027-01").ctx
    assert ctx.previous and all(p.day.month == 12 for p in ctx.previous)


# ------------------------------------------------------------ 取り込み

def test_import_availability_csv(repo):
    text = "講師名,日付,時間帯\n青木先生,2026/12/6,午前\n井上,12/13(日),終日\n山田,2026-12-06,午前\n青木,2026-12-07,午前\n"
    n, notes = manager.import_availability(repo, MONTH, manager.parse_availability_csv(text))
    ctx = repo.load(MONTH).ctx
    assert n == 3
    assert ctx.availability == {
        ("t_01", slot_id_of(D1, "AM")), ("t_02", slot_id_of(D2, "AM")), ("t_02", slot_id_of(D2, "PM"))}
    assert any("山田" in x for x in notes) and any("12/7" in x for x in notes)


def test_import_past_assignments_and_check(repo):
    text = "日付,時間帯,体験授業,講師,教室\n2026-12-06,午前,デジタルイラスト体験,青木,404\n" \
           "2026-12-06,午前,3DCGモデリング体験,木村,401\n"
    n, notes = manager.import_assignments_csv(repo, MONTH, text)
    assert n == 2 and notes == []
    bundle = repo.load(MONTH)
    assert rule_ids(rules.check_must(bundle.assignments, bundle.ctx)) == ["R2"]  # 401 に Maya はない


# ------------------------------------------------------------ LLM(講師名を渡さない)

def test_llm_never_sees_teacher_names(repo):
    seen = []

    def transport(system, user):
        seen.append(system + user)
        return user  # そのまま返す

    client = llm.LLMClient(transport=transport)
    out = client.complete("説明して", "青木先生と工藤先生の割り当て", ["青木", "工藤"])
    assert "青木" not in seen[0] and "工藤" not in seen[0] and "講師A" in seen[0]
    assert out == "青木先生と工藤先生の割り当て"


def test_polish_reasons_and_messages_with_llm(repo):
    prompts = []

    def transport(system, user):
        prompts.append(user)
        if "JSON" in system:
            import json
            return json.dumps({item["id"]: f"{item['講師']}の都合に合わせました。" for item in json.loads(user)},
                              ensure_ascii=False)
        return user.replace("いつもお世話になっております。", "いつもありがとうございます。")

    client = llm.LLMClient(transport=transport)
    manager.create_plan(repo, MONTH)
    assert manager.polish_reasons(repo, MONTH, client)
    bundle = repo.load(MONTH)
    names = [t.name for t in bundle.ctx.teachers.values()]
    assert all(not any(n in p for n in names) for p in prompts)
    first = bundle.assignments[0]
    assert first.reason == f"{bundle.ctx.teacher_name(first.teacher_id)}の都合に合わせました。"

    manager.confirm(repo, MONTH)
    assert manager.create_messages(repo, MONTH, "鈴木", client) == []
    msgs = repo.load(MONTH).messages
    # 講師への依頼メールは先生の決まった形のまま(AI で変えない)
    assert all(m.body.endswith("どうぞ、引き続きよろしくお願いいたします。") for m in msgs if m.kind == "notice")
    assert all(not any(n in p for n in names) for p in prompts)


def test_llm_output_that_drops_schedule_placeholder_is_rejected(repo):
    client = llm.LLMClient(transport=lambda s, u: "日程は後ほどお送りします。")
    manager.create_plan(repo, MONTH)
    manager.confirm(repo, MONTH)
    assert manager.create_messages(repo, MONTH, "鈴木", client) == []  # 定型文に戻るので食い違いなし


def test_settings_roundtrip(repo):
    s = repo.load_settings()
    s.creator_day_max, s.reserve_rooms, s.mail_subject = 4, 9, "件名 {月}"
    repo.save_settings(s)
    loaded = repo.load_settings()
    assert loaded.mail_subject == "件名 {月}"
    assert (loaded.creator_day_max, loaded.reserve_rooms) == (5, 1)  # 画面から消した設定は保存も読み込みもしない


def test_llm_uses_ai_gateway_for_uc_model_service(monkeypatch):
    import requests

    calls = []

    class FakeConfig:
        host = "https://example.cloud.databricks.com"

        def authenticate(self):
            return {"Authorization": "Bearer x"}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "講師Aです"}}]}

    monkeypatch.setattr("databricks.sdk.core.Config", FakeConfig)
    monkeypatch.setattr(requests, "post", lambda url, **kw: calls.append((url, kw["json"])) or FakeResp())

    assert llm.LLMClient("system.ai.gemma-3-12b").complete("s", "青木", ["青木"]) == "青木です"
    assert calls[-1][0].endswith("/ai-gateway/mlflow/v1/chat/completions")
    assert calls[-1][1]["model"] == "system.ai.gemma-3-12b"

    llm.LLMClient("databricks-gpt-oss-20b").complete("s", "u", [])
    assert calls[-1][0].endswith("/serving-endpoints/databricks-gpt-oss-20b/invocations")
    assert "model" not in calls[-1][1]


def test_notice_mail_follows_teachers_format(repo):
    """依頼メールは件名・本文とも広報の先生の形(講師朝礼・授業時間はどの授業も同じ)。"""
    manager.create_plan(repo, MONTH)
    manager.confirm(repo, MONTH)
    assert manager.create_messages(repo, MONTH, "竹内") == []
    b = repo.load(MONTH)
    notice = next(m for m in b.messages if m.kind == "notice")
    assert notice.subject == f"【確認後ご返信願い】{int(MONTH[5:])}月の体験授業依頼日について"
    assert notice.body.startswith(f"{b.ctx.teacher_name(notice.teacher_id)}先生\n\nお世話になります。\n竹内です。")
    assert "体験授業の日程は、ご回答いただいた日程から調整しております。" in notice.body
    both = [m for m in b.messages if m.kind == "notice" and "【午前・午後】" in m.body]
    assert both and "講師朝礼:10:10/13:10\n　授業時間:10:20～11:50／13:30～15:00" in both[0].body


# ------------------------------------------------------------ 先生の手順(優先度の表)で組む

def courses_on(plan, ctx, day):
    return {(a.course_id, a.teacher_id) for a in plan if ctx.slots[a.slot_id].day == day}


def test_monthly_only_teacher_goes_first_on_that_day(repo):
    """月に1日しか空いていない講師(加藤:12/13 午後のみ)は、その日に先に入れる。"""
    ctx = repo.load(MONTH).ctx
    assert solver.monthly_only_teachers(ctx) == {"t_06"}
    plan = solver.generate(ctx)
    assert ("c_unity", "t_06") in courses_on(plan, ctx, D2)
    a = next(a for a in plan if a.teacher_id == "t_06")
    assert "月に1日しか空いていない" in " / ".join(reasons.build_facts(a, plan, ctx))


def test_focus_genre_of_the_day_comes_first(repo):
    """その日に優先して入れたい系統の授業を、授業の優先度より先に入れる。"""
    repo.save_day_focus(MONTH, {D1: "g_cg"})
    ctx = repo.load(MONTH).ctx
    ctx.settings.per_slot_target = 1
    plan = solver.generate(ctx)
    # 1枠1授業のとき、12/6 午前には優先度6位の CG が入る(午後は CG の木村が空いていないので別の授業)
    assert [(a.course_id, a.teacher_id) for a in plan if a.slot_id == slot_id_of(D1, "AM")] == [("c_cg", "t_07")]


def test_teacher_priority_decides_who_teaches(repo):
    """同じ授業を担当できる講師が複数いれば、講師の優先順位が上の人を選ぶ。"""
    ctx = repo.load(MONTH).ctx
    assert ("c_illust", "t_01") in courses_on(solver.generate(ctx), ctx, D4)  # 青木が1番
    repo.replace("teacher_priority", [{"course_id": "c_illust", "teacher_id": "t_02", "rank": 1},
                                      {"course_id": "c_illust", "teacher_id": "t_01", "rank": 2}])
    ctx = repo.load(MONTH).ctx
    on_d4 = courses_on(solver.generate(ctx), ctx, D4)
    assert ("c_illust", "t_02") in on_d4 and ("c_illust", "t_01") not in on_d4


def test_courses_left_out_last_time_come_first(repo):
    """前の開催日に入った授業は、次の開催日では後回し(月1日だけの講師の授業は別)。"""
    ctx = repo.load(MONTH).ctx
    ctx.settings.per_slot_target = 1
    plan = solver.generate(ctx)
    d1 = {c for c, _ in courses_on(plan, ctx, D1)}
    d2 = {c for c, _ in courses_on(plan, ctx, D2)}
    assert d1 and d1 & d2 <= {"c_unity"}  # Unity は 12/13 だけ空いている加藤の授業


def test_plan_by_priority_keeps_must_rules(repo):
    ctx = repo.load(MONTH).ctx
    plan = solver.generate(ctx)
    assert plan and rules.check_must(plan, ctx) == []
    # 講師は1日1つの授業
    per_day = {}
    for a in plan:
        per_day.setdefault((ctx.slots[a.slot_id].day, a.teacher_id), set()).add(a.course_id)
    assert all(len(v) == 1 for v in per_day.values())


def test_free_teachers_are_only_on_screen(repo):
    """その日に空いている講師は画面用(片方の枠だけなら印を付ける)。早見表 Excel と CSV には書かない。"""
    from io import BytesIO

    from openpyxl import load_workbook

    from scheduler import quickref

    ctx = repo.load(MONTH).ctx
    # 12/6 の対応可能: 青木(終日) 上田(午前) 木村(午前) 小川(午後) 工藤(午後)
    a = Assignment("a1", slot_id_of(D1, "AM"), "c_python", "t_03", "r_401")
    assert [label for _, label in solver.free_teacher_ids(D1, [a], ctx)] == ["小川(午後)", "工藤(午後)", "木村(午前)", "青木"]

    csv_text = manager.export_csv([a], ctx)
    head, row = csv_text.lstrip("\ufeff").splitlines()[:2]
    assert head == "日付,時間帯,体験授業,講師,教室"
    assert len(row.split(",")) == 5 and not any(t in csv_text for t in ("小川", "工藤", "木村", "青木"))
    ws = load_workbook(BytesIO(quickref.build_quickref([a], ctx))).active
    cells = [str(c.value) for r in ws.iter_rows() for c in r if c.value]
    assert not any(word in c for c in cells for word in ("空いている講師", "空き教室", "小川", "工藤", "木村", "青木"))
    width, _ = quickref.layout([a], ctx)
    assert ws.max_column == 4 + width  # 授業の列で終わり、右に空の列や枠が残らない


def test_carried_courses_one_per_genre(repo):
    """前回入れられなかった授業から、系統ごとに1つずつ先に入れる。"""
    ctx = repo.load(MONTH).ctx
    ctx.settings.per_slot_target = 2
    plan = solver.generate(ctx)
    d1 = {c for c, _ in courses_on(plan, ctx, D1)}
    d2 = {c for c, _ in courses_on(plan, ctx, D2)}
    # 12/6 は Python・CG・Unity・VFX。入らなかった Web(プログラミング)・イラスト・エフェクト(VFX)を 12/13 に先に
    assert d1 == {"c_python", "c_cg", "c_unity", "c_vfx"}
    assert {"c_web", "c_illust", "c_effect"} <= d2 and "c_python" not in d2


def test_focus_genre_uses_rank_in_that_genre(repo):
    """優先する系統の日は、その系統での順位で選ぶ。別の系統にも載っている授業(○○類)も対象。"""
    repo.replace("course_priority", repo.read("course_priority") + [
        {"genre_id": "g_game", "course_id": "c_cg", "rank": 1}])  # CG をゲームの1位にも載せる
    repo.save_day_focus(MONTH, {D1: "g_game"})
    ctx = repo.load(MONTH).ctx
    assert ctx.course_genres("c_cg") == {"g_cg", "g_game"}
    ctx.settings.per_slot_target = 1
    plan = solver.generate(ctx)
    am = [a for a in plan if a.slot_id == slot_id_of(D1, "AM")]
    assert [a.course_id for a in am] == ["c_cg"]
    assert "この日に優先して入れたい系統(ゲームプログラミング)の1位" in reasons.build_facts(am[0], plan, ctx)


def test_import_priority_sheet(repo):
    """調整共有シート「優先度」の形(横に系統、縦に順位。「/」は同じ順位、「○○類」はまとまり)。"""
    from scheduler import sheet_import

    courses = {c: n for c, n, _, _ in sample_data.COURSES}
    genres = dict(sample_data.GENRES)
    rows = [
        [None, None, None],
        [None, None, "イラスト", "プログラミング", "VFX・エフェクト"],
        [None, 1, "デジタルアニメ体験", "Webサイト制作体験/Pythonプログラミング体験", "ゲーム類"],
        [None, 2, "デジタルイラスト体験", "ゲーム類", "VFX体験"],
        [None, 3, "存在しない授業", "Webサイト制作体験", None],
    ]
    out, notes = sheet_import.parse_priority_sheet(rows, courses, genres)
    rank = {(r["genre_id"], r["course_id"]): r["rank"] for r in out}
    assert rank[("g_illust", "c_anime")] == 1 and rank[("g_illust", "c_illust")] == 2
    assert rank[("g_prog", "c_web")] == rank[("g_prog", "c_python")] == 1  # 2回目の3位より1位
    # ゲーム類 = 名前に「ゲーム」を含む授業(Unity・ゲームエフェクト)。プログラミングの2位、VFXの1位
    assert rank[("g_prog", "c_unity")] == rank[("g_prog", "c_effect")] == 2
    assert rank[("g_vfx", "c_effect")] == 1 and rank[("g_vfx", "c_vfx")] == 2
    assert any("存在しない授業" in n for n in notes)
    assert any("1位と3位の両方" in n for n in notes)
    assert any("ゲーム類" in n and "【仮】" in n for n in notes)


def test_key_course_goes_in_every_week(repo):
    """重点授業(黄色いマス)は、前に開いてから1週間たっていれば、その日の最初に入れる。"""
    repo.replace("key_course", [{"course_id": "c_vfx", "substitute_course_id": None}])
    ctx = repo.load(MONTH).ctx
    ctx.settings.per_slot_target = 1
    plan = solver.generate(ctx)
    weeks = {ctx.slots[a.slot_id].week_key for a in plan if a.course_id == "c_vfx"}
    open_weeks = {s.week_key for s in ctx.slots.values()
                  if any(t in ctx.teachers and "c_vfx" in ctx.teacher_courses.get(t, ()) for t, sid in
                         ctx.availability if sid == s.slot_id)}
    assert weeks == open_weeks
    assert not [f for f in rules.check_should(plan, ctx) if f.rule == "R5" and "VFX" in f.message] or \
        len(open_weeks) < len({s.week_key for s in ctx.slots.values()})


def test_key_course_substitute_when_no_teacher(repo):
    """重点授業を担当できる講師がいなければ、代わりの授業を入れる。"""
    repo.replace("key_course", [{"course_id": "c_none", "substitute_course_id": "c_vfx"}])
    repo.insert("course", [{"course_id": "c_none", "name": "講師のいない授業", "genre_id": "g_cg",
                            "capacity": None, "note": ""}])
    ctx = repo.load(MONTH).ctx
    ctx.settings.per_slot_target = 1
    plan = solver.generate(ctx)
    first_day = min(ctx.slots[a.slot_id].day for a in plan if a.course_id == "c_vfx")
    assert any(a.course_id == "c_vfx" for a in plan) and first_day == min(s.day for s in ctx.slots.values()
                                                                          if any(sid == s.slot_id and "c_vfx" in ctx.teacher_courses.get(t, ())
                                                                                 for t, sid in ctx.availability))


def test_fills_all_rooms_and_moves_rooms_to_fit(repo):
    """1枠には教室が埋まるまで入れる。空きがなければ、入れた授業の教室を移してあける。"""
    ctx = repo.load(MONTH).ctx
    plan = solver.generate(ctx)
    assert rules.check_must(plan, ctx) == []
    # 教室をあけられる場合: CG が教室1を使っていて、VFX は教室1でしか開けない。教室2は空いている
    st = solver._State(ctx)
    slot = next(iter(ctx.slots))
    r1, r2, *others = list(ctx.rooms)
    ctx.course_software = {"c_vfx": {"only_r1"}}
    ctx.course_rooms = {}  # 優先・予備の教室を書いていない授業(どの教室でも使える)
    ctx.room_software = [RoomSoftware(r1, "only_r1", None, None, None)]
    st.add(slot, "t_x", "c_cg", r1)
    for r in others:
        st.rooms[slot].add(r)
    assert st.pick_room(slot, "c_vfx") is None
    assert st.make_room([slot], "c_vfx") == r1 and st.assignments[0].room_id == r2


def test_annex_rooms_only_as_alternative(repo):
    """第三校舎など代わりの教室は、代わりとして決められた授業にだけ使う。"""
    ctx = repo.load(MONTH).ctx
    room = next(iter(ctx.rooms))
    ctx.course_rooms = {c: {r: p for r, p in rs.items() if r != room} for c, rs in ctx.course_rooms.items()}
    from scheduler.models import RoomAlternative
    ctx.room_alternatives = [RoomAlternative("nothing", room, None, "")]
    plan = solver.generate(ctx)
    assert all(a.room_id != room for a in plan)


def test_listed_and_dedicated_rooms(repo):
    """優先・予備の教室が書かれた授業はその教室だけ。専用の教室(lab1 など)は書かれた授業だけ。第三校舎は自動では使わない。"""
    from scheduler.models import MAIN
    ctx = repo.load(MONTH).ctx
    slot = next(iter(ctx.slots))
    day = ctx.slots[slot].day
    r1, r2, *_ = list(ctx.rooms)
    ctx.course_software = {}
    ctx.course_rooms = {"c_a": {r1: MAIN}}
    assert solver.room_ok(ctx, r1, "c_a", day, set()) and not solver.room_ok(ctx, r2, "c_a", day, set())
    ctx.dedicated_rooms = {r1}
    assert not solver.room_ok(ctx, r1, "c_free", day, set()) and solver.room_ok(ctx, r2, "c_free", day, set())
    assert not solver.room_ok(ctx, r2, "c_free", day, {r2})


def test_course_conflict_not_same_slot(repo):
    """同時に入れない授業の組は、同じ枠に入れない。保存時の確認でも見つける。"""
    ctx = repo.load(MONTH).ctx
    plan = solver.generate(ctx)
    by_slot = {}
    for a in plan:
        by_slot.setdefault(a.slot_id, []).append(a)
    slot, items = next((s, i) for s, i in by_slot.items() if len({a.course_id for a in i}) >= 2)
    a, b = items[0], next(x for x in items if x.course_id != items[0].course_id)
    ctx.course_conflicts = {frozenset((a.course_id, b.course_id))}
    assert any(f.rule == "同時" for f in rules.check_must(plan, ctx))
    plan2 = solver.generate(ctx)
    for s in {x.slot_id for x in plan2}:
        cs = {x.course_id for x in plan2 if x.slot_id == s}
        assert not {a.course_id, b.course_id} <= cs


def test_import_key_courses_from_yellow_cells(repo):
    from scheduler import sheet_import
    courses = {"c1": "デジタルイラスト体験", "c2": "Live2D体験", "c3": "キャラクターデザイン体験"}
    rows = [[None, None, "クリエイター", "IT"], [None, 1, sheet_import.KEY_MARK + "デジタルイラスト体験", None],
            [None, 2, "Live2D体験", None], [None, 3, "キャラクターデザイン体験", None]]
    prio, _ = sheet_import.parse_priority_sheet(rows, courses, {"g": "クリエイター", "g2": "IT"})
    assert {r["course_id"]: r["rank"] for r in prio} == {"c1": 1, "c2": 2, "c3": 3}
    assert sheet_import.parse_key_courses(rows, courses, prio) == {"c1": "c2"}


def test_mail_template_from_settings(repo):
    repo.save_settings(Settings(mail_subject="{月}のお願い", mail_body="{先生名}先生へ\n{差出人}\n{日程}\n以上"))
    bundle = repo.load(MONTH)
    plan = solver.generate(bundle.ctx)
    msgs = messages.build_messages(plan, bundle.ctx, "竹内")
    notice = next(m for m in msgs if m.kind == "notice")
    assert notice.subject == "12月のお願い" and "竹内" in notice.body and notice.body.endswith("以上")
    assert messages.verify_messages(msgs, plan, bundle.ctx) == []


def test_my_school_in_afternoon_is_warned(repo):
    ctx = repo.load(MONTH).ctx
    repo.insert("course", [{"course_id": "c_my", "name": "Myスクール授業 テスト", "genre_id": "g_cg",
                            "capacity": None, "note": ""}])
    ctx = repo.load(MONTH).ctx
    pm = next(s for s in ctx.slots.values() if s.period == "PM")
    a = Assignment("x", pm.slot_id, "c_my", next(iter(ctx.teachers)), next(iter(ctx.rooms)))
    assert any(f.rule == "Myスクール" for f in rules.check_warnings([a], ctx))


def test_quickref_month_title_free_rooms_and_colors(repo):
    """早見表: 1行目に「◯月」、画面に出す空き教室(lab・第三校舎を除く)、IT とロボットは同じ色。"""
    import io
    from openpyxl import load_workbook
    from scheduler import quickref
    manager.create_plan(repo, MONTH)
    bundle = repo.load(MONTH)
    ws = load_workbook(io.BytesIO(quickref.build_quickref(bundle.assignments, bundle.ctx))).active
    assert ws.cell(1, 2).value == "2026年12月 体験授業早見表"
    day = min(s.day for s in bundle.ctx.slots.values())
    text = quickref.free_rooms_text(day, bundle.assignments, bundle.ctx)
    assert text.startswith("午前:") and "lab" not in text.lower()
    used = {bundle.ctx.room_name(a.room_id) for a in bundle.assignments
            if bundle.ctx.slots[a.slot_id].day == day and a.slot_id.endswith("AM")}
    first_line = text.splitlines()[0]
    assert not any(f" {r}、" in first_line or first_line.endswith(" " + r) for r in used)
    assert quickref.GENRE_COLORS["IT"] == quickref.GENRE_COLORS["ロボット"]


def test_quickref_colors_only_half_day_note(repo):
    """午前のみ・午後のみの授業は「※…のみ」の文字だけ色が付き、授業名は黒のまま。"""
    import io
    from openpyxl import load_workbook
    from openpyxl.cell.rich_text import CellRichText
    from scheduler import quickref
    ctx = repo.load(MONTH).ctx
    by_period = {p: next(s for s in ctx.slots.values() if s.period == p) for p in ("AM", "PM")}
    course, teacher, room = next(iter(ctx.courses)), next(iter(ctx.teachers)), next(iter(ctx.rooms))
    for period, note in (("AM", "※午前のみ"), ("PM", "※午後のみ")):
        a = Assignment("x", by_period[period].slot_id, course, teacher, room)
        cell = quickref.day_courses([a], ctx)[by_period[period].day][0]
        assert quickref.split_name(cell) == (ctx.course_name(course), note)
        ws = load_workbook(io.BytesIO(quickref.build_quickref([a], ctx)), rich_text=True).active
        hits = [c for row in ws.iter_rows() for c in row if isinstance(c.value, CellRichText)]
        rich = [c.value for c in hits]
        assert len(rich) == 1
        genre_color = quickref.genre_colors(ctx)[ctx.genre_of(course)]  # 背景は、午前・午後の両方ある授業と同じ系統の色
        assert hits[0].fill.fgColor.rgb == "FF" + genre_color
        title, mark = rich[0]
        assert title.text.strip() == ctx.course_name(course) and title.font.color is None
        assert mark.text == note and mark.font.color.rgb == "FF" + quickref.HALF_TEXT_COLOR[period]


def test_quickref_widens_column_for_long_course_name(repo):
    """Excel でも授業名が折り返さないように、長い授業名がある列だけ広げる。全角20文字を超える名前は折り返す。"""
    import io
    from dataclasses import replace
    from openpyxl import load_workbook
    from scheduler import quickref
    ctx = repo.load(MONTH).ctx
    slot = min(ctx.slots.values(), key=lambda s: (s.day, s.period))
    long_id, short_id, over_id = list(ctx.courses)[:3]
    over = "Webアプリ開発でオリジナルのホームページをつくろう"
    ctx.courses[long_id] = replace(ctx.courses[long_id], name="オリジナルの二足歩行ロボットを作る体験")
    ctx.courses[over_id] = replace(ctx.courses[over_id], name=over)
    ctx.courses[short_id] = replace(ctx.courses[short_id], name="動画編集体験")
    teacher, room = next(iter(ctx.teachers)), next(iter(ctx.rooms))
    plan = [Assignment(c, slot.slot_id, c, teacher, room) for c in (long_id, short_id, over_id)]
    ws = load_workbook(io.BytesIO(quickref.build_quickref(plan, ctx))).active
    widths = {str(c.value).split("\n")[0]: ws.column_dimensions[c.column_letter].width
              for row in ws.iter_rows() for c in row if c.value}
    # 18pt の全角1文字は 24px、列の幅1は約 7px
    assert widths["オリジナルの二足歩行ロボットを作る体験"] * 7 >= 19 * 24
    assert widths["Webアプリ開発で"] * 7 < 25 * 24  # 切りのいい所で折り返し、幅は20文字ぶんを超えない
    assert max(d.height or 0 for d in ws.row_dimensions.values()) == 93  # 2行+「※午前のみ」が入る高さ
    assert widths["動画編集体験"] == quickref.COURSE_WIDTH


def test_wrap_name_breaks_at_natural_places():
    """長すぎる授業名だけを、言葉の途中を避けて折り返す。"""
    from scheduler import quickref
    for name, expected in {
        "ゲームプログラミング体験": "ゲームプログラミング体験",
        "オリジナルの二足歩行ロボットを作る体験": "オリジナルの二足歩行ロボットを作る体験",
        "Webアプリ開発でオリジナルのホームページをつくろう": "Webアプリ開発で\nオリジナルのホームページをつくろう",
        "Pythonを使用してじゃんけんゲームをつくろう！": "Pythonを使用して\nじゃんけんゲームをつくろう！",
    }.items():
        assert quickref.wrap_name(name) == expected
    for name in ("あ" * 45, "ア" * 45, "A" * 90, "ー" * 45, "ゲームお仕事体験（Unreal Engine 5を使った3Dゲーム制作）",
                 "Unityで3Dアクションゲームを作ってスマートフォンで遊べるようにしよう（初心者向け）", " ", ""):
        wrapped = quickref.wrap_name(name)
        assert wrapped.replace("\n", "").replace(" ", "") == name.replace(" ", "")  # 文字は変えない
        if "ー" * 3 not in name:
            assert all(quickref.em_width(x) <= quickref.NAME_MAX_CHARS for x in wrapped.split("\n"))


def test_creator_day_max(repo):
    """クリエイターは、その日に優先する系統でなければ1日に上限まで。"""
    ctx = repo.load(MONTH).ctx
    creator = next((g for g, x in ctx.genres.items() if x.name == "クリエイター"), None)
    if creator is None:
        from scheduler.models import Genre
        creator = "g_creator"
        ctx.genres[creator] = Genre(creator, "クリエイター", False)
    import dataclasses
    ctx.courses = {k: dataclasses.replace(c, genre_id=creator) for k, c in ctx.courses.items()}
    ctx.settings.creator_day_max = 1
    ctx.day_focus = {}
    plan = solver.generate(ctx)
    per_day = {}
    for a in plan:
        per_day.setdefault(ctx.slots[a.slot_id].day, set()).add(a.course_id)
    assert plan and all(len(v) <= 1 for v in per_day.values())
