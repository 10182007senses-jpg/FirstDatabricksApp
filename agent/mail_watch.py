"""メールの見張り(spec/SPEC-ai-agent.md 4.5)。事務からの「教室が使えない」連絡を、変更の提案にする。

1. 受信箱の最近のメールを並べ、読んだもの(agent_item の message id)は飛ばす
2. 差出人で分ける。事務(agent_setting の agent_mail_senders)→ 教室の連絡として読む。
   講師マスターのアドレス → 先生からの連絡(欠席。T8 で読む)。どちらでもない → 「対象外」として記録だけする
3. 引用を取り除き、先生の名前を記号にして AI に渡す。AI には JSON で返させる
4. JSON を確かめる(対象月の開催枠か、教室がマスターにあるか)。だめなら「要確認」
5. add_room_block と、その教室・枠の割り当ての移し先(repair.relocate_room)を1件の提案にする

AI は提案を作るための読み取りをするだけで、割り当てもマスターも書き換えない。反映は人の承認。
"""
from __future__ import annotations

import json
import re
import unicodedata
from datetime import date

from scheduler import proposal, repair
from scheduler.data_access import Repo
from scheduler.models import PERIOD_LABEL, format_day

SOURCE = "mail"
QUERY = "in:inbox newer_than:14d"
MAX_MAILS = 20
MAX_TOKENS = 6000  # qwen3.5 は答える前に考える(考えた分も数に入る)ので多めにする
PERIODS = {"am": "AM", "pm": "PM"}

# 返信の引用が始まる行(ここから下は読まない)
QUOTE_START = re.compile(
    r"^(On .+wrote:|.+ wrote:|.+のメッセージ:|.+が書き込みました:|-+ ?Original Message ?-+|-+ ?元のメッセージ ?-+|"
    r"From: .+|差出人: .+|\d{4}年\d{1,2}月\d{1,2}日.+<[^>]+>:?)\s*$")

ROOM_SYSTEM = """あなたは学校の事務からのメールを読み、体験授業で使えなくなる教室を取り出す係です。
JSON だけを返してください。説明や ``` は付けないでください。形は次のとおりです。

{{"kind": "room_block" または "other",
 "items": [{{"day": "YYYY-MM-DD", "periods": ["am"] / ["pm"] / ["am", "pm"], "room": "教室名", "reason": "理由(短く)"}}],
 "unclear": "読めなかった点。なければ空文字"}}

決まり:
- 対象は {month_label} です。年が書かれていなければ {year} 年として読んでください
- 時刻で書かれていたら時間帯に直します。午前は {am}、午後は {pm} です。重なる時間帯をすべて入れます。終日なら ["am", "pm"]
- 教室は次の一覧から、書かれた名前と同じものを選びます: {rooms}
  一覧にない教室なら、書かれたとおりに入れてください(作らない・言い換えない)
- 開催日は次の日だけです: {days}
- 教室が使えなくなる話でなければ kind を "other" にし、items は空にします
- 日付・時間帯・教室のどれかが決められないときは、その item を入れずに unclear に書きます"""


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


def parse_json(text: str | None) -> dict | None:
    """AI の返事から JSON を取り出す(``` で囲んでいても読む)。読めなければ None。"""
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def sender_kind(ctx, settings: dict, addr: str) -> str | None:
    addr = (addr or "").lower()
    office = {a.strip().lower() for a in re.split(r"[,\s]+", settings.get("agent_mail_senders", "")) if a.strip()}
    if addr and addr in office:
        return "office"
    if addr and any((t.email or "").lower() == addr for t in ctx.teachers.values()):
        return "teacher"
    return None


def room_system(ctx, month: str) -> str:
    days = sorted({s.day for s in ctx.slots.values()})
    return ROOM_SYSTEM.format(
        month_label=f"{int(month[:4])}年{int(month[5:])}月", year=int(month[:4]),
        am="10:20〜11:50(講師は10:10から)", pm="13:30〜15:00(講師は13:10から)",
        rooms="、".join(sorted(ctx.rooms.values())),
        days="、".join(f"{d.isoformat()}({format_day(d)})" for d in days) or "(まだありません)")


