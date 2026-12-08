import pytest


@pytest.fixture(autouse=True)
def _testclient_host(monkeypatch):
    """FastAPI's TestClient sends "Host: testserver"; the local app only answers to names it knows (DNS rebinding
    guard), so tests allow that one name. test_security.py clears this to test the guard itself."""
    monkeypatch.setenv("PRICELENS_ALLOWED_HOSTS", "testserver")
