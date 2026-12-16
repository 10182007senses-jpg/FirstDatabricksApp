"""Google の API を読む(OAuth の更新トークン → アクセストークン → Sheets / Gmail)。

鍵は Databricks の Secrets(スコープ kumit-gmail の client_id・client_secret・refresh_token)に置く。
読むだけの権限(gmail.readonly・spreadsheets.readonly)しか使わない。
"""
from __future__ import annotations

import base64
import urllib.parse

import requests

TOKEN_URL = "https://oauth2.googleapis.com/token"
SHEETS_URL = "https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{range}"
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
