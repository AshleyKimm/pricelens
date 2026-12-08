"""Security regression tests (Dec 2026 review): one test per defect found, plus checks on the existing defenses.
No network, no API calls."""
import pytest
from fastapi.testclient import TestClient
from helpers import signed_in

from pricelens import accounts as A
from pricelens import db
from pricelens.web.app import create_app


@pytest.fixture
def root(tmp_path):
    db.connect(tmp_path / "data" / "pricelens.db").close()
    return tmp_path


@pytest.fixture
def app(root):
    return create_app("local", root=root)


def _gid(client, name="Trip"):
    r = client.post("/groups", data={"name": name, "currency": "USD"}, follow_redirects=False)
    return int(r.headers["location"].split("/groups/")[1].split("?")[0])


# --- 1. DNS rebinding: a web page whose domain re-resolves to 127.0.0.1 must not reach the local app ---------

def test_local_app_refuses_unknown_host_names(root, monkeypatch):
    monkeypatch.delenv("PRICELENS_ALLOWED_HOSTS", raising=False)
    app = create_app("local", root=root)
    evil = TestClient(app, base_url="http://evil.example:8001")
    r = evil.post("/register", data={"username": "attacker", "password": "password123",
                                     "password2": "password123"}, headers={"origin": "http://evil.example:8001"})
    assert r.status_code == 400
    assert evil.get("/login").status_code == 400
    conn = db.connect(root / "data" / "pricelens.db")
    assert A.first_user_id(conn) is None                            # nobody claimed the data
    conn.close()


@pytest.mark.parametrize("base", ["http://localhost:8001", "http://127.0.0.1:8001", "http://[::1]:8001",
                                  "http://192.168.1.20:8001"])
def test_local_app_accepts_localhost_and_ip_addresses(root, monkeypatch, base):
    monkeypatch.delenv("PRICELENS_ALLOWED_HOSTS", raising=False)
    assert TestClient(create_app("local", root=root), base_url=base).get("/login").status_code == 200


def test_extra_host_names_can_be_allowed(root, monkeypatch):
    monkeypatch.setenv("PRICELENS_ALLOWED_HOSTS", "mypc.local")
    app = create_app("local", root=root)
    assert TestClient(app, base_url="http://mypc.local:8001").get("/login").status_code == 200
    assert TestClient(app, base_url="http://other.local:8001").get("/login").status_code == 400


def test_demo_is_not_host_restricted(root, monkeypatch):
    """The demo is read-only fake data and may be served from any domain."""
    from pricelens import demo
    monkeypatch.delenv("PRICELENS_ALLOWED_HOSTS", raising=False)
    from pathlib import Path
    out = root / "demo.db"
    demo.build(Path(__file__).resolve().parents[1], out)
    app = create_app("demo", root=root, db_path=out)
    assert TestClient(app, base_url="https://example.org").get("/").status_code == 200


# --- 2. login throttle: "@alex", "@@alex" ... are the same account and must share one counter -----------------

def test_login_throttle_cannot_be_dodged_with_at_signs(app):
    signed_in(TestClient(app), "alex")
    c = TestClient(app)
    for _ in range(5):
        c.post("/login", data={"username": "alex", "password": "wrong-guess"})
    for name in ("@alex", "@@alex", " ALEX ", "@@@Alex"):
        r = c.post("/login", data={"username": name, "password": "wrong-guess"})
        assert "Too many wrong passwords" in r.text, name


def test_login_throttle_memory_is_bounded():
    t = A.LoginThrottle(clock=lambda: 0.0)
    for i in range(A.LoginThrottle.MAX_TRACKED + 500):
        t.failed(f"user{i}")
    assert len(t._fails) <= A.LoginThrottle.MAX_TRACKED


# --- 3. consent before joining a group: adding someone to a group reveals their e-Transfer to you ------------

@pytest.fixture
def three(app):
    alex = signed_in(TestClient(app), "alex")
    sam = signed_in(TestClient(app), "sam")
    mallory = signed_in(TestClient(app), "mallory")
    sam.post("/settings/profile", data={"display_name": "Sam", "bio": "", "etransfer": "sam@example.com"})
    return alex, sam, mallory


