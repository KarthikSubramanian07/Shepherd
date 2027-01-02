"""
Human approval gate — holds an agent at a FLAG/HALT boundary until a human answers,
or the timeout expires.

Every question has its own id. Several agents can be waiting at once, and an answer
must release the agent it was meant for, not whichever asks first.

Engine side:
    gate = open_gate(approval_id)          # before announcing the question
    answer = gate.wait(timeout=30.0)       # Answer | None when nobody answered

Server / voice side:
    set_decision("approve", id)             # approve or halt
    set_override("use test creds", approval_id=id)
"""
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from config import APPROVAL_TIMEOUT_S


@dataclass
class Answer:
    decision: str              # approve | halt | override
    instruction: str = ""      # override only: passed to Agent S
    # The human's discretionary teaching gate: "save_as_rule" bakes the resolution
    # into the workflow (teaching loop); "one_off" applies it for this run only.
    flag: str = "one_off"


_gates: "dict[str, Gate]" = {}
_lock = threading.Lock()


class Gate:
    def __init__(self, approval_id: str) -> None:
        self.id = approval_id
        self._answer: Optional[Answer] = None
        self._answered = threading.Event()

    def wait(self, timeout: float,
             halted: Callable[[], bool] = lambda: False) -> Optional[Answer]:
        """Block the calling (engine) thread. None means nobody answered in time.
        A stop requested through any other channel counts as a halt."""
        deadline = time.monotonic() + timeout
        try:
            while not self._answered.wait(min(0.1, max(0.0, deadline - time.monotonic()))):
                if halted():
                    return Answer("halt")
                if time.monotonic() >= deadline:
                    break
        finally:
            with _lock:
                _gates.pop(self.id, None)
        # Read after the gate is gone, so an answer reported as accepted is used.
        return self._answer


# What happens to a step when nobody answers: it is not taken.
UNANSWERED = "halt"
ANSWER_WITHIN_S = APPROVAL_TIMEOUT_S
# How the audit log words a decision.
DECISION_STATUS = {"approve": "approved", "override": "overridden", "halt": "halted"}


def new_approval_id(run_id: str, step_index: int) -> str:
    return f"{run_id}-{step_index}-{uuid.uuid4().hex[:6]}"


# Context-specific suggestions surfaced in the dashboard intervention panel.
_SUGGESTIONS: dict[str, list[tuple[str, str]]] = {
    "credential": [
        ("Use test credentials", "approve"),
        ("Skip this step",       "approve"),
    ],
    "captcha": [
        ("Solve manually → approve", "approve"),
        ("Skip captcha step",        "approve"),
    ],
    "phishing": [
        ("Trust and continue", "approve"),
        ("Halt — safety risk", "halt"),
    ],
    "stuck": [
        ("Retry this step",   "approve"),
        ("Skip and continue", "approve"),
    ],
}


def suggestions_for(trigger: str) -> list[dict]:
    """Return [{label, action}] chips for this trigger type."""
    return [
        {"label": lbl, "action": act}
        for lbl, act in _SUGGESTIONS.get(trigger or "", [])
    ]


def open_gate(approval_id: str) -> Gate:
    gate = Gate(approval_id)
    with _lock:
        _gates[approval_id] = gate
    return gate


def set_decision(decision: str, approval_id: str = "") -> bool:
    """Approve or halt. See _resolve for what the return value means."""
    return _resolve(Answer(decision), approval_id)


def set_override(instruction: str, flag: str = "one_off", approval_id: str = "") -> bool:
    """Continue, but do this instead. flag: see Answer."""
    return _resolve(Answer("override", instruction,
                           flag if flag in ("one_off", "save_as_rule") else "one_off"),
                    approval_id)


def _resolve(answer: Answer, approval_id: str) -> bool:
    """Hand the answer to a waiting gate. False when there is none it can belong to.

    Without an id, a halt stops every waiting agent (that is always safe); anything
    else is accepted only when exactly one agent is waiting."""
    with _lock:
        if approval_id:
            targets = [_gates[approval_id]] if approval_id in _gates else []
        elif answer.decision == "halt" or len(_gates) == 1:
            targets = list(_gates.values())
        else:
            targets = []
        for gate in targets:
            gate._answer = answer
            gate._answered.set()
            del _gates[gate.id]      # first answer wins
        return bool(targets)


def waiting() -> list[str]:
    """Ids of the questions nobody has answered yet."""
    with _lock:
        return list(_gates)
