"""小さなアイコンと「ⓘ」の説明。

アイコンは assets/style.css の .ic-<名前>(SVG を CSS の mask で描く)。追加のライブラリや外への通信は使わない。
色は文字色(currentColor)を使うので、親の色か color でそろえる。
"""
from __future__ import annotations

import dash_mantine_components as dmc
from dash import html

NAMES = {"info", "mail", "form", "chat", "check", "alert", "clock", "dot"}


def icon(name: str, color: str | None = None, size: int = 16, label: str | None = None):
    """アイコン1つ。label を渡すと読み上げで読まれる(渡さなければ飾りとして読み飛ばす)。"""
    style = {"width": size, "height": size}
    if color:
        style["color"] = color
    a11y = {"role": "img", "aria-label": label} if label else {"aria-hidden": "true"}
    return html.Span(className=f"ic ic-{name}", style=style, **a11y)


def info_tip(text: str, size: int = 15):
    """ⓘ に重ねると出る説明。知らないと間違えることだけを、短く1〜2文で書く。キーボードで選んでも出る。"""
    return dmc.Tooltip(
        html.Span(icon("info", size=size), tabIndex=0, className="info-tip", role="img", **{"aria-label": text}),
        label=text, multiline=True, w="max-content", maw=300, withArrow=True, position="bottom-start",
        events={"hover": True, "focus": True, "touch": True},
    )


def count_chip(name: str, n: int, label: str, color: str = "gray"):
    """アイコン+数(例:✉ 1)。数が0なら薄くする。"""
    return dmc.Tooltip(dmc.Badge(
        [icon(name, size=12), html.Span(str(n), style={"marginLeft": 4})],
        variant="light" if n else "outline", color=color if n else "gray", radius="sm", size="sm",
        styles={"label": {"overflow": "visible"}}, style={"flex": "none"},
        **{"aria-label": f"{label} {n}"}), label=label, withArrow=True)
