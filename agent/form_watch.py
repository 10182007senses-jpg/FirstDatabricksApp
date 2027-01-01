"""フォームの回答シートを見張る(spec/SPEC-ai-agent.md 4.2)。

- 1行 = 先生1人の回答。回答シートには時刻の列がないので、「メールアドレス＋行の中身のハッシュ」で読んだ行を覚える。
  同じ行は二度と取り込まない。同じ先生の行の中身が変わったら(回答を直したら)、その先生の分だけ入れ直す。
- 対応可能日は AI を使わずに直接入れる(入れる前の分は記録に残す)。
- 取り込んだら、新しい早見表の案を「提案」にする。確定した月には案を出さない。
- 臨時の相談の列の答えは、その日時が開催枠にあれば対応可能日に入れる。なければ「要確認」にする。
- 日付の列でない質問の文章の答えは、AI が読む(free_text.py)。読み取った変更は早見表の案に入れて提案し、承認で反映する。
"""
from __future__ import annotations

import difflib
import hashlib
import json

from agent import free_text
from scheduler import manager, messages, proposal, sheet_import, solver
from scheduler.data_access import Repo
from scheduler.models import PERIOD_LABEL, slot_id_of
from scheduler.repair import absence_changes

SOURCE = "form"
CLOSED = ("confirmed", "contacted")  # この状態の月には案を出さない
NO_ANSWER = {"", "なし", "無し", "ありません", "特になし", "特にありません", "特に無し", "-", "ー",
             "対応可能な日がない", "対応できない", "対応不可"}


def row_hash(row: list) -> str:
    text = "\x1f".join(str(c if c is not None else "").strip() for c in row)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _cols(head: list[str]):
    email = next((i for i, c in enumerate(head) if sheet_import.is_email_header(c)), None)
    name = next((i for i, c in enumerate(head) if "講師名" in c or "名前" in c), None)
    # 日付の列(対応可能日)と、フォームが自動で付ける列のほかは、文章の答えとして読む
    text = [i for i, c in enumerate(head) if c.strip() and i not in (email, name)
            and not sheet_import.is_day_header(c) and "タイムスタンプ" not in c and "timestamp" not in c.lower()]
    return email, name, text


def _cell(row, i):
    return str(row[i]).strip() if i is not None and i < len(row) and row[i] is not None else ""


