"""
ShepherdExecutionEngine

LIVE mode       — Agent S plans actions against the recorded demonstration; pyautogui actuates.
                  Router generates WORKFLOW + ROUTINE candidates → LLM filter → autonomous fallback.
LOCKED mode     — Deterministic verbatim replay of pre-mapped steps (offline demo floor).
                  Router uses keyword-only routine resolution (zero-API, fully offline).
AUTONOMOUS mode — Agent S receives the raw user goal and loops until DONE/FAIL/max steps.
                  Router generates WORKFLOW candidates only (no routines); if a saved workflow
                  matches it is dispatched, otherwise free-form autonomous execution proceeds.

The click path is synchronous and sacred.
Nothing async, networked, or ML-based runs inside a routine's step sequence.
"""
import queue
import re
import subprocess
import threading
import time
import uuid
import json
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Optional

import pyautogui

import config as _cfg
from config import (
    FEATURES, EXECUTION_MODE, AUTONOMOUS_MAX_STEPS, AUTONOMOUS_PLAN_FIRST,
    AUTONOMOUS_USE_MEMORY,
    AGENT_S_MODEL, AGENT_S_ENGINE_TYPE, PLANNER_MODEL, PLANNER_ENGINE_TYPE,
)
from shepherd_types import (
    AUTONOMOUS_ROUTINE_ID,
    ExecutionResult,
    ResolvedRoutine,
    RoutineDefinition,
    RoutineStep,
    StepRecord,
    RunTrace,
    InterventionEvent,
)
from engine.coords import get as get_coord
from engine.text_input import enter_text, hotkey as do_hotkey
from engine.routines import get_routine
from engine.agent_code import BUILTINS, INPUT_VERBS, RefusedCode, compile_agent_code
from engine.agent_s_adapter import AgentSAdapter
from engine.routine_planner import RoutinePlanner, normalize_open_app_step
from engine.task_graph import TaskGraphStore, summarize, milestone_key
from engine.coalescer import submit as submit_trace
from engine.generalize import generalize_goal
from engine.run_summary import summarize_run
from dashboard.events import event_bus
from telemetry import audit_log
from telemetry import request_log as rlog
from telemetry.redact import redact_code, redact_variables
from telemetry.telemetry import current_trace_id
from telemetry.sentry_init import capture as sentry_capture
from telemetry import session_replay
from engine.permissions import accessibility_ok, AccessibilityDenied
from services import policy_engine
from telemetry.agent_trace import (
    apply_chain_span,
    apply_llm_plan_span,
    apply_tool_act_span,
    summarize_agent_code,
)

pyautogui.FAILSAFE = True   # slam mouse to top-left corner to abort
pyautogui.PAUSE    = 0.3    # deliberate, watchable motion — this is the wow factor

_APP_SETTLE = 2.0           # seconds to wait after open_app

_CLICK_RE = re.compile(r"click\(\s*(\d+)\s*,\s*(\d+)", re.IGNORECASE)


def _first_click_coords(code: Optional[str]) -> Optional[tuple]:
    """Pull the first pyautogui.click(x, y) coordinate out of agent code so the
    session-replay frame can annotate WHERE the agent decided to click."""
    if not code or not isinstance(code, str):
        return None
    m = _CLICK_RE.search(code)
    return (int(m.group(1)), int(m.group(2))) if m else None


@dataclass
class SuspendedTask:
    """Everything needed to resume a halted/failed autonomous task."""
    run_id: str
    task_key: str
    goal: str
    plan_hint: str
    memory_hint: str
    step_index: int
    variables: dict
    executed: list
    chain_history: list
    interventions: list
    graph: object  # TaskGraph
    halted_at: float
    steps_done: int = 0


def activate_app(name: str, settle: float = 1.2) -> None:
    """Bring an app to the foreground. Cross-platform: macOS uses `open -a`,
    Linux uses `wmctrl` or `xdotool` as fallback."""
    import sys as _sys
    try:
        if _sys.platform == "darwin":
            subprocess.run(["open", "-a", name], check=False, timeout=10)
        else:
            # Linux: try wmctrl first, then xdotool
            try:
                subprocess.run(
                    ["wmctrl", "-a", name], check=True, timeout=5,
                )
            except (FileNotFoundError, subprocess.CalledProcessError):
                try:
                    subprocess.run(
                        ["xdotool", "search", "--name", name, "windowactivate"],
                        check=False, timeout=5,
                    )
                except FileNotFoundError:
                    print("[engine] activate_app: no wmctrl/xdotool on Linux (non-fatal)")
    except Exception as e:  # never let focus-setting abort the run
        print(f"[engine] activate_app({name!r}) failed (non-fatal): {e}")
    time.sleep(settle)


def _refusal_note(refusal: str) -> str:
    return (f"NOTHING HAPPENED: {refusal}. Use only mouse, keyboard, activate_app and "
            "type_text calls.")


def _activate_allowed_app(name: str, settle: float = 1.2) -> None:
    """activate_app for model-written code: the app allowlist applies to it too."""
    blocked = policy_engine.check_containment("open_app", str(name))
    if blocked:
        raise ValueError(f"[containment] {blocked['reason']}")
    activate_app(name, settle)


def type_text(text: str) -> None:
    """Reliable text entry — paste via clipboard instead of character-by-character.
    Cross-platform: macOS uses pbcopy + Cmd+V, Linux uses xclip + Ctrl+V."""
    if not text:
        return
    import sys as _sys
    try:
        if _sys.platform == "darwin":
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=5)
            time.sleep(0.1)
            subprocess.run(
                ["osascript", "-e",
                 'tell application "System Events" to keystroke "v" using command down'],
                check=False, timeout=5,
            )
        else:
            # Linux: use xclip + Ctrl+V
            try:
                subprocess.run(
                    ["xclip", "-selection", "clipboard"],
                    input=text.encode("utf-8"), check=True, timeout=5,
                )
            except FileNotFoundError:
                subprocess.run(
                    ["xsel", "--clipboard", "--input"],
                    input=text.encode("utf-8"), check=True, timeout=5,
                )
            time.sleep(0.1)
            pyautogui.hotkey("ctrl", "v")
    except Exception as e:
        print(f"[engine] type_text paste failed ({e}); falling back to typewrite")
        pyautogui.typewrite(text, interval=0.05)


