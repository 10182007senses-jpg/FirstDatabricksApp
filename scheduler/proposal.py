"""提案の受け箱(spec/SPEC-ai-agent.md 4.2)。

エージェントやチャットが「割り当て・使えない教室・対応可能日・マスターを変えたい」ときは、
直接書き換えずに提案を作る。人が承認したときだけ反映し、最後に承認した1件は取り消せる。

変更(changes の1要素)の種類:
- {"op": "replace_plan", "assignments": [{slot_id, course_id, teacher_id, room_id, reason}]}
- {"op": "set_assignment", "assignment_id": ID or None, "slot_id", "course_id", "teacher_id", "room_id",
   "remove": bool, "reason"}  (assignment_id が None なら1行足す。remove なら外す)
- {"op": "add_room_block", "room_id", "slot_id", "reason"}
- {"op": "remove_availability", "teacher_id", "slot_id"}
- {"op": "add_availability", "teacher_id", "slot_id"}
- {"op": "add_master_row", "table", "row"}
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import rules
from .data_access import MASTER_TABLES, Repo
from .messages import Message
from .models import Assignment, Context
from .solver import new_id

OPEN, APPROVED, REJECTED, UNDONE, STALE, SUPERSEDED = "open", "approved", "rejected", "undone", "stale", "superseded"
KINDS = ("new_plan", "change", "user_change", "master")
MASTER_NAME_COLUMN = {"teacher": "name", "course": "name", "room": "name", "genre": "name", "software": "name"}


class ProposalError(ValueError):
    pass


JST = ZoneInfo("Asia/Tokyo")


def now() -> str:
    """記録に使う時刻(日本時間)。Databricks の中は UTC で動くので、日本時間にそろえる。"""
    return datetime.now(JST).replace(tzinfo=None).isoformat(timespec="microseconds")


def plan_hash(assignments: list[Assignment]) -> str:
    """割り当ての指紋。提案を作ったあとで案が変わったかを見分ける。
    提案は割り当ての ID を指すので、同じ中身で作り直された(ID が変わった)ときも「変わった」とみなす。"""
    rows = sorted((a.assignment_id, a.slot_id, a.course_id, a.teacher_id, a.room_id) for a in assignments)
    return hashlib.sha256(json.dumps(rows).encode()).hexdigest()[:16]


def _default(o):
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    raise TypeError(type(o))


def _dump(o) -> str:
    return json.dumps(o, ensure_ascii=False, default=_default)


# ---------------------------------------------------------------- 変更を当てる(書き込まない)

def simulate(changes: list[dict], assignments: list[Assignment], ctx: Context,
             status: str = "draft") -> tuple[list[Assignment], Context]:
    """変更を当てたあとの割り当てと Context を返す。元のものは変えない。"""
    plan = [dataclasses.replace(a) for a in assignments]
    blocks = dict(ctx.room_blocks)
    avail = set(ctx.availability)
    for ch in changes:
        op = ch["op"]
        if op == "replace_plan":
            plan = [Assignment(new_id(), r["slot_id"], r["course_id"], r["teacher_id"], r["room_id"],
                               status, r.get("reason", "")) for r in ch["assignments"]]
        elif op == "set_assignment":
            aid = ch.get("assignment_id")
            if aid:
                hit = [a for a in plan if a.assignment_id == aid]
                if not hit:
                    raise ProposalError(f"割り当て {aid} が見つかりません")
                if ch.get("remove"):
                    plan = [a for a in plan if a.assignment_id != aid]
                else:
                    a = hit[0]
                    for key in ("slot_id", "course_id", "teacher_id", "room_id"):
                        if ch.get(key):
                            setattr(a, key, ch[key])
                    a.reason = ch.get("reason", a.reason)
            else:
                plan.append(Assignment(new_id(), ch["slot_id"], ch["course_id"], ch["teacher_id"], ch["room_id"],
                                       status, ch.get("reason", "")))
        elif op == "add_room_block":
            blocks[(ch["room_id"], ch["slot_id"])] = ch.get("reason", "")
        elif op == "remove_availability":
            avail.discard((ch["teacher_id"], ch["slot_id"]))
        elif op == "add_availability":
            if ch["slot_id"] not in ctx.slots:
                raise ProposalError(f"{ch['slot_id']} は開催枠ではありません")
            avail.add((ch["teacher_id"], ch["slot_id"]))
        elif op == "add_master_row":
            if ch["table"] not in MASTER_TABLES:
                raise ProposalError(f"{ch['table']} はマスターではありません")
        else:
            raise ProposalError(f"知らない変更の種類です: {op}")
    return plan, dataclasses.replace(ctx, room_blocks=blocks, availability=avail)


def check(repo: Repo, month: str, changes: list[dict]) -> list[dict]:
    """変更を当てたときのルール違反と注意。"""
    b = repo.load(month)
    plan, ctx = simulate(changes, b.assignments, b.ctx)
    out = [{"rule": f.rule, "level": f.level, "message": f.message} for f in rules.check_must(plan, ctx)]
    for ch in changes:
        if ch["op"] == "add_master_row":
            col = MASTER_NAME_COLUMN.get(ch["table"])
            name = (ch["row"].get(col) or "").strip() if col else ""
            if name and any((r.get(col) or "").strip() == name for r in repo.read(ch["table"])):
                out.append({"rule": "重複", "level": "warning", "message": f"「{name}」はすでに登録されています"})
    return out


# ---------------------------------------------------------------- 受け箱

def create(repo: Repo, month: str, kind: str, source: str, title: str, changes: list[dict],
           reason: str = "", attachments: dict | None = None) -> dict:
    if kind not in KINDS:
        raise ProposalError(f"知らない提案の種類です: {kind}")
    b = repo.load(month)
    simulate(changes, b.assignments, b.ctx)  # 当てられない変更はここで止める
    if kind == "new_plan":  # まだ承認されていない早見表の案は、最新の1件だけ残す
        for p in list_proposals(repo, month, OPEN):
            if p["kind"] == "new_plan":
                _set_status(repo, p, SUPERSEDED)
    row = {
        "proposal_id": new_id(), "month": month, "kind": kind, "source": source, "title": title,
        "reason": reason, "changes_json": _dump(changes), "findings_json": _dump(check(repo, month, changes)),
        "attachments_json": _dump(attachments or {}), "base_hash": plan_hash(b.assignments), "status": OPEN,
        "created_at": now(), "decided_at": None, "snapshot_json": None,
    }
    repo.insert("agent_proposal", [row])
    return decode(row)


def decode(row: dict) -> dict:
    out = dict(row)
    for key, empty in (("changes_json", []), ("findings_json", []), ("attachments_json", {}), ("snapshot_json", None)):
        out[key[:-5]] = json.loads(row[key]) if row.get(key) else empty
    return out


def get(repo: Repo, proposal_id: str) -> dict:
    rows = repo.read("agent_proposal", "proposal_id = ?", [proposal_id])
    if not rows:
        raise ProposalError("提案が見つかりません")
    return decode(rows[0])


def list_proposals(repo: Repo, month: str, status: str | None = None) -> list[dict]:
    where, params = "month = ?", [month]
    if status:
        where, params = where + " AND status = ?", params + [status]
    rows = sorted(repo.read("agent_proposal", where, params), key=lambda r: r["created_at"] or "")
    return [decode(r) for r in rows]


def _set_status(repo: Repo, p: dict, status: str, snapshot: dict | None = None) -> None:
    row = {k: p[k] for k in (c for c, _ in repo_columns())}
    row["status"] = status
    row["decided_at"] = now()
    if snapshot is not None:
        row["snapshot_json"] = _dump(snapshot)
    repo.replace("agent_proposal", [row], "proposal_id = ?", [p["proposal_id"]])


def repo_columns():
    from .schema import TABLES
    return TABLES["agent_proposal"]


# ---------------------------------------------------------------- 承認・却下・取り消し

def _tables_of(changes: list[dict]) -> set[str]:
    tables = set()
    for ch in changes:
        op = ch["op"]
        if op in ("replace_plan", "set_assignment"):
            tables.add("assignment")
        if op == "replace_plan":
            tables |= {"message", "adjustment"}
        if op == "add_room_block":
            tables.add("room_block")
        if op in ("remove_availability", "add_availability"):
            tables.add("availability")
        if op == "add_master_row":
            tables.add(ch["table"])
    return tables


def _snapshot(repo: Repo, month: str, tables: set[str]) -> dict:
    adj = repo.ensure_adjustment(month)
    snap = {}
    for t in tables:
        if t == "room_block":
            snap[t] = repo.read(t, "slot_id LIKE ?", [f"{month}-%"])
        elif t == "adjustment":
            snap[t] = repo.read(t, "adjustment_id = ?", [adj["adjustment_id"]])
        elif t in ("assignment", "message", "availability"):
            snap[t] = repo.read(t, "adjustment_id = ?", [adj["adjustment_id"]])
        else:
            snap[t] = repo.read(t)
    return json.loads(_dump(snap))


def _restore(repo: Repo, month: str, snap: dict) -> None:
    adj = repo.ensure_adjustment(month)
    for t, rows in snap.items():
        if t == "room_block":
            repo.replace(t, rows, "slot_id LIKE ?", [f"{month}-%"])
        elif t in ("assignment", "message", "availability", "adjustment"):
            repo.replace(t, rows, "adjustment_id = ?", [adj["adjustment_id"]])
        else:
            repo.replace(t, rows)


def approve(repo: Repo, proposal_id: str, confirm_findings: bool = False) -> dict:
    """提案を反映する。戻り値の result は applied / stale / needs_confirm。

    needs_confirm: ルール違反があるので、もう一度 confirm_findings=True で呼んでもらう。
    stale: 作ったあとで案が変わったので反映しない(提案は「古い」になる)。
    """
    p = get(repo, proposal_id)
    if p["status"] != OPEN:
        raise ProposalError("この提案はもう処理済みです")
    month = p["month"]
    b = repo.load(month)
    try:
        if plan_hash(b.assignments) != p["base_hash"]:
            raise ProposalError("案が変わった")
        findings = check(repo, month, p["changes"])
    except ProposalError:
        _set_status(repo, p, STALE)
        return {"result": STALE, "proposal": get(repo, proposal_id)}
    if any(f["level"] in ("must", "warning") for f in findings) and not confirm_findings:
        return {"result": "needs_confirm", "findings": findings, "proposal": p}

    tables = _tables_of(p["changes"])
    snapshot = {"tables": _snapshot(repo, month, tables)}
    status = "confirmed" if b.status in ("confirmed", "contacted") else "draft"
    plan, ctx = simulate(p["changes"], b.assignments, b.ctx, status)
    if "assignment" in tables:
        repo.save_assignments(month, plan)
    if "room_block" in tables:
        repo.save_room_blocks(month, ctx.room_blocks)
    if "availability" in tables:
        repo.save_availability(month, ctx.availability)
    for ch in p["changes"]:
        if ch["op"] == "add_master_row":
            repo.insert(ch["table"], [ch["row"]])
    if any(ch["op"] == "replace_plan" for ch in p["changes"]):
        previews = [Message(new_id(), m.get("teacher_id"), m["kind"], m["subject"], m["body"], "preview")
                    for m in p["attachments"].get("messages", [])]
        repo.save_messages(month, [m for m in b.messages if m.status == "sent"] + previews)
        repo.set_status(month, "draft")
    snapshot["after_hash"] = plan_hash(repo.load(month).assignments)
    _set_status(repo, p, APPROVED, snapshot)
    return {"result": "applied", "proposal": get(repo, proposal_id)}


def reject(repo: Repo, proposal_id: str) -> dict:
    p = get(repo, proposal_id)
    if p["status"] != OPEN:
        raise ProposalError("この提案はもう処理済みです")
    _set_status(repo, p, REJECTED)
    return get(repo, proposal_id)


def last_approved(repo: Repo, month: str) -> dict | None:
    done = [p for p in list_proposals(repo, month, APPROVED)]
    return max(done, key=lambda p: p["decided_at"] or "") if done else None


def undo(repo: Repo, month: str) -> dict:
    """いちばん最後に承認した提案を取り消す。承認のあとで案が手で直されていたら取り消さない。"""
    p = last_approved(repo, month)
    if p is None:
        raise ProposalError("取り消せる提案がありません")
    snap = p["snapshot"] or {}
    if plan_hash(repo.load(month).assignments) != snap.get("after_hash"):
        raise ProposalError("承認のあとで割り当てが変わっているので、取り消せません")
    _restore(repo, month, snap.get("tables", {}))
    _set_status(repo, p, UNDONE)
    return get(repo, p["proposal_id"])