def watch(repo: Repo, month: str, rows: list[list], client=None) -> dict:
    """回答シートの新しい行・直された行を取り込み、必要なら案を提案する。

    戻り値: {"rows": 取り込んだ行の数, "needs_review": 要確認の数, "proposal": 早見表の案 or None,
     "changes": 早見表の案に入れずに作った変更の提案, "notes": [...]}。client は文章を読む AI(なければ要確認にする)。
    """
    out = {"rows": 0, "needs_review": 0, "proposal": None, "changes": [], "notes": []}
    if not rows or len(rows) < 2:
        return out
    head = [str(c or "") for c in rows[0]]
    email_col, name_col, text_cols = _cols(head)
    seen = {r["item_key"] for r in repo.read("agent_item", "source = ? AND month = ?", [SOURCE, month])}
    seen_who = {k.rsplit("#", 1)[0] for k in seen}

    fresh = []
    for row in rows[1:]:
        who = (_cell(row, email_col).lower() or _cell(row, name_col))
        if not who:
            continue
        key = f"{who}#{row_hash(row)}"
        if key in seen:
            continue
        seen.add(key)
        fresh.append((who, key, row, who in seen_who))
    if not fresh:
        return out

    b = repo.load(month)
    items, changed = [], []
    read_changes: dict[str, list[dict]] = {}  # 講師 → 文章から読み取った変更
    fresh_tids = set()
    for who, key, row, edited in fresh:
        name = written = _cell(row, name_col)
        guessed = None
        if find_teacher(b.ctx, _cell(row, email_col), name) is None:
            guessed = guess_teacher(b.ctx, name)
            if guessed:  # 名前の書き間違い。マスターの名前に直してから取り込む
                name = b.ctx.teacher_name(guessed)
                row = list(row) + [""] * (name_col + 1 - len(row))
                row[name_col] = name
        records, notes = sheet_import.parse_form_rows([head, row], month)
        before_ids = set(b.ctx.availability)
        # 開催枠にない相談の日は取り込まず、下で「要確認」にして伝える
        records = [r for r in records if not r.get("consult") or slot_id_of(r["day"], r["period"]) in b.ctx.slots]
        _, more = manager.import_teacher_answers(repo, month, records)
        after = repo.load(month).ctx
        tid = find_teacher(after, _cell(row, email_col), name)
        detail = {"teacher_id": tid, "notes": notes + more,
                  "before": sorted(s for t, s in before_ids if t == tid),
                  "after": sorted(s for t, s in after.availability if t == tid)}
        status, summary = "imported", f"{name}先生の回答を{'入れ直しました' if edited else '取り込みました'}"
        if guessed:
            detail["written_name"] = written
            summary += f"(名前が「{written}」と書かれていたので、似ている{name}先生としました)"
        if tid is None:
            status, summary = "needs_review", f"「{name}」さんの回答は、講師マスターにない名前なので取り込めませんでした"
        else:
            changed.append((name, edited, detail["before"] != detail["after"]))
            fresh_tids.add(tid)
        answers = [(i, _cell(row, i)) for i in text_cols if _cell(row, i).rstrip("。.") not in NO_ANSWER]
        items.append({"source": SOURCE, "item_key": key, "received_at": proposal.now(), "from_addr": who,
                      "month": month, "status": status, "summary": summary,
                      "detail_json": json.dumps(detail, ensure_ascii=False), "proposal_id": None,
                      "processed_at": proposal.now()})
        for col, answer in answers:
            q = head[col]
            found = read_text(after, month, tid, name, q, answer, client)
            status, summary = found["status"], found["summary"]
            if found["changes"]:
                read_changes.setdefault(tid, []).extend(found["changes"])
            items.append({"source": SOURCE, "item_key": f"{key}#{col}", "received_at": proposal.now(), "from_addr": who,
                          "month": month, "status": status, "summary": summary,
                          "detail_json": json.dumps({"question": q, "answer": answer, "ai": found.get("ai"),
                                                     "changes": found["changes"]}, ensure_ascii=False),
                          "proposal_id": None, "processed_at": proposal.now()})
        b = repo.load(month)
    out["rows"] = len(fresh)
    out["needs_review"] = sum(1 for i in items if i["status"] == "needs_review")
    for n in [n for i in items for n in json.loads(i["detail_json"]).get("notes", [])]:
        if n not in out["notes"]:
            out["notes"].append(n)

    if any(c[2] for c in changed) or (changed and not b.assignments):
        out["proposal"] = propose_plan(repo, month, changed, read_changes, fresh_tids)
    made = {}
    if read_changes and not out["proposal"]:  # 確定した月など、早見表の案を作らないとき
        made = {tid: p for tid, ch in read_changes.items() if (p := propose_change(repo, month, tid, ch))}
        out["changes"] = list(made.values())
    for i in items:
        d = json.loads(i["detail_json"])
        tid = next((c["teacher_id"] for c in d.get("changes", [])), None)
        p = out["proposal"] if i["status"] == "imported" or tid else None
        p = p or made.get(tid)
        i["proposal_id"] = p["proposal_id"] if p else None
    repo.insert("agent_item", items)
    return out


def read_text(ctx, month: str, tid: str | None, name: str, question: str, answer: str, client) -> dict:
    """日付の列でない質問の答え1つ。日付を並べただけの相談の答えは取り込み済み。ほかは AI が読む。"""
    dates = "相談" in question and sheet_import.parse_consult(question, answer, month)
    if tid is None or dates:
        status, summary = consult_result(ctx, name, question, answer, month, known=tid is not None)
        return {"status": status, "summary": summary, "changes": []}
    return free_text.read(ctx, month, tid, question, answer, client)


def propose_change(repo: Repo, month: str, tid: str, changes: list[dict]) -> dict | None:
    """文章から読み取った変更だけの提案。来られない枠に授業が入っていれば、代わりの先生を探す。"""
    ctx = repo.load(month).ctx
    gone = [c["slot_id"] for c in changes if c["op"] == "remove_availability"]
    out, lines = absence_changes(repo, month, tid, gone, "フォームの答え") if gone else ([], [])
    out += [c for c in changes if c["op"] == "add_availability"]
    if not out:
        return None
    text = free_text.describe(ctx, changes)
    return proposal.create(repo, month, "change", SOURCE, f"{ctx.teacher_name(tid)}先生の {text}する", out,
                           reason="フォームの文章の答えを AI が読みました。" + "".join(f"{l}。" for l in lines))


