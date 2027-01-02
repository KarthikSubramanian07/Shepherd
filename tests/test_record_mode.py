"""Recording captures every keystroke; passwords must not end up in a tracked file."""
import json
from types import SimpleNamespace

import pytest

import main


@pytest.mark.parametrize("reply, saved", [("", None), ("n", None), ("y", "hunter2")])
def test_typed_text_is_saved_only_on_request(tmp_path, monkeypatch, reply, saved):
    (tmp_path / "data").mkdir()
    routines = tmp_path / "data" / "routines.json"
    routines.write_text(json.dumps([{"routine_id": "R"}]))
    step = SimpleNamespace(index=0, action="type", target=None, text="hunter2", timestamp=1.0,
                           instruction="log in", screenshot_path=None)
    recorder = SimpleNamespace(_running=False, start=lambda: None, stop=lambda: [step])
    monkeypatch.setitem(main.sys.modules, "engine.recorder",
                        SimpleNamespace(DemonstrationRecorder=lambda **_k: recorder))
    monkeypatch.setattr(main, "__file__", str(tmp_path / "main.py"))
    monkeypatch.setitem(main.FEATURES, "deepgram", False)
    monkeypatch.setattr("builtins.input", lambda _p: reply)
    main._record_mode("R")
    (recorded,) = json.loads(routines.read_text())[0]["demonstration"]
    assert recorded["text"] == saved and recorded["instruction"] == "log in"
