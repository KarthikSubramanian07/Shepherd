"""When nobody answers, or the check itself cannot be made, the step is not taken."""
from types import SimpleNamespace

import pytest

from engine import approvals
from services import monitor_agent, policy_engine
from shepherd_types import RoutineStep
from telemetry import audit_log
from tests.run_harness import FakeAgent, Run
from tests.test_gate_coverage import FLAG, PRESS, _answer_when_asked, _browse

PATHS = ["planned", "reactive", "workflow"]
STEPS = [RoutineStep(action="hotkey", keys=["a"], description=str(i)) for i in range(3)]


@pytest.fixture(autouse=True)
def _own_state(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_log, "_LOG_PATH", tmp_path / "audit.jsonl")
    monkeypatch.setattr(approvals, "_gates", {})
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 0.05)


@pytest.mark.parametrize("path", PATHS)
def test_an_unanswered_flag_stops_the_run(path):
    run = Run(verdict=FLAG).go(path)
    assert run.acted == [] and run.result.status in ("aborted", "suspended")
    decision = audit_log.read_all()[0]
    assert (decision["status"], decision["decided_by"]) == ("halted", "timeout")


def test_an_unanswered_flag_stops_a_browser_agent(monkeypatch):
    page, _, result, _ = _browse("Confirm payment", [PRESS], monkeypatch)
    assert page.acted == [] and result.status == "aborted"


def _unreadable():
    raise RuntimeError("no screen")


def _real_check(run):
    run._check_step = monitor_agent.check_step
    return run


@pytest.mark.parametrize("path", PATHS)
def test_a_screen_that_cannot_be_read_is_not_waved_through(path, monkeypatch):
    monkeypatch.setattr(monitor_agent, "_read_screen", _unreadable)
    run = _real_check(Run()).go(path)
    assert run.acted == []
    assert "no screen" in audit_log.read_all()[0]["reason"]


def test_a_crashing_check_is_not_waved_through():
    run = Run()

    def crash(*_a):
        raise KeyError("rules")
    run._check_step = crash
    assert run.go("planned").acted == []


def test_going_on_without_checks_is_asked_once_per_run(monkeypatch):
    monkeypatch.setattr(monitor_agent, "_read_screen", _unreadable)
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 3.0)
    run = _real_check(Run(steps=STEPS))
    _answer_when_asked("approve")
    run.go("planned")
    assert len(run.acted) == 3
    assert run.types().count("monitor.alert") == 1
    # The next run asks again.
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 0.05)
    run.acted.clear()
    assert run.go("planned").acted == []


def test_accepting_an_unchecked_run_does_not_silence_real_findings(monkeypatch):
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 3.0)
    unchecked = {"verdict": "flag", "reason": "blind", "unchecked": True}
    answers = iter([unchecked, FLAG, unchecked])
    run = Run(agent=FakeAgent(), steps=STEPS)
    run._check_step = lambda *_a: dict(next(answers))
    _answer_when_asked("approve")
    original = approvals.open_gate

    def second_question_goes_unanswered(approval_id):
        if run.types().count("monitor.alert") == 1:
            monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 0.05)
        return original(approval_id)
    monkeypatch.setattr(approvals, "open_gate", second_question_goes_unanswered)
    run.go("planned")
    assert len(run.acted) == 1


@pytest.mark.parametrize("content", [None, "screen_rules: [unclosed", "- just\n- a list"])
def test_a_policy_that_cannot_be_read_is_a_flag(tmp_path, monkeypatch, content):
    path = tmp_path / "policy.yaml"
    if content is not None:
        path.write_text(content)
    monkeypatch.setattr(policy_engine, "_POLICY_PATH", path)
    monkeypatch.setattr(policy_engine, "_policy", {})
    monkeypatch.setattr(policy_engine, "_policy_mtime", 0.0)
    monkeypatch.setattr(policy_engine, "_policy_ok", False)
    assert policy_engine.evaluate_screen("hello")["verdict"] == "flag"
    path.write_text("screen_rules: []")
    assert policy_engine.evaluate_screen("hello") is None


def test_a_bad_edit_keeps_the_last_rules(tmp_path, monkeypatch):
    path = tmp_path / "policy.yaml"
    path.write_text("screen_rules: [{match_text: [secret], action: halt, reason: r}]")
    monkeypatch.setattr(policy_engine, "_POLICY_PATH", path)
    monkeypatch.setattr(policy_engine, "_policy_mtime", 0.0)
    assert policy_engine.evaluate_screen("secret")["verdict"] == "halt"
    path.write_text("screen_rules: [broken")
    monkeypatch.setattr(policy_engine, "_policy_mtime", 1.0)
    assert policy_engine.evaluate_screen("secret")["verdict"] == "halt"
    assert policy_engine.evaluate_screen("hello") is None


def test_startup_names_what_is_missing(monkeypatch):
    import pytesseract

    def missing():
        raise pytesseract.TesseractNotFoundError()
    monkeypatch.setattr(pytesseract, "get_tesseract_version", missing)
    assert monitor_agent.problem() == "Tesseract is not installed"
    monkeypatch.setattr(pytesseract, "get_tesseract_version", lambda: "5")
    monkeypatch.setattr(policy_engine, "_policy_mtime", 0.0)
    assert monitor_agent.problem() == ""


def test_text_on_the_screen_still_reaches_the_rules(monkeypatch):
    monkeypatch.setattr(monitor_agent, "_read_screen",
                        lambda: ("enter password", SimpleNamespace(tobytes=lambda: b"x")))
    assert monitor_agent.check_step(RoutineStep(action="click"), {})["verdict"] == "halt"
