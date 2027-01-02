"""With COORDINATOR_TOKEN set, nothing but the landing and health pages is public."""
import logging.config

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from coordinator import server

_PUBLIC = {"/", "/api/health"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(server, "COORDINATOR_TOKEN", "s3cret")
    monkeypatch.setattr(server, "hub", server.Hub())
    conn = server.AgentConn(agent_id="a1", name="n", host="h", ws=None, last_frame="JPEG")
    server.hub.agents["a1"] = conn
    return TestClient(server.app)


def _http_routes():
    def walk(routes, prefix=""):
        for r in routes:
            if isinstance(r, APIRoute):
                for m in r.methods:
                    yield m, r.path
    yield from walk(server.app.routes)
    if server.deepgram_router is not None:
        yield from walk(server.deepgram_router.routes)


def test_every_route_needs_the_token(client):
    checked = 0
    for method, path in set(_http_routes()):
        if path in _PUBLIC:
            continue
        url = path.replace("{agent_id}", "a1")
        assert client.request(method, url).status_code == 401, f"{method} {path}"
        assert client.request(method, url, params={"token": "wrong"}).status_code == 401
        checked += 1
    assert checked >= 8


def test_screen_and_roster_open_with_the_token(client):
    assert client.get("/api/agents", params={"token": "s3cret"}).json()[0]["id"] == "a1"
    bearer = {"Authorization": "Bearer s3cret"}
    assert client.get("/api/agents/a1/screen", headers=bearer).json()["data"] == "JPEG"


def test_no_token_configured_stays_open(client, monkeypatch):
    monkeypatch.setattr(server, "COORDINATOR_TOKEN", "")
    assert client.get("/api/agents").status_code == 200


def test_token_is_not_written_to_the_log(capfd):
    logging.config.dictConfig(server._log_config())
    try:
        logging.getLogger("uvicorn.error").info(
            '%s - "WebSocket %s" [accepted]', ("1.2.3.4", 5), "/ui?token=TOPSECRET&code=ABC")
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", "/api/agents?code=A&token=TOPSECRET",
            "1.1", 200)
    finally:
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            logging.getLogger(name).handlers.clear()
    out = "".join(capfd.readouterr())
    assert "TOPSECRET" not in out
    assert out.count("token=***") == 2 and "code=ABC" in out
