"""
The recommended setup runs the dashboard and the agent as two processes
(scripts/serve.sh + scripts/agent.sh). A click on the dashboard has to reach the agent.
"""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from dashboard.agent_link import AgentLink
from dashboard import agent_link as link_module

_ROOT = Path(__file__).resolve().parents[1]

_AGENT = """
import json, queue, sys
from dashboard.forwarder import start_control_polling, start_forwarding
from tests.run_harness import FakeAgent, Run
verdict, thinking_s = sys.argv[2], float(sys.argv[3])
import time
run = Run(agent=FakeAgent(while_thinking=lambda: time.sleep(thinking_s)),
          verdict={"verdict": verdict, "reason": "payment"})
start_forwarding(sys.argv[1])
start_control_polling(sys.argv[1], run.engine, queue.Queue())
run.go("reactive")
print("RESULT " + json.dumps({"acted": len(run.acted), "status": run.result.status}))
"""


@pytest.fixture
def backend(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "DASHBOARD_PORT": str(port), "PYTHONPATH": str(_ROOT),
           "AUDIT_LOG_PATH": str(tmp_path / "audit.jsonl"), "PYTHONUNBUFFERED": "1",
           "REDIS_URL": "redis://localhost:6399", "DEEPGRAM_API_KEY": "", "SENTRY_DSN": "",
           "ANTHROPIC_API_KEY": "", "GEMINI_API_KEY": "", "OPENAI_API_KEY": ""}
    url = f"http://127.0.0.1:{port}"
    procs = []

    def agent(verdict, thinking_s=0.0):
        p = subprocess.Popen([sys.executable, "-c", _AGENT, url, verdict, str(thinking_s)],
                             cwd=_ROOT, env=env, text=True, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT)
        procs.append(p)
        return p

    procs.append(subprocess.Popen([sys.executable, "-m", "dashboard.server"], cwd=_ROOT, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    try:
        with httpx.Client(base_url=url) as client:
            _until(lambda: client.get("/api/status").status_code == 200)
            yield client, agent
    finally:
        for p in procs:
            p.kill()
            p.wait()


def _until(check, timeout=20.0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            got = check()
            if got:
                return got
        except httpx.TransportError:
            pass
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def _result(proc):
    out, _ = proc.communicate(timeout=20)   # less than the gate's own 30 s timeout
    lines = [l for l in out.splitlines() if l.startswith("RESULT ")]
    assert lines, out
    return json.loads(lines[0][7:])


@pytest.mark.parametrize("resolution, expected", [
    ("rejected", {"acted": 0, "status": "suspended"}),
    ("approved", {"acted": 1, "status": "completed"}),
])
def test_answer_on_the_dashboard_reaches_the_agent(backend, resolution, expected):
    client, agent = backend
    proc = agent("flag")
    answered = set()

    def answer_open_questions():   # the run asks again before its final turn
        for iv in client.get("/api/interventions").json():
            if iv["status"] == "pending" and iv["id"] not in answered:
                answered.add(iv["id"])
                assert client.post(f"/api/interventions/{iv['id']}",
                                   json={"resolution": resolution}).status_code == 200
        return proc.poll() is not None

    _until(answer_open_questions)
    assert _result(proc) == expected


def test_stop_button_reaches_the_agent(backend):
    client, agent = backend
    assert client.post("/api/halt").status_code == 409   # nobody attached: say so
    proc = agent("ok", thinking_s=3.0)
    _until(lambda: client.get("/api/status").json()["status"] == "running")
    assert client.post("/api/halt").status_code == 200
    assert _result(proc) == {"acted": 0, "status": "suspended"}


def test_commands_for_one_run_are_refused_when_it_is_unclear_which():
    link = AgentLink()
    assert link.send("halt", {}) is False
    link.poll("a")
    assert link.send("steer", {"text": "x"}, only_one=True) is True
    link.poll("b")
    assert link.send("steer", {"text": "y"}, only_one=True) is False
    assert link.send("halt", {}) is True
    assert [c["command"] for c in link.poll("a")] == ["steer", "halt"]
    assert [c["command"] for c in link.poll("b")] == ["halt"]
    assert link.poll("b") == []


def test_an_agent_that_stopped_polling_is_gone(monkeypatch):
    link = AgentLink()
    link.poll("a")
    monkeypatch.setattr(link_module, "ATTACHED_FOR_S", -1.0)
    assert link.send("halt", {}) is False
    assert link.attached() == 0