def check_room_items(data: dict, ctx, month: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """AI の JSON を確かめ、(教室ID, 枠ID, 理由) の一覧と、問題点を返す。"""
    problems = []
    if data.get("unclear"):
        problems.append(f"読めなかった点:{data['unclear']}")
    items = data.get("items")
    if not isinstance(items, list) or not items:
        problems.append("使えない教室・日時を読み取れませんでした")
        return [], problems
    by_name = {_norm(n): r for r, n in ctx.rooms.items()}
    out = []
    for it in items:
        if not isinstance(it, dict):
            problems.append("読み取った形が正しくありません")
            continue
        try:
            day = date.fromisoformat(str(it.get("day", ""))[:10])
        except ValueError:
            problems.append(f"日付「{it.get('day')}」を読めません")
            continue
        if day.strftime("%Y-%m") != month:
            problems.append(f"{format_day(day)}は対象の月ではありません")
            continue
        room = by_name.get(_norm(it.get("room", "")))
        if room is None:
            problems.append(f"教室「{it.get('room')}」は教室マスターにありません")
            continue
        periods = it.get("periods") or []
        periods = [PERIODS.get(str(p).lower()) for p in (periods if isinstance(periods, list) else [periods])]
        if not periods or None in periods:
            problems.append(f"{format_day(day)}の時間帯を読めません")
            continue
        for period in periods:
            slot = f"{day.isoformat()}-{period}"
            if slot not in ctx.slots:
                problems.append(f"{format_day(day)} {PERIOD_LABEL[period]}は開催枠ではありません")
                continue
            out.append((room, slot, str(it.get("reason") or "").strip()[:60]))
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


def handle_office(repo: Repo, month: str, mail: dict, client) -> dict:
    """事務からのメール1通。戻り値は agent_item の status・summary・detail と、作った提案。"""
    b = repo.load(month)
    ctx = b.ctx
    body = strip_quotes(mail.get("body", ""))
    names = [t.name for t in ctx.teachers.values()]
    answer = client.complete(room_system(ctx, month), f"件名:{mail.get('subject', '')}\n\n{body}", names,
                             max_tokens=MAX_TOKENS) if client else None
    data = parse_json(answer)
    detail = {"subject": mail.get("subject", ""), "body": body[:2000], "ai": data if data else (answer or "")[:1000]}
    if data is None:
        return {"status": "needs_review", "detail": detail, "proposal": None,
                "summary": f"事務からのメール「{mail.get('subject', '')}」を AI が読めませんでした"}
    if data.get("kind") != "room_block":
        return {"status": "needs_review", "detail": detail, "proposal": None,
                "summary": f"事務からのメール「{mail.get('subject', '')}」は、教室の連絡ではないようです(未対応の連絡)"}
    blocks, problems = check_room_items(data, ctx, month)
    detail["problems"] = problems
    if not blocks:
        return {"status": "needs_review", "detail": detail, "proposal": None,
                "summary": f"事務からのメール「{mail.get('subject', '')}」:" + ("。".join(problems) or "読めませんでした")}
    changes, lines = room_block_changes(repo, month, blocks)
    if not changes:
        return {"status": "done", "detail": detail, "proposal": None,
                "summary": f"事務からのメール「{mail.get('subject', '')}」の教室は、もう使えない教室になっています"}
    reason = (f"事務からのメール「{mail.get('subject', '')}」より。"
              + "".join(f"{l}。" for l in lines) + ("" if lines else "その枠に割り当てはありません。")
              + (f"(注意:{'。'.join(problems)})" if problems else ""))
    p = proposal.create(repo, month, "change", SOURCE, title_of(ctx, blocks), changes, reason=reason,
                        attachments={"mail": {"from": mail.get("from", ""), "subject": mail.get("subject", ""),
                                              "body": body[:2000]}})
    return {"status": "proposed", "detail": detail, "proposal": p, "summary": f"教室の連絡を提案にしました:{p['title']}"}


def watch(repo: Repo, month: str, mailbox, client) -> dict:
    """mailbox は list_messages(query, max_results) と get_message(id) を持つもの(GoogleClient か偽物)。

    戻り値: {"mails": 読んだ数, "proposals": 作った提案の数, "needs_review": 要確認の数}
    """
    out = {"mails": 0, "proposals": 0, "needs_review": 0}
    seen = {r["item_key"] for r in repo.read("agent_item", "source = ?", [SOURCE])}
    settings = repo.agent_settings()
    for mid in mailbox.list_messages(QUERY, MAX_MAILS):
        if mid in seen:
            continue
        mail = mailbox.get_message(mid)
        ctx = repo.load(month).ctx
        kind = sender_kind(ctx, settings, mail.get("from", ""))
        if kind == "teacher":
            continue  # 先生からの連絡(欠席)は T8 で読む。記録しないので、そのときに読み直せる
        if kind == "office":
            r = handle_office(repo, month, mail, client)
        else:
            r = {"status": "ignored", "detail": {"subject": mail.get("subject", "")}, "proposal": None,
                 "summary": "対象外の差出人のメールなので読みませんでした"}
        out["mails"] += 1
        out["proposals"] += 1 if r["proposal"] else 0
        out["needs_review"] += 1 if r["status"] == "needs_review" else 0
        repo.insert("agent_item", [{
            "source": SOURCE, "item_key": mid, "received_at": mail.get("date", ""), "from_addr": mail.get("from", ""),
            "month": month, "status": r["status"], "summary": r["summary"],
            "detail_json": json.dumps(r["detail"], ensure_ascii=False, default=str),
            "proposal_id": r["proposal"]["proposal_id"] if r["proposal"] else None, "processed_at": proposal.now()}])
    return out
