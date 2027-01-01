"""フォームの回答シートを見張る(spec/SPEC-ai-agent.md 4.2)。

- 1行 = 先生1人の回答。回答シートには時刻の列がないので、「メールアドレス＋行の中身のハッシュ」で読んだ行を覚える。
  同じ行は二度と取り込まない。同じ先生の行の中身が変わったら(回答を直したら)、その先生の分だけ入れ直す。
- 対応可能日は AI を使わずに直接入れる(入れる前の分は記録に残す)。
- 取り込んだら、新しい早見表の案を「提案」にする。確定した月には案を出さない。
- 臨時の相談の列の答えは、その日時が開催枠にあれば対応可能日に入れる。なければ(または読めなければ)「要確認」にする。
"""
from __future__ import annotations

import difflib
import hashlib
import json

from scheduler import manager, messages, proposal, sheet_import, solver
from scheduler.data_access import Repo
from scheduler.models import PERIOD_LABEL, slot_id_of

SOURCE = "form"
CLOSED = ("confirmed", "contacted")  # この状態の月には案を出さない
NO_ANSWER = {"", "なし", "特になし", "対応可能な日がない", "対応できない", "対応不可"}


def row_hash(row: list) -> str:
    text = "\x1f".join(str(c if c is not None else "").strip() for c in row)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _cols(head: list[str]):
    email = next((i for i, c in enumerate(head) if sheet_import.is_email_header(c)), None)
    name = next((i for i, c in enumerate(head) if "講師名" in c or "名前" in c), None)
    consult = [i for i, c in enumerate(head) if "相談" in c]
    return email, name, consult


def _cell(row, i):
    return str(row[i]).strip() if i is not None and i < len(row) and row[i] is not None else ""


def watch(repo: Repo, month: str, rows: list[list]) -> dict:
    """回答シートの新しい行・直された行を取り込み、必要なら案を提案する。

    戻り値: {"rows": 取り込んだ行の数, "needs_review": 要確認の数, "proposal": 作った提案 or None, "notes": [...]}
    """
    out = {"rows": 0, "needs_review": 0, "proposal": None, "notes": []}
    if not rows or len(rows) < 2:
        return out
    head = [str(c or "") for c in rows[0]]
    email_col, name_col, consult_cols = _cols(head)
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
        consult = [(head[i], _cell(row, i)) for i in consult_cols if _cell(row, i) not in NO_ANSWER]
        items.append({"source": SOURCE, "item_key": key, "received_at": proposal.now(), "from_addr": who,
                      "month": month, "status": status, "summary": summary,
                      "detail_json": json.dumps(detail, ensure_ascii=False), "proposal_id": None,
                      "processed_at": proposal.now()})
        for q, answer in consult:
            status, summary = consult_result(b.ctx, name, q, answer, month, known=tid is not None)
            items.append({"source": SOURCE, "item_key": f"{key}#相談", "received_at": proposal.now(), "from_addr": who,
                          "month": month, "status": status, "summary": summary,
                          "detail_json": json.dumps({"question": q, "answer": answer}, ensure_ascii=False),
                          "proposal_id": None, "processed_at": proposal.now()})
        b = repo.load(month)
    out["rows"] = len(fresh)
    out["needs_review"] = sum(1 for i in items if i["status"] == "needs_review")
    for n in [n for i in items for n in json.loads(i["detail_json"]).get("notes", [])]:
        if n not in out["notes"]:
            out["notes"].append(n)

    if any(c[2] for c in changed) or (changed and not b.assignments):
        p = propose_plan(repo, month, changed)
        if p:
            out["proposal"] = p
            for i in items:
                if i["status"] == "imported":
                    i["proposal_id"] = p["proposal_id"]
    repo.insert("agent_item", items)
    return out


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


def propose_plan(repo: Repo, month: str, changed: list[tuple[str, bool, bool]]) -> dict | None:
    """いまの対応可能日で早見表の案を作り、提案にする。確定した月には作らない。"""
    b = repo.load(month)
    if b.status in CLOSED:
        return None
    plan = solver.generate(b.ctx)
    rows = [{"slot_id": a.slot_id, "course_id": a.course_id, "teacher_id": a.teacher_id, "room_id": a.room_id,
             "reason": a.reason} for a in plan]
    msgs = [{"teacher_id": m.teacher_id, "kind": m.kind, "subject": m.subject, "body": m.body}
            for m in messages.build_messages(plan, b.ctx)]
    names = [f"{n}先生{'(直した回答)' if e else ''}" for n, e, _ in changed]
    total = len(b.ctx.respondents)
    reason = (f"フォームに新しい回答がありました:{'、'.join(names[:8])}{' ほか' if len(names) > 8 else ''}。"
              f"回答した先生は合わせて{total}人です。いまの回答で早見表を作り直しました。")
    return proposal.create(repo, month, "new_plan", SOURCE, f"{int(month[5:])}月の早見表の案(回答{total}人分)",
                           [{"op": "replace_plan", "assignments": rows}], reason=reason,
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
