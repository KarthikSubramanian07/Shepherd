"""What the agent types can be a password; logs, traces and crash reports outlive it."""
import logging
import stat

import pytest

from telemetry import agent_trace, memory, redact, request_log, session_replay


@pytest.mark.parametrize("code, kept", [
    ("type_text('hunter2')", "type_text("),
    ("pyautogui.typewrite(\"hunter2\", interval=0.05)\nclick(3, 4)", "click(3, 4)"),
    ("pw = 'hunter2'\nwrite(pw)", "write(pw)"),
    ("type_text('''x\nhunter2''')\nhotkey('ctrl', 'l')", "hotkey('ctrl', 'l')"),
    ("type_text(f'hunter2{1}é'); press('enter')", "press('enter')"),
    ("activate_app('Notes'); type_text('é' + 'hunter2')", "activate_app('Notes')"),
    ("type_text('hunter2'", "withheld"),
])
def test_typed_text_is_masked_and_the_rest_stays_readable(code, kept):
    out = redact.redact_code(code)
    assert "hunter2" not in out
    assert kept in out


def test_secret_sounding_variables_are_masked():
    assert redact.redact_variables({"PASSWORD": "x", "NAME": "Sam", "API_KEY": "", "CITY": "y"}) \
        == {"PASSWORD": "***", "NAME": "Sam", "API_KEY": "", "CITY": "y"}


def test_request_log_masks_typed_text_and_is_private(tmp_path):
    path = tmp_path / "requests.log"
    path.write_text("old\n")
    path.chmod(0o644)
    handler = request_log._PrivateFile(path)
    request_log._log.addHandler(handler)
    try:
        request_log.agent_turn("r1", 0, "typing", "click(1, 2)\ntype_text('hunter2')", "action")
    finally:
        request_log._log.removeHandler(handler)
        handler.close()
    text = path.read_text()
    assert "hunter2" not in text and "click(1, 2)" in text and text.startswith("old")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_crash_report_frames_mask_typed_text(monkeypatch):
    monkeypatch.setattr(session_replay, "_enabled", lambda: True)
    session_replay.record("r-redact", step_index=0, kind="action", label="l",
                          code="type_text('hunter2')")
    frames = session_replay._frames.pop("r-redact")
    assert "hunter2" not in str(frames) and "type_text" in str(frames)


def test_trace_spans_mask_typed_text():
    seen = []

    class Span:
        def set_attribute(self, k, v):
            seen.append(v)

        set_input = set_output = lambda self, v: seen.append(v)

    code = "type_text('hunter2')"
    agent_trace.apply_llm_plan_span(Span(), instruction="i", response=code, code=code)
    agent_trace.apply_tool_act_span(Span(), goal="g", code=code)
    assert seen and "hunter2" not in str(seen)


def test_stored_runs_are_bounded_masked_and_keep_their_outcome():
    from dashboard.server import _run_summary
    from shepherd_types import ExecutionResult

    class Redis:
        def __init__(self):
            self.runs, self.kv, self.ttl = [], {}, {}

        def lpush(self, _k, v):
            self.runs.insert(0, v)

        def ltrim(self, _k, a, b):
            self.runs = self.runs[a:b + 1]

        def lrange(self, _k, a, b):
            return self.runs[a:b + 1]

        def set(self, k, v, ex=None):
            self.kv[k], self.ttl[k] = v, ex

    store = memory.ExecutionMemory.__new__(memory.ExecutionMemory)
    store._r = r = Redis()
    for i in range(memory._KEEP_RUNS + 5):
        store.store(ExecutionResult(
            routine_id="R", status="suspended", steps_completed=0, error=None, duration_ms=1,
            variables={"PASSWORD": "hunter2"}, started_at=1.0, ended_at=2.0, run_id=f"r{i}"), [])
    assert len(r.runs) == memory._KEEP_RUNS
    assert r.ttl["shepherd:run:r0"]
    assert "hunter2" not in str(r.runs) + str(r.kv)
    # A run stopped before its first step finished used to be listed as completed.
    assert _run_summary(store.recent(1)[0])["status"] == "aborted"


def test_logger_has_no_handler_in_the_data_folder():
    files = [h.baseFilename for h in request_log._log.handlers
             if isinstance(h, logging.FileHandler)]
    assert files and not any("/data/" in f for f in files)
