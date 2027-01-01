"""LLM 呼び出し(Databricks Foundation Model API)。

個人情報の扱い(要件定義書 10章):講師の名前は LLM に渡しません。
送る前に「講師A」「講師B」…に置き換え、返ってきた文の記号を名前に戻します。
エンドポイントが未設定・呼び出し失敗のときは None を返し、呼び出し側が定型文に切り替えます。
"""
from __future__ import annotations

import json
import logging
import os
import re
import unicodedata

log = logging.getLogger(__name__)

CHAT_TOKENS = 4000  # qwen3.5 は答える前に長く考える(考えた分も数に入る)
CHAT_TOKENS_MAX = 12000
EMPTY_REPLY = {
    "length": "⚠ AI が考える量の上限(トークン)に達して、答えを書けませんでした。聞くことを1つにしぼって、もう一度送ってください。",
    "empty": "⚠ AI の返事が空でした。もう一度送ってください。",
    "rate": "⚠ AI の利用の上限に達しました。1分ほど待ってから、もう一度送ってください。",
}


def _alias(i: int) -> str:
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "講師" + (letters[i] if i < 26 else letters[i // 26 - 1] + letters[i % 26])


class NameMasker:
    """講師名 ⇔ 記号 の置き換え。

    メールでは「宇野先生」のように名字だけで書かれることが多いので、名字(空白の前)も同じ記号に置き換える。
    ただし、同じ名字の講師が2人以上いるときや、1文字の名字は置き換えない(取り違えと置き換えすぎを防ぐ)。
    """

    def __init__(self, names: list[str]):
        # 長い名前から置き換える(「田中」と「田中太郎」のような包含に備える)
        unique = sorted({n for n in names if n}, key=lambda n: (-len(n), n))
        self.to_alias = {name: _alias(i) for i, name in enumerate(unique)}
        self.from_alias = {alias: name for name, alias in self.to_alias.items()}
        family: dict[str, list[str]] = {}
        for name in unique:
            parts = name.split()
            if len(parts) > 1 and len(parts[0]) >= 2:
                family.setdefault(parts[0], []).append(name)
        self._patterns = dict(self.to_alias)
        for fam, owners in family.items():
            if len(owners) == 1 and fam not in self._patterns:
                self._patterns[fam] = self.to_alias[owners[0]]
        self._order = sorted(self._patterns, key=lambda n: (-len(n), n))

    def mask(self, text: str) -> str:
        for name in self._order:
            text = text.replace(name, self._patterns[name])
        return text

    def unmask(self, text: str) -> str:
        # AI は「講師 C」「講師Ｃ」のように書くこともあるので、空白と全角の英字も受け付ける。
        # 「講師AB」は「講師A」+「B」ではなく、まとめて1つの記号として読む
        def back(m):
            alias = "講師" + unicodedata.normalize("NFKC", m.group(1))
            return self.from_alias.get(alias, m.group(0))
        one = r"[A-ZＡ-Ｚ]{1,2}(?![A-ZＡ-Ｚa-z])"

        def back_list(m):  # 「講師A, B, C」のように、2人目から「講師」を省いた並びも戻す
            rest = re.sub(f"({one})", back, m.group(2))
            return re.sub(f"講師[ 　]?({one})", back, m.group(1)) + rest
        return re.sub(rf"(講師[ 　]?{one})((?:(?:\s*[,、，・]\s*|と){one}(?!教室|棟|組|クラス))*)", back_list, text)


class LLMClient:
    def __init__(self, endpoint: str | None = None, transport=None, chat_transport=None):
        """transport / chat_transport はテスト用。

        transport: (system, user) を受け取り文字列を返す関数。
        chat_transport: (messages, tools) を受け取り、AI の返事のメッセージ(dict)を返す関数。
        """
        self.endpoint = endpoint if endpoint is not None else os.getenv("SERVING_ENDPOINT", "")
        self._transport = transport
        self._chat_transport = chat_transport

    @property
    def available(self) -> bool:
        return bool(self._transport or self.endpoint)

    def complete(self, system: str, user: str, teacher_names: list[str], max_tokens: int = 4000) -> str | None:
        if not self.available:
            return None
        masker = NameMasker(teacher_names)
        system_m, user_m = masker.mask(system), masker.mask(user)
        try:
            if self._transport:
                answer = self._transport(system_m, user_m)
            else:
                answer = self._call_endpoint(system_m, user_m, max_tokens)
        except Exception as exc:  # LLM が落ちていても割り当て作業は続けられるようにする
            log.warning("LLM の呼び出しに失敗しました: %s", exc)
            return None
        return masker.unmask(answer) if answer else None

    def chat(self, system: str, history: list[dict], tools: list[dict], run_tool, teacher_names: list[str],
             endpoint: str | None = None, max_rounds: int = 5, max_tokens: int = CHAT_TOKENS) -> dict:
        """ツールを使える会話。AI がツールを呼んだら run_tool(name, args) の結果を返し、答えが出るまでくり返す。

        history は {"role": "user"|"assistant", "content": 文} の並び。先生の名前は記号にして送り、
        ツールの引数と最後の答えで元に戻す(ツールの結果も、送る前に記号にする)。
        戻り値: {"text": 答え, "tool_calls": [(name, args, result)]}。AI が使えないときは text が None で、
        error に理由が入る。答えが空だったときは、空のまま返さず、理由を言葉にした文を text に入れる。
        """
        endpoint = endpoint or os.getenv("CHAT_ENDPOINT", "databricks-qwen35-122b-a10b")
        budget = {"n": max_tokens}

        def transport(msgs, tl):
            if self._chat_transport:
                return self._chat_transport(msgs, tl)
            return self._chat_endpoint(endpoint, msgs, tl, budget["n"])
        masker = NameMasker(teacher_names)
        msgs = [{"role": "system", "content": masker.mask(system)}]
        msgs += [{"role": h["role"], "content": masker.mask(h["content"])} for h in history]
        calls = []
        try:
            retried = False
            seen: set[tuple[str, str]] = set()
            for _ in range(max_rounds + 1):
                reply = transport(msgs, tools)
                tool_calls = reply.get("tool_calls") or []
                if not tool_calls:
                    text = _text_of(reply.get("content")).strip()
                    if text:
                        return {"text": masker.unmask(text), "tool_calls": calls}
                    # 考えるだけで上限まで使い切ると、答えが空で返る。一度だけ上限を広げて聞き直す
                    if reply.get("_finish_reason") == "length" and not retried:
                        retried = True
                        budget["n"] = min(budget["n"] * 2, CHAT_TOKENS_MAX)
                        continue
                    why = ("length" if reply.get("_finish_reason") == "length" else "empty")
                    return {"text": EMPTY_REPLY[why], "tool_calls": calls, "error": why}
                msgs.append({"role": "assistant", "content": _text_of(reply.get("content")) or "",
                             "tool_calls": tool_calls})
                for tc in tool_calls:
                    name = tc["function"]["name"]
                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    args = json.loads(masker.unmask(json.dumps(args, ensure_ascii=False)))
                    key = (name, json.dumps(args, ensure_ascii=False, sort_keys=True))
                    if key in seen:  # 同じことを調べ直して堂々めぐりにならないように
                        result = {"注意": "同じことはもう調べました。結果は前と同じです。これ以上調べずに、いまわかっていることで答えてください"}
                    else:
                        result = run_tool(name, args)
                        seen.add(key)
                    calls.append((name, args, result))
                    msgs.append({"role": "tool", "tool_call_id": tc.get("id", name),
                                 "content": masker.mask(json.dumps(result, ensure_ascii=False, default=str))})
            return {"text": "考えるのに時間がかかりすぎました。聞き方を変えてもう一度お願いします。", "tool_calls": calls}
        except Exception as exc:
            log.warning("AI チャットの呼び出しに失敗しました: %s", exc)
            if _status_of(exc) == 429:
                return {"text": EMPTY_REPLY["rate"], "tool_calls": calls, "error": "rate"}
            return {"text": None, "tool_calls": calls, "error": str(exc)}

    def _chat_endpoint(self, endpoint: str, msgs: list[dict], tools: list[dict], max_tokens: int) -> dict:
        import requests
        from databricks.sdk.core import Config

        cfg = Config()
        host = cfg.host if cfg.host.startswith("http") else f"https://{cfg.host}"
        headers = dict(cfg.authenticate())
        headers["Content-Type"] = "application/json"
        payload = {"messages": msgs, "tools": tools, "max_tokens": max_tokens, "temperature": 0}
        resp = requests.post(f"{host}/serving-endpoints/{endpoint}/invocations", headers=headers, json=payload,
                             timeout=120)
        resp.raise_for_status()
        choice = resp.json()["choices"][0]
        message = dict(choice["message"])
        message["_finish_reason"] = choice.get("finish_reason")  # "length" なら上限で止まった
        if choice.get("finish_reason") == "length":
            log.warning("AI の返事が上限(max_tokens=%s)で止まりました", max_tokens)
        return message

    def _call_endpoint(self, system: str, user: str, max_tokens: int) -> str:
        import requests
        from databricks.sdk.core import Config

        cfg = Config()
        host = cfg.host if cfg.host.startswith("http") else f"https://{cfg.host}"
        headers = dict(cfg.authenticate())
        headers["Content-Type"] = "application/json"
        payload = {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_tokens,
            "temperature": 0.2,
        }
        if "." in self.endpoint:
            # Unity Catalog のモデルサービス(例: system.ai.gemma-3-12b)は AI Gateway で呼ぶ
            url = f"{host}/ai-gateway/mlflow/v1/chat/completions"
            payload["model"] = self.endpoint
        else:
            # 従来のモデルサービングエンドポイント(例: databricks-gpt-oss-20b)
            url = f"{host}/serving-endpoints/{self.endpoint}/invocations"
        resp = requests.post(url, headers=headers, json=payload, timeout=120)
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        if isinstance(content, list):  # 一部のモデルは content をブロックの配列で返す
            content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
        return content


def _status_of(exc: Exception) -> int | None:
    resp = getattr(exc, "response", None)
    return getattr(resp, "status_code", None)


def _text_of(content) -> str:
    """content は文字列のことも、ブロックの配列(推論の要約を含む)のこともある。文の部分だけ取り出す。"""
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type") in (None, "text"))
    return content or ""
