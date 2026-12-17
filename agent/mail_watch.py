"""メールの見張り(spec/SPEC-ai-agent.md 4.5)。教室が使えない連絡と、先生の欠席を、変更の提案にする。

1. 受信箱の最近のメールを並べ、読んだもの(agent_item の message id)は飛ばす
2. 差出人で、読むかどうかを決める(AI は使わない)。事務(agent_setting の agent_mail_senders)か、
   講師マスターのアドレスなら読む。どちらでもなければ「対象外」として記録だけする(迷惑メールやいたずらを AI に渡さない)
3. 何の連絡かは AI が本文から決める(教室が使えない/先生が休む/その他)。1通に両方あってもよい。
   引用を取り除き、先生の名前は記号にして渡す。誰が休むかは、本文に名前があればその先生、なければ差出人の先生
4. JSON を確かめる(対象月の開催枠か、教室がマスターにあるか、先生が決まるか)。だめなら「要確認」
5. 教室:add_room_block と、その教室・枠の割り当ての移し先(repair.relocate_room)を1件の提案にする。
   欠席:先生ごとに remove_availability と、割り当ての代わり(repair.substitute_teacher)を1件の提案にする

AI は提案を作るための読み取りをするだけで、割り当てもマスターも書き換えない。反映は人の承認。
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from datetime import date

from scheduler import proposal, repair
from scheduler.data_access import Repo
from scheduler.models import PERIOD_LABEL, format_day

log = logging.getLogger(__name__)

SOURCE = "mail"
QUERY = "in:inbox newer_than:14d"
MAX_MAILS = 20
MAX_TOKENS = 6000  # qwen3.5 は答える前に考える(考えた分も数に入る)ので多めにする
PERIODS = {"am": "AM", "pm": "PM"}

# 返信の引用が始まる行(ここから下は読まない)
QUOTE_START = re.compile(
    r"^(On .+wrote:|.+ wrote:|.+のメッセージ:|.+が書き込みました:|-+ ?Original Message ?-+|-+ ?元のメッセージ ?-+|"
    r"From: .+|差出人: .+|\d{4}年\d{1,2}月\d{1,2}日.+<[^>]+>:?)\s*$")

MAIL_SYSTEM = """あなたは体験授業の運営に届いたメールを読み、割り当てに関係する連絡を取り出す係です。
JSON だけを返してください。説明や ``` は付けないでください。形は次のとおりです。

{{"items": [
   {{"type": "room_block", "day": "YYYY-MM-DD", "periods": ["am"] / ["pm"] / ["am", "pm"], "room": "教室名", "reason": "理由(短く)"}},
   {{"type": "absence", "day": "YYYY-MM-DD", "periods": [...], "teacher": "講師の記号 または 差出人", "reason": "理由(短く。書かれていなければ空)"}}
 ],
 "unclear": "読めなかった点。なければ空文字"}}

連絡の種類:
- room_block:教室が使えない(行事、点検、工事、設備の故障など)。差出人が事務でも講師でもよい
- absence:講師が来られない(休む・行けない)。
  teacher には、本文に講師が書かれていればその講師の記号(例:講師A)を、
  差出人の講師本人のことなら "差出人" を入れます。講師の記号は次のとおりです: {teachers}
- どちらでもない連絡(質問、お礼、資料の共有、来られるという連絡など)は items を空にします
- 1通に両方が書かれていれば、両方入れます。教室が使えないだけの連絡を absence にしないでください

決まり:
- 対象は {month_label} です。年が書かれていなければ {year} 年として読んでください
- 時刻で書かれていたら時間帯に直します。午前は {am}、午後は {pm} です。重なる時間帯をすべて入れます
- 時間帯が書かれていなければ終日(["am", "pm"])とします
- 教室は次の一覧から、書かれた名前と同じものを選びます: {rooms}
  一覧にない教室なら、書かれたとおりに入れてください(作らない・言い換えない)
- 開催日は次の日だけです: {days}
- 日付・時間帯・教室・講師のどれかが決められないときは、その item を入れずに unclear に書きます"""


def strip_quotes(text: str) -> str:
    """返信の引用(「>」で始まる行、「〇〇 wrote:」から下)と署名(「-- 」から下)を取り除く。"""
    out = []
    for line in (text or "").splitlines():
        s = line.strip()
        if QUOTE_START.match(s) or s == "--":
            break
        if s.startswith(">"):
            continue
        out.append(line.rstrip())
    return "\n".join(out).strip()


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", str(s or "")).strip().lower()
    return re.sub(r"\s+|教室$|号室$|室$", "", s)


def parse_json(text) -> dict | None:
    """AI の返事から JSON(オブジェクト)を取り出す。前後に説明や ``` が付いていても、
    最初に読めた {...} を使う。読めなければ None。"""
    if not isinstance(text, str) or not text:
        return None
    dec = json.JSONDecoder()
    for m in re.finditer(r"\{", text):
        try:
            data, _ = dec.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


def sender_kind(ctx, settings: dict, addr: str) -> str | None:
    addr = (addr or "").lower()
    office = {a.strip().lower() for a in re.split(r"[,\s]+", settings.get("agent_mail_senders", "")) if a.strip()}
    if addr and addr in office:
        return "office"
    if addr and any((t.email or "").lower() == addr for t in ctx.teachers.values()):
        return "teacher"
    return None


def mail_system(ctx, month: str) -> str:
    days = sorted({s.day for s in ctx.slots.values()})
    return MAIL_SYSTEM.format(
        month_label=f"{int(month[:4])}年{int(month[5:])}月", year=int(month[:4]),
        am="10:20〜11:50(講師は10:10から)", pm="13:30〜15:00(講師は13:10から)",
        rooms="、".join(sorted(ctx.rooms.values())),
        teachers="、".join(sorted(t.name for t in ctx.teachers.values() if t.active)),  # 送る前に記号になる
        days="、".join(f"{d.isoformat()}({format_day(d)})" for d in days) or "(まだありません)")


def _teacher_of(ctx, written: str, sender_tid: str | None) -> str | None:
    """AI が答えた講師(記号は名前に戻してある)を、講師マスターの ID にする。"""
    from agent.form_watch import guess_teacher
    from scheduler import manager

    written = str(written or "").strip()
    if not written or written in ("差出人", "本人"):
        return sender_tid
    target = manager._norm_name(written)
    hit = next((tid for tid, t in ctx.teachers.items() if manager._norm_name(t.name) == target), None)
    return hit or guess_teacher(ctx, written)


def check_items(data: dict, ctx, month: str, sender_tid: str | None = None) -> tuple[list[dict], list[str]]:
    """AI の JSON を確かめ、{type, slot, room|teacher, reason} の一覧と、問題点を返す。

    時間帯の一部だけが開催枠のとき(例:終日と書かれたが午前しか開催しない日)は、開催する枠だけを残す。
    """
    problems = []
    if data.get("unclear"):
        problems.append(f"読めなかった点:{data['unclear']}")
    items = data.get("items")
    if not isinstance(items, list) or not items:
        problems.append("教室が使えない連絡や、欠席の連絡ではないようです")
        return [], problems
    by_name = {_norm(n): r for r, n in ctx.rooms.items()}
    out = []
    for it in items:
        if not isinstance(it, dict) or it.get("type", data.get("kind")) not in ("room_block", "absence"):
            problems.append("読み取った形が正しくありません")
            continue
        kind = it.get("type", data.get("kind"))
        try:
            day = date.fromisoformat(str(it.get("day", ""))[:10])
        except ValueError:
            problems.append(f"日付「{it.get('day')}」を読めません")
            continue
        if day.strftime("%Y-%m") != month:
            problems.append(f"{format_day(day)}は対象の月ではありません")
            continue
        found = {"type": kind, "reason": str(it.get("reason") or "").strip()[:60]}
        if kind == "room_block":
            found["room"] = by_name.get(_norm(it.get("room", "")))
            if found["room"] is None:
                problems.append(f"教室「{it.get('room')}」は教室マスターにありません")
                continue
        else:
            found["teacher"] = _teacher_of(ctx, it.get("teacher", ""), sender_tid)
            if found["teacher"] is None:
                problems.append(f"{format_day(day)}に休む先生を決められません(「{it.get('teacher') or '書かれていない'}」)")
                continue
        periods = it.get("periods") or []
        periods = [PERIODS.get(str(p).lower()) for p in (periods if isinstance(periods, list) else [periods])]
        if not periods or None in periods:
            problems.append(f"{format_day(day)}の時間帯を読めません")
            continue
        slots = [f"{day.isoformat()}-{p}" for p in periods if f"{day.isoformat()}-{p}" in ctx.slots]
        if not slots:
            problems.append(f"{format_day(day)} {'・'.join(PERIOD_LABEL[p] for p in periods)}は開催枠ではありません")
        out += [{**found, "slot": slot} for slot in slots]
    return out, problems


def room_block_changes(repo: Repo, month: str, blocks: list[tuple[str, str, str]]) -> tuple[list[dict], list[str]]:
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
            fix = repair.relocate_room(plan, ctx, a.assignment_id, ch.get("reason", ""))
            changes += fix["changes"]
            lines.append(fix["summary"])
            plan, ctx = proposal.simulate(changes, b.assignments, b.ctx)
    return changes, lines


def title_of(ctx, blocks: list[tuple[str, str, str]]) -> str:
    first = blocks[0]
    s = ctx.slots[first[1]]
    more = f" ほか{len(blocks) - 1}件" if len(blocks) > 1 else ""
    return f"{format_day(s.day)} {PERIOD_LABEL[s.period]} {ctx.room_name(first[0])}が使えない{more}"


def read_mail(ctx, month: str, mail: dict, client, sender: str) -> tuple[dict | None, dict, str]:
    """AI にメールを読ませる。sender は差出人の説明(例:事務、相沢 陽菜先生)。名前は送る前に記号になる。

    戻り値:(AI の JSON か None, agent_item に残す中身, 引用を外した本文)。
    """
    body = strip_quotes(mail.get("body", ""))
    names = [t.name for t in ctx.teachers.values()]
    user = f"差出人:{sender}\n件名:{mail.get('subject', '')}\n\n{body}"
    answer = client.complete(mail_system(ctx, month), user, names, max_tokens=MAX_TOKENS) if client else None
    data = parse_json(answer)
    detail = {"subject": mail.get("subject", ""), "body": body[:2000], "ai": data if data else (answer or "")[:1000]}
    return data, detail, body


def slot_labels(ctx, slots: list[str]) -> str:
    """枠を日ごとにまとめた名前(例:1月17日(日) 午前・午後)。"""
    by_day: dict = {}
    for sid in dict.fromkeys(slots):
        s = ctx.slots[sid]
        by_day.setdefault(s.day, []).append(s.period)
    return "、".join(f"{format_day(d)} {'・'.join(PERIOD_LABEL[p] for p in sorted(ps))}" for d, ps in sorted(by_day.items()))


def absence_changes(repo: Repo, month: str, teacher_id: str,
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
            fix = repair.substitute_teacher(plan, ctx, a.assignment_id, reason)
            changes += fix["changes"]
            lines.append(f"{ctx.slots[slot].label}:{fix['summary']}")
            plan, ctx = proposal.simulate(changes, b.assignments, b.ctx)
    return changes, lines


def handle_mail(repo: Repo, month: str, mail: dict, client, sender_tid: str | None) -> dict:
    """読むと決めたメール1通。sender_tid は差出人の先生(事務なら None)。

    戻り値は agent_item の status・summary・detail と、作った提案の一覧。
    """
    ctx = repo.load(month).ctx
    sender = f"{ctx.teacher_name(sender_tid)}先生(講師本人)" if sender_tid else "事務"
    head = f"{sender.split('(')[0]}からのメール「{mail.get('subject', '')}」"
    data, detail, body = read_mail(ctx, month, mail, client, sender)
    detail["sender_teacher_id"] = sender_tid

    def result(status, summary, props=()):
        return {"status": status, "detail": detail, "proposals": list(props), "summary": summary}

    if data is None:
        return result("needs_review", f"{head}を AI が読めませんでした")
    found, problems = check_items(data, ctx, month, sender_tid)
    detail["problems"] = problems
    if not found:
        return result("needs_review", f"{head}:" + ("。".join(problems) or "読めませんでした") + "(未対応の連絡)")
    note = f"(注意:{'。'.join(problems)})" if problems else ""
    attach = {"mail": {"from": mail.get("from", ""), "subject": mail.get("subject", ""), "body": body[:2000]}}
    props, done = [], []

    blocks = [(f["room"], f["slot"], f["reason"]) for f in found if f["type"] == "room_block"]
    if blocks:
        changes, lines = room_block_changes(repo, month, blocks)
        if changes:
            reason = (f"{head}より。" + "".join(f"{l}。" for l in lines)
                      + ("" if lines else "その枠に割り当てはありません。") + note)
            props.append(proposal.create(repo, month, "change", SOURCE, title_of(ctx, blocks), changes,
                                         reason=reason, attachments=attach))
        else:
            done.append("その教室は、もう使えない教室になっています")

    for tid in dict.fromkeys(f["teacher"] for f in found if f["type"] == "absence"):
        mine = [f for f in found if f["type"] == "absence" and f["teacher"] == tid]
        slots = [f["slot"] for f in mine]
        why = next((f["reason"] for f in mine if f["reason"]), "")
        name, labels = ctx.teacher_name(tid), slot_labels(ctx, slots)
        changes, lines = absence_changes(repo, month, tid, slots, why)
        if not changes:
            done.append(f"{name}先生の{labels}は、もともと対応できない日になっています")
            continue
        reason = (f"{head}より。{name}先生が{labels}に来られないとのことです" + (f"({why})" if why else "") + "。"
                  + "".join(f"{l}。" for l in lines) + ("" if lines else "その日の割り当てはありません。") + note)
        props.append(proposal.create(repo, month, "change", SOURCE, f"{name}先生が {labels} に来られない", changes,
                                     reason=reason, attachments=attach))

    if props:
        return result("proposed", f"{head}を提案にしました:" + "/".join(p["title"] for p in props), props)
    return result("done", f"{head}:" + "。".join(done))


def watch(repo: Repo, month: str, mailbox, client) -> dict:
    """mailbox は list_messages(query, max_results) と get_message(id) を持つもの(GoogleClient か偽物)。

    1通ずつ別々に処理する(1通で失敗しても、ほかのメールは読む)。
    - 取り出しに失敗したメール:記録しない。次の回に読み直す(Gmail の一時的な不調に備える)
    - 読み取りの途中で想定外の例外が出たメール:要確認として記録する(毎回同じメールで止まらないように)

    戻り値: {"mails": 読んだ数, "proposals": 作った提案の数, "needs_review": 要確認の数, "errors": [失敗の説明]}
    """
    out = {"mails": 0, "proposals": 0, "needs_review": 0, "errors": []}
    seen = {r["item_key"] for r in repo.read("agent_item", "source = ?", [SOURCE])}
    settings = repo.agent_settings()
    for mid in mailbox.list_messages(QUERY, MAX_MAILS):
        if not mid or mid in seen:
            continue
        seen.add(mid)
        try:
            mail = mailbox.get_message(mid) or {}
        except Exception as exc:
            log.warning("メール %s を取り出せませんでした: %s", mid, exc)
            out["errors"].append(f"メール {mid} を取り出せませんでした: {exc}")
            continue
        mail = {k: ("" if v is None else v) for k, v in mail.items()}
        try:
            r = read_one(repo, month, mail, settings, client)
        except Exception as exc:  # 想定外。要確認にして先へ進む
            log.exception("メール %s の読み取りで想定外のエラー", mid)
            r = {"status": "needs_review", "proposals": [], "detail": {"subject": str(mail.get("subject", "")),
                                                                         "error": repr(exc)[:500]},
                 "summary": f"メール「{str(mail.get('subject', ''))[:60]}」の読み取り中にエラーが出ました。"
                            "中身を確かめてください"}
        out["mails"] += 1
        out["proposals"] += len(r["proposals"])
        out["needs_review"] += 1 if r["status"] == "needs_review" else 0
        repo.insert("agent_item", [{
            "source": SOURCE, "item_key": mid, "received_at": str(mail.get("date", ""))[:100],
            "from_addr": str(mail.get("from", ""))[:200], "month": month, "status": r["status"],
            "summary": r["summary"][:1000], "detail_json": json.dumps(r["detail"], ensure_ascii=False, default=str),
            "proposal_id": r["proposals"][0]["proposal_id"] if r["proposals"] else None,
            "processed_at": proposal.now()}])
    return out


def read_one(repo: Repo, month: str, mail: dict, settings: dict, client) -> dict:
    """1通を、差出人で読むかどうか決めてから読む。"""
    ctx = repo.load(month).ctx
    addr = str(mail.get("from", "")).strip().lower()
    kind = sender_kind(ctx, settings, addr)
    if not kind:
        return {"status": "ignored", "detail": {"subject": str(mail.get("subject", ""))}, "proposals": [],
                "summary": "対象外の差出人のメールなので読みませんでした"}
    sender_tid = None if kind == "office" else next(
        t for t, x in ctx.teachers.items() if (x.email or "").lower() == addr)
    return handle_mail(repo, month, mail, client, sender_tid)
