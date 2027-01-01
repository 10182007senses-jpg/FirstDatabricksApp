"""チャットから見張りの Job を動かす機能のテスト。Databricks と AI は偽物。"""
import json
import time
from types import SimpleNamespace as NS

import pytest

import ui_chat
from agent import run
from scheduler import agent_job, chat, demo_data, proposal
from scheduler.data_access import Repo, SqliteBackend
from scheduler.llm import LLMClient, NameMasker

M = demo_data.MONTH


class FakeJobs:
    def __init__(self, active=(), states=(), on_run=None):
        self.active, self.states, self.on_run, self.started = list(active), list(states), on_run, 0

    def list_runs(self, job_id, active_only):
        assert active_only
        return iter([NS(run_id=i) for i in self.active])

    def run_now(self, job_id):
        self.started += 1
        if self.on_run:
            self.on_run()
        return NS(run_id=77)

    def get_run(self, run_id):
        life, result = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        return NS(state=NS(life_cycle_state=life, result_state=result))


def job_of(**kw):
    jobs = FakeJobs(**kw)
    return agent_job.AgentJob(1, NS(jobs=jobs)), jobs


@pytest.fixture
def repo():
    r = Repo(SqliteBackend(":memory:"))
    r.init_schema()
    demo_data.seed(r, form_sheet_id="fake")
    return r


def asks_to_run():
    """1回目は run_agent を呼び、2回目は言葉で返す AI。"""
    replies = iter([{"tool_calls": [{"id": "1", "type": "function", "function": {"name": "run_agent", "arguments": "{}"}}]},
                    {"content": "確認を始めました。終わったらお知らせします"}])
    return LLMClient(endpoint="", chat_transport=lambda m, t: next(replies))


def finish(job_id, history):
    end = time.time() + 5
    while time.time() < end:
        out, created = ui_chat.check_send(job_id, history)
        if out is not None:
            return out, created
        time.sleep(0.02)
    raise AssertionError("終わらない")


def send(repo, job, monkeypatch):
    monkeypatch.setattr(ui_chat, "WATCH_EVERY", 0.01)
    shown, jid = ui_chat.start_send(repo, M, "フォームの回答を確認して", [], asks_to_run(), job)
    first, _ = finish(jid, shown)
    assert first[-2]["content"].startswith("確認を始めました") and first[-1]["content"] == ui_chat.WATCHING
    return finish(first[-1]["pending"], first)


def test_from_env(monkeypatch):
    monkeypatch.delenv("AGENT_JOB_ID", raising=False)
    assert agent_job.AgentJob.from_env() is None
    monkeypatch.setenv("AGENT_JOB_ID", "123")
    assert agent_job.AgentJob.from_env().job_id == 123


def test_running_job_is_not_started_twice():
    job, jobs = job_of(active=[5])
    assert job.start() == (5, False) and jobs.started == 0
    job, jobs = job_of()
    assert job.start() == (77, True) and jobs.started == 1


def test_result_states():
    job, _ = job_of(states=[("RUNNING", None), ("TERMINATED", "SUCCESS"), ("TERMINATED", "FAILED")])
    assert [job.result(1) for _ in range(3)] == [None, True, False]


def test_tool_is_offered_only_with_job(repo):
    offered = []
    client = LLMClient(endpoint="", chat_transport=lambda m, t: offered.append(
        ("run_agent" in json.dumps(t), "run_agent" in m[0]["content"])) or {"content": "はい"})
    chat.ask(repo, M, [{"role": "user", "content": "q"}], client)
    chat.ask(repo, M, [{"role": "user", "content": "q"}], client, job_of()[0])
    assert offered == [(False, False), (True, True)]
    assert "error" in chat.Tools(repo, M).run("run_agent", {})


def test_chat_runs_agent_and_tells_result(repo, monkeypatch):
    repo.load(M)  # 前の状態を覚えさせておく
    job, jobs = job_of(states=[("RUNNING", None), ("TERMINATED", "SUCCESS")],
                       on_run=lambda: run.run_once(repo, lambda _id: demo_data.form_rows()))
    out, created = send(repo, job, monkeypatch)
    assert jobs.started == 1 and created
    assert "提案" in out[-1]["content"] and not any(h.get("pending") for h in out)
    assert out[-1]["marker"]["key"] == ui_chat.marker(repo, M)  # 定期の確認で二度話さない
    assert not repo.load(M).assignments  # 承認するまで反映しない


def test_reread_brings_back_rejected_plan(repo):
    sheet = lambda: run.run_once(repo, lambda _id: demo_data.form_rows())
    sheet()
    first = proposal.list_proposals(repo, M, proposal.OPEN)[0]
    proposal.reject(repo, first["proposal_id"])
    job, _ = job_of(on_run=sheet)
    chat.Tools(repo, M, job).run("run_agent", {})
    assert not proposal.list_proposals(repo, M, proposal.OPEN)  # ふつうの確認では、読んだ回答は読まない
    before = repo.load(M).ctx.availability
    tools = chat.Tools(repo, M, job)
    tools.run("run_agent", {"reread": True})
    assert tools.run_text == chat.REREADING
    assert len(proposal.list_proposals(repo, M, proposal.OPEN)) == 1
    assert repo.load(M).ctx.availability == before


def test_reread_keeps_records_when_it_cannot_run(repo):
    run.run_once(repo, lambda _id: demo_data.form_rows())
    n = len(repo.read("agent_item"))
    busy, _ = job_of(active=[5])
    chat.Tools(repo, M, busy).run("run_agent", {"reread": True})
    repo.ensure_adjustment(M)
    repo.set_status(M, "confirmed")
    job, jobs = job_of()
    assert "確定" in chat.Tools(repo, M, job).run("run_agent", {"reread": True})["error"]
    assert jobs.started == 0 and len(repo.read("agent_item")) == n


def test_names_in_a_list_are_restored():
    m = NameMasker(["清水 悠真", "相沢 陽菜", "宇野 結衣"])
    names = [m.unmask(a) for a in ("講師A", "講師B", "講師C")]
    assert m.unmask("講師A, B, Cの回答") == f"{names[0]}, {names[1]}, {names[2]}の回答"
    assert m.unmask("講師AとB、C教室") == f"{names[0]}と{names[1]}、C教室"


def test_nothing_new(repo, monkeypatch):
    job, _ = job_of(states=[("TERMINATED", "SUCCESS")], on_run=lambda: run.run_once(repo, lambda _id: []))
    out, _ = send(repo, job, monkeypatch)
    assert "ありませんでした" in out[-1]["content"]


def test_partial_failure_still_tells_what_was_read(repo, monkeypatch):
    job, _ = job_of(states=[("TERMINATED", "FAILED")],
                    on_run=lambda: run.run_once(repo, lambda _id: demo_data.form_rows()))
    out, _ = send(repo, job, monkeypatch)
    assert "提案" in out[-1]["content"] and "失敗" in out[-1]["content"]


def test_start_failure_is_told_without_details(repo):
    def boom():
        raise RuntimeError("PERMISSION_DENIED secret")
    job, _ = job_of(on_run=boom)
    tools = chat.Tools(repo, M, job)
    res = tools.run("run_agent", {})
    assert "動かせませんでした" in res["error"] and "secret" not in res["error"] and tools.run_id is None
