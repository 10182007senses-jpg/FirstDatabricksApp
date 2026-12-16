"""LLM 呼び出し(Databricks Foundation Model API)。

個人情報の扱い(要件定義書 10章):講師の名前は LLM に渡しません。
送る前に「講師A」「講師B」…に置き換え、返ってきた文の記号を名前に戻します。
エンドポイントが未設定・呼び出し失敗のときは None を返し、呼び出し側が定型文に切り替えます。
"""
from __future__ import annotations

import json
import logging
import os

log = logging.getLogger(__name__)


def _alias(i: int) -> str:
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "講師" + (letters[i] if i < 26 else letters[i // 26 - 1] + letters[i % 26])


class NameMasker:
    """講師名 ⇔ 記号 の置き換え。"""

    def __init__(self, names: list[str]):
        # 長い名前から置き換える(「田中」と「田中太郎」のような包含に備える)
        unique = sorted({n for n in names if n}, key=lambda n: (-len(n), n))
        self.to_alias = {name: _alias(i) for i, name in enumerate(unique)}

    def mask(self, text: str) -> str:
        for name, alias in self.to_alias.items():
            text = text.replace(name, alias)
        return text

    def unmask(self, text: str) -> str:
        # 「講師AB」を「講師A」より先に戻す
        for name, alias in sorted(self.to_alias.items(), key=lambda kv: -len(kv[1])):
            text = text.replace(alias, name)
        return text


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
             endpoint: str | None = None, max_rounds: int = 5, max_tokens: int = 1500) -> dict:
        """ツールを使える会話。AI がツールを呼んだら run_tool(name, args) の結果を返し、答えが出るまでくり返す。

        history は {"role": "user"|"assistant", "content": 文} の並び。先生の名前は記号にして送り、
        ツールの引数と最後の答えで元に戻す(ツールの結果も、送る前に記号にする)。
        戻り値: {"text": 答え, "tool_calls": [(name, args, result)]}。AI が使えないときは text が None。
        """
        endpoint = endpoint or os.getenv("CHAT_ENDPOINT", "databricks-qwen35-122b-a10b")
        transport = self._chat_transport or (lambda msgs, tl: self._chat_endpoint(endpoint, msgs, tl, max_tokens))
        masker = NameMasker(teacher_names)
        msgs = [{"role": "system", "content": masker.mask(system)}]
        msgs += [{"role": h["role"], "content": masker.mask(h["content"])} for h in history]
        calls = []
        try:
            for _ in range(max_rounds):
                reply = transport(msgs, tools)
                tool_calls = reply.get("tool_calls") or []
                if not tool_calls:
                    return {"text": masker.unmask(_text_of(reply.get("content"))), "tool_calls": calls}
                msgs.append({"role": "assistant", "content": _text_of(reply.get("content")) or "",
                             "tool_calls": tool_calls})
                for tc in tool_calls:
                    name = tc["function"]["name"]
                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    args = json.loads(masker.unmask(json.dumps(args, ensure_ascii=False)))
                    result = run_tool(name, args)
                    calls.append((name, args, result))
                    msgs.append({"role": "tool", "tool_call_id": tc.get("id", name),
                                 "content": masker.mask(json.dumps(result, ensure_ascii=False, default=str))})
            return {"text": "考えるのに時間がかかりすぎました。聞き方を変えてもう一度お願いします。", "tool_calls": calls}
        except Exception as exc:
            log.warning("AI チャットの呼び出しに失敗しました: %s", exc)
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
        return resp.json()["choices"][0]["message"]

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


def _text_of(content) -> str:
    """content は文字列のことも、ブロックの配列(推論の要約を含む)のこともある。文の部分だけ取り出す。"""
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content
                       if isinstance(part, dict) and part.get("type") in (None, "text"))
    return content or ""