def consult_result(ctx, name: str, question: str, answer: str, month: str, known: bool) -> tuple[str, str]:
    """臨時の相談の答えをどうしたか。(agent_item の状態, 伝える文)"""
    said = f"{name}先生が臨時の相談に「{answer}」と答えました"
    days = sheet_import.parse_consult(question, answer, month) if known else []
    if not days:
        return "needs_review", said
    label = lambda ds: "、".join(f"{d.month}/{d.day} {PERIOD_LABEL[p]}" for d, p in ds)
    put = [x for x in days if slot_id_of(*x) in ctx.slots]
    left = [x for x in days if x not in put]
    done = f"{label(put)}を対応可能日に入れました" if put else ""
    if not left:
        return "imported", f"{said}。{done}"
    return "needs_review", (f"{said}。{done + '。' if done else ''}{label(left)}は開催日にないので入れていません。"
                            "使うなら「① 準備」で足してから、フォームの回答を読み直してください")


def propose_plan(repo: Repo, month: str, changed: list[tuple[str, bool, bool]],
                 read_changes: dict[str, list[dict]] | None = None, fresh: set[str] = frozenset()) -> dict | None:
    """いまの対応可能日で早見表の案を作り、提案にする。確定した月には作らない。

    read_changes は文章から読み取った変更。案に当てて作り、同じ提案に入れる(承認したときに一緒に反映する)。
    まだ承認されていない前の案にも入っていれば、引き継ぐ(答え直した講師 fresh の分は除く)。
    """
    b = repo.load(month)
    if b.status in CLOSED:
        return None
    avail_ops = [c for p in proposal.list_proposals(repo, month, proposal.OPEN) if p["kind"] == "new_plan"
                 for c in p["changes"] if c["op"] in free_text.OPS.values()
                 and c["teacher_id"] not in fresh and c["slot_id"] in b.ctx.slots]
    avail_ops += [c for ch in (read_changes or {}).values() for c in ch]
    _, ctx = proposal.simulate(avail_ops, [], b.ctx)
    plan = solver.generate(ctx)
    rows = [{"slot_id": a.slot_id, "course_id": a.course_id, "teacher_id": a.teacher_id, "room_id": a.room_id,
             "reason": a.reason} for a in plan]
    msgs = [{"teacher_id": m.teacher_id, "kind": m.kind, "subject": m.subject, "body": m.body}
            for m in messages.build_messages(plan, ctx)]
    names = [f"{n}先生{'(直した回答)' if e else ''}" for n, e, _ in changed]
    total = len(b.ctx.respondents)
    reason = (f"フォームに新しい回答がありました:{'、'.join(names[:8])}{' ほか' if len(names) > 8 else ''}。"
              f"回答した先生は合わせて{total}人です。いまの回答で早見表を作り直しました。")
    for tid in dict.fromkeys(c["teacher_id"] for c in avail_ops):
        mine = [c for c in avail_ops if c["teacher_id"] == tid]
        reason += f"文章の答えを AI が読み、{ctx.teacher_name(tid)}先生の{free_text.describe(ctx, mine)}する案です。"
    return proposal.create(repo, month, "new_plan", SOURCE, f"{int(month[5:])}月の早見表の案(回答{total}人分)",
                           avail_ops + [{"op": "replace_plan", "assignments": rows}], reason=reason,
                           attachments={"messages": msgs})


GUESS_MIN, GUESS_MARGIN = 0.6, 0.15


def guess_teacher(ctx, name: str) -> str | None:
    """名前の書き間違い(例:相沢 陽奈 → 相沢 陽菜)を、似ている講師に当てる。

    いちばん似ている講師が十分に似ていて、2番目とはっきり差があるときだけ当てる(迷うときは当てない)。
    """
    target = manager._norm_name(name)
    if len(target) < 2:
        return None
    scores = sorted(((difflib.SequenceMatcher(None, target, manager._norm_name(t.name)).ratio(), tid)
                     for tid, t in ctx.teachers.items() if t.active), reverse=True)
    if not scores or scores[0][0] < GUESS_MIN:
        return None
    if len(scores) > 1 and scores[0][0] - scores[1][0] < GUESS_MARGIN:
        return None
    return scores[0][1]


def find_teacher(ctx, email: str, name: str) -> str | None:
    """取り込んだ行の講師。メールアドレスで探し、なければ名前で探す(取り込みと同じ照らし合わせ)。"""
    email = (email or "").lower()
    if email:
        hit = next((t for t, x in ctx.teachers.items() if (x.email or "").lower() == email), None)
        if hit:
            return hit
    by_name = {manager._norm_name(t.name): t.teacher_id for t in ctx.teachers.values()}
    return manager._match_name(manager._norm_name(name), by_name, set())
