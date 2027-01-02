"""
Event forwarder — streams an agent process's event_bus events to a SEPARATE,
persistent backend (set BACKEND_URL). This lets the dashboard/API run as its own
long-lived process while agents come and go: the backend keeps showing graphs,
runs, and live activity even after an agent exits.

Fire-and-forget over HTTP and OFF the click path: the event_bus subscriber only
enqueues (never blocks), and a daemon worker POSTs to <backend>/api/ingest.
"""
import queue
import threading
import time
import uuid

from dashboard.events import event_bus

_q: "queue.Queue[dict]" = queue.Queue(maxsize=10000)
_started = False
_lock = threading.Lock()


def start_forwarding(backend_url: str) -> None:
    """Begin streaming local events to a persistent backend. Idempotent."""
    global _started
    with _lock:
        if _started or not backend_url:
            return
        _started = True

    ingest = backend_url.rstrip("/") + "/api/ingest"

    def _enqueue(message: dict) -> None:
        try:
            _q.put_nowait(message)
        except queue.Full:
            pass  # drop under backpressure — never block the agent

    def _worker() -> None:
        import httpx
        with httpx.Client(timeout=2.0) as client:
            while True:
                msg = _q.get()
                try:
                    client.post(ingest, json=msg)
                except Exception:
                    pass  # backend down / slow is non-fatal to the agent
                finally:
                    _q.task_done()

    threading.Thread(target=_worker, name="event-forwarder", daemon=True).start()
    event_bus.subscribe(_enqueue)
    print(f"[forwarder] streaming events → {ingest}")


_polling = False


def start_intent_polling(backend_url: str, intent_queue, interval: float = 1.0) -> None:
    """
    Poll a persistent backend for goals submitted from the frontend and drop them
    into this agent's intent queue. This is the reverse channel that lets a
    separately-running backend drive a separately-spun-up agent (the backend can't
    reach the agent's in-process queue directly). Idempotent.
    """
    global _polling
    with _lock:
        if _polling or not backend_url:
            return
        _polling = True

    url = backend_url.rstrip("/") + "/api/intent/next"

    def _poll() -> None:
        import httpx
        with httpx.Client(timeout=5.0) as client:
            while True:
                try:
                    text = (client.get(url).json() or {}).get("text")
                    if text:
                        intent_queue.put(text)
                except Exception:
                    pass  # backend down / slow is non-fatal
                time.sleep(interval)

    threading.Thread(target=_poll, name="intent-poller", daemon=True).start()
    print(f"[forwarder] polling for goals ← {url}")


_control_polling = False


def start_control_polling(backend_url: str, engine, intent_queue,
                          interval: float = 0.25) -> None:
    """
    Carry out what a human clicks on a persistent backend: approve, halt, override,
    steer, pause. Without this the clicks end in the backend process and the agent
    never hears about them. Idempotent.
    """
    global _control_polling
    with _lock:
        if _control_polling or not backend_url:
            return
        _control_polling = True

    from services.relay_client import RelayClient
    apply = RelayClient(engine, intent_queue)._apply_command
    url = backend_url.rstrip("/") + "/api/control/next"
    agent = uuid.uuid4().hex

    def _poll() -> None:
        import httpx
        reachable = True
        with httpx.Client(timeout=5.0) as client:
            while True:
                try:
                    r = client.get(url, params={"agent": agent})
                    r.raise_for_status()
                    commands = r.json()["commands"]
                    reachable = True
                except Exception as e:
                    if reachable:
                        print(f"[forwarder] Halt and Approve from the dashboard are not "
                              f"reaching this agent: {e}")
                    reachable, commands = False, []
                for c in commands:
                    try:
                        apply(c.get("command"), c.get("payload") or {})
                    except Exception as e:
                        print(f"[forwarder] command {c.get('command')!r} failed: {e}")
                time.sleep(interval)

    threading.Thread(target=_poll, name="control-poller", daemon=True).start()
    print(f"[forwarder] taking halt/approve/steer from {url}")
