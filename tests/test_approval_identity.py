"""An answer must release the agent whose question it answers, and nobody else."""
import threading
import time

import pytest
from fastapi.testclient import TestClient

from dashboard import server
from engine import approvals


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(server, "_interventions", [])
    monkeypatch.setattr(approvals, "_gates", {})
    return TestClient(server.app)


class _Waiting:
    """An agent thread blocked at a gate."""

    def __init__(self, approval_id, timeout=5.0, halted=lambda: False):
        gate = approvals.open_gate(approval_id)
        self.answer = "still waiting"
        self._t = threading.Thread(
            target=lambda: setattr(self, "answer", gate.wait(timeout, halted)), daemon=True)
        self._t.start()

    def result(self, timeout=2.0):
        self._t.join(timeout)
        return self.answer


def _alert(approval_id, **extra):
    server._track_state({"type": "monitor.alert", "data": {
        "approval_id": approval_id, "verdict": "flag", "reason": "payment", **extra}})
    return server._interventions[-1]


def test_answer_reaches_only_the_agent_it_names(client):
    a, b = _Waiting("a"), _Waiting("b")
    assert client.post("/api/control/approve", json={"approval_id": "b"}).status_code == 200
    assert b.result().decision == "approve"
    assert approvals.waiting() == ["a"]
    assert client.post("/api/control/override",
                       json={"approval_id": "a", "instruction": "use the test card",
                             "flag": "save_as_rule"}).status_code == 200
    got = a.result()
    assert (got.decision, got.instruction, got.flag) == (
        "override", "use the test card", "save_as_rule")


def test_unaddressed_approve_is_refused_when_two_are_waiting(client):
    a, b = _Waiting("a"), _Waiting("b")
    assert client.post("/api/control/approve").status_code == 409
    assert sorted(approvals.waiting()) == ["a", "b"]
    # A stop with no address is always safe: it stops everyone.
    assert client.post("/api/control/halt").status_code == 200
    assert a.result().decision == b.result().decision == "halt"


def test_unaddressed_approve_works_for_a_single_question(client):
    a = _Waiting("a")
    assert client.post("/api/control/approve").status_code == 200
    assert a.result().decision == "approve"


def test_approving_an_answered_question_does_not_approve_the_next_one(client):
    first = _alert("q1")
    _Waiting("q1")
    assert client.post(f"/api/interventions/{first['id']}",
                       json={"resolution": "approved"}).status_code == 200
    second = _Waiting("q2")
    assert client.post(f"/api/interventions/{first['id']}",
                       json={"resolution": "approved"}).status_code == 409
    assert second.answer == "still waiting" and approvals.waiting() == ["q2"]


@pytest.mark.parametrize("body", ["{not json", "[]", "{}", '{"resolution": "sure"}',
                                  '{"resolution": "provided_input"}'])
def test_malformed_resolution_releases_nothing(client, body):
    iv = _alert("q1")
    _Waiting("q1")
    assert client.post(f"/api/interventions/{iv['id']}", content=body).status_code == 400
    assert approvals.waiting() == ["q1"] and iv["status"] == "pending"


def test_answer_with_nobody_waiting_is_not_reported_as_delivered(client):
    assert client.post("/api/control/approve").status_code == 409
    assert client.post("/api/control/halt").status_code == 409


def test_decision_closes_the_matching_intervention(client):
    first, second = _alert("q1"), _alert("q2")
    server._track_state({"type": "monitor.decision",
                         "data": {"approval_id": "q1", "decision": "approve"}})
    assert (first["status"], second["status"]) == ("resolved", "pending")


def test_gate_times_out_and_a_stop_from_elsewhere_releases_it():
    t0 = time.monotonic()
    assert approvals.open_gate("x").wait(0.15) is None
    assert time.monotonic() - t0 < 1.0
    assert approvals.waiting() == []
    stop = threading.Event()
    w = _Waiting("y", timeout=5.0, halted=stop.is_set)
    stop.set()
    assert w.result().decision == "halt"
