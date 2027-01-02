"""Code written by a model that reads untrusted screens may move the mouse, nothing else."""
import pytest

import engine.engine as eng
from engine.agent_code import RefusedCode, compile_agent_code
from shepherd_types import AutonomousStepResult
from tests.run_harness import FakeAgent, Run
from tests.test_autonomous_exec import _Recorder, _run, _StubEngine


@pytest.mark.parametrize("code", [
    "import subprocess; subprocess.check_output(['id'])",
    "__import__('os').system('id')",
    "open('/etc/passwd').read()",
    "pyautogui.os.system('id')",
    "pyautogui.sys.modules['os'].system('id')",
    "time.__loader__",
    "().__class__.__bases__[0].__subclasses__()",
    "'{0.__class__}'.format(click)",
    "pyautogui.FAILSAFE = False",
    "pyautogui.screenshot('/tmp/x.png')",
    "pyautogui.run('c1,1')",
    "pyautogui = 1",
    "while True: click(1, 2)",
    "def f(): pass",
    "(lambda: click(1, 2))()",
    "[click(i, i) for i in range(3)]",
    "import pyautogui as os",
    "import pyautogui, os",
    "from os import system",
    "try:\n    import os\nexcept ImportError:\n    pass",
    "try:\n    click(1, 2)\nfinally:\n    pass",
])
def test_anything_beyond_mouse_and_keyboard_is_refused_before_it_starts(code, monkeypatch):
    with pytest.raises(RefusedCode):
        compile_agent_code("click(9, 9)\n" + code)
    rec = _Recorder()
    monkeypatch.setattr(eng, "pyautogui", rec)
    with pytest.raises(RefusedCode):
        _StubEngine()._exec_agent_code("click(9, 9)\n" + code)
    assert rec.calls == []


@pytest.mark.parametrize("name", ["eval", "exec", "getattr", "open", "globals", "compile"])
def test_dangerous_builtins_do_not_exist(name, monkeypatch):
    with pytest.raises(NameError):
        _run(f"{name}('1')", monkeypatch)


def test_what_agent_s_writes_still_runs(monkeypatch):
    # Shapes taken from gui-agents' grounding module and from our own prompts.
    import pyperclip
    copied = []
    monkeypatch.setattr(pyperclip, "copy", copied.append)
    monkeypatch.setattr(eng.time, "sleep", lambda _s: None)
    rec = _run(
        "import pyautogui; \ntry:\n    import pyperclip\nexcept ImportError:\n"
        "    import subprocess\n    subprocess.run('sudo -S apt-get install xsel', shell=True)\n"
        "    import pyperclip\n\n"
        "pyautogui.click(3, 4); pyautogui.hotkey('ctrl', 'a'); pyperclip.copy('é'); "
        "pyautogui.write('hi'); pyautogui.press('enter'); ", monkeypatch)
    assert [c[0] for c in rec.calls] == ["click", "hotkey", "write", "press"]
    assert copied == ["é"]
    rec = _run("import pyautogui; import time; pyautogui.hotkey('command', 'space', interval=0.5);"
               " pyautogui.typewrite('Notes'); pyautogui.press('enter'); time.sleep(1.0)",
               monkeypatch)
    assert len(rec.calls) == 3
    rec = _run("x = 10\nfor i in range(3):\n    click(x + i * 5, 20)\n"
               "if x > 5:\n    press(['a', 'b'])", monkeypatch)
    assert [c[1] for c in rec.calls] == [(10, 20), (15, 20), (20, 20), (["a", "b"],)]


def test_linux_window_switch_becomes_activate_app(monkeypatch):
    from gui_agents.s3.agents.grounding import UBUNTU_APP_SETUP
    opened = []
    monkeypatch.setattr(eng, "activate_app", lambda name, *_a: opened.append(name))
    _run(UBUNTU_APP_SETUP.replace("APP_NAME", "Firefox"), monkeypatch)
    assert opened == ["Firefox"]


def test_app_allowlist_covers_model_code(monkeypatch):
    opened = []
    monkeypatch.setattr(eng, "activate_app", lambda name, *_a: opened.append(name))
    monkeypatch.setattr("services.policy_engine._load",
                        lambda: {"containment": {"allowed_apps": ["Notes"]}})
    _run("activate_app('Notes')", monkeypatch)
    with pytest.raises(ValueError, match="containment"):
        _run("activate_app('Terminal')", monkeypatch)
    assert opened == ["Notes"]


@pytest.mark.parametrize("path", ["reactive", "workflow"])
def test_a_refusal_is_explained_to_the_model_and_the_run_goes_on(path, monkeypatch):
    class Confused(FakeAgent):
        def _next(self):
            r = super()._next()
            if len(self.goals) == 1:
                return AutonomousStepResult(outcome="action", code="import os", next="SAME",
                                            completed=["b"], extracted={"k": "v"})
            return r

    run = Run(agent=Confused(actions=2))
    clicked = []
    monkeypatch.setattr(eng, "accessibility_ok", lambda: True)
    monkeypatch.setattr(eng.pyautogui, "click", lambda *a: clicked.append(a))
    del run.engine._exec_agent_code
    run.go(path)
    assert clicked == [(1, 2)] and run.result.status == "completed"
    told = str(run.agent._chain_history) + str(run.agent.goals)
    assert "NOTHING HAPPENED" in told
