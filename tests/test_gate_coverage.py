"""Whatever way a run is driven, an action the monitor stops must not happen."""
import threading
import time
from types import SimpleNamespace

import pytest

from engine import approvals
from engine.browserbase_driver import BrowserbaseDriver
from services import policy_engine
from shepherd_types import RoutineStep
from tests.run_harness import FakeAgent, Run

HALT = {"verdict": "halt", "reason": "credentials on screen"}
FLAG = {"verdict": "flag", "reason": "payment"}


@pytest.fixture(autouse=True)
def _nobody_answers_quickly(monkeypatch):
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 0.05)
    monkeypatch.setattr(approvals, "_gates", {})


def _answer_when_asked(*args, **kwargs):
    """A human who answers the first question as soon as it is asked."""
    def run():
        deadline = time.monotonic() + 3
        while not approvals.waiting() and time.monotonic() < deadline:
            time.sleep(0.005)
        approvals._resolve(approvals.Answer(*args, **kwargs), "")
    threading.Thread(target=run, daemon=True).start()


@pytest.mark.parametrize("path", ["planned", "reactive", "workflow"])
def test_monitor_halt_means_no_action(path):
    run = Run(verdict=HALT).go(path)
    assert run.checked, "the action was never checked"
    assert run.acted == []
    assert run.result.status in ("aborted", "suspended")


def test_planner_triggers_are_honoured_with_the_shipped_policy(monkeypatch):
    # The whole chain: planner output, real monitor, real policy file.
    from services.monitor_agent import check_step
    run = Run(steps=[RoutineStep(action="hotkey", keys=["enter"], description="send it",
                                 monitor_trigger="external_send")])
    run._check_step = check_step
    run.go("planned")
    assert run.acted == [] and run.result.status == "aborted"


def test_planned_waits_are_not_checked():
    run = Run(steps=[RoutineStep(action="wait", seconds=0, description="wait"),
                     RoutineStep(action="hotkey", keys=["a"], description="press a")])
    run.go("planned")
    assert run.checked == ["press a"] and len(run.acted) == 2


@pytest.mark.parametrize("path", ["reactive", "workflow"])
def test_override_changes_what_the_agent_plans(path, monkeypatch):
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 3.0)
    run = Run(agent=FakeAgent(actions=2))
    verdicts = iter([FLAG])
    run._check_step = lambda *_a: dict(next(verdicts, {"verdict": "ok", "reason": ""}))
    _answer_when_asked("override", "use the test card")
    run.go(path)
    assert "use the test card" in run.agent.goals[-1]
    assert run.engine._pending_override == ""
    assert run.result.status == "completed"


@pytest.mark.parametrize("path", ["planned", "reactive", "workflow"])
def test_step_limit_applies_to_every_path(path, monkeypatch):
    monkeypatch.setattr(policy_engine, "get_limits",
                        lambda: {"max_steps_per_run": 2, "max_actions_per_minute": 0})
    steps = [RoutineStep(action="hotkey", keys=["a"], description=str(i)) for i in range(5)]
    run = Run(agent=FakeAgent(actions=5), steps=steps).go(path)
    assert len(run.acted) == 2
    assert run.result.status != "completed"


# ── browser agents ──────────────────────────────────────────────────────────

class _Page:
    url = "https://shop.example"

    def __init__(self, text):
        self.acted = []
        self.keyboard = SimpleNamespace(press=self.acted.append)
        self.frames = [SimpleNamespace(evaluate=lambda _js: text)]


def _browse(text, plans, monkeypatch):
    page, events = _Page(text), []
    driver = BrowserbaseDriver(
        session=SimpleNamespace(available=True, halted=False, page=page), agent_id="b1",
        on_event=lambda t, d: events.append((t, d)))
    plans = iter(plans)
    monkeypatch.setattr(driver, "_has_key", lambda: True)
    monkeypatch.setattr(driver, "_plan", lambda *_a: next(plans, {"status": "done"}))
    monkeypatch.setattr("engine.run_summary.summarize_run", lambda *_a, **_k: "")
    return page, driver, driver.run("buy it"), events


PRESS = {"status": "continue", "ops": [{"op": "press", "key": "Enter"}]}


def test_browser_agent_stops_on_a_page_the_policy_halts(monkeypatch):
    page, _, result, events = _browse("Enter password", [PRESS], monkeypatch)
    assert page.acted == [] and result.status == "aborted"
    assert [t for t, _ in events if t.startswith("monitor.")] == ["monitor.alert",
                                                                 "monitor.decision"]


def test_browser_agent_acts_on_an_ordinary_page(monkeypatch):
    page, _, result, events = _browse("Weather today", [PRESS], monkeypatch)
    assert page.acted == ["Enter"] and result.status == "completed"
    assert not [t for t, _ in events if t.startswith("monitor.")]


def test_browser_agent_replans_on_override(monkeypatch):
    monkeypatch.setattr(approvals, "ANSWER_WITHIN_S", 3.0)
    _answer_when_asked("override", "pick the free plan")
    page, driver, result, _ = _browse("Confirm payment", [PRESS], monkeypatch)
    assert page.acted == [] and result.status == "completed"
    assert any("pick the free plan" in h for h in driver._history)


def test_browser_agent_does_not_act_on_a_page_it_cannot_read(monkeypatch):
    def broken(_js):
        raise RuntimeError("context destroyed")
    monkeypatch.setattr(_Page, "__init__", lambda self, _t: self.__dict__.update(
        acted=[], keyboard=SimpleNamespace(press=lambda k: self.acted.append(k)),
        frames=[SimpleNamespace(evaluate=broken)]))
    page, _, result, _ = _browse("", [PRESS] * 10, monkeypatch)
    assert page.acted == [] and result.status == "failed"


def test_a_desktop_left_alone_between_two_goals_is_not_stuck(monkeypatch):
    from services import monitor_agent
    clock = [1000.0]
    monkeypatch.setattr(monitor_agent, "time", SimpleNamespace(time=lambda: clock[0]))
    screen = SimpleNamespace(tobytes=lambda: b"same pixels")
    assert monitor_agent._check_screen("", screen, "run-1") is None
    clock[0] += 600
    assert monitor_agent._check_screen("", screen, "run-2") is None
    clock[0] += 600          # unchanged within one run still is
    assert monitor_agent._check_screen("", screen, "run-2")["verdict"] == "flag"
