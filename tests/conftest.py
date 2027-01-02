"""
Keep test runs out of data/ — on a developer's machine that folder holds the real
learned graphs, workflows, journal and audit log.

Session-scoped on purpose: the coalescer's worker thread can write after the test
that queued the trace has already finished.
"""
import os
import tempfile
from types import SimpleNamespace

# Hostnames the in-process HTTP clients use, which the dashboard would refuse.
os.environ["DASHBOARD_ALLOWED_HOSTS"] = "testserver,t"
os.environ["CORS_ALLOW_ORIGINS"] = "https://hub.example"
# Opened on import, so a fixture would be too late.
os.environ["REQUEST_LOG_PATH"] = os.path.join(tempfile.mkdtemp(), "requests.log")

import pytest


@pytest.fixture(scope="session", autouse=True)
def _isolated_data_dir(tmp_path_factory):
    from engine import coalescer, task_graph, trace_journal, workflow_store
    from services import simulang_runner
    from telemetry import audit_log

    d = tmp_path_factory.mktemp("data")
    graphs, workflows = str(d / "task_graphs.json"), str(d / "workflows.json")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(task_graph, "_PATH", graphs)
        mp.setattr(task_graph.TaskGraphStore.__init__, "__defaults__", (graphs,))
        mp.setattr(coalescer._store, "_path", graphs)
        mp.setattr(workflow_store, "_PATH", workflows)
        mp.setattr(workflow_store.WorkflowStore.__init__, "__defaults__", (workflows,))
        mp.setattr(trace_journal, "_DIR", str(d / "run_traces"))
        mp.setattr(simulang_runner, "_ARTIFACT_DIR", str(d / "simulang"))
        mp.setattr(audit_log, "_LOG_PATH", d / "audit.jsonl")
        yield d


@pytest.fixture(autouse=True)
def _readable_empty_screen(monkeypatch):
    """Test machines have no screen, which the monitor rightly refuses to wave through."""
    from services import monitor_agent
    monkeypatch.setattr(monitor_agent, "_read_screen",
                        lambda: ("", SimpleNamespace(tobytes=lambda: os.urandom(8))))
