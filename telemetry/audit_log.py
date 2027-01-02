"""
Tamper-evident audit log — hash-chain backed JSONL.

Every action the engine takes, every stop and every human decision is appended here.
Each entry includes the SHA-256 hash of itself (excluding the hash field) and the hash
of the previous entry, forming a chain: changing, inserting or removing an entry
breaks it, and verify_chain() says where.

A chain alone cannot show that entries were cut off its END, so the number of entries
and the last hash are also kept in a second file, the head (<log>.head).

What this catches: edits, removals anywhere, a shortened or deleted log.
What it cannot catch: someone who can write both files and recomputes them together,
or deletes both. The hashes are not keyed and nothing leaves this machine. Evidence
against the machine's own administrator needs a copy of the head kept elsewhere.

Format (one JSON object per line):
  {
    "seq":        <int>,          # monotonic sequence number
    "run_id":     <str>,
    "step_index": <int>,
    "action":     <str>,
    "target":     <str|null>,
    "status":     <str>,          # completed|failed|halted|approved|...
    "duration_ms":<int>,
    "ts":         <float>,        # Unix timestamp
    "prev_hash":  <str>,          # hash of previous entry ("0"*64 for genesis)
    "hash":       <str>           # SHA-256 of this entry (prev_hash included, hash excluded)
  }
"""
import contextlib
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Optional

try:
    import fcntl
except ImportError:        # Windows: safe between threads, not between processes
    fcntl = None

_LOG_PATH = Path(os.getenv("AUDIT_LOG_PATH", "data/audit.jsonl"))
_GENESIS = "0" * 64

# Multi-agent safety: many agent workers, and sometimes several processes, append to
# one global ledger. Reading the last entry, writing the next one and moving the head
# must happen as one step, otherwise two writers chain onto the same entry and fork
# the log. Appends happen at step boundaries, off the click path.
_lock = threading.Lock()


def _sidecar(suffix: str) -> Path:
    return _LOG_PATH.with_name(_LOG_PATH.name + suffix)


@contextlib.contextmanager
def _exclusive():
    with _lock:
        _LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(_sidecar(".lock"), "w") as f:
            if fcntl:
                fcntl.flock(f, fcntl.LOCK_EX)
            yield                      # closing the file releases the lock


def _entry_hash(entry: dict) -> str:
    """SHA-256 of the entry with the 'hash' field excluded, keys sorted."""
    payload = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _parse(line: bytes) -> Optional[dict]:
    try:
        entry = json.loads(line)
        return entry if isinstance(entry, dict) and "hash" in entry else None
    except ValueError:
        return None


# ── the head: how long the log should be ────────────────────────────────────────

def _read_head() -> Optional[dict]:
    try:
        text = _sidecar(".head").read_text()
    except FileNotFoundError:
        return None
    try:
        head = json.loads(text)
        if isinstance(head["count"], int) and isinstance(head["last_hash"], str):
            return head
    except (ValueError, KeyError, TypeError):
        pass
    # Written in one step, so a crash does not leave it like this.
    return {"count": 0, "last_hash": _GENESIS, "gap": "the head file is damaged"}


def _write_head(head: dict) -> None:
    tmp = _sidecar(".head.tmp")
    with open(tmp, "w") as f:
        json.dump(head, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, _sidecar(".head"))


def _gap(head: Optional[dict], hashes: list) -> Optional[str]:
    """How the log falls short of what the head remembers, or None. The log may be
    ahead: a crash can hit between writing an entry and moving the head."""
    if head is None:
        return None
    if head.get("gap"):
        return head["gap"]
    n = head["count"]
    if len(hashes) < n:
        return f"{n - len(hashes)} of {n} entries are missing from the end"
    if n and hashes[n - 1] != head.get("last_hash"):
        return f"entry {n} is not the one that was written"
    return None


# ── writing ─────────────────────────────────────────────────────────────────────

def _last_line() -> bytes:
    """The final line, read from the end so the cost does not grow with the log."""
    try:
        with open(_LOG_PATH, "rb") as f:
            size = f.seek(0, os.SEEK_END)
            tail, pos = b"", size
            while pos > 0 and tail.rstrip(b"\n").count(b"\n") == 0:
                step = min(8192, pos)
                pos -= step
                f.seek(pos)
                tail = f.read(step) + tail
            return tail.rstrip(b"\n").split(b"\n")[-1] + (b"\n" if tail.endswith(b"\n") else b"")
    except FileNotFoundError:
        return b""


def _write_entry(fields: dict, head: dict) -> dict:
    """Append one entry after the head and return the new head (caller holds the lock)."""
    entry = {"seq": head["next_seq"], **fields, "prev_hash": head["last_hash"]}
    entry["hash"] = _entry_hash(entry)
    with open(_LOG_PATH, "ab") as f:
        f.write(json.dumps(entry).encode() + b"\n")
        f.flush()
        os.fsync(f.fileno())
    head = {**head, "count": head["count"] + 1, "next_seq": head["next_seq"] + 1,
            "last_hash": entry["hash"]}
    _write_head(head)
    return head


