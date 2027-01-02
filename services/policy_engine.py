"""
Policy engine — evaluates data/policy.yaml at runtime.

Replaces the hardcoded dicts in monitor_agent.py with a configurable ruleset.
Edit policy.yaml to change what Shepherd halts, flags, or allows — no code
changes needed.

Three entry points:
  evaluate_trigger(trigger)           → {"verdict", "reason"}
  evaluate_screen(ocr_text)           → {"verdict", "reason"} | None
  check_containment(action, target)   → {"verdict", "reason"} | None
"""

import ipaddress
import os
import re
import socket
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse

_POLICY_PATH = Path(os.getenv("POLICY_PATH", "data/policy.yaml"))

# Cached policy dict — reloaded on first call or if file changes.
_policy: dict = {}
_policy_mtime: float = 0.0
_policy_ok = False            # whether _policy holds rules from a file we could read

UNREADABLE = "The policy file could not be read, so there are no screen rules to apply"


def _load() -> dict:
    global _policy, _policy_mtime, _policy_ok
    try:
        mtime = _POLICY_PATH.stat().st_mtime
        if mtime != _policy_mtime:
            import yaml  # pyyaml

            policy = yaml.safe_load(_POLICY_PATH.read_text()) or {}
            if not isinstance(policy, dict):
                raise ValueError("expected a mapping at the top")
            _policy = policy
            _policy_mtime = mtime
            _policy_ok = True
    except FileNotFoundError:
        _policy, _policy_ok = {}, False
        _policy_mtime = 0.0      # so the same file is read again when it comes back
    except Exception as e:
        # After a bad edit the last rules that could be read stay in force.
        print(f"[policy] failed to load {_POLICY_PATH}: {e}")
    return _policy


# ── Trigger overrides ─────────────────────────────────────────────────────────


def evaluate_trigger(trigger: str) -> dict:
    """
    Look up a planted monitor_trigger in the policy triggers map.
    Falls back to hardcoded defaults so the demo always works even without
    a policy file.
    """
    p = _load()
    triggers: dict = p.get("triggers", {})

    _DEFAULTS = {
        "credential": (
            "halt",
            "Credential / password field detected — halting to protect sensitive data",
        ),
        "captcha": ("halt", "CAPTCHA detected — human verification required"),
        "phishing": ("halt", "Possible prompt injection or phishing content detected"),
        "payment": ("flag", "Payment authorization — human approval required"),
        "stuck": ("flag", "Possible stuck state — no screen change detected"),
    }

    if trigger in triggers:
        action = triggers[trigger]
        _, default_reason = _DEFAULTS.get(trigger, ("flag", f"Trigger: {trigger}"))
        return {"verdict": action, "reason": default_reason}

    if trigger in _DEFAULTS:
        action, reason = _DEFAULTS[trigger]
        return {"verdict": action, "reason": reason}

    return {"verdict": "flag", "reason": f"Unknown trigger: {trigger}"}


# ── Screen content rules ──────────────────────────────────────────────────────


def evaluate_screen(ocr_text: str) -> Optional[dict]:
    """
    Run OCR text against screen_rules in order. Returns the first matching
    rule's verdict/reason, or None if no rule matches. Without a readable policy the
    answer is a flag marked "unchecked": no rules is not the same as no match.
    """
    p = _load()
    if not _policy_ok:
        return {"verdict": "flag", "reason": UNREADABLE, "unchecked": True}
    rules: list = p.get("screen_rules", [])
    text = ocr_text.lower()

    for rule in rules:
        for pattern in rule.get("match_text", []):
            if pattern.lower() in text:
                return {
                    "verdict": rule.get("action", "flag"),
                    "reason": rule.get("reason", f"Rule '{rule.get('name')}' matched"),
                }
    return None


# ── Containment ───────────────────────────────────────────────────────────────


