"""
Commands for agents that run in another process.

With a separate backend (scripts/serve.sh + scripts/agent.sh), a click on Halt or
Approve lands here while the agent that must obey is somewhere else. Agents poll
GET /api/control/next several times a second; whatever was clicked since their last
poll is handed over then. An agent that stopped polling counts as gone, so the
dashboard can say so instead of promising a stop that nobody will carry out.
"""
import threading
import time

ATTACHED_FOR_S = 5.0


class AgentLink:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._agents: dict[str, tuple[float, list[dict]]] = {}   # id -> (last poll, queue)

    def poll(self, agent_id: str) -> list[dict]:
        """Called by the agent: take everything queued for it."""
        with self._lock:
            _, queued = self._agents.get(agent_id, (0.0, []))
            self._agents[agent_id] = (time.monotonic(), [])
            return queued

    def attached(self) -> int:
        with self._lock:
            return len(self._live())

    def send(self, command: str, payload: dict, only_one: bool = False) -> bool:
        """Queue a command for every attached agent. With only_one, refuse unless
        exactly one is attached (for commands that make no sense for several)."""
        with self._lock:
            live = self._live()
            if not live or (only_one and len(live) != 1):
                return False
            for queued in live:
                queued.append({"command": command, "payload": payload})
            return True

    def _live(self) -> list[list[dict]]:
        cutoff = time.monotonic() - ATTACHED_FOR_S
        # Forget the dead, so a stop meant for an old run cannot hit a returning agent.
        self._agents = {k: v for k, v in self._agents.items() if v[0] >= cutoff}
        return [queued for _, queued in self._agents.values()]


agent_link = AgentLink()
