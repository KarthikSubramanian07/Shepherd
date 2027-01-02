"""
Audit log under concurrency — many agents append at once, the single hash chain
stays valid and totally ordered, every entry attributed to its agent.
"""
import pytest

from telemetry import audit_log


@pytest.fixture(autouse=True)
def _restore_audit_state():
    """Keep the audit module's global path from leaking to other tests."""
    orig = audit_log._LOG_PATH
    yield
    audit_log._LOG_PATH = orig


def _reset(path):
    audit_log._LOG_PATH = path


def test_concurrent_appends_keep_one_valid_chain(tmp_path):
    import threading

    _reset(tmp_path / "audit.jsonl")

    def append_many(aid):
        for i in range(25):
            audit_log.append(
                run_id=f"run-{aid}", step_index=i, action="agent_s",
                status="completed", duration_ms=1, ts=1.0, agent_id=aid,
            )

    agents = [f"agent-{i}" for i in range(8)]
    threads = [threading.Thread(target=append_many, args=(a,)) for a in agents]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    res = audit_log.verify_chain()
    assert res["valid"], res
    assert res["entries"] == 8 * 25

    entries = audit_log.read_all(limit=1000)
    # Every entry is attributed and the chain is a total order (seq 0..N-1).
    assert all("agent_id" in e for e in entries)
    assert {e["agent_id"] for e in entries} == set(agents)
    assert [e["seq"] for e in entries] == list(range(8 * 25))


def test_tamper_is_detected(tmp_path):
    import json

    path = tmp_path / "audit.jsonl"
    _reset(path)
    for i in range(5):
        audit_log.append(run_id="r", step_index=i, action="x", status="completed",
                         duration_ms=1, ts=1.0, agent_id="a")
    assert audit_log.verify_chain()["valid"]

    # Flip a byte in the middle entry → chain must break.
    lines = path.read_text().splitlines()
    e = json.loads(lines[2])
    e["action"] = "tampered"
    lines[2] = json.dumps(e)
    path.write_text("\n".join(lines) + "\n")

    res = audit_log.verify_chain()
    assert res["valid"] is False
    assert res["tampered_at"] == 2


def _fill(path, n=5):
    _reset(path)
    for i in range(n):
        _add(i)


def _add(i=0):
    audit_log.append(run_id="r", step_index=i, action="x", status="completed",
                     duration_ms=1, ts=1.0, agent_id="a")


def _cut_end(path):
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-2]))


@pytest.mark.parametrize("damage", [
    _cut_end,
    lambda path: path.unlink(),
    lambda path: path.write_bytes(b""),
], ids=["cut-end", "deleted", "emptied"])
def test_missing_end_is_detected_even_after_more_entries(tmp_path, damage):
    path = tmp_path / "audit.jsonl"
    _fill(path)
    damage(path)
    res = audit_log.verify_chain()
    assert res["valid"] is False and "missing from the end" in res["reason"]
    for _ in range(4):       # carrying on must not make the log look whole again
        _add()
    assert audit_log.verify_chain()["valid"] is False


def test_rewritten_log_does_not_match_the_head(tmp_path):
    path = tmp_path / "audit.jsonl"
    _fill(tmp_path / "forged.jsonl", n=5)
    forged = audit_log._LOG_PATH.read_bytes()
    _reset(path)
    for i in range(5):
        audit_log.append(run_id="real", step_index=i, action="y", status="completed",
                         duration_ms=1, ts=2.0)
    path.write_bytes(forged)
    assert audit_log.verify_chain()["valid"] is False


def test_damaged_head_is_not_taken_for_a_fresh_start(tmp_path):
    path = tmp_path / "audit.jsonl"
    _fill(path)
    audit_log._sidecar(".head").write_text("{}")
    _add()
    assert audit_log.verify_chain()["valid"] is False


def test_half_written_line_does_not_break_the_log(tmp_path):
    path = tmp_path / "audit.jsonl"
    _fill(path, n=3)
    with open(path, "a") as f:
        f.write('{"seq": 3, "run_id": "r", "act')
    assert audit_log.verify_chain()["valid"]
    assert len(audit_log.read_all()) == 3
    _add()
    res = audit_log.verify_chain()
    assert res["valid"], res
    assert [e["action"] for e in audit_log.read_all()] == ["x"] * 3 + ["audit.recovered", "x"]
    assert [e["seq"] for e in audit_log.read_all()] == list(range(5))
    assert '"act' in (tmp_path / "audit.jsonl.torn").read_text()


def test_crash_between_the_entry_and_the_head(tmp_path):
    path = tmp_path / "audit.jsonl"
    _fill(path, n=2)
    head = audit_log._sidecar(".head").read_text()
    _add()
    audit_log._sidecar(".head").write_text(head)
    assert audit_log.verify_chain()["valid"]
    _add()
    assert audit_log.verify_chain() == {
        "valid": True, "entries": 4, "tampered_at": None, "reason": "chain intact"}


def test_log_from_before_the_head_file_is_adopted(tmp_path):
    path = tmp_path / "audit.jsonl"
    _fill(path)
    audit_log._sidecar(".head").unlink()
    res = audit_log.verify_chain()
    assert res["valid"] and "no head file" in res["reason"]
    _add()
    _cut_end(path)
    assert audit_log.verify_chain()["valid"] is False


def test_two_processes_share_one_chain(tmp_path):
    import os
    import subprocess
    import sys

    path = tmp_path / "audit.jsonl"
    code = ("from telemetry import audit_log\n"
            "for i in range(40): audit_log.append('r', i, 'x', 'completed', 1, 1.0)")
    env = {**os.environ, "AUDIT_LOG_PATH": str(path), "PYTHONPATH": os.getcwd()}
    procs = [subprocess.Popen([sys.executable, "-c", code], env=env) for _ in range(3)]
    assert [p.wait(30) for p in procs] == [0, 0, 0]
    _reset(path)
    res = audit_log.verify_chain()
    assert res["valid"] and res["entries"] == 120, res


def test_shipped_sample_is_intact():
    from pathlib import Path
    audit_log._LOG_PATH = Path(__file__).resolve().parents[1] / "data" / "audit.sample.jsonl"
    try:
        res = audit_log.verify_chain()
    finally:
        audit_log._sidecar(".lock").unlink(missing_ok=True)
    assert res["valid"] and res["entries"] == 92