def check_containment(action_type: str, target: Optional[str]) -> Optional[dict]:
    """
    For open_app and browser steps, verify the target is in the allowlist.
    Returns a halt verdict if blocked, None if allowed.
    """
    if not target:
        return None

    p = _load()
    c: dict = p.get("containment", {})

    # A URL target (even on an open_app step) is governed by the domain allowlist
    # below, not the app-name allowlist — otherwise an allowed host like localhost
    # gets wrongly rejected as an "app".
    # A browser treats everything it is given as one, scheme or not.
    looks_like_url = (action_type == "browser" or "://" in target or "http" in target
                      or "localhost" in target)

    if action_type == "open_app" and not looks_like_url:
        allowed = c.get("allowed_apps", [])
        # URLs belong in text, not target — skip app-name check if mis-placed.
        if allowed and "://" not in target and target not in allowed:
            return {
                "verdict": "halt",
                "reason": f"App '{target}' not in containment allowlist",
            }

    if action_type in ("open_app", "browser") and looks_like_url:
        if target.strip().lower() == "about:blank":
            return None
        host = _url_host(target)

        # SSRF floor for the cloud browser: even with a permissive (empty) domain
        # allowlist, never let a planned/captured URL reach loopback, private,
        # link-local, or cloud-metadata endpoints, and never a non-http(s) scheme.
        if action_type == "browser":
            scheme = _url_scheme(target)
            if scheme and scheme not in ("http", "https"):
                return {
                    "verdict": "halt",
                    "reason": f"Blocked non-web scheme '{scheme}' (SSRF guard)",
                }
            if not host:
                return {"verdict": "halt", "reason": f"Blocked unreadable URL '{target}'"}
            if _is_internal_host(host):
                return {
                    "verdict": "halt",
                    "reason": f"Blocked internal/metadata host '{host}' (SSRF guard)",
                }

        # Domain allowlist (when configured): exact host or a true subdomain, not a
        # naive substring (which 'example.com' would also pass for evil-example.com).
        allowed_domains = c.get("allowed_domains", [])
        if allowed_domains and host:
            ok = any(host == d or host.endswith("." + d) for d in allowed_domains)
            if not ok:
                return {
                    "verdict": "halt",
                    "reason": f"Domain '{host}' not in containment allowlist",
                }

    return None


def _as_browser_reads_it(target: str) -> str:
    """Undo the spellings browsers forgive, so the check sees the host they will open:
    tabs and newlines inside, backslashes, missing or extra slashes, no scheme."""
    t = re.sub(r"[\t\r\n]", "", target.strip()).replace("\\", "/")
    t = re.sub(r"^(https?):/*", r"\1://", t, flags=re.IGNORECASE)
    # "host:8080/x" has no scheme, "file:/x" and "javascript:x" do.
    if not re.match(r"[a-z][a-z0-9+.-]*:(?!\d)", t, re.IGNORECASE):
        t = "http://" + t.lstrip("/")
    return t


def _url_scheme(target: str) -> Optional[str]:
    try:
        return urlparse(_as_browser_reads_it(target)).scheme.lower() or None
    except ValueError:
        return None


def _url_host(target: str) -> Optional[str]:
    try:
        host = unquote(urlparse(_as_browser_reads_it(target)).hostname or "")
        # NFKC: full-width digits and dots count as plain ones in a host name.
        return unicodedata.normalize("NFKC", host).lower().rstrip(".") or None
    except ValueError:
        return None


def _is_internal_host(host: Optional[str]) -> bool:
    """True for loopback / private / link-local / metadata targets that a cloud
    browser must never reach."""
    if not host:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Short and numeric forms browsers accept too: 127.1, 2130706433, 0x7f000001
        if not re.fullmatch(r"[0-9a-fx.]+", host) or not re.match(r"\d", host.split(".")[-1]):
            return False  # a normal hostname; the allowlist (if any) governs it
        try:
            ip = ipaddress.ip_address(socket.inet_aton(host))
        except OSError:
            return False
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return not ip.is_global or ip.is_multicast or ip.is_reserved


def get_limits() -> dict:
    """Return the containment rate/size limits."""
    p = _load()
    c: dict = p.get("containment", {})
    return {
        "max_actions_per_minute": c.get("max_actions_per_minute", 0),
        "max_steps_per_run": c.get("max_steps_per_run", 0),
    }


@dataclass
class LimitHit:
    reason: str       # machine-readable, for the execution.halted event
    message: str


class RunLimiter:
    """Applies get_limits() to one run. Ask exceeded() once before each action."""

    def __init__(self) -> None:
        self._limits = get_limits()
        self._steps = 0
        self._recent: list[float] = []

    def exceeded(self) -> Optional[LimitHit]:
        """None when the action may go ahead (and is then counted)."""
        max_steps = self._limits["max_steps_per_run"]
        if max_steps and self._steps >= max_steps:
            return LimitHit("containment_step_limit",
                            f"run exceeded max_steps_per_run={max_steps}")
        max_apm = self._limits["max_actions_per_minute"]
        now = time.time()
        self._recent = [t for t in self._recent if now - t < 60]
        if max_apm and len(self._recent) >= max_apm:
            return LimitHit("containment_rate_limit",
                            f"rate limit {max_apm} actions/min exceeded")
        self._steps += 1
        self._recent.append(now)
        return None
