"""連絡文の下書き作成(F8)。

日付・授業・教室の部分(日程ブロック)は、確定した割り当てからプログラムが差し込みます。
LLM に頼むのは前後のあいさつ文だけで、日程ブロックは [[SCHEDULE]] という目印のまま渡します。
こうすることで「割り当てと連絡文の食い違い」が起きません。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import llm
from .models import PERIOD_LABEL, Assignment, Context
from .solver import new_id

PLACEHOLDER = "[[SCHEDULE]]"
KIND_LABEL = {"notice": "依頼", "addition": "追加依頼", "unplaced": "割り当てなし",
              "declined": "対応日なし",
              # 以前の版で作った下書き(表示だけ)
              "thanks": "お礼と来月のお願い", "hp": "HP業者への連絡"}
# 講師の日程を載せる連絡文
SCHEDULE_KINDS = ("notice", "addition")


@dataclass
class Message:
    message_id: str
    teacher_id: str | None  # HP業者宛ては None
    kind: str  # notice / thanks / hp
    subject: str
    body: str
    status: str = "draft"


def _month_label(ctx: Context) -> str:
    return f"{int(ctx.target_month[5:7])}月"


def _ordered(assignments: list[Assignment], ctx: Context) -> list[Assignment]:
    return sorted(assignments, key=lambda a: (ctx.slots[a.slot_id].day, ctx.slots[a.slot_id].period))


# 講師朝礼と授業時間はどの授業も同じ
TIMES = {"AM": ("10:10", "10:20～11:50"), "PM": ("13:10", "13:30～15:00")}
WEEKDAY = "月火水木金土日"


def day_block(day, periods: set[str], ctx: Context) -> str:
    """依頼メールの1日分。例:

    12/13(日)TECH.C.オープンキャンパス
     
    【午前・午後】
    　講師朝礼:10:10/13:10
    　授業時間:10:20～11:50／13:30～15:00
    """
    order = [p for p in ("AM", "PM") if p in periods]
    label = "・".join(PERIOD_LABEL[p] for p in order)
    return (f"{day.month}/{day.day}({WEEKDAY[day.weekday()]}){ctx.event_name(day)}\n"
            " \n"
            f"【{label}】\n"
            f"　講師朝礼:{'/'.join(TIMES[p][0] for p in order)}\n"
            f"　授業時間:{'／'.join(TIMES[p][1] for p in order)}")


def teacher_schedule(teacher_id: str, assignments: list[Assignment], ctx: Context) -> list[str]:
    """講師の依頼日を1日ずつのかたまりにする。"""
    days: dict = {}
    for a in assignments:
        if a.teacher_id == teacher_id and a.slot_id in ctx.slots:
            slot = ctx.slots[a.slot_id]
            days.setdefault(slot.day, set()).add(slot.period)
    return [day_block(d, ps, ctx) for d, ps in sorted(days.items())]


def _templates(ctx: Context, sender: str) -> dict[str, tuple[str, str]]:
    m = _month_label(ctx)
    raw = _templates_raw()
    # 設定画面で文面を変えていれば、そちらを使う
    for kind, keys in TEMPLATE_KEYS.items():
        raw[kind] = tuple(getattr(ctx.settings, k).strip() or text for k, text in zip(keys, raw[kind]))
    return {k: (_fill(subj, m, sender), _fill(body, m, sender)) for k, (subj, body) in raw.items()}


# 設定画面で文面を変えられる連絡文 -> Settings の (件名, 本文)
TEMPLATE_KEYS = {"notice": ("mail_subject", "mail_body"), "unplaced": ("unplaced_subject", "unplaced_body"),
                 "declined": ("declined_subject", "declined_body")}
# ひな形に書ける差し込み(設定画面で文面を変えるとき)
FIELDS = {"{月}": "対象月(例: 12月)", "{先生名}": "講師の名前(「先生」は付けない)",
          "{差出人}": "差出人の名前", "{日程}": "日付・時間帯・朝礼と授業の時間(割り当てから自動)"}


def default_template(kind: str) -> tuple[str, str]:
    """標準の件名と本文(差し込みは {月} などのまま)。設定画面の初期値に使う。"""
    return _templates_raw()[kind]


def _templates_raw() -> dict[str, tuple[str, str]]:
    """広報の先生がふだん送っている文面。"""
    return {
        "notice": (
            "【確認後ご返信願い】{月}の体験授業依頼日について",
            "{先生名}先生\n\nお世話になります。\n{差出人}です。\n\n"
            "お待たせいたしました。\n{月}の体験授業依頼日について、以下日程でご依頼させていただきたく"
            "ご連絡させていただきました。\n\n"
            "{日程}\n\n"
            "体験授業の日程は、ご回答いただいた日程から調整しております。\n"
            "確認後、ご返信の程お願い致します。\n\n"
            "どうぞ、引き続きよろしくお願いいたします。",
        ),
        # あとで割り当てを直して、日程が増えたとき
        "addition": (
            "【確認後ご返信願い】{月}の体験授業 追加のご依頼について",
            "{先生名}先生\n\nお世話になります。\n{差出人}です。\n\n"
            "先日ご連絡いたしました{月}の体験授業につきまして、\n"
            "追加で以下の日程もご依頼させていただきたくご連絡いたしました。\n\n"
            "{日程}\n\n"
            "ご回答いただいた日程から調整しております。\n"
            "確認後、ご返信の程お願い致します。\n\n"
            "どうぞ、引き続きよろしくお願いいたします。",
        ),
        # 回答してくれたが、調整できなかった先生
        "unplaced": (
            "{月}の体験授業調整アンケートご回答のお礼",
            "{先生名}先生\n\nお世話になります。\n{差出人}です。\n\n"
            "{月}の体験授業調整アンケートに回答いただき、ありがとうございました。\n\n"
            "せっかくご回答いただいたのですが、今回は教室の兼ね合いで依頼日の調整ができませんでした。\n\n"
            "お時間をいただいたにもかかわらず、大変申し訳ございません。\n\n"
            "ぜひまた次回以降もご協力いただけますと幸いです。\n"
            "来月になりましたら、改めてご案内フォームをお送りいたします。\n\n"
            "引き続きどうぞよろしくお願いいたします。",
        ),
        # 回答してくれたが、対応可の日がなかった先生
        "declined": (
            "{月}の体験授業 シートご回答のお礼",
            "{先生名}先生\n\nお世話になります。\n{差出人}です。\n\n"
            "ご多忙のところ、シフトのご回答をいただき誠にありがとうございました。\n\n"
            "{月}の体験授業につきましてはご調整が難しいとのことかしこまりました。\n"
            "来月の調整の際にもまたご連絡させていただけますと幸いです。\n\n"
            "どうぞ、引き続きよろしくお願いいたします。",
        ),
    }


def _fill(text: str, month: str, sender: str) -> str:
    return (text.replace("{月}", month).replace("{差出人}", sender or "広報")
            .replace("{先生名}", "{name}").replace("{日程}", PLACEHOLDER))


def build_messages(assignments: list[Assignment], ctx: Context, sender: str = "",
                   client: llm.LLMClient | None = None, sent: list[Message] | None = None) -> list[Message]:
    """確定した割り当てから、講師ごとの下書きを作る。

    sent(送信済みの連絡文)があれば、送った分はそのまま残し、あとで増えた日程だけを「追加依頼」にする。
    なければ、割り当てがある講師に依頼、回答したのに組めなかった講師と、対応可の日がなかった講師にお礼を作る。
    文面は広報の先生の決まった形なので、AI では整えない(client は使わない)。
    """
    templates = _templates(ctx, sender)
    placed = {a.teacher_id for a in assignments}
    offered = {t for (t, s) in ctx.availability if s in ctx.slots and t in ctx.teachers}
    declined = {t for t in ctx.respondents if t in ctx.teachers} - offered - placed

    def make(kind: str, teacher_id: str, blocks: list[str] | None = None) -> Message:
        subject, body = templates[kind]
        name = ctx.teacher_name(teacher_id).removesuffix("先生")
        body = body.replace("{name}", name).replace(PLACEHOLDER, "\n\n".join(blocks or []))
        return Message(new_id(), teacher_id, kind, subject.replace("{name}", name), body)

    sent = [m for m in (sent or []) if m.status == "sent"]
    if sent:
        out = list(sent)
        sent_body: dict[str, str] = {}
        for m in sent:
            if m.kind in SCHEDULE_KINDS and m.teacher_id:
                sent_body[m.teacher_id] = sent_body.get(m.teacher_id, "") + "\n" + m.body
        for t in sorted(placed, key=ctx.teacher_name):
            new = [b for b in teacher_schedule(t, assignments, ctx) if b not in sent_body.get(t, "")]
            if new:
                out.append(make("addition", t, new))
        return out

    out: list[Message] = []
    for t in sorted(placed | offered | declined, key=ctx.teacher_name):
        if t in placed:
            out.append(make("notice", t, teacher_schedule(t, assignments, ctx)))
        else:
            out.append(make("unplaced" if t in offered else "declined", t))
    return out


def _dated_blocks(body: str) -> list[str]:
    return re.findall(r"^\d{1,2}/\d{1,2}\(.\).*$", body, re.M)


def verify_messages(messages: list[Message], assignments: list[Assignment], ctx: Context) -> list[str]:
    """確定した割り当てと連絡文を照合する。食い違いがあれば内容を返す(目標は0件)。
    依頼と追加依頼を合わせて、講師ごとの日程が割り当てと同じかを見る。"""
    problems: list[str] = []
    bodies: dict[str, list[str]] = {}
    for m in messages:
        if m.kind in SCHEDULE_KINDS and m.teacher_id:
            bodies.setdefault(m.teacher_id, []).append(m.body)
    placed = {a.teacher_id for a in assignments}

    for teacher_id in placed:
        text = "\n".join(bodies.get(teacher_id, []))
        if not text:
            problems.append(f"{ctx.teacher_name(teacher_id)}宛ての依頼がありません")
            continue
        blocks = teacher_schedule(teacher_id, assignments, ctx)
        for block in blocks:
            if block not in text:
                problems.append(f"{ctx.teacher_name(teacher_id)}宛て:「{block.splitlines()[0]}」の日程が連絡文と合いません")
        heads = {b.splitlines()[0] for b in blocks}
        for line in _dated_blocks(text):
            if line not in heads:
                problems.append(f"{ctx.teacher_name(teacher_id)}宛て:送った「{line}」は今の割り当てにありません"
                                "(取り消しの連絡が必要です)")
    for teacher_id in bodies:
        if teacher_id not in placed:
            problems.append(f"{ctx.teacher_name(teacher_id)}宛て:割り当てがないのに依頼があります"
                            "(送信済みなら取り消しの連絡が必要です)")
    return problems