def test_a_stranger_cannot_add_you_to_their_group(three):
    _, sam, mallory = three
    gid = _gid(mallory)
    r = mallory.post(f"/groups/{gid}/members", data={"username": "sam"})
    assert "err=" in str(r.url)
    assert "sam@example.com" not in mallory.get("/u/sam").text
    assert sam.get("/groups").text.count(f"/groups/{gid}") == 0


def test_following_someone_is_not_enough_to_add_them(three):
    _, _, mallory = three
    mallory.post("/u/sam/follow")
    gid = _gid(mallory)
    mallory.post(f"/groups/{gid}/members", data={"username": "sam"})
    assert "sam@example.com" not in mallory.get("/u/sam").text


def test_a_typed_name_cannot_impersonate_an_account(three):
    _, _, mallory = three
    gid = _gid(mallory)
    r = mallory.post(f"/groups/{gid}/members", data={"name": "@sam"})
    assert "err=" in str(r.url)
    assert "sam@example.com" not in mallory.get("/u/sam").text


def test_linking_a_typed_member_needs_consent_too(three, root):
    _, _, mallory = three
    gid = _gid(mallory)
    mallory.post(f"/groups/{gid}/members", data={"name": "Sammy"})
    conn = db.connect(root / "data" / "pricelens.db")
    pid = conn.execute("SELECT id FROM people WHERE name = 'Sammy'").fetchone()[0]
    conn.close()
    r = mallory.post(f"/groups/{gid}/members/{pid}/link", data={"username": "sam"})
    assert "err=" in str(r.url)
    assert "sam@example.com" not in mallory.get("/u/sam").text


def test_friends_who_follow_each_other_can_be_added(three):
    alex, sam, _ = three
    alex.post("/u/sam/follow")
    sam.post("/u/alex/follow")
    gid = _gid(alex)
    r = alex.post(f"/groups/{gid}/members", data={"username": "sam"})
    assert "msg=" in str(r.url)
    assert "sam@example.com" in alex.get("/u/sam").text
    assert f"/groups/{gid}" in sam.get("/groups").text


# --- 4. cross-site requests without an Origin header ---------------------------------------------------------

def test_cross_site_post_without_origin_is_refused(app):
    c = signed_in(TestClient(app), "alex")
    r = c.post("/groups", data={"name": "x", "currency": "USD"}, headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403
    r = c.post("/groups", data={"name": "x", "currency": "USD"}, headers={"sec-fetch-site": "same-site"},
               follow_redirects=False)
    assert r.status_code == 403                                      # another port on localhost is "same-site"
    r = c.post("/groups", data={"name": "x", "currency": "USD"}, headers={"sec-fetch-site": "same-origin"},
               follow_redirects=False)
    assert r.status_code == 303


# --- existing defenses, pinned -------------------------------------------------------------------------------

def test_cross_origin_post_with_origin_is_refused(app):
    c = signed_in(TestClient(app), "alex")
    r = c.post("/groups", data={"name": "x"}, headers={"origin": "http://localhost:3000"})
    assert r.status_code == 403


@pytest.mark.parametrize("nxt", ["//evil.example", "https://evil.example", "/\\evil.example", "\\\\evil.example"])
def test_no_open_redirect_after_login(app, nxt):
    signed_in(TestClient(app), "alex")
    r = TestClient(app).post("/login", data={"username": "alex", "password": "password123", "next": nxt},
                             follow_redirects=False)
    assert r.headers["location"] == "/"


def test_session_cookie_flags(app):
    r = TestClient(app).post("/register", data={"username": "alex", "password": "password123",
                                                "password2": "password123"}, follow_redirects=False)
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie


def test_stored_text_is_escaped_everywhere(three):
    alex, sam, _ = three
    xss = "<script>alert(1)</script>"
    sam.post("/settings/profile", data={"display_name": xss, "bio": xss, "etransfer": ""})
    sam.post("/posts/new", data={"body": xss}, files={"photo": ("", b"", "application/octet-stream")})
    for url in ("/u/sam", "/people", "/feed?tab=everyone"):
        t = alex.get(url).text
        assert xss not in t and "&lt;script&gt;" in t, url


def test_path_traversal_on_file_routes(app):
    c = signed_in(TestClient(app), "alex")
    for url in ("/avatars/..%2f..%2fdata%2fpricelens.db", "/media/..%2fpricelens.db", "/static/../app.py",
                "/avatars/" + "a" * 64 + ".jpg"):
        assert c.get(url).status_code == 404, url