class ShepherdExecutionEngine:
    def __init__(
        self,
        coords: dict,
        telemetry,
        mode: str = EXECUTION_MODE,
        agent_s=None,
        evolution=None,
        planner=None,
        actuation_guard=None,
        agent_id: Optional[str] = None,
        surface: Optional[str] = None,
    ) -> None:
        self._coords    = coords
        self._telemetry = telemetry
        self._mode      = mode
        self._agent_s   = agent_s if agent_s is not None else AgentSAdapter()
        # Multi-agent serialization. When the orchestrator runs this engine, it
        # injects an arbiter `actuation_guard` — a zero-arg factory returning a
        # context manager that holds this agent's surface lease. Every actuation
        # (focus + clicks/typing) runs inside it, so two agents can never drive
        # the physical desktop at once. Solo runs pass None → a no-op guard, so
        # behavior is byte-for-byte unchanged when the orchestrator is off.
        self._actuation_guard = actuation_guard
        self._agent_id  = agent_id
        self._surface   = surface
        self._planner   = planner if planner is not None else RoutinePlanner()
        self._evolution = evolution  # RoutineEvolution | None — injected by main.py
        self._graphs    = TaskGraphStore()
        self._active_graph = None   # task graph loaded as reference for the current run
        self._step_ms      = {}     # fine-step index → milestone reference for Agent S
        self.last_step_records: list[StepRecord] = []
        self.last_trace_id: Optional[str] = None  # Phoenix trace id of the most recent run
        self._last_execute_span_id: Optional[str] = None  # routine.execute span → eval annotations
        self._last_run_sentry_captured = False  # a step already sent capture_exception this run
        self._interventions: list[InterventionEvent] = []  # human teaching this run → coalescer
        self._halt_flag = threading.Event()
        self._pending_override: str = ""
        self._limiter = policy_engine.RunLimiter()   # steps + actions/min, new each run
        self._unchecked_ok = False   # a human accepted that this run cannot be checked
        self._run_variables: dict[str, str] = {}
        # Mid-run steering: operator can amend the goal while running or resume from halt
        self._steer_queue: queue.Queue[tuple[str, bool]] = queue.Queue()  # (text, remember)
        self._suspended_task: Optional["SuspendedTask"] = None

    def request_halt(self) -> None:
        """Set by monitor_agent or spoken 'stop' command. Checked at each step boundary."""
        self._halt_flag.set()

    def halt_requested(self) -> bool:
        return self._halt_flag.is_set()

    def clear_halt(self) -> None:
        """Forget a stop that was meant for an earlier goal."""
        self._halt_flag.clear()

    def request_steer(self, text: str, remember: bool = True) -> None:
        """Inject a goal amendment. Consumed at the next step boundary."""
        self._steer_queue.put((text, remember))

    # ── audit trail ──────────────────────────────────────────────────────────
    def _audit(self, run_id: str, index: int, action: str, status: str,
               started_at: Optional[float] = None, duration_ms: int = 0,
               target: Optional[str] = None, **extra) -> None:
        """One line in the tamper-evident log. Never what was typed: agent code can
        hold passwords."""
        audit_log.append(
            run_id=run_id, step_index=index, action=action, status=status,
            duration_ms=duration_ms, ts=started_at or time.time(), target=target,
            extra={k: v for k, v in extra.items() if v}, agent_id=self._agent_id,
        )

    def _audit_code(self, run_id: str, index: int, code: str, status: str,
                    started_at: float, error: str = "", target: Optional[str] = None) -> None:
        apps, tools = summarize_agent_code(code)
        self._audit(run_id, index, "agent_s", status, started_at,
                    int((time.time() - started_at) * 1000), target=target,
                    apps=apps, tools=tools, error=error)

    def _halted(self, run_id: str, index: int, reason: str) -> None:
        event_bus.emit("execution.halted", {
            "run_id": run_id, "step_index": index, "reason": reason,
        })
        self._audit(run_id, index, "halt", "halted", reason=reason)

    def is_suspended(self) -> bool:
        """Whether a task is halted with preserved state (resumable)."""
        return self._suspended_task is not None

    def effective_mode(self) -> str:
        """The legacy LIVE/LOCKED/AUTONOMOUS enum for this run. Compatibility shim:
        the canonical knobs are USE_ROUTER/ROUTINE_REPLAY (config derives the enum
        from them). A /api/mode runtime override still wins when set."""
        if _cfg._runtime_mode:
            return _cfg._runtime_mode.upper()
        return self._mode.upper()

    def execute_autonomous(self, goal: str) -> ExecutionResult:
        """
        Free-form goal execution.

        When AUTONOMOUS_PLAN_FIRST is enabled (default), an LLM drafts a
        routines.json-style step list, then each step is passed to Agent S
        via the standard LIVE execute loop. Otherwise falls back to the
        reactive loop (full goal every turn until DONE/FAIL).
        """
        # Cleared once, here: drafting the plan takes seconds, and a stop pressed
        # meanwhile must still be set when the steps start.
        self._halt_flag.clear()
        if AUTONOMOUS_PLAN_FIRST:
            return self._execute_autonomous_planned(goal)
        return self._execute_autonomous_reactive(goal)

    def _execute_autonomous_planned(self, goal: str) -> ExecutionResult:
        event_bus.emit("routine.planning", {"goal": goal})
        print(f"[planner] Drafting routine for: {goal}")

        # Memory recall is opt-in (AUTONOMOUS_USE_MEMORY); off by default so the
        # planner drafts fresh rather than reusing this goal's prior milestone trail.
        task_key = self._autonomous_task_key(goal)
        prior_milestones: list = []
        if AUTONOMOUS_USE_MEMORY:
            mem = self._graphs.load(task_key, {})
            prior_milestones = [n.label for n in mem.nodes]
            if prior_milestones:
                print(f"[planner] recalled {len(prior_milestones)} milestone(s) from memory "
                      f"(run #{mem.run_count})")

        # Single parent span so the planning LLM call and the execution loop nest
        # under ONE trace in Phoenix instead of appearing as two separate roots.
        with self._telemetry.span("routine.run", oi_kind="CHAIN") as run_span:
            run_span.set_attribute("routine.goal", goal)
            apply_chain_span(run_span, input_text=goal, output_text="")

            plan_json = ""
            try:
                with self._telemetry.span("routine.plan", oi_kind="LLM") as plan_span:
                    routine, extracted = self._planner.draft(goal, prior_milestones)
                    plan_json = json.dumps(
                        [{"action": s.action, "description": s.description or s.action}
                         for s in routine.steps],
                        indent=2,
                    )
                    apply_llm_plan_span(
                        plan_span,
                        instruction=goal,
                        response=plan_json,
                        outcome="planned",
                        model=PLANNER_MODEL,
                        provider=PLANNER_ENGINE_TYPE,
                    )
            except Exception as e:
                print(f"[planner] Failed ({e}) — falling back to reactive Agent S loop")
                event_bus.emit("routine.plan_failed", {"goal": goal, "error": str(e)})
                return self._execute_autonomous_reactive(goal, keep_halt=True)

            for i, step in enumerate(routine.steps):
                print(f"[planner]   {i:02d} [{step.action}] {step.description or step.action}")

            event_bus.emit("routine.planned", {
                "goal":        goal,
                "description": routine.description,
                "total_steps": len(routine.steps),
                "steps": [
                    {
                        "index":       i,
                        "action":      s.action,
                        "description": s.description or s.action,
                    }
                    for i, s in enumerate(routine.steps)
                ],
            })

            # Arize: LLM-judge the freshly drafted plan and annotate the Phoenix
            # plan span (plan_quality). Fire-and-forget so the judge never blocks
            # planning; the score shows up next to the trace in Phoenix.
            try:
                from services import phoenix_evals
                if phoenix_evals.available():
                    from telemetry.telemetry import _current_span_id
                    _sid = _current_span_id()
                    _steps = list(routine.steps)
                    threading.Thread(
                        target=lambda: phoenix_evals.score_plan(goal, _steps, span_id=_sid),
                        daemon=True,
                    ).start()
            except Exception as _pe:
                print(f"[phoenix-eval] plan dispatch non-fatal: {_pe}")

            resolved = ResolvedRoutine(
                routine_id=AUTONOMOUS_ROUTINE_ID,
                variables=extracted,
                confidence=1.0,
                matched_keywords=[],
            )

            saved_mode = self._mode
            self._mode = "LIVE"
            try:
                return self.execute(
                    resolved,
                    routine=routine,
                    mode_override="LIVE",
                    graph_key=task_key,
                    intent_text=goal,
                    keep_halt=True,
                )
            finally:
                self._mode = saved_mode

    def _execute_autonomous_reactive(self, goal: str, plan_hint: str = "",
                                      resume_ctx: Optional[SuspendedTask] = None,
                                      keep_halt: bool = False) -> ExecutionResult:
        """
        Reactive loop — Agent S plans each action from the full intent
        and current screenshot until DONE, FAIL, halt, or step budget exhausted.

        If resume_ctx is provided, the loop resumes from a previously suspended task
        with all context (chain_history, interventions, goal with steers) preserved.
        """
        if resume_ctx:
            # ── Resume from suspended state ───────────────────────────────────
            goal = resume_ctx.goal
            plan_hint = resume_ctx.plan_hint
            memory_hint = resume_ctx.memory_hint
            self._agent_s._chain_history = list(resume_ctx.chain_history)
            self._interventions = list(resume_ctx.interventions)
            self._active_graph = resume_ctx.graph
            graph = resume_ctx.graph
            task_key = resume_ctx.task_key
            variables = resume_ctx.variables
            run_id = resume_ctx.run_id
            started_at = time.time()
            max_steps = AUTONOMOUS_MAX_STEPS
            was_known = True
            self._halt_flag.clear()
            self.last_step_records = []
            self.last_trace_id = None
            self._last_run_sentry_captured = False
            # Do NOT call reset_autonomous() — preserve chain memory
            # Drain stale steers (the resume steer is already baked into goal)
            while not self._steer_queue.empty():
                try:
                    self._steer_queue.get_nowait()
                except queue.Empty:
                    break
            event_bus.emit("execution.resumed", {
                "run_id": run_id, "step_index": resume_ctx.step_index,
                "amended_goal": goal,
            })
            print(f"[autonomous] RESUMED from step {resume_ctx.step_index}: {goal[:80]}...")
        else:
            # ── Fresh start ───────────────────────────────────────────────────
            if not keep_halt:
                self._halt_flag.clear()
            self.last_step_records = []
            self.last_trace_id = None
            self._last_run_sentry_captured = False
            self._interventions = []
            self._agent_s.reset_autonomous()
            # Drain any stale steers from a previous task
            while not self._steer_queue.empty():
                try:
                    self._steer_queue.get_nowait()
                except queue.Empty:
                    break
            run_id = str(uuid.uuid4())[:8]
            started_at = time.time()
            max_steps = AUTONOMOUS_MAX_STEPS
            variables = {"GOAL": goal}

            # Per-goal memory graph
            task_key = self._autonomous_task_key(goal)
            graph = self._graphs.load(task_key, variables)
            self._active_graph = graph
            was_known = self._graphs.is_known(graph)
            memory_hint = ""
            if AUTONOMOUS_USE_MEMORY and graph.nodes:
                memory_hint = RoutinePlanner._memory_hint([n.label for n in graph.nodes])
                # Surface taught conditionals so the agent applies learned
                # corrections on re-runs (teaching loop for autonomous mode).
                taught_parts = []
                for n in graph.nodes:
                    for c in n.conditionals:
                        taught_parts.append(f"  • at '{n.label}': if {c.when} → {c.do}")
                if taught_parts:
                    memory_hint += (
                        "\n\nTAUGHT CORRECTIONS (apply these when relevant):\n"
                        + "\n".join(taught_parts)
                    )
                print(f"[autonomous] recalled {len(graph.nodes)} milestone(s) from memory "
                      f"(run #{graph.run_count})"
                      + (f", {len(taught_parts)} taught correction(s)" if taught_parts else ""))

        self._pending_override = ""
        self._limiter = policy_engine.RunLimiter()
        self._unchecked_ok = False
        event_bus.emit("execution.start", {
            "run_id":      run_id,
            "agent_id":    self._agent_id,
            "routine_id":  AUTONOMOUS_ROUTINE_ID,
            "mode":        "AUTONOMOUS",
            "total_steps": max_steps,
            "variables":   variables,
            "goal":        goal,
            "steps":       [],
        })
        rlog.request_started(run_id, goal, "AUTONOMOUS", True, AUTONOMOUS_ROUTINE_ID)
        event_bus.emit("task.graph.loaded", {
            "run_id":     run_id,
            "routine_id": task_key,
            "known":      was_known,
            "run_count":  graph.run_count,
            "node_count": len(graph.nodes),
        })

        steps_done = resume_ctx.steps_done if resume_ctx else 0
        error: Optional[str] = None
        status = "completed"
        # Restore pre-suspension steps on resume so the final trace is complete.
        executed: list[RoutineStep] = list(resume_ctx.executed) if resume_ctx else []
        monitor_step = RoutineStep(action="agent_s", description=goal)

        def suspend(step_index: int, **info) -> None:
            """Park the run with everything needed to resume it."""
            nonlocal status
            self._halt_flag.clear()
            self._suspended_task = SuspendedTask(
                run_id=run_id, task_key=task_key, goal=goal,
                plan_hint=plan_hint, memory_hint=memory_hint,
                step_index=step_index, variables=variables,
                executed=list(executed),
                chain_history=list(self._agent_s._chain_history),
                interventions=list(self._interventions),
                graph=graph, halted_at=time.time(),
                steps_done=steps_done,
            )
            status = "suspended"
            event_bus.emit("execution.suspended", {
                "run_id": run_id, "step_index": step_index,
                "goal": goal, "steps_completed": steps_done, **info,
            })
            self._audit(run_id, step_index, "halt", "suspended",
                        reason=info.get("reason", "halt_requested"))

        try:
            with self._telemetry.span("routine.execute", oi_kind="CHAIN") as span:
                self.last_trace_id = current_trace_id()
                span.set_attribute("routine.id", AUTONOMOUS_ROUTINE_ID)
                span.set_attribute("routine.mode", "AUTONOMOUS")
                span.set_attribute("routine.goal", goal)

                for i in range(max_steps):
                    # ── 1. Halt check → save SuspendedTask ────────────────────
                    if self._halt_flag.is_set():
                        suspend(i)
                        break

                    # ── 2. Drain steer queue (~0.1μs if empty) ────────────────
                    try:
                        while True:
                            steer_text, remember = self._steer_queue.get_nowait()
                            goal = f"{goal}\n\n[OPERATOR STEER]: {steer_text}"
                            self._agent_s._chain_history.append(
                                f">>> USER INTERVENED (IMPORTANT): {steer_text}"
                            )
                            event_bus.emit("execution.steered", {
                                "run_id": run_id, "step_index": i, "steer": steer_text,
                            })
                            flag = "save_as_rule" if remember else "one_off"
                            # Build a descriptive scenario for the teaching loop.
                            # Use last reasoning if available so the conditional
                            # clause captures WHEN this steer is relevant.
                            last_ctx = (self._agent_s.last_reasoning or "").strip()
                            scenario = (f"while: {last_ctx[:120]}" if last_ctx
                                        else f"at step {i} of task")
                            self._interventions.append(InterventionEvent(
                                step_index=i, trigger="steer", decision="override",
                                instruction=steer_text, flag=flag,
                                node_key="", scenario=scenario, ts=time.time(),
                            ))
                    except queue.Empty:
                        pass

                    verdict = self._check_monitor(monitor_step, i, run_id, AUTONOMOUS_ROUTINE_ID)
                    if verdict == "halt":
                        suspend(i, reason="monitor_halt")
                        break
                    if self._pending_override:
                        # "Continue, but do this instead" — the agent must hear it.
                        goal = f"{goal}\n\n[OPERATOR STEER]: {self._pending_override}"
                        self._pending_override = ""

                    step_t0 = time.time()
                    event_bus.emit("step.start", {
                        "run_id":      run_id,
                        "index":       i,
                        "action":      "agent_s",
                        "description": goal,
                        "total":       max_steps,
                    })
                    event_bus.emit("step.agent_s_thinking", {
                        "run_id": run_id, "index": i, "description": goal,
                    })

                    apps, tools = None, None
                    with self._telemetry.span("agent_s.plan", oi_kind="LLM") as plan_span:
                        result = self._agent_s.predict_autonomous(
                            goal, i, memory_hint, plan_hint=plan_hint)
                        apps, tools = summarize_agent_code(result.code)
                        apply_llm_plan_span(
                            plan_span,
                            instruction=goal,
                            response=result.raw or "",
                            outcome=result.outcome,
                            model=AGENT_S_MODEL,
                            provider=AGENT_S_ENGINE_TYPE,
                            code=result.code,
                            apps=apps or None,
                            tools=tools or None,
                        )

                    # A stop that arrived while the model was thinking: drop the plan.
                    if self._halt_flag.is_set():
                        event_bus.emit("step.complete", {
                            "run_id": run_id, "index": i, "status": "halted",
                            "duration_ms": int((time.time() - step_t0) * 1000),
                            "deviation": "plan_discarded_halt",
                        })
                        suspend(i)
                        break

                    # ── 3. Post-predict steer check: discard stale plan ───────
                    if not self._steer_queue.empty():
                        try:
                            while True:
                                steer_text, remember = self._steer_queue.get_nowait()
                                goal = f"{goal}\n\n[OPERATOR STEER]: {steer_text}"
                                self._agent_s._chain_history.append(
                                    f">>> USER INTERVENED (IMPORTANT): {steer_text}"
                                )
                                event_bus.emit("execution.steered", {
                                    "run_id": run_id, "step_index": i, "steer": steer_text,
                                })
                                flag = "save_as_rule" if remember else "one_off"
                                # Capture the agent's current reasoning for a
                                # richer scenario in the teaching conditional.
                                last_ctx = (self._agent_s.last_reasoning or "").strip()
                                scenario = (f"while: {last_ctx[:120]}" if last_ctx
                                            else f"at step {i} of task")
                                self._interventions.append(InterventionEvent(
                                    step_index=i, trigger="steer", decision="override",
                                    instruction=steer_text, flag=flag,
                                    node_key="", scenario=scenario, ts=time.time(),
                                ))
                        except queue.Empty:
                            pass
                        # Close the step.start that was already emitted for this index
                        dur_ms = int((time.time() - step_t0) * 1000)
                        event_bus.emit("step.complete", {
                            "run_id": run_id, "index": i, "status": "completed",
                            "duration_ms": dur_ms, "deviation": "plan_discarded_steer",
                        })
                        # Steer arrived during API call — plan is stale, re-predict
                        continue
                    rlog.agent_turn(run_id, i, self._agent_s.last_reasoning,
                                    result.code or "", result.outcome)
                    # Surface this agent's per-step reasoning on stdout.
                    event_bus.emit("agent.reasoning", {
                        "run_id":    run_id,
                        "agent_id":  getattr(self, "agent_id", "") or "local",
                        "turn":      i,
                        "status":    result.outcome,
                        "reasoning": self._agent_s.last_reasoning or "",
                        "ops":       list(apps or []),
                    })
                    # Session-replay frame: what the agent SAW + decided this turn.
                    # Attached to any Sentry issue if this run later fails.
                    session_replay.record(
                        run_id,
                        step_index=i,
                        kind=result.outcome or "turn",
                        label=goal,
                        reasoning=self._agent_s.last_reasoning,
                        coords=_first_click_coords(result.code),
                        code=result.code,
                        screenshot_png=self._agent_s.last_screenshot,
                        status="error" if result.outcome == "fail" else "ok",
                    )
                    step_status = "completed"
                    step_error: Optional[str] = None

                    if result.outcome == "done":
                        rlog.note(run_id, f"Agent S reports DONE after {steps_done} actions")
                        steps_done += 1
                        dur_ms = int((time.time() - step_t0) * 1000)
                        self.last_step_records.append(StepRecord(
                            index=i, action="agent_s", target=None,
                            status="completed", started_at=step_t0, duration_ms=dur_ms,
                        ))
                        event_bus.emit("step.complete", {
                            "run_id": run_id, "index": i, "status": "completed", "duration_ms": dur_ms,
                        })
                        break

                    if result.outcome == "fail":
                        error = result.raw or "Agent S reported failure"
                        dur_ms = int((time.time() - step_t0) * 1000)
                        self.last_step_records.append(StepRecord(
                            index=i, action="agent_s", target=None,
                            status="failed", started_at=step_t0, duration_ms=dur_ms, error=error,
                        ))
                        event_bus.emit("step.error", {
                            "run_id": run_id, "index": i, "error": error,
                        })
                        # Save suspended task on fail — operator can steer past the failure
                        suspend(i, reason="agent_reported_fail", error=error)
                        break

                    if result.outcome == "help":
                        help_msg = result.raw or "Agent needs human assistance"
                        dur_ms = int((time.time() - step_t0) * 1000)
                        self.last_step_records.append(StepRecord(
                            index=i, action="agent_s", target=None,
                            status="blocked", started_at=step_t0, duration_ms=dur_ms,
                            error=help_msg,
                        ))
                        event_bus.emit("step.complete", {
                            "run_id": run_id, "index": i,
                            "status": "blocked", "duration_ms": dur_ms,
                            "deviation": "help_requested",
                        })
                        event_bus.emit("step.help_requested", {
                            "run_id": run_id, "index": i, "help_message": help_msg,
                        })
                        suspend(i, reason="agent_requested_help", help_message=help_msg)
                        break

                    if result.outcome == "wait":
                        dur_ms = int((time.time() - step_t0) * 1000)
                        self.last_step_records.append(StepRecord(
                            index=i, action="agent_s", target=None,
                            status="completed", started_at=step_t0, duration_ms=dur_ms,
                            deviation="wait",
                        ))
                        event_bus.emit("step.complete", {
                            "run_id": run_id, "index": i, "status": "completed",
                            "duration_ms": dur_ms, "deviation": "wait",
                        })
                        continue

                    if result.outcome != "action" or not result.code:
                        status = "failed"
                        error = "Agent S unavailable or returned no actionable code"
                        step_status = "failed"
                        step_error = error
                        dur_ms = int((time.time() - step_t0) * 1000)
                        self.last_step_records.append(StepRecord(
                            index=i, action="agent_s", target=None,
                            status="failed", started_at=step_t0, duration_ms=dur_ms, error=error,
                        ))
                        event_bus.emit("step.error", {
                            "run_id": run_id, "index": i, "error": error,
                        })
                        break

                    over = self._limiter.exceeded()
                    if over:
                        error = f"Containment: {over.message}"
                        print(f"[containment] {error}")
                        suspend(i, reason=over.reason, error=error)
                        break

                    with self._telemetry.span("action.agent_s", oi_kind="TOOL") as s:
                        s.set_attribute("action.type", "agent_s")
                        s.set_attribute("action.index", i)
                        s.set_attribute("action.agent_s", True)
                        act_status = "ok"
                        try:
                            act_t0 = time.time()
                            self._exec_agent_code(result.code)
                            steps_done += 1
                            self._audit_code(run_id, i, result.code, "completed", act_t0)
                        except RefusedCode as exc:
                            # Nothing ran. Say why, so the next turn can do it differently.
                            print(f"[engine] step {i}: {exc}")
                            self._audit_code(run_id, i, result.code, "refused", act_t0, str(exc))
                            self._agent_s._chain_history.append(
                                f">>> {_refusal_note(str(exc))}")
                            event_bus.emit("step.complete", {
                                "run_id": run_id, "index": i, "status": "blocked",
                                "duration_ms": int((time.time() - step_t0) * 1000),
                                "deviation": "code_refused",
                            })
                            continue
                        except Exception as exc:
                            # A halt (orchestrator) cancels this agent's queued
                            # surface lease, which surfaces here while we were
                            # waiting to actuate. That is a clean abort, not a
                            # failure — don't mark it failed or page Sentry.
                            if self._halt_flag.is_set():
                                status = "aborted"
                                dur_ms = int((time.time() - step_t0) * 1000)
                                self.last_step_records.append(StepRecord(
                                    index=i, action="agent_s", target=None,
                                    status="aborted", started_at=step_t0,
                                    duration_ms=dur_ms,
                                ))
                                self._halted(run_id, i, "halt_requested")
                                apply_tool_act_span(
                                    s, goal=goal, code=result.code,
                                    apps=apps or None, tools=tools or None,
                                    status="aborted",
                                    intent=self._agent_s.last_reasoning,
                                )
                                break
                            act_status = "error"
                            step_status = "failed"
                            step_error = str(exc)
                            error = step_error
                            status = "failed"
                            print(f"[engine] autonomous step {i} failed: {step_error}")
                            self._audit_code(run_id, i, result.code, "failed", act_t0, step_error)
                            sentry_capture(exc, tags={
                                "routine_id": AUTONOMOUS_ROUTINE_ID,
                                "mode": "AUTONOMOUS",
                                "action": "agent_s",
                                "step_index": i,
                            }, context={
                                "run_id": run_id,
                                "goal": goal,
                                "step_index": i,
                                "code": redact_code(result.code),
                                "variables": redact_variables(variables),
                            })
                            self._last_run_sentry_captured = True
                            s.set_attribute("error.message", step_error)
                            event_bus.emit("step.error", {
                                "run_id": run_id, "index": i, "error": step_error,
                            })
                            apply_tool_act_span(
                                s, goal=goal, code=result.code,
                                apps=apps or None, tools=tools or None, status=act_status,
                                intent=self._agent_s.last_reasoning,
                            )
                            break
                        apply_tool_act_span(
                            s, goal=goal, code=result.code,
                            apps=apps or None, tools=tools or None, status=act_status,
                            intent=self._agent_s.last_reasoning,
                        )

                    dur_ms = int((time.time() - step_t0) * 1000)
                    rlog.step_result(run_id, i, step_status, dur_ms, step_error or "")
                    # Record what this turn did as one trace step; the coalescer
                    # LLM-segments the whole trace into milestones + edges at the end
                    # (same scheme as the planned path — no per-step node dump).
                    executed.append(RoutineStep(
                        action="agent_s",
                        description=self._agent_s.last_reasoning or "action",
                    ))
                    self.last_step_records.append(StepRecord(
                        index=i, action="agent_s", target=None,
                        status=step_status, started_at=step_t0, duration_ms=dur_ms, error=step_error,
                    ))
                    event_bus.emit("step.complete", {
                        "run_id": run_id, "index": i, "status": step_status, "duration_ms": dur_ms,
                    })

                else:
                    status = "failed"
                    error = f"Step budget exhausted ({max_steps} steps)"
                    rlog.note(run_id, error)

                chain_out = f"status={status}, steps={steps_done}"
                if error:
                    chain_out += f", error={error}"
                apply_chain_span(span, input_text=goal, output_text=chain_out)
        except KeyboardInterrupt:
            # Ctrl-C → treat as a graceful abort: fall through to record/emit/persist
            # below so the run still shows on the frontend with what it did.
            status = "aborted"
            error = "interrupted by user (Ctrl-C)"
            self._halted(run_id, steps_done, "keyboard_interrupt")
            rlog.note(run_id, "interrupted by user (Ctrl-C)")

        ended_at = time.time()
        # Trail = planned steps + what the agent actually SAW each turn. The
        # observations carry the answer for a question-type goal (e.g. the weather
        # value), so run_summary can report it instead of a bare "Completed.".
        obs_trail = [f"read: {o}" for o in self._agent_s.observation_trail()]
        response = summarize_run(
            goal, status,
            [s.description for s in executed] + obs_trail,
            error=error or "")
        result = ExecutionResult(
            routine_id=AUTONOMOUS_ROUTINE_ID,
            status=status,
            steps_completed=steps_done,
            error=error,
            duration_ms=int((ended_at - started_at) * 1000),
            variables=variables,
            started_at=started_at,
            ended_at=ended_at,
            run_id=run_id,
            response=response,
        )
        event_bus.emit("execution.complete", {
            "run_id":          run_id,
            "status":          status,
            "steps_completed": steps_done,
            "duration_ms":     result.duration_ms,
            "response":        response,
        })

        # Hand the executed trace to the coalescer (COLD PATH): it LLM-segments into
        # milestones + edges and persists under task_key — the same per-goal memory
        # graph the planner consulted. Runs async; survives interrupt via the journal.
        # SKIP on suspension — the trace is incomplete. It will be submitted when the
        # task completes (after resume) or is discarded (new_task clears suspended).
        if status != "suspended":
            deviations = [
                {"step_index": r.index, "reason": r.deviation}
                for r in self.last_step_records if r.deviation
            ]
            submit_trace(RunTrace(
                run_id=run_id,
                routine_id=task_key,
                variables=variables,
                status=status,
                started_at=started_at,
                ended_at=ended_at,
                executed=executed,
                interventions=list(self._interventions),
                deviations=deviations,
                intent_text=goal,
            ))
        self._active_graph = None

        rlog.request_finished(run_id, status, steps_done, result.duration_ms,
                              [s.description for s in executed])
        return result

    @staticmethod
    def _autonomous_task_key(goal: str) -> str:
        # Key the graph by the GENERAL workflow, not the specific goal: "write a
        # gmail message about meteorology" -> "write a gmail message". Every run
        # of that kind of task then reinforces/branches ONE graph instead of
        # spawning a fresh one per topic. The topic stays per-run payload (node
        # values + the graph's intents provenance). Never raises.
        try:
            general = generalize_goal(goal)
        except Exception as e:
            print(f"[autonomous] goal generalization failed ({e}); using raw goal")
            general = goal
        slug = "".join(c if c.isalnum() else "_" for c in (general or "").lower()).strip("_")
        return "AUTONOMOUS::" + (slug[:48] or "goal")

    def execute(
        self,
        resolved: ResolvedRoutine,
        *,
        routine: RoutineDefinition | None = None,
        mode_override: str | None = None,
        graph_key: str | None = None,
        intent_text: str = "",
        keep_halt: bool = False,
    ) -> ExecutionResult:
        if not keep_halt:
            self._halt_flag.clear()
        self.last_step_records = []
        self.last_trace_id = None
        self._last_run_sentry_captured = False
        self._interventions = []
        self._pending_override = ""
        self._limiter = policy_engine.RunLimiter()
        self._unchecked_ok = False
        self._armoriq_denial = None   # set when ArmorIQ refuses the plan's intent
        self._armoriq_token = None    # signed intent token when authorized
        # Fresh Agent S trajectory per run — its reflection/trajectory state is
        # per-task and must not leak across runs.
        self._agent_s.reset()
        run_id     = str(uuid.uuid4())[:8]
        started_at = time.time()

        if mode_override:
            self._mode = mode_override.upper()
        elif _cfg._runtime_mode:
            self._mode = _cfg._runtime_mode.upper()

        routine   = routine if routine is not None else get_routine(resolved.routine_id)
        variables = resolved.variables
        self._run_variables = variables

        # The graph this run reads/writes. Defaults to the routine id, but an
        # autonomous goal passes a per-goal key so each distinct goal keeps its
        # own memory graph (instead of all autonomous runs sharing one).
        gkey = graph_key or resolved.routine_id

        # ── Load this task's persistent graph as a reference ────────────────────
        # The graph is coarse (milestones, not clicks). On a repeat run it tells us
        # (and Agent S) what's already been done; new milestones get appended below.
        graph = self._graphs.load(gkey, variables)
        self._active_graph = graph
        was_known   = self._graphs.is_known(graph)
        prior_keys  = {n.key for n in graph.nodes}
        prior_by_key = {n.key: n for n in graph.nodes}

        # Collapse this run's planned steps into milestones for the recall overlay
        # and Agent S reference. (Executed milestones are re-derived & saved at the end.)
        planned_ms, step_to_ms = summarize(routine.steps, variables)
        self._step_ms = {}
        for idx, mi in step_to_ms.items():
            m = planned_ms[mi]
            key = milestone_key(m["kind"], m["value"], m["label"])
            prior = prior_by_key.get(key)
            self._step_ms[idx] = {
                "key":        key,
                "label":      m["label"],
                "times_seen": prior.times_seen if prior else 0,
            }

        event_bus.emit("execution.start", {
            "run_id":      run_id,
            "agent_id":    self._agent_id,
            "routine_id":  resolved.routine_id,
            "goal":        intent_text,
            "mode":        self._mode,
            "total_steps": len(routine.steps),
            "variables":   variables,
            "steps": [
                {
                    "index":       i,
                    "action":      s.action,
                    "description": s.description or s.action,
                    "high_stakes": i in routine.high_stakes_steps,
                }
                for i, s in enumerate(routine.steps)
            ],
        })

        # ── ArmorIQ intent authorization (boundary, before any action) ──────────
        # Capture the plan and request a signed intent token gated by containment.
        # A denial trips the halt flag so the run aborts at the first boundary
        # check below (never mid-click); the token is recorded as cryptographic
        # proof of authorized intent. Fully no-op when ArmorIQ is off.
        if FEATURES["armoriq"]:
            try:
                from services import armoriq_guard
                auth = armoriq_guard.authorize_run(resolved.routine_id, routine.steps, variables)
                if auth is not None and auth["authorized"]:
                    self._armoriq_token = auth.get("token")
                    event_bus.emit("armoriq.authorized", {
                        "run_id": run_id, "plan_hash": auth.get("plan_hash"),
                        "reason": auth.get("reason"),
                    })
                elif auth is not None:
                    self._armoriq_denial = auth.get("reason") or "ArmorIQ denied the plan"
                    self._halt_flag.set()
                    event_bus.emit("armoriq.denied", {
                        "run_id": run_id, "reason": self._armoriq_denial,
                    })
            except Exception as e:
                print(f"[armoriq] gate skipped (non-fatal): {e}")

        # Tell the dashboard, per fine step, which milestone it belongs to and whether
        # that milestone is already in the graph (recalled) or new this run.
        loaded_steps = []
        for i, s in enumerate(routine.steps):
            m = planned_ms[step_to_ms[i]]
            key = milestone_key(m["kind"], m["value"], m["label"])
            loaded_steps.append({
                "index":          i,
                "milestone":      m["label"],
                "milestone_known": key in prior_keys,
                "times_seen":     getattr(prior_by_key.get(key), "times_seen", 0),
            })
        event_bus.emit("task.graph.loaded", {
            "run_id":     run_id,
            # The graph is stored under gkey (per-goal for autonomous runs); emit
            # that so the dashboard fetches the same graph the run reads/writes.
            "routine_id": gkey,
            "known":      was_known,
            "run_count":  graph.run_count,
            "node_count": len(graph.nodes),
            "milestones": [
                {"label": m["label"], "kind": m["kind"],
                 "known": milestone_key(m["kind"], m["value"], m["label"]) in prior_keys}
                for m in planned_ms
            ],
            "steps": loaded_steps,
        })

        steps_done = 0
        executed: list[RoutineStep] = []   # actually-performed steps → milestones at end
        error: Optional[str] = None
        status = "completed"

        # Dynamically extend monitored steps with evolution-flagged risky ones,
        # plus steps Phoenix evals have promoted (the judge repeatedly called them
        # genuine risks) — Arize data deciding which steps get human oversight.
        dynamic_risky: set[int] = set()
        if self._evolution:
            try:
                dynamic_risky = self._evolution.risky_steps(
                    resolved.routine_id, len(routine.steps)
                )
            except Exception:
                pass
        eval_promoted: set[int] = set()
        try:
            from services import phoenix_evals
            eval_promoted = phoenix_evals.promoted_steps(resolved.routine_id)
        except Exception:
            pass
        monitored = set(routine.high_stakes_steps) | dynamic_risky | eval_promoted
        monitored |= {i for i, s in enumerate(routine.steps) if s.monitor_trigger}
        # Nobody reviewed a plan the model just drafted, so every step that acts is
        # checked, as every turn of the reactive loop is.
        if resolved.routine_id == AUTONOMOUS_ROUTINE_ID:
            monitored |= {i for i, s in enumerate(routine.steps) if s.action != "wait"}

        try:
            with self._telemetry.span("routine.execute", oi_kind="CHAIN") as span:
                self.last_trace_id = current_trace_id()
                from telemetry.telemetry import _current_span_id
                self._last_execute_span_id = _current_span_id()
                span.set_attribute("routine.id",   resolved.routine_id)
                span.set_attribute("routine.mode", self._mode)
                for k, v in redact_variables(variables).items():
                    span.set_attribute(f"routine.variable.{k}", v)

                for i, step in enumerate(routine.steps):
                    # ── halt check (boundary, never mid-click) ──────────────────
                    if self._halt_flag.is_set():
                        status = "aborted"
                        if self._armoriq_denial:
                            error = self._armoriq_denial
                        self._halted(run_id, i, "armoriq_denied" if self._armoriq_denial else "halt_requested")
                        break

                    # ── containment: steps per run, actions per minute ───────────
                    over = self._limiter.exceeded()
                    if over:
                        status = "aborted"
                        error = f"Containment: {over.message}"
                        print(f"[containment] {error}")
                        self._halted(run_id, i, over.reason)
                        break

                    # ── monitor check at high-stakes + dynamically risky boundaries ─
                    if i in monitored:
                        verdict = self._check_monitor(
                            step, i, run_id, resolved.routine_id
                        )
                        if verdict == "halt":
                            status = "aborted"
                            self._halted(run_id, i, "monitor_halt")
                            if self._evolution:
                                try:
                                    self._evolution.record_step(resolved.routine_id, StepRecord(
                                        index=i, action=step.action, target=step.target,
                                        status="halted", started_at=time.time(), duration_ms=0))
                                except Exception:
                                    pass
                            break

                    step_t0 = time.time()

                    def record_step(rec_status, dur, err=None, dev=None) -> None:
                        """Everything that must remember how this step ended."""
                        record = StepRecord(
                            index=i, action=step.action, target=step.target,
                            status=rec_status, started_at=step_t0,
                            duration_ms=dur, error=err, deviation=dev,
                        )
                        self.last_step_records.append(record)
                        self._audit(run_id, i, step.action, rec_status, step_t0, dur,
                                    target=step.target, deviation=dev, error=err)
                        if self._evolution:
                            try:
                                self._evolution.record_step(resolved.routine_id, record)
                            except Exception:
                                pass

                    event_bus.emit("step.start", {
                        "run_id":      run_id,
                        "index":       i,
                        "action":      step.action,
                        "target":      step.target,
                        "description": step.description or step.action,
                        "total":       len(routine.steps),
                    })

                    # In LIVE mode, ask Agent S to plan the action (returns executable code)
                    defined_step = step
                    if self._mode == "LIVE" and self._agent_s.available:
                        event_bus.emit("step.agent_s_thinking", {
                            "run_id": run_id, "index": i,
                            "description": step.description or step.action,
                        })
                    agent_code, step_instruction = self._live_execute(defined_step, i, routine)

                    # Session-replay frame: what the agent SAW + planned for this step.
                    # Rides along on any Sentry issue if this run later fails.
                    session_replay.record(
                        run_id,
                        step_index=i,
                        kind=step.action,
                        label=step.description or step.action,
                        reasoning=self._agent_s.last_reasoning,
                        target=step.target,
                        coords=_first_click_coords(agent_code),
                        code=agent_code,
                        screenshot_png=self._agent_s.last_screenshot,
                    )

                    # Deviation detection: compare code action type vs defined step
                    deviation_desc: Optional[str] = (
                        self._detect_code_deviation(defined_step, agent_code)
                        if agent_code else None
                    )
                    if deviation_desc:
                        event_bus.emit("step.deviation", {
                            "run_id":     run_id,
                            "step_index": i,
                            "expected":   defined_step.action,
                            "actual":     "agent_s",
                            "reason":     deviation_desc,
                        })

                    # Interruptability: a halt requested DURING planning (the slow LLM
                    # step) takes effect here — before any actuation — so a spoken/clicked
                    # "stop" never lands a click it could have prevented. Planning is done
                    # and nothing has actuated yet, so this is still a safe boundary.
                    if self._halt_flag.is_set():
                        status = "aborted"
                        self._halted(run_id, i, "halt_requested")
                        break

                    step_status = "completed"
                    step_error: Optional[str] = None

                    span_name = "action.agent_s" if agent_code else f"action.{step.action}"
                    with self._telemetry.span(
                        span_name, oi_kind="TOOL" if agent_code else "CHAIN",
                    ) as s:
                        s.set_attribute("action.type",    "agent_s" if agent_code else step.action)
                        s.set_attribute("action.index",   i)
                        s.set_attribute("action.agent_s", bool(agent_code))
                        if step.target:
                            s.set_attribute("action.target", step.target)
                        act_status = "ok"
                        try:
                            if agent_code:
                                try:
                                    self._exec_agent_code(agent_code)
                                except AccessibilityDenied:
                                    # Permission, not a code error — falling back to the
                                    # defined step would also silently no-op. Propagate so
                                    # the run fails loudly and is captured to Sentry.
                                    raise
                                except Exception as agent_exc:
                                    # Agent S code failed to execute — fall back to the
                                    # deterministic defined step rather than aborting the run.
                                    print(f"[agent_s] exec failed (falling back to defined step): {agent_exc}")
                                    deviation_desc = (
                                        (deviation_desc or "agent_s") + " → fell back to defined step"
                                    )
                                    event_bus.emit("step.fallback", {
                                        "run_id": run_id, "index": i, "reason": str(agent_exc),
                                    })
                                    self._dispatch(step, variables)
                            else:
                                self._dispatch(step, variables)
                            steps_done += 1
                            executed.append(step)
                        except Exception as exc:
                            act_status = "error"
                            step_status = "failed"
                            step_error  = str(exc)
                            error       = step_error
                            status      = "failed"
                            print(f"[engine] step {i} failed: {step_error}")
                            record_step("failed", int((time.time() - step_t0) * 1000),
                                        step_error, deviation_desc)
                            sentry_capture(exc, tags={
                                "routine_id": resolved.routine_id,
                                "mode": self._mode,
                                "action": step.action,
                                "step_index": i,
                            }, context={
                                "run_id": run_id,
                                "step_index": i,
                                "step_description": step.description or step.action,
                                "instruction": step_instruction,
                                "variables": redact_variables(variables),
                            })
                            self._last_run_sentry_captured = True
                            s.set_attribute("error.message", step_error)
                            event_bus.emit("step.error", {
                                "run_id": run_id, "index": i, "error": step_error
                            })
                            if agent_code:
                                apps, tools = summarize_agent_code(agent_code)
                                apply_tool_act_span(
                                    s, goal=step_instruction, code=agent_code,
                                    apps=apps or None, tools=tools or None, status=act_status,
                                    intent=step_instruction,
                                )
                            else:
                                apply_chain_span(
                                    s,
                                    input_text=step_instruction,
                                    output_text=f"{step.action} → {step_status}",
                                )
                            break
                        if agent_code:
                            apps, tools = summarize_agent_code(agent_code)
                            apply_tool_act_span(
                                s, goal=step_instruction, code=agent_code,
                                apps=apps or None, tools=tools or None, status=act_status,
                                intent=step_instruction,
                            )
                        else:
                            apply_chain_span(
                                s,
                                input_text=step_instruction,
                                output_text=f"{step.action} → {step_status}",
                            )

                    dur_ms = int((time.time() - step_t0) * 1000)

                    # Timing deviation: step took >3× the historical average (≥2 s)
                    if self._evolution and deviation_desc is None:
                        try:
                            hist = self._evolution.get_stats(resolved.routine_id, i)
                            avg = hist.avg_duration_ms
                            if avg > 0 and dur_ms > avg * 3 and dur_ms > 2000:
                                timing_dev = f"timing: {dur_ms}ms vs avg {avg}ms"
                                deviation_desc = timing_dev
                                event_bus.emit("step.deviation", {
                                    "run_id": run_id, "step_index": i,
                                    "reason": timing_dev, "type": "timing",
                                })
                        except Exception:
                            pass

                    record_step(step_status, dur_ms, step_error, deviation_desc)

                    event_bus.emit("step.complete", {
                        "run_id":     run_id,
                        "index":      i,
                        "status":     step_status,
                        "duration_ms": dur_ms,
                        "deviation":  deviation_desc,
                    })

                chain_in = routine.description
                if variables:
                    chain_in += "\n" + str(redact_variables(variables))
                chain_out = f"status={status}, steps={steps_done}/{len(routine.steps)}"
                if error:
                    chain_out += f", error={error}"
                apply_chain_span(span, input_text=chain_in, output_text=chain_out)
        except KeyboardInterrupt:
            # Ctrl-C → graceful abort: fall through to record/emit/persist below so
            # the run still appears on the frontend with what it managed to do.
            status = "aborted"
            error = "interrupted by user (Ctrl-C)"
            self._halted(run_id, steps_done, "keyboard_interrupt")

        ended_at = time.time()
        response = summarize_run(
            intent_text or resolved.routine_id, status,
            [s.description for s in executed], error=error or "")
        result = ExecutionResult(
            routine_id=resolved.routine_id,
            status=status,
            steps_completed=steps_done,
            error=error,
            duration_ms=int((ended_at - started_at) * 1000),
            variables=variables,
            started_at=started_at,
            ended_at=ended_at,
            run_id=run_id,
            response=response,
        )
        event_bus.emit("execution.complete", {
            "run_id":          run_id,
            "status":          status,
            "steps_completed": steps_done,
            "duration_ms":     result.duration_ms,
            "response":        response,
        })

        # Arize: LLM-judge the ACTUAL executed trajectory against the generated
        # plan (plan_adherence) and annotate the Phoenix routine.execute span.
        # Fire-and-forget so the judge never blocks the run.
        try:
            from services import phoenix_evals
            if phoenix_evals.available():
                _plan = list(routine.steps)
                _exec = list(self.last_step_records)
                _sid = getattr(self, "_last_execute_span_id", None)
                _goal = intent_text or resolved.routine_id
                _rid = resolved.routine_id
                threading.Thread(
                    target=lambda: phoenix_evals.score_execution(
                        _goal, _plan, _exec, span_id=_sid, routine_id=_rid),
                    daemon=True,
                ).start()
        except Exception as _pe:
            print(f"[phoenix-eval] execution dispatch non-fatal: {_pe}")

        # ── Hand the trace to the async coalescer (COLD PATH) ───────────────────
        # Crystallization (LLM milestone segmentation, graph merge, edge reconciliation)
        # runs OFF this thread so it never slows execution. The run is already finished
        # here, so we just journal the trace (cheap, durable) + enqueue, then return.
        deviations = [
            {"step_index": r.index, "reason": r.deviation}
            for r in self.last_step_records if r.deviation
        ]
        submit_trace(RunTrace(
            run_id=run_id,
            routine_id=gkey,
            variables=variables,
            status=status,
            started_at=started_at,
            ended_at=ended_at,
            executed=executed,
            interventions=list(self._interventions),
            deviations=deviations,
            intent_text=intent_text,
        ))
        self._active_graph = None
        self._step_ms = {}
        return result

    # ── workflow dispatch (phase 4/5): traverse a saved Workflow ─────────────
    def execute_workflow(
        self,
        workflow,
        goal: str = "",
        params: Optional[dict] = None,
        profile: Optional[dict] = None,
    ) -> ExecutionResult:
        """Execute a dispatched Workflow by running it **through the pre-existing
        agentic loop** (design §0.1) — NOT a separate per-milestone executor. The
        workflow supplies background intent (current milestone + next + conditionals);
        Agent S plans a batch of UI actions and self-routes in the SAME reply
        (single-message advance, §0.2). The click path stays sacred — actuation goes
        through the same restricted exec helper. Tracing/teaching are side-channel."""
        from engine import workflow_control

        self._halt_flag.clear()
        self._agent_s.reset()
        # Reset per-run tracing state so post-run bookkeeping (telemetry.record /
        # memory.store via _after_run) never persists step records left over from
        # a prior routine/autonomous execution. Mirrors execute().
        self.last_step_records = []
        self.last_trace_id = None
        self._last_run_sentry_captured = False
        self._interventions = []
        run_id = str(uuid.uuid4())[:8]
        started_at = time.time()

        # Parent span so Arize Phoenix traces THROUGH the workflow: each milestone's
        # workflow.node span nests under this workflow.execute span.
        with self._telemetry.span("workflow.execute") as _wspan:
            self.last_trace_id = current_trace_id()
            _wspan.set_attribute("workflow.id", workflow.id)
            _wspan.set_attribute("workflow.name", workflow.name or "")
            _wspan.set_attribute("workflow.goal", goal)
            wf_run = self._run_workflow_agentic(
                workflow, goal=goal, params=params, profile=profile, run_id=run_id)
            _wspan.set_attribute("workflow.status", wf_run.status)
            _wspan.set_attribute("workflow.steps", len(wf_run.path))

        # Teaching loop — bake any `remember`-flagged human steers into the
        # workflow so the branch/procedure is automatic next run, then persist the
        # bumped version. one_off steers are journal-only (never baked).
        try:
            applied = workflow_control.bake(workflow, wf_run.interventions, run_id)
            if applied:
                decision = workflow_control.await_finalize(workflow, applied)
                outcome = workflow_control.persist_baked(workflow, applied, decision)
                event_bus.emit("workflow.baked", {
                    "workflow_id": workflow.id, "version": workflow.version,
                    "ops": applied, **outcome,
                })
        except Exception as exc:  # noqa: BLE001
            print(f"[execute_workflow] bake failed (non-fatal): {exc}")

        ended_at = time.time()

        # Detect agent-initiated help in workflow runs: the inner loop marks
        # blocked_on with a "__HELP__:" prefix so we can suspend instead of abort.
        is_help = (wf_run.blocked_on or "").startswith("__HELP__:")
        help_msg = ""
        if is_help:
            help_msg = wf_run.blocked_on[len("__HELP__:"):]
            self._suspended_task = SuspendedTask(
                run_id=run_id, task_key=workflow.id, goal=goal or workflow.name,
                plan_hint="", memory_hint="",
                step_index=len(wf_run.path),
                variables=params or {},
                executed=[], chain_history=list(self._agent_s._chain_history),
                interventions=list(self._interventions),
                graph=self._active_graph, halted_at=time.time(),
                steps_done=len(wf_run.path),
            )
            event_bus.emit("execution.suspended", {
                "run_id": run_id, "step_index": len(wf_run.path),
                "goal": goal or workflow.name,
                "reason": "agent_requested_help",
                "help_message": help_msg,
            })

        status_map = {"completed": "completed", "blocked": "aborted"}
        if is_help:
            status = "suspended"
        else:
            status = status_map.get(wf_run.status, "aborted")

        display_error = help_msg if is_help else (wf_run.blocked_on or "")
        response = summarize_run(
            goal or workflow.name, status, [r.label for r in wf_run.path],
            error=display_error if status != "completed" else "")
        result = ExecutionResult(
            routine_id=workflow.id,
            status=status,
            steps_completed=len(wf_run.path),
            error=display_error if status != "completed" else None,
            duration_ms=int((ended_at - started_at) * 1000),
            variables=params or {},
            started_at=started_at,
            ended_at=ended_at,
            run_id=run_id,
            response=response,
        )
        # Surface the response on the frontend. Workflow runs drive the live view
        # via workflow.* events (not execution.*), so this trailing
        # execution.complete is what carries the response to the UI — consistent
        # with the autonomous/routine paths. Reuses the computed response (no 2nd
        # LLM call); the live graph is already finalized by workflow.done.
        event_bus.emit("execution.complete", {
            "run_id":          run_id,
            "status":          status,
            "steps_completed": len(wf_run.path),
            "duration_ms":     result.duration_ms,
            "response":        response,
        })
        return result

    def _run_workflow_agentic(self, workflow, goal="", params=None, profile=None, run_id=""):
        """Walk a dispatched workflow's milestone graph **through the batched agentic
        loop** (design §0). For each milestone the agent is handed the milestone
        instruction + the next milestone + the outgoing edges/conditionals as
        background intent, then in ONE call plans a batch of UI actions AND returns
        the milestone to advance to ("SAME" to stay) — no extra routing round-trip.

        Reuses the workflow's data helpers (`options_for`, `WS`, `WorkerTurn`) and the
        Control Hub gate / `InterventionEvent` so observability + teaching are
        unchanged; emits the same `workflow.*` event stream the executor did so the
        live trace graph and tests keep working. Returns a `WorkflowRun`."""
        from engine.workflow_executor import (
            WorkflowRun, WorkflowStepRecord, WorkerTurn, options_for, WorkflowExecutor,
        )
        from engine import workflow_store as WS
        from engine import workflow_control

        started = time.time()
        kb: dict[str, str] = {**(params or {}), **(profile or {})}
        path: list[WorkflowStepRecord] = []
        interventions: list = []

        start_key = workflow.start_key or WS.derive_start_key(workflow.nodes, workflow.edges)
        cur = WS.node_by_key(workflow, start_key)
        if cur is None:
            return WorkflowRun(workflow.id, "aborted", path, kb, blocked_on="no start node",
                               started_at=started, ended_at=time.time())

        event_bus.emit("workflow.start", {
            "workflow_id": workflow.id, "name": workflow.name,
            "start": start_key, "goal": goal, "run_id": run_id,
            "total_steps": len(workflow.nodes),
        })

        status = "completed"
        blocked_on: Optional[str] = None
        visits: dict[str, int] = {}
        done_keys: set[str] = set()   # milestones already emitted as done (dedup replay)
        MAX_NODES = 50
        MAX_TURNS_PER_NODE = 15
        global_turn = 0
        seq = 0                      # monotonic step_no across milestones (incl. batched)
        self._agent_s.reset_autonomous()
        self._pending_override = ""
        self._limiter = policy_engine.RunLimiter()
        self._unchecked_ok = False

        def _emit_passed(node) -> None:
            """A milestone the agent completed *within another milestone's batch*
            (single-message advance jumped over it). Re-emit its node.enter +
            workflow.step(done) so the live graph + trace stay complete — pure
            side-channel events, zero LLM calls."""
            nonlocal seq
            opts = options_for(workflow, node)
            payload = [{"key": o.key, "label": o.label, "via": o.via, "when": o.when}
                       for o in opts]
            event_bus.emit("workflow.node.enter", {
                "workflow_id": workflow.id, "step_no": seq,
                "node_key": node.key, "label": node.label, "kind": node.kind,
                "instruction": node.instruction or node.label, "missing": [],
                "conditionals": [{"when": c.when, "do": c.do, "goto": c.goto}
                                 for c in node.conditionals],
                "options": payload,
            })
            path.append(WorkflowStepRecord(
                step_no=seq, node_key=node.key, label=node.label, status="done",
                did="(batched with the previous milestone)", branch=None,
                chose_next="", extracted={},
            ))
            event_bus.emit("workflow.step", {
                "run_id": run_id, "workflow_id": workflow.id, "step_no": seq,
                "node_key": node.key, "label": node.label, "kind": node.kind,
                "status": "done", "did": "(batched with the previous milestone)",
                "branch": None, "next": "", "extracted": [], "options": payload,
            })
            visits[node.key] = visits.get(node.key, 0) + 1
            done_keys.add(node.key)
            seq += 1

        def _replay_batched(skip: str = "") -> None:
            """Emit done events for the extra milestones the agent finished in this
            batched turn (it reported them in `completed`), in order — except `skip`
            (the node we're about to make the cursor) and any already recorded."""
            for pk in result_completed:
                if pk == cur.key or pk == skip or pk in done_keys:
                    continue
                node = WS.node_by_key(workflow, pk)
                if node is not None:
                    _emit_passed(node)

        for _guard in range(MAX_NODES):
            if self._halt_flag.is_set():
                status, blocked_on = "aborted", "halt_requested"
                break

            step_no = seq
            visits[cur.key] = visits.get(cur.key, 0) + 1
            resolved = {k: kb[k] for k in cur.requires if k in kb}
            missing = [k for k in cur.requires if k not in kb]
            options = options_for(workflow, cur)
            opt_payload = [{"key": o.key, "label": o.label, "via": o.via, "when": o.when}
                           for o in options]
            turn = WorkerTurn(goal=goal, step_no=step_no, node=cur,
                              resolved=resolved, missing=missing,
                              options=options, profile=dict(kb))

            # Announce the milestone + its forward preview BEFORE acting so the
            # Control Hub can highlight it and the human can pause / steer here.
            event_bus.emit("workflow.node.enter", {
                "workflow_id": workflow.id, "step_no": step_no,
                "node_key": cur.key, "label": cur.label, "kind": cur.kind,
                "instruction": turn.instruction, "missing": missing,
                "conditionals": [{"when": c.when, "do": c.do, "goto": c.goto}
                                 for c in cur.conditionals],
                "options": opt_payload,
            })

            # ── human gate: steer / pause / teach from the Control Hub ─────────
            iv = workflow_control.review(turn)
            forced, iv_event = self._wf_apply_intervention(iv, turn, options, cur, step_no)
            if iv_event is not None:
                interventions.append(iv_event)
                event_bus.emit("workflow.intervention", {
                    "workflow_id": workflow.id, "step_no": step_no,
                    "node_key": cur.key, "decision": iv_event.decision,
                    "instruction": iv_event.instruction, "scenario": iv_event.scenario,
                    "flag": iv_event.flag,
                })

            result_branch: Optional[str] = None
            extracted: dict[str, str] = {}
            result_completed: list[str] = []   # extra milestones the agent batched this turn

            if forced is not None:
                # Human fully steered this milestone (halt or forced branch) — no
                # agent turn needed; apply the chosen action/route directly.
                result_did = forced["did"]
                result_status = forced["status"]
                result_next = forced["next"]
                result_branch = forced["branch"]
                extracted = dict(forced["extracted"])
                if extracted:
                    kb.update(extracted)
                if result_status == "blocked" and not blocked_on:
                    blocked_on = "human halt"
            else:
                # ── batched agentic turns until the agent advances the milestone ──
                # The agent gets the WHOLE remaining milestone chain as background
                # intent and batches across as many as it can per screenshot, so a
                # workflow run costs no more LLM calls than the same goal with no
                # workflow (it then names the furthest milestone it reached in `next`).
                instruction = turn.instruction
                forward = self._wf_forward_chain(workflow, cur, options_for, WS)
                if forward:
                    # honour a human instruction override (Control Hub) — keep the
                    # plan's CURRENT milestone text in sync with what the planner sees.
                    forward[0]["instruction"] = instruction
                did_parts: list[str] = []
                result_status, result_next = "done", "SAME"
                node_turns = 0
                with self._telemetry.span("workflow.node") as nspan:
                    nspan.set_attribute("workflow.node.key", cur.key)
                    nspan.set_attribute("workflow.node.label", cur.label)
                    nspan.set_attribute("workflow.node.kind", cur.kind)
                    nspan.set_attribute("workflow.step_no", step_no)
                    while True:
                        if self._halt_flag.is_set():
                            result_status, result_next = "blocked", "END"
                            blocked_on = "halt_requested"
                            break
                        if global_turn >= AUTONOMOUS_MAX_STEPS:
                            result_status, result_next = "blocked", "END"
                            blocked_on = "turn budget exhausted"
                            break
                        if node_turns >= MAX_TURNS_PER_NODE:
                            # Couldn't finish grounding this milestone — advance along
                            # the default option rather than spin forever.
                            result_next = options[0].key if options else "END"
                            break

                        plan = self._agent_s.plan_workflow_chain(
                            goal=goal, step_no=step_no, instruction=instruction,
                            forward=forward,
                            options=[{"key": o.key, "label": o.label, "via": o.via,
                                      "when": o.when, "do": o.do} for o in options],
                            resolved=resolved, missing=missing,
                        )
                        global_turn += 1
                        node_turns += 1
                        # A stop that arrived while the model was thinking.
                        if self._halt_flag.is_set():
                            result_status, result_next = "blocked", "END"
                            blocked_on = "halt_requested"
                            break
                        if plan.outcome == "action" and plan.code:
                            refusal = self._refusal(plan.code)
                            if refusal:
                                # Nothing ran. Say why, so the next turn can do better.
                                print(f"[execute_workflow] node {cur.key}: {refusal}")
                                self._audit_code(run_id, step_no, plan.code, "refused",
                                                 time.time(), refusal, target=cur.key)
                                instruction = f"{instruction}\n[note] {_refusal_note(refusal)}"
                                if forward:
                                    forward[0]["instruction"] = instruction
                                continue
                            over = self._limiter.exceeded()
                            if over:
                                result_status, result_next = "blocked", "END"
                                blocked_on = f"Containment: {over.message}"
                                break
                            if self._check_monitor(
                                RoutineStep(action="agent_s", description=cur.label),
                                step_no, run_id, workflow.id,
                            ) == "halt" or self._halt_flag.is_set():
                                result_status, result_next = "blocked", "END"
                                blocked_on = "monitor_halt"
                                break
                            if self._pending_override:
                                # "Continue, but do this instead": plan this turn again.
                                instruction = f"{instruction}\n[human] {self._pending_override}"
                                self._pending_override = ""
                                if forward:
                                    forward[0]["instruction"] = instruction
                                continue
                        if plan.branch:
                            result_branch = plan.branch
                        if plan.completed:
                            result_completed.extend(plan.completed)
                        if plan.extracted:
                            extracted.update(plan.extracted)
                            kb.update(plan.extracted)

                        if plan.outcome == "action" and plan.code:
                            act_t0 = time.time()
                            try:
                                self._exec_agent_code(plan.code)
                                self._audit_code(run_id, step_no, plan.code, "completed",
                                                 act_t0, target=cur.key)
                            except Exception as exc:  # noqa: BLE001
                                self._audit_code(run_id, step_no, plan.code, "failed",
                                                 act_t0, str(exc), target=cur.key)
                                result_status, result_next = "blocked", "END"
                                blocked_on = str(exc)
                                print(f"[execute_workflow] node {cur.key} action failed: {exc}")
                                break
                            if self._agent_s.last_reasoning:
                                did_parts.append(self._agent_s.last_reasoning)
                            nxt = (plan.next or "SAME").strip()
                            if nxt.upper() == "SAME":
                                continue          # more turns on this milestone
                            result_next = nxt
                            break
                        if plan.outcome == "done":
                            result_next = plan.next or "END"
                            break
                        if plan.outcome == "fail":
                            result_status, result_next = "blocked", "END"
                            blocked_on = plan.raw or "agent reported failure"
                            break
                        if plan.outcome == "help":
                            help_msg = plan.raw or "agent needs human assistance"
                            result_status, result_next = "blocked", "SAME"
                            blocked_on = f"__HELP__:{help_msg}"
                            event_bus.emit("step.help_requested", {
                                "node_key": cur.key,
                                "help_message": help_msg,
                            })
                            break
                        if plan.outcome == "wait":
                            nxt = (plan.next or "SAME").strip()
                            if nxt.upper() != "SAME":
                                result_next = nxt
                                break
                            continue
                        # unavailable — no API key / planner error → cannot proceed
                        result_status, result_next = "blocked", "END"
                        blocked_on = "agent unavailable"
                        break
                    nspan.set_attribute("workflow.node.status", result_status)
                    if result_branch:
                        nspan.set_attribute("workflow.node.branch", result_branch)
                result_did = " | ".join(did_parts) or "acted"

            rec_status = "blocked" if result_status == "blocked" else "done"
            rec = WorkflowStepRecord(
                step_no=step_no, node_key=cur.key, label=cur.label,
                status=rec_status, did=result_did, branch=result_branch,
                chose_next=result_next, extracted=dict(extracted),
            )
            path.append(rec)
            event_bus.emit("workflow.step", {
                "run_id": run_id, "workflow_id": workflow.id, "step_no": step_no,
                "node_key": cur.key, "label": cur.label, "kind": cur.kind,
                "status": rec_status, "did": result_did,
                "branch": result_branch, "next": result_next,
                "extracted": list(extracted.keys()),
                "options": opt_payload,
            })
            done_keys.add(cur.key)
            seq += 1

            if rec_status == "blocked":
                status = "blocked"
                break

            # ── advance: with single-message advance the agent both acts AND names
            # where to go (`next`), reporting any extra milestones it finished in the
            # same batch (`completed`). Replay those as done so the graph stays whole,
            # then move the cursor — zero extra LLM calls.
            nxt = (result_next or "END").strip()
            if nxt.upper() == "END" or not options:
                _replay_batched()
                break
            chosen = WorkflowExecutor._resolve_next(nxt, options)
            if chosen is None:
                # Not a previewed option, but allow routing to any REAL milestone
                # (a taught/forced branch may target a node that isn't yet an edge).
                # A truly unknown ref falls back to the common path so the run never
                # strands on a fuzzy answer.
                chosen = nxt if WS.node_by_key(workflow, nxt) is not None else options[0].key
            _replay_batched(skip=chosen)
            if visits.get(chosen, 0) >= 3:
                status, blocked_on = "aborted", f"loop at {chosen}"
                break
            cur = WS.node_by_key(workflow, chosen)
            if cur is None:
                break
        else:
            status, blocked_on = "aborted", "max steps exceeded"

        if status != "completed":
            self._audit(run_id, seq, "halt", "halted",
                        reason=(blocked_on or "").removeprefix("__HELP__:"))
        event_bus.emit("workflow.done", {
            "workflow_id": workflow.id, "status": status,
            "steps": len(path), "blocked_on": blocked_on,
            "taught": sum(1 for iv in interventions if iv.flag == "save_as_rule"),
        })
        return WorkflowRun(workflow.id, status, path, kb, blocked_on,
                           interventions=interventions,
                           started_at=started, ended_at=time.time())

    def _wf_apply_intervention(self, iv, turn, options, node, step_no):
        """Turn a human Intervention from the Control Hub into
        (forced_result|None, InterventionEvent|None) for the agentic workflow loop.

        Mirrors the executor's gate semantics: a `halt` or a forced-branch fully
        steers the milestone (returns a result dict, no agent turn); a pure
        instruction injection just layers the human's text onto the milestone and
        lets the agent act (returns None). The InterventionEvent carries the teaching
        flag so a `remember` directive is baked into the workflow after the run."""
        if iv is None:
            return None, None
        from shepherd_types import InterventionEvent
        from engine.workflow_executor import WorkflowExecutor

        flag = "save_as_rule" if iv.remember else "one_off"
        scenario = iv.scenario or (turn.missing and f"missing {turn.missing}") or node.label
        ev = InterventionEvent(
            step_index=step_no, trigger="human", decision=iv.decision,
            instruction=iv.instruction, flag=flag, node_key=node.key,
            scenario=scenario, ts=time.time(),
        )

        if iv.decision == "halt":
            return ({"did": "[human] halted", "status": "blocked", "next": "END",
                     "branch": None, "extracted": {}}, ev)

        if not iv.next:
            # Pure instruction injection: augment the milestone, agent still acts.
            if iv.instruction:
                turn.override_instruction = (
                    f"{turn.node.instruction or turn.node.label}\n"
                    f"[human] {iv.instruction}"
                )
            return None, ev

        # Forced branch — the human triggers a specific next milestone in one message.
        chosen = WorkflowExecutor._resolve_next(iv.next, options) or iv.next
        ev.goto = chosen
        return ({"did": f"[human] {iv.instruction or 'steered to ' + chosen}",
                 "status": "done", "next": chosen, "branch": scenario,
                 "extracted": dict(iv.extracted)}, ev)

    @staticmethod
    def _wf_node_dict(node) -> dict:
        """A milestone rendered for the planner's background-intent plan."""
        return {
            "key": node.key, "label": node.label,
            "instruction": node.instruction or node.label,
            "conditionals": [{"when": c.when, "do": c.do, "goto": c.goto}
                             for c in node.conditionals],
        }

    @staticmethod
    def _wf_default_path(workflow, node, options_for, WS, depth: int = 12) -> list[str]:
        """The linear chain of milestone keys reachable from `node` by following the
        single unconditional (default) edge at each step — the fast/common path the
        agent batches across in one turn. Stops AT (and includes) the first decision
        node (one carrying taught conditionals) so a branch gets evaluated with that
        node as the cursor; also stops at a fork (>1 plain edge), a cycle, or `depth`.
        Excludes `node` itself."""
        keys: list[str] = []
        seen = {node.key}
        cur = node
        if cur.conditionals:        # cur is itself a decision point — don't batch past it
            return keys
        while len(keys) < depth:
            plain = [o for o in options_for(workflow, cur) if o.via == "edge"]
            if len(plain) != 1:
                break
            nxt = WS.node_by_key(workflow, plain[0].key)
            if nxt is None or nxt.key in seen:
                break
            keys.append(nxt.key)
            seen.add(nxt.key)
            if nxt.conditionals:    # include the decision node, then stop
                break
            cur = nxt
        return keys

    def _wf_forward_chain(self, workflow, node, options_for, WS, depth: int = 12) -> list[dict]:
        """`node` + its default-path successors (up to the next decision point) as the
        remaining milestone plan the agent batches across (design §0.2). Conditional
        successors are NOT walked into — they ride along as guards on each node so the
        agent can divert if a `when` fires, but the linear plan stays the fast path."""
        chain = [self._wf_node_dict(node)]
        for k in self._wf_default_path(workflow, node, options_for, WS, depth):
            nxt = WS.node_by_key(workflow, k)
            if nxt is not None:
                chain.append(self._wf_node_dict(nxt))
        return chain

    # ── step dispatcher — SYNCHRONOUS, no async, no network ─────────────────

    def _build_instruction(self, step: RoutineStep, index: int, routine) -> str:
        """Compose the per-step instruction string passed to Agent S."""
        if self._pending_override:
            inst = self._pending_override
            self._pending_override = ""
            return inst
        if routine.step_instructions and index in routine.step_instructions:
            return routine.step_instructions[index]
        base = step.description or step.action
        goal = self._run_variables.get("GOAL", "")
        if goal and routine.routine_id == AUTONOMOUS_ROUTINE_ID:
            return f"Overall goal: {goal}\n\nStep {index + 1}: {base}"
        return base

    def _resolved_step_text(self, step: RoutineStep) -> str:
        """Substitute {VARIABLES} in step.text from the current run."""
        if not step.text:
            return ""
        text = step.text
        for k, v in self._run_variables.items():
            text = text.replace(f"{{{k}}}", v)
        return text.strip()

    def _build_demo_context(self, routine) -> str:
        """Format the recorded demonstration as a readable context string for Agent S."""
        if not routine.demonstration:
            return ""
        lines = []
        for s in routine.demonstration:
            instr = getattr(s, "instruction", None) or getattr(s, "action", "")
            idx   = getattr(s, "index", "?")
            lines.append(f"  step {idx}: {instr}")
        return "Recorded demonstration:\n" + "\n".join(lines)

    def _live_execute(
        self, step: RoutineStep, index: int, routine
    ) -> tuple[Optional[str], str]:
        """
        Ask Agent S to plan this step. Returns (executable Python/pyautogui code, instruction).
        Code is None when falling back to _dispatch(defined step).

        batch_fill steps use plan_batch_action — one API call for all fields.
        All other steps use plan_action — one API call per step.
        """
        instruction = self._build_instruction(step, index, routine)
        if self._mode != "LIVE" or not self._agent_s.available:
            return None, instruction
        demo_ctx = self._build_demo_context(routine)
        ms = self._step_ms.get(index)
        if ms and ms["times_seen"] > 0:
            demo_ctx += (
                f"\n[task-graph reference] This click is part of milestone "
                f"'{ms['label']}', performed {ms['times_seen']}x before.")

        # Teaching loop — hand Agent S the taught procedure/conditionals saved on
        # this milestone so it can apply them in-context (no separate predicate eval).
        taught = self._taught_resolution(index)
        if taught:
            demo_ctx += f"\n[taught] For this milestone: {taught}"

        # batch_fill, wait, hotkey, open_app all use _dispatch directly —
        # batch_fill uses JS injection (more reliable than Agent S Tab code),
        # the rest don't benefit from vision planning. type steps with resolved
        # text are deterministic — no vision needed.
        if step.action in ("batch_fill", "wait", "hotkey", "open_app"):
            return None, instruction
        if step.action == "type" and self._resolved_step_text(step):
            return None, instruction

        with self._telemetry.span("agent_s.plan", oi_kind="LLM") as plan_span:
            code = self._agent_s.plan_action(
                instruction, index, demo_ctx,
                action=step.action,
                type_text=self._resolved_step_text(step) or None,
            )
            apps, tools = summarize_agent_code(code)
            apply_llm_plan_span(
                plan_span,
                instruction=instruction,
                response=code or "(no actionable code — using defined step)",
                outcome="action" if code else "fallback",
                model=AGENT_S_MODEL,
                provider=AGENT_S_ENGINE_TYPE,
                code=code,
                apps=apps or None,
                tools=tools or None,
            )
        return code, instruction

    def _actuation_lease(self):
        """The surface lease held across one actuation batch (orchestrator), or a
        no-op when running solo. Crucially this wraps the WHOLE exec'd batch —
        which starts with `activate_app(...)` to grab focus — so a second agent
        cannot steal window focus between this agent's focus call and its typing."""
        if self._actuation_guard is None:
            return nullcontext()
        return self._actuation_guard()

    @staticmethod
    def _refusal(code: str) -> str:
        """Why this code will not be run, or ""."""
        try:
            compile_agent_code(code)
        except RefusedCode as e:
            return str(e)
        except SyntaxError:
            pass          # running it reports that
        return ""

    def _exec_agent_code(self, code: str) -> None:
        """
        Execute Agent S-generated Python/pyautogui code in a restricted namespace.
        Agent S returns strings like: "pyautogui.click(760, 300)". What the code may
        contain is decided in engine/agent_code.py; anything else raises RefusedCode
        before the first action.

        `activate_app` is exposed so the agent can deterministically bring a target
        app to the foreground (instead of gambling that a Spotlight launch took
        focus); without guaranteed focus, keystrokes land in the wrong window.

        Agent S (and the batched autonomous planner) frequently emit *bare* action
        calls — ``hotkey('ctrl','l')``, ``press('enter')``, ``click(760, 300)`` —
        dropping the documented ``pyautogui.`` prefix. Without the names in scope
        that raises ``NameError`` and aborts the whole step (e.g. "name 'hotkey' is
        not defined"). Expose the mouse/keyboard action verbs as bare names so the
        prefixed and bare forms execute identically.

        This is a deliberate *allowlist* of input actions — we do NOT expose
        pyautogui's blocking GUI dialogs (``alert``/``confirm``/``prompt``) or
        utilities like ``screenshot``/``locateOnScreen``, so a stray bare call can't
        pop a modal that stalls the run.
        """
        compiled = compile_agent_code(code)
        ns: dict = {
            "__builtins__": BUILTINS,
            "pyautogui": pyautogui,
            "time": time,
            "sleep": time.sleep,
            "activate_app": _activate_allowed_app,
            "type_text": type_text,
        }
        if "pyperclip" in code:
            import pyperclip
            ns["pyperclip"] = pyperclip
        for _verb in INPUT_VERBS:
            _fn = getattr(pyautogui, _verb, None)
            if callable(_fn):
                ns[_verb] = _fn
        # This is the exact moment Agent S drives the mouse/keyboard. Without
        # macOS Accessibility, pyautogui silently no-ops (no exception), so we
        # check here and raise — turning an invisible miss into a failed step
        # that the run loop captures to Sentry.
        if accessibility_ok() is False:
            raise AccessibilityDenied(
                "macOS Accessibility permission not granted — mouse/keyboard "
                "events are silently dropped. Enable it in System Settings → "
                "Privacy & Security → Accessibility, then quit and reopen your "
                "terminal."
            )
        with self._actuation_lease():
            exec(compiled, ns)  # noqa: S102

    def _dispatch(self, step: RoutineStep, variables: dict) -> None:
        with self._actuation_lease():
            self._dispatch_locked(step, variables)

    def _dispatch_locked(self, step: RoutineStep, variables: dict) -> None:
        def sub(t: Optional[str]) -> Optional[str]:
            if t is None:
                return None
            for k, v in variables.items():
                t = t.replace(f"{{{k}}}", v)
            return t

        a = step.action

        if a == "move":
            x, y = get_coord(step.target, self._coords)
            pyautogui.moveTo(x, y, duration=0.4)

        elif a == "click":
            x, y = get_coord(step.target, self._coords)
            pyautogui.click(x, y)

        elif a == "double_click":
            x, y = get_coord(step.target, self._coords)
            pyautogui.doubleClick(x, y)

        elif a == "type":
            text_val = sub(step.text) or ""
            press_return = text_val.endswith("\n")
            text_body = text_val.rstrip("\n")
            if text_body:
                # Replace any leftover chars (e.g. "/" from YouTube search focus shortcut)
                do_hotkey(["cmd", "a"])
                time.sleep(0.05)
                enter_text(text_body)
            if press_return:
                pyautogui.press("return")

        elif a == "hotkey":
            do_hotkey(step.keys or [])

        elif a == "open_app":
            normalize_open_app_step(step)
            app_name = sub(step.target) or ""
            url = sub(step.text) or ""
            # Containment check — app + URL against policy allowlists
            blocked = policy_engine.check_containment("open_app", app_name)
            if not blocked and url:
                blocked = policy_engine.check_containment("open_app", url)
            if blocked:
                raise ValueError(f"[containment] {blocked['reason']}")
            import sys as _sys_open
            if _sys_open.platform == "darwin":
                cmd = ["open", "-a", app_name]
                if url:
                    cmd.append(url)
                subprocess.Popen(cmd)
                time.sleep(_APP_SETTLE)
                subprocess.run(
                    ["osascript", "-e", f'tell application "{app_name}" to activate'],
                    check=False,
                )
            else:
                if url:
                    subprocess.Popen(["xdg-open", url])
                else:
                    subprocess.Popen(["xdg-open", app_name])
                time.sleep(_APP_SETTLE)
                activate_app(app_name)

        elif a == "wait":
            time.sleep(step.seconds or 1.0)

        elif a == "batch_fill":
            # Build the fill plan. LIVE mode: Claude reads the form screenshot and
            # decides the mapping (genuine vision planning). LOCKED / fallback: the
            # routine's hardcoded fields. Either way, actuation is reliable JS injection.
            plan = None
            if self._mode == "LIVE" and self._agent_s.available:
                try:
                    import io as _io
                    # Bring Chrome to front so Claude's screenshot shows the form, not another window.
                    activate_app("Google Chrome")
                    time.sleep(0.4)
                    shot = pyautogui.screenshot()
                    _b = _io.BytesIO()
                    shot.save(_b, format="PNG")
                    resolved_fields = [
                        type(bf)(tabs=bf.tabs, text=sub(bf.text), description=bf.description,
                                 html_name=getattr(bf, "html_name", None))
                        for bf in (step.fields or [])
                    ]
                    plan = self._agent_s.plan_batch_fill_mapping(resolved_fields, _b.getvalue())
                except Exception as e:
                    print(f"[engine] batch_fill vision planning failed (using hardcoded fields): {e}")

            if plan is None:
                # Hardcoded fields from the routine
                plan = [
                    {"html_name": bf.html_name, "value": sub(bf.text)}
                    for bf in (step.fields or [])
                    if getattr(bf, "html_name", None) and bf.text
                ]

            self._js_fill(plan)

        elif a == "browser":
            # Invoked only at routine boundaries, never mid-sequence.
            # Substitute {VARS} in the URL FIRST (e.g. github.com/{GITHUB_USER})
            # so containment checks and Browserbase see the resolved URL, not the
            # literal placeholder.
            bstep = dict(step.browser_step or {})
            if bstep.get("url"):
                bstep["url"] = sub(bstep["url"])
            target_url = bstep.get("url", "")
            if target_url:
                blocked = policy_engine.check_containment("browser", target_url)
                if blocked:
                    raise ValueError(f"[containment] {blocked['reason']}")
            from services.browserbase_routine import run_browser_step
            store_as = bstep.get("store_as")

            # Research digression: run it as a real Agentspan agent (durable
            # workflow on the Agentspan server) that reasons + calls a fetch tool
            # (Browserbase under the hood). Falls through to a direct read if the
            # agent engine is unavailable, so the demo never depends on it.
            value = None
            via = "browserbase"
            if bstep.get("agent_research") and FEATURES.get("agentspan"):
                try:
                    from services import agentspan_research
                    summary = agentspan_research.research(target_url)
                    if summary:
                        value = summary
                        via = "agentspan"
                        event_bus.emit("agent.agentspan", {
                            "agent":        "shepherd-researcher",
                            "execution_id": agentspan_research.status().get("last_execution_id"),
                            "url":          target_url,
                            "summary":      summary[:160],
                            "store_as":     store_as,
                        })
                except Exception as e:
                    print(f"[agentspan] research dispatch failed (non-fatal): {e}")

            # Stagehand (Browserbase): natural-language extraction on a real cloud
            # browser — the preferred web read when available, raw-CDP below as the
            # deterministic fallback. Containment-gated inside stagehand_web.
            live_view_url = None
            if value is None and bstep.get("action") in ("read", "research"):
                try:
                    from services import stagehand_web
                    if stagehand_web.available():
                        instr = (bstep.get("extract") or bstep.get("instruction")
                                 or "the key information or answer on this page")
                        sv = stagehand_web.web_extract(target_url, instr)
                        if sv:
                            value, via = sv, "stagehand"
                except Exception as e:
                    print(f"[stagehand] read dispatch non-fatal: {e}")

            if value is None:
                result = run_browser_step(bstep)
                value = result.get("value")
                via = result.get("status", "ok")
                live_view_url = result.get("live_view_url")

            # A "read" feeds the next step: store its value into a variable so a
            # later {VAR} fill uses what the agent just read. If empty, fall back to
            # the step's fallback_value (then ""), so a fill never ships a literal
            # {PLACEHOLDER}.
            if store_as:
                variables[store_as] = value or bstep.get("fallback_value", "") or ""
            event_bus.emit("step.browser", {
                "url":      target_url,
                "action":   bstep.get("action", "navigate"),
                "status":   via,
                "value":    (value or "")[:160],
                "store_as": store_as,
                "live_view_url": live_view_url,
            })

        else:
            raise ValueError(f"Unknown action: '{a}'")

    def _js_fill(self, plan: list) -> None:
        """
        Actuate a fill plan ([{html_name, value}]) via Chrome JS injection — no
        keyboard focus required, immune to focus-stealing. On macOS uses AppleScript;
        on Linux uses CDP via the Chrome DevTools port or falls back to keyboard.
        """
        import os as _os
        import subprocess as _sp
        import sys as _sys_fill
        import tempfile as _tmp

        js_stmts = []
        for p in plan:
            name, value = p.get("html_name"), p.get("value")
            if not name or value is None:
                continue
            val = str(value).replace("\\", "\\\\").replace('"', '\\"')
            js_stmts.append(
                f"(function(){{var e=document.querySelector('[name={name}]');"
                f"if(e){{e.value=\"{val}\";e.dispatchEvent(new Event('input',{{bubbles:true}}))}}}})();"
            )
        js_block = "".join(js_stmts)

        result_ok = False

        if _sys_fill.platform == "darwin":
            _enable_js = (
                'tell application "Google Chrome" to activate\n'
                'delay 0.3\n'
                'tell application "System Events" to tell process "Google Chrome"\n'
                '  set mi to menu item "Allow JavaScript from Apple Events" of menu "Developer" '
                'of menu item "Developer" of menu "View" of menu bar 1\n'
                '  if value of attribute "AXMenuItemMarkChar" of mi is missing value then click mi\n'
                'end tell\n'
            )
            _sp.run(["osascript", "-e", _enable_js], check=False, capture_output=True, text=True)

            # Re-escape quotes for AppleScript string embedding
            js_block_escaped = js_block.replace('"', '\\"')
            ascript = (
                'tell application "Google Chrome"\n'
                '  activate\n'
                '  tell active tab of front window\n'
                f'    execute javascript "{js_block_escaped}"\n'
                '  end tell\n'
                'end tell\n'
            )
            with _tmp.NamedTemporaryFile(mode="w", suffix=".applescript", delete=False) as f:
                f.write(ascript)
                apath = f.name
            r = _sp.run(["osascript", apath], check=False, capture_output=True, text=True)
            _os.unlink(apath)
            result_ok = r.returncode == 0
        else:
            # Linux: open Chrome console, paste JS, execute
            try:
                activate_app("Google Chrome")
                time.sleep(0.3)
                pyautogui.hotkey("ctrl", "shift", "j")
                time.sleep(0.5)
                type_text(js_block)
                time.sleep(0.2)
                pyautogui.press("enter")
                time.sleep(0.3)
                pyautogui.hotkey("ctrl", "shift", "j")
                result_ok = True
            except Exception:
                result_ok = False

        if not result_ok:
            # Fallback: click Chrome to focus, Tab into the form, paste each value.
            activate_app("Google Chrome")
            time.sleep(0.3)
            pyautogui.click(640, 50)
            time.sleep(0.2)
            mod = "command" if _sys_fill.platform == "darwin" else "ctrl"
            pyautogui.hotkey(mod, "l")
            time.sleep(0.15)
            pyautogui.hotkey("tab")
            time.sleep(0.15)
            for p in plan:
                value = p.get("value")
                if value is not None:
                    type_text(str(value))
                    time.sleep(0.12)
                pyautogui.hotkey("tab")
                time.sleep(0.08)

    def _detect_code_deviation(
        self, defined: RoutineStep, code: str
    ) -> Optional[str]:
        """
        Compare Agent S-generated code against the defined step's expected action type.
        Returns a description when the action type diverges, else None.
        """
        # Signals that indicate each action type is present in the code
        _SIGNALS: dict[str, list[str]] = {
            "click":        ["click("],
            "double_click": ["doubleClick("],
            "type":         ["typewrite(", "write("],
            "hotkey":       ["hotkey(", "press("],
            "move":         ["moveTo(", "moveRel("],
            "wait":         ["sleep("],
        }
        expected_sigs = _SIGNALS.get(defined.action, [])
        if not expected_sigs:
            return None
        if any(sig in code for sig in expected_sigs):
            return None  # matches expected action type — no deviation
        # Find what action Agent S actually used
        for act, sigs in _SIGNALS.items():
            if any(sig in code for sig in sigs):
                return f"action {defined.action}→{act}"
        return f"action {defined.action}→unknown"

    def _check_monitor(
        self,
        step: RoutineStep,
        index: int,
        run_id: str,
        routine_id: str = "",
    ) -> str:
        """
        Calls monitor at step boundary. Returns 'ok' or 'halt'.
        On FLAG or HALT: emits monitor.alert with suggestion chips, then blocks until
        the human approves/halts. Without an answer in time the step is not taken.
        Never called inside a click sequence.
        """
        try:
            from services.monitor_agent import check_step
            result  = check_step(step, {"step_index": index, "run_id": run_id})
            verdict = result.get("verdict", "ok")
            reason  = result.get("reason", "")
            unchecked = result.get("unchecked", False)
        except Exception as exc:
            print(f"[monitor] check_step failed: {exc}")
            verdict, unchecked = "flag", True
            reason = f"The policy check failed ({exc})"

        # No check is not a pass. A human may accept that, once for the whole run.
        if unchecked:
            if self._unchecked_ok:
                return "ok"
            reason += ". Approve to go on without this check for the rest of the run."

        if verdict not in ("flag", "halt"):
            return verdict

        # Teaching loop — inject saved clauses instead of re-blocking. If a prior
        # human already taught how to handle this milestone (save_as_rule → a node
        # procedure/conditional), auto-resolve a FLAG with that taught action
        # rather than stopping the human again. HALTs are hard stops, never auto.
        if verdict == "flag" and not unchecked:
            taught = self._taught_resolution(index)
            if taught:
                self._pending_override = taught
                self._interventions.append(InterventionEvent(
                    step_index=index, trigger=step.monitor_trigger,
                    decision="auto", instruction=taught, flag="one_off",
                    node_key=self._step_ms.get(index, {}).get("key", ""),
                    scenario=reason, ts=time.time(),
                ))
                self._audit(run_id, index, "monitor", "approved", reason=reason,
                            decided_by="taught rule")
                event_bus.emit("monitor.auto_resolved", {
                    "run_id": run_id, "step_index": index,
                    "trigger": step.monitor_trigger, "instruction": taught,
                })
                return "ok"

        # ── Independent verifier (Haiku second opinion) ───────────────────────
        # Only for "flag" — "halt" from rules is already certain.
        # If verifier upgrades to "halt", skip the approval gate entirely.
        # It judges a finding; a check that did not happen has none.
        if verdict == "flag" and not unchecked:
            try:
                import io as _io
                import pyautogui as _pag
                from services.verifier import verify as _verify
                _shot = _pag.screenshot()
                _buf = _io.BytesIO()
                _shot.save(_buf, format="PNG")
                vr = _verify(reason=reason, screenshot_png=_buf.getvalue())
                print(f"[verifier] verdict={vr['verdict']} conf={vr['confidence']:.2f} — {vr['explanation']}")
                event_bus.emit("verifier.result", {
                    "run_id": run_id, "step_index": index,
                    "verdict": vr["verdict"], "confidence": vr["confidence"],
                    "explanation": vr["explanation"], "model": vr["model"],
                    # Per-agent breakdown when the second opinion came from the
                    # Band oversight council (absent for the in-process verifier).
                    "votes": vr.get("votes") or [],
                })
                if vr["verdict"] == "halt" and vr["confidence"] >= 0.7:
                    # Both layers agree — halt immediately, no approval gate needed
                    self._audit(run_id, index, "monitor", "halted", reason=reason,
                                decided_by="verifier")
                    return "halt"
                if vr["verdict"] == "ok" and vr["confidence"] >= 0.85:
                    # Verifier is confident it's a false alarm — let it through
                    self._audit(run_id, index, "monitor", "approved", reason=reason,
                                decided_by="verifier")
                    return "ok"
            except Exception as ve:
                print(f"[verifier] failed (non-fatal, keeping flag): {ve}")

        # Approval gate — separated so exceptions here don't silently return "ok"
        from engine.approvals import (
            ANSWER_WITHIN_S, DECISION_STATUS, UNANSWERED, new_approval_id, open_gate,
            suggestions_for,
        )

        sugg = suggestions_for(step.monitor_trigger)

        history_note = ""
        if self._evolution and routine_id:
            try:
                s = self._evolution.get_stats(routine_id, index)
                if s.execution_count >= 2:
                    history_note = (
                        f"Step {index} history: "
                        f"{s.halt_count}× halted, "
                        f"{s.success_count}× approved"
                    )
            except Exception:
                pass

        # Opened before the question goes out, so an instant answer is not lost.
        approval_id = new_approval_id(run_id, index)
        gate = open_gate(approval_id)
        event_bus.emit("monitor.alert", {
            "approval_id":        approval_id,
            "agent_id":           self._agent_id,
            "run_id":             run_id,
            "step_index":         index,
            "verdict":            verdict,
            "reason":             reason,
            "trigger":            step.monitor_trigger,
            "awaiting_approval":  True,
            "answer_within_s":    ANSWER_WITHIN_S,
            "suggestions":        sugg,
            "history_note":       history_note,
        })

        # Voice oversight (additive): the agent speaks the flagged action and takes
        # a spoken approve/stop, racing alongside the on-screen gate. It never
        # overrides the gate — whichever channel answers first wins via set_decision.
        if FEATURES["deepgram"] and getattr(_cfg, "VOICE_OVERSIGHT", False):
            def _voice_gate(_reason=reason):
                try:
                    from services.deepgram_input import voice_gate as _vg
                    from engine.approvals import set_decision
                    d = _vg(_reason)
                    if d in ("approve", "halt"):
                        set_decision(d, approval_id)
                except Exception as e:
                    print(f"[voice] gate non-fatal: {e}")
            threading.Thread(target=_voice_gate, daemon=True).start()

        answer    = gate.wait(timeout=ANSWER_WITHIN_S, halted=self._halt_flag.is_set)
        decision  = answer.decision if answer else UNANSWERED

        # Speak the outcome so a hands-free operator hears the result (best-effort).
        if FEATURES["deepgram"] and getattr(_cfg, "VOICE_OVERSIGHT", False):
            _spoken = "Halted. The action was not taken." if decision == "halt" else "Approved. Continuing."
            threading.Thread(
                target=lambda: __import__("services.deepgram_input", fromlist=["speak_and_play"]).speak_and_play(_spoken),
                daemon=True,
            ).start()

        event_bus.emit("monitor.decision", {
            "approval_id": approval_id, "run_id": run_id, "step_index": index,
            "decision": decision, "answered": answer is not None,
        })
        self._audit(run_id, index, "monitor", DECISION_STATUS[decision], reason=reason,
                    decided_by="operator" if answer else "timeout")

        # Arize close-the-loop: an LLM-judge scores whether this oversight call was
        # correct, writes it back to the Phoenix span, and nudges adaptive risk so
        # genuinely-risky steps get promoted into the monitored set next run.
        # Fire-and-forget so the judge LLM call never blocks the gate.
        try:
            from services import phoenix_evals
            if phoenix_evals.available():
                from telemetry.telemetry import _current_span_id
                _span_id = _current_span_id()
                threading.Thread(
                    target=lambda: phoenix_evals.score_verdict(
                        reason, decision, routine_id=routine_id,
                        step_index=index, span_id=_span_id,
                    ),
                    daemon=True,
                ).start()
        except Exception as _ee:
            print(f"[phoenix-eval] dispatch non-fatal: {_ee}")

        # Reliability backbone: record the intervention as a structured Sentry issue
        # (decision/trigger/verdict tags, the screenshot, and a Phoenix trace link),
        # so halt-rate and slow steps are queryable in Sentry. Best-effort.
        if FEATURES["sentry"]:
            try:
                import io as _io2
                import pyautogui as _pag2
                from telemetry.sentry_init import capture_intervention
                _b = _io2.BytesIO()
                _pag2.screenshot().save(_b, format="PNG")
                capture_intervention(
                    decision=decision, reason=reason, run_id=run_id, step_index=index,
                    trigger=step.monitor_trigger, verdict=verdict,
                    milestone=self._step_ms.get(index, {}).get("label"),
                    screenshot_png=_b.getvalue(),
                )
            except Exception as _se:
                print(f"[sentry] intervention capture non-fatal: {_se}")

        if decision == "halt":
            self._interventions.append(InterventionEvent(
                step_index=index, trigger=step.monitor_trigger, decision="halt",
                node_key=self._step_ms.get(index, {}).get("key", ""),
                scenario=reason, ts=time.time(),
            ))
            return "halt"

        if unchecked and decision == "approve":
            self._unchecked_ok = True

        instruction, flag = "", "one_off"
        if decision == "override":
            instruction, flag = answer.instruction, answer.flag
            self._pending_override = instruction

        # Record the human resolution so the coalescer can bake it (teaching loop).
        # flag=save_as_rule → conditional clause baked onto this milestone's node.
        self._interventions.append(InterventionEvent(
            step_index=index, trigger=step.monitor_trigger, decision=decision,
            instruction=instruction, flag=flag,
            node_key=self._step_ms.get(index, {}).get("key", ""),
            scenario=reason, ts=time.time(),
        ))

        if self._evolution and routine_id:
            try:
                self._evolution.record_approval(routine_id, index)
            except Exception:
                pass

        return "ok"

    def _node_for_step(self, index: int):
        """The active-graph milestone node this step belongs to, or None."""
        if not self._active_graph:
            return None
        key = self._step_ms.get(index, {}).get("key", "")
        if not key:
            return None
        for n in self._active_graph.nodes:
            if n.key == key:
                return n
        return None

    def _taught_resolution(self, index: int) -> str:
        """Taught text (procedure + conditional clauses) saved on this step's node,
        rendered for Agent S. Empty when nothing was taught here yet."""
        node = self._node_for_step(index)
        if node is None:
            return ""
        parts: list[str] = []
        if node.procedure:
            parts.append(node.procedure.strip())
        for c in node.conditionals:
            parts.append(f"if {c.when} → {c.do}")
        return " | ".join(p for p in parts if p)
