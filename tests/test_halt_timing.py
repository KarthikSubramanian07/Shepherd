"""Stop has to work while the model is thinking, which is where a run spends its time."""
import pytest

from engine.engine import ShepherdExecutionEngine
from tests.run_harness import FakeAgent, Run


def _halting(holder):
    return lambda: holder["run"].engine.request_halt()


@pytest.mark.parametrize("plan_fails", [False, True])
def test_halt_while_the_plan_is_being_drafted(plan_fails):
    holder = {}

    def press_stop():
        holder["run"].engine.request_halt()
        if plan_fails:
            raise RuntimeError("planner down")   # falls back to the reactive loop

    holder["run"] = run = Run(while_planning=press_stop)
    run.go("planned")
    assert run.acted == []
    assert run.result.status == ("suspended" if plan_fails else "aborted")


def test_halt_while_the_reactive_loop_waits_for_the_model():
    holder = {}
    holder["run"] = run = Run(agent=FakeAgent(while_thinking=_halting(holder)))
    run.go("reactive")
    assert run.acted == []
    assert run.result.status == "suspended"
    assert run.engine.is_suspended()


def test_halt_while_a_workflow_waits_for_the_model():
    holder = {}
    holder["run"] = run = Run(agent=FakeAgent(while_thinking=_halting(holder)))
    run.go("workflow")
    assert run.acted == []
    assert run.result.status == "aborted"


@pytest.mark.parametrize("path", ["planned", "reactive", "workflow"])
def test_a_stop_from_an_earlier_goal_does_not_kill_the_next_one(path):
    run = Run()
    run.engine.request_halt()
    run.go(path)
    assert run.result.status == "completed"
    assert len(run.acted) == 1


def test_halt_while_routing_cancels_the_goal():
    import main

    engine = ShepherdExecutionEngine.__new__(ShepherdExecutionEngine)
    import threading
    engine._halt_flag = threading.Event()
    assert main._halted_while_routing(engine) is False
    engine.request_halt()
    assert main._halted_while_routing(engine) is True
