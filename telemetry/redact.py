"""
Keep what the agent types out of logs, traces and crash reports.

Agent code such as ``type_text('...')`` holds whatever is being entered: passwords,
card numbers, private messages. Coordinates, key names and app names stay readable, so
a log still shows what happened. Free text the model writes about its work (its
reasoning) is not covered: nothing marks which words in it are secret.
"""
import ast
import re

MASK = "***"

# Calls whose text arguments name a key or an app, not something entered.
_PLAIN = frozenset({"hotkey", "press", "keyDown", "keyUp", "activate_app"})
_SECRET_NAME = re.compile(r"passw|secret|token|api_?key|credential|cvv|ssn|card_?num|\bpin\b",
                          re.IGNORECASE)


def redact_code(code: str) -> str:
    """The same code with every string masked, except key and app names."""
    if not code:
        return code
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return f"<{len(code)} characters that are not valid code, withheld>"
    keep: set[int] = set()      # key and app names, and parts inside an f-string
    texts = []
    for node in ast.walk(tree):          # parents come before their children
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name in _PLAIN:
                keep.update(id(a) for a in node.args)
        is_text = isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes))
        if isinstance(node, ast.JoinedStr):
            keep.update(id(inner) for inner in ast.walk(node) if inner is not node)
            is_text = True
        if is_text and id(node) not in keep:
            texts.append(node)

    lines = code.encode().split(b"\n")
    # Last first, so the positions of earlier ones stay valid.
    for n in sorted(texts, key=lambda n: (n.lineno, n.col_offset), reverse=True):
        start, end = n.lineno - 1, n.end_lineno - 1
        lines[start:end + 1] = [lines[start][:n.col_offset] + repr(MASK).encode()
                                + lines[end][n.end_col_offset:]]
    return b"\n".join(lines).decode(errors="replace")


def redact_variables(variables: dict) -> dict:
    """Run variables with the values of secret-sounding names masked."""
    return {k: MASK if v and _SECRET_NAME.search(str(k)) else v
            for k, v in (variables or {}).items()}