def _current_head() -> dict:
    """Where the next entry goes (caller holds the lock). Normally the stored head; the
    whole log is read only when the two disagree."""
    head, last = _read_head(), _last_line()
    if head and "next_seq" in head:
        if not last and not head["count"]:
            return head
        entry = _parse(last) if last.endswith(b"\n") else None
        if entry and entry["hash"] == head["last_hash"]:
            return head
    return _reconcile(head)


def _reconcile(head: Optional[dict]) -> dict:
    """First use, a crash or a cut log: work out the head from the log itself."""
    try:
        data = _LOG_PATH.read_bytes()
    except FileNotFoundError:
        data = b""
    lines = data.split(b"\n")
    torn = lines.pop()                       # b"" when the file ends in a newline
    if torn and _parse(torn):                # complete entry, only its newline is missing
        lines.append(torn)
        torn = b""
        with open(_LOG_PATH, "ab") as f:
            f.write(b"\n")
    if torn:
        # A crash stopped a write half-way. Keep the fragment, but out of the chain.
        with open(_sidecar(".torn"), "ab") as f:
            f.write(torn + b"\n")
        with open(_LOG_PATH, "r+b") as f:
            f.truncate(len(data) - len(torn))

    entries = [_parse(l) for l in lines if l.strip()]
    gap = _gap(head, [e and e["hash"] for e in entries])
    last = entries[-1] if entries and entries[-1] else {}
    new = {"count": len(entries), "next_seq": last.get("seq", len(entries) - 1) + 1,
           "last_hash": last.get("hash", _GENESIS)}
    if gap:
        # Remembered for good: appending must not make a shortened log look whole.
        new["gap"] = f"{gap} (noticed {time.strftime('%Y-%m-%d %H:%M:%S')})"
        print(f"[audit] WARNING: {_LOG_PATH} was altered: {gap}")
    if torn:
        new = _write_entry(_fields("", -1, "audit.recovered", "completed", 0, time.time()), new)
    return new


def _fields(run_id, step_index, action, status, duration_ms, ts,
            target=None, extra=None, agent_id=None) -> dict:
    return {
        "run_id":     run_id,
        "agent_id":   agent_id,
        "step_index": step_index,
        "action":     action,
        "target":     target,
        "status":     status,
        "duration_ms": duration_ms,
        "ts":         round(ts, 4),
        **(extra or {}),
    }


def append(
    run_id: str,
    step_index: int,
    action: str,
    status: str,
    duration_ms: int,
    ts: float,
    target: Optional[str] = None,
    extra: Optional[dict] = None,
    agent_id: Optional[str] = None,
) -> str:
    """Append one entry to the audit log. Returns its hash, "" if it was not written.

    Safe across threads and processes (see _lock). Each entry is tagged with
    ``agent_id`` so a multi-agent ledger stays attributable while remaining one
    verifiable chain.
    """
    try:
        with _exclusive():
            fields = _fields(run_id, step_index, action, status, duration_ms, ts,
                             target, extra, agent_id)
            return _write_entry(fields, _current_head())["last_hash"]
    except Exception as e:
        print(f"[audit] write failed (non-fatal): {e}")
        return ""


# ── reading ─────────────────────────────────────────────────────────────────────

def read_all(limit: int = 500) -> list:
    """Return up to `limit` most recent audit entries (newest last)."""
    try:
        lines = _LOG_PATH.read_bytes().splitlines()
    except OSError:
        return []
    return [e for e in map(_parse, lines[-limit:]) if e]


def verify_chain() -> dict:
    """
    Walk the entire log and verify:
      1. Each entry's hash matches its content.
      2. Each entry's prev_hash matches the previous entry's hash.
      3. The log is at least as long as the head file remembers.

    Returns:
      {"valid": bool, "entries": int, "tampered_at": int|None, "reason": str}
    """
    try:
        with _exclusive():
            head = _read_head()
            data = _LOG_PATH.read_bytes() if _LOG_PATH.exists() else b""
    except Exception as e:
        return {"valid": False, "entries": 0, "tampered_at": None, "reason": str(e)}

    lines = data.split(b"\n")
    torn = lines.pop()
    if torn and _parse(torn):
        lines.append(torn)
        torn = b""
    lines = [l for l in lines if l.strip()]

    def result(valid: bool, at: Optional[int], reason: str) -> dict:
        return {"valid": valid, "entries": len(lines), "tampered_at": at, "reason": reason}

    prev, hashes = _GENESIS, []
    for i, line in enumerate(lines):
        e = _parse(line)
        if e is None:
            return result(False, i, f"Unreadable entry at line {i}")
        if e["hash"] != _entry_hash(e):
            return result(False, i, f"Hash mismatch at seq {e.get('seq', i)}")
        if e.get("prev_hash") != prev:
            return result(False, i, f"Chain broken at seq {e.get('seq', i)}")
        prev = e["hash"]
        hashes.append(prev)

    gap = _gap(head, hashes)
    if gap:
        return result(False, None, f"Log was cut: {gap}")
    if head is None:
        return result(True, None, "no log yet" if not lines else
                      "chain intact, but there is no head file, so a cut at the end "
                      "would not show")
    if torn:
        return result(True, None, "chain intact; a crash left a half-written line, "
                                  "which the next entry will set aside")
    return result(True, None, "chain intact")
