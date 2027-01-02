"""
What model-written code may do.

The model reads the screen, and anyone who can put text on that screen can try to talk
it into something. Its code therefore never runs as ordinary Python: it is parsed, and
only mouse, keyboard and timing calls with plain values are let through. There are no
imports, files, processes or attribute tricks to reach them by.

This is about code. It does not stop the agent from opening a terminal with the mouse
and typing into it; that is what the policy gate is for.
"""
import ast
import re
from typing import Optional

INPUT_VERBS = (
    "click", "doubleClick", "tripleClick", "rightClick", "middleClick",
    "moveTo", "moveRel", "move", "dragTo", "dragRel", "drag",
    "mouseDown", "mouseUp", "scroll", "hscroll", "vscroll",
    "press", "keyDown", "keyUp", "hotkey", "typewrite", "write",
)
_ATTRIBUTES = {
    "pyautogui": {*INPUT_VERBS, "sleep", "position", "size", "alert", "confirm", "prompt"},
    "time": {"sleep"},
    "pyperclip": {"copy"},
}
BUILTINS = {f.__name__: f for f in (range, len, int, float, str, round, min, max, abs, print)}

# Enough for the small helpers models write (a loop over keys, an offset), nothing that
# defines, imports, catches or loops without an end.
_ALLOWED = (
    ast.Module, ast.Expr, ast.Call, ast.keyword, ast.Name, ast.Load, ast.Store, ast.Constant,
    ast.Assign, ast.AugAssign, ast.For, ast.If, ast.Pass, ast.Tuple, ast.List, ast.Subscript,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
    ast.UnaryOp, ast.USub, ast.UAdd, ast.Not, ast.BoolOp, ast.And, ast.Or,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
    ast.JoinedStr, ast.FormattedValue,
)

# gui-agents' "switch to an open window" on Linux is a script around wmctrl, with the
# model's text pasted in unescaped. activate_app does the same job.
_LINUX_SWITCH = re.compile(
    r"import subprocess;\s*import difflib;.*?get_close_matches\('(?P<name>[^'\n]*)', window_titles",
    re.DOTALL)


class RefusedCode(ValueError):
    """The code asks for more than moving the mouse and pressing keys."""


def compile_agent_code(code: str):
    """Compiled code that is safe to exec with the engine's namespace, or RefusedCode."""
    switch = _LINUX_SWITCH.match(code.strip())
    if switch:
        code = f"activate_app({switch['name']!r})"
    tree = ast.parse(code, "<agent>")       # a SyntaxError is the caller's to handle
    tree.body = [s for s in tree.body if not _is_needless_import(s)]
    for node in ast.walk(tree):
        problem = _problem(node)
        if problem:
            raise RefusedCode(f"refused to run model code: {problem}")
    return compile(tree, "<agent>", "exec")


def _is_needless_import(stmt: ast.stmt) -> bool:
    """Imports of what is already in scope, including gui-agents' "import pyperclip, or
    else install it with pip and sudo", of which only the import is wanted."""
    if isinstance(stmt, ast.Try) and len(stmt.body) == 1 and not (stmt.orelse or stmt.finalbody):
        stmt = stmt.body[0]
    return isinstance(stmt, ast.Import) and all(
        a.name in _ATTRIBUTES and a.asname is None for a in stmt.names)


def _problem(node: ast.AST) -> Optional[str]:
    if isinstance(node, ast.Attribute):
        base = node.value.id if isinstance(node.value, ast.Name) else "?"
        if isinstance(node.ctx, ast.Load) and node.attr in _ATTRIBUTES.get(base, ()):
            return None
        return f"{base}.{node.attr}"
    if not isinstance(node, _ALLOWED):
        return type(node).__name__.lower()
    if isinstance(node, ast.Name):
        if node.id.startswith("__"):
            return node.id
        if isinstance(node.ctx, ast.Store) and node.id in _ATTRIBUTES:
            return f"replacing {node.id}"
    return None
