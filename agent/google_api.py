"""Google の API を読む(OAuth の更新トークン → アクセストークン → Sheets / Gmail)。

鍵は Databricks の Secrets(スコープ kumit-gmail の client_id・client_secret・refresh_token)に置く。
読むだけの権限(gmail.readonly・spreadsheets.readonly)しか使わない。
"""
from __future__ import annotations

import base64
import email.utils
import html
import re
import urllib.parse

import requests

TOKEN_URL = "https://oauth2.googleapis.com/token"
SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{range}"
GMAIL_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
SECRET_SCOPE = "kumit-gmail"


class GoogleError(RuntimeError):
    pass


class GoogleClient:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str, session=None):
        self.client_id, self.client_secret, self.refresh_token = client_id, client_secret, refresh_token
        self.http = session or requests.Session()
        self._token: str | None = None

    @classmethod
    def from_secrets(cls, scope: str = SECRET_SCOPE) -> "GoogleClient":
        """Databricks の Secrets から鍵を読む(Job でも手元でも同じ書き方で動く)。"""
        from databricks.sdk import WorkspaceClient

        w = WorkspaceClient()

        def get(key):
            return base64.b64decode(w.secrets.get_secret(scope, key).value).decode()
        return cls(get("client_id"), get("client_secret"), get("refresh_token"))

    def token(self) -> str:
        if self._token is None:
            resp = self.http.post(TOKEN_URL, data={
                "client_id": self.client_id, "client_secret": self.client_secret,
                "refresh_token": self.refresh_token, "grant_type": "refresh_token"}, timeout=30)
            if resp.status_code != 200:
                # 更新トークンは Testing のアプリだと約7日で切れる。そのときは作り直す(tasks/todo-ai-agent.md の U1)
                raise GoogleError(f"Google の鍵でログインできませんでした({resp.status_code}): {resp.text[:200]}")
            self._token = resp.json()["access_token"]
        return self._token

    def sheet_values(self, sheet_id: str, cell_range: str = "A1:ZZ") -> list[list[str]]:
        """回答シートの値を、1行目(見出し)から読む。シート名を省くと1枚目のシートを読む。"""
        url = SHEETS_URL.format(sheet_id=urllib.parse.quote(sheet_id), range=urllib.parse.quote(cell_range))
        resp = self.http.get(url, headers={"Authorization": f"Bearer {self.token()}"}, timeout=30)
        if resp.status_code != 200:
            raise GoogleError(f"回答シートを読めませんでした({resp.status_code}): {resp.text[:200]}")
        return resp.json().get("values", [])

    def list_messages(self, query: str = "in:inbox newer_than:14d", max_results: int = 20) -> list[str]:
        """条件に合うメールの ID を、新しい順に返す。"""
        resp = self.http.get(GMAIL_URL, params={"q": query, "maxResults": max_results},
                             headers={"Authorization": f"Bearer {self.token()}"}, timeout=30)
        if resp.status_code != 200:
            raise GoogleError(f"メールの一覧を読めませんでした({resp.status_code}): {resp.text[:200]}")
        return [m["id"] for m in resp.json().get("messages", [])]

    def get_message(self, message_id: str) -> dict:
        """1通を {id, from, subject, date, body} にして返す。"""
        resp = self.http.get(f"{GMAIL_URL}/{urllib.parse.quote(message_id)}", params={"format": "full"},
                             headers={"Authorization": f"Bearer {self.token()}"}, timeout=30)
        if resp.status_code != 200:
            raise GoogleError(f"メールを読めませんでした({resp.status_code}): {resp.text[:200]}")
        return parse_message(resp.json())


def _b64(data) -> str:
    """Gmail の本文(base64url)を文字にする。壊れていたら空にする(1通のせいで止めない)。"""
    try:
        text = str(data or "")
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8", errors="replace")
    except (ValueError, TypeError):
        return ""


def _parts(payload):
    if not isinstance(payload, dict):
        return
    yield payload
    for p in payload.get("parts") or []:
        yield from _parts(p)


def _data(part: dict) -> str:
    body = part.get("body")
    return body.get("data", "") if isinstance(body, dict) else ""


def parse_message(raw: dict) -> dict:
    """Gmail API の format=full の形から、差出人・件名・本文(テキスト)を取り出す。
    形が欠けていても例外にせず、分からないところは空にする。"""
    raw = raw if isinstance(raw, dict) else {}
    payload = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
    headers = {str(h.get("name", "")).lower(): str(h.get("value") or "")
               for h in (payload.get("headers") or []) if isinstance(h, dict)}
    plain = [p for p in _parts(payload) if p.get("mimeType") == "text/plain" and _data(p)]
    if plain:
        body = "\n".join(_b64(_data(p)) for p in plain)
    else:  # HTML しかないメールは、タグを外して読む
        htmls = [p for p in _parts(payload) if p.get("mimeType") == "text/html" and _data(p)]
        text = "\n".join(_b64(_data(p)) for p in htmls)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", text)
        body = html.unescape(re.sub(r"<[^>]+>", "", text))
    addr = email.utils.parseaddr(headers.get("from", ""))[1].lower()
    return {"id": str(raw.get("id") or ""), "from": addr if "@" in addr else "",
            "subject": headers.get("subject", ""), "date": headers.get("date", ""),
            "body": body.replace("\r\n", "\n")}
