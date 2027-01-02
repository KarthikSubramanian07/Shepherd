"""
The dashboard can start goals and approve gates and has no login, so a web page open
in a browser on the same machine must not be able to talk to it.
"""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from dashboard import server


@pytest.fixture
def client():
    with TestClient(server.app, base_url="http://localhost:8765") as c:
        yield c
    while not server._pending_intents.empty():
        server._pending_intents.get_nowait()


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://localhost.evil.example"])
def test_foreign_pages_cannot_queue_goals_or_approve(client, origin):
    # text/plain is what a page can send without the browser asking us first.
    headers = {"Origin": origin, "Content-Type": "text/plain"}
    r = client.post("/api/intent", content='{"text": "open terminal"}', headers=headers)
    assert r.status_code == 403
    assert server._pending_intents.empty()
    assert client.post("/api/control/approve", headers=headers).status_code == 403


def test_foreign_pages_cannot_listen_to_the_event_stream(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={"Origin": "https://evil.example",
                                                      "Host": "localhost:8765"}):
            pass


def test_rebound_dns_name_is_refused(client):
    assert client.get("/api/status", headers={"Host": "evil.example"}).status_code == 403


def test_cross_site_get_cannot_take_goals_off_the_queue(client):
    client.post("/api/intent", json={"text": "mine"})
    r = client.get("/api/intent/next", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    assert client.get("/api/intent/next").json() == {"text": "mine"}


@pytest.mark.parametrize("headers", [
    {},                                       # curl, the agent's forwarder, Next.js proxy
    {"Origin": "http://localhost:3000"},      # the Control Hub
    {"Origin": "http://127.0.0.1:3000", "Sec-Fetch-Site": "cross-site"},
    {"Origin": "https://hub.example"},        # listed in CORS_ALLOW_ORIGINS
])
def test_own_clients_still_work(client, headers):
    assert client.post("/api/intent", json={"text": "ok"}, headers=headers).status_code == 200
    with client.websocket_connect("/ws", headers={**headers, "Host": "localhost:8765"}):
        pass


def test_bracketed_ipv6_and_trailing_dot_hosts(client):
    assert client.get("/api/status", headers={"Host": "[::1]:8765"}).status_code == 200
    assert client.get("/api/status", headers={"Host": "localhost.:8765"}).status_code == 200


def test_suspended_run_is_still_shown_as_halted(monkeypatch):
    monkeypatch.setattr(server, "_state", dict(server._state))
    for status, shown in (("suspended", "halted"), ("aborted", "idle"), ("completed", "idle")):
        server._track_state({"type": "execution.start", "data": {"run_id": "r"}})
        server._track_state({"type": "execution.complete", "data": {"status": status}})
        assert server._state["status"] == shown
