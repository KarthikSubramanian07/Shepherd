"""
Containment SSRF floor — the cloud browser must never reach internal/metadata
hosts, regardless of how permissive the domain allowlist is.
"""
import pytest

from services import policy_engine


def _blocked(url: str) -> bool:
    return policy_engine.check_containment("browser", url) is not None


def test_blocks_cloud_metadata_and_internal():
    assert _blocked("http://169.254.169.254/latest/meta-data/")   # AWS/GCP metadata
    assert _blocked("http://metadata.google.internal/")
    assert _blocked("http://localhost:8765/admin")
    assert _blocked("http://127.0.0.1/")
    assert _blocked("http://10.0.0.5/internal")
    assert _blocked("http://192.168.1.1/")


def test_blocks_non_web_schemes():
    assert _blocked("file:///etc/passwd")
    assert _blocked("gopher://internal/")


def test_allows_normal_public_sites():
    # Default allowlist is empty (permissive on domains) — public sites pass the
    # SSRF floor and the (empty) allowlist.
    assert not _blocked("https://example.com/page")
    assert not _blocked("https://www.berkeley.edu/research")


def test_host_match_is_not_naive_substring(monkeypatch):
    # With an allowlist set, a lookalike host must NOT pass via substring.
    monkeypatch.setattr(policy_engine, "_load",
                        lambda: {"containment": {"allowed_domains": ["example.com"]}})
    assert _blocked("https://evil-example.com.attacker.net/")   # not a subdomain
    assert not _blocked("https://app.example.com/")             # true subdomain


@pytest.mark.parametrize("url", [
    "169.254.169.254/latest/meta-data",      # no scheme
    "localhost:8765/admin", "127.0.0.1:8765",
    "http://localhost./", "http://app.localhost/",
    "http://2130706433/", "http://127.1/", "http://0x7f000001/", "http://0177.0.0.1/",
    "http://[::ffff:127.0.0.1]/", "http://[::1]/", "http://100.64.0.1/",
    "http:/127.0.0.1/", "http:\\\\127.0.0.1\\x", "http://127.0.\t0.1/", "HTTP://LOCALHOST/",
    "http://%31%32%37.0.0.1/", "http://user@127.0.0.1/", "http://１２７.0.0.1/",
    "javascript:alert(1)", "file:/etc/passwd", "http://", "http://[bad/",
])
def test_blocks_other_spellings_of_internal_addresses(url):
    assert _blocked(url)


@pytest.mark.parametrize("url", [
    "example.com/page", "example.com:8080/x", "http://8.8.8.8/", "https://cafe.fade/",
    "https://localhost.example.com/", "about:blank",
])
def test_still_allows_public_addresses(url):
    assert not _blocked(url)


def test_allowlist_covers_urls_without_a_scheme(monkeypatch):
    monkeypatch.setattr(policy_engine, "_load",
                        lambda: {"containment": {"allowed_domains": ["example.com"]}})
    assert _blocked("evil.com/x")
    assert not _blocked("app.example.com/x")


def test_policy_is_read_again_when_the_file_comes_back(tmp_path, monkeypatch):
    path = tmp_path / "policy.yaml"
    path.write_text("triggers: {payment: halt}")
    monkeypatch.setattr(policy_engine, "_POLICY_PATH", path)
    monkeypatch.setattr(policy_engine, "_policy", {})
    monkeypatch.setattr(policy_engine, "_policy_mtime", 0.0)
    assert policy_engine.evaluate_trigger("payment")["verdict"] == "halt"
    path.rename(tmp_path / "away")
    assert policy_engine.evaluate_trigger("payment")["verdict"] == "flag"
    (tmp_path / "away").rename(path)
    assert policy_engine.evaluate_trigger("payment")["verdict"] == "halt"


def test_policy_page_shows_the_rules_in_force(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from dashboard import server
    path = tmp_path / "strict.yaml"
    path.write_text("version: 7")
    monkeypatch.setattr(policy_engine, "_POLICY_PATH", path)
    assert TestClient(server.app).get("/api/policy").json() == {"version": 7}
