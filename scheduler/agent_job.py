"""チャットから見張りエージェント(Databricks の Job)を動かす(spec/SPEC-ai-agent.md 4.6)。

Job の ID は環境変数 AGENT_JOB_ID(アプリのリソース agent-job)で渡す。なければ、チャットにこの機能は出さない(本番)。
動かすだけで、割り当ての反映はしない。できた提案は、いつもどおり人がカードで承認する。
"""
from __future__ import annotations

import os

FAILED = "⚠ 見張りの一部が失敗しました。少し待ってから、もう一度頼んでください。"


class AgentJob:
    def __init__(self, job_id: int, client=None):
        self.job_id = int(job_id)
        self._client = client  # テスト用。なければ最初に使うときに作る

    @classmethod
    def from_env(cls) -> "AgentJob | None":
        job_id = os.getenv("AGENT_JOB_ID", "").strip()
        return cls(int(job_id)) if job_id.isdigit() else None

    @property
    def client(self):
        if self._client is None:
            from databricks.sdk import WorkspaceClient

            self._client = WorkspaceClient()
        return self._client

    def start(self, before=None) -> tuple[int, bool]:
        """(実行の ID, 新しく始めたか)。もう動いていれば、二重に始めずその実行を返す。
        before は、新しく始めるときだけ、その直前に呼ぶ。"""
        for run in self.client.jobs.list_runs(job_id=self.job_id, active_only=True):
            return run.run_id, False
        if before:
            before()
        return self.client.jobs.run_now(job_id=self.job_id).run_id, True

    def result(self, run_id: int) -> bool | None:
        """終わっていれば成功したか。まだなら None。"""
        state = self.client.jobs.get_run(run_id).state
        life = getattr(state.life_cycle_state, "value", state.life_cycle_state)
        if life not in ("TERMINATED", "SKIPPED", "INTERNAL_ERROR"):
            return None
        return getattr(state.result_state, "value", state.result_state) == "SUCCESS"
