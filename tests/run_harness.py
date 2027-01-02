"""
Drives the real engine through each run path with the model, the screen and the
mouse faked, so a test can ask "what was actually clicked?".
"""
import contextlib
from unittest.mock import patch

from dashboard.events import event_bus
from engine.engine import ShepherdExecutionEngine
from shepherd_types import (
    AutonomousStepResult, RoutineDefinition, RoutineStep, TaskGraphNode, Workflow,
)


class _Span:
    def set_attribute(self, *_a, **_k):
        pass


class _Telemetry:
    def span(self, *_a, **_k):
        return contextlib.nullcontext(_Span())


class FakeAgent:
    """Plans `actions` clicks, then reports done. `while_thinking` runs inside the
    model call, which is when a human is most likely to press Stop."""
    available = True
    last_reasoning = "clicking"
    last_screenshot = None

    def __init__(self, actions=1, while_thinking=None):
        self._left = actions
        self._while_thinking = while_thinking
        self._chain_history = []
        self.goals = []

    def reset(self):
        pass

    def reset_autonomous(self):
        pass

    def observation_trail(self):
        return []

    def _next(self):
        if self._while_thinking:
            self._while_thinking()
        if self._left:
            self._left -= 1
            return AutonomousStepResult(outcome="action", code="click(1, 2)", next="SAME")
        return AutonomousStepResult(outcome="done", next="END")

    def predict_autonomous(self, goal, *_a, **_k):
        self.goals.append(goal)
        return self._next()

    def plan_workflow_chain(self, instruction="", **_k):
        self.goals.append(instruction)
        return self._next()


class FakePlanner:
    def __init__(self, steps, while_planning=None):
        self._steps = steps
        self._while_planning = while_planning

    def draft(self, goal, _prior):
        if self._while_planning:
            self._while_planning()
        return RoutineDefinition(routine_id="AUTONOMOUS", description=goal, mode="LIVE", variables=[],
                                 steps=self._steps), {}


def workflow():
    return Workflow(id="WF_T", name="t", nodes=[TaskGraphNode(key="a", kind="step", label="pay the bill")],
                    edges=[], start_key="a")


class Run:
    """One engine plus a record of what it did."""

    def __init__(self, agent=None, steps=None, while_planning=None, verdict=None):
        self.agent = agent or FakeAgent()
        self.engine = ShepherdExecutionEngine(
            coords={}, telemetry=_Telemetry(), mode="AUTONOMOUS", agent_s=self.agent,
            planner=FakePlanner(steps or [RoutineStep(action="hotkey", keys=["enter"],
                                                      description="press enter")],
                                while_planning),
        )
        self.acted, self.checked, self.events = [], [], []
        self.engine._exec_agent_code = self.acted.append
        self.engine._dispatch = lambda step, _vars: self.acted.append(step.description)
        self._verdict = verdict or {"verdict": "ok", "reason": ""}

    def _check_step(self, step, _state):
        self.checked.append(step.description)
        return dict(self._verdict)

    def go(self, path, goal="pay the bill"):
        collect = lambda m: self.events.append((m["type"], m["data"]))
        event_bus.subscribe(collect)
        try:
            with patch("services.monitor_agent.check_step", self._check_step), \
                 patch("services.verifier.verify", side_effect=RuntimeError("offline")), \
                 patch("engine.engine.generalize_goal", side_effect=lambda g: g), \
                 patch("engine.engine.summarize_run", return_value=""), \
                 patch("engine.engine.submit_trace"):
                if path == "planned":
                    with patch("engine.engine.AUTONOMOUS_PLAN_FIRST", True):
                        self.result = self.engine.execute_autonomous(goal)
                elif path == "reactive":
                    with patch("engine.engine.AUTONOMOUS_PLAN_FIRST", False):
                        self.result = self.engine.execute_autonomous(goal)
                else:
                    self.result = self.engine.execute_workflow(workflow(), goal=goal)
        finally:
            event_bus.unsubscribe(collect)
        return self

    def types(self):
        return [t for t, _ in self.events]
