"""Every action, failure, stop and human decision leaves a line in the audit log."""
import pytest

from engine import approvals
from shepherd_types import AutonomousStepResult
from telemetry import audit_log
from tests.run_harness import FakeAgent, Run
from tests.test_gate_coverage import FLAG, HALT, PRESS, _answer_when_asked, _browse

PATHS = ["planned", "reactive", "workflow"]


@pytest.fixture(autouse=True)
def _own_log(tmp_path, monkeypatch):
    monkeypatch.setattr(audit_log, "_LOG_PATH", tmp_path / "audit.jsonl")
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 0.05)
    yield
    assert audit_log.verify_chain()["valid"]


def _log():
    return [(e["action"], e["status"]) for e in audit_log.read_all()]


@pytest.mark.parametrize("path", PATHS)
def test_an_action_is_logged(path):
    run = Run().go(path)
    assert _log() == [("hotkey" if path == "planned" else "agent_s", "completed")]
    assert audit_log.read_all()[0]["run_id"] == run.result.run_id


@pytest.mark.parametrize("path", PATHS)
def test_a_failed_action_is_logged(path):
    run = Run()

    def fail(*_a):
        raise RuntimeError("no such window")
    run.engine._exec_agent_code = run.engine._dispatch = fail
    run.go(path)
    failed = [e for e in audit_log.read_all() if e["status"] == "failed"]
    assert len(failed) == 1 and failed[0]["error"] == "no such window"


@pytest.mark.parametrize("path", PATHS)
def test_a_halt_and_who_decided_it_are_logged(path):
    Run(verdict=HALT).go(path)
    decision, stop = audit_log.read_all()
    assert (decision["action"], decision["status"], decision["decided_by"]) == (
        "monitor", "halted", "timeout")
    assert decision["reason"] == HALT["reason"]
    assert stop["action"] == "halt"


def test_a_human_approval_is_logged(monkeypatch):
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 3.0)
    _answer_when_asked("approve")
    Run(verdict=FLAG).go("planned")
    assert _log() == [("monitor", "approved"), ("hotkey", "completed")]
    assert audit_log.read_all()[0]["decided_by"] == "operator"


@pytest.mark.parametrize("path", ["reactive", "workflow"])
def test_typed_text_stays_out_of_the_log(path):
    class Typing(FakeAgent):
        def _next(self):
            r = super()._next()
            return AutonomousStepResult(**{**r.__dict__, "code": r.code and
                                           "pyautogui.typewrite('hunter2')"})
    Run(agent=Typing()).go(path)
    assert "hunter2" not in audit_log._LOG_PATH.read_text()
    assert audit_log.read_all()[0]["tools"] == "type"


def test_browser_agents_are_logged(monkeypatch):
    type_op = {"op": "fill", "selector": "#pw", "text": "hunter2"}
    plan = {"status": "continue", "ops": [*PRESS["ops"], type_op]}
    _browse("Weather", [plan], monkeypatch)      # the fake page has no such field: fails
    assert _log() == [("browser.press", "completed"), ("browser.fill", "failed")]
    assert "hunter2" not in audit_log._LOG_PATH.read_text()
    _browse("Enter password", [PRESS], monkeypatch)
    assert _log()[2:] == [("monitor", "halted"), ("halt", "halted")]


def test_failures_and_halts_count_towards_a_steps_risk():
    seen = []

    class Evolution:
        def risky_steps(self, *_a):
            return set()

        def get_stats(self, *_a):
            from shepherd_types import NodeStats
            return NodeStats(routine_id="r", step_index=0)

        def record_step(self, _rid, rec):
            seen.append(rec.status)

        def record_approval(self, *_a):
            pass

    run = Run()
    run.engine._evolution = Evolution()
    run.engine._dispatch = lambda *_a: 1 / 0
    run.go("planned")
    run = Run(verdict=HALT)
    run.engine._evolution = Evolution()
    run.go("planned")
    assert seen == ["failed", "halted"]


def test_the_run_span_carries_the_outcome(monkeypatch):
    spans = []
    monkeypatch.setattr("engine.engine.apply_chain_span",
                        lambda _s, input_text, output_text: spans.append(output_text))
    for path in ("planned", "reactive"):
        spans.clear()
        Run().go(path)
        assert any(o.startswith("status=completed") for o in spans), path
