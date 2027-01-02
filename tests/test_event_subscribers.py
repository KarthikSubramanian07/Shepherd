"""
The run ledger, run memory and crash reports only learn about a run through the event
bus. These tests run the real engine through the real bus and look at what arrived.
"""
import json
import os
from types import SimpleNamespace

import pytest

import main
from dashboard.events import EventBus, event_bus
from services import agentspan_durable as durable
from services import run_memory
from telemetry import sentry_init
from tests.run_harness import Run
from tests.test_agentspan_durable import _FakeRedis

HALT = {"verdict": "halt", "reason": "credentials"}


@pytest.fixture
def subscribed(monkeypatch):
    fake, indexed = _FakeRedis(), []
    monkeypatch.setattr(durable, "_redis", lambda: fake)
    monkeypatch.setattr(durable, "_installed", False)
    monkeypatch.setattr(run_memory, "_installed", False)
    monkeypatch.setattr(run_memory, "available", lambda: True)
    monkeypatch.setattr(run_memory, "index_run", lambda *a: indexed.append(a))
    monkeypatch.setattr("engine.approvals.ANSWER_WITHIN_S", 0.05)
    before = list(event_bus._subs)
    durable.install()
    run_memory.install()
    yield SimpleNamespace(
        ledger=lambda: [json.loads(v) for v in fake.store.values()], indexed=indexed)
    event_bus._subs[:] = before


@pytest.mark.parametrize("path", ["planned", "reactive", "workflow"])
def test_a_finished_run_is_recorded_under_its_goal(subscribed, path):
    Run().go(path, goal="pay the bill")
    (led,) = subscribed.ledger()
    assert (led["goal"], led["status"]) == ("pay the bill", "completed")
    assert led["done"] >= 1
    ((goal, _milestones, status, _run_id),) = subscribed.indexed
    assert (goal, status) == ("pay the bill", "completed")


@pytest.mark.parametrize("path", ["planned", "reactive", "workflow"])
def test_a_stopped_run_is_not_recorded_as_a_success(subscribed, path):
    Run(verdict=HALT).go(path)
    (led,) = subscribed.ledger()
    assert led["status"] in ("aborted", "suspended")
    assert all(status != "completed" for *_, status, _ in subscribed.indexed)


def _cut_off(subscribed, **changes):
    durable._begin("r1", "send the invoice", total=5)
    durable._checkpoint("r1", 1)
    r = durable._redis()
    led = {**json.loads(r.get("shepherd:durable:r1")), **changes}
    r.set("shepherd:durable:r1", json.dumps(led))


def test_a_run_another_live_agent_is_doing_is_left_alone(subscribed):
    _cut_off(subscribed, pid=os.getppid())
    assert durable.resume_incomplete() == []


def test_a_run_whose_process_died_is_reported_once(subscribed):
    _cut_off(subscribed, pid=2 ** 22 + 1)     # above the kernel's pid limit
    (led,) = durable.resume_incomplete()
    assert (led["goal"], led["done"]) == ("send the invoice", 2)
    assert durable.resume_incomplete() == []


@pytest.mark.parametrize("tty, reply, expected", [
    (True, "y", ["g"]), (True, "", []), (True, "n", []), (False, "y", []),
])
def test_an_interrupted_goal_runs_again_only_on_a_yes(monkeypatch, tty, reply, expected):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: tty))
    monkeypatch.setattr("builtins.input", lambda _p: reply)
    submitted = []
    main._report_interrupted_runs([{"goal": "g", "done": 1, "total": 3}])
    assert submitted == []
    main._ask_about_interrupted_runs([{"goal": "g", "done": 1}], submitted.append)
    assert submitted == expected


def test_sentry_transaction_follows_the_run(monkeypatch):
    import sentry_sdk
    monkeypatch.setitem(sentry_init.FEATURES, "sentry", True)
    statuses = []
    txn = SimpleNamespace(set_tag=lambda *a: None, set_data=lambda *a: None,
                          set_status=statuses.append, finish=lambda: statuses.append("sent"))
    monkeypatch.setattr(sentry_sdk, "start_transaction", lambda **_k: txn)
    bus = EventBus()
    monkeypatch.setattr("dashboard.events.event_bus", bus)
    monkeypatch.setattr(sentry_init, "_installed", False)
    sentry_init.install()
    for status in ("completed", "failed"):
        bus.emit("execution.start", {"run_id": "r1"})
        bus.emit("execution.complete", {"run_id": "r1", "status": status})
    assert statuses == ["ok", "sent", "internal_error", "sent"]


def test_a_broken_subscriber_is_reported_once_and_does_not_stop_the_others(capsys):
    bus, got = EventBus(), []

    def broken(_message):
        raise ValueError("boom")

    bus.subscribe(broken)
    bus.subscribe(got.append)
    bus.emit("step.start", {})
    bus.emit("step.start", {})
    assert len(got) == 2
    assert capsys.readouterr().out.count("boom") == 1


def test_the_goal_survives_the_trace_journal():
    from engine import trace_journal
    from shepherd_types import RunTrace
    trace_journal.write(RunTrace(run_id="j1", routine_id="k", intent_text="pay the bill"))
    assert trace_journal.read("j1").intent_text == "pay the bill"
